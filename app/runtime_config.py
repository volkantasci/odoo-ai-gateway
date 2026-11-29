"""Frozen runtime configuration and the store snapshot types.

``RuntimeConfig`` is the single object the gateway reads at request time.  It
is produced by :func:`app.resolve.resolve` from ``Settings`` (environment) and,
later, the SQLite store.  Nothing here reads the environment or the disk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, SecretStr

Source = Literal["store", "env", "file", "default"]


class ValueSource(BaseModel, frozen=True):
    source: Source
    via: str | None = None


class ConnectionConfig(BaseModel, frozen=True):
    id: str
    kind: str
    display_name: str
    base_url: str | None
    api_key: SecretStr | None
    key_file: str | None
    openrouter_referer: str | None
    openrouter_title: str | None
    enabled: bool
    origin: Literal["env", "store"]
    env_fallback: str | None
    key_unavailable: bool = False
    send_openrouter_headers: bool

    def extra_headers(self) -> dict[str, str]:
        if not self.send_openrouter_headers:
            return {}
        headers: dict[str, str] = {}
        if self.openrouter_referer:
            headers["HTTP-Referer"] = self.openrouter_referer
        if self.openrouter_title:
            headers["X-OpenRouter-Title"] = self.openrouter_title
        return headers


class ChatParams(BaseModel, frozen=True):
    temperature: float
    max_tokens: int
    retries: int


class EmbeddingsParams(BaseModel, frozen=True):
    dimensions: int
    allow_truncate: bool
    input_type: str | None


class OcrEngineParams(BaseModel, frozen=True):
    mode: str
    timeout_seconds: float
    poll_interval_seconds: float


class InvoiceExtractParams(BaseModel, frozen=True):
    max_tokens: int


FEATURE_PARAMS: dict[str, type[BaseModel] | None] = {
    "chat": ChatParams,
    "chat.reasoning": None,
    "embeddings": EmbeddingsParams,
    "transcription": None,
    "image": None,
    "ocr.engine": OcrEngineParams,
    "ocr.extract.invoice": InvoiceExtractParams,
}


class RouteConfig(BaseModel, frozen=True):
    feature: str
    connection_id: str
    model: str | None
    enabled: bool
    params: dict[str, Any]


class GlobalConfig(BaseModel, frozen=True):
    request_timeout_seconds: float
    connect_timeout_seconds: float
    odoo_webhook_base_url: str | None
    odoo_webhook_path: str
    callback_timeout_seconds: float
    callback_retries: int
    ocr_webhook_enabled: bool
    ocr_webhook_timeout_seconds: float
    allow_inline_images: bool


class RuntimeConfig(BaseModel, frozen=True):
    connections: dict[str, ConnectionConfig]
    routes: dict[str, RouteConfig]
    globals: GlobalConfig
    log_prompts: bool
    sources: dict[str, ValueSource]

    def connection(self, feature: str) -> ConnectionConfig:
        return self.connections[self.routes[feature].connection_id]

    def chat_params(self) -> ChatParams:
        return ChatParams(**self.routes["chat"].params)

    def embeddings_params(self) -> EmbeddingsParams:
        return EmbeddingsParams(**self.routes["embeddings"].params)

    def ocr_engine_params(self) -> OcrEngineParams:
        return OcrEngineParams(**self.routes["ocr.engine"].params)

    def invoice_params(self) -> InvoiceExtractParams:
        return InvoiceExtractParams(**self.routes["ocr.extract.invoice"].params)

    def secrets(self) -> set[str]:
        return {
            conn.api_key.get_secret_value()
            for conn in self.connections.values()
            if conn.api_key and conn.api_key.get_secret_value()
        }


@dataclass(frozen=True)
class StoreConnection:
    id: str
    kind: str
    display_name: str | None
    base_url: str | None
    openrouter_referer: str | None
    openrouter_title: str | None
    env_fallback: str | None
    api_key_ct: bytes | None
    api_key_nonce: bytes | None
    api_key_kid: str | None
    api_key_set_at: str | None
    enabled: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class StoreRoute:
    feature: str
    connection_id: str | None
    model: str | None
    enabled: bool | None
    params: dict[str, Any]
    updated_at: str


@dataclass(frozen=True)
class StoreSnapshot:
    connections: dict[str, StoreConnection] = field(default_factory=dict)
    routes: dict[str, StoreRoute] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    config_version: int = 0

    @classmethod
    def empty(cls) -> StoreSnapshot:
        return cls()

    def is_empty(self) -> bool:
        return not (self.connections or self.routes or self.settings)


class ResolveResult:
    def __init__(
        self, config: RuntimeConfig | None = None, errors: list[str] | None = None
    ) -> None:
        self.config = config
        self.errors = errors or []
