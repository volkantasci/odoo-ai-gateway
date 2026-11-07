import hashlib
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.admin.auth import LoginThrottle, SessionManager, verify_password


def login_token(client) -> str:
    page = client.get("/login")
    return re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)


def do_login(client, password, **kw):
    return client.post(
        "/login",
        data={"password": password, "csrf_token": login_token(client)},
        follow_redirects=False,
        **kw,
    )


def audit_actions(store):
    return [e.action for e in store.list_audit(1)]


def test_login_success_sets_cookie(admin_client):
    r = do_login(admin_client, admin_client.password)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = next(v for k, v in r.headers.multi_items() if k == "set-cookie" and "gw_admin=" in v)
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict")
    assert "Path=/" in cookie and "Secure" not in cookie
    assert "gw_admin" in admin_client.cookies


def test_cookie_secure_flag(admin_client_secure):
    client = admin_client_secure
    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    assert "Secure" in page.headers["set-cookie"]
    client.cookies.set("gw_login_csrf", token)
    r = client.post(
        "/login",
        data={"password": client.password, "csrf_token": token},
        follow_redirects=False,
    )
    cookie = next(v for k, v in r.headers.multi_items() if k == "set-cookie" and "gw_admin=" in v)
    assert "Secure" in cookie


def test_wrong_password(admin_client, store):
    r = do_login(admin_client, "yanlis")
    assert r.status_code == 200 and "Parola hatalı." in r.text
    assert "gw_admin" not in admin_client.cookies
    assert "login_failed" in audit_actions(store)
    assert "yanlis" not in str(store.list_audit(1))


def test_throttle_after_five_failures(admin_client):
    for _ in range(5):
        assert "Parola hatalı." in do_login(admin_client, "yanlis").text
    r = do_login(admin_client, admin_client.password)
    assert r.status_code == 429 and "saniye sonra tekrar deneyin" in r.text
    assert "gw_admin" not in admin_client.cookies


def test_throttle_backoff_doubles_and_caps():
    now = [0.0]
    t = LoginThrottle(clock=lambda: now[0])
    for _ in range(4):
        t.record_failure("a")
        assert t.blocked_for("a") == 0
    waits = []
    for _ in range(7):
        t.record_failure("a")
        waits.append(t.blocked_for("a"))
        now[0] += 1
    assert waits == [60, 120, 240, 480, 900, 900, 900]
    assert t.blocked_for("b") == 0


def test_throttle_success_resets_and_window_expires():
    now = [0.0]
    t = LoginThrottle(clock=lambda: now[0])
    for _ in range(5):
        t.record_failure("a")
    t.record_success("a")
    assert t.blocked_for("a") == 0
    for _ in range(4):
        t.record_failure("a")
    now[0] += 901
    t.record_failure("a")
    assert t.blocked_for("a") == 0


def make_sessions(store):
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    return SessionManager(store, clock=lambda: now[0]), now


def test_session_idle_expiry(store):
    mgr, now = make_sessions(store)
    token, _ = mgr.create("1.2.3.4", "ua")
    assert mgr.validate(token) is not None
    now[0] += timedelta(minutes=31)
    assert mgr.validate(token) is None


def test_session_absolute_expiry(store):
    mgr, now = make_sessions(store)
    token, _ = mgr.create(None, None)
    for _ in range(71):
        now[0] += timedelta(minutes=10)
        assert mgr.validate(token) is not None
    now[0] += timedelta(minutes=11)  # 12 h 1 min in total
    assert mgr.validate(token) is None


def test_only_token_hash_is_stored(store):
    mgr, _ = make_sessions(store)
    token, csrf = mgr.create("1.2.3.4", "ua")
    db = sqlite3.connect(store.path)
    rows = db.execute("SELECT * FROM admin_sessions").fetchall()
    assert len(rows) == 1 and token not in str(rows)
    assert rows[0][0] == hashlib.sha256(token.encode()).digest() and rows[0][1] == csrf
    mgr.destroy(token)
    assert db.execute("SELECT count(*) FROM admin_sessions").fetchone()[0] == 0
    assert mgr.validate("not-a-token") is None


def test_verify_password_rereads_file(password_hash_file, tmp_path):
    path, password = password_hash_file
    assert verify_password(path, password) and not verify_password(path, "x")
    assert not verify_password(str(tmp_path / "nope"), password)
    Path(path).write_text("not-a-hash\n")
    assert not verify_password(path, password)


def test_page_without_session_redirects(admin_client):
    r = admin_client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_htmx_without_session_gets_hx_redirect(admin_client):
    r = admin_client.post("/reload-env", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"
    assert "<form" not in r.text


def test_post_without_csrf_rejected(logged_in):
    assert logged_in.post("/reload-env").status_code == 403
    r = logged_in.post("/reload-env", headers={"X-CSRF-Token": "wrong"})
    assert r.status_code == 403
    assert logged_in.post("/reload-env", data={"csrf_token": "wrong"}).status_code == 403


def test_post_with_csrf_header_accepted(logged_in):
    r = logged_in.post("/reload-env", headers={"X-CSRF-Token": logged_in.csrf_token})
    assert r.status_code == 200 and "<form" not in r.text
    r = logged_in.post("/reload-env", data={"csrf_token": logged_in.csrf_token})
    assert r.status_code == 200


def test_logout_deletes_session(logged_in, store):
    r = logged_in.post(
        "/logout", data={"csrf_token": logged_in.csrf_token}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert logged_in.get("/", follow_redirects=False).status_code == 303
    db = sqlite3.connect(store.path)
    assert db.execute("SELECT count(*) FROM admin_sessions").fetchone()[0] == 0
    assert "logout" in audit_actions(store) and "login_ok" in audit_actions(store)


def test_login_csrf_required(admin_client):
    login_token(admin_client)
    r = admin_client.post(
        "/login", data={"password": admin_client.password}, follow_redirects=False
    )
    assert r.status_code == 403
    r = admin_client.post(
        "/login", data={"password": admin_client.password, "csrf_token": "forged"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    admin_client.cookies.clear()
    r = admin_client.post(
        "/login", data={"password": admin_client.password, "csrf_token": "x"},
        follow_redirects=False,
    )
    assert r.status_code == 403


def test_new_token_at_every_login(admin_client):
    do_login(admin_client, admin_client.password)
    first = admin_client.cookies["gw_admin"]
    do_login(admin_client, admin_client.password)
    assert admin_client.cookies["gw_admin"] != first


def test_vendored_htmx_matches_recorded_hash():
    static = Path(__file__).parent.parent / "app" / "admin" / "static"
    recorded = re.search(r"SHA-256:\s*([0-9a-f]{64})", (static / "VENDOR.md").read_text()).group(1)
    assert hashlib.sha256((static / "htmx.min.js").read_bytes()).hexdigest() == recorded


def test_throttle_escalates_to_cap_and_stays_when_waiting_out_blocks():
    now = [0.0]
    t = LoginThrottle(clock=lambda: now[0])
    for _ in range(4):
        t.record_failure("a")
    waits = []
    for _ in range(8):
        t.record_failure("a")
        waits.append(t.blocked_for("a"))
        now[0] += waits[-1]
    assert waits == [60, 120, 240, 480, 900, 900, 900, 900]
    now[0] += 901  # a full quiet window after the block clears the level
    t.record_failure("a")
    assert t.blocked_for("a") == 0


async def test_parallel_wrong_passwords_are_throttled(admin_client, monkeypatch):
    import httpx

    from app.admin import auth

    token = login_token(admin_client)
    calls = []
    real = auth.verify_password

    def counting(path, password):
        calls.append(password)
        return real(path, password)

    monkeypatch.setattr(auth, "verify_password", counting)
    transport = httpx.ASGITransport(app=admin_client.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:8001",
        headers={"Origin": "http://127.0.0.1:8001"},
        cookies={"gw_login_csrf": token},
    ) as c:
        import asyncio

        rs = await asyncio.gather(
            *[c.post("/login", data={"password": f"x{i}", "csrf_token": token}) for i in range(12)]
        )
    assert len(calls) == 5
    assert sorted(r.status_code for r in rs) == [200] * 5 + [429] * 7


def test_login_destroys_presented_session(logged_in, store):
    old = logged_in.cookies["gw_admin"]
    r = do_login(logged_in, logged_in.password)
    assert r.status_code == 303 and logged_in.cookies["gw_admin"] != old
    db = sqlite3.connect(store.path)
    assert db.execute("SELECT count(*) FROM admin_sessions").fetchone()[0] == 1


def test_unreadable_hash_file_warns_once_per_minute_with_path_only(tmp_path, caplog, monkeypatch):
    from app.admin import auth

    monkeypatch.setattr(auth, "_last_hash_warning", None)
    broken = tmp_path / "broken.hash"
    broken.write_text("SENTINEL-NOT-A-HASH")
    missing = str(tmp_path / "missing.hash")
    with caplog.at_level("WARNING"):
        assert auth.verify_password(str(broken), "x") is False
        assert auth.verify_password(missing, "x") is False
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert str(broken) in warnings[0].getMessage()
    assert "SENTINEL-NOT-A-HASH" not in caplog.text
    monkeypatch.setattr(auth, "_last_hash_warning", auth.time.monotonic() - 61)
    with caplog.at_level("WARNING"):
        auth.verify_password(missing, "x")
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 2


def test_wrong_password_does_not_warn(password_hash_file, caplog, monkeypatch):
    from app.admin import auth

    monkeypatch.setattr(auth, "_last_hash_warning", None)
    with caplog.at_level("WARNING"):
        assert auth.verify_password(password_hash_file[0], "nope") is False
    assert not caplog.records
