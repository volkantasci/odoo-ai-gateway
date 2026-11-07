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
