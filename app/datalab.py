from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

from .protocol import ProviderError

_logger = logging.getLogger(__name__)


class DatalabClient:
    """Small async client for Datalab's Chandra OCR conversion API."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None,
        mode: str,
        timeout: float,
        poll_interval: float,
        connect_timeout: float,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.mode = mode
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._client = httpx.AsyncClient(
            base_url=self.base_url + "/",
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
            headers={
                "User-Agent": "odoo-ai-gateway/0.1",
                "Accept": "application/json",
            },
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ProviderError(
                "DATALAB_API_KEY veya /run/secrets/datalab_api_key tanımlı değil."
            )
        return {"X-Api-Key": self.api_key}

    async def convert(
        self,
        file_bytes: bytes,
        *,
        filename: str,
        mimetype: str,
        mode: str | None = None,
    ) -> dict[str, Any]:
        headers = self._headers()
        data = {
            "output_format": "markdown",
            "mode": mode or self.mode,
        }
        try:
            response = await self._client.post(
                "api/v1/convert",
                headers=headers,
                data=data,
                files={"file": (filename, file_bytes, mimetype)},
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Datalab OCR bağlantı hatası: {type(exc).__name__}"
            ) from exc

        if response.status_code >= 400:
            detail = response.text[:500].replace("\n", " ")
            raise ProviderError(
                f"Datalab OCR hatası ({response.status_code}): {detail}",
                status_code=response.status_code,
            )
        initial = response.json()
        if not initial.get("success", True):
            raise ProviderError(
                f"Datalab OCR isteği reddedildi: {initial.get('error') or 'bilinmeyen hata'}"
            )
        check_url = initial.get("request_check_url")
        if not check_url:
            raise ProviderError("Datalab OCR yanıtında request_check_url yok.")

        deadline = asyncio.get_running_loop().time() + self.timeout
        while True:
            if asyncio.get_running_loop().time() >= deadline:
                raise ProviderError("Datalab OCR zaman aşımına uğradı.")
            try:
                poll = await self._client.get(check_url, headers=headers)
            except httpx.HTTPError as exc:
                raise ProviderError(
                    f"Datalab OCR sonuç bağlantı hatası: {type(exc).__name__}"
                ) from exc
            if poll.status_code >= 400:
                detail = poll.text[:500].replace("\n", " ")
                raise ProviderError(
                    f"Datalab OCR sonuç hatası ({poll.status_code}): {detail}",
                    status_code=poll.status_code,
                )
            result = poll.json()
            status = str(result.get("status") or "").lower()
            if status in {"failed", "error", "cancelled"}:
                raise ProviderError(
                    f"Datalab OCR başarısız: {result.get('error') or status}"
                )
            if status == "complete":
                markdown = result.get("markdown")
                if not markdown and result.get("json") is not None:
                    markdown = json.dumps(result["json"], ensure_ascii=False)
                if not markdown:
                    raise ProviderError("Datalab OCR boş sonuç döndürdü.")
                return {
                    "text": markdown,
                    "page_count": result.get("page_count"),
                    "cost": result.get("cost_breakdown") or result.get("total_cost"),
                    "metadata": result.get("metadata") or {},
                    "request_id": initial.get("request_id"),
                }
            await asyncio.sleep(self.poll_interval)
