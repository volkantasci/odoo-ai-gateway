from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import Settings, get_settings
from .ocr import OCR_DOC_SPECS
from .protocol import (
    BadRequest,
    GatewayError,
    ProviderError,
    jsonrpc_error,
    jsonrpc_success,
)
from .registry import Lease, RuntimeRegistry
from .scrub import install_log_filter
from .service import GatewayService

_logger = logging.getLogger("odoo_ai_gateway")


def configure_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    install_log_filter()


def create_app(
    settings: Settings | None = None, *, registry: RuntimeRegistry | None = None
) -> FastAPI:
    runtime_settings = settings or (registry.settings if registry else get_settings())
    configure_logging(runtime_settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        install_log_filter()  # cover handlers added after create_app
        own = registry is None
        reg = registry if registry is not None else RuntimeRegistry(runtime_settings)
        if own:
            if runtime_settings.gateway_db_path:
                _logger.warning(
                    "GATEWAY_DB_PATH is ignored by `uvicorn app.main:app`; "
                    "start the gateway with `python -m app.serve` to use the configuration store"
                )
            await reg.start()

        def on_swap(service: GatewayService) -> None:
            app.state.service = service

        reg.on_swap.append(on_swap)
        app.state.registry = reg
        app.state.service = reg.current
        app.state.tasks = set()
        config = reg.config
        _logger.info(
            "Gateway başladı: provider=%s model=%s embeddings=%s/%s transcription=%s",
            config.connection("chat").kind,
            config.routes["chat"].model,
            config.routes["embeddings"].enabled,
            config.routes["embeddings"].model,
            config.routes["transcription"].enabled,
        )
        try:
            yield
        finally:
            tasks = list(app.state.tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if on_swap in reg.on_swap:
                reg.on_swap.remove(on_swap)
            if own:
                await reg.close()

    app = FastAPI(
        title="Odoo AI Gateway",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    async def handle_jsonrpc(
        request: Request,
        handler: Callable[[GatewayService, dict[str, Any]], Awaitable[Any]],
    ) -> JSONResponse:
        request_id: Any = None
        lease = request.app.state.registry.acquire()
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise BadRequest("JSON-RPC gövdesi bir nesne olmalıdır.")
            request_id = body.get("id")
            if body.get("method") != "call":
                raise BadRequest("Yalnızca JSON-RPC 'call' metodu destekleniyor.")
            params = body.get("params") or {}
            if not isinstance(params, dict):
                raise BadRequest("JSON-RPC params alanı bir nesne olmalıdır.")
            result = await handler(lease.service, params)
            return JSONResponse(jsonrpc_success(result, request_id))
        except GatewayError as exc:
            _logger.warning("JSON-RPC hatası: %s (%s)", exc.name, exc.message)
            return JSONResponse(jsonrpc_error(exc, request_id))
        except Exception as exc:  # noqa: BLE001 - Odoo needs a JSON-RPC error
            _logger.exception("Beklenmeyen gateway hatası")
            return JSONResponse(
                jsonrpc_error(
                    ProviderError(f"Gateway iç hatası: {type(exc).__name__}"),
                    request_id,
                )
            )
        finally:
            lease.release()

    async def schedule_completion(
        app: FastAPI, svc: GatewayService, params: dict[str, Any]
    ) -> dict[str, Any]:
        if not params.get("request_uuid") or not params.get("webhook_secret"):
            raise BadRequest("Asenkron istek için request_uuid ve webhook_secret zorunludur.")
        # The task keeps its own lease until the callback has been posted.
        lease = Lease(svc)
        task = asyncio.create_task(svc.complete_and_callback(copy.deepcopy(params)))
        app.state.tasks.add(task)
        task.add_done_callback(app.state.tasks.discard)
        task.add_done_callback(lambda _t: lease.release())
        return {}

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, Any]:
        config = request.app.state.service.config
        routes = config.routes
        return {
            "status": "ok",
            "provider": config.connection("chat").kind,
            "model": routes["chat"].model,
            "api_key_configured": bool(config.connection("chat").api_key),
            "embeddings_enabled": routes["embeddings"].enabled,
            "embeddings_provider": config.connection("embeddings").kind,
            "embeddings_model": routes["embeddings"].model,
            "embeddings_dimensions": config.embeddings_params().dimensions,
            "transcription_enabled": routes["transcription"].enabled,
            "transcription_provider": config.connection("transcription").kind,
            "transcription_model": routes["transcription"].model,
            "allow_inline_images": config.globals.allow_inline_images,
            "ocr_enabled": routes["ocr.engine"].enabled,
            "datalab_configured": bool(config.connection("ocr.engine").api_key),
            "datalab_ocr_mode": config.ocr_engine_params().mode,
            "image_generation_enabled": routes["image"].enabled,
        }

    @app.get("/")
    async def root() -> dict[str, str]:
        return {"service": "odoo-ai-gateway", "status": "ok"}

    @app.get("/capabilities")
    async def capabilities(request: Request) -> dict[str, Any]:
        routes = request.app.state.service.config.routes
        return {
            "service": "odoo-ai-gateway",
            "olg_enabled": True,
            "ocr_enabled": routes["ocr.engine"].enabled,
            "ocr_doc_types": list(OCR_DOC_SPECS),
            "embeddings_enabled": routes["embeddings"].enabled,
            "transcription_enabled": routes["transcription"].enabled,
            "image_generation_enabled": routes["image"].enabled,
        }

    @app.post("/api/odoo_ai/1/get_completions_sync")
    async def get_completions_sync(request: Request) -> JSONResponse:
        async def sync_handler(svc: GatewayService, params: dict[str, Any]) -> dict[str, Any]:
            # Odoo's _get_completions() expects a {"result": assistant} object
            # and then reads response["result"].
            return {"result": await svc.complete(params)}

        return await handle_jsonrpc(request, sync_handler)

    @app.post("/api/odoo_ai/1/get_completions")
    async def get_completions(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: schedule_completion(request.app, svc, params),
        )

    @app.post("/api/odoo_ai/1/get_default_embedding_model")
    async def get_default_embedding_model(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.default_embedding_model(),
        )

    @app.post("/api/odoo_ai/1/get_supported_embedding_models")
    async def get_supported_embedding_models(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.supported_embedding_models(),
        )

    @app.post("/api/odoo_ai/1/get_embeddings")
    async def get_embeddings(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.embeddings(params),
        )

    @app.post("/api/odoo_ai/1/get_transcription")
    async def get_transcription(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.transcription(params),
        )

    @app.post("/api/odoo_ai/1/get_realtime_session_token")
    async def get_realtime_session_token(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.realtime_session_token(),
        )

    @app.post("/api/odoo_ai/1/report_realtime_session_usage")
    async def report_realtime_session_usage(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.report_realtime_usage(),
        )

    @app.post("/api/extract/invoice/2/parse")
    async def ocr_parse(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.ocr.parse(params),
        )

    @app.post("/api/extract/invoice/2/get_result")
    async def ocr_get_result(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.ocr.get_result(params),
        )

    @app.post("/api/extract/invoice/2/validate")
    async def ocr_validate(request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.ocr.validate(params),
        )

    @app.post("/api/extract/{doc_type}/2/parse")
    async def ocr_doc_parse(doc_type: str, request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.ocr.parse(params, doc_type=doc_type),
        )

    @app.post("/api/extract/{doc_type}/2/get_result")
    async def ocr_doc_get_result(doc_type: str, request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.ocr.get_result(params),
        )

    @app.post("/api/extract/{doc_type}/2/validate")
    async def ocr_doc_validate(doc_type: str, request: Request) -> JSONResponse:
        return await handle_jsonrpc(
            request,
            lambda svc, params: svc.ocr.validate(params),
        )

    @app.post("/api/olg/1/chat")
    async def olg_chat(request: Request) -> JSONResponse:
        async def olg_handler(svc: GatewayService, params: dict[str, Any]) -> dict[str, Any]:
            prompt = params.get("prompt")
            history = params.get("conversation_history") or []
            if not isinstance(history, list):
                raise BadRequest("conversation_history liste olmalıdır.")
            messages: list[dict[str, Any]] = []
            for item in history:
                if isinstance(item, dict) and item.get("role") and item.get("content") is not None:
                    messages.append(item)
            if prompt:
                messages.append(
                    {"role": "user", "content": [{"type": "text", "text": str(prompt)}]}
                )
            if not messages:
                raise BadRequest("OLG isteğinde prompt veya conversation_history zorunludur.")
            completion_params: dict[str, Any] = {
                "messages": messages,
                "usage": params.get("usage") or "olg",
            }
            if params.get("system_prompt"):
                completion_params["instructions"] = str(params["system_prompt"])
            if params.get("schema"):
                completion_params["schema"] = params["schema"]
            if params.get("boost_reasoning"):
                completion_params["boost_reasoning"] = True
            assistant = await svc.complete(completion_params)
            parts = assistant.get("content") or []
            text_chunks = [
                str(p.get("text") or "")
                for p in parts
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            return {
                "status": "success",
                "content": "\n".join(c for c in text_chunks if c),
                "assistant": assistant,
            }

        return await handle_jsonrpc(request, olg_handler)

    return app


app = create_app()
