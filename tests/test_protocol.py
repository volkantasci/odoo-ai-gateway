from app.config import Settings
from app.protocol import (
    build_completion_request,
    callback_signature,
    odoo_messages_to_openai,
    odoo_tools_to_openai,
    openai_response_to_odoo,
)


def settings() -> Settings:
    return Settings(api_key="test", api_key_file=None)


def test_odoo_user_message_to_openai():
    messages = [
        {
            "role": "user",
            "content": [{"type": "text", "text": "Merhaba"}],
        }
    ]
    assert odoo_messages_to_openai(messages) == [
        {"role": "user", "content": "Merhaba"}
    ]


def test_odoo_assistant_tool_call_to_openai():
    messages = [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Kontrol ediyorum."},
                {
                    "type": "tool_call",
                    "name": "ai_tool_search",
                    "args": {"model": "res.partner"},
                    "call_id": "call-1",
                },
            ],
            "provider_metadata": {},
        }
    ]
    result = odoo_messages_to_openai(messages)
    assert result[0]["role"] == "assistant"
    assert result[0]["content"] == "Kontrol ediyorum."
    assert result[0]["tool_calls"][0]["id"] == "call-1"
    assert result[0]["tool_calls"][0]["function"]["name"] == "ai_tool_search"
    assert result[0]["tool_calls"][0]["function"]["arguments"] == '{"model": "res.partner"}'


def test_odoo_tool_result_becomes_tool_message():
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_name": "ai_tool_search",
                    "tool_call_id": "call-1",
                    "result": [{"type": "text", "text": '{"count": 2}'}],
                    "success": True,
                },
                {"type": "text", "text": "Sonucu özetle."},
            ],
        }
    ]
    result = odoo_messages_to_openai(messages)
    assert result[0] == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": '{"count": 2}',
    }
    assert result[1] == {"role": "user", "content": "Sonucu özetle."}


def test_tool_schema_conversion():
    tools = [
        {
            "name": "ai_tool_search",
            "instructions": "Kayıt ara",
            "schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        }
    ]
    result = odoo_tools_to_openai(tools)
    assert result[0]["type"] == "function"
    assert result[0]["function"]["name"] == "ai_tool_search"
    assert result[0]["function"]["parameters"]["required"] == ["query"]


def test_build_request_adds_instructions_and_tools():
    params = {
        "instructions": "Sistem talimatı",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Merhaba"}]}],
        "tools": [
            {
                "name": "ai_tool_search",
                "instructions": "Ara",
                "schema": {"type": "object", "properties": {}},
            }
        ],
    }
    payload, timeout = build_completion_request(params, settings())
    assert payload["messages"][0] == {"role": "system", "content": "Sistem talimatı"}
    assert payload["tools"][0]["function"]["name"] == "ai_tool_search"
    assert payload["tool_choice"] == "auto"
    assert timeout == 180.0


def test_openai_text_response_to_odoo():
    response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "Merhaba dünya"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"total_tokens": 12},
    }
    result = openai_response_to_odoo(response, model="deepseek-chat")
    assert result["role"] == "assistant"
    assert result["content"] == [{"type": "text", "text": "Merhaba dünya"}]
    assert result["provider_metadata"]["model"] == "deepseek-chat"


def test_openai_tool_call_response_to_odoo():
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "ai_tool_search",
                                "arguments": '{"query": "acme"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    result = openai_response_to_odoo(response, model="deepseek-chat")
    assert result["content"] == [
        {
            "type": "tool_call",
            "name": "ai_tool_search",
            "args": {"query": "acme"},
            "call_id": "call-1",
        }
    ]


def test_callback_signature_is_deterministic():
    llm_result = {
        "result": {
            "role": "assistant",
            "content": [{"type": "text", "text": "OK"}],
            "provider_metadata": {},
        }
    }
    first = callback_signature("secret", "request-1", llm_result, False)
    second = callback_signature("secret", "request-1", llm_result, False)
    assert first == second
    assert len(first) == 64


def test_odoo_inline_image_to_openai_vision_content():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Bu faturayı oku."},
                {
                    "type": "inline_data",
                    "mimetype": "image/png",
                    "data": "YWJj",
                },
            ],
        }
    ]
    result = odoo_messages_to_openai(messages, allow_inline_images=True)
    assert result == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Bu faturayı oku."},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,YWJj"},
                },
            ],
        }
    ]


def test_odoo_inline_image_remains_text_when_disabled():
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "inline_data",
                    "mimetype": "image/png",
                    "data": "YWJj",
                }
            ],
        }
    ]
    result = odoo_messages_to_openai(messages, allow_inline_images=False)
    assert result == [{"role": "user", "content": "[Ek dosya: image/png]"}]
