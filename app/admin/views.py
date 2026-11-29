"""Admin pages (spec 7.5): overview, connections, features, OCR and settings."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from markupsafe import Markup

from ..changes import (
    ChangeRejected,
    Op,
    delete_connection,
    remove_connection_key,
    set_connection_key,
    set_settings,
    take_over,
    upsert_connection,
    upsert_route,
)
from ..registry import RuntimeRegistry
from ..resolve import BUILTIN_BASE_URLS, ENV_DEFAULT_CONNECTION, STORE_KINDS, resolve
from ..runtime_config import (
    ConnectionConfig,
    RuntimeConfig,
    StoreConnection,
    StoreSnapshot,
    ValueSource,
)
from ..store import AuditContext, AuditEntry
from .auth import AdminSession, require_session
from .conntest import (
    TestResult,
    TestTarget,
    default_timeout,
    run_test,
    target_for_connection,
    target_for_feature,
)
from .forms import (
    OCR_WEBHOOK_KEYS,
    ROUTE_PARAMS,
    SETTINGS_FIELDS,
    embeddings_change_needs_confirmation,
    parse_route_form,
    parse_settings_form,
)

_logger = logging.getLogger(__name__)
router = APIRouter()
Session = Annotated[AdminSession, Depends(require_session)]

FEATURE_ORDER = (
    "chat", "chat.reasoning", "embeddings", "transcription", "image",
    "ocr.engine", "ocr.extract.invoice",
)
FEATURE_LABELS = {
    "chat": "Sohbet",
    "chat.reasoning": "Sohbet (akıl yürütme)",
    "embeddings": "Gömme (embeddings)",
    "transcription": "Ses yazıya çevirme",
    "image": "Görsel üretimi",
    "ocr.engine": "OCR motoru (Datalab)",
    "ocr.extract.invoice": "Fatura çıkarımı",
}
OCR_FEATURES = ("ocr.engine", "ocr.extract.invoice")
KIND_LABELS = {
    "deepseek": "DeepSeek", "openrouter": "OpenRouter", "openai": "OpenAI",
    "openai_compatible": "OpenAI uyumlu", "datalab": "Datalab",
}
_BADGES = {"store": "panel", "env": "ortam", "file": "dosya", "default": "varsayılan"}
_SKIP_HIDDEN = {"csrf_token", "api_key", "confirm_embeddings_change"}
MODES = ("fast", "balanced", "accurate")
_NO_STORE_ROW = "Yapılandırma deposu okunamadı."


def source_badge(src: ValueSource | None) -> Markup:
    if src is None:
        return Markup("")
    label = _BADGES.get(src.source, src.source)
    html = Markup('<span class="badge badge-{}">{}</span>').format(src.source, label)
    if src.via:
        html += Markup(' <span class="via">← {}</span>').format(src.via)
    return html


def fmt(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "Açık" if value else "Kapalı"
    return str(value)


# ---------------------------------------------------------------- helpers


def _registry(request: Request) -> RuntimeRegistry:
    return request.app.state.registry


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _htmx(request: Request) -> bool:
    return request.headers.get("hx-request", "").lower() == "true"


def _ctx(session: AdminSession, title: str, **extra: Any) -> dict[str, Any]:
    return {"title": title, "csrf_token": session.csrf_token, **extra}


def _render(
    request: Request, name: str, ctx: dict[str, Any], status: int = 200
) -> HTMLResponse:
    registry = _registry(request)
    ctx.setdefault("keyring_ok", registry.keyring.available)
    return request.app.state.templates.TemplateResponse(request, name, ctx, status_code=status)


async def _form(request: Request) -> dict[str, str]:
    data = await request.form()
    return {k: v for k, v in data.items() if isinstance(v, str)}


async def _snapshot(request: Request) -> StoreSnapshot:
    try:
        return await asyncio.to_thread(request.app.state.store.snapshot)
    except sqlite3.Error:
        return StoreSnapshot.empty()


def _env_config(request: Request) -> RuntimeConfig | None:
    """The configuration without the store: what applies when no override is set."""
    return resolve(request.app.state.settings).config


@dataclass
class State:
    """Outcome of a save, carried into the re-rendered section."""

    notice: str | None = None
    errors: list[str] = field(default_factory=list)
    confirm: list[tuple[str, str]] | None = None
    form: Mapping[str, str] | None = None


async def _commit(
    request: Request, ops: list[Op], action: str, form: Mapping[str, str]
) -> State:
    """Preview (embeddings guard), then apply.  The check runs on the server."""
    registry = _registry(request)
    if form.get("confirm_embeddings_change") != "1":
        preview = await registry.preview(ops)
        if preview.config is not None and embeddings_change_needs_confirmation(
            registry.config, preview.config
        ):
            hidden = [(k, v) for k, v in form.items() if k not in _SKIP_HIDDEN]
            return State(confirm=hidden, form=form)
    result = await registry.apply(ops, AuditContext("admin", _ip(request), action))
    if result.ok:
        return State(notice="Kaydedildi; değişiklik hemen uygulandı.")
    return State(errors=list(result.errors), form=form)


def _status(state: State, request: Request) -> int:
    """HTMX does not swap 4xx responses, so only plain form posts get 422."""
    return 422 if state.errors and not _htmx(request) else 200


# ---------------------------------------------------------------- key status


def key_status(
    config: RuntimeConfig, conn: ConnectionConfig, stored: StoreConnection | None
) -> str:
    if stored is not None and stored.api_key_ct:
        if conn.key_unavailable:
            return "Anahtar çözülemedi (ana anahtar yok)"
        return f"Anahtar kayıtlı · {stored.api_key_set_at or '—'} · kaynak: panel"
    if conn.key_unavailable:
        return "Anahtar çözülemedi (ana anahtar yok)"
    if conn.api_key and conn.api_key.get_secret_value():
        src = config.sources.get(f"connections.{conn.id}.api_key")
        if src is not None and src.source == "file":
            origin = config.connections.get(conn.env_fallback or "", conn)
            path = conn.key_file or origin.key_file
            return f"Anahtar dosyadan: {path}" if path else "Anahtar dosyadan"
        return "Anahtar ortamdan"
    return "Anahtar yok"


# ---------------------------------------------------------------- overview


def _banners(registry: RuntimeRegistry) -> list[str]:
    banners = []
    if not registry.keyring.available:
        banners.append(
            "Ana anahtar bulunamadı veya okunamadı: anahtarlar kaydedilemez ve "
            "kayıtlı anahtarlar çözülemez. " + (registry.keyring.problem or "")
        )
    if registry.startup_warning:
        banners.append(registry.startup_warning)
    return banners


@router.get("/", response_class=HTMLResponse)
async def overview(request: Request, session: Session) -> HTMLResponse:
    registry = _registry(request)
    snapshot = await _snapshot(request)
    config = registry.config
    return _render(
        request,
        "overview.html",
        _ctx(
            session, "Genel bakış",
            config=config, features=FEATURE_ORDER, labels=FEATURE_LABELS,
            route_params=ROUTE_PARAMS, settings_fields=SETTINGS_FIELDS,
            generation=registry.generation, in_flight=registry.current.in_flight,
            config_version=snapshot.config_version, banners=_banners(registry),
            last_results=request.app.state.last_results,
        ),
    )


# ---------------------------------------------------------------- connections


def _connection_rows(config: RuntimeConfig, snapshot: StoreSnapshot) -> list[dict[str, Any]]:
    rows = []
    for conn in config.connections.values():
        rows.append({
            "conn": conn,
            "status": key_status(config, conn, snapshot.connections.get(conn.id)),
            "url_src": config.sources.get(f"connections.{conn.id}.base_url"),
        })
    rows.sort(key=lambda r: (r["conn"].origin != "env", r["conn"].id))
    return rows


@router.get("/connections", response_class=HTMLResponse)
async def connections_list(request: Request, session: Session) -> HTMLResponse:
    registry = _registry(request)
    snapshot = await _snapshot(request)
    return _render(
        request, "connections.html",
        _ctx(session, "Bağlantılar", rows=_connection_rows(registry.config, snapshot),
             banners=_banners(registry)),
    )


def _section_ctx(
    request: Request, session: AdminSession, snapshot: StoreSnapshot,
    cid: str | None, state: State | None = None, test_result: TestResult | None = None,
) -> dict[str, Any]:
    """Context for the connection section: ``cid`` None means the create form."""
    registry = _registry(request)
    config = registry.config
    state = state or State()
    form = state.form or {}
    stored = snapshot.connections.get(cid) if cid else None
    conn = config.connections.get(cid) if cid else None
    is_env = conn is not None and conn.origin == "env"

    def val(name: str, current: str | None) -> str:
        return form[name] if name in form else (current or "")

    values = {
        "id": cid or form.get("id", ""),
        "kind": val("kind", stored.kind if stored else "openai_compatible"),
        "display_name": val("display_name", stored.display_name if stored else ""),
        "base_url": val("base_url", stored.base_url if stored else ""),
        "openrouter_referer": val(
            "openrouter_referer", stored.openrouter_referer if stored else ""
        ),
        "openrouter_title": val("openrouter_title", stored.openrouter_title if stored else ""),
        "enabled": (
            form.get("enabled") == "on" if "kind" in form
            else (stored.enabled if stored else True)
        ),
    }
    suggestion = re.sub(r"[^a-z0-9-]", "", (cid or "").removeprefix("env:").lower()) or "baglanti"
    return _ctx(
        session, "Yeni bağlantı" if cid is None else f"Bağlantı: {cid}",
        sid="connection-section", cid=cid, conn=conn, stored=stored, is_env=is_env,
        values=values, kinds=[(k, KIND_LABELS[k]) for k in STORE_KINDS],
        base_url_placeholder=(
            conn.base_url if conn and conn.base_url
            else BUILTIN_BASE_URLS.get(values["kind"], "")
        ),
        key_status=key_status(config, conn, stored) if conn else None,
        takeover_id=form.get("new_id", suggestion),
        takeover_copy=form.get("copy_key") == "1",
        users=sorted(f for f, r in config.routes.items() if r.connection_id == cid),
        notice=state.notice, errors=state.errors, confirm=state.confirm,
        banners=_banners(registry), test_result=test_result,
    )


def _connection_response(
    request: Request, session: AdminSession, snapshot: StoreSnapshot, cid: str | None,
    state: State, name: str = "connection_form.html",
) -> HTMLResponse:
    ctx = _section_ctx(request, session, snapshot, cid, state)
    template = "_connection_section.html" if _htmx(request) else name
    return _render(request, template, ctx, _status(state, request))


def _redirect(request: Request, url: str) -> Response:
    if _htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return Response(status_code=303, headers={"Location": url})


def _store_connection_or_404(
    cid: str, snapshot: StoreSnapshot
) -> StoreConnection:
    if cid.startswith("env:") or cid not in snapshot.connections:
        raise HTTPException(404, "Bağlantı bulunamadı.")
    return snapshot.connections[cid]


@router.get("/connections/new", response_class=HTMLResponse)
async def connection_new(request: Request, session: Session) -> HTMLResponse:
    return _render(
        request, "connection_form.html",
        _section_ctx(request, session, await _snapshot(request), None),
    )


def _must_be_new(cid: str) -> Op:
    def op(snapshot: StoreSnapshot) -> StoreSnapshot:
        if cid in snapshot.connections:
            raise ChangeRejected(f"Bu kimlikte bir bağlantı zaten var: {cid}.")
        return snapshot

    return op


def _connection_ops(cid: str, form: Mapping[str, str], request: Request) -> list[Op]:
    return [
        upsert_connection(
            cid,
            kind=form.get("kind", ""),
            display_name=form.get("display_name"),
            base_url=form.get("base_url"),
            openrouter_referer=form.get("openrouter_referer"),
            openrouter_title=form.get("openrouter_title"),
            enabled=form.get("enabled") == "on",
        ),
        set_connection_key(cid, form.get("api_key", ""), _registry(request).keyring),
    ]


@router.post("/connections", response_class=HTMLResponse)
async def connection_create(request: Request, session: Session) -> Response:
    form = await _form(request)
    cid = form.get("id", "").strip()
    ops = [_must_be_new(cid), *_connection_ops(cid, form, request)]
    state = await _commit(request, ops, "connection_create", form)
    snapshot = await _snapshot(request)
    if state.notice:
        return _redirect(request, f"/connections/{cid}")
    return _connection_response(request, session, snapshot, None, state)


@router.get("/connections/{cid}", response_class=HTMLResponse)
async def connection_detail(request: Request, cid: str, session: Session) -> HTMLResponse:
    snapshot = await _snapshot(request)
    if cid not in _registry(request).config.connections:
        raise HTTPException(404, "Bağlantı bulunamadı.")
    return _render(request, "connection_form.html", _section_ctx(request, session, snapshot, cid))


@router.post("/connections/{cid}", response_class=HTMLResponse)
async def connection_update(request: Request, cid: str, session: Session) -> Response:
    snapshot = await _snapshot(request)
    _store_connection_or_404(cid, snapshot)
    form = await _form(request)
    state = await _commit(request, _connection_ops(cid, form, request), "connection_update", form)
    if state.notice:
        state.form = None
    return _connection_response(request, session, await _snapshot(request), cid, state)


@router.post("/connections/{cid}/delete", response_class=HTMLResponse)
async def connection_delete(request: Request, cid: str, session: Session) -> Response:
    snapshot = await _snapshot(request)
    _store_connection_or_404(cid, snapshot)
    form = await _form(request)
    state = await _commit(request, [delete_connection(cid)], "connection_delete", form)
    if state.notice:
        return _redirect(request, "/connections")
    return _connection_response(request, session, snapshot, cid, state)


@router.post("/connections/{cid}/remove-key", response_class=HTMLResponse)
async def connection_remove_key(request: Request, cid: str, session: Session) -> Response:
    snapshot = await _snapshot(request)
    _store_connection_or_404(cid, snapshot)
    form = await _form(request)
    state = await _commit(request, [remove_connection_key(cid)], "connection_remove_key", form)
    if state.notice:
        state.notice = "Kayıtlı anahtar silindi."
    return _connection_response(request, session, await _snapshot(request), cid, state)


@router.post("/connections/{cid}/takeover", response_class=HTMLResponse)
async def connection_takeover(request: Request, cid: str, session: Session) -> Response:
    registry = _registry(request)
    env = registry.config.connections.get(cid)
    if env is None or env.origin != "env":
        raise HTTPException(404, "Ortam bağlantısı bulunamadı.")
    form = await _form(request)
    new_id = form.get("new_id", "").strip()
    copy_key = form.get("copy_key") == "1"
    snapshot = await _snapshot(request)
    if copy_key and not (env.api_key and env.api_key.get_secret_value()):
        state = State(
            errors=[
                "Kopyalanacak anahtar yok: bu ortam bağlantısı için bir anahtar tanımlı değil."
            ],
            form=form,
        )
        return _connection_response(request, session, snapshot, cid, state)
    ops = [take_over(cid, new_id=new_id, config=registry.config, copy_key=copy_key,
                     keyring=registry.keyring)]
    state = await _commit(request, ops, "takeover", form)
    if state.notice:
        return _redirect(request, f"/connections/{new_id}")
    return _connection_response(request, session, snapshot, cid, state)


# ---------------------------------------------------------------- features


def _param_stored(value: Any) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    return "" if value is None else str(value)


def _feature_view(
    name: str, config: RuntimeConfig, env: RuntimeConfig | None, snapshot: StoreSnapshot,
    state: State | None, page: str,
) -> dict[str, Any]:
    state = state or State()
    form = state.form or {}
    stored = snapshot.routes.get(name)
    route = config.routes[name]
    base = env.routes.get(name) if env else None
    base_src = env.sources if env else {}

    def val(field_name: str, current: str) -> str:
        return form[field_name] if field_name in form else current

    datalab = name == "ocr.engine"
    options = [
        (c.id, f"{c.display_name} ({c.id})" if c.display_name != c.id else c.id)
        for c in config.connections.values()
        if c.enabled and (c.kind == "datalab") == datalab
    ]
    prefix = f"routes.{name}"
    view: dict[str, Any] = {
        "name": name, "slug": name.replace(".", "-"), "label": FEATURE_LABELS[name],
        "page": page, "action": f"/features/{name}",
        "connection": {
            "value": val("connection_id", stored.connection_id if stored else "") or "",
            "options": options, "env_default": ENV_DEFAULT_CONNECTION[name],
            "effective": route.connection_id, "src": config.sources.get(f"{prefix}.connection"),
        },
        "model": None,
        "enabled": None,
        "params": [],
        "notice": state.notice, "errors": state.errors, "confirm": state.confirm,
    }
    if name != "ocr.engine":
        view["model"] = {
            "value": val("model", (stored.model if stored else "") or ""),
            "placeholder": (base.model if base else "") or "",
            "effective": route.model, "src": config.sources.get(f"{prefix}.model"),
            "env_src": base_src.get(f"{prefix}.model"),
        }
    if name not in ("chat", "ocr.extract.invoice"):
        stored_enabled = _param_stored(stored.enabled if stored else None) or "inherit"
        view["enabled"] = {
            "value": val("enabled", stored_enabled),
            "env_label": fmt(base.enabled) if base else "—",
            "effective": route.enabled, "src": config.sources.get(f"{prefix}.enabled"),
        }
    for pname, kind, label in ROUTE_PARAMS.get(name, []):
        stored_value = stored.params.get(pname) if stored else None
        base_value = base.params.get(pname) if base else None
        view["params"].append({
            "name": pname, "field": f"param_{pname}", "kind": kind, "label": label,
            "value": val(f"param_{pname}", _param_stored(stored_value)) or (
                "inherit" if kind == "bool" else ""
            ),
            "placeholder": fmt(base_value) if kind == "bool" else ("" if base_value is None
                                                                    else str(base_value)),
            "effective": route.params.get(pname),
            "src": config.sources.get(f"{prefix}.params.{pname}"),
            "choices": MODES if kind == "mode" else (),
        })
    return view


async def _features_ctx(
    request: Request, session: AdminSession, names: tuple[str, ...], page: str,
    states: Mapping[str, State] | None = None, title: str = "Özellikler",
) -> dict[str, Any]:
    registry = _registry(request)
    snapshot = await _snapshot(request)
    env = _env_config(request)
    states = states or {}
    features = [
        _feature_view(n, registry.config, env, snapshot, states.get(n), page) for n in names
    ]
    return _ctx(session, title, features=features, banners=_banners(registry), page=page)


@router.get("/features", response_class=HTMLResponse)
async def features_page(request: Request, session: Session) -> HTMLResponse:
    return _render(
        request, "features.html", await _features_ctx(request, session, FEATURE_ORDER, "features")
    )


@router.post("/features/{feature}", response_class=HTMLResponse)
async def feature_save(request: Request, feature: str, session: Session) -> HTMLResponse:
    if feature not in FEATURE_ORDER:
        raise HTTPException(404, "Özellik bulunamadı.")
    form = await _form(request)
    page = "ocr" if form.get("page") == "ocr" else "features"
    try:
        parsed = parse_route_form(form, feature)
    except ChangeRejected as exc:
        state = State(errors=[exc.message_tr], form=form)
    else:
        state = await _commit(request, [upsert_route(feature, **parsed)], f"route:{feature}", form)
        if state.notice:
            state.form = None
    if _htmx(request):
        ctx = await _features_ctx(request, session, (feature,), page, {feature: state})
        return _render(request, "_route_form.html", {**ctx, "f": ctx["features"][0]},
                       _status(state, request))
    names = OCR_FEATURES if page == "ocr" else FEATURE_ORDER
    ctx = await _features_ctx(request, session, names, page, {feature: state})
    if page == "ocr":
        ctx.update(await _settings_ctx(request, session, OCR_WEBHOOK_KEYS, None, "ocr"))
        ctx["title"] = "OCR"
    return _render(request, "ocr.html" if page == "ocr" else "features.html", ctx,
                   _status(state, request))


# ---------------------------------------------------------------- settings


async def _settings_ctx(
    request: Request, session: AdminSession, keys: tuple[str, ...] | None,
    state: State | None, page: str,
) -> dict[str, Any]:
    registry = _registry(request)
    config = registry.config
    env = _env_config(request)
    snapshot = await _snapshot(request)
    state = state or State()
    form = state.form or {}
    fields = []
    for key, kind, label in SETTINGS_FIELDS:
        if keys is not None and key not in keys:
            continue
        stored = snapshot.settings.get(key)
        base = getattr(env.globals, key) if env else None
        current = form[key] if key in form else (
            _param_stored(stored) or ("inherit" if kind == "bool" else "")
        )
        fields.append({
            "key": key, "kind": kind, "label": label, "value": current,
            "placeholder": fmt(base) if kind == "bool" else ("" if base is None else str(base)),
            "effective": getattr(config.globals, key),
            "src": config.sources.get(f"globals.{key}"),
        })
    return {
        "settings_fields": fields, "settings_notice": state.notice,
        "settings_errors": state.errors, "settings_page": page,
        "settings_sid": "ocr-webhook" if page == "ocr" else "settings-form",
        "csrf_token": session.csrf_token,
    }


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, session: Session) -> HTMLResponse:
    ctx = _ctx(session, "Ayarlar", banners=_banners(_registry(request)))
    ctx.update(await _settings_ctx(request, session, None, None, "settings"))
    return _render(request, "settings.html", ctx)


@router.post("/settings", response_class=HTMLResponse)
async def settings_save(request: Request, session: Session) -> HTMLResponse:
    form = await _form(request)
    page = "ocr" if form.get("page") == "ocr" else "settings"
    try:
        values = parse_settings_form(form)
    except ChangeRejected as exc:
        state = State(errors=[exc.message_tr], form=form)
    else:
        state = await _commit(request, [set_settings(values)], "settings", form)
        if state.notice:
            state.form = None
    keys = OCR_WEBHOOK_KEYS if page == "ocr" else None
    ctx = await _settings_ctx(request, session, keys, state, page)
    if _htmx(request):
        return _render(request, "_settings_form.html", ctx, _status(state, request))
    if page == "ocr":
        ctx.update(await _features_ctx(request, session, OCR_FEATURES, "ocr", title="OCR"))
        return _render(request, "ocr.html", ctx, _status(state, request))
    ctx.update(_ctx(session, "Ayarlar", banners=_banners(_registry(request))))
    return _render(request, "settings.html", ctx, _status(state, request))


@router.get("/ocr", response_class=HTMLResponse)
async def ocr_page(request: Request, session: Session) -> HTMLResponse:
    ctx = await _features_ctx(request, session, OCR_FEATURES, "ocr", title="OCR")
    ctx.update(await _settings_ctx(request, session, OCR_WEBHOOK_KEYS, None, "ocr"))
    return _render(request, "ocr.html", ctx)



# ---------------------------------------------------------------- tests


def _candidate(base: ConnectionConfig | None, cid: str, form: Mapping[str, str]) -> tuple[
    ConnectionConfig | None, bool
]:
    """The connection as typed in the form, and whether it differs from the saved one."""
    kind = form.get("kind", "").strip()
    if kind and kind not in STORE_KINDS and not (base and kind == base.kind):
        kind = ""
    url = form.get("base_url", "").strip().rstrip("/")
    key = form.get("api_key", "").strip()
    if base is None:
        if not kind:
            return None, False
        base = ConnectionConfig(
            id=cid, kind=kind, display_name=cid, base_url=BUILTIN_BASE_URLS.get(kind),
            api_key=None, key_file=None, openrouter_referer=None, openrouter_title=None,
            enabled=True, origin="store", env_fallback=None,
            send_openrouter_headers=kind == "openrouter",
        )
    changes: dict[str, Any] = {}
    if kind and kind != base.kind:
        changes["kind"] = kind
        changes["send_openrouter_headers"] = kind == "openrouter"
        if not url and base.base_url == BUILTIN_BASE_URLS.get(base.kind):
            changes["base_url"] = BUILTIN_BASE_URLS.get(kind)
    if url and url != (base.base_url or ""):
        changes["base_url"] = url
    if key:
        from pydantic import SecretStr

        changes["api_key"] = SecretStr(key)
        changes["key_unavailable"] = False
    if not changes:
        return base, False
    return base.model_copy(update=changes), True


async def _audit_test(
    request: Request, entity: str, entity_id: str, connection_id: str, kind: str,
    result: TestResult,
) -> None:
    entry = AuditEntry(
        at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        actor="admin", source_ip=_ip(request),
        action="connection_test" if entity == "connection" else "feature_test",
        entity=entity, entity_id=entity_id,
        changes=[{
            "field": "test", "connection": connection_id, "kind": kind,
            "result": "ok" if result.ok else "failed", "status": result.status,
            "latency_ms": result.latency_ms,
        }],
        outcome="ok" if result.ok else "failed",
    )
    try:
        await asyncio.to_thread(request.app.state.store.append_audit, entry)
    except sqlite3.Error:
        _logger.warning("could not record a connection test in the audit log")


async def _run(request: Request, target: Any) -> TestResult:
    async with request.app.state.verify_slots:
        return await run_test(target, transport=request.app.state.test_transport)


def _test_response(request: Request, result: TestResult) -> HTMLResponse:
    return _render(request, "_test_result.html", {"result": result})


@router.post("/connections/{cid}/test", response_class=HTMLResponse)
async def connection_test(request: Request, cid: str, session: Session) -> Response:
    config = _registry(request).config
    form = await _form(request)
    saved = config.connections.get(cid)
    candidate, modified = _candidate(saved, cid, form)
    if candidate is None:
        raise HTTPException(404, "Bağlantı bulunamadı.")
    base = target_for_connection(config, cid) if saved else None
    if base is not None:
        target = replace(base, connection=candidate)
    else:
        target = TestTarget(
            "datalab" if candidate.kind == "datalab" else "models", candidate, None, None,
            default_timeout(config),
        )
    result = await _run(request, target)
    await _audit_test(request, "connection", cid, cid, target.kind, result)
    if not modified and saved is not None:
        request.app.state.last_results[cid] = result
    if _htmx(request):
        return _test_response(request, result)
    if saved is None:
        return _redirect(request, "/connections")
    snapshot = await _snapshot(request)
    return _render(
        request, "connection_form.html",
        _section_ctx(request, session, snapshot, cid, State(form=form), result),
    )


@router.post("/features/{feature}/test", response_class=HTMLResponse)
async def feature_test(request: Request, feature: str, session: Session) -> Response:
    if feature not in FEATURE_ORDER:
        raise HTTPException(404, "Özellik bulunamadı.")
    target = target_for_feature(_registry(request).config, feature)
    result = await _run(request, target)
    await _audit_test(request, "route", feature, target.connection.id, target.kind, result)
    request.app.state.last_results[target.connection.id] = result
    if _htmx(request):
        return _test_response(request, result)
    return _redirect(request, "/")


# ---------------------------------------------------------------- history

PER_PAGE = 50


@router.get("/history", response_class=HTMLResponse)
async def history(request: Request, session: Session, page: str = "1") -> HTMLResponse:
    store = request.app.state.store
    try:
        total = await asyncio.to_thread(store.count_audit)
    except sqlite3.Error:
        total = 0
    pages = max(1, -(-total // PER_PAGE))
    number = min(max(int(page), 1), pages) if re.fullmatch(r"[0-9]{1,9}", page) else 1
    try:
        entries = await asyncio.to_thread(store.list_audit, number, PER_PAGE)
    except sqlite3.Error:
        entries = []
    return _render(
        request, "history.html",
        _ctx(session, "Geçmiş", entries=entries, page=number, pages=pages, total=total,
             banners=_banners(_registry(request))),
    )
