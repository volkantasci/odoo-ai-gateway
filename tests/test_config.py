import pytest

from app.config import Settings


def test_openrouter_text_and_embedding_defaults():
    settings = Settings(
        api_key="test",
        api_key_file=None,
        provider="openrouter",
        text_model="deepseek/deepseek-chat",
        embeddings_enabled=True,
        embeddings_provider="openrouter",
        embeddings_model="qwen/qwen3-embedding-8b",
        embeddings_dimensions=1536,
    )
    assert settings.provider_name == "openrouter"
    assert settings.chat_base_url == "https://openrouter.ai/api/v1"
    assert settings.chat_api_key == "test"
    assert settings.embeddings_provider_name == "openrouter"
    assert settings.embeddings_base_url_effective == "https://openrouter.ai/api/v1"
    assert settings.embeddings_api_key_effective == "test"
    assert settings.embeddings_dimensions == 1536


def test_embedding_provider_can_differ_from_text_provider():
    settings = Settings(
        api_key="text-key",
        api_key_file=None,
        provider="deepseek",
        embeddings_enabled=True,
        embeddings_provider="openai",
        embeddings_api_key="embedding-key",
    )
    assert settings.chat_api_key == "text-key"
    assert settings.embeddings_api_key_effective == "embedding-key"
    assert settings.embeddings_base_url_effective == "https://api.openai.com/v1"


def test_custom_provider_requires_base_url():
    settings = Settings(provider="custom", api_key="test", api_key_file=None)
    with pytest.raises(ValueError, match="AI_BASE_URL"):
        _ = settings.chat_base_url


def test_openrouter_deepseek_v41_flash_is_default(monkeypatch):
    for name in (
        "AI_API_KEY",
        "API_KEY",
        "OPENROUTER_API_KEY",
        "AI_API_KEY_FILE",
        "AI_BASE_URL",
        "AI_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, api_key="test", api_key_file=None)
    assert settings.provider_name == "openrouter"
    assert settings.chat_base_url == "https://openrouter.ai/api/v1"
    assert settings.text_model == "deepseek/deepseek-v4.1-flash-1214"
    assert settings.text_reasoning_model == "deepseek/deepseek-v4.1-flash-1214"
    # Same-provider embeddings and transcription inherit the text key by default.
    assert settings.embeddings_provider_name == "openrouter"
    assert settings.embeddings_api_key_effective == "test"
    assert settings.transcription_api_key_effective == "test"


def test_openrouter_api_key_env_is_used(monkeypatch):
    for name in ("AI_API_KEY", "API_KEY", "AI_API_KEY_FILE", "AI_BASE_URL", "AI_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    settings = Settings(_env_file=None, api_key_file=None)
    assert settings.chat_api_key == "or-key"
    assert settings.chat_base_url == "https://openrouter.ai/api/v1"


def test_deepseek_direct_profile_still_configurable():
    settings = Settings(
        _env_file=None,
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        text_model="deepseek-chat",
        text_reasoning_model="deepseek-reasoner",
        api_key="ds-key",
        api_key_file=None,
    )
    assert settings.provider_name == "deepseek"
    assert settings.chat_base_url == "https://api.deepseek.com/v1"
    assert settings.text_model == "deepseek-chat"
