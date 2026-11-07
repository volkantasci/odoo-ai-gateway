"""Admin authentication: password check, login throttle, sessions, CSRF and auth routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..registry import RuntimeRegistry
from ..store import AuditContext, AuditEntry, SessionRow, Store

_logger = logging.getLogger(__name__)

SESSION_COOKIE = "gw_admin"
LOGIN_CSRF_COOKIE = "gw_login_csrf"
IDLE_TIMEOUT = timedelta(minutes=30)
ABSOLUTE_TIMEOUT = timedelta(hours=12)
_TS = "%Y-%m-%dT%H:%M:%SZ"
_hasher = PasswordHasher()


_HASH_WARN_INTERVAL = 60.0
_last_hash_warning: float | None = None


def _warn_hash_file(hash_file: str) -> None:
    """One WARNING per minute naming only the path, never the file content."""
    global _last_hash_warning
    now = time.monotonic()
    if _last_hash_warning is not None and now - _last_hash_warning < _HASH_WARN_INTERVAL:
        return
    _last_hash_warning = now
    _logger.warning("admin password hash file unreadable or invalid: %s", hash_file)


def verify_password(hash_file: str | None, password: str) -> bool:
    """Check the password against the argon2 hash file, which is re-read on every call."""
    if not hash_file:
        return False
    try:
        with open(hash_file, encoding="utf-8") as fh:
            stored = fh.read().strip()
        return _hasher.verify(stored, password)
    except (OSError, UnicodeDecodeError, InvalidHashError):
        _warn_hash_file(hash_file)
        return False
    except (VerifyMismatchError, VerificationError):
        return False
    except Exception:  # noqa: BLE001 - any other verifier failure must deny access
        return False


class LoginThrottle:
    """In-memory brute-force throttle per source address (spec 7.3)."""

    WINDOW = 15 * 60
    THRESHOLD = 5
    BASE_BLOCK = 60
    MAX_BLOCK = 900

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # ip -> (consecutive failure count, time of the last failure)
        self._state: dict[str, tuple[int, float]] = {}
        self._blocked_until: dict[str, float] = {}

    def blocked_for(self, ip: str) -> float:
        return max(0.0, self._blocked_until.get(ip, 0.0) - self._clock())

    def record_failure(self, ip: str) -> None:
        now = self._clock()
        self._sweep(now)
        count = self._state.get(ip, (0, now))[0] + 1
        self._state[ip] = (count, now)
        if count >= self.THRESHOLD:
            block = min(self.BASE_BLOCK * 2 ** (count - self.THRESHOLD), self.MAX_BLOCK)
            self._blocked_until[ip] = now + block

    def record_success(self, ip: str) -> None:
        self._state.pop(ip, None)
        self._blocked_until.pop(ip, None)

    def _sweep(self, now: float) -> None:
        """Forget an address after a full quiet window beyond its last failure and block."""
        for ip, (_, last) in list(self._state.items()):
            quiet_since = max(last, self._blocked_until.get(ip, 0.0))
            if now - quiet_since >= self.WINDOW:
                self.record_success(ip)


@dataclass(frozen=True)
class AdminSession:
    token_hash: bytes
    csrf_token: str
    source_ip: str | None


def _hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class SessionManager:
    def __init__(self, store: Store, clock: Callable[[], datetime]) -> None:
        self.store = store
        self._clock = clock

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)

    def create(self, ip: str | None, user_agent: str | None) -> tuple[str, str]:
        now = self._now()
        self.store.delete_expired_sessions(now.strftime(_TS))
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        stamp = now.strftime(_TS)
        self.store.create_session(
            SessionRow(
                token_hash=_hash_token(token),
                csrf_token=csrf,
                created_at=stamp,
                last_seen_at=stamp,
                expires_at=(now + ABSOLUTE_TIMEOUT).strftime(_TS),
                source_ip=ip,
                user_agent=(user_agent or "")[:200] or None,
            )
        )
        return token, csrf

    def validate(self, token: str) -> AdminSession | None:
        if not token:
            return None
        digest = _hash_token(token)
        row = self.store.get_session(digest)
        if row is None:
            return None
        now = self._now()
        last_seen = datetime.strptime(row.last_seen_at, _TS).replace(tzinfo=UTC)
        expires = datetime.strptime(row.expires_at, _TS).replace(tzinfo=UTC)
        if now >= expires or now - last_seen > IDLE_TIMEOUT:
            self.store.delete_session(digest)
            return None
        self.store.touch_session(digest, now.strftime(_TS))
        return AdminSession(digest, row.csrf_token, row.source_ip)

    def destroy(self, token: str) -> None:
        if token:
            self.store.delete_session(_hash_token(token))


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def require_session(request: Request) -> AdminSession:
    app = request.app
    token = request.cookies.get(SESSION_COOKIE, "")
    session = None
    if token:
        try:
            session = await asyncio.to_thread(app.state.sessions.validate, token)
        except sqlite3.Error:
            _logger.warning("session store unavailable")
    if session is None:
        if request.headers.get("hx-request", "").lower() == "true":
            raise HTTPException(401, "Oturum gerekli.", headers={"HX-Redirect": "/login"})
        raise HTTPException(303, "Oturum gerekli.", headers={"Location": "/login"})
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        supplied = request.headers.get("x-csrf-token")
        if not supplied:
            form = await request.form()
            value = form.get("csrf_token")
            supplied = value if isinstance(value, str) else ""
        if not supplied or not hmac.compare_digest(
            supplied.encode("utf-8"), session.csrf_token.encode("utf-8")
        ):
            raise HTTPException(403, "Geçersiz CSRF belirteci.")
    request.state.session = session
    return session


def _audit(store: Store, request: Request, action: str, outcome: str = "ok") -> None:
    entry = AuditEntry(
        at=datetime.now(UTC).strftime(_TS),
        actor="admin",
        source_ip=_client_ip(request),
        action=action,
        entity="session",
        entity_id=None,
        changes=[],
        outcome=outcome,
    )
    try:
        store.append_audit(entry)
    except sqlite3.Error:
        _logger.warning("could not record %s in the audit log", action)


def _login_page(
    request: Request, csrf: str, *, error: str | None = None, status: int = 200
) -> Response:
    response = request.app.state.templates.TemplateResponse(
        request,
        "login.html",
        {"title": "Yönetim paneli girişi", "login_csrf": csrf, "error": error},
        status_code=status,
    )
    response.set_cookie(
        LOGIN_CSRF_COOKIE,
        csrf,
        max_age=600,
        httponly=True,
        samesite="strict",
        path="/",
        secure=request.app.state.settings.admin_cookie_secure,
    )
    return response


router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request) -> Response:
    return _login_page(request, secrets.token_urlsafe(32))


@router.post("/login")
async def login(request: Request) -> Response:
    app = request.app
    store: Store = app.state.store
    form = await request.form()
    supplied = form.get("csrf_token")
    expected = request.cookies.get(LOGIN_CSRF_COOKIE, "")
    if (
        not isinstance(supplied, str)
        or not supplied
        or not expected
        or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(403, "Geçersiz CSRF belirteci.")
    ip = _client_ip(request)
    throttle: LoginThrottle = app.state.throttle
    wait = throttle.blocked_for(ip)
    if wait > 0:
        seconds = int(wait) + 1
        response = _login_page(
            request,
            expected,
            error=f"Çok fazla başarısız deneme. {seconds} saniye sonra tekrar deneyin.",
            status=429,
        )
        response.headers["Retry-After"] = str(seconds)
        return response
    password = form.get("password")
    # Reserve the attempt before the slow check so parallel requests cannot dodge the throttle.
    throttle.record_failure(ip)
    ok = False
    if isinstance(password, str):
        async with app.state.verify_slots:
            ok = await asyncio.to_thread(
                verify_password, app.state.settings.gateway_admin_password_hash_file, password
            )
    if not ok:
        await asyncio.to_thread(_audit, store, request, "login_failed", "denied")
        return _login_page(request, expected, error="Parola hatalı.")
    throttle.record_success(ip)
    old = request.cookies.get(SESSION_COOKIE, "")
    if old:
        await asyncio.to_thread(app.state.sessions.destroy, old)
    try:
        token, _ = await asyncio.to_thread(
            app.state.sessions.create, ip, request.headers.get("user-agent")
        )
    except sqlite3.Error:
        _logger.warning("session could not be created")
        return _login_page(request, expected, error="Oturum açılamadı.", status=500)
    await asyncio.to_thread(_audit, store, request, "login_ok")
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="strict",
        path="/",
        secure=app.state.settings.admin_cookie_secure,
    )
    response.delete_cookie(LOGIN_CSRF_COOKIE, path="/")
    return response


@router.post("/logout")
async def logout(
    request: Request, _session: Annotated[AdminSession, Depends(require_session)]
) -> Response:
    await asyncio.to_thread(
        request.app.state.sessions.destroy, request.cookies.get(SESSION_COOKIE, "")
    )
    await asyncio.to_thread(_audit, request.app.state.store, request, "logout")
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.post("/reload-env", response_class=HTMLResponse)
async def reload_env(
    request: Request, _session: Annotated[AdminSession, Depends(require_session)]
) -> HTMLResponse:
    registry: RuntimeRegistry = request.app.state.registry
    result = await registry.reload_env(AuditContext("admin", _client_ip(request), "reload_env"))
    if result.ok:
        return HTMLResponse('<p class="notice ok">Ortam dosyaları yeniden okundu.</p>')
    errors = "".join(f"<li>{html.escape(str(e))}</li>" for e in result.errors)
    return HTMLResponse(
        f'<div class="notice error"><p>Yeniden okuma başarısız oldu.</p><ul>{errors}</ul></div>'
    )
