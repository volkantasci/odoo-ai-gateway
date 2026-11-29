"""AES-GCM master-key keyring and secret-file helpers. Never emits key material."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import scrub

logger = logging.getLogger(__name__)

KEY_BYTES = 32
NONCE_BYTES = 12


class KeyUnavailable(Exception):
    """No usable key for the requested operation."""


class DecryptError(Exception):
    """Ciphertext could not be authenticated or decrypted."""


@dataclass(frozen=True)
class EncryptedValue:
    ciphertext: bytes = b""
    nonce: bytes = b""
    kid: str = ""

    def __repr__(self) -> str:
        return f"EncryptedValue(kid={self.kid!r})"


def generate_master_key() -> str:
    return base64.b64encode(secrets.token_bytes(KEY_BYTES)).decode("ascii")


def key_id(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:8]


def connection_aad(connection_id: str) -> bytes:
    return b"connection:" + connection_id.encode("utf-8") + b":api_key"


def write_secret_file(path: str, content: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)


def _read_key(path: str | None, label: str) -> tuple[bytes | None, str | None, str | None]:
    """Return (raw, text, problem). raw is None when absent or malformed."""
    if not path:
        return None, None, None
    file = Path(path)
    if not file.is_file():
        return None, None, f"{label} ana anahtar dosyası bulunamadı."
    try:
        text = file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None, None, f"{label} ana anahtar dosyası okunamadı."
    if not text:
        return None, None, f"{label} ana anahtar dosyası boş."
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None, None, f"{label} ana anahtar dosyası geçerli base64 değil."
    if len(raw) != KEY_BYTES:
        return None, None, f"{label} ana anahtar 32 bayt olmalıdır."
    return raw, text, None


class Keyring:
    def __init__(self) -> None:
        self._keys: dict[str, bytes] = {}
        self.current_kid: str | None = None
        self.problem: str | None = None

    @property
    def available(self) -> bool:
        return self.current_kid is not None

    def __repr__(self) -> str:
        return f"Keyring(available={self.available}, current_kid={self.current_kid!r})"

    @classmethod
    def load(cls, current_path: str | None, previous_path: str | None) -> Keyring:
        ring = cls()
        secrets_to_hide: set[str] = set()
        raw, text, problem = _read_key(current_path, "Geçerli")
        if raw is None:
            ring.problem = problem or "Ana anahtar yapılandırılmamış."
            logger.warning("master key unavailable: path=%s problem=%s", current_path, ring.problem)
        else:
            kid = key_id(raw)
            ring._keys[kid] = raw
            ring.current_kid = kid
            secrets_to_hide.update({text or "", raw.decode("latin-1")})
        prev, prev_text, prev_problem = _read_key(previous_path, "Önceki")
        if prev is not None:
            ring._keys[key_id(prev)] = prev
            secrets_to_hide.update({prev_text or "", prev.decode("latin-1")})
        elif prev_problem:
            logger.warning(
                "previous master key ignored: path=%s problem=%s", previous_path, prev_problem
            )
        if secrets_to_hide:
            scrub.register_secrets(ring, secrets_to_hide)
        return ring

    def close(self) -> None:
        """Stop masking this keyring's key text (call when it is replaced)."""
        scrub.unregister_secrets(self)

    def encrypt(self, plaintext: str, aad: bytes) -> EncryptedValue:
        if self.current_kid is None:
            raise KeyUnavailable("Ana anahtar kullanılamıyor.")
        nonce = os.urandom(NONCE_BYTES)
        ct = AESGCM(self._keys[self.current_kid]).encrypt(nonce, plaintext.encode("utf-8"), aad)
        return EncryptedValue(ciphertext=ct, nonce=nonce, kid=self.current_kid)

    def decrypt(self, value: EncryptedValue, aad: bytes) -> str:
        key = self._keys.get(value.kid)
        if key is None:
            raise KeyUnavailable("Bu değer için ana anahtar bulunamadı.")
        try:
            return AESGCM(key).decrypt(value.nonce, value.ciphertext, aad).decode("utf-8")
        except (InvalidTag, ValueError, UnicodeDecodeError):
            raise DecryptError("Değer çözülemedi.") from None
