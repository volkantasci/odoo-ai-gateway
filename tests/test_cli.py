import base64
import getpass
import stat

from app.admin.__main__ import main


def test_gen_master_key_writes_0600_and_prints_nothing_secret(tmp_path, capsys):
    p = tmp_path / "m.key"
    assert main(["gen-master-key", "--output", str(p)]) == 0
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    content = p.read_text().strip()
    assert len(base64.b64decode(content, validate=True)) == 32
    out = capsys.readouterr()
    assert content not in out.out and content not in out.err


def test_gen_master_key_refuses_overwrite(tmp_path):
    p = tmp_path / "m.key"
    p.write_text("keep")
    assert main(["gen-master-key", "--output", str(p)]) == 1
    assert p.read_text() == "keep"


def test_hash_password_writes_argon2id(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(getpass, "getpass", lambda *a, **k: "dogru-parola-123")
    p = tmp_path / "h"
    assert main(["hash-password", "--output", str(p)]) == 0
    assert p.read_text().startswith("$argon2id$")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    out = capsys.readouterr()
    assert "dogru-parola-123" not in out.out + out.err
    assert "$argon2" not in out.out + out.err


def test_hash_password_rejects_mismatch_and_short(tmp_path, monkeypatch):
    answers = iter(["dogru-parola-123", "baska-parola-123"])
    monkeypatch.setattr(getpass, "getpass", lambda *a, **k: next(answers))
    p = tmp_path / "h"
    assert main(["hash-password", "--output", str(p)]) == 1
    assert not p.exists()
    monkeypatch.setattr(getpass, "getpass", lambda *a, **k: "kisa")
    assert main(["hash-password", "--output", str(p)]) == 1
    assert not p.exists()


def test_rotate_master_key_reencrypts_and_prints_count_only(tmp_path, monkeypatch, capsys):
    from app.changes import set_connection_key, upsert_connection
    from app.crypto import (
        EncryptedValue,
        Keyring,
        connection_aad,
        generate_master_key,
        write_secret_file,
    )
    from app.runtime_config import StoreSnapshot
    from app.store import AuditContext, Store

    old_path, new_path = str(tmp_path / "old.key"), str(tmp_path / "new.key")
    write_secret_file(old_path, generate_master_key() + "\n")
    write_secret_file(new_path, generate_master_key() + "\n")
    db = Store(str(tmp_path / "g.db"))
    db.init()
    old_ring = Keyring.load(old_path, None)
    snap = StoreSnapshot.empty()
    for cid in ("a", "b"):
        snap = upsert_connection(cid, kind="openai", display_name=None, base_url=None,
                                 openrouter_referer=None, openrouter_title=None,
                                 enabled=True)(snap)
        snap = set_connection_key(cid, f"SENTINEL-KEY-DO-NOT-RENDER-{cid}", old_ring)(snap)
    db.persist(db.snapshot(), snap, AuditContext("admin", None, "seed"))
    version = db.snapshot().config_version

    for name in ("GATEWAY_DB_PATH", "GATEWAY_MASTER_KEY_FILE", "GATEWAY_MASTER_KEY_PREVIOUS_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GATEWAY_DB_PATH", db.path)
    monkeypatch.setenv("GATEWAY_MASTER_KEY_FILE", new_path)
    monkeypatch.setenv("GATEWAY_MASTER_KEY_PREVIOUS_FILE", old_path)
    capsys.readouterr()
    assert main(["rotate-master-key"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "2"
    assert "SENTINEL" not in out.out + out.err

    new_only = Keyring.load(new_path, None)
    after = db.snapshot()
    for cid in ("a", "b"):
        c = after.connections[cid]
        got = new_only.decrypt(EncryptedValue(c.api_key_ct, c.api_key_nonce, c.api_key_kid),
                               connection_aad(cid))
        assert got == f"SENTINEL-KEY-DO-NOT-RENDER-{cid}"
    assert after.config_version == version + 1
    rows = [a for a in db.list_audit(1) if a.actor == "cli"]
    assert len(rows) == 1 and rows[0].action == "rotate_master_key"


def test_rotate_master_key_fails_cleanly(tmp_path, monkeypatch, capsys):
    for name in ("GATEWAY_DB_PATH", "GATEWAY_MASTER_KEY_FILE", "GATEWAY_MASTER_KEY_PREVIOUS_FILE"):
        monkeypatch.delenv(name, raising=False)
    assert main(["rotate-master-key"]) == 1  # no db configured
    monkeypatch.setenv("GATEWAY_DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setenv("GATEWAY_MASTER_KEY_FILE", str(tmp_path / "nokey"))
    assert main(["rotate-master-key"]) == 1
    assert not (tmp_path / "missing.db").exists()
    assert capsys.readouterr().err
