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
