"""Resolve ``Settings`` (and, later, the store) into a frozen ``RuntimeConfig``.

The environment layer reuses the ``Settings`` properties for every value, so
the inheritance rules (embeddings inherit the text key and base URL, the
invoice model inherits the chat model) live in one place.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import SecretStr

from .config import Settings
from .runtime_config import (
    ConnectionConfig,
    GlobalConfig,
    ResolveResult,
    RouteConfig,
    RuntimeConfig,
    StoreSnapshot,
    ValueSource,
)

BUILTIN_BASE_URLS: dict[str, str] = {
    "deepseek": "https://api.deepseek.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "datalab": "https://www.datalab.to",
}

_GLOBAL_KEYS = (
    "request_timeout_seconds",
    "connect_timeout_seconds",
    "odoo_webhook_base_url",
    "odoo_webhook_path",
    "callback_timeout_seconds",
    "callback_retries",
    "ocr_webhook_enabled",
    "ocr_webhook_timeout_seconds",
    "allow_inline_images",
)

_DEFAULT = ValueSource(source="default")
_ENV = ValueSource(source="env")


def _attempt(fn: Callable[[], str]) -> tuple[str | None, str | None]:
    try:
        return fn().rstrip("/"), None
    except ValueError as exc:
        return None, str(exc)


def _secret(value: str | None) -> SecretStr | None:
    return SecretStr(value) if value else None


def _field_source(settings: Settings, name: str) -> ValueSource:
    return _ENV if name in settings.model_fields_set else _DEFAULT


def _key_source(
    settings: Settings, direct: str, file_field: str, resolved: str | None
) -> ValueSource:
    if getattr(settings, direct):
        return _ENV
    if resolved and getattr(settings, file_field):
        return ValueSource(source="file")
    return _DEFAULT


def _inherited(source: ValueSource, via: str) -> ValueSource:
    return ValueSource(source=source.source, via=via)


def _build_env_layer(
    settings: Settings,
) -> tuple[dict[str, ConnectionConfig], dict[str, ValueSource], dict[str, str]]:
    """Return connections, their sources and per-connection base-URL errors."""
    s = settings
    errors: dict[str, str] = {}
    sources: dict[str, ValueSource] = {}

    text_url, text_err = _attempt(lambda: s.chat_base_url)
    emb_url, emb_err = _attempt(lambda: s.embeddings_base_url_effective)
    if text_err:
        errors["env:text"] = text_err
    if emb_err:
        errors["env:embeddings"] = emb_err

    text_kind = s.provider_name
    emb_kind = s.embeddings_provider_name
    inherits = emb_kind == text_kind

    text_key_src = _key_source(s, "api_key", "api_key_file", s.chat_api_key)
    text_url_src = _ENV if s.base_url else _DEFAULT

    if s.embeddings_api_key:
        emb_key_src = _ENV
    elif Settings._read_secret_file(s.embeddings_api_key_file):
        emb_key_src = ValueSource(source="file")
    elif inherits and s.chat_api_key:
        emb_key_src = _inherited(text_key_src, "env:text")
    else:
        emb_key_src = _DEFAULT
    if s.embeddings_base_url:
        emb_url_src = _ENV
    elif inherits:
        emb_url_src = _inherited(text_url_src, "env:text")
    else:
        emb_url_src = _DEFAULT
    if s.embeddings_provider:
        emb_kind_src = _ENV
    else:
        emb_kind_src = _inherited(_field_source(s, "provider"), "env:text")

    def conn(
        cid: str,
        kind: str,
        name: str,
        base_url: str | None,
        key: str | None,
        key_file: str | None,
        *,
        headers: bool,
    ) -> ConnectionConfig:
        return ConnectionConfig(
            id=cid,
            kind=kind,
            display_name=name,
            base_url=base_url,
            api_key=_secret(key),
            key_file=key_file,
            openrouter_referer=s.openrouter_referer,
            openrouter_title=s.openrouter_title,
            enabled=True,
            origin="env",
            env_fallback=None,
            send_openrouter_headers=headers,
        )

    connections = {
        "env:text": conn(
            "env:text", text_kind, "Ortam: metin", text_url, s.chat_api_key,
            s.api_key_file, headers=text_kind == "openrouter",
        ),
        "env:embeddings": conn(
            "env:embeddings", emb_kind, "Ortam: embedding", emb_url,
            s.embeddings_api_key_effective, s.embeddings_api_key_file,
            headers=emb_kind == "openrouter",
        ),
        "env:transcription": conn(
            "env:transcription", s.transcription_provider, "Ortam: transkripsiyon",
            s.transcription_base_url.rstrip("/"), s.transcription_api_key_effective,
            s.transcription_api_key_file,
            headers=s.transcription_provider == "openrouter",
        ),
        "env:image": conn(
            "env:image", s.image_provider, "Ortam: görsel",
            s.image_base_url.rstrip("/"), s.image_api_key_effective,
            s.image_api_key_file, headers=False,
        ),
        "env:datalab": conn(
            "env:datalab", "datalab", "Ortam: Datalab",
            s.datalab_base_url.rstrip("/"), s.datalab_key,
            s.datalab_api_key_file, headers=False,
        ),
    }

    ref_src = _field_source(s, "openrouter_referer")
    title_src = _field_source(s, "openrouter_title")
    for cid in connections:
        sources[f"connections.{cid}.openrouter_referer"] = ref_src
        sources[f"connections.{cid}.openrouter_title"] = title_src
    sources.update(
        {
            "connections.env:text.kind": _field_source(s, "provider"),
            "connections.env:text.base_url": text_url_src,
            "connections.env:text.api_key": text_key_src,
            "connections.env:embeddings.kind": emb_kind_src,
            "connections.env:embeddings.base_url": emb_url_src,
            "connections.env:embeddings.api_key": emb_key_src,
            "connections.env:transcription.kind": _field_source(s, "transcription_provider"),
            "connections.env:transcription.base_url": _field_source(s, "transcription_base_url"),
            "connections.env:transcription.api_key": _key_source(
                s, "transcription_api_key", "transcription_api_key_file",
                s.transcription_api_key_effective,
            ),
            "connections.env:image.kind": _field_source(s, "image_provider"),
            "connections.env:image.base_url": _field_source(s, "image_base_url"),
            "connections.env:image.api_key": _key_source(
                s, "image_api_key", "image_api_key_file", s.image_api_key_effective
            ),
            "connections.env:datalab.kind": _DEFAULT,
            "connections.env:datalab.base_url": _field_source(s, "datalab_base_url"),
            "connections.env:datalab.api_key": _key_source(
                s, "datalab_api_key", "datalab_api_key_file", s.datalab_key
            ),
        }
    )
    return connections, sources, errors


def env_connections(settings: Settings) -> dict[str, ConnectionConfig]:
    return _build_env_layer(settings)[0]


def _env_routes(
    s: Settings, sources: dict[str, ValueSource]
) -> dict[str, RouteConfig]:
    routes: dict[str, RouteConfig] = {}

    def add(
        feature: str,
        connection_id: str,
        model: str | None,
        enabled: bool,
        params: dict[str, tuple[Any, str]],
        *,
        model_source: ValueSource | None = None,
        enabled_source: ValueSource = _DEFAULT,
    ) -> None:
        routes[feature] = RouteConfig(
            feature=feature,
            connection_id=connection_id,
            model=model,
            enabled=enabled,
            params={name: value for name, (value, _) in params.items()},
        )
        prefix = f"routes.{feature}"
        sources[f"{prefix}.connection"] = _DEFAULT
        sources[f"{prefix}.enabled"] = enabled_source
        if model_source is not None:
            sources[f"{prefix}.model"] = model_source
        for name, (_, field_name) in params.items():
            sources[f"{prefix}.params.{name}"] = _field_source(s, field_name)

    chat_model_src = _field_source(s, "text_model")
    add(
        "chat", "env:text", s.text_model, True,
        {
            "temperature": (s.temperature, "temperature"),
            "max_tokens": (s.max_tokens, "max_tokens"),
            "retries": (s.max_provider_retries, "max_provider_retries"),
        },
        model_source=chat_model_src,
    )
    reasoning_src = _field_source(s, "text_reasoning_model")
    add(
        "chat.reasoning", "env:text", s.text_reasoning_model,
        bool(s.text_reasoning_model), {},
        model_source=reasoning_src, enabled_source=reasoning_src,
    )
    add(
        "embeddings", "env:embeddings", s.embeddings_model, s.embeddings_enabled,
        {
            "dimensions": (s.embeddings_dimensions, "embeddings_dimensions"),
            "allow_truncate": (s.embeddings_allow_truncate, "embeddings_allow_truncate"),
            "input_type": (s.embeddings_input_type, "embeddings_input_type"),
        },
        model_source=_field_source(s, "embeddings_model"),
        enabled_source=_field_source(s, "embeddings_enabled"),
    )
    add(
        "transcription", "env:transcription", s.transcription_model,
        s.transcription_enabled, {},
        model_source=_field_source(s, "transcription_model"),
        enabled_source=_field_source(s, "transcription_enabled"),
    )
    add(
        "image", "env:image", s.image_model, s.image_generation_enabled, {},
        model_source=_field_source(s, "image_model"),
        enabled_source=_field_source(s, "image_generation_enabled"),
    )
    add(
        "ocr.engine", "env:datalab", None, s.ocr_enabled,
        {
            "mode": (s.datalab_ocr_mode, "datalab_ocr_mode"),
            "timeout_seconds": (s.datalab_timeout_seconds, "datalab_timeout_seconds"),
            "poll_interval_seconds": (
                s.datalab_poll_interval_seconds,
                "datalab_poll_interval_seconds",
            ),
        },
        enabled_source=_field_source(s, "ocr_enabled"),
    )
    if s.invoice_extraction_model:
        invoice_src = _ENV
    else:
        invoice_src = ValueSource(source=chat_model_src.source, via="routes.chat.model")
    add(
        "ocr.extract.invoice", "env:text", s.invoice_extraction_model_effective, True,
        {"max_tokens": (s.invoice_extraction_max_tokens, "invoice_extraction_max_tokens")},
        model_source=invoice_src,
    )
    return routes


def resolve(
    settings: Settings,
    snapshot: StoreSnapshot | None = None,
    keyring: Any = None,
) -> ResolveResult:
    """Resolve the effective configuration.

    Only the environment layer exists so far; a non-empty store snapshot is
    not supported until the store layer is added.
    """
    if snapshot is not None and not snapshot.is_empty():
        raise NotImplementedError("Store layer is not implemented yet.")

    connections, sources, conn_errors = _build_env_layer(settings)
    routes = _env_routes(settings, sources)

    errors: list[str] = []
    for route in routes.values():
        message = conn_errors.get(route.connection_id)
        if route.enabled and message and message not in errors:
            errors.append(message)
    if errors:
        return ResolveResult(config=None, errors=errors)

    for key in _GLOBAL_KEYS:
        sources[f"globals.{key}"] = _field_source(settings, key)
    config = RuntimeConfig(
        connections=connections,
        routes=routes,
        globals=GlobalConfig(**{key: getattr(settings, key) for key in _GLOBAL_KEYS}),
        log_prompts=settings.log_prompts,
        sources=sources,
    )
    return ResolveResult(config=config, errors=[])


def as_runtime_config(obj: RuntimeConfig | Settings) -> RuntimeConfig:
    if isinstance(obj, RuntimeConfig):
        return obj
    result = resolve(obj)
    if result.config is None:
        raise ValueError(result.errors[0])
    return result.config
