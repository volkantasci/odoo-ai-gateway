import json
import re

import httpx
import pytest

from app import scrub
from app.admin.conntest import (
    TestTarget,
    run_test,
    target_for_connection,
    target_for_feature,
)
from app.runtime_config import ConnectionConfig

SENTINEL = "SENTINEL-KEY-DO-NOT-RENDER"

@pytest.fixture(autouse=True)
def _forget_pasted_keys():
    yield
    from app import changes

    changes._pasted.clear()
    scrub.unregister_secrets(changes._pasted_owner)


def conn(kind="openai_compatible", base_url="https://p.test/v1", key=SENTINEL):
    return ConnectionConfig(
        id="c", kind=kind, display_name="c", base_url=base_url, api_key=key,
        key_file=None, openrouter_referer=None, openrouter_title=None, enabled=True,
        origin="store", env_fallback=None, send_openrouter_headers=False,
    )


def target(kind, *, model="m", dimensions=None, **kw):
    return TestTarget(kind, conn(**kw), model, dimensions, 5.0)


def transport(handler):
    return httpx.MockTransport(handler)


async def test_chat_test_sends_one_token_request():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"choices": []})

    result = await run_test(target("chat"), transport=transport(handler))
    assert result.ok and result.status == 200
    req = seen[0]
    assert req.method == "POST" and str(req.url) == "https://p.test/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {SENTINEL}"
    body = json.loads(req.content)
    assert body["max_tokens"] == 1 and body["model"] == "m"


async def test_embeddings_test_checks_dimension():
    def make(n):
        return transport(lambda r: httpx.Response(200, json={"data": [{"embedding": [0.0] * n}]}))

    ok = await run_test(target("embeddings", dimensions=1536), transport=make(1536))
    assert ok.ok
    bad = await run_test(target("embeddings", dimensions=1536), transport=make(1024))
    assert not bad.ok
    assert "1536" in bad.message and "1024" in bad.message


async def test_models_test_for_transcription():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    result = await run_test(target("models"), transport=transport(handler))
    assert result.ok
    assert seen[0].method == "GET" and str(seen[0].url) == "https://p.test/v1/models"


@pytest.mark.parametrize(
    "status,ok", [(404, True), (400, True), (401, False), (403, False), (500, False)]
)
async def test_datalab_test_status_mapping(status, ok):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, json={})

    t = TestTarget("datalab", conn(kind="datalab", base_url="https://dl.test"), None, None, 5.0)
    result = await run_test(t, transport=transport(handler))
    assert result.ok is ok and result.status == status
    assert seen[0].method == "GET"
    assert str(seen[0].url) == "https://dl.test/api/v1/convert/" + "0" * 32
    assert seen[0].headers["x-api-key"] == SENTINEL
    assert "authorization" not in seen[0].headers


async def test_raw_body_never_returned():
    body = f"{SENTINEL} detail secretbody"
    result = await run_test(
        target("chat"), transport=transport(lambda r: httpx.Response(401, text=body))
    )
    assert not result.ok and result.status == 401
    assert SENTINEL not in result.message and "secretbody" not in result.message
    assert len(result.message) <= 200


async def test_timeout_reports_turkish_message():
    def handler(request):
        raise httpx.ReadTimeout(f"timed out https://p.test/?key={SENTINEL}")

    result = await run_test(target("chat"), transport=transport(handler))
    assert not result.ok and result.status is None
    assert "Zaman aşımı" in result.message
    assert SENTINEL not in result.message


async def test_exception_text_never_reaches_message():
    def handler(request):
        raise httpx.ConnectError(f"boom https://x.test/{SENTINEL}")

    result = await run_test(target("chat"), transport=transport(handler))
    assert not result.ok
    assert "boom" not in result.message and SENTINEL not in result.message


async def test_candidate_key_is_scrubbed_then_unregistered():
    candidate = "cand-" + "k" * 20

    def handler(request):
        # Even if a message were to contain the key, scrub is active during the run.
        assert scrub.scrub(f"x {candidate}") == "x ***"
        return httpx.Response(200, json={})

    await run_test(target("chat", key=candidate), transport=transport(handler))
    assert scrub.scrub(f"x {candidate}") == f"x {candidate}"


def test_targets_from_config(logged_in):
    config = logged_in.registry.config
    chat = target_for_feature(config, "chat")
    assert chat.kind == "chat" and chat.connection.id == config.routes["chat"].connection_id
    assert chat.timeout <= 30
    assert target_for_feature(config, "ocr.engine").kind == "datalab"
    assert target_for_feature(config, "transcription").kind == "models"
    assert target_for_feature(config, "embeddings").kind == "embeddings"
    assert target_for_connection(config, "env:datalab").kind == "datalab"
    assert target_for_connection(config, "env:text").kind == "models"


# ---------------------------------------------------------------- routes


def post(client, url, data=None, **kw):
    return client.post(
        url, data={"csrf_token": client.csrf_token, **(data or {})},
        follow_redirects=False, **kw,
    )


def make_conn(client, cid="c", **extra):
    data = {"id": cid, "kind": "openai_compatible", "display_name": "Deneme",
            "base_url": "https://one.test/v1", "enabled": "on", "api_key": SENTINEL, **extra}
    assert post(client, "/connections", data).status_code == 303


def serve(client, status=200, body=None):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, json=body if body is not None else {})

    client.app.state.test_transport = httpx.MockTransport(handler)
    return seen


def test_candidate_form_values_are_tested_not_saved(logged_in, store):
    make_conn(logged_in)
    before = store.snapshot()
    seen = serve(logged_in)
    r = post(logged_in, "/connections/c/test",
             {"kind": "openai_compatible", "base_url": "https://other.test/v9",
              "api_key": "cand-" + "z" * 20}, headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text
    assert str(seen[0].url) == "https://other.test/v9/models"
    assert seen[0].headers["authorization"] == "Bearer cand-" + "z" * 20
    assert "z" * 20 not in r.text
    after = store.snapshot()
    assert after == before
    assert logged_in.registry.config.connections["c"].base_url == "https://one.test/v1"
    assert "c" not in logged_in.app.state.last_results  # candidate result is not recorded


def test_saved_connection_test_uses_saved_values(logged_in):
    make_conn(logged_in)
    seen = serve(logged_in)
    r = post(logged_in, "/connections/c/test", headers={"HX-Request": "true"})
    assert str(seen[0].url) == "https://one.test/v1/models"
    assert seen[0].headers["authorization"] == f"Bearer {SENTINEL}"
    assert "Bağlantı başarılı" in r.text
    assert logged_in.app.state.last_results["c"].ok


def test_feature_test_runs_chat_request(logged_in):
    make_conn(logged_in)
    post(logged_in, "/features/chat", {"connection_id": "c", "model": "mm"})
    seen = serve(logged_in)
    r = post(logged_in, "/features/chat/test", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert str(seen[0].url) == "https://one.test/v1/chat/completions"
    assert json.loads(seen[0].content)["model"] == "mm"
    assert logged_in.app.state.last_results["c"].ok
    assert post(logged_in, "/features/nope/test").status_code == 404


def test_unknown_connection_test_is_404(logged_in):
    serve(logged_in)
    assert post(logged_in, "/connections/nope/test").status_code == 404


def test_test_is_audited_with_result_only(logged_in, store):
    make_conn(logged_in)
    serve(logged_in, 401, {"error": SENTINEL + " bodytext"})
    cand = "cand-" + "q" * 20
    post(logged_in, "/connections/c/test",
         {"base_url": "https://x.test/v1", "api_key": cand}, headers={"HX-Request": "true"})
    entries = [e for e in store.list_audit(1) if e.action == "connection_test"]
    assert len(entries) == 1
    e = entries[0]
    assert e.entity == "connection" and e.entity_id == "c" and e.outcome == "failed"
    dump = repr(e)
    for forbidden in (SENTINEL, cand, "bodytext", "x.test"):
        assert forbidden not in dump
    assert any(c.get("status") == 401 for c in e.changes)


def test_test_requires_session_csrf_and_origin(admin_client):
    r = admin_client.post("/connections/env:text/test", data={}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)


def test_test_rejects_missing_csrf_and_foreign_origin(logged_in):
    serve(logged_in)
    r = logged_in.post("/connections/env:text/test", data={}, follow_redirects=False)
    assert r.status_code == 403
    r = logged_in.post(
        "/connections/env:text/test", data={"csrf_token": logged_in.csrf_token},
        headers={"Origin": "http://evil.test"}, follow_redirects=False,
    )
    assert r.status_code == 403


def test_overview_shows_last_test_result(logged_in):
    make_conn(logged_in)
    assert "Henüz sınanmadı" in logged_in.get("/").text
    serve(logged_in, 403)
    post(logged_in, "/connections/c/test", headers={"HX-Request": "true"})
    page = logged_in.get("/").text
    assert "HTTP 403" in page
    assert SENTINEL not in page


# ---------------------------------------------------------------- history


def test_history_shows_old_and_new_values_and_key_changes(logged_in):
    make_conn(logged_in, api_key="")
    post(logged_in, "/features/chat", {"connection_id": "c", "model": "model-old"})
    post(logged_in, "/features/chat", {"connection_id": "c", "model": "model-new"})
    post(logged_in, "/connections/c", {"kind": "openai_compatible", "enabled": "on",
                                       "base_url": "https://one.test/v1", "api_key": SENTINEL})
    page = logged_in.get("/history").text
    assert "model" in page and "model-old" in page and "model-new" in page
    assert "api_key" in page and "set" in page
    assert SENTINEL not in page


def test_history_pagination(logged_in, store):
    from app.store import AuditEntry

    for i in range(120):
        store.append_audit(AuditEntry(
            f"2026-01-01T00:00:{i % 60:02d}Z", "admin", "1.1.1.1", f"act{i:03d}",
            "config", None, [], "ok"))
    p1 = logged_in.get("/history").text
    p3 = logged_in.get("/history?page=3").text
    assert "act119" in p1 and "act000" not in p1
    assert "act000" in p3 and "act119" not in p3
    assert 'href="/history?page=2"' in p1
    assert logged_in.get("/history?page=abc").status_code == 200
    assert logged_in.get("/history?page=9999").status_code == 200
    for weird in ("²", "١", "9" * 5000, "-1", "0"):
        assert logged_in.get("/history", params={"page": weird}).status_code == 200, weird
    assert re.search(r"Sayfa 1 / \d+", p1)


def test_unsaved_connection_test_with_no_connections(logged_in, monkeypatch):
    seen = serve(logged_in)
    empty = logged_in.registry.config.model_copy(update={"connections": {}})
    monkeypatch.setattr(type(logged_in.registry), "config", property(lambda self: empty))
    r = post(logged_in, "/connections/fresh/test",
             {"kind": "openai_compatible", "base_url": "https://n.test/v1"},
             headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text
    assert str(seen[0].url) == "https://n.test/v1/models"
