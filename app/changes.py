"""Audit diffs between two store snapshots (spec section 8).

Entries never carry key material: API keys are reported only as
``{"field": "api_key", "change": "set" | "replaced" | "removed"}``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from app.runtime_config import StoreConnection, StoreRoute, StoreSnapshot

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
