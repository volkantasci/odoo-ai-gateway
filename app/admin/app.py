from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Settings
from ..registry import RuntimeRegistry
from ..store import Store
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
    app.mount("/static", StaticFiles(directory=str(_HERE / "static")), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return request.app.state.templates.TemplateResponse(
            request, "base.html", {"title": "Yönetim paneli"}
        )

    app.add_middleware(
        AdminSecurityMiddleware, allowed_hosts=settings.admin_allowed_host_set
    )
    return app
