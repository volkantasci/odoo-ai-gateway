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
from .ocr import OCRService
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

_logger = logging.getLogger(__name__)


def _openrouter_headers(settings: Settings, provider: str) -> dict[str, str]:
    if provider != "openrouter":
        return {}
    headers: dict[str, str] = {}
    if settings.openrouter_referer:
        headers["HTTP-Referer"] = settings.openrouter_referer
    if settings.openrouter_title:
        headers["X-OpenRouter-Title"] = settings.openrouter_title
    return headers


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(float(value) ** 2 for value in vector))
    if not norm:
        return vector
    return [float(value) / norm for value in vector]


class GatewayService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.chat = ChatClient(settings)
        self.ocr = OCRService(settings, self.chat)
        self.embeddings_client: OpenAICompatibleClient | None = None
        self.transcription_client: OpenAICompatibleClient | None = None
        self.image_client: OpenAICompatibleClient | None = None

        if settings.embeddings_enabled:
            provider = settings.embeddings_provider_name
            self.embeddings_client = OpenAICompatibleClient(
                provider=provider,
                base_url=settings.embeddings_base_url_effective,
                api_key=settings.embeddings_api_key_effective,
                model=settings.embeddings_model,
                timeout=settings.request_timeout_seconds,
                connect_timeout=settings.connect_timeout_seconds,
                extra_headers=_openrouter_headers(settings, provider),
                dimensions=settings.embeddings_dimensions,
                input_type=settings.embeddings_input_type,
            )
        if settings.transcription_enabled:
            self.transcription_client = OpenAICompatibleClient(
                provider=settings.transcription_provider,
                base_url=settings.transcription_base_url,
                api_key=settings.transcription_api_key_effective,
                model=settings.transcription_model,
                timeout=settings.request_timeout_seconds,
                connect_timeout=settings.connect_timeout_seconds,
                extra_headers=_openrouter_headers(
                    settings, settings.transcription_provider
                ),
            )
        if settings.image_generation_enabled:
            self.image_client = OpenAICompatibleClient(
                provider=settings.image_provider,
                base_url=settings.image_base_url,
                api_key=settings.image_api_key_effective,
                model=settings.image_model,
                timeout=settings.request_timeout_seconds,
                connect_timeout=settings.connect_timeout_seconds,
            )
        self._callback_client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.callback_timeout_seconds),
        )

    async def close(self) -> None:
        await self.ocr.close()
        await self.chat.close()
        await self._callback_client.aclose()
        for client in (self.embeddings_client, self.transcription_client, self.image_client):
            if client:
                await client.close()

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        if params.get("image_generation"):
            assistant = await self._generate_image(params)
        else:
            payload, timeout = build_completion_request(params, self.settings)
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
                provider=self.settings.provider_name,
            )

        _logger.info(
            "completion provider=%s usage=%r model=%r tools=%d duration=%.2fs",
            self.settings.provider_name,
            params.get("usage"),
            (params.get("boost_reasoning") and self.settings.text_reasoning_model)
            or self.settings.text_model,
            len(params.get("tools") or []),
            time.monotonic() - started,
        )
        if self.settings.log_prompts:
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
            llm_error = str(exc)[:1000]

        url = callback_url(params, self.settings)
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
        for attempt in range(self.settings.callback_retries):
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
            if attempt + 1 < self.settings.callback_retries:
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
                "provider": self.settings.image_provider,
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
        return self.settings.embeddings_model

    async def supported_embedding_models(self) -> list[str]:
        if not self.embeddings_client:
            raise UnsupportedFeature(
                "Embedding hizmeti bu gateway'de etkin değil. "
                "EMBEDDINGS_ENABLED=true ve geçerli bir sağlayıcı yapılandırması gerekir."
            )
        return [self.settings.embeddings_model]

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
        expected = self.settings.embeddings_dimensions
        if expected:
            normalized: list[list[float]] = []
            for vector in vectors:
                if len(vector) == expected:
                    normalized.append(vector)
                elif self.settings.embeddings_allow_truncate and len(vector) > expected:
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
            self.settings.embeddings_provider_name,
            self.settings.embeddings_model,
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
