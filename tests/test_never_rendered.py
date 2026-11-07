"""Security sweep: no provider key reaches a page, partial, log, audit row or database file."""

import io
import json
import logging
import re
import time
import traceback
from pathlib import Path

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount

from app import scrub
from app.admin.views import FEATURE_ORDER
from app.config import Settings
from app.crypto import Keyring
from app.main import create_app
from app.provider import ChatClient, OpenAICompatibleClient
from app.runtime_config import ConnectionConfig
from app.service import GatewayService

SENTINEL = "SENTINEL-KEY-DO-NOT-RENDER"
ENV_SENTINEL = SENTINEL + "-ENV"
ADMIN_ORIGIN = "http://127.0.0.1:8001"
STORE_CID = "sent"
ENV_CID = "env:text"


@pytest.fixture(autouse=True)
def _forget_pasted_keys():
    yield
    from app import changes

    changes._pasted.clear()
    scrub.unregister_secrets(changes._pasted_owner)


@pytest.fixture
def raw_records(monkeypatch):
    """Raw (pre-filter) text of every record created by an ``app.*`` logger.

    The scrubbing filter sits on handlers and mutates records in place, so caplog cannot show
    what the code itself logged.  Hooking ``makeRecord`` snapshots each record before any
    handler or filter sees it.
    """
    seen: list[str] = []
    original = logging.Logger.makeRecord

    def make_record(self, *args, **kwargs):
        record = original(self, *args, **kwargs)
        if record.name.startswith("app"):
            try:
                text = record.getMessage()
            except Exception:  # noqa: BLE001
                text = str(record.msg) + repr(record.args)
            if record.exc_info and record.exc_info[0] is not None:
                text += "".join(traceback.format_exception(*record.exc_info))
            seen.append(text)
        return record

    monkeypatch.setattr(logging.Logger, "makeRecord", make_record)
    return seen


def _client(tmp_path, password_hash_file, master_key_file, store, *, api_key):
    from app.admin.app import create_admin_app
    from app.registry import RuntimeRegistry

    settings = Settings(
        api_key=api_key,
        api_key_file=None,
        datalab_api_key_file=None,
        _env_file=None,
        admin_enabled=True,
        admin_cookie_secure=False,
        gateway_db_path=str(tmp_path / "gateway.db"),
        gateway_master_key_file=master_key_file,
        gateway_admin_password_hash_file=password_hash_file[0],
    )
    registry = RuntimeRegistry(settings, store=store)
    app = create_admin_app(settings, registry=registry, store=store)
    client = TestClient(app, base_url=ADMIN_ORIGIN, headers={"Origin": ADMIN_ORIGIN})
    client.password = password_hash_file[1]
    client.registry = registry
    client.__enter__()
    client.portal.call(registry.start)
    return client


@pytest.fixture
def env_key_client(tmp_path, password_hash_file, master_key_file, store):
    client = _client(
        tmp_path, password_hash_file, master_key_file, store, api_key=ENV_SENTINEL
    )
    yield client
    client.portal.call(client.registry.close)
    client.__exit__(None, None, None)


def _login(client):
    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    r = client.post(
        "/login",
        data={"password": client.password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    home = client.get("/")
    client.csrf_token = re.search(r'"X-CSRF-Token": "([^"]+)"', home.text).group(1)


@pytest.fixture
def sweep_client(env_key_client):
    _login(env_key_client)
    return env_key_client


def post(client, url, data=None, *, hx=False):
    headers = {"HX-Request": "true"} if hx else {}
    return client.post(
        url,
        data={"csrf_token": client.csrf_token, **(data or {})},
        headers=headers,
        follow_redirects=False,
    )


def _flatten(routes, prefix=""):
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is not None:  # fastapi wraps include_router() results lazily
            context_prefix = route.include_context.prefix
            yield from _flatten(original.routes, prefix + context_prefix)
        else:
            yield prefix, route


def admin_routes(client):
    """(path template, methods) for every real route of the admin FastAPI app."""
    found = []
    for prefix, route in _flatten(client.app.routes):
        if isinstance(route, APIRoute):
            found.append((prefix + route.path, set(route.methods) - {"HEAD", "OPTIONS"}))
        else:
            assert isinstance(route, Mount) and route.path == "/static", route
    assert found, "no routes enumerated"
    return found


def fill(path, cid):
    def sub(match):
        name = match.group(1)
        if name == "cid":
            return cid
        if name == "feature":
            return "chat"
        raise AssertionError(f"unmapped path parameter {name!r} in {path}")

    return re.sub(r"\{(\w+)\}", sub, path)


def audit_dump(store):
    return json.dumps(store.list_audit(1, 1000), default=str)


# ------------------------------------------------------------------ the main sweep


def test_sentinel_never_rendered(sweep_client, store, caplog, raw_records, tmp_path):
    client = sweep_client
    caplog.set_level(logging.DEBUG)
    bodies: list[tuple[str, str]] = []

    def check(label, response):
        bodies.append((label, response.text + str(response.headers)))
        return response

    provider_calls: list[str] = []

    def provider(request):
        provider_calls.append(str(request.url))
        # Echo the credential the way a hostile or sloppy provider might.
        auth = request.headers.get("authorization", "")
        return httpx.Response(
            401, json={"error": {"message": f"bad key {SENTINEL} / {auth}", "key": SENTINEL}}
        )

    client.app.state.test_transport = httpx.MockTransport(provider)
    # Our own scrubbing handler, to show what a real log sink would receive.
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    handler.addFilter(scrub.ScrubbingFilter())
    logging.getLogger().addHandler(handler)
    try:
        # A store connection whose key is the sentinel, entered through the UI form, used by chat.
        r = check("create", post(client, "/connections", {
            "id": STORE_CID, "kind": "openai_compatible", "display_name": "Sentinel",
            "base_url": "https://one.test/v1", "enabled": "on", "api_key": f" {SENTINEL}\n",
        }))
        assert r.status_code == 303, r.text
        check("route", post(client, "/features/chat", {"connection_id": STORE_CID, "model": "m"}))
        assert client.registry.config.connections[STORE_CID].api_key.get_secret_value() == SENTINEL
        # The env key (set on Settings) is also copied into the store through a takeover.
        check("takeover", post(client, f"/connections/{ENV_CID}/takeover",
                               {"new_id": "taken", "copy_key": "1"}))

        # HTMX partials.
        tested = check("conn test store", post(client, f"/connections/{STORE_CID}/test", hx=True))
        assert provider_calls, "the MockTransport provider was never reached"
        assert "401" in tested.text, "the provider's 401 reply never reached the partial"
        check("conn test env", post(client, f"/connections/{ENV_CID}/test", hx=True))
        check("conn test unsaved", post(client, "/connections/newone/test", {
            "kind": "openai_compatible", "base_url": "https://two.test/v1",
            "api_key": SENTINEL}, hx=True))
        check("conn test plain", post(client, f"/connections/{STORE_CID}/test"))
        check("feature test", post(client, "/features/chat/test", hx=True))
        check("feature test plain", post(client, "/features/chat/test"))
        bad = check("validation error", post(client, "/connections", {
            "id": "BAD ID!", "kind": "openai_compatible", "api_key": SENTINEL}, hx=True))
        assert "text/html" in bad.headers["content-type"]
        check("validation error update", post(client, f"/connections/{STORE_CID}", {
            "kind": "nonsense", "api_key": SENTINEL}, hx=True))
        confirm = check("embeddings confirm", post(client, "/features/embeddings", {
            "model": "emb-a", "enabled": "on", "connection_id": STORE_CID}, hx=True))
        assert "confirm_embeddings_change" in confirm.text, "confirm partial not produced"
        check("embeddings confirm conn", post(client, f"/connections/{STORE_CID}", {
            "kind": "openai_compatible", "base_url": "https://changed.test/v1",
            "enabled": "on", "api_key": SENTINEL}, hx=True))
        check("reload-env", post(client, "/reload-env", hx=True))
        check("reload-env plain", post(client, "/reload-env"))
        check("remove key", post(client, f"/connections/{STORE_CID}/remove-key", hx=True))
        check("re-set key", post(client, f"/connections/{STORE_CID}", {
            "kind": "openai_compatible", "base_url": "https://one.test/v1",
            "enabled": "on", "api_key": SENTINEL}))
        check("settings", post(client, "/settings", {"callback_retries": "2"}, hx=True))

        # Unauthenticated HTMX request: the 401 path.
        anon = TestClient(client.app, base_url=ADMIN_ORIGIN, headers={"Origin": ADMIN_ORIGIN})
        r = anon.post("/reload-env", headers={"HX-Request": "true"})
        assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"
        check("htmx 401", r)

        # Every GET route, for a store id, an env id and a feature key, plain and HTMX.
        covered = set()
        for path, methods in admin_routes(client):
            if "GET" not in methods:
                continue
            for cid in (STORE_CID, ENV_CID, "taken"):
                url = fill(path, cid)
                for hx in (False, True):
                    headers = {"HX-Request": "true"} if hx else {}
                    r = check(f"GET {url} hx={hx}", client.get(url, headers=headers))
                    assert r.status_code == 200, (url, r.status_code)
                covered.add(path)
        assert {"/", "/connections", "/connections/new", "/connections/{cid}", "/features",
                "/settings", "/ocr", "/history"} <= covered
        # History shows several pages' worth of audit rows after all the above.
        r = check("history", client.get("/history"))
        assert "taken" in r.text

        assert len(provider_calls) >= 4, provider_calls
        bad_pages = [(label, SENTINEL in text) for label, text in bodies if SENTINEL in text]
        assert not bad_pages, f"sentinel rendered in: {[label for label, _ in bad_pages]}"
    finally:
        logging.getLogger().removeHandler(handler)

    # 1. Our own sink, behind the scrubbing filter: what a real log handler receives.
    assert SENTINEL not in sink.getvalue()
    # 2. caplog.handler (not filtered here; install_log_filter is only called by create_app):
    #    formatted message and traceback text of every record.
    formatter = logging.Formatter()
    for record in caplog.records:
        assert SENTINEL not in record.getMessage(), record.name
        assert SENTINEL not in (record.exc_text or "")
        if record.exc_info:
            assert SENTINEL not in formatter.format(record), record.name
    # 3. Raw records created by app.* loggers, before any filter ran.
    #    (The admin flow may log nothing at all; the Odoo test below proves the hook captures.)
    assert not [t for t in raw_records if SENTINEL in t]
    # 4. Audit rows.
    assert SENTINEL not in audit_dump(store)
    # 5. Database files (encrypted at rest).
    db = Path(client.app.state.settings.gateway_db_path)
    assert SENTINEL.encode() not in db.read_bytes()
    wal = Path(str(db) + "-wal")
    if wal.exists():
        assert SENTINEL.encode() not in wal.read_bytes()


def test_install_log_filter_covers_caplog_handler(caplog):
    scrub.install_log_filter()
    assert any(isinstance(f, scrub.ScrubbingFilter) for f in caplog.handler.filters)
    owner = object()
    scrub.register_secrets(owner, {SENTINEL})
    try:
        logging.getLogger("app.sweep").warning("provider said %s", SENTINEL)
        try:
            raise RuntimeError(f"boom {SENTINEL}")
        except RuntimeError:
            logging.getLogger("app.sweep").exception("failed %s", SENTINEL)
    finally:
        scrub.unregister_secrets(owner)
    assert caplog.records
    for record in caplog.records:
        assert SENTINEL not in record.getMessage()
        assert SENTINEL not in (record.exc_text or "")


# ------------------------------------------------------------------ Odoo-facing error paths


def test_sentinel_absent_from_odoo_error_paths(caplog, raw_records):
    caplog.set_level(logging.DEBUG)
    settings = Settings(
        api_key=SENTINEL,
        api_key_file=None,
        datalab_api_key_file=None,
        _env_file=None,
        odoo_webhook_base_url="http://odoo.test",
    )
    app = create_app(settings)
    callbacks: list[dict] = []

    def provider(request):
        return httpx.Response(
            401,
            json={"error": {"message": f"invalid key {SENTINEL}",
                            "auth": request.headers.get("authorization")}},
        )

    def odoo(request):
        callbacks.append(json.loads(request.content))
        return httpx.Response(200, json={})

    payload = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Merhaba"}]}],
        "instructions": "x",
        "usage": "test",
    }

    def rpc(params):
        return {"jsonrpc": "2.0", "method": "call", "id": "r1", "params": params}

    with TestClient(app) as client:
        svc = app.state.service
        svc.chat._client = httpx.AsyncClient(
            base_url=svc.chat.base_url + "/", transport=httpx.MockTransport(provider)
        )
        svc._callback_client = httpx.AsyncClient(transport=httpx.MockTransport(odoo))
        sync = client.post("/api/odoo_ai/1/get_completions_sync", json=rpc(payload))
        assert "error" in sync.json()
        assert SENTINEL not in sync.text
        queued = client.post(
            "/api/odoo_ai/1/get_completions",
            json=rpc({**payload, "request_uuid": "u-1", "webhook_secret": "s"}),
        )
        assert SENTINEL not in queued.text
        deadline = time.monotonic() + 10
        while not callbacks and time.monotonic() < deadline:
            time.sleep(0.05)
        assert callbacks, "no callback delivered"
        assert callbacks[0]["llm_error"]
        assert SENTINEL not in json.dumps(callbacks)

    formatter = logging.Formatter()
    assert any(isinstance(f, scrub.ScrubbingFilter) for f in caplog.handler.filters)
    for record in caplog.records:
        assert SENTINEL not in formatter.format(record), record.name
    assert raw_records
    assert not [t for t in raw_records if SENTINEL in t]


# ------------------------------------------------------------------ reprs


def test_reprs_mask_keys():
    from pydantic import SecretStr

    conn = ConnectionConfig(
        id="c", kind="openai_compatible", display_name="c", base_url="https://p.test/v1",
        api_key=SecretStr(SENTINEL), key_file=None, openrouter_referer=None,
        openrouter_title=None, enabled=True, origin="store", env_fallback=None,
        send_openrouter_headers=False,
    )
    settings = Settings(api_key=SENTINEL, api_key_file=None, datalab_api_key_file=None,
                        _env_file=None, embeddings_api_key=SENTINEL,
                        transcription_api_key=SENTINEL, image_api_key=SENTINEL,
                        datalab_api_key=SENTINEL)
    from app.resolve import as_runtime_config

    config = as_runtime_config(settings)
    chat = ChatClient(provider="openai_compatible", base_url="https://p.test/v1",
                      api_key=SENTINEL, extra_headers={"X-Key": SENTINEL}, timeout=5,
                      connect_timeout=5, max_retries=1)
    compat = OpenAICompatibleClient(provider="openai_compatible", base_url="https://p.test/v1",
                                    api_key=SENTINEL, model="m", timeout=5, connect_timeout=5)
    from app.datalab import DatalabClient

    datalab = DatalabClient(base_url="https://d.test", api_key=SENTINEL, mode="fast",
                            timeout=5, poll_interval=1, connect_timeout=5)
    service = GatewayService(settings)
    keyring = Keyring()
    keyring._keys["k1"] = SENTINEL.encode().ljust(32, b"x")
    keyring.current_kid = "k1"
    objects = [conn, config, chat, compat, datalab, service, keyring, settings,
               *config.connections.values()]
    for obj in objects:
        assert SENTINEL not in repr(obj), type(obj).__name__
        assert SENTINEL not in str(obj), type(obj).__name__
    assert SENTINEL not in conn.model_dump_json()
    assert SENTINEL not in repr(conn.model_dump())


# ------------------------------------------------------------------ route isolation


def _public_app():
    settings = Settings(api_key="test-key", api_key_file=None, datalab_api_key_file=None,
                        _env_file=None, odoo_webhook_base_url="http://odoo.test")
    return create_app(settings)


def _concrete(path):
    return re.sub(r"\{[^}]+\}", "1", path)


def test_admin_routes_absent_on_public_app_and_vice_versa(admin_client):
    public = _public_app()
    public_paths = {
        prefix + r.path for prefix, r in _flatten(public.routes) if isinstance(r, APIRoute)
    }
    admin_paths = {p for p, _ in admin_routes(admin_client)}
    assert public_paths and admin_paths
    shared = public_paths & admin_paths
    assert shared <= {"/"}, shared  # "/" exists on both, with different content
    with TestClient(public, base_url="http://127.0.0.1:8000") as pub:
        for path in sorted(admin_paths - shared):
            for method in ("GET", "POST"):
                r = pub.request(method, _concrete(path))
                assert r.status_code == 404, (method, path, r.status_code)
        for path in ("/login", "/static/htmx.min.js", "/static/anything.css"):
            assert pub.get(path).status_code == 404, path
        root = pub.get("/")
        assert "Yönetim" not in root.text and "<html" not in root.text.lower()
    for path in sorted(public_paths - shared):
        for method in ("GET", "POST"):
            r = admin_client.request(method, _concrete(path))
            assert r.status_code == 404, (method, path, r.status_code)


# ------------------------------------------------------------------ csrf, origin, session


def test_every_admin_post_requires_csrf_and_origin(logged_in):
    posts = [(p, m) for p, m in admin_routes(logged_in) if "POST" in m]
    paths = {p for p, _ in posts}
    assert {"/login", "/logout", "/reload-env", "/connections", "/connections/{cid}",
            "/connections/{cid}/test", "/features/{feature}", "/features/{feature}/test",
            "/settings", "/connections/{cid}/delete", "/connections/{cid}/remove-key",
            "/connections/{cid}/takeover"} <= paths
    for path, _methods in posts:
        for cid in (STORE_CID, ENV_CID):
            url = fill(path, cid)
            # no CSRF token (valid origin)
            r = logged_in.post(url, data={}, follow_redirects=False)
            assert r.status_code == 403, ("no csrf", url, r.status_code)
            r = logged_in.post(url, data={}, headers={"HX-Request": "true"},
                               follow_redirects=False)
            assert r.status_code == 403, ("no csrf hx", url, r.status_code)
            # wrong CSRF token
            r = logged_in.post(url, data={"csrf_token": "wrong"}, follow_redirects=False)
            assert r.status_code == 403, ("bad csrf", url, r.status_code)
            # valid CSRF, foreign / missing / null origin
            for origin in ("http://evil.test", "null", "http://127.0.0.1:8001.evil.test"):
                r = logged_in.post(url, data={"csrf_token": logged_in.csrf_token},
                                   headers={"Origin": origin}, follow_redirects=False)
                assert r.status_code == 403, ("origin", origin, url, r.status_code)
            r = logged_in.post(
                url, data={"csrf_token": logged_in.csrf_token},
                headers={"Origin": ""}, follow_redirects=False,
            )
            assert r.status_code == 403, ("empty origin", url, r.status_code)
    # Positive control: a valid token plus a matching Origin is accepted (not 403).
    ok = logged_in.post(
        "/settings", data={"csrf_token": logged_in.csrf_token}, follow_redirects=False
    )
    assert ok.status_code != 403, ok.status_code
    # The session survived every rejected request.
    assert logged_in.get("/", follow_redirects=False).status_code == 200


def test_every_admin_page_requires_session(admin_client):
    gets = [(p, m) for p, m in admin_routes(admin_client) if "GET" in m and p != "/login"]
    assert {p for p, _ in gets} >= {"/", "/connections", "/connections/{cid}", "/features",
                                    "/settings", "/ocr", "/history", "/connections/new"}
    for path, _methods in gets:
        for cid in (STORE_CID, ENV_CID):
            url = fill(path, cid)
            r = admin_client.get(url, follow_redirects=False)
            assert r.status_code == 303, (url, r.status_code)
            assert r.headers["location"] == "/login", url
            r = admin_client.get(url, headers={"HX-Request": "true"}, follow_redirects=False)
            assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login", url
    # State-changing routes are guarded too, not only pages.
    for path, methods in admin_routes(admin_client):
        if "POST" in methods and path not in ("/login",):
            r = admin_client.post(fill(path, ENV_CID), data={}, follow_redirects=False)
            assert r.status_code in (303, 403), (path, r.status_code)
            assert r.status_code != 200
    assert admin_client.get("/login").status_code == 200
    assert FEATURE_ORDER  # imported for the fill() feature key
