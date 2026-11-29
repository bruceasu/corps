"""Translate the shared conversation to Google GenerateContent parts."""

import json
from uuid import uuid4

from _runtime.llm_runtime import LlmErrorKind, LlmInvocationError, LlmToolCall, ProviderResponse


def gemini_request(messages, tools):
    body = {"contents": []}
    system, declared_calls = [], {}
    contents = body["contents"]
    for message in messages:
        if message.role == "system":
            system.append(message.content)
            continue
        role = "model" if message.role == "assistant" else "user"
        if message.role == "tool":
            declared = declared_calls.get(message.tool_call_id)
            if declared is None:
                raise ValueError("Gemini tool result is missing its matching call")
            result = {"name": declared["name"], "response": {"result": message.content}}
            if "id" in declared:
                result["id"] = declared["id"]
            parts = [{"functionResponse": result}]
        else:
            parts = [{"text": message.content}] if message.content else []
            parts.extend({"inlineData": {"mimeType": image["mime"], "data": image["data"]}} for image in message.images)
            for call in message.tool_calls:
                part = call.provider_part or {"functionCall": {"name": call.name, "args": json.loads(call.arguments)}}
                declared_calls[call.id] = part["functionCall"]
                parts.append(part)
        if parts:
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
    if tools:
        body["tools"] = [{"functionDeclarations": [{"name": entry["function"]["name"],
            "description": entry["function"]["description"], "parametersJsonSchema": entry["function"]["parameters"]}
            for entry in tools]}]
    return body


def gemini_response(response, model, streaming, on_delta, cancelled):
    records = (json.loads(line[6:]) for line in response.iter_lines() if line.startswith(b"data: ")) if streaming else [response.json()]
    text, calls, usage = [], [], {}
    finish = "unknown"
    for record in records:
        if cancelled and cancelled():
            raise LlmInvocationError("Turn cancelled", LlmErrorKind.CANCELLED)
        metadata = record.get("usageMetadata", {})
        for key, target in (("promptTokenCount", "input_tokens"), ("candidatesTokenCount", "output_tokens"),
                            ("totalTokenCount", "total_tokens")):
            if type(metadata.get(key)) is int:
                usage[target] = metadata[key]
        candidates = record.get("candidates", [])
        if not candidates:
            continue
        candidate = candidates[0]
        if candidate.get("finishReason"):
            finish = candidate["finishReason"]
        for part in candidate.get("content", {}).get("parts", []):
            if "functionCall" in part:
                call = part["functionCall"]
                if len(calls) >= 16:
                    raise LlmInvocationError("Gemini tool batch exceeds limits", LlmErrorKind.MALFORMED_RESPONSE)
                calls.append(LlmToolCall(call.get("id") or "gemini-" + uuid4().hex, call["name"],
                                         json.dumps(call.get("args", {})), part))
            elif part.get("text"):
                kind = "thinking" if part.get("thought") else "text"
                if kind == "text":
                    text.append(part["text"])
                if on_delta:
                    on_delta(kind, part["text"])
    normalized = {"STOP": "tool_calls" if calls else "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter"}
    return ProviderResponse("".join(text), "gemini", model, normalized.get(finish, "unknown"), usage, tool_calls=tuple(calls))
