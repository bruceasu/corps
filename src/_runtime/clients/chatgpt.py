"""Fixed-origin Responses transport for a ChatGPT OAuth access token."""

import json
import math
import time
import urllib.error
import urllib.request

from _runtime.http_helpers import NoRedirect


class ChatGPTHTTPError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status_code = status


MAX_INPUT = 240_000
MAX_OUTPUT = 32_000


def object_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("模型工具参数有重复字段。")
            result[key] = value
        return result
    def nonfinite(_value):
        raise ValueError("模型工具参数不能包含非有限数值。")
    def finite(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("工具参数数值超出有限范围。")
        return parsed
    value = json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite, parse_float=finite)
    if not isinstance(value, dict):
        raise ValueError("模型工具参数必须是对象。")
    return value


def response_events(response, check):
    """Bound the full stream deadline, including peers that drip partial lines."""
    buffer, data, wire, deadline = b"", [], 0, time.monotonic() + 120
    while True:
        check()
        if time.monotonic() >= deadline:
            raise ValueError("模型响应超过本次期限。")
        chunk = response.read1(8192)
        if not chunk:
            raise ValueError("模型响应未完整结束，没有执行其中的工具请求。")
        wire += len(chunk)
        if wire > 8 * 1024 * 1024:
            raise ValueError("模型响应超过上限。")
        buffer += chunk
        if len(buffer) > 262144:
            raise ValueError("模型事件行超过上限。")
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if not line:
                if data:
                    try:
                        event = object_json("\n".join(data))
                    except (ValueError, UnicodeError):
                        raise ValueError("模型事件格式无效。") from None
                    data = []
                    yield event
            elif line.startswith(b"data:"):
                data.append(line[5:].decode("utf-8").strip())
                if sum(map(len, data)) > 262144:
                    raise ValueError("模型事件超过上限。")


def oauth_text(token, model, instruction, history, check, on_completed=None, reasoning_effort="", images=None):
    """Public Responses text transport, not a second agent loop or native tools."""
    payload = {"model": model, "instructions": instruction, "input": [{"role": "user", "content": json.dumps(history, ensure_ascii=False)}],
               "store": False, "stream": True}
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    raw = json.dumps(payload, ensure_ascii=False).encode()
    if len(raw) > MAX_INPUT:
        raise ValueError("模型输入超过上限。")
    if images:
        payload["input"].append({"role": "user", "content": images})
        raw = json.dumps(payload, ensure_ascii=False).encode()
    request = urllib.request.Request("https://api.openai.com/v1/responses", raw,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "text/event-stream"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
            if response.status != 200 or "text/event-stream" not in response.headers.get("Content-Type", ""):
                raise ValueError("模型没有返回有效事件流。")
            for event in response_events(response, check):
                if event.get("type") in {"response.failed", "response.incomplete", "error"}:
                    raise ValueError("模型响应失败，没有执行其中的工具请求。")
                if event.get("type") == "response.completed":
                    actual = event.get("response", {})
                    output = actual.get("output", [])
                    if actual.get("status") != "completed" or not isinstance(output, list) or any(item.get("type") not in {"message", "reasoning"} for item in output):
                        raise ValueError("模型响应终态不受支持。")
                    text = "".join(part.get("text", "") for item in output if item.get("type") == "message" for part in item.get("content", []) if part.get("type") == "output_text")
                    if not text.strip() or len(text.encode()) > MAX_OUTPUT:
                        raise ValueError("模型没有返回有效的有限文本。")
                    if on_completed is not None:
                        on_completed(actual)
                    return text, actual.get("usage", {}), actual.get("id")
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        if status in {401, 403}:
            raise ChatGPTHTTPError(status, "ChatGPT 登录或组织许可被拒绝，请检查外部访问和套餐使用权限，再重新登录；未切换账户。") from None
        raise ValueError("模型请求被拒绝（HTTP " + str(status) + "）。请检查登录、组织许可、模型和额度；未切换账户。") from None
