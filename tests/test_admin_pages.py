import re

import pytest

from app.admin.forms import parse_route_form, parse_settings_form
from app.admin.views import source_badge
from app.changes import CLEAR

SENTINEL = "SENTINEL-KEY-DO-NOT-RENDER"
FEATURES = (
    "chat", "chat.reasoning", "embeddings", "transcription", "image",
    "ocr.engine", "ocr.extract.invoice",
)


@pytest.fixture(autouse=True)
def _forget_pasted_keys():
    yield
    from app import changes, scrub

    changes._pasted.clear()
    scrub.unregister_secrets(changes._pasted_owner)


def post(client, url, data=None, **kw):
    body = {"csrf_token": client.csrf_token, **(data or {})}
    return client.post(url, data=body, follow_redirects=False, **kw)


def cfg(client):
    return client.registry.config


def make_conn(client, cid="c1", **extra):
    data = {"id": cid, "kind": "openai_compatible", "display_name": "Deneme",
            "base_url": "https://one.test/v1", "enabled": "on", **extra}
    r = post(client, "/connections", data)
    assert r.status_code == 303, r.text
    return r


def enable_embeddings(client, **extra):
    data = {"model": "emb-a", "enabled": "on", "confirm_embeddings_change": "1", **extra}
    r = post(client, "/features/embeddings", data)
    assert r.status_code == 200, r.text
    assert cfg(client).routes["embeddings"].model == "emb-a"


def test_overview_shows_every_feature_with_badges(logged_in):
    r = logged_in.get("/")
    assert r.status_code == 200
    for feature in FEATURES:
        assert feature in r.text
    assert "ortam" in r.text and "varsayılan" in r.text
    assert f"Nesil {logged_in.registry.generation}" in r.text
    assert "Ana anahtar bulunamadı" not in r.text


def test_overview_banner_when_master_key_missing(logged_in_no_key):
    assert "Ana anahtar" in logged_in_no_key.get("/").text


def test_create_connection_and_route_applies_immediately(logged_in):
    make_conn(logged_in)
    r = post(logged_in, "/features/chat", {"connection_id": "c1", "model": "m2"})
    assert r.status_code == 200, r.text
    assert cfg(logged_in).routes["chat"].model == "m2"
    assert cfg(logged_in).routes["chat"].connection_id == "c1"


def test_empty_input_clears_override(logged_in):
    post(logged_in, "/features/chat", {"model": "m2"})
    assert cfg(logged_in).sources["routes.chat.model"].source == "store"
    post(logged_in, "/features/chat", {"model": ""})
    assert cfg(logged_in).sources["routes.chat.model"].source in ("env", "default")
    assert cfg(logged_in).routes["chat"].model != "m2"


def test_tristate_enabled(logged_in):
    post(logged_in, "/features/transcription", {"enabled": "on"})
    assert cfg(logged_in).routes["transcription"].enabled is True
    assert cfg(logged_in).sources["routes.transcription.enabled"].source == "store"
    post(logged_in, "/features/transcription", {"enabled": "off"})
    assert cfg(logged_in).routes["transcription"].enabled is False
    post(logged_in, "/features/transcription", {"enabled": "inherit"})
    assert cfg(logged_in).sources["routes.transcription.enabled"].source != "store"


def test_key_input_always_empty_and_status_line(logged_in):
    r = make_conn(logged_in, api_key=f"  {SENTINEL}\n")
    assert SENTINEL not in r.text
    page = logged_in.get("/connections/c1")
    assert re.search(r'name="api_key"[^>]*value=""|value=""[^>]*name="api_key"', page.text)
    assert "Anahtar kayıtlı" in page.text
    assert SENTINEL not in page.text
    assert cfg(logged_in).connections["c1"].api_key.get_secret_value() == SENTINEL
    for url in ("/", "/connections", "/features", "/ocr", "/settings"):
        assert SENTINEL not in logged_in.get(url).text
    r = post(logged_in, "/connections/c1", {"kind": "openai_compatible",
             "base_url": "https://one.test/v1", "enabled": "on", "api_key": "  "})
    assert cfg(logged_in).connections["c1"].api_key.get_secret_value() == SENTINEL  # unchanged


def test_remove_key_falls_back(logged_in):
    r = post(logged_in, "/connections/env:text/takeover", {"new_id": "t", "copy_key": "1"})
    assert r.status_code in (200, 303), r.text
    assert cfg(logged_in).sources["connections.t.api_key"].source == "store"
    post(logged_in, "/connections/t/remove-key")
    assert cfg(logged_in).sources["connections.t.api_key"].source != "store"
    assert cfg(logged_in).connections["t"].api_key.get_secret_value() == "test-key"


def test_delete_connection_in_use_refused(logged_in):
    make_conn(logged_in)
    post(logged_in, "/features/chat", {"connection_id": "c1"})
    r = post(logged_in, "/connections/c1/delete")
    assert "kullanılıyor" in r.text
    assert re.search(r'name="enabled"[^>]*checked', r.text)  # form must not lose "Etkin"
    assert "c1" in cfg(logged_in).connections
    post(logged_in, "/features/chat", {"connection_id": ""})
    r = post(logged_in, "/connections/c1/delete")
    assert r.status_code in (200, 303)
    assert "c1" not in cfg(logged_in).connections


def test_remove_key_error_keeps_enabled_checked(logged_in, monkeypatch):
    from app.registry import ApplyResult

    make_conn(logged_in)

    async def refuse(ops, ctx):
        return ApplyResult(False, ["Reddedildi (deneme)."], None)

    monkeypatch.setattr(logged_in.registry, "apply", refuse)
    r = post(logged_in, "/connections/c1/remove-key")
    assert r.status_code == 422 and "Reddedildi (deneme)." in r.text  # real error path
    assert re.search(r'name="enabled"[^>]*checked', r.text)


def test_env_connection_not_editable(logged_in):
    data = {"kind": "openai", "enabled": "on"}
    assert post(logged_in, "/connections/env:text", data).status_code in (404, 405)
    assert post(logged_in, "/connections/env:text/delete").status_code in (404, 405)
    assert post(logged_in, "/connections/env:text/remove-key").status_code in (404, 405)
    assert logged_in.get("/connections/env:text").status_code == 200


def test_take_over_without_key_copy(logged_in):
    r = post(logged_in, "/connections/env:text/takeover", {"new_id": "text-panel"})
    assert r.status_code in (200, 303), r.text
    conn = cfg(logged_in).connections["text-panel"]
    assert conn.origin == "store" and conn.env_fallback == "env:text"
    assert cfg(logged_in).sources["connections.text-panel.api_key"].source in ("env", "file")
    assert cfg(logged_in).routes["chat"].connection_id == "text-panel"


def test_take_over_with_key_copy(logged_in, store):
    post(logged_in, "/connections/env:text/takeover", {"new_id": "text-panel", "copy_key": "1"})
    assert cfg(logged_in).sources["connections.text-panel.api_key"].source == "store"
    keys = [c for e in store.list_audit(1) for c in e.changes if c.get("field") == "api_key"]
    assert {"field": "api_key", "change": "set", "via": "takeover"} in keys
    assert "test-key" not in repr([e.changes for e in store.list_audit(1)])


def test_take_over_copy_key_without_key_is_reported(logged_in):
    r = post(logged_in, "/connections/env:datalab/takeover", {"new_id": "dl", "copy_key": "1"})
    assert r.status_code in (200, 422)
    assert "Kopyalanacak anahtar yok" in r.text
    assert "dl" not in cfg(logged_in).connections


def test_embeddings_model_change_requires_confirmation(logged_in):
    before = cfg(logged_in).routes["embeddings"]
    r = post(logged_in, "/features/embeddings", {"model": "emb-a", "enabled": "on"})
    assert r.status_code == 200
    assert "confirm_embeddings_change" in r.text and "vektör" in r.text
    assert cfg(logged_in).routes["embeddings"] == before
    enable_embeddings(logged_in)


def test_take_over_embeddings_does_not_trigger_guard(logged_in):
    enable_embeddings(logged_in)
    r = post(logged_in, "/connections/env:embeddings/takeover", {"new_id": "emb-panel"})
    assert r.status_code in (200, 303), r.text
    assert "confirm_embeddings_change" not in r.text
    assert cfg(logged_in).routes["embeddings"].connection_id == "emb-panel"


def test_store_connection_base_url_change_triggers_guard(logged_in):
    make_conn(logged_in)
    enable_embeddings(logged_in, connection_id="c1")
    assert cfg(logged_in).connections["c1"].base_url == "https://one.test/v1"
    form = {"kind": "openai_compatible", "enabled": "on", "base_url": "https://two.test/v1"}
    r = post(logged_in, "/connections/c1", form)
    assert "confirm_embeddings_change" in r.text
    assert cfg(logged_in).connections["c1"].base_url == "https://one.test/v1"
    r = post(logged_in, "/connections/c1", {**form, "confirm_embeddings_change": "1"})
    assert r.status_code in (200, 303)
    assert cfg(logged_in).connections["c1"].base_url == "https://two.test/v1"


def test_validation_error_shown_in_turkish(logged_in):
    before = cfg(logged_in).routes["chat"]
    r = post(logged_in, "/features/chat", {"param_temperature": "3"})
    assert r.status_code in (200, 422)
    assert "geçersiz" in r.text
    assert cfg(logged_in).routes["chat"] == before
    r = post(logged_in, "/features/chat", {"param_temperature": "abc"})
    assert "geçerli bir sayı" in r.text


def test_errors_are_escaped_and_never_echo_keys(logged_in):
    r = post(logged_in, "/connections", {"id": "<b>bad", "kind": "openai", "api_key": SENTINEL,
                                         "display_name": "<i>x</i>", "enabled": "on"})
    assert r.status_code in (200, 422)
    assert "<b>bad" not in r.text and SENTINEL not in r.text
    assert "&lt;b&gt;bad" in r.text or "kimliği" in r.text


def test_htmx_returns_partial_section(logged_in):
    r = post(logged_in, "/features/chat", {"model": "m3"}, headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "<html" not in r.text and 'id="route-chat"' in r.text


def test_settings_page_round_trip(logged_in):
    r = post(logged_in, "/settings", {"request_timeout_seconds": "45", "callback_retries": "2",
                                      "allow_inline_images": "on"})
    assert r.status_code == 200, r.text
    assert cfg(logged_in).globals.request_timeout_seconds == 45
    assert cfg(logged_in).globals.callback_retries == 2
    assert 'value="45' in logged_in.get("/settings").text
    post(logged_in, "/settings", {"request_timeout_seconds": "", "callback_retries": "",
                                  "allow_inline_images": "inherit"})
    assert cfg(logged_in).sources["globals.request_timeout_seconds"].source != "store"
    assert cfg(logged_in).sources["globals.allow_inline_images"].source != "store"


def test_reload_env_button(logged_in):
    assert 'action="/reload-env"' in logged_in.get("/").text
    before = logged_in.registry.generation
    r = post(logged_in, "/reload-env", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "yeniden okundu" in r.text
    assert logged_in.registry.generation == before + 1


def test_every_page_renders_turkish_title(logged_in):
    expected = {"/": "Genel bakış", "/connections": "Bağlantılar",
                "/connections/new": "Yeni bağlantı", "/features": "Özellikler",
                "/ocr": "OCR", "/settings": "Ayarlar"}
    for url, title in expected.items():
        r = logged_in.get(url)
        assert r.status_code == 200, url
        assert f"<title>{title}" in r.text, url


def test_source_badge_renders_names_and_via():
    from app.runtime_config import ValueSource

    assert "panel" in source_badge(ValueSource(source="store"))
    assert "ortam" in source_badge(ValueSource(source="env"))
    assert "dosya" in source_badge(ValueSource(source="file"))
    assert "varsayılan" in source_badge(ValueSource(source="default"))
    html = source_badge(ValueSource(source="env", via="<x>"))
    assert "←" in html and "&lt;x&gt;" in html


def test_parse_route_form():
    out = parse_route_form({"connection_id": "", "model": " m ", "enabled": "inherit",
                            "param_temperature": "0.5", "param_max_tokens": ""}, "chat")
    assert out["connection_id"] is CLEAR and out["model"] == "m" and out["enabled"] is CLEAR
    assert out["params"] == {"temperature": 0.5, "max_tokens": CLEAR}
    out = parse_route_form({"enabled": "on", "param_allow_truncate": "off"}, "embeddings")
    assert out["enabled"] is True and out["params"] == {"allow_truncate": False}
    assert parse_route_form({}, "chat")["enabled"] is None


def test_parse_settings_form():
    out = parse_settings_form({"callback_retries": "3", "odoo_webhook_base_url": "",
                               "ocr_webhook_enabled": "on", "unknown": "x"})
    assert out == {"callback_retries": 3, "odoo_webhook_base_url": CLEAR,
                   "ocr_webhook_enabled": True}
