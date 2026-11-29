from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Settings
from ..registry import RuntimeRegistry
from ..store import Store
from .auth import LoginThrottle, SessionManager
from .auth import router as auth_router
from .security import AdminSecurityMiddleware
from .views import fmt, source_badge
from .views import router as views_router

_HERE = Path(__file__).parent


def create_admin_app(
    settings: Settings, *, registry: RuntimeRegistry, store: Store
) -> FastAPI:
    app = FastAPI(
        title="Odoo AI Gateway Yönetimi",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.registry = registry
    app.state.store = store
    app.state.templates = Jinja2Templates(directory=str(_HERE / "templates"))
    app.state.verify_slots = asyncio.Semaphore(2)
    app.state.throttle = LoginThrottle()
    app.state.last_results = {}
    app.state.test_transport = None  # tests inject an httpx.MockTransport here
    app.state.sessions = SessionManager(store, clock=lambda: datetime.now(UTC))
    app.state.templates.env.filters["source_badge"] = source_badge
    app.state.templates.env.filters["fmt"] = fmt
    app.include_router(auth_router)
    app.include_router(views_router)
    app.mount("/static", StaticFiles(directory=str(_HERE / "static")), name="static")

    app.add_middleware(
        AdminSecurityMiddleware, allowed_hosts=settings.admin_allowed_host_set
    )
    return app
