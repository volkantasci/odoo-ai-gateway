"""Process-wide scrubbing of provider keys from logs and error messages."""

from __future__ import annotations

import logging
import re
import threading
import traceback

MASK = "***"

_BEARER = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_SK_TOKEN = re.compile(r"sk-[A-Za-z0-9_\-]{12,}")

_lock = threading.Lock()
_by_owner: dict[int, tuple[object, frozenset[str]]] = {}
_ordered: tuple[str, ...] = ()


def _rebuild() -> None:
    global _ordered
    merged: set[str] = set()
    for _owner, secrets in _by_owner.values():
        merged |= secrets
    # Longer secrets first so a secret that contains another is fully masked.
    _ordered = tuple(sorted(merged, key=len, reverse=True))


def register_secrets(owner: object, secrets: set[str]) -> None:
    clean = frozenset(s for s in secrets if s)
    with _lock:
        _by_owner[id(owner)] = (owner, clean)
        _rebuild()


def unregister_secrets(owner: object) -> None:
    with _lock:
        _by_owner.pop(id(owner), None)
        _rebuild()


def scrub(text: str) -> str:
    if not text:
        return text
    for secret in _ordered:
        if secret in text:
            text = text.replace(secret, MASK)
    text = _BEARER.sub(lambda m: m.group(1) + MASK, text)
    return _SK_TOKEN.sub(MASK, text)


class ScrubbingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never lose a record over bad args
            message = str(record.msg)
        record.msg = scrub(message)
        record.args = None
        if record.exc_info and record.exc_info[0] is not None:
            if not record.exc_text:
                record.exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
        if record.exc_text:
            record.exc_text = scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = scrub(record.stack_info)
        return True


def install_log_filter() -> None:
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for handler in root.handlers:
        if not any(isinstance(f, ScrubbingFilter) for f in handler.filters):
            handler.addFilter(ScrubbingFilter())
