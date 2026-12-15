"""Translate the shared conversation and SSE events for Anthropic Messages."""

import json

from corps_core import LlmToolCall
from _runtime.llm_types import LlmErrorKind, LlmInvocationError, ProviderResponse
from _runtime.http_helpers import request_id


def anthropic_request(model, messages, tools, stream):
    body = {"model": model, "max_tokens": 4096, "messages": [], "stream": stream}
    system = []
    conversation = body["messages"]
    for message in messages:
        if message.role == "system":
            system.append(message.content)
            continue
        role = "assistant" if message.role == "assistant" else "user"
        if message.role == "tool":
            parts = [{"type": "tool_result", "tool_use_id": message.tool_call_id, "content": message.content}]
        else:
            parts = [p if p["type"] == "text" else
                     {"type": "image", "source": {"type": "base64", "media_type": p["mimeType"], "data": p["data"]}}
                     for p in message.content_parts() if p["type"] != "text" or p["text"].strip()]
            parts.extend({"type": "tool_use", "id": call.id, "name": call.name, "input": json.loads(call.arguments)}
                         for call in message.tool_calls)
        if not parts:
            continue
        if conversation and conversation[-1]["role"] == role:
            conversation[-1]["content"].extend(parts)
        else:
            conversation.append({"role": role, "content": parts})
    if conversation and conversation[0]["role"] == "assistant":
        conversation.insert(0, {"role": "user", "content": [{"type": "text", "text": "Continue the recorded conversation."}]})
    if system:
        body["system"] = "\n\n".join(system)
    if tools:
        body["tools"] = [{"name": item["function"]["name"], "description": item["function"]["description"],
                         "input_schema": item["function"]["parameters"]} for item in tools]
    return body


def stop_reason(value):
    return {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length"}.get(value, "unknown")


def anthropic_response(response, model, streaming, on_delta, cancelled):
    if not streaming:
        payload = response.json()
        parts = payload.get("content", [])
        calls = tuple(LlmToolCall(block["id"], block["name"], json.dumps(block["input"]))
                      for block in parts if block.get("type") == "tool_use")
        text = "".join(part["text"] for part in parts if part.get("type") == "text")
        return ProviderResponse(text, "anthropic", payload.get("model", model), stop_reason(payload.get("stop_reason")),
                                payload.get("usage", {}), tool_calls=calls)

    text, tools, closed, usage = [], {}, set(), {}
    finish = "unknown"
    stopped = False
    for line in response.iter_lines():
        if cancelled and cancelled():
            raise LlmInvocationError("Turn cancelled", LlmErrorKind.CANCELLED)
        if not line.startswith(b"data: "):
            continue
        data = json.loads(line[6:])
        kind = data.get("type")
        if kind == "error":
            raise LlmInvocationError("Anthropic interrupted the stream", LlmErrorKind.TRANSIENT)
        if kind == "message_start":
            usage.update(data.get("message", {}).get("usage", {}))
        elif kind == "message_delta":
            finish = stop_reason(data.get("delta", {}).get("stop_reason"))
            usage.update(data.get("usage", {}))
        elif kind == "message_stop":
            stopped = True
            break
        elif kind == "content_block_start":
            block = data["content_block"]
            if block.get("type") == "tool_use":
                if len(tools) >= 16 or data["index"] in tools:
                    raise LlmInvocationError("Invalid Anthropic tool batch", LlmErrorKind.MALFORMED_RESPONSE)
                tools[data["index"]] = [block["id"], block["name"], "", block.get("input", {})]
        elif kind == "content_block_stop" and data["index"] in tools:
            closed.add(data["index"])
        elif kind == "content_block_delta":
            delta = data["delta"]
            part = delta.get("type")
            if part == "input_json_delta" and data["index"] in tools:
                if data["index"] in closed:
                    raise LlmInvocationError("Anthropic tool delta followed its close event", LlmErrorKind.MALFORMED_RESPONSE)
                tool = tools[data["index"]]
                tool[2] += delta["partial_json"]
                if len(tool[2]) > 32768:
                    raise LlmInvocationError("Anthropic tool call exceeds limits", LlmErrorKind.MALFORMED_RESPONSE)
            elif part == "text_delta":
                text.append(delta["text"])
                if on_delta:
                    on_delta("text", delta["text"])
            elif part == "thinking_delta" and on_delta:
                on_delta("thinking", delta["thinking"])
    calls = tuple(LlmToolCall(identity, name, chunks or json.dumps(initial))
                  for identity, name, chunks, initial in (tools[key] for key in sorted(tools)))
    return ProviderResponse("".join(text), "anthropic", model, finish if stopped and tools.keys() == closed else "unknown", usage, tool_calls=calls)


def text_response(session, timeout, api_key: str, model: str, prompt: str, system_prompt: str = "") -> ProviderResponse:
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    body = {
        "model": model,
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system_prompt.strip():
        body["system"] = system_prompt

    response = session.post(url, headers=headers, json=body, timeout=timeout)
    response.raise_for_status()
    payload = response.json()

    content = payload.get("content") or []
    text = str(content[0].get("text") or "") if content else ""
    usage = payload.get("usage") or {}
    return ProviderResponse(
        text=text,
        provider="anthropic",
        model=str(payload.get("model") or model),
        finish_reason=str(payload.get("stop_reason") or "unknown"),
        usage={key: value for key, value in usage.items() if isinstance(value, int)},
        request_id=request_id(response),
    )


def conversation_response(session, timeout, token, model, messages, tools, on_delta, cancelled):
    streaming = on_delta is not None or cancelled is not None
    body = anthropic_request(model, messages, tools, streaming)
    with session.post("https://api.anthropic.com/v1/messages", json=body, stream=streaming,
                      headers={"x-api-key": token, "anthropic-version": "2023-06-01"}, timeout=timeout) as response:
        response.raise_for_status()
        return anthropic_response(response, model, streaming, on_delta, cancelled)
