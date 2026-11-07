"""Pure ASGI guard for the admin server: Host/Origin/source checks and response headers."""

from __future__ import annotations

from ipaddress import IPv4Network, IPv6Network, ip_address
from urllib.parse import urlsplit

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "frame-ancestors 'none'; form-action 'self'"
)
SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (b"content-security-policy", CSP.encode("ascii")),
    (b"x-content-type-options", b"nosniff"),
    # Deviation from spec 7.3 (no-referrer): Chromium sends "Origin: null" on form POSTs
    # under no-referrer, which the strict Origin check below would reject, making
    # login/logout impossible. same-origin keeps the Referer off foreign sites.
    (b"referrer-policy", b"same-origin"),
    (b"cache-control", b"no-store"),
]
_SECURITY_NAMES = {name for name, _ in SECURITY_HEADERS}
_FORBIDDEN_BODY = "Erişim reddedildi.".encode()


class AdminSecurityMiddleware:
    def __init__(
        self,
        app,
        *,
        allowed_hosts: set[str],
        allowed_sources: list[IPv4Network | IPv6Network] | None = None,
    ) -> None:
        self.app = app
        self.allowed_hosts = {h.strip().lower() for h in allowed_hosts if h.strip()}
        self.allowed_sources = allowed_sources or None

    async def __call__(self, scope, receive, send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if not self._permitted(scope):
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await self._forbidden(send)
            return

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                kept = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() not in _SECURITY_NAMES
                ]
                message = {**message, "headers": kept + SECURITY_HEADERS}
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _permitted(self, scope) -> bool:
        headers = scope.get("headers", [])
        hosts = [v for k, v in headers if k == b"host"]
        if len(hosts) != 1:
            return False
        host = hosts[0].decode("latin-1").strip().lower()
        if host not in self.allowed_hosts:
            return False
        if self.allowed_sources is not None and not self._source_ok(scope.get("client")):
            return False
        if scope["type"] == "http" and scope.get("method", "GET") != "GET":
            origins = [v for k, v in headers if k == b"origin"]
            if len(origins) != 1 or not self._origin_ok(origins[0].decode("latin-1")):
                return False
        return True

    def _origin_ok(self, origin: str) -> bool:
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        if parts.scheme not in ("http", "https") or parts.path or parts.query or parts.fragment:
            return False
        if parts.username is not None or parts.password is not None:
            return False
        return parts.netloc.lower() in self.allowed_hosts

    def _source_ok(self, client) -> bool:
        if not client:
            return False
        try:
            addr = ip_address(client[0])
        except ValueError:
            return False
        return any(addr in net for net in self.allowed_sources or [] if net.version == addr.version)

    @staticmethod
    async def _forbidden(send) -> None:
        headers = [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"content-length", str(len(_FORBIDDEN_BODY)).encode()),
            *SECURITY_HEADERS,
        ]
        await send({"type": "http.response.start", "status": 403, "headers": headers})
        await send({"type": "http.response.body", "body": _FORBIDDEN_BODY})
