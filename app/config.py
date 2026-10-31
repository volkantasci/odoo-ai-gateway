from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration.

    Secrets can be supplied either directly through the environment or through
    a file (the default for the container deployment).  Secret values are
    wrapped in ``SecretStr`` so they are not accidentally logged.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "odoo-ai-gateway"
    log_level: str = "INFO"
    log_prompts: bool = False

    deepseek_api_key: SecretStr | None = None
    deepseek_api_key_file: str | None = "/run/secrets/deepseek_api_key"
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-chat"
    deepseek_reasoning_model: str | None = "deepseek-reasoner"
    request_timeout_seconds: float = 180.0
    connect_timeout_seconds: float = 10.0
    max_tokens: int = 4096
    temperature: float = 0.2
    max_provider_retries: int = 3

    # Odoo sends the callback URL in the request.  In the internal container
    # network we override it with an address the gateway can actually reach.
    odoo_webhook_base_url: str | None = None
    odoo_webhook_path: str = "/ai/completion_result_ready"
    callback_timeout_seconds: float = 30.0
    callback_retries: int = 3

    # DeepSeek is text-only.  These optional OpenAI-compatible companions can
    # be enabled independently when the deployment needs RAG/voice features.
    embeddings_enabled: bool = False
    embeddings_base_url: str = "https://api.openai.com/v1"
    embeddings_api_key: SecretStr | None = None
    embeddings_api_key_file: str | None = None
    embeddings_model: str = "text-embedding-3-small"

    transcription_enabled: bool = False
    transcription_base_url: str = "https://api.openai.com/v1"
    transcription_api_key: SecretStr | None = None
    transcription_api_key_file: str | None = None
    transcription_model: str = "whisper-1"

    image_generation_enabled: bool = False
    image_base_url: str = "https://api.openai.com/v1"
    image_api_key: SecretStr | None = None
    image_api_key_file: str | None = None
    image_model: str = "gpt-image-1"

    max_request_bytes: int = 25_000_000
    allow_inline_images: bool = False

    @staticmethod
    def _read_secret_file(path: str | None) -> str | None:
        if not path:
            return None
        secret_path = Path(path)
        if not secret_path.is_file():
            return None
        value = secret_path.read_text(encoding="utf-8").strip()
        return value or None

    @property
    def deepseek_key(self) -> str | None:
        if self.deepseek_api_key:
            return self.deepseek_api_key.get_secret_value()
        return self._read_secret_file(self.deepseek_api_key_file)

    @property
    def embeddings_key(self) -> str | None:
        if self.embeddings_api_key:
            return self.embeddings_api_key.get_secret_value()
        return self._read_secret_file(self.embeddings_api_key_file)

    @property
    def transcription_key(self) -> str | None:
        if self.transcription_api_key:
            return self.transcription_api_key.get_secret_value()
        return self._read_secret_file(self.transcription_api_key_file)

    @property
    def image_key(self) -> str | None:
        if self.image_api_key:
            return self.image_api_key.get_secret_value()
        return self._read_secret_file(self.image_api_key_file)


@lru_cache
def get_settings() -> Settings:
    return Settings()
