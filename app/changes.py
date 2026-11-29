"""Configuration operations and audit diffs (spec sections 4.7 and 8).

An operation is a pure function from one ``StoreSnapshot`` to the next; it
raises ``ChangeRejected`` with a Turkish message when the request makes no
sense.  Cross-entity validation (ranges, kinds, routes) is the resolver's job.

Audit entries never carry key material: API keys are reported only as
``{"field": "api_key", "change": "set" | "replaced" | "removed"}``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from app import scrub
from app.crypto import Keyring, connection_aad
from app.resolve import (
    CONNECTION_ID_RE,
    ENV_DEFAULT_CONNECTION,
    FOLLOWS_CHAT,
    GLOBAL_KEYS,
    RESERVED_CONNECTION_IDS,
    STORE_KINDS,
)
from app.runtime_config import (
    FEATURE_PARAMS,
    RuntimeConfig,
    StoreConnection,
    StoreRoute,
    StoreSnapshot,
)

CONNECTION_FIELDS = (
    "kind",
    "display_name",
    "base_url",
    "openrouter_referer",
    "openrouter_title",
    "env_fallback",
    "enabled",
)
ROUTE_FIELDS = ("connection_id", "model", "enabled")


@dataclass(frozen=True)
class EntityChange:
    entity: Literal["connection", "route", "setting"]
    entity_id: str
    changes: list[dict[str, Any]]


def _field(changes: list[dict[str, Any]], name: str, old: Any, new: Any) -> None:
    if old != new or type(old) is not type(new):
        changes.append({"field": name, "old": old, "new": new})


def _key_change(old: StoreConnection | None, new: StoreConnection | None) -> dict[str, Any] | None:
    old_ct = old.api_key_ct if old else None
    new_ct = new.api_key_ct if new else None
    if old_ct is None and new_ct is None:
        return None
    if old_ct is None:
        return {"field": "api_key", "change": "set"}
    if new_ct is None:
        return {"field": "api_key", "change": "removed"}
    if old_ct != new_ct:
        return {"field": "api_key", "change": "replaced"}
    return None


def _connection_changes(
    old: StoreConnection | None, new: StoreConnection | None
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for name in CONNECTION_FIELDS:
        _field(
            changes,
            name,
            getattr(old, name) if old else None,
            getattr(new, name) if new else None,
        )
    key = _key_change(old, new)
    if key:
        changes.append(key)
    return changes


def _route_changes(old: StoreRoute | None, new: StoreRoute | None) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for name in ROUTE_FIELDS:
        _field(
            changes,
            name,
            getattr(old, name) if old else None,
            getattr(new, name) if new else None,
        )
    old_params = old.params if old else {}
    new_params = new.params if new else {}
    for name in sorted(set(old_params) | set(new_params)):
        _field(changes, f"params.{name}", old_params.get(name), new_params.get(name))
    return changes


def diff(before: StoreSnapshot, after: StoreSnapshot) -> list[EntityChange]:
    result: list[EntityChange] = []
    for cid in sorted(set(before.connections) | set(after.connections)):
        changes = _connection_changes(before.connections.get(cid), after.connections.get(cid))
        if changes:
            result.append(EntityChange("connection", cid, changes))
    for feature in sorted(set(before.routes) | set(after.routes)):
        changes = _route_changes(before.routes.get(feature), after.routes.get(feature))
        if changes:
            result.append(EntityChange("route", feature, changes))
    for key in sorted(set(before.settings) | set(after.settings)):
        changes = []
        _field(changes, key, before.settings.get(key), after.settings.get(key))
        if changes:
            result.append(EntityChange("setting", key, changes))
    return result


# ---------------------------------------------------------------- operations


class ChangeRejected(Exception):
    def __init__(self, message_tr: str) -> None:
        super().__init__(message_tr)
        self.message_tr = message_tr


class _Clear:
    """Sentinel: remove the override.  ``None`` means "leave as is"."""

    _instance: _Clear | None = None

    def __new__(cls) -> _Clear:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "CLEAR"


CLEAR = _Clear()
Clear = _Clear
Op = Callable[[StoreSnapshot], StoreSnapshot]

_pasted_lock = threading.Lock()
_pasted_owner = object()
_pasted: set[str] = set()


def _remember_pasted(plaintext: str) -> None:
    """Mask a key typed into the UI in every log line, from the moment it is read."""
    with _pasted_lock:
        _pasted.add(plaintext)
        scrub.register_secrets(_pasted_owner, set(_pasted))


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_id(connection_id: str) -> None:
    if (
        connection_id.startswith("env:")
        or connection_id in RESERVED_CONNECTION_IDS
        or not CONNECTION_ID_RE.match(connection_id)
    ):
        raise ChangeRejected(
            "Bağlantı kimliği küçük harf, rakam ve tire içermeli, harf veya rakamla "
            "başlamalı ve en fazla 40 karakter olmalıdır."
        )


def _existing(snapshot: StoreSnapshot, connection_id: str) -> StoreConnection:
    found = snapshot.connections.get(connection_id)
    if found is None:
        raise ChangeRejected(f"Bağlantı bulunamadı: {connection_id}.")
    return found


def _with_connection(snapshot: StoreSnapshot, conn: StoreConnection) -> StoreSnapshot:
    return replace(snapshot, connections={**snapshot.connections, conn.id: conn})


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def upsert_connection(
    id: str,
    *,
    kind: str,
    display_name: str | None,
    base_url: str | None,
    openrouter_referer: str | None,
    openrouter_title: str | None,
    enabled: bool,
) -> Op:
    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        _check_id(id)
        if kind not in STORE_KINDS:
            raise ChangeRejected(f"Bağlantı türü geçersiz: {kind!r}.")
        now = _now()
        old = snapshot.connections.get(id)
        fields = dict(
            kind=kind,
            display_name=_blank_to_none(display_name),
            base_url=_blank_to_none(base_url),
            openrouter_referer=_blank_to_none(openrouter_referer),
            openrouter_title=_blank_to_none(openrouter_title),
            enabled=enabled,
            updated_at=now,
        )
        if old is None:
            conn = StoreConnection(
                id=id, env_fallback=None, api_key_ct=None, api_key_nonce=None,
                api_key_kid=None, api_key_set_at=None, created_at=now, **fields,
            )
        else:
            conn = replace(old, **fields)
        return _with_connection(snapshot, conn)

    return op


def set_connection_key(id: str, plaintext: str, keyring: Keyring) -> Op:
    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        key = (plaintext or "").strip()
        if not key:
            return snapshot  # "unchanged"
        if not keyring.available:
            raise ChangeRejected(
                "Ana anahtar kullanılamıyor; anahtar kaydedilemez. "
                "Ana anahtar dosyasını kontrol edin."
            )
        conn = _existing(snapshot, id)
        _remember_pasted(key)
        enc = keyring.encrypt(key, connection_aad(id))
        now = _now()
        return _with_connection(
            snapshot,
            replace(
                conn, api_key_ct=enc.ciphertext, api_key_nonce=enc.nonce,
                api_key_kid=enc.kid, api_key_set_at=now, updated_at=now,
            ),
        )

    return op


def remove_connection_key(id: str) -> Op:
    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        conn = _existing(snapshot, id)
        return _with_connection(
            snapshot,
            replace(
                conn, api_key_ct=None, api_key_nonce=None, api_key_kid=None,
                api_key_set_at=None, updated_at=_now(),
            ),
        )

    return op


def delete_connection(id: str) -> Op:
    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        _existing(snapshot, id)
        users = sorted(f for f, r in snapshot.routes.items() if r.connection_id == id)
        if users:
            raise ChangeRejected(
                f"Bağlantı bir özellik tarafından kullanılıyor: {', '.join(users)}."
            )
        remaining = {k: v for k, v in snapshot.connections.items() if k != id}
        return replace(snapshot, connections=remaining)

    return op


def upsert_route(
    feature: str,
    *,
    connection_id: str | None | Clear,
    model: str | None | Clear,
    enabled: bool | None | Clear,
    params: dict[str, Any | Clear],
) -> Op:
    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        if feature not in FEATURE_PARAMS:
            raise ChangeRejected(f"Bilinmeyen özellik: {feature!r}.")
        param_model = FEATURE_PARAMS[feature]
        allowed = set(param_model.model_fields) if param_model else set()
        unknown = sorted(set(params) - allowed)
        if unknown:
            raise ChangeRejected(f"{feature}: bilinmeyen parametre: {', '.join(unknown)}.")
        if isinstance(model, str) and not model.strip():
            raise ChangeRejected(f"{feature}: model boş olamaz.")
        old = snapshot.routes.get(feature) or StoreRoute(
            feature=feature, connection_id=None, model=None, enabled=None, params={},
            updated_at=_now(),
        )

        def pick(new: Any, current: Any) -> Any:
            if new is None:
                return current
            return None if isinstance(new, _Clear) else new

        new_params = dict(old.params)
        for name, value in params.items():
            if isinstance(value, _Clear):
                new_params.pop(name, None)
            else:
                new_params[name] = value
        route = replace(
            old,
            connection_id=pick(connection_id, old.connection_id),
            model=pick(model.strip() if isinstance(model, str) else model, old.model),
            enabled=pick(enabled, old.enabled),
            params=new_params,
            updated_at=_now(),
        )
        routes = {k: v for k, v in snapshot.routes.items() if k != feature}
        if not (
            route.connection_id is not None or route.model is not None
            or route.enabled is not None or route.params
        ):
            return replace(snapshot, routes=routes)  # nothing overridden: drop the row
        routes[feature] = route
        return replace(snapshot, routes=routes)

    return op


def set_settings(values: dict[str, Any | Clear]) -> Op:
    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        unknown = sorted(set(values) - set(GLOBAL_KEYS))
        if unknown:
            raise ChangeRejected(f"Bilinmeyen ayar: {', '.join(unknown)}.")
        merged = dict(snapshot.settings)
        for key, value in values.items():
            if isinstance(value, _Clear):
                merged.pop(key, None)
            else:
                merged[key] = value
        return replace(snapshot, settings=merged)

    return op


def take_over(
    env_id: str,
    *,
    new_id: str,
    config: RuntimeConfig,
    copy_key: bool,
    keyring: Keyring,
) -> Op:
    """Copy an environment connection into the store (spec section 4.7)."""

    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        env = config.connections.get(env_id)
        if env is None or env.origin != "env":
            raise ChangeRejected(f"Ortam bağlantısı bulunamadı: {env_id}.")
        _check_id(new_id)
        if new_id in snapshot.connections:
            raise ChangeRejected(f"Bu kimlikte bir bağlantı zaten var: {new_id}.")
        if copy_key and not keyring.available:
            raise ChangeRejected(
                "Ana anahtar kullanılamıyor; anahtar kopyalanamaz. "
                "Ana anahtar dosyasını kontrol edin."
            )
        now = _now()
        conn = StoreConnection(
            id=new_id,
            kind=env.kind if env.kind in STORE_KINDS else "openai_compatible",
            display_name=env.display_name,
            base_url=None,
            openrouter_referer=None,
            openrouter_title=None,
            env_fallback=env_id,
            api_key_ct=None, api_key_nonce=None, api_key_kid=None, api_key_set_at=None,
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        if copy_key and env.api_key and env.api_key.get_secret_value():
            enc = keyring.encrypt(env.api_key.get_secret_value(), connection_aad(new_id))
            conn = replace(
                conn, api_key_ct=enc.ciphertext, api_key_nonce=enc.nonce,
                api_key_kid=enc.kid, api_key_set_at=now,
            )
        routes = dict(snapshot.routes)
        for feature, default in ENV_DEFAULT_CONNECTION.items():
            current = routes.get(feature)
            explicit = current.connection_id if current else None
            if explicit == env_id or (
                explicit is None and default == env_id and feature not in FOLLOWS_CHAT
            ):
                routes[feature] = (
                    replace(current, connection_id=new_id, updated_at=now)
                    if current
                    else StoreRoute(feature, new_id, None, None, {}, now)
                )
        return _with_connection(replace(snapshot, routes=routes), conn)

    return op
