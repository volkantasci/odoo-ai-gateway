import asyncio

import httpx
import pytest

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
    assert seen == ["deepseek-chat", "new-model"]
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
