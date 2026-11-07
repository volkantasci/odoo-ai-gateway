from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from .config import Settings
from .ocr import InMemoryJobStore
from .resolve import as_runtime_config
from .runtime_config import RuntimeConfig
from .scrub import register_secrets, unregister_secrets
from .service import GatewayService

if TYPE_CHECKING:  # the store arrives in a later task
    from .store import Store

_logger = logging.getLogger(__name__)


class Lease:
    """One pinned use of a bundle; ``release`` is idempotent."""

    def __init__(self, service: GatewayService) -> None:
        self.service = service
        self._released = False
        service.in_flight += 1

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self.service.in_flight -= 1


class RuntimeRegistry:
    def __init__(
        self,
        settings: Settings,
        *,
        store: Store | None = None,
        check_interval: float = 1.0,
    ) -> None:
        self.settings = settings
        self.store = store
        self.check_interval = check_interval
        self.lock = asyncio.Lock()
        self.on_swap: list[Callable[[GatewayService], None]] = []
        self.startup_warning: str | None = None
        self._jobs = InMemoryJobStore()
        self._generation = 0
        self._current: GatewayService | None = None
        self._live: set[GatewayService] = set()
        self._retirements: dict[GatewayService, asyncio.Task[None]] = {}

    @property
    def current(self) -> GatewayService:
        if self._current is None:
            raise RuntimeError("RuntimeRegistry has not been started.")
        return self._current

    @property
    def config(self) -> RuntimeConfig:
        return self.current.config

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def jobs(self) -> InMemoryJobStore:
        return self._jobs

    def _build(self, config: RuntimeConfig) -> GatewayService:
        self._generation += 1
        service = GatewayService(config, jobs=self._jobs, generation=self._generation)
        self._live.add(service)
        register_secrets(service, config.secrets())
        return service

    async def start(self) -> None:
        if self._current is None:
            self._current = self._build(as_runtime_config(self.settings))

    def acquire(self) -> Lease:
        return Lease(self.current)

    async def swap(self, config: RuntimeConfig) -> GatewayService:
        new = self._build(config)
        old = self._current
        self._current = new
        for callback in list(self.on_swap):
            callback(new)
        if old is not None:
            self._retirements[old] = asyncio.create_task(self._retire(old))
        return new

    async def _retire(self, old: GatewayService) -> None:
        deadline = time.monotonic() + old.grace_seconds()
        try:
            while old.busy and time.monotonic() < deadline:
                await asyncio.sleep(self.check_interval)
            if old.busy:
                _logger.warning(
                    "Eski çalışma paketi zaman aşımıyla kapatılıyor: generation=%d",
                    old.generation,
                )
            await old.close()
            self._live.discard(old)
            unregister_secrets(old)
        finally:
            self._retirements.pop(old, None)

    async def close(self) -> None:
        tasks = list(self._retirements.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._retirements.clear()
        for service in list(self._live):
            await service.close()
            unregister_secrets(service)
        self._live.clear()
