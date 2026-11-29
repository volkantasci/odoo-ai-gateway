from __future__ import annotations

import hashlib
import hmac as hmac_lib
import json
from typing import Any

from .config import Settings
from .resolve import as_runtime_config
from .runtime_config import RuntimeConfig
from .scrub import scrub


class GatewayError(Exception):
    """An error that can safely be returned to Odoo."""

    def __init__(
        self,
        message: str,
        *,
        name: str = "GatewayError",
        code: int = -32000,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.name = name
        self.code = code


class BadRequest(GatewayError):
    def __init__(self, message: str) -> None:
        super().__init__(message, name="BadRequest", code=-32602)


class UnsupportedFeature(GatewayError):
    def __init__(self, message: str) -> None:
        super().__init__(message, name="UnsupportedFeature", code=-32004)


class ProviderError(GatewayError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(scrub(message), name="ProviderError", code=-32001)
        self.status_code = status_code


def jsonrpc_success(result: Any, request_id: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "result": result, "id": request_id}


def jsonrpc_error(error: GatewayError, request_id: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "error": {
            "code": error.code,
            "message": error.message,
            "data": {"name": error.name, "message": error.message},
        },
        "id": request_id,
    }


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def parts_to_text(parts: Any) -> str:
    """Flatten Odoo message parts into text suitable for a text-only model."""
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return as_text(parts)
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            chunks.append(as_text(part))
            continue
        part_type = part.get("type")
        if part_type == "text":
            chunks.append(as_text(part.get("text")))
        elif part_type == "inline_data":
            mimetype = part.get("mimetype") or "application/octet-stream"
            chunks.append(f"[Ek dosya: {mimetype}]")
        elif part_type == "tool_result":
            chunks.append(parts_to_text(part.get("result")))
        elif part_type == "tool_call":
            chunks.append(
                f"[Araç çağrısı: {part.get('name', '')} {as_text(part.get('args'))}]"
            )
        else:
            chunks.append(as_text(part))
    return "\n".join(chunk for chunk in chunks if chunk)


def _tool_result_text(part: dict[str, Any]) -> str:
    text = parts_to_text(part.get("result"))
    if part.get("success") is False:
        return json.dumps({"success": False, "error": text}, ensure_ascii=False)
    return text


def _openai_tool_call(part: dict[str, Any]) -> dict[str, Any]:
    args = part.get("args")
    if isinstance(args, str):
        arguments = args
    else:
        arguments = json.dumps(args if args is not None else {}, ensure_ascii=False)
    return {
        "id": str(part.get("call_id") or part.get("id") or ""),
        "type": "function",
        "function": {
            "name": str(part.get("name") or ""),
            "arguments": arguments,
        },
    }


def _inline_image_part(part: dict[str, Any]) -> dict[str, Any] | None:
    mimetype = str(part.get("mimetype") or "application/octet-stream")
    if not mimetype.startswith("image/"):
        return None
    data = part.get("data")
    if not data:
        return None
    data_text = data if isinstance(data, str) else as_text(data)
    if data_text.startswith("data:"):
        url = data_text
    else:
        url = f"data:{mimetype};base64,{data_text}"
    return {"type": "image_url", "image_url": {"url": url}}


def odoo_messages_to_openai(
    messages: list[dict[str, Any]],
    *,
    allow_inline_images: bool = False,
) -> list[dict[str, Any]]:
    """Translate Odoo's provider-neutral message parts to OpenAI messages."""
    converted: list[dict[str, Any]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            raise BadRequest("messages içinde geçersiz bir kayıt var.")
        role = message.get("role")
        content = message.get("content")
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        if not isinstance(parts, list):
            raise BadRequest("Mesaj içeriği liste veya metin olmalıdır.")

        if role == "system":
            converted.append({"role": "system", "content": parts_to_text(parts)})
            continue

        if role == "assistant":
            text_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, dict):
                    text_parts.append(as_text(part))
                elif part.get("type") == "text":
                    text_parts.append(as_text(part.get("text")))
                elif part.get("type") == "tool_call":
                    tool_calls.append(_openai_tool_call(part))
                elif part.get("type") == "inline_data":
                    text_parts.append(
                        f"[Ek dosya: {part.get('mimetype') or 'application/octet-stream'}]"
                    )
            out: dict[str, Any] = {"role": "assistant"}
            text = "\n".join(chunk for chunk in text_parts if chunk)
            if text or not tool_calls:
                out["content"] = text
            if tool_calls:
                out["tool_calls"] = tool_calls
            converted.append(out)
            continue

        if role == "user":
            content_parts: list[dict[str, Any]] = []
            tool_results: list[dict[str, Any]] = []
            has_image = False
            for part in parts:
                if not isinstance(part, dict):
                    content_parts.append({"type": "text", "text": as_text(part)})
                elif part.get("type") == "tool_result":
                    tool_results.append(part)
                elif part.get("type") == "text":
                    content_parts.append(
                        {"type": "text", "text": as_text(part.get("text"))}
                    )
                elif part.get("type") == "inline_data":
                    image_part = (
                        _inline_image_part(part) if allow_inline_images else None
                    )
                    if image_part:
                        content_parts.append(image_part)
                        has_image = True
                    else:
                        mimetype = part.get("mimetype") or "application/octet-stream"
                        content_parts.append(
                            {"type": "text", "text": f"[Ek dosya: {mimetype}]"}
                        )
                else:
                    content_parts.append({"type": "text", "text": as_text(part)})
            # OpenAI requires tool messages directly after the assistant that
            # requested the tools.  Odoo stores them in the following user turn.
            for result in tool_results:
                converted.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(
                            result.get("tool_call_id") or result.get("tool_name") or ""
                        ),
                        "content": _tool_result_text(result),
                    }
                )
            if has_image:
                if content_parts:
                    converted.append({"role": "user", "content": content_parts})
            else:
                text = "\n".join(
                    part["text"]
                    for part in content_parts
                    if part.get("type") == "text" and part.get("text")
                )
                if text:
                    converted.append({"role": "user", "content": text})
            continue

        if role == "tool":
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": str(message.get("tool_call_id") or ""),
                    "content": parts_to_text(parts),
                }
            )
            continue

        raise BadRequest(f"Desteklenmeyen mesaj rolü: {role!r}")
    return converted


def odoo_tools_to_openai(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            raise BadRequest("Araç tanımı geçersiz.")
        name = tool.get("name")
        if not name:
            raise BadRequest("Araç adı boş olamaz.")
        schema = tool.get("schema")
        if not isinstance(schema, dict) or not schema:
            schema = {"type": "object", "properties": {}}
        result.append(
            {
                "type": "function",
                "function": {
                    "name": str(name),
                    "description": str(tool.get("instructions") or ""),
                    "parameters": schema,
                },
            }
        )
    return result


def build_completion_request(
    params: dict[str, Any],
    config: RuntimeConfig | Settings,
) -> tuple[dict[str, Any], float]:
    """Build a DeepSeek/OpenAI-compatible chat completion request."""
    config = as_runtime_config(config)
    if params.get("image_generation"):
        raise UnsupportedFeature(
            "Seçili metin modeli görsel üretemiyor. "
            "Görsel üretimi için IMAGE_GENERATION_ENABLED ve OpenAI uyumlu "
            "bir görsel sağlayıcısı yapılandırın."
        )

    instructions = params.get("instructions") or ""
    schema = params.get("schema")
    tools = odoo_tools_to_openai(params.get("tools"))

    messages: list[dict[str, Any]] = []
    if instructions:
        messages.append({"role": "system", "content": str(instructions)})
    if schema:
        messages.append(
            {
                "role": "system",
                "content": (
                    "Yalnızca geçerli bir JSON nesnesi döndür. JSON şeması:\n"
                    + json.dumps(schema, ensure_ascii=False)
                ),
            }
        )
    messages.extend(
        odoo_messages_to_openai(
            params.get("messages") or [],
            allow_inline_images=config.globals.allow_inline_images,
        )
    )

    model = config.routes["chat"].model
    reasoning = config.routes.get("chat.reasoning")
    if (
        params.get("boost_reasoning")
        and reasoning is not None
        and reasoning.enabled
        and reasoning.model
        and not tools
    ):
        model = reasoning.model
    chat_params = config.chat_params()
    request_timeout = config.globals.request_timeout_seconds

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "temperature": chat_params.temperature,
        "max_tokens": chat_params.max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    elif schema:
        # DeepSeek supports OpenAI-compatible JSON mode but not every provider
        # supports json_schema; the schema is also included in the system prompt.
        payload["response_format"] = {"type": "json_object"}

    timeout = params.get("timeout") or request_timeout
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = request_timeout
    timeout = max(1.0, min(timeout, request_timeout))
    return payload, timeout


def _content_from_openai(message: dict[str, Any]) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    raw_content = message.get("content")
    if isinstance(raw_content, str) and raw_content:
        content.append({"type": "text", "text": raw_content})
    elif isinstance(raw_content, list):
        for part in raw_content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and part.get("text"):
                content.append({"type": "text", "text": str(part["text"])})
            elif part.get("type") == "image_url":
                content.append(
                    {
                        "type": "text",
                        "text": (
                            "[Model bir görsel döndürdü; gateway görsel "
                            "aktarımını desteklemiyor.]"
                        ),
                    }
                )

    for tool_call in message.get("tool_calls") or []:
        function = tool_call.get("function") or {}
        raw_args = function.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except json.JSONDecodeError:
            args = {"_raw_arguments": raw_args}
        content.append(
            {
                "type": "tool_call",
                "name": str(function.get("name") or ""),
                "args": args,
                "call_id": str(tool_call.get("id") or ""),
            }
        )

    if not content:
        content.append({"type": "text", "text": ""})
    return content


def openai_response_to_odoo(
    response: dict[str, Any],
    *,
    model: str,
    provider: str = "openai-compatible",
) -> dict[str, Any]:
    choices = response.get("choices") or []
    if not choices:
        raise ProviderError("Sağlayıcı boş bir yanıt döndürdü.")
    choice = choices[0] or {}
    message = choice.get("message") or {}
    return {
        "role": "assistant",
        "content": _content_from_openai(message),
        "provider_metadata": {
            "gateway": "odoo-ai-gateway",
            "provider": provider,
            "model": model,
            "finish_reason": choice.get("finish_reason"),
            "usage": response.get("usage") or {},
        },
    }


def callback_signature(
    secret: str,
    request_uuid: str,
    llm_result: Any,
    llm_error: Any,
) -> str:
    """Reproduce Odoo's ``odoo.tools.hmac`` representation exactly."""
    message = repr(("odoo_ai-webhook", (request_uuid, llm_result, llm_error)))
    return hmac_lib.new(
        secret.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def callback_url(params: dict[str, Any], config: RuntimeConfig | Settings) -> str | None:
    globals_ = as_runtime_config(config).globals
    if globals_.odoo_webhook_base_url:
        return (
            globals_.odoo_webhook_base_url.rstrip("/")
            + "/"
            + globals_.odoo_webhook_path.lstrip("/")
        )
    return params.get("webhook_url")
