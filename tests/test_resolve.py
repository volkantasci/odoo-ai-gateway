import pytest

from app.config import Settings
from app.resolve import as_runtime_config, env_connections, resolve
from app.runtime_config import FEATURE_PARAMS, ValueSource
from tests.test_parity import make_settings


def _plain(**kw) -> Settings:
    kw.setdefault("api_key", "a")
    kw.setdefault("api_key_file", None)
    return Settings(_env_file=None, **kw)


def test_env_connections_match_settings_properties(tmp_path):
    s = make_settings("example", tmp_path)
    conns = env_connections(s)
    assert set(conns) == {
        "env:text",
        "env:embeddings",
        "env:transcription",
        "env:image",
        "env:datalab",
    }
    pairs = {
        "env:text": (s.chat_base_url, s.chat_api_key),
        "env:embeddings": (s.embeddings_base_url_effective, s.embeddings_api_key_effective),
        "env:transcription": (s.transcription_base_url, s.transcription_api_key_effective),
        "env:image": (s.image_base_url, s.image_api_key_effective),
        "env:datalab": (s.datalab_base_url, s.datalab_key),
    }
    for cid, (base_url, key) in pairs.items():
        assert conns[cid].base_url == base_url.rstrip("/"), cid
        got = conns[cid].api_key
        assert (got.get_secret_value() if got else None) == key, cid
        assert conns[cid].origin == "env"
        assert conns[cid].enabled is True
    assert conns["env:text"].kind == "deepseek"
    assert conns["env:embeddings"].kind == "openrouter"
    assert conns["env:datalab"].kind == "datalab"


def test_sources_env_file_default(tmp_path):
    s = make_settings("example", tmp_path)
    src = resolve(s).config.sources
    assert src["connections.env:text.api_key"].source == "env"
    assert src["connections.env:embeddings.api_key"].source == "file"
    assert src["connections.env:datalab.api_key"].source == "env"
    assert src["routes.chat.model"].source == "env"

    s2 = _plain()
    src2 = resolve(s2).config.sources
    assert src2["routes.chat.model"].source == "default"
    assert src2["routes.chat.params.temperature"].source == "default"
    assert src2["globals.request_timeout_seconds"].source == "default"
    assert src2["connections.env:text.base_url"].source == "default"

    s3 = _plain(provider="openrouter", embeddings_enabled=True)
    src3 = resolve(s3).config.sources
    assert src3["connections.env:embeddings.api_key"] == ValueSource(source="env", via="env:text")
    assert src3["connections.env:embeddings.base_url"].via == "env:text"


def test_direct_key_beats_file(tmp_path):
    f = tmp_path / "k"
    f.write_text("b\n", encoding="utf-8")
    s = _plain(api_key="a", api_key_file=str(f))
    cfg = resolve(s).config
    assert cfg.connection("chat").api_key.get_secret_value() == "a"
    assert cfg.sources["connections.env:text.api_key"].source == "env"


def test_invoice_model_falls_back_to_chat_model():
    cfg = resolve(_plain()).config
    route = cfg.routes["ocr.extract.invoice"]
    assert route.model == "deepseek/deepseek-v4.1-flash-1214"
    assert cfg.sources["routes.ocr.extract.invoice.model"].via == "routes.chat.model"
    cfg = resolve(_plain(invoice_extraction_model="m2")).config
    assert cfg.routes["ocr.extract.invoice"].model == "m2"
    assert cfg.sources["routes.ocr.extract.invoice.model"] == ValueSource(source="env")


def test_custom_provider_without_base_url_is_an_error():
    s = Settings(_env_file=None, provider="custom", api_key="x", api_key_file=None)
    result = resolve(s)
    assert result.config is None
    assert any("AI_BASE_URL" in e for e in result.errors)
    with pytest.raises(ValueError, match="AI_BASE_URL"):
        as_runtime_config(s)


def test_disabled_route_without_base_url_is_not_an_error():
    s = _plain(embeddings_enabled=False, embeddings_provider="custom")
    assert resolve(s).errors == []
    s = _plain(embeddings_enabled=True, embeddings_provider="custom")
    assert any("EMBEDDINGS_BASE_URL" in e for e in resolve(s).errors)


def test_image_connection_never_sends_openrouter_headers():
    s = _plain(
        image_generation_enabled=True,
        image_provider="openrouter",
        image_api_key="k",
        openrouter_referer="https://r.test",
        openrouter_title="T",
    )
    conns = env_connections(s)
    assert conns["env:image"].extra_headers() == {}
    assert conns["env:image"].send_openrouter_headers is False


def test_openrouter_headers_only_for_openrouter_kinds():
    s = _plain(provider="openrouter", openrouter_referer="https://r.test", openrouter_title="T")
    conns = env_connections(s)
    assert conns["env:text"].extra_headers() == {
        "HTTP-Referer": "https://r.test",
        "X-OpenRouter-Title": "T",
    }
    assert env_connections(_plain())["env:text"].extra_headers() == {}


def test_secrets_lists_every_resolved_key(tmp_path):
    cfg = resolve(make_settings("example", tmp_path)).config
    assert cfg.secrets() == {"k-text", "k-or", "k-dl"}
    assert "k-text" not in repr(cfg)


def test_routes_and_feature_params_cover_the_seven_features():
    cfg = resolve(_plain()).config
    assert set(cfg.routes) == set(FEATURE_PARAMS) == {
        "chat",
        "chat.reasoning",
        "embeddings",
        "transcription",
        "image",
        "ocr.engine",
        "ocr.extract.invoice",
    }
    assert cfg.routes["chat.reasoning"].enabled is True
    assert cfg.routes["chat.reasoning"].connection_id == "env:text"
    assert cfg.chat_params().retries == 3
    assert cfg.embeddings_params().dimensions == 1536
    assert cfg.ocr_engine_params().mode == "balanced"
    assert cfg.invoice_params().max_tokens == 12000
    off = resolve(_plain(text_reasoning_model=None)).config
    assert off.routes["chat.reasoning"].enabled is False


# ---------------------------------------------------------------- store layer
from dataclasses import replace  # noqa: E402

from app.crypto import Keyring, connection_aad  # noqa: E402
from app.runtime_config import StoreConnection, StoreRoute, StoreSnapshot  # noqa: E402

NOW = "2026-11-07T10:00:00Z"


def sconn(cid="c1", kind="openrouter", *, key=None, keyring=None, **kw):
    base = dict(
        id=cid, kind=kind, display_name=None, base_url=None, openrouter_referer=None,
        openrouter_title=None, env_fallback=None, api_key_ct=None, api_key_nonce=None,
        api_key_kid=None, api_key_set_at=None, enabled=True, created_at=NOW, updated_at=NOW,
    )
    base.update(kw)
    if key is not None:
        enc = keyring.encrypt(key, connection_aad(cid))
        base.update(api_key_ct=enc.ciphertext, api_key_nonce=enc.nonce, api_key_kid=enc.kid)
    return StoreConnection(**base)


def sroute(feature="chat", **kw):
    base = dict(feature=feature, connection_id=None, model=None, enabled=None, params={},
                updated_at=NOW)
    base.update(kw)
    return StoreRoute(**base)


def ssnap(conns=(), routes=(), settings=None):
    return StoreSnapshot(
        connections={c.id: c for c in conns}, routes={r.feature: r for r in routes},
        settings=settings or {}, config_version=1,
    )


@pytest.fixture
def kr(master_key_file):
    return Keyring.load(master_key_file, None)


@pytest.mark.parametrize(
    "store_value,env_value,file_value,expected,source",
    [
        ("s", "e", "f", "s", "store"),
        (None, "e", "f", "e", "env"),
        (None, None, "f", "f", "file"),
        (None, None, None, None, "default"),
    ],
)
def test_key_precedence_through_env_fallback(
    tmp_path, kr, store_value, env_value, file_value, expected, source
):
    kw = {"api_key": env_value, "api_key_file": None}
    if file_value:
        f = tmp_path / "k"
        f.write_text(file_value + "\n", encoding="utf-8")
        kw["api_key_file"] = str(f)
    s = Settings(_env_file=None, **kw)
    snap = ssnap(
        [sconn("c1", "deepseek", key=store_value, keyring=kr, env_fallback="env:text")],
        [sroute("chat", connection_id="c1")],
    )
    cfg = resolve(s, snap, kr).config
    key = cfg.connections["c1"].api_key
    assert (key.get_secret_value() if key else None) == expected
    assert cfg.sources["connections.c1.api_key"].source == source
    if source in ("env", "file"):
        assert cfg.sources["connections.c1.api_key"].via == "env:text"
    assert cfg.connection("chat").id == "c1"


def test_route_model_override_and_clear(kr):
    s = _plain()
    snap = ssnap([sconn(kind="deepseek")], [sroute("chat", model="big", connection_id="c1")])
    cfg = resolve(s, snap, kr).config
    assert cfg.routes["chat"].model == "big"
    assert cfg.sources["routes.chat.model"].source == "store"
    # followers follow the chat connection and the extraction model follows the chat model
    assert cfg.routes["ocr.extract.invoice"].connection_id == "c1"
    assert cfg.routes["chat.reasoning"].connection_id == "c1"
    assert cfg.routes["ocr.extract.invoice"].model == "big"
    assert cfg.sources["routes.ocr.extract.invoice.model"] == ValueSource(
        source="store", via="routes.chat.model"
    )
    cleared = ssnap([sconn(kind="deepseek")], [sroute("chat", connection_id="c1")])
    cfg = resolve(s, cleared, kr).config
    assert cfg.routes["chat"].model == "deepseek/deepseek-v4.1-flash-1214"
    assert cfg.sources["routes.chat.model"].source == "default"
    s2 = _plain(text_model="env-model")
    cfg = resolve(s2, cleared, kr).config
    assert cfg.routes["chat"].model == "env-model"
    assert cfg.sources["routes.chat.model"].source == "env"


def test_param_override_is_per_param(kr):
    s = _plain(embeddings_enabled=True, embeddings_allow_truncate=True)
    snap = ssnap(routes=[sroute("embeddings", params={"dimensions": 768})])
    cfg = resolve(s, snap, kr).config
    p = cfg.embeddings_params()
    assert p.dimensions == 768 and p.allow_truncate is True
    assert cfg.sources["routes.embeddings.params.dimensions"].source == "store"
    assert cfg.sources["routes.embeddings.params.allow_truncate"].source == "env"


def test_store_settings_override_globals(kr):
    cfg = resolve(_plain(), ssnap(settings={"callback_retries": 5}), kr).config
    assert cfg.globals.callback_retries == 5
    assert cfg.sources["globals.callback_retries"].source == "store"
    assert cfg.sources["globals.request_timeout_seconds"].source == "default"


def test_store_connection_without_fallback_uses_builtin_url(kr):
    snap = ssnap([sconn("c1", "openrouter")], [sroute("chat", connection_id="c1")])
    cfg = resolve(_plain(), snap, kr).config
    conn = cfg.connections["c1"]
    assert conn.base_url == "https://openrouter.ai/api/v1"
    assert conn.api_key is None and conn.origin == "store"
    assert cfg.sources["connections.c1.base_url"].source == "default"
    assert conn.extra_headers() == {}
    snap = ssnap(
        [sconn("c1", "openrouter", base_url="https://x.test/v1/", openrouter_title="T")],
        [sroute("chat", connection_id="c1")],
    )
    conn = resolve(_plain(), snap, kr).config.connections["c1"]
    assert conn.base_url == "https://x.test/v1"
    assert conn.extra_headers() == {"X-OpenRouter-Title": "T"}


def test_undecryptable_key_falls_back_and_flags_unavailable(kr, tmp_path):
    other_path = tmp_path / "other.key"
    from app.crypto import generate_master_key, write_secret_file

    write_secret_file(str(other_path), generate_master_key())
    other = Keyring.load(str(other_path), None)
    snap = ssnap(
        [sconn("c1", "deepseek", key="stored", keyring=other, env_fallback="env:text")],
        [sroute("chat", connection_id="c1")],
    )
    cfg = resolve(_plain(api_key="envkey"), snap, kr).config
    conn = cfg.connections["c1"]
    assert conn.key_unavailable is True
    assert conn.api_key.get_secret_value() == "envkey"
    # no keyring at all behaves the same
    cfg = resolve(_plain(api_key="envkey"), snap, None).config
    assert cfg.connections["c1"].key_unavailable is True
    # a corrupted ciphertext also falls back
    bad = replace(snap.connections["c1"], api_key_ct=b"junk")
    cfg = resolve(
        _plain(api_key=None), ssnap([bad], [sroute("chat", connection_id="c1")]), kr
    ).config
    assert cfg.connections["c1"].key_unavailable is True
    assert cfg.connections["c1"].api_key is None


def _errors(snap, kr, settings=None):
    result = resolve(settings or _plain(), snap, kr)
    assert result.config is None
    return " | ".join(result.errors)


def test_validation_errors(kr):
    # disabled connection on a route
    snap = ssnap([sconn(kind="deepseek", enabled=False)], [sroute("chat", connection_id="c1")])
    assert "devre dışı" in _errors(snap, kr)
    # missing connection
    assert "bulunamadı" in _errors(ssnap(routes=[sroute("chat", connection_id="nope")]), kr)
    # datalab on chat
    snap = ssnap([sconn(kind="datalab")], [sroute("chat", connection_id="c1")])
    assert "Datalab" in _errors(snap, kr)
    # non-datalab on ocr.engine
    snap = ssnap([sconn(kind="deepseek")], [sroute("ocr.engine", connection_id="c1")])
    assert "Datalab" in _errors(snap, kr)
    # openai_compatible without base_url on an enabled route
    snap = ssnap([sconn(kind="openai_compatible")], [sroute("chat", connection_id="c1")])
    assert "Temel URL" in _errors(snap, kr)
    # ...but fine on a disabled route
    snap = ssnap(
        [sconn(kind="openai_compatible")],
        [sroute("embeddings", connection_id="c1", enabled=False)],
    )
    assert resolve(_plain(), snap, kr).errors == []
    # url scheme, bad kind, bad id
    bad_url = ssnap([sconn(kind="openai_compatible", base_url="ftp://x")])
    assert "http" in _errors(bad_url, kr)
    assert "tür" in _errors(ssnap([sconn(kind="nope")]), kr)
    assert "kimliği" in _errors(ssnap([sconn("env:x", "openai")]), kr)
    assert "kimliği" in _errors(ssnap([sconn("Bad_Id", "openai")]), kr)
    # env_fallback must exist
    assert "ortam" in _errors(ssnap([sconn(kind="openai", env_fallback="env:zzz")]), kr).lower()
    # unknown feature
    assert "özellik" in _errors(ssnap(routes=[sroute("bogus")]), kr)


@pytest.mark.parametrize(
    "feature,params",
    [
        ("chat", {"temperature": 3}),
        ("chat", {"temperature": -0.1}),
        ("chat", {"temperature": True}),
        ("chat", {"max_tokens": 0}),
        ("chat", {"retries": 0}),
        ("chat", {"retries": 11}),
        ("chat", {"retries": 1.5}),
        ("chat", {"bogus": 1}),
        ("embeddings", {"dimensions": 0}),
        ("embeddings", {"allow_truncate": "yes"}),
        ("ocr.engine", {"mode": "x"}),
        ("ocr.engine", {"timeout_seconds": 0}),
        ("ocr.engine", {"poll_interval_seconds": -1}),
        ("ocr.extract.invoice", {"max_tokens": 0}),
        ("transcription", {"anything": 1}),
    ],
)
def test_param_range_errors(kr, feature, params):
    snap = ssnap(routes=[sroute(feature, params=params)])
    assert resolve(_plain(), snap, kr).config is None


def test_valid_params_accepted(kr):
    snap = ssnap(
        routes=[
            sroute("chat", params={"temperature": 2, "max_tokens": 10, "retries": 10}),
            sroute("ocr.engine", params={"mode": "accurate", "timeout_seconds": 5}),
        ]
    )
    cfg = resolve(_plain(), snap, kr).config
    assert cfg.chat_params().temperature == 2.0
    assert cfg.ocr_engine_params().mode == "accurate"


@pytest.mark.parametrize(
    "settings",
    [
        {"request_timeout_seconds": 0},
        {"connect_timeout_seconds": -1},
        {"callback_retries": 0},
        {"callback_retries": 11},
        {"callback_timeout_seconds": 0},
        {"ocr_webhook_timeout_seconds": 0},
        {"ocr_webhook_enabled": "x"},
        {"odoo_webhook_base_url": "ftp://odoo"},
        {"unknown_key": 1},
    ],
)
def test_global_setting_errors(kr, settings):
    assert resolve(_plain(), ssnap(settings=settings), kr).config is None


def test_always_on_routes_cannot_be_disabled(kr):
    for feature in ("chat", "ocr.extract.invoice"):
        snap = ssnap(routes=[sroute(feature, enabled=False)])
        assert resolve(_plain(), snap, kr).config is None


def test_reasoning_enabled_follows_stored_model(kr):
    s = _plain(text_reasoning_model=None)
    cfg = resolve(s, ssnap(routes=[sroute("chat.reasoning", model="r1")]), kr).config
    assert cfg.routes["chat.reasoning"].enabled is True
    assert cfg.routes["chat.reasoning"].model == "r1"


@pytest.mark.parametrize(
    "url",
    [
        "http://good.example:80a/v1",
        "http://host:abc",
        "https://exämple..com",
        "http://ho\tst/v1",
        "http://[::1",
        "http://host:99999",
    ],
)
def test_malformed_base_url_is_a_turkish_validation_error(kr, url):
    snap = ssnap([sconn(kind="openai_compatible", base_url=url)])
    assert "temel URL" in _errors(snap, kr)
    webhook = ssnap(settings={"odoo_webhook_base_url": url})
    assert resolve(_plain(), webhook, kr).config is None


def test_well_formed_base_urls_accepted(kr):
    for url in ("http://good.example:80/v1", "https://exämple.com/v1", "http://[::1]:8080"):
        snap = ssnap([sconn(kind="openai_compatible", base_url=url)])
        assert resolve(_plain(), snap, kr).errors == [], url


@pytest.mark.parametrize(
    "field,value",
    [
        ("openrouter_referer", "Voslo Yapay Zekâ"),
        ("openrouter_title", "Voslo Yapay Zekâ"),
        ("openrouter_title", "tab\there"),
        ("openrouter_referer", "voslo.example"),
        ("openrouter_referer", "ftp://voslo.example"),
    ],
)
def test_openrouter_headers_must_be_printable_ascii(kr, field, value):
    snap = ssnap([sconn(kind="openrouter", **{field: value})])
    assert "OpenRouter" in _errors(snap, kr)


def test_valid_openrouter_headers_accepted(kr):
    snap = ssnap([sconn(kind="openrouter", openrouter_referer="https://voslo.example",
                        openrouter_title="Voslo AI")])
    assert resolve(_plain(), snap, kr).errors == []


def test_reserved_connection_id_new(kr):
    assert "kimliği" in _errors(ssnap([sconn("new", "openai")]), kr)
