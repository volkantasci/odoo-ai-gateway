from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_PROVIDER_BASE_URLS = {
    "deepseek": "https://api.deepseek.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
}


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
        populate_by_name=True,
    )

    app_name: str = "odoo-ai-gateway"
    log_level: str = "INFO"
    log_prompts: bool = False

    # ------------------------------------------------------------------
    # Text provider
    # ------------------------------------------------------------------
    provider: str = Field(
        "openrouter", validation_alias=AliasChoices("AI_PROVIDER", "PROVIDER")
    )
    api_key: SecretStr | None = Field(
        None,
        validation_alias=AliasChoices("AI_API_KEY", "API_KEY", "OPENROUTER_API_KEY"),
    )
    api_key_file: str | None = Field(
        "/run/secrets/openrouter_api_key",
        validation_alias=AliasChoices("AI_API_KEY_FILE", "API_KEY_FILE"),
    )
    base_url: str | None = Field(
        None, validation_alias=AliasChoices("AI_BASE_URL", "BASE_URL")
    )
    text_model: str = "deepseek/deepseek-v4.1-flash-1214"
    text_reasoning_model: str | None = "deepseek/deepseek-v4.1-flash-1214"
    openrouter_referer: str | None = None
    openrouter_title: str | None = None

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

    # ------------------------------------------------------------------
    # Embeddings (optional, independent provider is supported)
    # ------------------------------------------------------------------
    embeddings_enabled: bool = False
    embeddings_provider: str | None = None
    embeddings_base_url: str | None = None
    embeddings_api_key: SecretStr | None = None
    embeddings_api_key_file: str | None = None
    embeddings_model: str = "qwen/qwen3-embedding-8b"
    embeddings_dimensions: int = 1536
    embeddings_allow_truncate: bool = False
    embeddings_input_type: str | None = None

    # ------------------------------------------------------------------
    # OCR / document extraction
    # ------------------------------------------------------------------
    ocr_enabled: bool = True
    datalab_api_key: SecretStr | None = None
    datalab_api_key_file: str | None = "/run/secrets/datalab_api_key"
    datalab_base_url: str = "https://www.datalab.to"
    datalab_ocr_mode: str = "balanced"
    datalab_timeout_seconds: float = 180.0
    datalab_poll_interval_seconds: float = 2.0
    invoice_extraction_model: str | None = None
    invoice_extraction_max_tokens: int = 12000
    ocr_webhook_enabled: bool = True
    ocr_webhook_timeout_seconds: float = 10.0

    # ------------------------------------------------------------------
    # Optional OpenAI-compatible features
    # ------------------------------------------------------------------
    transcription_enabled: bool = False
    transcription_provider: str = "openrouter"
    transcription_base_url: str = "https://openrouter.ai/api/v1"
    transcription_api_key: SecretStr | None = None
    transcription_api_key_file: str | None = None
    transcription_model: str = "microsoft/mai-transcribe-2"

    image_generation_enabled: bool = False
    image_provider: str = "openai"
    image_base_url: str = "https://api.openai.com/v1"
    image_api_key: SecretStr | None = None
    image_api_key_file: str | None = None
    image_model: str = "gpt-image-1"

    max_request_bytes: int = 25_000_000
    allow_inline_images: bool = False

    # ------------------------------------------------------------------
    # Admin store (bootstrap settings, never editable in the UI)
    # ------------------------------------------------------------------
    public_host: str = "0.0.0.0"
    public_port: int = 8000
    admin_enabled: bool = False
    admin_host: str = "127.0.0.1"
    admin_port: int = 8001
    admin_allowed_hosts: str = "127.0.0.1:8001,localhost:8001"
    admin_cookie_secure: bool = False
    gateway_db_path: str | None = None
    gateway_master_key_file: str | None = "/run/secrets/gateway_master_key"
    gateway_master_key_previous_file: str | None = None
    gateway_admin_password_hash_file: str | None = "/run/secrets/gateway_admin_password_hash"

    @property
    def admin_allowed_host_set(self) -> set[str]:
        return {h.strip().lower() for h in self.admin_allowed_hosts.split(",") if h.strip()}

    @staticmethod
    def _read_secret_file(path: str | None) -> str | None:
        if not path:
            return None
        secret_path = Path(path)
        if not secret_path.is_file():
            return None
        value = secret_path.read_text(encoding="utf-8").strip()
        return value or None

    @staticmethod
    def _normalize_provider(provider: str | None) -> str:
        value = (provider or "openrouter").strip().lower()
        aliases = {
            "open-router": "openrouter",
            "open_router": "openrouter",
            "openai-compatible": "openai_compatible",
            "openai_compatible": "openai_compatible",
        }
        return aliases.get(value, value)

    @property
    def provider_name(self) -> str:
        return self._normalize_provider(self.provider)

    @property
    def chat_api_key(self) -> str | None:
        if self.api_key:
            return self.api_key.get_secret_value()
        return self._read_secret_file(self.api_key_file)

    @property
    def chat_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        default = _PROVIDER_BASE_URLS.get(self.provider_name)
        if not default:
            raise ValueError(
                f"AI_PROVIDER={self.provider!r} için AI_BASE_URL zorunludur."
            )
        return default

    @property
    def embeddings_provider_name(self) -> str:
        return self._normalize_provider(self.embeddings_provider or self.provider)

    @property
    def embeddings_api_key_effective(self) -> str | None:
        if self.embeddings_api_key:
            return self.embeddings_api_key.get_secret_value()
        from_embedding_file = self._read_secret_file(self.embeddings_api_key_file)
        if from_embedding_file:
            return from_embedding_file
        if self.embeddings_provider_name == self.provider_name:
            return self.chat_api_key
        return None

    @property
    def embeddings_base_url_effective(self) -> str:
        if self.embeddings_base_url:
            return self.embeddings_base_url.rstrip("/")
        if self.embeddings_provider_name == self.provider_name:
            return self.chat_base_url
        default = _PROVIDER_BASE_URLS.get(self.embeddings_provider_name)
        if not default:
            raise ValueError(
                f"EMBEDDINGS_PROVIDER={self.embeddings_provider!r} için "
                "EMBEDDINGS_BASE_URL zorunludur."
            )
        return default

    @property
    def datalab_key(self) -> str | None:
        if self.datalab_api_key:
            return self.datalab_api_key.get_secret_value()
        return self._read_secret_file(self.datalab_api_key_file)

    @property
    def invoice_extraction_model_effective(self) -> str:
        return self.invoice_extraction_model or self.text_model

    @property
    def transcription_api_key_effective(self) -> str | None:
        if self.transcription_api_key:
            return self.transcription_api_key.get_secret_value()
        from_file = self._read_secret_file(self.transcription_api_key_file)
        if from_file:
            return from_file
        if self._normalize_provider(self.transcription_provider) == self.provider_name:
            return self.chat_api_key
        return None

    @property
    def image_api_key_effective(self) -> str | None:
        if self.image_api_key:
            return self.image_api_key.get_secret_value()
        return self._read_secret_file(self.image_api_key_file)


@lru_cache
def get_settings() -> Settings:
    return Settings()
