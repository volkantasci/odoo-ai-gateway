"""Form parsing for the admin pages (spec 7.5 "Form semantics").

One rule for every non-key field: a present, empty input means "clear the override"
(``CLEAR``); an input that is absent from the form means "leave as is" (``None``).
Booleans are three-way: ``inherit`` (clear), ``on``, ``off``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.changes import CLEAR, ChangeRejected, Clear
from app.resolve import GLOBAL_KEYS
from app.runtime_config import FEATURE_PARAMS, RuntimeConfig

# (name, kind, Turkish label); kind is float | int | str | bool | mode
ROUTE_PARAMS: dict[str, list[tuple[str, str, str]]] = {
    "chat": [
        ("temperature", "float", "Sıcaklık"),
        ("max_tokens", "int", "Azami token"),
        ("retries", "int", "Yeniden deneme sayısı"),
    ],
    "embeddings": [
        ("dimensions", "int", "Boyut"),
        ("allow_truncate", "bool", "Kısaltmaya izin ver"),
        ("input_type", "str", "Girdi türü"),
    ],
    "ocr.engine": [
        ("mode", "mode", "Mod"),
        ("timeout_seconds", "float", "Zaman aşımı (sn)"),
        ("poll_interval_seconds", "float", "Yoklama aralığı (sn)"),
    ],
    "ocr.extract.invoice": [("max_tokens", "int", "Azami token")],
}

SETTINGS_FIELDS: list[tuple[str, str, str]] = [
    ("request_timeout_seconds", "float", "İstek zaman aşımı (sn)"),
    ("connect_timeout_seconds", "float", "Bağlantı zaman aşımı (sn)"),
    ("odoo_webhook_base_url", "str", "Odoo webhook temel URL"),
    ("odoo_webhook_path", "str", "Odoo webhook yolu"),
    ("callback_timeout_seconds", "float", "Geri çağrı zaman aşımı (sn)"),
    ("callback_retries", "int", "Geri çağrı deneme sayısı"),
    ("ocr_webhook_enabled", "bool", "OCR webhook"),
    ("ocr_webhook_timeout_seconds", "float", "OCR webhook zaman aşımı (sn)"),
    ("allow_inline_images", "bool", "Satır içi görsellere izin ver"),
]
assert {k for k, _, _ in SETTINGS_FIELDS} == set(GLOBAL_KEYS)

OCR_WEBHOOK_KEYS = ("ocr_webhook_enabled", "ocr_webhook_timeout_seconds")


def _clean(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _tri(value: str) -> bool | Clear:
    text = _clean(value)
    if text == "on":
        return True
    if text == "off":
        return False
    return CLEAR


def _convert(text: str, kind: str, label: str) -> Any:
    if kind == "bool":
        return _tri(text)
    text = text.strip()
    if not text:
        return CLEAR
    if kind in ("float", "int"):
        try:
            return float(text.replace(",", ".")) if kind == "float" else int(text)
        except ValueError:
            raise ChangeRejected(f"{label}: geçerli bir sayı olmalıdır.") from None
    return text


def parse_route_form(form: Mapping[str, str], feature: str) -> dict[str, Any]:
    """Keyword arguments for ``upsert_route`` from a submitted route form."""
    if feature not in FEATURE_PARAMS:
        raise ChangeRejected(f"Bilinmeyen özellik: {feature!r}.")

    def text_or_clear(name: str) -> str | None | Clear:
        if name not in form:
            return None
        return _clean(form[name]) or CLEAR

    enabled: bool | None | Clear = None
    if "enabled" in form:
        enabled = _tri(form["enabled"])
    params: dict[str, Any] = {}
    for name, kind, label in ROUTE_PARAMS.get(feature, []):
        field = f"param_{name}"
        if field in form:
            params[name] = _convert(form[field], kind, label)
    return {
        "connection_id": text_or_clear("connection_id"),
        "model": text_or_clear("model"),
        "enabled": enabled,
        "params": params,
    }


def parse_settings_form(form: Mapping[str, str]) -> dict[str, Any | Clear]:
    values: dict[str, Any | Clear] = {}
    for key, kind, label in SETTINGS_FIELDS:
        if key in form:
            values[key] = _convert(form[key], kind, label)
    return values


def embeddings_change_needs_confirmation(before: RuntimeConfig, after: RuntimeConfig) -> bool:
    """True when the effective embeddings model, dimensions or base URL change while on.

    Compares *effective* values, so taking over ``env:embeddings`` (same model, dimensions
    and URL behind a new connection id) is not a change, while editing the base URL of a
    store connection the embeddings route uses is.
    """
    new = after.routes.get("embeddings")
    old = before.routes.get("embeddings")
    if new is None or old is None or not new.enabled:
        return False
    if new.model != old.model or new.params.get("dimensions") != old.params.get("dimensions"):
        return True
    old_conn = before.connections.get(old.connection_id)
    new_conn = after.connections.get(new.connection_id)
    return (old_conn.base_url if old_conn else None) != (new_conn.base_url if new_conn else None)
