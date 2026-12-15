"""Translate the shared conversation to Google GenerateContent parts."""

import json
from uuid import uuid4

from corps_core import LlmToolCall
from _runtime.llm_types import LlmErrorKind, LlmInvocationError, ProviderResponse
from _runtime.http_helpers import request_id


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
            parts = [{"text": p["text"]} if p["type"] == "text" else
                     {"inlineData": {"mimeType": p["mimeType"], "data": p["data"]}} for p in message.content_parts()]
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


def text_response(session, timeout, api_key: str, model: str, prompt: str, system_prompt: str = "") -> ProviderResponse:
    # Native Gemini API via requests
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    headers = {"Content-Type": "application/json"}

    body = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": prompt}]
            }
        ]
    }
    if system_prompt.strip():
        body["system_instruction"] = {
            "parts": [{"text": system_prompt}]
        }

    response = session.post(url, headers=headers, json=body, timeout=timeout)
    if response.status_code != 200:
        # Fallback for models that might not support system_instruction
        if "system_instruction" in response.text:
            new_prompt = f"System Instruction:\n{system_prompt}\n\nUser Prompt:\n{prompt}"
            body = {
                "contents": [{"role": "user", "parts": [{"text": new_prompt}]}]
            }
            response = session.post(url, headers=headers, json=body, timeout=timeout)

    response.raise_for_status()
    payload = response.json()

    candidates = payload.get("candidates") or []
    candidate = candidates[0] if candidates else {}
    content = candidate.get("content") or {}
    parts = content.get("parts") or []
    text = str(parts[0].get("text") or "") if parts else ""
    usage = payload.get("usageMetadata") or {}
    normalized_usage = {
        "input_tokens": value for key, value in usage.items()
        if key == "promptTokenCount" and isinstance(value, int)
    }
    normalized_usage.update({
        "output_tokens": value for key, value in usage.items()
        if key == "candidatesTokenCount" and isinstance(value, int)
    })
    normalized_usage.update({
        "total_tokens": value for key, value in usage.items()
        if key == "totalTokenCount" and isinstance(value, int)
    })
    return ProviderResponse(
        text=text,
        provider="gemini",
        model=model,
        finish_reason=str(candidate.get("finishReason") or "unknown"),
        usage=normalized_usage,
        request_id=request_id(response),
    )


def conversation_response(session, timeout, token, model, messages, tools, on_delta, cancelled):
    from urllib.parse import quote

    streaming = on_delta is not None or cancelled is not None
    method = "streamGenerateContent?alt=sse" if streaming else "generateContent"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='')}:{method}"
    body = gemini_request(messages, tools)
    with session.post(url, json=body, stream=streaming, headers={"x-goog-api-key": token}, timeout=timeout) as response:
        response.raise_for_status()
        return gemini_response(response, model, streaming, on_delta, cancelled)
