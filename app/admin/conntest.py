"""Connection tests (spec 7.5): one small request per connection or feature.

A result is built from the HTTP status and fixed Turkish phrases.  Neither the
response body nor exception text ever reaches the message.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Literal

import httpx

from ..resolve import BUILTIN_BASE_URLS
from ..runtime_config import ConnectionConfig, RuntimeConfig
from ..scrub import register_secrets, scrub, unregister_secrets

Kind = Literal["chat", "embeddings", "models", "datalab"]

MAX_MESSAGE = 200
MAX_TIMEOUT = 20.0
MAX_CONNECT_TIMEOUT = 10.0
_DATALAB_PROBE = "api/v1/convert/" + "0" * 32
_CHAT_FEATURES = {"chat", "chat.reasoning", "ocr.extract.invoice"}


@dataclass(frozen=True)
class TestTarget:
    __test__ = False  # not a pytest class

    kind: Kind
    connection: ConnectionConfig
    model: str | None
    dimensions: int | None
    timeout: float


@dataclass(frozen=True)
class TestResult:
    __test__ = False  # not a pytest class

    ok: bool
    status: int | None
    latency_ms: int
    message: str


def default_timeout(config: RuntimeConfig) -> float:
    return max(1.0, min(config.globals.request_timeout_seconds, MAX_TIMEOUT))


def target_for_feature(config: RuntimeConfig, feature: str) -> TestTarget:
    route = config.routes[feature]
    conn = config.connections[route.connection_id]
    if feature == "ocr.engine":
        kind: Kind = "datalab"
    elif feature in _CHAT_FEATURES:
        kind = "chat"
    elif feature == "embeddings":
        kind = "embeddings"
    else:
        kind = "models"
    dims = route.params.get("dimensions") if kind == "embeddings" else None
    return TestTarget(kind, conn, route.model, dims, default_timeout(config))


def target_for_connection(config: RuntimeConfig, connection_id: str) -> TestTarget:
    conn = config.connections[connection_id]
    kind: Kind = "datalab" if conn.kind == "datalab" else "models"
    return TestTarget(kind, conn, None, None, default_timeout(config))


def _result(ok: bool, status: int | None, started: float, message: str) -> TestResult:
    latency = int((time.monotonic() - started) * 1000)
    return TestResult(ok, status, latency, scrub(message)[:MAX_MESSAGE])


def _status_message(kind: Kind, status: int) -> tuple[bool, str]:
    if kind == "datalab" and status in (400, 404):
        return True, f"Anahtar kabul edildi (HTTP {status})."
    if 200 <= status < 300:
        return True, f"Bağlantı başarılı (HTTP {status})."
    if status in (401, 403):
        return False, f"Anahtar reddedildi (HTTP {status})."
    if status == 404:
        return False, "Adres veya model bulunamadı (HTTP 404). Temel URL'yi kontrol edin."
    if status == 429:
        return False, "İstek sınırına takıldı (HTTP 429)."
    if status >= 500:
        return False, f"Sağlayıcı hata verdi (HTTP {status})."
    return False, f"Beklenmeyen yanıt (HTTP {status})."


def _headers(conn: ConnectionConfig, kind: Kind) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "odoo-ai-gateway/0.1"}
    key = conn.api_key.get_secret_value() if conn.api_key else ""
    if kind == "datalab":
        headers["X-Api-Key"] = key
    else:
        if key:
            headers["Authorization"] = f"Bearer {key}"
        headers.update(conn.extra_headers())
    return headers


async def run_test(
    target: TestTarget, *, transport: httpx.AsyncBaseTransport | None = None
) -> TestResult:
    started = time.monotonic()
    conn = target.connection
    key = conn.api_key.get_secret_value() if conn.api_key else ""
    base = (conn.base_url or BUILTIN_BASE_URLS.get(conn.kind, "")).rstrip("/")
    if conn.key_unavailable:
        return _result(False, None, started, "Anahtar çözülemedi (ana anahtar yok).")
    if not base:
        return _result(False, None, started, "Temel URL tanımlı değil.")
    if target.kind == "datalab" and not key:
        return _result(False, None, started, "API anahtarı tanımlı değil.")

    # A candidate key typed into the form is not yet known to the process-wide
    # scrubber; cover it for the lifetime of this test.
    owner = object()
    register_secrets(owner, {key} if key else set())
    try:
        try:
            async with asyncio.timeout(target.timeout + 2):
                async with httpx.AsyncClient(
                    base_url=base + "/",
                    timeout=httpx.Timeout(
                        target.timeout, connect=min(target.timeout, MAX_CONNECT_TIMEOUT)
                    ),
                    headers=_headers(conn, target.kind),
                    follow_redirects=False,
                    transport=transport,
                ) as client:
                    return await _probe(client, target, started)
        except (httpx.TimeoutException, TimeoutError):
            return _result(False, None, started, "Zaman aşımı: sağlayıcı yanıt vermedi.")
        except httpx.ConnectError:
            return _result(False, None, started, "Bağlantı kurulamadı: adrese ulaşılamıyor.")
        except httpx.InvalidURL:
            return _result(False, None, started, "Temel URL geçersiz.")
        except httpx.HTTPError:
            return _result(False, None, started, "Ağ hatası: istek tamamlanamadı.")
        except Exception:  # noqa: BLE001 - never surface exception text
            return _result(False, None, started, "Sınama sırasında beklenmeyen bir hata oluştu.")
    finally:
        unregister_secrets(owner)


async def _probe(client: httpx.AsyncClient, target: TestTarget, started: float) -> TestResult:
    kind = target.kind
    if kind == "chat":
        response = await client.post(
            "chat/completions",
            json={
                "model": target.model or "",
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
            },
        )
    elif kind == "embeddings":
        payload: dict[str, object] = {"model": target.model or "", "input": ["ping"]}
        if target.dimensions:
            payload["dimensions"] = target.dimensions
        response = await client.post("embeddings", json=payload)
    elif kind == "datalab":
        response = await client.get(_DATALAB_PROBE)
    else:
        response = await client.get("models")

    ok, message = _status_message(kind, response.status_code)
    if ok and kind == "embeddings" and target.dimensions:
        returned = _vector_length(response)
        if returned is None:
            ok, message = False, "Yanıt beklenen gömme biçiminde değil."
        elif returned != target.dimensions:
            ok = False
            message = (
                f"Boyut uyuşmuyor: yapılandırılan {target.dimensions}, "
                f"sağlayıcının döndürdüğü {returned}."
            )
    return _result(ok, response.status_code, started, message)


def _vector_length(response: httpx.Response) -> int | None:
    try:
        vector = response.json()["data"][0]["embedding"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return len(vector) if isinstance(vector, list) else None
