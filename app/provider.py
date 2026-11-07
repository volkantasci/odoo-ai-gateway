from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
from typing import Any

import httpx

from .protocol import ProviderError

_logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}


def openrouter_headers(referer: str | None, title: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if referer:
        headers["HTTP-Referer"] = referer
    if title:
        headers["X-OpenRouter-Title"] = title
    return headers


class ChatClient:
    """Async OpenAI-compatible chat client (DeepSeek, OpenRouter, etc.)."""

    def __init__(
        self,
        *,
        provider: str,
        base_url: str,
        api_key: str | None,
        extra_headers: dict[str, str],
        timeout: float,
        connect_timeout: float,
        max_retries: int,
    ) -> None:
        self.provider = provider
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.extra_headers = dict(extra_headers)
        self.connect_timeout = connect_timeout
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(
            base_url=self.base_url + "/",
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ProviderError(
                "AI_API_KEY veya AI_API_KEY_FILE tanımlı değil."
            )
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            **self.extra_headers,
        }

    async def chat_completion(
        self,
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        headers = self._headers()
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                response = await self._client.post(
                    "chat/completions",
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(
                        timeout, connect=self.connect_timeout
                    ),
                )
                retryable = response.status_code in _RETRYABLE_STATUS
                if retryable and attempt + 1 < self.max_retries:
                    _logger.warning(
                        "%s geçici hata döndürdü: status=%s attempt=%s",
                        self.provider,
                        response.status_code,
                        attempt + 1,
                    )
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                if response.status_code >= 400:
                    detail = response.text[:400].replace("\n", " ")
                    raise ProviderError(
                        f"{self.provider} API hatası ({response.status_code}): {detail}",
                        status_code=response.status_code,
                    )
                data = response.json()
                if not isinstance(data, dict):
                    raise ProviderError(
                        f"{self.provider} geçersiz bir JSON yanıtı döndürdü."
                    )
                return data
            except ProviderError:
                raise
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = exc
                _logger.warning(
                    "%s bağlantı hatası: %s attempt=%s",
                    self.provider,
                    type(exc).__name__,
                    attempt + 1,
                )
                if attempt + 1 >= self.max_retries:
                    break
                await asyncio.sleep(0.5 * (2**attempt))
            except httpx.HTTPError as exc:
                last_error = exc
                _logger.warning(
                    "%s HTTP hatası: %s", self.provider, type(exc).__name__
                )
                break

        raise ProviderError(
            f"{self.provider} API'sine ulaşılamadı: "
            + (str(last_error) if last_error else "bilinmeyen hata")
        )


class OpenAICompatibleClient:
    """Optional OpenAI-compatible helpers for embeddings, audio and images."""

    def __init__(
        self,
        *,
        provider: str,
        base_url: str,
        api_key: str | None,
        model: str,
        timeout: float,
        connect_timeout: float,
        extra_headers: dict[str, str] | None = None,
        dimensions: int | None = None,
        input_type: str | None = None,
    ) -> None:
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.extra_headers = extra_headers or {}
        self.dimensions = dimensions
        self.input_type = input_type
        self._client = httpx.AsyncClient(
            base_url=self.base_url + "/",
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ProviderError(
                f"{self.provider} API anahtarı yapılandırılmadı."
            )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            **self.extra_headers,
        }
        return headers

    async def embeddings(self, inputs: list[str]) -> list[list[float]]:
        payload: dict[str, Any] = {
            "model": self.model,
            "input": inputs,
            "encoding_format": "float",
        }
        if self.dimensions:
            payload["dimensions"] = self.dimensions
        if self.input_type:
            payload["input_type"] = self.input_type
        response = await self._client.post(
            "embeddings",
            headers=self._headers(),
            json=payload,
        )
        if response.status_code >= 400:
            raise ProviderError(
                f"{self.provider} embedding sağlayıcısı hata döndürdü "
                f"({response.status_code}).",
                status_code=response.status_code,
            )
        data = response.json()
        items = sorted(data.get("data") or [], key=lambda item: item.get("index", 0))
        vectors = [item.get("embedding") for item in items]
        if len(vectors) != len(inputs) or any(not isinstance(v, list) for v in vectors):
            raise ProviderError(
                f"{self.provider} embedding sağlayıcısı beklenen vektörleri döndürmedi."
            )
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
        normalized_mimetype = {
            "audio/mp3": "audio/mpeg",
            "audio/x-mp3": "audio/mpeg",
            "audio/mpeg3": "audio/mpeg",
        }.get((mimetype or "").lower(), mimetype or "audio/mpeg")
        extension = mimetypes.guess_extension(normalized_mimetype) or ".mp3"
        response = await self._client.post(
            "audio/transcriptions",
            headers=self._headers(),
            data=data,
            files={
                "file": (
                    f"audio{extension}",
                    audio_bytes,
                    normalized_mimetype,
                )
            },
        )
        if response.status_code == 402 and self.provider == "openrouter":
            raise ProviderError(
                "OpenRouter ses transkripsiyonu için hesapta en az $0.50 "
                "bakiye gerekiyor.",
                status_code=402,
            )
        if response.status_code >= 400:
            raise ProviderError(
                f"{self.provider} transkripsiyon sağlayıcısı hata döndürdü "
                f"({response.status_code}).",
                status_code=response.status_code,
            )
        payload = response.json()
        text = payload.get("text")
        if not isinstance(text, str):
            raise ProviderError(
                f"{self.provider} transkripsiyon sağlayıcısı metin döndürmedi."
            )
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
                f"{self.provider} görsel sağlayıcısı hata döndürdü "
                f"({response.status_code}).",
                status_code=response.status_code,
            )
        payload = response.json()
        items = payload.get("data") or []
        if not items or not items[0].get("b64_json"):
            raise ProviderError(
                f"{self.provider} görsel sağlayıcısı base64 veri döndürmedi."
            )
        data = items[0]["b64_json"]
        # Verify it is decodable before forwarding it to Odoo.
        base64.b64decode(data, validate=False)
        return data
