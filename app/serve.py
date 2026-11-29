"""Entrypoint: the Odoo-facing server and, optionally, the admin server in one process."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sqlite3

import uvicorn

from .admin.app import create_admin_app
from .config import Settings, get_settings
from .main import create_app, install_log_filter
from .registry import RuntimeRegistry
from .store import Store

_logger = logging.getLogger("odoo_ai_gateway")


class _Server(uvicorn.Server):
    """uvicorn Server whose own signal capture is disabled; ``serve()`` handles signals."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def admin_preconditions(settings: Settings) -> str | None:
    """Turkish reason why the admin server cannot start, or None when it may."""
    if not settings.gateway_db_path:
        return "Yönetim paneli başlatılamadı: GATEWAY_DB_PATH ayarlanmamış."
    hash_file = settings.gateway_admin_password_hash_file
    if not hash_file or not os.path.isfile(hash_file):
        return f"Yönetim paneli başlatılamadı: parola özeti dosyası bulunamadı ({hash_file})."
    return None


def build_servers(
    settings: Settings,
    registry: RuntimeRegistry,
    store: Store | None,
    *,
    store_failure_logged: bool = False,
) -> list[uvicorn.Server]:
    servers: list[uvicorn.Server] = [
        _Server(
            uvicorn.Config(
                create_app(settings, registry=registry),
                host=settings.public_host,
                port=settings.public_port,
                proxy_headers=True,
                forwarded_allow_ips="*",
                log_config=None,
            )
        )
    ]
    if settings.admin_enabled:
        reason = admin_preconditions(settings)
        if reason is None and store is None:
            reason = "Yönetim paneli başlatılamadı: yapılandırma deposu açılamadı."
        if reason is not None:
            if not (store_failure_logged and store is None and reason.endswith("açılamadı.")):
                _logger.error(reason)
        else:
            admin = create_admin_app(settings, registry=registry, store=store)
            servers.append(
                _Server(
                    uvicorn.Config(
                        admin,
                        host=settings.admin_host,
                        port=settings.admin_port,
                        proxy_headers=False,
                        log_config=None,
                    )
                )
            )
    return servers


async def _serve_admin(server: uvicorn.Server, settings: Settings) -> None:
    """Run the admin server; a startup failure (e.g. port in use) must not stop port 8000."""
    try:
        await server.serve()
    except (SystemExit, Exception) as exc:  # noqa: BLE001 - uvicorn exits via sys.exit(1)
        _logger.error(
            "admin server failed (%s:%s): %s; the public server keeps running",
            settings.admin_host,
            settings.admin_port,
            type(exc).__name__,
        )


async def serve(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    install_log_filter()
    store: Store | None = None
    store_failure_logged = False
    if settings.gateway_db_path:
        try:
            candidate = Store(settings.gateway_db_path)
            candidate.init()
            store = candidate
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            store_failure_logged = True
            _logger.error(
                "configuration store could not be opened (path=%s, cause=%s, errno=%s); "
                "running without it%s",
                settings.gateway_db_path,
                type(exc).__name__,
                getattr(exc, "errno", None) or getattr(exc, "sqlite_errorcode", None),
                "; the admin panel will not start" if settings.admin_enabled else "",
            )
    registry = RuntimeRegistry(settings, store=store)
    await registry.start()
    servers: list[uvicorn.Server] = []
    try:
        servers = build_servers(
            settings, registry, store, store_failure_logged=store_failure_logged
        )
        loop = asyncio.get_running_loop()

        def stop() -> None:
            for server in servers:
                server.should_exit = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop)
        await asyncio.gather(
            servers[0].serve(), *(_serve_admin(s, settings) for s in servers[1:])
        )
    finally:
        await registry.close()


def main() -> None:
    asyncio.run(serve())


if __name__ == "__main__":
    main()
