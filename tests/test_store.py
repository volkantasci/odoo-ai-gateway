import json
import os
import sqlite3
import stat
from dataclasses import replace

import pytest

from app.crypto import Keyring, connection_aad, generate_master_key, write_secret_file
from app.runtime_config import StoreConnection, StoreRoute, StoreSnapshot
from app.store import (
    SCHEMA_VERSION,
    AuditContext,
    AuditEntry,
    SessionRow,
    StaleSnapshot,
    Store,
)

NOW = "2026-11-07T10:00:00Z"
CTX = AuditContext(actor="admin", source_ip="10.0.0.1", action="update")


def conn(**kw):
    base = dict(
        id="c1", kind="openrouter", display_name="Bir", base_url=None,
        openrouter_referer=None, openrouter_title=None, env_fallback=None,
        api_key_ct=None, api_key_nonce=None, api_key_kid=None, api_key_set_at=None,
        enabled=True, created_at=NOW, updated_at=NOW,
    )
    base.update(kw)
    return StoreConnection(**base)


def route(**kw):
    base = dict(feature="chat", connection_id="c1", model="m", enabled=True,
                params={"temperature": 0.5}, updated_at=NOW)
    base.update(kw)
    return StoreRoute(**base)


def meta(path, key):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0]


def test_init_creates_schema_with_mode_0600(tmp_path):
    p = str(tmp_path / "g.db")
    s = Store(p)
    s.init()
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    assert meta(p, "schema_version") == str(SCHEMA_VERSION) == "1"
    assert meta(p, "config_version") == "0"
    with sqlite3.connect(p) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    s.persist(StoreSnapshot.empty(), StoreSnapshot(connections={"c1": conn()}), CTX)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(p + suffix):
            assert stat.S_IMODE(os.stat(p + suffix).st_mode) == 0o600


def test_init_is_idempotent(tmp_path):
    p = str(tmp_path / "g.db")
    s = Store(p)
    s.init()
    s.persist(StoreSnapshot.empty(), StoreSnapshot(connections={"c1": conn()}), CTX)
    s.init()
    assert meta(p, "config_version") == "1"
    assert "c1" in s.snapshot().connections


def test_empty_snapshot(store):
    assert store.snapshot() == StoreSnapshot.empty()


def test_persist_round_trip_and_version_bump(store):
    c = conn(api_key_ct=b"\x01\x02", api_key_nonce=b"n" * 12, api_key_kid="abcd1234",
             api_key_set_at=NOW, base_url="https://u", enabled=False)
    after = StoreSnapshot(
        connections={"c1": c},
        routes={"chat": route(), "image": route(feature="image", connection_id=None,
                                                model=None, enabled=None, params={})},
        settings={"callback_retries": 4, "ocr_webhook_enabled": False, "odoo_webhook_path": "/p"},
    )
    v = store.persist(StoreSnapshot.empty(), after, CTX)
    assert v == 1
    snap = store.snapshot()
    assert snap == replace(after, config_version=1)
    assert snap.connections["c1"].enabled is False
    assert snap.routes["image"].enabled is None and snap.routes["image"].connection_id is None
    # update + delete
    after2 = StoreSnapshot(
        connections={"c1": replace(c, display_name="Iki")},
        routes={"chat": route(model="z")},
        settings={"callback_retries": 5},
        config_version=1,
    )
    assert store.persist(snap, after2, CTX) == 2
    snap2 = store.snapshot()
    assert snap2 == replace(after2, config_version=2)


def test_persist_writes_one_audit_row_per_changed_entity(store):
    after = StoreSnapshot(connections={"c1": conn()}, routes={"chat": route()},
                          settings={"callback_retries": 4})
    store.persist(StoreSnapshot.empty(), after, CTX)
    rows = store.list_audit(1)
    assert store.count_audit() == 3
    assert {(r.entity, r.entity_id) for r in rows} == {
        ("connection", "c1"), ("route", "chat"), ("setting", "callback_retries")}
    assert all(r.actor == "admin" and r.source_ip == "10.0.0.1" and r.action == "update"
               and r.outcome == "ok" for r in rows)
    setting = next(r for r in rows if r.entity == "setting")
    assert setting.changes == [{"field": "callback_retries", "old": None, "new": 4}]


def test_persist_audit_has_no_key_material(store):
    c = conn(api_key_ct=b"\xde\xad\xbe\xef" * 8, api_key_nonce=b"\x11" * 12,
             api_key_kid="abcd1234", api_key_set_at=NOW)
    store.persist(StoreSnapshot.empty(), StoreSnapshot(connections={"c1": c}), CTX)
    entry = store.list_audit(1)[0]
    text = json.dumps(entry.changes)
    assert {"field": "api_key", "change": "set"} in entry.changes
    assert "deadbeef" not in text and "abcd1234" not in text
    with sqlite3.connect(store.path) as db:
        raw = db.execute("SELECT changes_json FROM audit_log").fetchall()
    assert all("deadbeef" not in r[0] and "abcd1234" not in r[0] for r in raw)


def test_persist_rejects_stale_snapshot(store):
    after = StoreSnapshot(connections={"c1": conn()})
    store.persist(StoreSnapshot.empty(), after, CTX)
    with pytest.raises(StaleSnapshot):
        store.persist(StoreSnapshot.empty(), StoreSnapshot(settings={"a": 1}), CTX)
    assert store.snapshot().settings == {}
    assert store.count_audit() == 1


def test_persist_is_atomic(store):
    # route referencing a missing connection violates the FK -> nothing is written
    after = StoreSnapshot(connections={"c1": conn()},
                          routes={"chat": route(connection_id="missing")})
    with pytest.raises(sqlite3.IntegrityError):
        store.persist(StoreSnapshot.empty(), after, CTX)
    assert store.snapshot() == StoreSnapshot.empty()
    assert store.count_audit() == 0


def test_route_fk_restricts_connection_delete(store):
    after = StoreSnapshot(connections={"c1": conn()}, routes={"chat": route()})
    store.persist(StoreSnapshot.empty(), after, CTX)
    snap = store.snapshot()
    with pytest.raises(sqlite3.IntegrityError):
        store.persist(snap, StoreSnapshot(routes=snap.routes, config_version=1), CTX)
    # deleting the route and the connection together is fine
    assert store.persist(snap, StoreSnapshot(config_version=1), CTX) == 2


def entry(i):
    return AuditEntry(at=f"2026-11-07T10:{i // 60:02d}:{i % 60:02d}Z", actor="admin",
                      source_ip=None, action=f"a{i}", entity="session", entity_id=None,
                      changes=[], outcome="ok")


def test_audit_pagination_newest_first(store):
    for i in range(120):
        store.append_audit(entry(i))
    assert store.count_audit() == 120
    p1 = store.list_audit(1)
    assert len(p1) == 50 and p1[0].action == "a119" and p1[-1].action == "a70"
    assert len(store.list_audit(2)) == 50
    p3 = store.list_audit(3)
    assert len(p3) == 20 and p3[-1].action == "a0"
    assert store.list_audit(4) == []
    assert len(store.list_audit(1, per_page=10)) == 10


def test_append_audit_strips_key_values(store):
    e = AuditEntry(at=NOW, actor="admin", source_ip=None, action="x", entity="connection",
                   entity_id="c1", outcome="ok",
                   changes=[{"field": "api_key", "change": "set", "via": "takeover",
                             "old": "SENTINEL-KEY-DO-NOT-RENDER",
                              "new": "SENTINEL-KEY-DO-NOT-RENDER"}])
    store.append_audit(e)
    got = store.list_audit(1)[0]
    assert got.changes == [{"field": "api_key", "change": "set", "via": "takeover"}]


def session(n=1, expires="2026-11-07T12:00:00Z"):
    return SessionRow(token_hash=bytes([n]) * 32, csrf_token="csrf", created_at=NOW,
                      last_seen_at=NOW, expires_at=expires, source_ip="1.2.3.4",
                      user_agent="ua")


def test_sessions(store):
    s = session()
    store.create_session(s)
    assert store.get_session(s.token_hash) == s
    store.touch_session(s.token_hash, "2026-11-07T10:05:00Z")
    assert store.get_session(s.token_hash).last_seen_at == "2026-11-07T10:05:00Z"
    store.create_session(session(2, expires="2026-11-07T09:00:00Z"))
    assert store.delete_expired_sessions("2026-11-07T10:00:00Z") == 1
    assert store.get_session(bytes([2]) * 32) is None
    store.delete_session(s.token_hash)
    assert store.get_session(s.token_hash) is None


def make_ring(tmp_path, name):
    p = str(tmp_path / name)
    write_secret_file(p, generate_master_key() + "\n")
    return p


def test_reencrypt_all(store, tmp_path):
    old = make_ring(tmp_path, "old.key")
    new = make_ring(tmp_path, "new.key")
    r_old = Keyring.load(old, None)
    enc = r_old.encrypt("SENTINEL-KEY-DO-NOT-RENDER", connection_aad("c1"))
    c = conn(api_key_ct=enc.ciphertext, api_key_nonce=enc.nonce, api_key_kid=enc.kid,
             api_key_set_at=NOW)
    store.persist(StoreSnapshot.empty(),
                  StoreSnapshot(connections={"c1": c, "c2": conn(id="c2")}), CTX)
    r_new = Keyring.load(new, old)
    assert store.reencrypt_all(r_new) == 1
    got = store.snapshot().connections["c1"]
    assert got.api_key_kid == r_new.current_kid != enc.kid
    from app.crypto import EncryptedValue
    assert r_new.decrypt(EncryptedValue(got.api_key_ct, got.api_key_nonce, got.api_key_kid),
                         connection_aad("c1")) == "SENTINEL-KEY-DO-NOT-RENDER"
    assert store.snapshot().config_version == 2  # rotation bumps config_version


def test_reencrypt_all_rolls_back_on_failure(store, tmp_path):
    old = make_ring(tmp_path, "old.key")
    other = make_ring(tmp_path, "other.key")
    r_old = Keyring.load(old, None)
    cs = {}
    for cid in ("c1", "c2"):
        enc = r_old.encrypt("k-" + cid, connection_aad(cid))
        cs[cid] = conn(id=cid, api_key_ct=enc.ciphertext, api_key_nonce=enc.nonce,
                       api_key_kid=enc.kid, api_key_set_at=NOW)
    store.persist(StoreSnapshot.empty(), StoreSnapshot(connections=cs), CTX)
    before = store.snapshot()
    from app.crypto import KeyUnavailable
    with pytest.raises(KeyUnavailable):
        store.reencrypt_all(Keyring.load(other, None))
    assert store.snapshot() == before


def test_takeover_audit_marks_copied_key_via_takeover(store):
    from dataclasses import replace as _replace

    from app.runtime_config import StoreConnection
    from app.store import AuditContext

    before = store.snapshot()
    conn = StoreConnection(
        id="c1", kind="openai", display_name=None, base_url=None, openrouter_referer=None,
        openrouter_title=None, env_fallback=None, api_key_ct=b"ct", api_key_nonce=b"n" * 12,
        api_key_kid="k", api_key_set_at="2026-11-07T10:00:00Z", enabled=True,
        created_at="2026-11-07T10:00:00Z", updated_at="2026-11-07T10:00:00Z",
    )
    after = _replace(before, connections={"c1": conn})
    store.persist(before, after, AuditContext("admin", "127.0.0.1", "takeover"))
    changes = store.list_audit(1)[0].changes
    assert {"field": "api_key", "change": "set", "via": "takeover"} in changes
