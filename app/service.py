from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import time
from typing import Any

import httpx

from .config import Settings
from .ocr import InMemoryJobStore, OCRService
from .protocol import (
    BadRequest,
    ProviderError,
    UnsupportedFeature,
    build_completion_request,
    callback_signature,
    callback_url,
    openai_response_to_odoo,
    parts_to_text,
)
from .provider import ChatClient, OpenAICompatibleClient
from .resolve import as_runtime_config
from .runtime_config import ConnectionConfig, RuntimeConfig
from .scrub import scrub

_logger = logging.getLogger(__name__)


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(float(value) ** 2 for value in vector))
    if not norm:
        return vector
    return [float(value) / norm for value in vector]


class GatewayService:
    def __init__(
        self,
        config: RuntimeConfig | Settings,
        *,
        jobs: InMemoryJobStore | None = None,
        generation: int = 0,
    ) -> None:
        config = as_runtime_config(config)
        self.config = config
        self.generation = generation
        self.in_flight = 0
        g = config.globals
        chat_conn = config.connection("chat")
        self.chat = self._chat_client(config, chat_conn)
        self.extract_chat: ChatClient | None = None
        invoice_conn_id = config.routes["ocr.extract.invoice"].connection_id
        if invoice_conn_id != config.routes["chat"].connection_id:
            self.extract_chat = self._chat_client(
                config, config.connection("ocr.extract.invoice")
            )
        self.ocr = OCRService(config, self.chat, extract_chat=self.extract_chat, jobs=jobs)
        self.embeddings_client: OpenAICompatibleClient | None = None
        self.transcription_client: OpenAICompatibleClient | None = None
        self.image_client: OpenAICompatibleClient | None = None

        if config.routes["embeddings"].enabled:
            params = config.embeddings_params()
            self.embeddings_client = self._compatible_client(
                config, "embeddings", dimensions=params.dimensions, input_type=params.input_type
            )
        if config.routes["transcription"].enabled:
            self.transcription_client = self._compatible_client(config, "transcription")
        if config.routes["image"].enabled:
            self.image_client = self._compatible_client(config, "image")
        self._callback_client = httpx.AsyncClient(
            timeout=httpx.Timeout(g.callback_timeout_seconds),
        )

    @property
    def busy(self) -> bool:
        return self.in_flight > 0 or bool(self.ocr.tasks)

    def grace_seconds(self) -> float:
        g = self.config.globals
        longest = max(g.request_timeout_seconds, self.config.ocr_engine_params().timeout_seconds)
        return 2 * longest + 60

    @staticmethod
    def _key(conn: ConnectionConfig) -> str | None:
        return conn.api_key.get_secret_value() if conn.api_key else None

    def _chat_client(self, config: RuntimeConfig, conn: ConnectionConfig) -> ChatClient:
        return ChatClient(
            provider=conn.kind,
            base_url=conn.base_url or "",
            api_key=self._key(conn),
            extra_headers=conn.extra_headers(),
            timeout=config.globals.request_timeout_seconds,
            connect_timeout=config.globals.connect_timeout_seconds,
            max_retries=config.chat_params().retries,
        )

    def _compatible_client(
        self,
        config: RuntimeConfig,
        feature: str,
        *,
        dimensions: int | None = None,
        input_type: str | None = None,
    ) -> OpenAICompatibleClient:
        conn = config.connection(feature)
        return OpenAICompatibleClient(
            provider=conn.kind,
            base_url=conn.base_url or "",
            api_key=self._key(conn),
            model=config.routes[feature].model or "",
            timeout=config.globals.request_timeout_seconds,
            connect_timeout=config.globals.connect_timeout_seconds,
            extra_headers=conn.extra_headers(),
            dimensions=dimensions,
            input_type=input_type,
        )

    async def close(self) -> None:
        await self.ocr.close()
        await self.chat.close()
        if self.extract_chat:
            await self.extract_chat.close()
        await self._callback_client.aclose()
        for client in (self.embeddings_client, self.transcription_client, self.image_client):
            if client:
                await client.close()

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        if params.get("image_generation"):
            assistant = await self._generate_image(params)
        else:
            payload, timeout = build_completion_request(params, self.config)
            try:
                response = await self.chat.chat_completion(payload, timeout=timeout)
            except ProviderError as exc:
                # Some OpenAI-compatible providers reject response_format.  The
                # schema is already in the system prompt, so retry once without
                # the request-level JSON-mode hint.
                if exc.status_code == 400 and payload.pop("response_format", None):
                    _logger.warning(
                        "Sağlayıcı response_format desteklemedi; JSON istemiyle "
                        "tekrar deneniyor."
                    )
                    response = await self.chat.chat_completion(payload, timeout=timeout)
                else:
                    raise
            assistant = openai_response_to_odoo(
                response,
                model=payload["model"],
                provider=self.config.connection("chat").kind,
            )

        reasoning_model = self.config.routes["chat.reasoning"].model
        logged_model = (
            params.get("boost_reasoning") and reasoning_model
        ) or self.config.routes["chat"].model
        _logger.info(
            "completion provider=%s usage=%r model=%r tools=%d duration=%.2fs",
            self.config.connection("chat").kind,
            params.get("usage"),
            logged_model,
            len(params.get("tools") or []),
            time.monotonic() - started,
        )
        if self.config.log_prompts:
            messages = json.dumps(params.get("messages"), ensure_ascii=False)[:4000]
            _logger.debug("messages=%s", messages)
        return assistant

    async def complete_and_callback(self, params: dict[str, Any]) -> None:
        request_uuid = params.get("request_uuid")
        webhook_secret = params.get("webhook_secret")
        if not request_uuid or not webhook_secret:
            raise BadRequest("Asenkron istek için request_uuid ve webhook_secret zorunludur.")

        started = time.monotonic()
        try:
            assistant = await self.complete(params)
            llm_result: Any = {"result": assistant}
            llm_error: Any = False
        except Exception as exc:  # noqa: BLE001 - always notify Odoo
            _logger.exception("AI isteği başarısız oldu: request_uuid=%s", request_uuid)
            llm_result = False
            llm_error = scrub(str(exc))[:1000]

        url = callback_url(params, self.config)
        if not url:
            _logger.error("Webhook URL bulunamadı: request_uuid=%s", request_uuid)
            return
        signature = callback_signature(
            str(webhook_secret), str(request_uuid), llm_result, llm_error
        )
        body = {
            "request_uuid": request_uuid,
            "llm_result": llm_result,
            "llm_error": llm_error,
            "signature": signature,
        }
        for attempt in range(self.config.globals.callback_retries):
            try:
                response = await self._callback_client.post(url, json=body)
                if 200 <= response.status_code < 300:
                    _logger.info(
                        "Odoo callback gönderildi: request_uuid=%s duration=%.2fs",
                        request_uuid,
                        time.monotonic() - started,
                    )
                    return
                _logger.warning(
                    "Odoo callback HTTP %s: request_uuid=%s",
                    response.status_code,
                    request_uuid,
                )
            except httpx.HTTPError as exc:
                _logger.warning(
                    "Odoo callback hatası: request_uuid=%s error=%s",
                    request_uuid,
                    type(exc).__name__,
                )
            if attempt + 1 < self.config.globals.callback_retries:
                await asyncio.sleep(0.5 * (2**attempt))
        _logger.error("Odoo callback teslim edilemedi: request_uuid=%s", request_uuid)

    async def _generate_image(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.image_client:
            raise UnsupportedFeature(
                "Görsel üretimi bu gateway'de etkin değil. "
                "IMAGE_GENERATION_ENABLED=true ve OpenAI uyumlu bir sağlayıcı gerekir."
            )
        prompt = self._last_user_text(params.get("messages") or [])
        if not prompt:
            raise BadRequest("Görsel üretimi için istem metni bulunamadı.")
        aspect = str(params.get("aspect_ratio") or "1:1")
        size = {
            "1:1": "1024x1024",
            "4:3": "1536x1024",
            "16:9": "1536x1024",
            "3:4": "1024x1536",
            "9:16": "1024x1536",
        }.get(aspect, "1024x1024")
        data = await self.image_client.generate_image(prompt, size=size)
        return {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Görsel oluşturuldu."},
                {
                    "type": "inline_data",
                    "data": data,
                    "mimetype": "image/png",
                    "metadata": {"aspect_ratio": aspect},
                },
            ],
            "provider_metadata": {
                "gateway": "odoo-ai-gateway",
                "provider": self.config.connection("image").kind,
            },
        }

    @staticmethod
    def _last_user_text(messages: list[dict[str, Any]]) -> str:
        for message in reversed(messages):
            if message.get("role") != "user":
                continue
            text = parts_to_text(message.get("content"))
            if text:
                return text
        return ""

    async def default_embedding_model(self) -> str:
        if not self.embeddings_client:
            raise UnsupportedFeature(
                "Embedding hizmeti bu gateway'de etkin değil. "
                "EMBEDDINGS_ENABLED=true ve geçerli bir sağlayıcı yapılandırması gerekir."
            )
        return self.config.routes["embeddings"].model or ""

    async def supported_embedding_models(self) -> list[str]:
        if not self.embeddings_client:
            raise UnsupportedFeature(
                "Embedding hizmeti bu gateway'de etkin değil. "
                "EMBEDDINGS_ENABLED=true ve geçerli bir sağlayıcı yapılandırması gerekir."
            )
        return [self.config.routes["embeddings"].model or ""]

    async def embeddings(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.embeddings_client:
            raise UnsupportedFeature("Embedding hizmeti bu gateway'de etkin değil.")
        raw_input = params.get("input")
        if not isinstance(raw_input, list) or not raw_input:
            raise BadRequest("get_embeddings için input listesi zorunludur.")
        inputs: list[str] = []
        for item in raw_input:
            if isinstance(item, str):
                inputs.append(item)
            elif isinstance(item, dict):
                title = item.get("title") or ""
                content = item.get("content") or ""
                inputs.append(
                    parts_to_text(
                        [{"type": "text", "text": f"{title}\n{content}"}]
                    )
                )
            else:
                inputs.append(parts_to_text(item))

        vectors = await self.embeddings_client.embeddings(inputs)
        embeddings_params = self.config.embeddings_params()
        expected = embeddings_params.dimensions
        if expected:
            normalized: list[list[float]] = []
            for vector in vectors:
                if len(vector) == expected:
                    normalized.append(vector)
                elif embeddings_params.allow_truncate and len(vector) > expected:
                    normalized.append(_normalize(vector[:expected]))
                else:
                    raise ProviderError(
                        f"Embedding boyutu {len(vector)}, Odoo'nun beklediği "
                        f"{expected} ile uyuşmuyor. EMBEDDINGS_DIMENSIONS değerini "
                        "kontrol edin."
                    )
            vectors = normalized
        _logger.info(
            "embeddings provider=%s model=%s inputs=%d dimensions=%s",
            self.config.connection("embeddings").kind,
            self.config.routes["embeddings"].model,
            len(inputs),
            expected,
        )
        return {"embeddings": vectors}

    async def transcription(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.transcription_client:
            raise UnsupportedFeature(
                "Transkripsiyon bu gateway'de etkin değil. "
                "TRANSCRIPTION_ENABLED=true ve OpenAI uyumlu bir Whisper "
                "sağlayıcısı gerekir."
            )
        audio = params.get("audio")
        if not audio:
            raise BadRequest("Transkripsiyon için audio alanı zorunludur.")
        try:
            audio_bytes = base64.b64decode(audio, validate=False)
        except (ValueError, TypeError) as exc:
            raise BadRequest("audio alanı geçerli base64 değil.") from exc
        text = await self.transcription_client.transcribe(
            audio_bytes,
            mimetype=str(params.get("mimetype") or "audio/mpeg"),
            language=params.get("language"),
        )
        return {"text": text}

    async def realtime_session_token(self) -> dict[str, Any]:
        raise UnsupportedFeature(
            "Gerçek zamanlı ses oturumu bu gateway'de desteklenmiyor. "
            "Bu özellik için OpenAI Realtime uyumlu ayrı bir sağlayıcı gerekir."
        )

    async def report_realtime_usage(self) -> dict[str, Any]:
        # No local token was issued, so there is nothing to reconcile.
        return {}
