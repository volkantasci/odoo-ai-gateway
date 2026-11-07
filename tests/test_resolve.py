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
    assert route.model == "deepseek-chat"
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
