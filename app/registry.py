from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .changes import ChangeRejected, Op, diff
from .config import Settings
from .crypto import Keyring
from .ocr import InMemoryJobStore
from .resolve import as_runtime_config, resolve
from .runtime_config import ResolveResult, RuntimeConfig, StoreSnapshot
from .scrub import register_secrets, unregister_secrets
from .service import GatewayService
from .store import AuditContext, AuditEntry, StaleSnapshot, Store, _now

_logger = logging.getLogger(__name__)

_NO_STORE = "Yapılandırma deposu yapılandırılmamış."
_WRITE_FAILED = (
    "Değişiklik kaydedilemedi: veritabanı yazılamadı. Daha sonra yeniden deneyin; "
    "mevcut yapılandırma korundu."
)
_UNBUILDABLE = (
    "Yapılandırma kurulamadı: değerlerden biri (örneğin bir URL) geçersiz. "
    "Mevcut yapılandırma korundu."
)
_STALE = "Yapılandırma başka bir yerden değişti. Sayfayı yenileyip yeniden deneyin."


@dataclass(frozen=True)
class ApplyResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    config_version: int | None = None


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
        keyring: Keyring | None = None,
        check_interval: float = 1.0,
    ) -> None:
        self.settings = settings
        self.store = store
        self.keyring = keyring if keyring is not None else self._new_keyring()
        self.check_interval = check_interval
        self.lock = asyncio.Lock()
        self.on_swap: list[Callable[[GatewayService], None]] = []
        self.startup_warning: str | None = None
        self._jobs = InMemoryJobStore()
        self._generation = 0
        self._current: GatewayService | None = None
        self._live: set[GatewayService] = set()
        self._retirements: dict[GatewayService, asyncio.Task[None]] = {}

    def _new_keyring(self) -> Keyring:
        if self.store is None:
            ring = Keyring()
            ring.problem = "Ana anahtar yapılandırılmamış."
            return ring
        return Keyring.load(
            self.settings.gateway_master_key_file,
            self.settings.gateway_master_key_previous_file,
        )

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
        service = GatewayService(config, jobs=self._jobs, generation=self._generation + 1)
        self._generation += 1  # only after a successful build
        self._live.add(service)
        register_secrets(service, config.secrets())
        return service

    async def start(self) -> None:
        if self._current is not None:
            return
        if self.store is not None:
            try:
                snapshot = self.store.snapshot()
                result = resolve(self.settings, snapshot, self.keyring)
            except (sqlite3.Error, ValueError, RuntimeError):
                _logger.error("configuration store unreadable; using environment only")
                self.startup_warning = "Yapılandırma deposu okunamadı; yalnızca ortam kullanılıyor."
            else:
                if result.config is not None:
                    try:
                        self._current = self._build(result.config)
                        return
                    except Exception:  # noqa: BLE001 - any build failure must not stop startup
                        _logger.error("stored configuration unusable; using environment only")
                        self.startup_warning = (
                            "Kayıtlı yapılandırma kurulamadı; yalnızca ortam kullanılıyor."
                        )
                else:
                    _logger.error(
                        "stored configuration invalid; using environment only: %s",
                        result.errors[0],
                    )
                    self.startup_warning = (
                        "Kayıtlı yapılandırma geçersiz; yalnızca ortam kullanılıyor: "
                        + result.errors[0]
                    )
        self._current = self._build(as_runtime_config(self.settings))

    def acquire(self) -> Lease:
        return Lease(self.current)

    async def swap(self, config: RuntimeConfig) -> GatewayService:
        return self._install(self._build(config))

    def _install(self, new: GatewayService) -> GatewayService:
        old = self._current
        self._current = new
        for callback in list(self.on_swap):
            callback(new)
        if old is not None:
            self._retirements[old] = asyncio.create_task(self._retire(old))
        return new

    # -- admin writes -------------------------------------------------------

    @staticmethod
    def _fold(ops: list[Op], snapshot: StoreSnapshot) -> StoreSnapshot:
        for op in ops:
            snapshot = op(snapshot)
        return snapshot

    async def _audit_rejected(self, ctx: AuditContext, reason: str) -> None:
        assert self.store is not None
        entry = AuditEntry(
            at=_now(), actor=ctx.actor, source_ip=ctx.source_ip, action=ctx.action,
            entity="config", entity_id=None, changes=[], outcome=f"rejected:{reason}"[:300],
        )
        try:
            await asyncio.to_thread(self.store.append_audit, entry)
        except sqlite3.Error:
            _logger.warning("could not record a rejected change in the audit log")

    async def _reject(self, ctx: AuditContext, errors: list[str]) -> ApplyResult:
        await self._audit_rejected(ctx, errors[0])
        return ApplyResult(False, errors, None)

    async def preview(self, ops: list[Op]) -> ResolveResult:
        """Resolve the store with ``ops`` applied in memory; nothing is written."""
        if self.store is None:
            return ResolveResult(None, [_NO_STORE])
        try:
            before = await asyncio.to_thread(self.store.snapshot)
            after = self._fold(ops, before)
        except ChangeRejected as exc:
            return ResolveResult(None, [exc.message_tr])
        except sqlite3.Error:
            return ResolveResult(None, [_WRITE_FAILED])
        return resolve(self.settings, after, self.keyring)

    async def apply(self, ops: list[Op], ctx: AuditContext) -> ApplyResult:
        """Spec 5.3: fold, resolve, persist, swap; all under the registry lock."""
        if self.store is None:
            return ApplyResult(False, [_NO_STORE], None)
        store = self.store
        async with self.lock:
            try:
                before = await asyncio.to_thread(store.snapshot)
                after = self._fold(ops, before)
            except ChangeRejected as exc:
                return await self._reject(ctx, [exc.message_tr])
            except sqlite3.Error:
                _logger.warning("configuration store unreadable during apply")
                return ApplyResult(False, [_WRITE_FAILED], None)
            result = resolve(self.settings, after, self.keyring)
            if result.config is None:
                return await self._reject(ctx, result.errors)
            if not diff(before, after):
                return ApplyResult(True, [], before.config_version)
            # Build the candidate bundle BEFORE persisting so the store never holds
            # a configuration that cannot be built.
            try:
                candidate = self._build(result.config)
            except Exception:  # noqa: BLE001 - e.g. httpx.InvalidURL from client construction
                _logger.warning("candidate configuration could not be built; change rejected")
                return await self._reject(ctx, [_UNBUILDABLE])
            try:
                version = await asyncio.to_thread(store.persist, before, after, ctx)
            except StaleSnapshot:
                await self._discard(candidate)
                return ApplyResult(False, [_STALE], None)
            except sqlite3.Error:
                await self._discard(candidate)
                _logger.warning("configuration store write failed; old configuration kept")
                return ApplyResult(False, [_WRITE_FAILED], None)
            self._install(candidate)
            return ApplyResult(True, [], version)

    async def _discard(self, service: GatewayService) -> None:
        await service.close()
        self._live.discard(service)
        unregister_secrets(service)

    async def reload_env(self, ctx: AuditContext) -> ApplyResult:
        """Re-read secret files and master key files, then rebuild (spec 5.6)."""
        async with self.lock:
            new_keyring = self._new_keyring()
            snapshot = StoreSnapshot.empty()
            if self.store is not None:
                try:
                    snapshot = await asyncio.to_thread(self.store.snapshot)
                except sqlite3.Error:
                    new_keyring.close()
                    return ApplyResult(False, [_WRITE_FAILED], None)
            result = resolve(self.settings, snapshot, new_keyring)
            if result.config is None:
                new_keyring.close()
                return await self._reject(ctx, result.errors) if self.store else ApplyResult(
                    False, result.errors, None
                )
            old_keyring, self.keyring = self.keyring, new_keyring
            if old_keyring is not new_keyring:
                old_keyring.close()
            await self.swap(result.config)
            if self.store is not None:
                entry = AuditEntry(
                    at=_now(), actor=ctx.actor, source_ip=ctx.source_ip, action="reload_env",
                    entity="environment", entity_id=None, changes=[], outcome="ok",
                )
                try:
                    await asyncio.to_thread(self.store.append_audit, entry)
                except sqlite3.Error:
                    _logger.warning("could not record reload_env in the audit log")
            return ApplyResult(True, [], snapshot.config_version if self.store else None)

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
        self.keyring.close()
