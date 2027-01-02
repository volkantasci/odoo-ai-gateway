"""Characterization tests: environment-only configuration behaviour.

These pin what the gateway does when no store exists, so the configuration
refactor (resolver + frozen runtime config) can be proven behaviour-preserving.
"""

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.datalab import DatalabClient
from app.main import create_app
from app.ocr import OCRService
from app.protocol import build_completion_request, callback_url

OR_URL = "https://openrouter.ai/api/v1"
OR_HEADERS = {"HTTP-Referer": "https://myodoo.voslo.co", "X-OpenRouter-Title": "Voslo Odoo AI"}


def make_settings(profile: str, tmp_path) -> Settings:
    key_file = tmp_path / "or.key"
    key_file.write_text("k-or\n", encoding="utf-8")
    if profile == "example":
        return Settings(
            _env_file=None,
            provider="deepseek",
            api_key="k-text",
            api_key_file=None,
            base_url="https://api.deepseek.com/v1",
            text_model="deepseek-chat",
            text_reasoning_model="deepseek-reasoner",
            embeddings_enabled=True,
            embeddings_provider="openrouter",
            embeddings_base_url=OR_URL,
            embeddings_api_key=None,
            embeddings_api_key_file=str(key_file),
            embeddings_model="qwen/qwen3-embedding-8b",
            embeddings_dimensions=1536,
            embeddings_allow_truncate=False,
            transcription_enabled=True,
            transcription_provider="openrouter",
            transcription_base_url=OR_URL,
            transcription_api_key_file=str(key_file),
            transcription_model="microsoft/mai-transcribe-2",
            openrouter_referer="https://myodoo.voslo.co",
            openrouter_title="Voslo Odoo AI",
            allow_inline_images=True,
            ocr_enabled=True,
            datalab_api_key="k-dl",
            datalab_api_key_file=None,
            datalab_base_url="https://www.datalab.to",
            datalab_ocr_mode="balanced",
            datalab_timeout_seconds=180,
            invoice_extraction_max_tokens=12000,
            ocr_webhook_enabled=True,
            ocr_webhook_timeout_seconds=10,
            odoo_webhook_base_url="http://myodoo-web:8069",
            odoo_webhook_path="/ai/completion_result_ready",
            log_level="INFO",
            image_generation_enabled=False,
        )
    if profile == "inherit":
        return Settings(
            _env_file=None,
            provider="openrouter",
            api_key="k-or",
            api_key_file=None,
            embeddings_enabled=True,
            embeddings_provider=None,
            openrouter_referer="https://r.test",
            openrouter_title="T",
            datalab_api_key="k-dl",
            datalab_api_key_file=None,
        )
    return Settings(
        _env_file=None,
        api_key="k-text",
        api_key_file=None,
        image_generation_enabled=True,
        image_provider="openrouter",
        image_api_key="k-img",
        openrouter_referer="https://r.test",
        datalab_api_key="k-dl",
        datalab_api_key_file=None,
    )


def _client_attrs(client):
    return {
        "provider": client.provider,
        "base_url": client.base_url,
        "api_key": client.api_key,
        "model": client.model,
        "timeout": client.timeout,
        "connect_timeout": client.connect_timeout,
        "extra_headers": client.extra_headers,
        "dimensions": client.dimensions,
        "input_type": client.input_type,
    }


EXPECTED = {
    "example": {
        "chat": ("deepseek", "https://api.deepseek.com/v1", "k-text"),
        "chat_headers": {
            "Authorization": "Bearer k-text",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        "embeddings": {
            "provider": "openrouter",
            "base_url": OR_URL,
            "api_key": "k-or",
            "model": "qwen/qwen3-embedding-8b",
            "timeout": 180.0,
            "connect_timeout": 10.0,
            "extra_headers": OR_HEADERS,
            "dimensions": 1536,
            "input_type": None,
        },
        "transcription": {
            "provider": "openrouter",
            "base_url": OR_URL,
            "api_key": "k-or",
            "model": "microsoft/mai-transcribe-2",
            "timeout": 180.0,
            "connect_timeout": 10.0,
            "extra_headers": OR_HEADERS,
            "dimensions": None,
            "input_type": None,
        },
        "image": None,
    },
    "inherit": {
        "chat": ("openrouter", OR_URL, "k-or"),
        "chat_headers": {
            "Authorization": "Bearer k-or",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "HTTP-Referer": "https://r.test",
            "X-OpenRouter-Title": "T",
        },
        "embeddings": {
            "provider": "openrouter",
            "base_url": OR_URL,
            "api_key": "k-or",
            "model": "qwen/qwen3-embedding-8b",
            "timeout": 180.0,
            "connect_timeout": 10.0,
            "extra_headers": {"HTTP-Referer": "https://r.test", "X-OpenRouter-Title": "T"},
            "dimensions": 1536,
            "input_type": None,
        },
        "transcription": None,
        "image": None,
    },
    "image": {
        "chat": ("openrouter", OR_URL, "k-text"),
        "chat_headers": {
            "Authorization": "Bearer k-text",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "HTTP-Referer": "https://r.test",
        },
        "embeddings": None,
        "transcription": None,
        "image": {
            "provider": "openrouter",
            "base_url": "https://api.openai.com/v1",
            "api_key": "k-img",
            "model": "gpt-image-1",
            "timeout": 180.0,
            "connect_timeout": 10.0,
            "extra_headers": {},
            "dimensions": None,
            "input_type": None,
        },
    },
}


@pytest.mark.parametrize("profile", ["example", "inherit", "image"])
def test_bundle_clients_match_settings(profile, tmp_path):
    settings = make_settings(profile, tmp_path)
    expected = EXPECTED[profile]
    with TestClient(create_app(settings)) as c:
        svc = c.app.state.service
        assert (svc.chat.provider, svc.chat.base_url, svc.chat.api_key) == expected["chat"]
        assert svc.chat._headers() == expected["chat_headers"]
        for name, client in (
            ("embeddings", svc.embeddings_client),
            ("transcription", svc.transcription_client),
            ("image", svc.image_client),
        ):
            if expected[name] is None:
                assert client is None, name
            else:
                assert _client_attrs(client) == expected[name], name
        assert svc.ocr.datalab.api_key == "k-dl"
        assert svc.ocr.datalab.base_url == "https://www.datalab.to"


def _params(**extra):
    return {
        "instructions": "Sistem",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Merhaba"}]}],
        **extra,
    }


def test_completion_payload_parity():
    settings = Settings(
        _env_file=None,
        api_key="k",
        api_key_file=None,
        temperature=0.2,
        max_tokens=4096,
    )
    tool = {"name": "t", "instructions": "x", "schema": {"type": "object", "properties": {}}}

    payload, timeout = build_completion_request(_params(), settings)
    assert payload["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert payload["stream"] is False
    assert payload["temperature"] == 0.2
    assert payload["max_tokens"] == 4096
    assert "response_format" not in payload and "tools" not in payload
    assert timeout == 180.0

    payload, _ = build_completion_request(_params(boost_reasoning=True), settings)
    assert payload["model"] == "deepseek/deepseek-v4.1-flash-1214"

    payload, _ = build_completion_request(_params(boost_reasoning=True, tools=[tool]), settings)
    assert payload["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert payload["tool_choice"] == "auto"
    assert payload["tools"][0]["function"]["name"] == "t"

    payload, _ = build_completion_request(_params(schema={"type": "object"}), settings)
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["messages"][1]["role"] == "system"

    _, timeout = build_completion_request(_params(timeout="5"), settings)
    assert timeout == 5.0
    _, timeout = build_completion_request(_params(timeout=999), settings)
    assert timeout == 180.0


def test_callback_url_parity():
    with_base = Settings(
        _env_file=None, api_key="k", api_key_file=None,
        odoo_webhook_base_url="http://myodoo-web:8069/",
    )
    assert (
        callback_url({"webhook_url": "http://x/y"}, with_base)
        == "http://myodoo-web:8069/ai/completion_result_ready"
    )
    without = Settings(_env_file=None, api_key="k", api_key_file=None)
    assert callback_url({"webhook_url": "http://x/y"}, without) == "http://x/y"


def test_healthz_parity(tmp_path):
    settings = make_settings("example", tmp_path)
    with TestClient(create_app(settings)) as c:
        body = c.get("/healthz").json()
    assert body == {
        "status": "ok",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "api_key_configured": True,
        "embeddings_enabled": True,
        "embeddings_provider": "openrouter",
        "embeddings_model": "qwen/qwen3-embedding-8b",
        "embeddings_dimensions": 1536,
        "transcription_enabled": True,
        "transcription_provider": "openrouter",
        "transcription_model": "microsoft/mai-transcribe-2",
        "allow_inline_images": True,
        "ocr_enabled": True,
        "datalab_configured": True,
        "datalab_ocr_mode": "balanced",
        "image_generation_enabled": False,
    }


class RecordingChat:
    def __init__(self):
        self.calls = []

    async def chat_completion(self, payload, *, timeout):
        self.calls.append((payload, timeout))
        return {"choices": [{"message": {"content": "{}"}}]}


async def test_ocr_extraction_and_datalab_parity():
    settings = Settings(
        _env_file=None,
        api_key="k",
        api_key_file=None,
        datalab_api_key="k-dl",
        datalab_api_key_file=None,
    )
    chat = RecordingChat()
    service = OCRService(settings, chat)
    await service._extract_invoice("metin")
    payload, timeout = chat.calls[0]
    assert payload["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert payload["max_tokens"] == 12000
    assert timeout == 180.0

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "request_check_url": "https://www.datalab.to/api/v1/convert/abc",
                },
            )
        return httpx.Response(200, json={"status": "complete", "markdown": "metin"})

    datalab = service.datalab
    await datalab._client.aclose()
    datalab._client = httpx.AsyncClient(
        base_url="https://www.datalab.to/", transport=httpx.MockTransport(handler)
    )
    result = await datalab.convert(b"%PDF", filename="d.pdf", mimetype="application/pdf")
    assert result["text"] == "metin"
    assert b'name="mode"\r\n\r\nbalanced' in seen[0].content
    assert seen[0].headers["X-Api-Key"] == "k-dl"
    assert isinstance(datalab, DatalabClient)
    await service.close()
