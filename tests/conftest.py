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


ADMIN_ORIGIN = "http://127.0.0.1:8001"


def _admin_client(tmp_path, password_hash_file, master_key, store, *, secure=False):
    from fastapi.testclient import TestClient

    from app.admin.app import create_admin_app
    from app.config import Settings
    from app.registry import RuntimeRegistry

    settings = Settings(
        api_key="test-key",
        api_key_file=None,
        datalab_api_key_file=None,
        _env_file=None,
        admin_enabled=True,
        admin_cookie_secure=secure,
        gateway_db_path=str(tmp_path / "gateway.db"),
        gateway_master_key_file=master_key,
        gateway_admin_password_hash_file=password_hash_file[0],
    )
    registry = RuntimeRegistry(settings, store=store)
    app = create_admin_app(settings, registry=registry, store=store)
    client = TestClient(app, base_url=ADMIN_ORIGIN, headers={"Origin": ADMIN_ORIGIN})
    client.password = password_hash_file[1]
    client.registry = registry
    client.__enter__()  # one persistent event loop for the registry's tasks
    client.portal.call(registry.start)
    return client


def _close(client) -> None:
    client.portal.call(client.registry.close)
    client.__exit__(None, None, None)


def _log_in(client) -> None:
    import re

    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    r = client.post(
        "/login",
        data={"password": client.password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    home = client.get("/")
    client.csrf_token = re.search(r'"X-CSRF-Token": "([^"]+)"', home.text).group(1)


@pytest.fixture
def admin_client(tmp_path, password_hash_file, master_key_file, store):
    client = _admin_client(tmp_path, password_hash_file, master_key_file, store)
    yield client
    _close(client)


@pytest.fixture
def admin_client_secure(tmp_path, password_hash_file, master_key_file, store):
    client = _admin_client(tmp_path, password_hash_file, master_key_file, store, secure=True)
    yield client
    _close(client)


@pytest.fixture
def logged_in(admin_client):
    _log_in(admin_client)
    return admin_client


@pytest.fixture
def logged_in_no_key(tmp_path, password_hash_file, store):
    client = _admin_client(tmp_path, password_hash_file, str(tmp_path / "missing.key"), store)
    _log_in(client)
    yield client
    _close(client)
