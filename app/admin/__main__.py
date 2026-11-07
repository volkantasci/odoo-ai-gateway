"""Admin CLI: key and password helpers. Never prints secrets."""

from __future__ import annotations

import argparse
import getpass
import sys

from argon2 import PasswordHasher

from app.crypto import generate_master_key, write_secret_file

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("gen-master-key", help="Yeni ana anahtar dosyası oluşturur")
    gen.add_argument("--output", required=True)
    hp = sub.add_parser("hash-password", help="Yönetici parola özeti dosyası oluşturur")
    hp.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    if args.command == "gen-master-key":
        return _gen_master_key(args.output)
    return _hash_password(args.output)


if __name__ == "__main__":
    sys.exit(main())
