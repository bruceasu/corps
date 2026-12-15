"""Transport and response parsing for OpenAI-compatible model endpoints."""

from typing import Any, Dict

from _runtime.llm_types import LlmErrorKind, LlmInvocationError, ProviderResponse
from corps_core import LlmToolCall


def chat_completion(client, model, messages, **options):
    """Return an SDK response, stream, or awaitable according to the client."""
    return client.chat.completions.create(model=model, messages=messages, **options)


def responses_completion(client, model, instruction, history, tools, effort):
    parameters = {"model": model, "instructions": instruction, "input": history,
                  "store": False, "stream": False, "tools": tools}
    if effort:
        parameters["reasoning"] = {"effort": effort}
    return client.responses.create(**parameters)


def create_async_client(token, base):
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    return AsyncOpenAI(api_key=token, base_url=base, max_retries=0, timeout=120,
                       http_client=DefaultAsyncHttpxClient(follow_redirects=False))


def chat_messages(history, instruction, replay_reasoning):
    messages = [{"role": "system", "content": instruction}] if instruction else []
    reasoning = None
    for item in history:
        kind = item.get("type")
        if kind == "reasoning":
            reasoning = item.get("content")
            continue
        if kind == "function_call":
            if not messages or messages[-1].get("role") != "assistant":
                messages.append({"role": "assistant", "content": None})
            assistant = messages[-1]
            if reasoning and replay_reasoning:
                assistant["reasoning_content"] = reasoning
            reasoning = None
            assistant.setdefault("tool_calls", []).append({
                "id": item["call_id"], "type": "function",
                "function": {"name": item["name"], "arguments": item["arguments"]}})
        elif kind == "function_call_output":
            messages.append({"role": "tool", "tool_call_id": item["call_id"], "content": item["output"]})
        else:
            content = item["content"]
            if isinstance(content, list):
                content = [{"type": "image_url", "image_url": {"url": part["image_url"]}}
                           if part["type"] == "input_image" else {"type": "text", "text": part["text"]}
                           for part in content]
                if item["role"] == "assistant":
                    content = "".join(part["text"] for part in content)
            entry = {"role": item["role"], "content": content}
            if item["role"] == "assistant" and reasoning and replay_reasoning:
                entry["reasoning_content"] = reasoning
            reasoning = None
            messages.append(entry)
    return messages


def chat_usage(usage: Any) -> Dict[str, int]:
    if usage is None:
        return {}
    def field(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    values: Dict[str, int] = {}
    for source, target in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"), ("total_tokens", "total_tokens")):
        value = field(usage, source)
        if type(value) is int and value >= 0:
            values[target] = value
    details = field(usage, "prompt_tokens_details")
    cached = field(details, "cached_tokens")
    if cached is None:
        cached = field(usage, "prompt_cache_hit_tokens")
    if cached is None:
        cached = field(usage, "cached_tokens")
    for target, value in (("cache_read_input_tokens", cached), ("cache_creation_input_tokens", field(details, "cache_write_tokens")),
                          ("reasoning_tokens", field(field(usage, "completion_tokens_details"), "reasoning_tokens"))):
        if type(value) is int and value >= 0:
            values[target] = value
    if "input_tokens" in values:
        values["input_tokens"] = max(0, values["input_tokens"] - values.get("cache_read_input_tokens", 0) - values.get("cache_creation_input_tokens", 0))
    return values


def read_chat_stream(stream, provider, model, on_delta, cancelled, on_stream_info=None):
    text = []
    calls = {}
    usage = {}
    finish = "unknown"
    text_size = 0
    reasoning_parts = []
    reasoning_size = 0
    response_id = None
    response_model = None
    try:
        for chunk in stream:
            if cancelled and cancelled():
                raise LlmInvocationError("Turn cancelled", LlmErrorKind.CANCELLED)
            choice = chunk.choices[0] if chunk.choices else None
            reported = chat_usage(getattr(chunk, "usage", None) or getattr(choice, "usage", None))
            info = {}
            if reported:
                usage.update(reported)
                info["usage"] = usage
            if response_id is None and getattr(chunk, "id", None):
                response_id = info["responseId"] = chunk.id
            if response_model is None and getattr(chunk, "model", None) and chunk.model != model:
                response_model = info["responseModel"] = chunk.model
            if choice is not None and choice.finish_reason:
                finish = info["rawStopReason"] = choice.finish_reason
            if info and on_stream_info:
                on_stream_info(**info)
            if choice is None:
                continue
            delta = choice.delta
            if delta.content:
                text_size += len(delta.content)
                if text_size > 2 * 1024 * 1024:
                    raise LlmInvocationError("Streamed model text exceeds limits", LlmErrorKind.MALFORMED_RESPONSE)
                text.append(delta.content)
                if on_delta:
                    on_delta("text", delta.content)
            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                if provider == "deepseek":
                    reasoning_size += len(reasoning)
                    if reasoning_size > 2 * 1024 * 1024:
                        raise LlmInvocationError("Streamed reasoning exceeds limits", LlmErrorKind.MALFORMED_RESPONSE)
                    reasoning_parts.append(reasoning)
                if on_delta:
                    on_delta("thinking", reasoning)
            for part in delta.tool_calls or ():
                if type(part.index) is not int or not 0 <= part.index < 16:
                    raise LlmInvocationError("Invalid streamed tool index", LlmErrorKind.MALFORMED_RESPONSE)
                call = calls.setdefault(part.index, ["", "", ""])
                if part.id:
                    call[0] += part.id
                if part.function:
                    call[1] += part.function.name or ""
                    call[2] += part.function.arguments or ""
                if len(call[0]) > 256 or len(call[1]) > 256 or len(call[2]) > 32768:
                    raise LlmInvocationError("Streamed tool call exceeds limits", LlmErrorKind.MALFORMED_RESPONSE)
        if cancelled and cancelled():
            raise LlmInvocationError("Turn cancelled", LlmErrorKind.CANCELLED)
        return ProviderResponse("".join(text), provider, model, finish, usage,
                                tool_calls=tuple(LlmToolCall(*calls[index]) for index in sorted(calls)),
                                reasoning="".join(reasoning_parts) if reasoning_parts else None)
    finally:
        stream.close()
