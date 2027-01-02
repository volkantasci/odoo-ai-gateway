import asyncio

import httpx

from app.config import Settings
from app.main import create_app
from app.registry import RuntimeRegistry
from app.resolve import as_runtime_config
from app.service import GatewayService
from tests.test_ocr import FakeChat, FakeDatalab

RPC = {
    "jsonrpc": "2.0",
    "method": "call",
    "id": "1",
    "params": {
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Merhaba"}]}],
        "instructions": "x",
        "usage": "test",
    },
}


def make_settings(**kw):
    return Settings(
        api_key="test-key",
        api_key_file=None,
        datalab_api_key="datalab-test",
        datalab_api_key_file=None,
        ocr_enabled=True,
        odoo_webhook_base_url="http://odoo.test",
        **kw,
    )


def reply(payload, *, timeout):
    return {
        "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "model": payload["model"],
    }


def new_config(settings, **changes):
    cfg = as_runtime_config(settings)
    route = cfg.routes["chat"].model_copy(update={"model": "new-model"})
    return cfg.model_copy(update={"routes": {**cfg.routes, "chat": route}})


async def test_request_finishes_on_old_bundle_after_swap():
    settings = make_settings()
    registry = RuntimeRegistry(settings, check_interval=0.01)
    await registry.start()
    app = create_app(registry=registry)
    gate = asyncio.Event()
    seen = []

    async def slow(payload, *, timeout):
        seen.append(payload["model"])
        await gate.wait()
        return reply(payload, timeout=timeout)

    async def fast(payload, *, timeout):
        seen.append(payload["model"])
        return reply(payload, timeout=timeout)

    old = registry.current
    old.chat.chat_completion = slow
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://t"
        ) as client:
            first = asyncio.create_task(
                client.post("/api/odoo_ai/1/get_completions_sync", json=RPC)
            )
            while old.in_flight == 0:
                await asyncio.sleep(0.005)
            new = await registry.swap(new_config(settings))
            new.chat.chat_completion = fast
            assert app.state.service is new
            gate.set()
            r1 = await first
            r2 = await client.post("/api/odoo_ai/1/get_completions_sync", json=RPC)
    assert seen == ["deepseek/deepseek-v4.1-flash-1214", "new-model"]
    assert r1.status_code == r2.status_code == 200
    await registry.close()


async def test_old_bundle_closes_after_release(monkeypatch):
    registry = RuntimeRegistry(make_settings(), check_interval=0.01)
    await registry.start()
    old = registry.current
    closed = []
    real_close = old.close

    async def close():
        closed.append(1)
        await real_close()

    old.close = close
    lease = registry.acquire()
    await registry.swap(registry.config)
    await asyncio.sleep(0.05)
    assert closed == []
    lease.release()
    lease.release()  # idempotent
    assert old.in_flight == 0
    await asyncio.sleep(0.1)
    assert closed == [1]
    await registry.close()


async def test_grace_period_closes_busy_bundle(monkeypatch):
    registry = RuntimeRegistry(make_settings(), check_interval=0.01)
    await registry.start()
    old = registry.current
    closed = []
    real_close = old.close

    async def close():
        closed.append(1)
        await real_close()

    old.close = close
    monkeypatch.setattr(GatewayService, "grace_seconds", lambda self: 0.05)
    registry.acquire()  # never released
    await registry.swap(registry.config)
    await asyncio.sleep(0.2)
    assert closed == [1]
    await registry.close()


async def test_ocr_job_survives_swap():
    registry = RuntimeRegistry(make_settings(), check_interval=0.01)
    await registry.start()
    first = registry.current
    first.ocr.chat = first.ocr._extract_chat = FakeChat()
    first.ocr.datalab = FakeDatalab()
    token = (await first.ocr.parse({"documents": ["JVBERi0xLjQ="]}))["document_token"]
    await registry.swap(registry.config)
    assert registry.jobs is registry.current.ocr.jobs
    result = await registry.current.ocr.get_result({"document_token": token})
    assert result["status"] in ("processing", "success")
    for _ in range(50):
        result = await registry.current.ocr.get_result({"document_token": token})
        if result["status"] != "processing":
            break
        await asyncio.sleep(0.01)
    assert result["status"] == "success"
    await registry.close()


async def test_async_completion_holds_lease_until_callback():
    settings = make_settings()
    registry = RuntimeRegistry(settings, check_interval=0.01)
    await registry.start()
    app = create_app(registry=registry)
    gate = asyncio.Event()
    old = registry.current

    class Callback:
        async def post(self, url, json):
            await gate.wait()
            return type("R", (), {"status_code": 200})()

        async def aclose(self):
            return None

    async def chat(payload, *, timeout):
        return reply(payload, timeout=timeout)

    old.chat.chat_completion = chat
    old._callback_client = Callback()
    body = {**RPC, "params": {**RPC["params"], "request_uuid": "u", "webhook_secret": "s"}}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://t"
        ) as client:
            response = await client.post("/api/odoo_ai/1/get_completions", json=body)
            assert response.status_code == 200
            await registry.swap(registry.config)
            await asyncio.sleep(0.05)
            assert old.in_flight == 1 and old.busy
            gate.set()
            for _ in range(100):
                if not old.busy:
                    break
                await asyncio.sleep(0.01)
            assert not old.busy
    await registry.close()


async def test_create_app_without_registry_keeps_service_alias():
    app = create_app(make_settings())
    async with app.router.lifespan_context(app):
        assert app.state.service is app.state.registry.current
        await app.state.registry.swap(app.state.registry.config)
        assert app.state.service is app.state.registry.current
        assert app.state.registry.generation == 2


def test_grace_seconds_default():
    service = GatewayService(make_settings())
    assert service.grace_seconds() == 2 * max(180, 180) + 60 == 420


async def test_registry_close_closes_retiring_bundle():
    registry = RuntimeRegistry(make_settings(), check_interval=0.01)
    await registry.start()
    old = registry.current
    closed = []
    real_close = old.close

    async def close():
        closed.append(1)
        await real_close()

    old.close = close
    registry.acquire()  # held lease keeps the old bundle retiring
    await registry.swap(registry.config)
    await asyncio.sleep(0.03)
    assert closed == []
    await registry.close()
    assert closed == [1]


# ------------------------------------------------------------ apply and reload
import sqlite3  # noqa: E402

from app.changes import (  # noqa: E402
    delete_connection,
    set_connection_key,
    upsert_connection,
    upsert_route,
)
from app.crypto import Keyring  # noqa: E402
from app.registry import ApplyResult  # noqa: E402
from app.runtime_config import StoreRoute, StoreSnapshot  # noqa: E402
from app.store import AuditContext, Store  # noqa: E402

CTX = AuditContext(actor="admin", source_ip="127.0.0.1", action="save")


def store_settings(store, master_key_file, **kw):
    return make_settings(
        gateway_db_path=store.path, gateway_master_key_file=master_key_file, **kw
    )


def conn_op(cid="c1", **kw):
    args = dict(kind="deepseek", display_name="C", base_url=None, openrouter_referer=None,
                openrouter_title=None, enabled=True)
    args.update(kw)
    return upsert_connection(cid, **args)


def route_op(feature="chat", **kw):
    args = dict(connection_id=None, model=None, enabled=None, params={})
    args.update(kw)
    return upsert_route(feature, **args)


async def test_apply_swaps_bundle_and_audits(store, master_key_file):
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store,
                               check_interval=0.01)
    await registry.start()
    assert registry.keyring.available
    old = registry.current
    result = await registry.apply(
        [
            conn_op(),
            set_connection_key("c1", "  stored-key-1\n", registry.keyring),
            route_op(connection_id="c1", model="m-new"),
        ],
        CTX,
    )
    assert isinstance(result, ApplyResult)
    assert result.ok and result.errors == [] and result.config_version == 1
    assert registry.current is not old
    cfg = registry.config
    assert cfg.connection("chat").id == "c1"
    assert cfg.connection("chat").api_key.get_secret_value() == "stored-key-1"
    assert cfg.routes["chat"].model == "m-new"
    audit = store.list_audit(1)
    assert {(a.entity, a.entity_id, a.outcome, a.actor) for a in audit} >= {
        ("connection", "c1", "ok", "admin"), ("route", "chat", "ok", "admin")}
    assert "stored-key-1" not in repr(audit)
    await registry.close()


async def test_empty_diff_apply_does_not_write_or_swap(store, master_key_file):
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    current = registry.current
    result = await registry.apply([], CTX)
    assert result.ok and result.config_version == 0
    assert registry.current is current and store.snapshot().config_version == 0
    await registry.close()


async def test_rejected_apply_keeps_bundle_and_audits_rejection(store, master_key_file):
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    current = registry.current
    # resolver rejection
    result = await registry.apply(
        [route_op(params={"temperature": 9})], CTX)
    assert not result.ok and result.config_version is None and result.errors
    # operation rejection
    result2 = await registry.apply([delete_connection("ghost")], CTX)
    assert not result2.ok and result2.errors
    assert registry.current is current
    assert store.snapshot().is_empty() and store.snapshot().config_version == 0
    audit = store.list_audit(1)
    assert len(audit) == 2
    assert all(a.outcome.startswith("rejected:") for a in audit)
    assert all(a.actor == "admin" for a in audit)
    await registry.close()


async def test_store_write_failure_keeps_old_state(store, master_key_file, monkeypatch):
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    current = registry.current
    before = store.snapshot()

    def boom(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "persist", boom)
    result = await registry.apply([conn_op(), route_op(connection_id="c1")], CTX)
    assert result.ok is False and result.config_version is None
    assert "database is locked" not in result.errors[0]
    assert "veritaban" in result.errors[0].lower()
    assert registry.current is current
    assert store.snapshot() == before
    await registry.close()


async def test_stale_snapshot_is_reported(store, master_key_file, monkeypatch):
    from app.store import StaleSnapshot

    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()

    def stale(self, *a, **k):
        raise StaleSnapshot("x")

    monkeypatch.setattr(Store, "persist", stale)
    result = await registry.apply([conn_op()], CTX)
    assert not result.ok and result.errors
    await registry.close()


async def test_preview_does_not_write_or_swap(store, master_key_file):
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    current = registry.current
    ok = await registry.preview([conn_op(), route_op(connection_id="c1", model="p")])
    assert ok.errors == [] and ok.config.routes["chat"].model == "p"
    bad = await registry.preview([delete_connection("ghost")])
    assert bad.config is None and bad.errors
    bad2 = await registry.preview([route_op(params={"temperature": 9})])
    assert bad2.config is None
    assert registry.current is current and store.snapshot().is_empty()
    assert store.count_audit() == 0
    await registry.close()


async def test_set_key_refused_through_apply_without_master_key(store, tmp_path):
    bad_key = tmp_path / "bad.key"
    bad_key.write_text("short")
    registry = RuntimeRegistry(
        make_settings(gateway_db_path=store.path, gateway_master_key_file=str(bad_key)),
        store=store,
    )
    await registry.start()
    result = await registry.apply(
        [conn_op(), set_connection_key("c1", "abc", registry.keyring)], CTX)
    assert not result.ok and "Ana anahtar" in result.errors[0]
    await registry.close()


async def test_startup_with_invalid_store_falls_back_to_env(store, master_key_file):
    bad = StoreSnapshot(
        routes={"chat": StoreRoute("chat", None, None, None, {"temperature": 9},
                                   "2026-11-07T10:00:00Z")},
    )
    store.persist(store.snapshot(), bad, CTX)
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    assert registry.startup_warning
    assert registry.config.chat_params().temperature == 0.2
    await registry.close()


async def test_startup_with_malformed_master_key(store, tmp_path):
    key = tmp_path / "bad.key"
    key.write_text("!!!not base64!!!")
    registry = RuntimeRegistry(
        make_settings(gateway_db_path=store.path, gateway_master_key_file=str(key)),
        store=store,
    )
    await registry.start()
    assert registry.keyring.available is False
    assert registry.startup_warning is None
    await registry.close()


async def test_startup_without_store_has_unavailable_keyring():
    registry = RuntimeRegistry(make_settings())
    await registry.start()
    assert registry.store is None and registry.keyring.available is False
    await registry.close()


async def test_reload_env_picks_up_rewritten_secret_file(tmp_path, store, master_key_file):
    secret = tmp_path / "text.key"
    secret.write_text("key-one\n")
    settings = Settings(
        api_key=None, api_key_file=str(secret), datalab_api_key="d", datalab_api_key_file=None,
        odoo_webhook_base_url="http://odoo.test",
        gateway_db_path=store.path, gateway_master_key_file=master_key_file,
    )
    registry = RuntimeRegistry(settings, store=store, check_interval=0.01)
    await registry.start()
    assert registry.config.connection("chat").api_key.get_secret_value() == "key-one"
    old_keyring = registry.keyring
    old = registry.current
    secret.write_text("key-two\n")
    result = await registry.reload_env(CTX)
    assert result.ok
    assert registry.current is not old
    assert registry.config.connection("chat").api_key.get_secret_value() == "key-two"
    assert registry.keyring is not old_keyring and registry.keyring.available
    audit = store.list_audit(1)
    assert audit[0].action == "reload_env" and audit[0].outcome == "ok"
    await registry.close()


async def test_reload_env_closes_replaced_keyring(tmp_path, store, master_key_file, monkeypatch):
    closed = []
    real = Keyring.close
    monkeypatch.setattr(Keyring, "close", lambda self: (closed.append(self), real(self))[1])
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    first = registry.keyring
    await registry.reload_env(CTX)
    assert closed == [first]
    await registry.close()


def test_keyring_close_unregisters_scrub(master_key_file):
    from app.scrub import scrub

    ring = Keyring.load(master_key_file, None)
    text = open(master_key_file).read().strip()
    assert text not in scrub(f"x {text}")
    ring.close()
    assert text in scrub(f"x {text}")


async def test_apply_with_malformed_url_is_rejected_and_state_unchanged(store, master_key_file):
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    current, generation = registry.current, registry.generation
    before = store.snapshot()
    result = await registry.apply(
        [conn_op(kind="openai_compatible", base_url="http://good.example:80a/v1"),
         route_op(connection_id="c1", model="m")],
        CTX,
    )
    assert not result.ok and "URL" in result.errors[0]
    assert registry.current is current and registry.generation == generation
    assert store.snapshot() == before
    await registry.close()


async def test_apply_build_failure_rolls_back_before_persist(store, master_key_file, monkeypatch):
    import app.registry as registry_mod

    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    current, generation = registry.current, registry.generation
    before = store.snapshot()

    def boom(*a, **k):
        raise httpx.InvalidURL("bad")

    monkeypatch.setattr(registry_mod, "GatewayService", boom)
    result = await registry.apply([conn_op(), route_op(connection_id="c1", model="m")], CTX)
    assert not result.ok and result.errors and "yapılandırma" in result.errors[0].lower()
    assert registry.current is current
    assert registry.generation == generation  # only bumped after a successful build
    assert store.snapshot() == before and store.snapshot().config_version == 0
    await registry.close()


async def test_start_survives_bad_url_already_in_store(store, master_key_file):
    from app.runtime_config import StoreConnection

    bad = StoreSnapshot(
        connections={"c1": StoreConnection(
            id="c1", kind="openai_compatible", display_name=None,
            base_url="http://good.example:80a/v1", openrouter_referer=None,
            openrouter_title=None, env_fallback=None, api_key_ct=None, api_key_nonce=None,
            api_key_kid=None, api_key_set_at=None, enabled=True,
            created_at="2026-11-07T10:00:00Z", updated_at="2026-11-07T10:00:00Z")},
    )
    store.persist(store.snapshot(), bad, CTX)
    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    await registry.start()
    assert registry.startup_warning
    assert registry.config.chat_params().temperature == 0.2
    await registry.close()


async def test_start_falls_back_when_build_or_snapshot_fails(store, master_key_file, monkeypatch):
    import json

    registry = RuntimeRegistry(store_settings(store, master_key_file), store=store)

    def bad_json(self):
        raise json.JSONDecodeError("x", "doc", 0)

    monkeypatch.setattr(Store, "snapshot", bad_json)
    await registry.start()
    assert registry.startup_warning
    await registry.close()

    monkeypatch.undo()
    registry2 = RuntimeRegistry(store_settings(store, master_key_file), store=store)
    real = registry2._build
    calls = []

    def flaky(config):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.InvalidURL("bad")
        return real(config)

    registry2._build = flaky
    await registry2.start()
    assert registry2.startup_warning and len(calls) == 2
    assert registry2.generation == 1
    await registry2.close()
