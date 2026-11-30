"""Build the public events for one assistant response. Stream buffers live only for this turn."""

import json
from time import time_ns

from _runtime.llm_runtime import LlmErrorKind, LlmInvocationError
from _runtime.model_catalog import rpc_model


def event_usage(reported, rates):
    counters = {k: reported.get(field, 0) for k, field in (
        ("input", "input_tokens"), ("output", "output_tokens"),
        ("cacheRead", "cache_read_input_tokens"), ("cacheWrite", "cache_creation_input_tokens"))}
    result = {**counters, "totalTokens": reported.get("total_tokens", sum(counters.values()))}
    if "reasoning_tokens" in reported:
        result["reasoning"] = reported["reasoning_tokens"]
    if rates is not None:
        input_total = counters["input"] + counters["cacheRead"] + counters["cacheWrite"]
        rate = max((t for t in rates.get("tiers", ()) if input_total > t["inputTokensAbove"]),
                   key=lambda t: t["inputTokensAbove"], default=rates)
        cost = {k: rate[k] / 1_000_000 * n for k, n in counters.items()}
        creation = reported.get("cache_creation")
        long_write = creation.get("ephemeral_1h_input_tokens") if isinstance(creation, dict) else None
        if type(long_write) is int and 0 < long_write <= counters["cacheWrite"]:
            result["cacheWrite1h"] = long_write
            cost["cacheWrite"] = (rate["cacheWrite"] * (counters["cacheWrite"] - long_write) + rate["input"] * 2 * long_write) / 1_000_000
        result["cost"] = {**cost, "total": sum(cost.values())}
    return result


class AssistantEvents:
    def __init__(self, provider, model, level, emit):
        declaration = rpc_model(provider, model)
        self.emit = emit
        self.level = level
        self.rates = declaration.get("cost")
        self.message = {"role": "assistant", "provider": provider, "model": model, "content": [],
                        "timestamp": time_ns() // 1_000_000, "stopReason": "pending", "usage": event_usage({}, self.rates)}
        if "api" in declaration:
            self.message["api"] = declaration["api"]
        self.parts = {}
        self.stream_size = 0
        self.emit({"type": "message_start", "message": self.message.copy()})

    def metadata(self, *, usage=None, **fields):
        if usage:
            self.message["usage"] = event_usage(usage, self.rates)
            if self.message.get("api") == "openai-completions":
                normalized = self.message["usage"]
                normalized.setdefault("reasoning", 0)
                if "input_tokens" in usage and "output_tokens" in usage:
                    normalized["totalTokens"] = sum(normalized[k] for k in ("input", "output", "cacheRead", "cacheWrite"))
        self.message.update(fields)

    def update(self, kind, index, partial_content=None, **fields):
        update = {"type": kind, "contentIndex": index, **fields}
        event = {"type": "message_update", "usage": self.message["usage"], "assistantMessageEvent": update}
        if partial_content is not None:
            event["message"] = update["partial"] = {**self.message, "content": partial_content}
        self.emit(event)

    def delta(self, kind, text):
        self.stream_size += len(text)
        if self.stream_size > 4 * 1024 * 1024:
            raise LlmInvocationError("Streamed response exceeds limits", LlmErrorKind.MALFORMED_RESPONSE)
        if kind not in self.parts:
            self.parts[kind] = (len(self.parts), [])
            self.update(kind + "_start", self.parts[kind][0])
        index, fragments = self.parts[kind]
        fragments.append(text)
        self.update(kind + "_delta", index, delta=text)

    def finish(self, reason, *, answer=None, calls=(), error=None):
        if answer and "text" not in self.parts and reason != "aborted":
            self.delta("text", answer)
        content = []
        for kind, (_, fragments) in self.parts.items():
            value = "".join(fragments)
            block = {"type": kind, kind: value}
            if kind == "thinking" and self.message.get("api") == "openai-completions":
                block["thinkingSignature"] = "reasoning_content"
            content.append(block)
        for call in calls:
            index = len(content)
            self.update("toolcall_start", index, [*content, {**call, "arguments": {}}], id=call["id"], toolName=call["name"])
            content.append(call)
            self.update("toolcall_delta", index, content.copy(), delta=json.dumps(call["arguments"], ensure_ascii=False, allow_nan=False))
        for index, block in enumerate(content):
            kind = block["type"]
            if kind == "toolCall":
                self.update("toolcall_end", index, content.copy(), toolCall=block)
            else:
                self.update(kind + "_end", index, content=block[kind])
        final = {**self.message, "content": content, "stopReason": reason, "thinkingLevel": self.level or "off"}
        if error:
            final["errorMessage"] = error
        return final

    @staticmethod
    def text(content):
        return "".join(block["text"] for block in content if block["type"] == "text")
