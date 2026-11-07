import signal

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin.app import create_admin_app
from app.config import Settings
from app.main import create_app
from app.registry import RuntimeRegistry
from app.serve import admin_preconditions, build_servers


def make_settings(**kw) -> Settings:
    return Settings(
        api_key="test-key", api_key_file=None, datalab_api_key_file=None, _env_file=None, **kw
    )


def test_admin_disabled_builds_one_server():
    settings = make_settings(admin_enabled=False)
    servers = build_servers(settings, RuntimeRegistry(settings), None)
    assert len(servers) == 1
    cfg = servers[0].config
    assert cfg.port == 8000 and cfg.proxy_headers is True
    assert cfg.log_config is None


def admin_settings(tmp_path, master_key_file, password_hash_file, **kw) -> Settings:
    return make_settings(
        admin_enabled=True,
        gateway_db_path=str(tmp_path / "gateway.db"),
        gateway_master_key_file=master_key_file,
        gateway_admin_password_hash_file=password_hash_file[0],
        **kw,
    )


def test_admin_enabled_builds_two_servers(tmp_path, master_key_file, password_hash_file, store):
    settings = admin_settings(tmp_path, master_key_file, password_hash_file)
    servers = build_servers(settings, RuntimeRegistry(settings, store=store), store)
    assert [s.config.port for s in servers] == [8000, 8001]
    assert servers[0].config.proxy_headers is True
    assert servers[1].config.proxy_headers is False
    assert servers[1].config.host == "127.0.0.1"
    assert all(s.config.log_config is None for s in servers)


def test_admin_enabled_without_store_builds_public_only(
    tmp_path, master_key_file, password_hash_file, caplog
):
    settings = admin_settings(tmp_path, master_key_file, password_hash_file)
    servers = build_servers(settings, RuntimeRegistry(settings), None)
    assert len(servers) == 1


def test_admin_preconditions(tmp_path, master_key_file, password_hash_file):
    reason = admin_preconditions(make_settings(admin_enabled=True))
    assert reason and "GATEWAY_DB_PATH" in reason
    missing = str(tmp_path / "nope.hash")
    settings = make_settings(
        admin_enabled=True,
        gateway_db_path=str(tmp_path / "g.db"),
        gateway_admin_password_hash_file=missing,
    )
    reason = admin_preconditions(settings)
    assert reason and missing in reason
    ok = admin_settings(tmp_path, master_key_file, password_hash_file)
    assert admin_preconditions(ok) is None


def test_route_isolation(tmp_path, master_key_file, password_hash_file, store):
    settings = admin_settings(tmp_path, master_key_file, password_hash_file)
    registry = RuntimeRegistry(settings, store=store)
    rpc = {"jsonrpc": "2.0", "method": "nope", "id": 1, "params": {}}
    with TestClient(create_app(settings)) as public:
        assert public.post("/api/odoo_ai/1/get_completions_sync", json=rpc).status_code == 200
        assert public.get("/login").status_code == 404
        assert public.get("/connections").status_code == 404
    admin = TestClient(
        create_admin_app(settings, registry=registry, store=store), base_url="http://127.0.0.1:8001"
    )
    r = admin.post(
        "/api/odoo_ai/1/get_completions_sync", json=rpc, headers={"Origin": "http://127.0.0.1:8001"}
    )
    assert r.status_code == 404
    assert admin.get("/healthz").status_code == 404


def test_admin_placeholder_page(tmp_path, master_key_file, password_hash_file, store):
    settings = admin_settings(tmp_path, master_key_file, password_hash_file)
    app = create_admin_app(settings, registry=RuntimeRegistry(settings, store=store), store=store)
    r = TestClient(app, base_url="http://127.0.0.1:8001").get("/")
    assert r.status_code == 200 and "Yönetim paneli" in r.text
    assert app.docs_url is None and app.openapi_url is None


def test_uvicorn_app_main_still_importable():
    import app.main

    assert isinstance(app.main.app, FastAPI)


async def test_serve_runs_and_stops_on_sigterm(monkeypatch):
    import asyncio
    import os

    from app import serve as serve_mod

    settings = make_settings(public_host="127.0.0.1", public_port=0, log_level="WARNING")
    calls = []
    monkeypatch.setattr(serve_mod, "install_log_filter", lambda: calls.append("filter"))
    task = asyncio.create_task(serve_mod.serve(settings))
    await asyncio.sleep(1.0)
    assert not task.done()
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 10)
    assert "filter" in calls


async def test_admin_bind_failure_is_not_fatal(
    tmp_path, master_key_file, password_hash_file, caplog
):
    import asyncio
    import os
    import socket

    from app import serve as serve_mod

    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    try:
        settings = admin_settings(
            tmp_path, master_key_file, password_hash_file,
            public_host="127.0.0.1", public_port=0, admin_host="127.0.0.1",
            admin_port=blocker.getsockname()[1], log_level="WARNING",
        )
        with caplog.at_level("ERROR", logger="odoo_ai_gateway"):
            task = asyncio.create_task(serve_mod.serve(settings))
            await asyncio.sleep(1.5)
            assert not task.done()  # the public server survived the admin bind failure
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(task, 10)
        failures = [r for r in caplog.records if "admin server failed" in r.getMessage()]
        assert len(failures) == 1
    finally:
        blocker.close()


async def test_store_open_failure_logs_one_line_with_cause(
    tmp_path, master_key_file, password_hash_file, caplog, monkeypatch
):
    import asyncio
    import os

    from app import serve as serve_mod

    def boom(self):
        raise OSError(13, "denied")

    monkeypatch.setattr("app.serve.Store.init", boom)
    settings = admin_settings(
        tmp_path, master_key_file, password_hash_file,
        public_host="127.0.0.1", public_port=0, log_level="WARNING",
    )
    with caplog.at_level("ERROR", logger="odoo_ai_gateway"):
        task = asyncio.create_task(serve_mod.serve(settings))
        await asyncio.sleep(1.0)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, 10)
    lines = [r.getMessage() for r in caplog.records if r.name == "odoo_ai_gateway"]
    assert len(lines) == 1, lines
    assert "PermissionError" in lines[0] and "errno=13" in lines[0]
    assert settings.gateway_db_path in lines[0]


async def test_store_init_runtime_error_is_not_fatal(tmp_path, monkeypatch):
    import asyncio
    import os

    from app import serve as serve_mod

    def boom(self):
        raise RuntimeError("database schema 9 is newer than 1")

    monkeypatch.setattr("app.serve.Store.init", boom)
    settings = make_settings(
        public_host="127.0.0.1", public_port=0, log_level="WARNING",
        gateway_db_path=str(tmp_path / "g.db"),
    )
    task = asyncio.create_task(serve_mod.serve(settings))
    await asyncio.sleep(1.0)
    assert not task.done()
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 10)


def test_legacy_entrypoint_warns_when_db_path_set(tmp_path, caplog):
    settings = make_settings(gateway_db_path=str(tmp_path / "g.db"))
    with caplog.at_level("WARNING"), TestClient(create_app(settings)):
        pass
    assert any("GATEWAY_DB_PATH is ignored" in r.getMessage() for r in caplog.records)
    caplog.clear()
    with caplog.at_level("WARNING"), TestClient(create_app(make_settings())):
        pass
    assert not any("GATEWAY_DB_PATH" in r.getMessage() for r in caplog.records)
