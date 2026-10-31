from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_app():
    settings = Settings(
        deepseek_api_key="test-key",
        deepseek_api_key_file=None,
        odoo_webhook_base_url="http://odoo.test",
    )
    return create_app(settings)


def test_healthz():
    app = make_app()
    with TestClient(app) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["deepseek_configured"] is True


def test_sync_completion_jsonrpc():
    app = make_app()

    async def fake_completion(payload, *, timeout):
        return {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "Merhaba"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 4},
        }

    with TestClient(app) as client:
        app.state.service.chat.chat_completion = fake_completion
        response = client.post(
            "/api/odoo_ai/1/get_completions_sync",
            json={
                "jsonrpc": "2.0",
                "method": "call",
                "id": "rpc-1",
                "params": {
                    "messages": [
                        {"role": "user", "content": [{"type": "text", "text": "Merhaba"}]}
                    ],
                    "instructions": "Kısa cevap ver.",
                    "usage": "test",
                },
            },
        )
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "rpc-1"
    assert body["result"]["result"]["role"] == "assistant"
    assert body["result"]["result"]["content"] == [{"type": "text", "text": "Merhaba"}]


def test_unknown_jsonrpc_method_returns_error():
    app = make_app()
    with TestClient(app) as client:
        response = client.post(
            "/api/odoo_ai/1/get_completions_sync",
            json={"jsonrpc": "2.0", "method": "not_call", "id": "rpc-2", "params": {}},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["error"]["data"]["name"] == "BadRequest"


def test_async_requires_secret():
    app = make_app()
    with TestClient(app) as client:
        response = client.post(
            "/api/odoo_ai/1/get_completions",
            json={
                "jsonrpc": "2.0",
                "method": "call",
                "id": "rpc-3",
                "params": {"messages": [], "request_uuid": "u"},
            },
        )
    assert response.status_code == 200
    assert response.json()["error"]["data"]["name"] == "BadRequest"
