"""Resolve ``Settings`` and the store snapshot into a frozen ``RuntimeConfig``.

The environment layer reuses the ``Settings`` properties for every value, so
the inheritance rules (embeddings inherit the text key and base URL, the
invoice model inherits the chat model) live in one place.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import SecretStr

from .config import Settings
from .crypto import DecryptError, EncryptedValue, KeyUnavailable, connection_aad
from .runtime_config import (
    ConnectionConfig,
    GlobalConfig,
    ResolveResult,
    RouteConfig,
    RuntimeConfig,
    StoreConnection,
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


STORE_KINDS = ("deepseek", "openrouter", "openai", "openai_compatible", "datalab")
CONNECTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# "new" is the admin route that opens the create form; a connection with that id
# would be unreachable.
RESERVED_CONNECTION_IDS = frozenset({"new"})
GLOBAL_KEYS = _GLOBAL_KEYS

# Environment connection each feature uses unless the store points it elsewhere.
ENV_DEFAULT_CONNECTION: dict[str, str] = {
    "chat": "env:text",
    "chat.reasoning": "env:text",
    "embeddings": "env:embeddings",
    "transcription": "env:transcription",
    "image": "env:image",
    "ocr.engine": "env:datalab",
    "ocr.extract.invoice": "env:text",
}
FOLLOWS_CHAT = ("chat.reasoning", "ocr.extract.invoice")
ALWAYS_ON = ("chat", "ocr.extract.invoice")
OCR_MODES = ("fast", "balanced", "accurate")


def _is_num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _positive(value: Any) -> bool:
    return _is_num(value) and value > 0


def _retries(value: Any) -> bool:
    return _is_int(value) and 1 <= value <= 10


# (feature, param) -> (validator, coercion)
_PARAM_RULES: dict[tuple[str, str], tuple[Callable[[Any], bool], Callable[[Any], Any]]] = {
    ("chat", "temperature"): (lambda v: _is_num(v) and 0 <= v <= 2, float),
    ("chat", "max_tokens"): (lambda v: _is_int(v) and v >= 1, int),
    ("chat", "retries"): (_retries, int),
    ("embeddings", "dimensions"): (lambda v: _is_int(v) and v >= 1, int),
    ("embeddings", "allow_truncate"): (lambda v: isinstance(v, bool), bool),
    ("embeddings", "input_type"): (lambda v: v is None or isinstance(v, str), lambda v: v),
    ("ocr.engine", "mode"): (lambda v: v in OCR_MODES, str),
    ("ocr.engine", "timeout_seconds"): (_positive, float),
    ("ocr.engine", "poll_interval_seconds"): (_positive, float),
    ("ocr.extract.invoice", "max_tokens"): (lambda v: _is_int(v) and v >= 1, int),
}

_GLOBAL_RULES: dict[str, tuple[Callable[[Any], bool], Callable[[Any], Any]]] = {
    "request_timeout_seconds": (_positive, float),
    "connect_timeout_seconds": (_positive, float),
    "callback_timeout_seconds": (_positive, float),
    "ocr_webhook_timeout_seconds": (_positive, float),
    "callback_retries": (_retries, int),
    "ocr_webhook_enabled": (lambda v: isinstance(v, bool), bool),
    "allow_inline_images": (lambda v: isinstance(v, bool), bool),
    "odoo_webhook_base_url": (lambda v: v is None or _http_url(v), lambda v: v),
    "odoo_webhook_path": (lambda v: isinstance(v, str) and v.startswith("/"), str),
}


def _http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        parsed.port  # noqa: B018 - raises ValueError on a non-numeric or out-of-range port
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        return False
    return bool(url.host)


def _header_text(value: str | None) -> bool:
    return value is None or (value.isascii() and value.isprintable())


def _store_value_source(source: ValueSource | None, via: str) -> ValueSource:
    return ValueSource(source=source.source if source else "default", via=via)


def _build_store_connection(
    sc: StoreConnection,
    env_conns: dict[str, ConnectionConfig],
    env_sources: dict[str, ValueSource],
    keyring: Any,
    sources: dict[str, ValueSource],
    errors: list[str],
) -> ConnectionConfig:
    cid = sc.id
    if (
        not CONNECTION_ID_RE.match(cid)
        or cid.startswith("env:")
        or cid in RESERVED_CONNECTION_IDS
    ):
        errors.append(f"Bağlantı kimliği geçersiz: {cid!r}.")
    if sc.kind not in STORE_KINDS:
        errors.append(f"{cid}: bağlantı türü geçersiz: {sc.kind!r}.")
    if sc.base_url and not _http_url(sc.base_url):
        errors.append(f"{cid}: temel URL geçerli bir http veya https adresi olmalıdır.")
    if sc.kind == "openrouter":
        if not (_header_text(sc.openrouter_referer) and _header_text(sc.openrouter_title)):
            errors.append(
                f"{cid}: OpenRouter Referer ve Başlık yalnızca yazdırılabilir ASCII "
                "karakterler içerebilir."
            )
        if sc.openrouter_referer and not _http_url(sc.openrouter_referer):
            errors.append(
                f"{cid}: OpenRouter Referer geçerli bir http veya https adresi olmalıdır."
            )
    fallback = None
    if sc.env_fallback:
        fallback = env_conns.get(sc.env_fallback)
        if fallback is None:
            errors.append(f"{cid}: ortam bağlantısı bulunamadı: {sc.env_fallback}.")

    def fb_source(field: str) -> ValueSource:
        assert fallback is not None
        env_src = env_sources.get(f"connections.{fallback.id}.{field}")
        return _store_value_source(env_src, fallback.id)

    # base URL
    if sc.base_url:
        base_url, url_src = sc.base_url.rstrip("/"), ValueSource(source="store")
    elif fallback is not None:
        base_url, url_src = fallback.base_url, fb_source("base_url")
    else:
        base_url, url_src = BUILTIN_BASE_URLS.get(sc.kind), _DEFAULT

    # key
    key: str | None = None
    key_unavailable = False
    if sc.api_key_ct:
        try:
            if keyring is None:
                raise KeyUnavailable("no keyring")
            key = keyring.decrypt(
                EncryptedValue(sc.api_key_ct, sc.api_key_nonce or b"", sc.api_key_kid or ""),
                connection_aad(cid),
            )
        except (KeyUnavailable, DecryptError):
            key_unavailable = True
    if key:
        key_src = ValueSource(source="store")
    else:
        key = None
        if fallback is not None and fallback.api_key and fallback.api_key.get_secret_value():
            key, key_src = fallback.api_key.get_secret_value(), fb_source("api_key")
        else:
            key_src = _DEFAULT

    # OpenRouter headers
    referer, referer_src = sc.openrouter_referer, ValueSource(source="store")
    title, title_src = sc.openrouter_title, ValueSource(source="store")
    if not referer:
        referer, referer_src = (
            (fallback.openrouter_referer, fb_source("openrouter_referer"))
            if fallback is not None
            else (None, _DEFAULT)
        )
    if not title:
        title, title_src = (
            (fallback.openrouter_title, fb_source("openrouter_title"))
            if fallback is not None
            else (None, _DEFAULT)
        )
    headers = sc.kind == "openrouter" and (
        fallback is None
        or fallback.send_openrouter_headers
        or bool(sc.openrouter_referer or sc.openrouter_title)
    )

    prefix = f"connections.{cid}"
    sources[f"{prefix}.kind"] = ValueSource(source="store")
    sources[f"{prefix}.base_url"] = url_src
    sources[f"{prefix}.api_key"] = key_src
    sources[f"{prefix}.openrouter_referer"] = referer_src
    sources[f"{prefix}.openrouter_title"] = title_src
    return ConnectionConfig(
        id=cid,
        kind=sc.kind,
        display_name=sc.display_name or cid,
        base_url=base_url,
        api_key=_secret(key),
        key_file=None,
        openrouter_referer=referer,
        openrouter_title=title,
        enabled=sc.enabled,
        origin="store",
        env_fallback=sc.env_fallback,
        key_unavailable=key_unavailable,
        send_openrouter_headers=headers,
    )


def _apply_store_routes(
    settings: Settings,
    snapshot: StoreSnapshot,
    routes: dict[str, RouteConfig],
    sources: dict[str, ValueSource],
    errors: list[str],
) -> None:
    store_src = ValueSource(source="store")
    own_connection: set[str] = set()
    own_model: set[str] = set()
    own_enabled: set[str] = set()
    for feature, sr in snapshot.routes.items():
        route = routes.get(feature)
        if route is None:
            errors.append(f"Bilinmeyen özellik: {feature!r}.")
            continue
        prefix = f"routes.{feature}"
        update: dict[str, Any] = {}
        if sr.connection_id:
            update["connection_id"] = sr.connection_id
            sources[f"{prefix}.connection"] = store_src
            own_connection.add(feature)
        if sr.model is not None:
            if _no_model(feature):
                errors.append(f"{feature}: bu özellik için model seçilemez.")
            elif not isinstance(sr.model, str) or not sr.model.strip():
                errors.append(f"{feature}: model boş olamaz.")
            else:
                update["model"] = sr.model
                sources[f"{prefix}.model"] = store_src
                own_model.add(feature)
        if sr.enabled is not None:
            if feature in ALWAYS_ON and not sr.enabled:
                errors.append(f"{feature}: bu özellik kapatılamaz.")
            else:
                update["enabled"] = sr.enabled
                sources[f"{prefix}.enabled"] = store_src
                own_enabled.add(feature)
        params = dict(route.params)
        for name, value in sr.params.items():
            rule = _PARAM_RULES.get((feature, name))
            if rule is None:
                errors.append(f"{feature}: bilinmeyen parametre: {name!r}.")
            elif not rule[0](value):
                errors.append(f"{feature}: {name} parametresi geçersiz.")
            else:
                params[name] = rule[1](value)
                sources[f"{prefix}.params.{name}"] = store_src
        update["params"] = params
        routes[feature] = route.model_copy(update=update)

    chat = routes["chat"]
    for feature in FOLLOWS_CHAT:
        route = routes[feature]
        update = {}
        if feature not in own_connection and "chat" in own_connection:
            update["connection_id"] = chat.connection_id
            sources[f"routes.{feature}.connection"] = ValueSource(
                source="store", via="routes.chat.connection"
            )
        if (
            feature == "ocr.extract.invoice"
            and feature not in own_model
            and not settings.invoice_extraction_model
            and "chat" in own_model
        ):
            update["model"] = chat.model
            sources["routes.ocr.extract.invoice.model"] = ValueSource(
                source="store", via="routes.chat.model"
            )
        if feature == "chat.reasoning" and feature not in own_enabled and feature in own_model:
            update["enabled"] = bool(route.model if "model" not in update else update["model"])
            sources["routes.chat.reasoning.enabled"] = store_src
        if update:
            routes[feature] = route.model_copy(update=update)


def _no_model(feature: str) -> bool:
    return feature == "ocr.engine"


def _check_routes(
    routes: dict[str, RouteConfig],
    connections: dict[str, ConnectionConfig],
    conn_errors: dict[str, str],
    errors: list[str],
) -> None:
    for feature, route in routes.items():
        conn = connections.get(route.connection_id)
        if conn is None:
            errors.append(f"{feature}: bağlantı bulunamadı: {route.connection_id}.")
            continue
        if not conn.enabled:
            errors.append(f"{feature}: bağlantı devre dışı: {conn.id}.")
            continue
        non_default = route.connection_id != ENV_DEFAULT_CONNECTION[feature]
        if conn.origin == "store" or non_default:
            if feature == "ocr.engine" and conn.kind != "datalab":
                errors.append(f"{feature}: yalnızca Datalab bağlantısı seçilebilir.")
            elif feature != "ocr.engine" and conn.kind == "datalab":
                errors.append(f"{feature}: Datalab bağlantısı bu özellikte kullanılamaz.")
        if not route.enabled:
            continue
        if conn.origin == "env":
            message = conn_errors.get(conn.id)
            if message:
                errors.append(message)
        elif not conn.base_url:
            errors.append(f"{feature}: {conn.id} bağlantısı için Temel URL zorunludur.")


def _resolve_globals(
    settings: Settings,
    snapshot: StoreSnapshot,
    sources: dict[str, ValueSource],
    errors: list[str],
) -> GlobalConfig:
    values: dict[str, Any] = {key: getattr(settings, key) for key in _GLOBAL_KEYS}
    for key in _GLOBAL_KEYS:
        sources[f"globals.{key}"] = _field_source(settings, key)
    for key, value in snapshot.settings.items():
        rule = _GLOBAL_RULES.get(key)
        if rule is None:
            errors.append(f"Bilinmeyen ayar: {key!r}.")
        elif not rule[0](value):
            errors.append(f"Ayar geçersiz: {key}.")
        else:
            values[key] = rule[1](value)
            sources[f"globals.{key}"] = ValueSource(source="store")
    return GlobalConfig(**values)


def resolve(
    settings: Settings,
    snapshot: StoreSnapshot | None = None,
    keyring: Any = None,
) -> ResolveResult:
    """Resolve store over env over file over default into a ``RuntimeConfig``."""
    snapshot = snapshot if snapshot is not None else StoreSnapshot.empty()
    connections, sources, conn_errors = _build_env_layer(settings)
    routes = _env_routes(settings, sources)
    env_conns = dict(connections)
    env_sources = dict(sources)
    errors: list[str] = []

    for sc in snapshot.connections.values():
        connections[sc.id] = _build_store_connection(
            sc, env_conns, env_sources, keyring, sources, errors
        )
    _apply_store_routes(settings, snapshot, routes, sources, errors)
    _check_routes(routes, connections, conn_errors, errors)
    globals_ = _resolve_globals(settings, snapshot, sources, errors)

    errors = list(dict.fromkeys(errors))
    if errors:
        return ResolveResult(config=None, errors=errors)
    config = RuntimeConfig(
        connections=connections,
        routes=routes,
        globals=globals_,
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
