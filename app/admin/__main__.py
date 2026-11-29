"""Admin CLI: key and password helpers. Never prints secrets."""

from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
from datetime import UTC, datetime

from argon2 import PasswordHasher

from app.config import Settings
from app.crypto import DecryptError, Keyring, KeyUnavailable, generate_master_key, write_secret_file
from app.store import AuditEntry, Store

MIN_PASSWORD_LENGTH = 12


def _gen_master_key(output: str) -> int:
    try:
        write_secret_file(output, generate_master_key() + "\n")
    except FileExistsError:
        print(f"Hata: {output} zaten var; üzerine yazılmadı.", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Hata: dosya yazılamadı ({exc.strerror}).", file=sys.stderr)
        return 1
    print(f"Ana anahtar oluşturuldu: {output}")
    return 0


def _hash_password(output: str) -> int:
    first = getpass.getpass("Yönetici parolası: ")
    second = getpass.getpass("Parolayı tekrar girin: ")
    if first != second:
        print("Hata: parolalar eşleşmiyor.", file=sys.stderr)
        return 1
    if len(first) < MIN_PASSWORD_LENGTH:
        print(f"Hata: parola en az {MIN_PASSWORD_LENGTH} karakter olmalıdır.", file=sys.stderr)
        return 1
    try:
        write_secret_file(output, PasswordHasher().hash(first) + "\n")
    except FileExistsError:
        print(f"Hata: {output} zaten var; üzerine yazılmadı.", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Hata: dosya yazılamadı ({exc.strerror}).", file=sys.stderr)
        return 1
    print(f"Parola özeti yazıldı: {output}")
    return 0


def _rotate_master_key() -> int:
    settings = Settings()
    path = settings.gateway_db_path
    if not path or not os.path.isfile(path):
        print("Hata: GATEWAY_DB_PATH ayarlanmamış veya veritabanı bulunamadı.", file=sys.stderr)
        return 1
    keyring = Keyring.load(
        settings.gateway_master_key_file, settings.gateway_master_key_previous_file
    )
    if not keyring.available:
        print(f"Hata: {keyring.problem}", file=sys.stderr)
        return 1
    store = Store(path)
    try:
        store.init()
        count = store.reencrypt_all(keyring)
        store.append_audit(
            AuditEntry(
                at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                actor="cli", source_ip=None, action="rotate_master_key",
                entity="master_key", entity_id=None, changes=[], outcome="ok",
            )
        )
    except (KeyUnavailable, DecryptError):
        print(
            "Hata: bazı anahtarlar çözülemedi; önceki ana anahtar dosyasını "
            "GATEWAY_MASTER_KEY_PREVIOUS_FILE ile verin. Hiçbir şey değiştirilmedi.",
            file=sys.stderr,
        )
        return 1
    except sqlite3.Error:
        print("Hata: veritabanı yazılamadı.", file=sys.stderr)
        return 1
    print(count)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("gen-master-key", help="Yeni ana anahtar dosyası oluşturur")
    gen.add_argument("--output", required=True)
    hp = sub.add_parser("hash-password", help="Yönetici parola özeti dosyası oluşturur")
    hp.add_argument("--output", required=True)
    sub.add_parser(
        "rotate-master-key", help="Kayıtlı anahtarları geçerli ana anahtarla yeniden şifreler"
    )
    args = parser.parse_args(argv)
    if args.command == "gen-master-key":
        return _gen_master_key(args.output)
    if args.command == "rotate-master-key":
        return _rotate_master_key()
    return _hash_password(args.output)


if __name__ == "__main__":
    sys.exit(main())
