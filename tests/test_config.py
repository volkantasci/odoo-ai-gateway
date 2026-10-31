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
