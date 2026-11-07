from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin.security import CSP, AdminSecurityMiddleware

HOST = "127.0.0.1:8001"
EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "frame-ancestors 'none'; form-action 'self'"
)


def make_client(**kw) -> TestClient:
    app = FastAPI()

    @app.get("/")
    async def index():
        return {"ok": True}

    @app.post("/submit")
    async def submit():
        return {"posted": True}

    app.add_middleware(AdminSecurityMiddleware, allowed_hosts={HOST}, **kw)
    return TestClient(app, base_url=f"http://{HOST}")


def test_foreign_host_rejected():
    r = make_client().get("/", headers={"Host": "evil.test"})
    assert r.status_code == 403
    assert "evil" not in r.text


def test_allowed_host_passes():
    assert make_client().get("/", headers={"Host": HOST}).status_code == 200


def test_post_without_origin_rejected():
    assert make_client().post("/submit").status_code == 403


def test_post_with_foreign_origin_rejected():
    r = make_client().post("/submit", headers={"Origin": "http://evil.test"})
    assert r.status_code == 403


def test_post_with_matching_origin_passes_middleware():
    r = make_client().post("/submit", headers={"Origin": f"http://{HOST}"})
    assert r.status_code == 200
    r = make_client().post("/submit", headers={"Origin": f"https://{HOST}"})
    assert r.status_code == 200


def test_post_with_odd_origin_rejected():
    for origin in ("null", f"ftp://{HOST}", f"http://{HOST}/x"):
        assert make_client().post("/submit", headers={"Origin": origin}).status_code == 403


async def _status_from(client_ip, networks):
    seen = []

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        if message["type"] == "http.response.start":
            seen.append(message["status"])

    scope = {
        "type": "http", "method": "GET", "path": "/", "headers": [(b"host", HOST.encode())],
        "client": (client_ip, 1234),
    }
    mw = AdminSecurityMiddleware(inner, allowed_hosts={HOST}, allowed_sources=networks)

    async def receive():
        return {"type": "http.request"}

    await mw(scope, receive, send)
    return seen[0]


async def test_source_allowlist():
    from ipaddress import ip_network

    nets = [ip_network("10.9.9.0/24"), ip_network("fd00::/8")]
    assert await _status_from("10.9.9.5", nets) == 200
    assert await _status_from("fd00::1", nets) == 200
    assert await _status_from("10.9.8.5", nets) == 403
    assert await _status_from("not-an-ip", nets) == 403


def test_security_headers_present_on_every_response():
    client = make_client()
    responses = [
        client.get("/"),
        client.get("/missing"),
        client.get("/", headers={"Host": "evil.test"}),
        client.post("/submit"),
    ]
    assert [r.status_code for r in responses] == [200, 404, 403, 403]
    for r in responses:
        assert r.headers["content-security-policy"] == EXPECTED_CSP == CSP
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "same-origin"
        assert r.headers["cache-control"] == "no-store"


def test_origin_null_rejected():
    r = make_client().post("/submit", headers={"Origin": "null"})
    assert r.status_code == 403


def test_missing_origin_rejected_without_default_header():
    client = make_client()
    assert "origin" not in {k.lower() for k in client.headers}
    assert client.post("/submit").status_code == 403


def test_matching_origin_accepted_and_foreign_rejected():
    client = make_client()
    assert client.post("/submit", headers={"Origin": f"http://{HOST}"}).status_code == 200
    assert client.post("/submit", headers={"Origin": "http://evil.test"}).status_code == 403
