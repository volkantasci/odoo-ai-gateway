"""SQLite configuration store (spec section 6).

One short-lived connection per operation, autocommit mode with explicit
``BEGIN IMMEDIATE`` for every write.  Audit rows never hold key material.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.changes import diff
from app.crypto import EncryptedValue, Keyring, connection_aad
from app.runtime_config import StoreConnection, StoreRoute, StoreSnapshot

# MIGRATIONS[n - 1] migrates the schema from version n - 1 to version n.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE connections(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, display_name TEXT,
        base_url TEXT, openrouter_referer TEXT, openrouter_title TEXT,
        env_fallback TEXT,
        api_key_ct BLOB, api_key_nonce BLOB, api_key_kid TEXT, api_key_set_at TEXT,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE feature_routes(
        feature TEXT PRIMARY KEY,
        connection_id TEXT REFERENCES connections(id) ON DELETE RESTRICT,
        model TEXT, enabled INTEGER, params_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL);
    CREATE TABLE settings(
        key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE audit_log(
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, source_ip TEXT,
        action TEXT NOT NULL, entity TEXT NOT NULL, entity_id TEXT,
        changes_json TEXT NOT NULL DEFAULT '[]', outcome TEXT NOT NULL);
    CREATE TABLE admin_sessions(
        token_hash BLOB PRIMARY KEY, csrf_token TEXT NOT NULL,
        created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        source_ip TEXT, user_agent TEXT)
    """,
]
SCHEMA_VERSION = len(MIGRATIONS)

_KEY_ENTRY_FIELDS = ("field", "change", "via")


class StaleSnapshot(Exception):
    """The database changed since the caller's snapshot was taken."""


@dataclass(frozen=True)
class AuditContext:
    actor: str
    source_ip: str | None
    action: str


@dataclass(frozen=True)
class AuditEntry:
    at: str
    actor: str
    source_ip: str | None
    action: str
    entity: str
    entity_id: str | None
    changes: list[dict[str, Any]] = field(default_factory=list)
    outcome: str = "ok"
    id: int | None = None


@dataclass(frozen=True)
class SessionRow:
    token_hash: bytes
    csrf_token: str
    created_at: str
    last_seen_at: str
    expires_at: str
    source_ip: str | None
    user_agent: str | None


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Key entries keep only field/change/via, whatever the caller passed."""
    cleaned = []
    for entry in changes:
        if entry.get("field") == "api_key":
            cleaned.append({k: entry[k] for k in _KEY_ENTRY_FIELDS if k in entry})
        else:
            cleaned.append(entry)
    return cleaned


def _bool_or_none(value: Any) -> bool | None:
    return None if value is None else bool(value)


class Store:
    def __init__(self, path: str) -> None:
        self.path = path

    # -- connection helpers -------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    # -- schema -------------------------------------------------------------

    def init(self) -> None:
        if not os.path.exists(self.path):
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self._write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            current = int(row[0]) if row else 0
            if current > SCHEMA_VERSION:
                raise RuntimeError(f"database schema {current} is newer than {SCHEMA_VERSION}")
            for script in MIGRATIONS[current:]:
                for statement in script.split(";"):
                    if statement.strip():
                        db.execute(statement)
            db.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('config_version', '0')")

    # -- snapshot -----------------------------------------------------------

    @staticmethod
    def _read_snapshot(db: sqlite3.Connection) -> StoreSnapshot:
        version = int(db.execute("SELECT value FROM meta WHERE key='config_version'").fetchone()[0])
        connections = {}
        for r in db.execute(
            "SELECT id, kind, display_name, base_url, openrouter_referer, openrouter_title, "
            "env_fallback, api_key_ct, api_key_nonce, api_key_kid, api_key_set_at, enabled, "
            "created_at, updated_at FROM connections"
        ):
            connections[r[0]] = StoreConnection(
                id=r[0], kind=r[1], display_name=r[2], base_url=r[3],
                openrouter_referer=r[4], openrouter_title=r[5], env_fallback=r[6],
                api_key_ct=r[7], api_key_nonce=r[8], api_key_kid=r[9], api_key_set_at=r[10],
                enabled=bool(r[11]), created_at=r[12], updated_at=r[13],
            )
        routes = {}
        for r in db.execute(
            "SELECT feature, connection_id, model, enabled, params_json, updated_at "
            "FROM feature_routes"
        ):
            routes[r[0]] = StoreRoute(
                feature=r[0], connection_id=r[1], model=r[2], enabled=_bool_or_none(r[3]),
                params=json.loads(r[4]), updated_at=r[5],
            )
        settings = {k: json.loads(v) for k, v in db.execute("SELECT key, value_json FROM settings")}
        return StoreSnapshot(connections, routes, settings, version)

    def snapshot(self) -> StoreSnapshot:
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            try:
                return self._read_snapshot(db)
            finally:
                db.execute("COMMIT")

    # -- writes -------------------------------------------------------------

    @staticmethod
    def _bump(db: sqlite3.Connection) -> int:
        row = db.execute("SELECT value FROM meta WHERE key='config_version'").fetchone()
        version = int(row[0]) + 1
        db.execute("UPDATE meta SET value=? WHERE key='config_version'", (str(version),))
        return version

    @staticmethod
    def _insert_audit(db: sqlite3.Connection, e: AuditEntry) -> None:
        db.execute(
            "INSERT INTO audit_log(at, actor, source_ip, action, entity, entity_id, "
            "changes_json, outcome) VALUES(?,?,?,?,?,?,?,?)",
            (e.at, e.actor, e.source_ip, e.action, e.entity, e.entity_id,
             json.dumps(_clean_changes(e.changes)), e.outcome),
        )

    def persist(self, before: StoreSnapshot, after: StoreSnapshot, audit: AuditContext) -> int:
        changes = diff(before, after)
        if audit.action == "takeover":
            for ec in changes:
                for entry in ec.changes:
                    if entry.get("field") == "api_key" and entry.get("change") == "set":
                        entry["via"] = "takeover"
        now = _now()
        with self._write() as db:
            current = int(
                db.execute("SELECT value FROM meta WHERE key='config_version'").fetchone()[0]
            )
            if current != before.config_version:
                raise StaleSnapshot(f"config_version {before.config_version} != {current}")

            for feature in before.routes.keys() - after.routes.keys():
                db.execute("DELETE FROM feature_routes WHERE feature=?", (feature,))
            for key in before.settings.keys() - after.settings.keys():
                db.execute("DELETE FROM settings WHERE key=?", (key,))
            for cid, c in after.connections.items():
                db.execute(
                    "INSERT INTO connections(id, kind, display_name, base_url, "
                    "openrouter_referer, openrouter_title, env_fallback, api_key_ct, "
                    "api_key_nonce, api_key_kid, api_key_set_at, enabled, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                    "kind=excluded.kind, display_name=excluded.display_name, "
                    "base_url=excluded.base_url, openrouter_referer=excluded.openrouter_referer, "
                    "openrouter_title=excluded.openrouter_title, "
                    "env_fallback=excluded.env_fallback, api_key_ct=excluded.api_key_ct, "
                    "api_key_nonce=excluded.api_key_nonce, api_key_kid=excluded.api_key_kid, "
                    "api_key_set_at=excluded.api_key_set_at, enabled=excluded.enabled, "
                    "created_at=excluded.created_at, updated_at=excluded.updated_at",
                    (cid, c.kind, c.display_name, c.base_url, c.openrouter_referer,
                     c.openrouter_title, c.env_fallback, c.api_key_ct, c.api_key_nonce,
                     c.api_key_kid, c.api_key_set_at, int(c.enabled), c.created_at, c.updated_at),
                )
            for feature, r in after.routes.items():
                db.execute(
                    "INSERT INTO feature_routes(feature, connection_id, model, enabled, "
                    "params_json, updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(feature) DO UPDATE "
                    "SET connection_id=excluded.connection_id, model=excluded.model, "
                    "enabled=excluded.enabled, params_json=excluded.params_json, "
                    "updated_at=excluded.updated_at",
                    (feature, r.connection_id, r.model,
                     None if r.enabled is None else int(r.enabled),
                     json.dumps(r.params, sort_keys=True), r.updated_at),
                )
            for key, value in after.settings.items():
                db.execute(
                    "INSERT INTO settings(key, value_json, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
                    "updated_at=CASE WHEN value_json=excluded.value_json "
                    "THEN updated_at ELSE excluded.updated_at END",
                    (key, json.dumps(value), now),
                )
            # Connections last so routes that pointed at them are already gone.
            for cid in before.connections.keys() - after.connections.keys():
                db.execute("DELETE FROM connections WHERE id=?", (cid,))

            for ec in changes:
                self._insert_audit(
                    db,
                    AuditEntry(now, audit.actor, audit.source_ip, audit.action,
                               ec.entity, ec.entity_id, ec.changes, "ok"),
                )
            return self._bump(db)

    def reencrypt_all(self, keyring: Keyring) -> int:
        count = 0
        with self._write() as db:
            rows = db.execute(
                "SELECT id, api_key_ct, api_key_nonce, api_key_kid FROM connections "
                "WHERE api_key_ct IS NOT NULL"
            ).fetchall()
            for cid, ct, nonce, kid in rows:
                aad = connection_aad(cid)
                plain = keyring.decrypt(EncryptedValue(ct, nonce, kid), aad)
                new = keyring.encrypt(plain, aad)
                db.execute(
                    "UPDATE connections SET api_key_ct=?, api_key_nonce=?, api_key_kid=? "
                    "WHERE id=?",
                    (new.ciphertext, new.nonce, new.kid, cid),
                )
                count += 1
            if count:
                self._bump(db)
        return count

    # -- audit --------------------------------------------------------------

    def append_audit(self, entry: AuditEntry) -> None:
        with self._write() as db:
            self._insert_audit(db, entry)

    def list_audit(self, page: int, per_page: int = 50) -> list[AuditEntry]:
        offset = max(page - 1, 0) * per_page
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id, at, actor, source_ip, action, entity, entity_id, changes_json, "
                "outcome FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?",
                (per_page, offset),
            ).fetchall()
        return [
            AuditEntry(at=r[1], actor=r[2], source_ip=r[3], action=r[4], entity=r[5],
                       entity_id=r[6], changes=json.loads(r[7]), outcome=r[8], id=r[0])
            for r in rows
        ]

    def count_audit(self) -> int:
        with closing(self._connect()) as db:
            return db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]

    # -- sessions -----------------------------------------------------------

    def create_session(self, row: SessionRow) -> None:
        with self._write() as db:
            db.execute(
                "INSERT INTO admin_sessions(token_hash, csrf_token, created_at, last_seen_at, "
                "expires_at, source_ip, user_agent) VALUES(?,?,?,?,?,?,?)",
                (row.token_hash, row.csrf_token, row.created_at, row.last_seen_at,
                 row.expires_at, row.source_ip, row.user_agent),
            )

    def get_session(self, token_hash: bytes) -> SessionRow | None:
        with closing(self._connect()) as db:
            r = db.execute(
                "SELECT token_hash, csrf_token, created_at, last_seen_at, expires_at, "
                "source_ip, user_agent FROM admin_sessions WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
        return SessionRow(bytes(r[0]), *r[1:]) if r else None

    def touch_session(self, token_hash: bytes, at: str) -> None:
        with self._write() as db:
            db.execute("UPDATE admin_sessions SET last_seen_at=? WHERE token_hash=?",
                       (at, token_hash))

    def delete_session(self, token_hash: bytes) -> None:
        with self._write() as db:
            db.execute("DELETE FROM admin_sessions WHERE token_hash=?", (token_hash,))

    def delete_expired_sessions(self, now: str) -> int:
        with self._write() as db:
            return db.execute("DELETE FROM admin_sessions WHERE expires_at<=?", (now,)).rowcount
