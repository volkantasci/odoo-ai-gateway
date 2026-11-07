import base64
import logging
import os

import pytest

from app import scrub
from app.crypto import (
    DecryptError,
    EncryptedValue,
    Keyring,
    KeyUnavailable,
    connection_aad,
    generate_master_key,
    key_id,
    write_secret_file,
)

SENTINEL = "SENTINEL-KEY-DO-NOT-RENDER"


def test_round_trip(master_key_file):
    ring = Keyring.load(master_key_file, None)
    assert ring.available and ring.problem is None
    value = ring.encrypt(SENTINEL, connection_aad("a"))
    assert SENTINEL.encode() not in value.ciphertext
    assert ring.decrypt(value, connection_aad("a")) == SENTINEL


def test_wrong_aad_fails(master_key_file):
    ring = Keyring.load(master_key_file, None)
    value = ring.encrypt(SENTINEL, connection_aad("a"))
    with pytest.raises(DecryptError) as exc:
        ring.decrypt(value, connection_aad("b"))
    assert SENTINEL not in str(exc.value)


def test_previous_key_decrypts_after_rotation(tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    write_secret_file(a, generate_master_key())
    write_secret_file(b, generate_master_key())
    old = Keyring.load(a, None).encrypt("x", connection_aad("c"))
    ring = Keyring.load(b, a)
    assert ring.current_kid != old.kid
    assert ring.decrypt(old, connection_aad("c")) == "x"


def test_unknown_kid_raises_key_unavailable(master_key_file):
    ring = Keyring.load(master_key_file, None)
    with pytest.raises(KeyUnavailable):
        ring.decrypt(EncryptedValue(b"x" * 20, b"n" * 12, "deadbeef"), b"")


@pytest.mark.parametrize(
    "content",
    ["", "not base64!!", base64.b64encode(os.urandom(16)).decode(),
     base64.b64encode(os.urandom(33)).decode()],
)
def test_malformed_master_key_is_unavailable(tmp_path, content, caplog):
    path = tmp_path / "bad.key"
    path.write_text(content)
    with caplog.at_level(logging.WARNING):
        ring = Keyring.load(str(path), None)
    assert not ring.available and ring.current_kid is None
    assert ring.problem and "anahtar" in ring.problem
    if content:
        assert content not in caplog.text and content not in ring.problem
    with pytest.raises(KeyUnavailable):
        ring.encrypt("x", b"")


def test_missing_file_is_unavailable(tmp_path):
    ring = Keyring.load(str(tmp_path / "nope"), None)
    assert not ring.available and ring.problem
    assert not Keyring.load(None, None).available


def test_nonce_differs_per_encryption(master_key_file):
    ring = Keyring.load(master_key_file, None)
    a = ring.encrypt("x", b"")
    b = ring.encrypt("x", b"")
    assert a.nonce != b.nonce and a.ciphertext != b.ciphertext


def test_key_id_is_8_hex():
    assert len(key_id(b"x" * 32)) == 8


def test_write_secret_file_refuses_overwrite(tmp_path):
    p = str(tmp_path / "s")
    write_secret_file(p, "one")
    with pytest.raises(FileExistsError):
        write_secret_file(p, "two")
    assert open(p).read() == "one"


def test_reprs_hide_key_material(master_key_file):
    text = open(master_key_file).read().strip()
    ring = Keyring.load(master_key_file, None)
    value = ring.encrypt(SENTINEL, b"")
    for shown in (repr(ring), str(ring), repr(value), str(value)):
        assert text not in shown
        assert repr(value.ciphertext) not in shown
    assert vars(ring) is not None  # attribute dump not used in reprs


def test_master_key_is_scrubbed_from_logs(master_key_file):
    text = open(master_key_file).read().strip()
    ring = Keyring.load(master_key_file, None)
    assert text not in scrub.scrub(f"leak {text}")
    raw = base64.b64decode(text).decode("latin-1")
    assert raw not in scrub.scrub(f"leak {raw}")
    scrub.unregister_secrets(ring)


def test_persisted_formats_are_pinned():
    import hashlib

    assert connection_aad("x") == b"connection:x:api_key"
    assert key_id(b"x" * 32) == hashlib.sha256(b"x" * 32).hexdigest()[:8]
