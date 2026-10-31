import json

import httpx
import pytest

from app.provider import OpenAICompatibleClient


@pytest.mark.asyncio
async def test_openrouter_embedding_request_includes_dimensions():
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": "qwen/qwen3-embedding-8b",
                "data": [{"index": 0, "embedding": [0.01] * 1536}],
                "usage": {"prompt_tokens": 2, "total_tokens": 2},
            },
        )

    client = OpenAICompatibleClient(
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="test-key",
        model="qwen/qwen3-embedding-8b",
        timeout=30,
        connect_timeout=5,
        dimensions=1536,
    )
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1/",
        transport=httpx.MockTransport(handler),
    )

    vectors = await client.embeddings(["Merhaba dünya"])
    await client.close()

    assert captured["url"] == "https://openrouter.ai/api/v1/embeddings"
    assert captured["headers"]["authorization"] == "Bearer test-key"
    assert captured["body"] == {
        "model": "qwen/qwen3-embedding-8b",
        "input": ["Merhaba dünya"],
        "encoding_format": "float",
        "dimensions": 1536,
    }
    assert len(vectors[0]) == 1536


@pytest.mark.asyncio
async def test_openrouter_transcription_uses_audio_endpoint():
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = request.content
        return httpx.Response(200, json={"text": "Merhaba dünya"})

    client = OpenAICompatibleClient(
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="test-key",
        model="microsoft/mai-transcribe-2",
        timeout=30,
        connect_timeout=5,
    )
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1/",
        transport=httpx.MockTransport(handler),
    )

    text = await client.transcribe(
        b"fake-mp3-data",
        mimetype="audio/mp3",
        language="tr",
    )
    await client.close()

    assert captured["url"] == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert b'microsoft/mai-transcribe-2' in captured["body"]
    assert b'audio.mp3' in captured["body"]
    assert b'audio/mpeg' in captured["body"]
    assert text == "Merhaba dünya"
