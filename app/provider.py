from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any

import httpx

from .config import Settings
from .protocol import ProviderError

_logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}


class DeepSeekClient:
    """Minimal async client for DeepSeek's OpenAI-compatible chat API."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.api_key = settings.deepseek_key
        self._client = httpx.AsyncClient(
            base_url=settings.deepseek_base_url.rstrip("/") + "/",
            timeout=httpx.Timeout(
                settings.request_timeout_seconds,
                connect=settings.connect_timeout_seconds,
            ),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def chat_completion(
        self,
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise ProviderError(
                "DEEPSEEK_API_KEY veya /run/secrets/deepseek_api_key tanımlı değil."
            )

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        last_error: Exception | None = None
        for attempt in range(self.settings.max_provider_retries):
            try:
                response = await self._client.post(
                    "chat/completions",
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(timeout, connect=self.settings.connect_timeout_seconds),
                )
                retryable = response.status_code in _RETRYABLE_STATUS
                if retryable and attempt + 1 < self.settings.max_provider_retries:
                    _logger.warning(
                        "DeepSeek geçici hata döndürdü: status=%s attempt=%s",
                        response.status_code,
                        attempt + 1,
                    )
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                if response.status_code >= 400:
                    detail = response.text[:400].replace("\n", " ")
                    raise ProviderError(
                        f"DeepSeek API hatası ({response.status_code}): {detail}",
                        status_code=response.status_code,
                    )
                data = response.json()
                if not isinstance(data, dict):
                    raise ProviderError("DeepSeek API geçersiz bir JSON yanıtı döndürdü.")
                return data
            except ProviderError:
                raise
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = exc
                _logger.warning(
                    "DeepSeek bağlantı hatası: %s attempt=%s",
                    type(exc).__name__,
                    attempt + 1,
                )
                if attempt + 1 >= self.settings.max_provider_retries:
                    break
                await asyncio.sleep(0.5 * (2**attempt))
            except httpx.HTTPError as exc:
                last_error = exc
                _logger.warning("DeepSeek HTTP hatası: %s", type(exc).__name__)
                break

        raise ProviderError(
            "DeepSeek API'sine ulaşılamadı: "
            + (str(last_error) if last_error else "bilinmeyen hata")
        )


class OpenAICompatibleClient:
    """Optional OpenAI-compatible helpers for embeddings, audio and images."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None,
        model: str,
        timeout: float,
        connect_timeout: float,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self._client = httpx.AsyncClient(
            base_url=self.base_url + "/",
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ProviderError("İlgili sağlayıcı API anahtarı yapılandırılmadı.")
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }

    async def embeddings(self, inputs: list[str]) -> list[list[float]]:
        response = await self._client.post(
            "embeddings",
            headers=self._headers(),
            json={"model": self.model, "input": inputs},
        )
        if response.status_code >= 400:
            raise ProviderError(
                f"Embedding sağlayıcısı hata döndürdü ({response.status_code}).",
                status_code=response.status_code,
            )
        data = response.json()
        items = sorted(data.get("data") or [], key=lambda item: item.get("index", 0))
        vectors = [item.get("embedding") for item in items]
        if len(vectors) != len(inputs) or any(not isinstance(v, list) for v in vectors):
            raise ProviderError("Embedding sağlayıcısı beklenen vektörleri döndürmedi.")
        return vectors

    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        mimetype: str,
        language: str | None,
    ) -> str:
        data: dict[str, str] = {"model": self.model}
        if language:
            data["language"] = language
        response = await self._client.post(
            "audio/transcriptions",
            headers=self._headers(),
            data=data,
            files={"file": ("audio", audio_bytes, mimetype or "audio/mpeg")},
        )
        if response.status_code >= 400:
            raise ProviderError(
                f"Transkripsiyon sağlayıcısı hata döndürdü ({response.status_code}).",
                status_code=response.status_code,
            )
        payload = response.json()
        text = payload.get("text")
        if not isinstance(text, str):
            raise ProviderError("Transkripsiyon sağlayıcısı metin döndürmedi.")
        return text

    async def generate_image(self, prompt: str, *, size: str = "1024x1024") -> str:
        response = await self._client.post(
            "images/generations",
            headers=self._headers(),
            json={
                "model": self.model,
                "prompt": prompt,
                "size": size,
                "response_format": "b64_json",
                "n": 1,
            },
        )
        if response.status_code >= 400:
            raise ProviderError(
                f"Görsel sağlayıcısı hata döndürdü ({response.status_code}).",
                status_code=response.status_code,
            )
        payload = response.json()
        items = payload.get("data") or []
        if not items or not items[0].get("b64_json"):
            raise ProviderError("Görsel sağlayıcısı base64 veri döndürmedi.")
        data = items[0]["b64_json"]
        # Verify it is decodable before forwarding it to Odoo.
        base64.b64decode(data, validate=False)
        return data
