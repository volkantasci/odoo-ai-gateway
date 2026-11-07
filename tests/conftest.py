import pytest
from argon2 import PasswordHasher

from app.crypto import generate_master_key, write_secret_file


@pytest.fixture
def master_key_file(tmp_path) -> str:
    path = str(tmp_path / "master.key")
    write_secret_file(path, generate_master_key() + "\n")
    return path


@pytest.fixture
def password_hash_file(tmp_path) -> tuple[str, str]:
    password = "dogru-parola-123"
    path = str(tmp_path / "admin.hash")
    write_secret_file(path, PasswordHasher().hash(password) + "\n")
    return path, password


@pytest.fixture
def store(tmp_path):
    from app.store import Store

    instance = Store(str(tmp_path / "gateway.db"))
    instance.init()
    return instance
