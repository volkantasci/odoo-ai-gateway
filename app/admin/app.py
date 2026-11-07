from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Settings
from ..registry import RuntimeRegistry
from ..store import Store
from .auth import AdminSession, LoginThrottle, SessionManager, require_session
from .auth import router as auth_router
from .security import AdminSecurityMiddleware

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
    app.state.sessions = SessionManager(store, clock=lambda: datetime.now(UTC))
    app.include_router(auth_router)
    app.mount("/static", StaticFiles(directory=str(_HERE / "static")), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index(
        request: Request, session: Annotated[AdminSession, Depends(require_session)]
    ) -> HTMLResponse:
        return request.app.state.templates.TemplateResponse(
            request, "base.html", {"title": "Yönetim paneli", "csrf_token": session.csrf_token}
        )

    app.add_middleware(
        AdminSecurityMiddleware, allowed_hosts=settings.admin_allowed_host_set
    )
    return app
