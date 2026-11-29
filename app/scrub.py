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
    @staticmethod
    def _apply(record: logging.LogRecord, clean: str) -> None:
        # Prefer scrubbing msg and args in place: formatters such as uvicorn's
        # access formatter unpack record.args. Fall back to the flat message
        # when the in-place result would differ (e.g. a secret split across them).
        args = record.args
        msg = scrub(str(record.msg))
        try:
            if isinstance(args, tuple):
                new_args: object = tuple(scrub(a) if isinstance(a, str) else a for a in args)
            elif isinstance(args, dict):
                new_args = {k: scrub(v) if isinstance(v, str) else v for k, v in args.items()}
            else:
                new_args = None
            if new_args is not None and (msg % new_args) == clean:
                record.msg, record.args = msg, new_args
                return
        except Exception:  # noqa: BLE001
            pass
        record.msg, record.args = clean, None

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never lose a record over bad args
            # Mismatched args: flatten so no handler error path can print raw args.
            record.msg = scrub(str(record.msg))
            record.args = None
            message = clean = record.msg
        clean = scrub(message)
        if clean == message:
            pass  # nothing to mask: keep msg/args so structured formatters still work
        else:
            self._apply(record, clean)
        if record.exc_info and record.exc_info[0] is not None:
            if not record.exc_text:
                record.exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
        if record.exc_text:
            record.exc_text = scrub(record.exc_text)
        # The scrubbed exc_text is all a handler may see of the exception.
        record.exc_info = None
        if record.stack_info:
            record.stack_info = scrub(record.stack_info)
        return True


def _add_filter(handler: logging.Handler) -> None:
    if not any(isinstance(f, ScrubbingFilter) for f in handler.filters):
        handler.addFilter(ScrubbingFilter())


def install_log_filter() -> None:
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for handler in root.handlers:
        _add_filter(handler)
    # Loggers such as uvicorn's keep their own handlers and do not propagate.
    for candidate in list(logging.root.manager.loggerDict.values()):
        if isinstance(candidate, logging.Logger):
            for handler in candidate.handlers:
                _add_filter(handler)
