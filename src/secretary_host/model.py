"""Select a model client and convert its response for the embedded secretary."""

import asyncio
import json
import uuid

from _runtime.clients import openai_compatible
from _runtime.clients.openai_compatible import chat_messages
from _runtime.clients.chatgpt import ChatGPTHTTPError, oauth_text, object_json
from secretary_host.connections import ModelAuthRequired, ModelConnections, endpoint


class ModelSession:
    """Reuse the API connection within a run and bind it to one credential."""

    def __init__(self):
        self.client = None
        self.binding = None

    def api_client(self, token, base):
        binding = (token, base)
        if self.client is None:
            self.client = openai_compatible.create_async_client(token, base)
            self.binding = binding
        elif self.binding != binding:
            raise ModelAuthRequired("运行中的模型连接已变化，请重新安排。")
        return self.client

    async def close(self):
        if self.client is not None:
            await self.client.close()

    async def response(self, request):
        try:
            return {"type": "provider-result", **await request_model(request, self)}
        except (ModelAuthRequired, ChatGPTHTTPError) as error:
            return {"type": "provider-result", "authRequired": str(error)}
        except Exception as error:
            if request.get("config", {}).get("provider") in {"codex-app-server", "command"}:
                code = str(error).split(":", 1)[0]
                if code and code.isascii() and len(code) <= 64 and all(c.isupper() or c.isdigit() or c == "_" for c in code):
                    return {"type": "provider-result", "errorCode": code}
            if getattr(error, "status_code", None) in {401, 403}:
                return {"type": "provider-result", "authRequired": "模型凭据或权限被拒绝，请检查所选连接。"}
            return {"type": "provider-result", "failed": True}


async def model_response(request):
    session = ModelSession()
    try:
        return await session.response(request)
    finally:
        await session.close()


async def request_model(request, session):
    config = request["config"]
    if config.get("provider") in {"codex-app-server", "command"}:
        from _runtime.clients.text_process import text_model

        return await asyncio.to_thread(text_model, config, request["instruction"], request.get("images") or [])
    binding = config.get("connectionId")
    mode = config.get("authMode", "api-key")
    if binding:
        connection = ModelConnections(config["directory"]).access(binding, config["connectionVersion"], mode)
        token, base = connection["token"], connection["baseUrl"]
    else:
        if mode == "chatgpt":
            raise ModelAuthRequired("请先选择 Corps 保存的 ChatGPT 连接。")
        token, base = config.get("key"), endpoint(config.get("endpoint"))
    if not token:
        raise ModelAuthRequired("请明确配置模型连接。")
    model = config["model"]
    instruction, history, schemas = request["instruction"], request["history"], request["schemas"]
    images = request.get("images") or []
    effort = config.get("effort")

    if mode == "chatgpt":
        if request["purpose"] == "turn":
            instruction = (instruction + "\nThe model channel has no native tools. Return one JSON object: "
                '{"action":"tool","name":"declared tool","arguments":{}} or {"action":"finish","text":"final answer","completed":true}. '
                + "Tool schemas: " + json.dumps(schemas, ensure_ascii=False))
        wire = []
        text, usage, _ = await asyncio.to_thread(oauth_text, token, model, instruction, history,
                                                lambda: None, wire.append, effort or "", images)
        if request["purpose"] == "text":
            return {"output": [message(text)], "usage": usage}
        action = object_json(text)
        if action.get("action") == "tool" and set(action) == {"action", "name", "arguments"}:
            output = [call("call_" + uuid.uuid4().hex, action["name"], json.dumps(action["arguments"], ensure_ascii=False))]
        elif action.get("action") == "finish" and isinstance(action.get("text"), str) and type(action.get("completed")) is bool:
            output = [message(json.dumps(action, ensure_ascii=False))]
        else:
            raise ValueError("模型没有返回有效的完成结果或工具请求。")
        return {"output": output, "usage": usage, "wire": wire[0]}

    if images:
        history = [*history, {"role": "user", "content": images}]
    if request["purpose"] == "text":
        from _runtime.clients.codex import HOST_ACTION_INSTRUCTIONS
        instruction = HOST_ACTION_INSTRUCTIONS + "\n" + instruction
    client = session.api_client(token, base)
    if config.get("apiProtocol") == "chat-completions":
        return await chat_model(client, model, base, history, instruction, schemas, effort)
    response = await openai_compatible.responses_completion(client, model, instruction, history, tool_schemas(schemas), effort)
    if response.status != "completed":
        raise ValueError("模型响应整体未完成，没有执行其中的工具请求。")
    return {"output": [item.model_dump(exclude_none=True) for item in response.output],
            "usage": response.usage.model_dump() if response.usage else {}}


def message(text):
    return {"type": "message", "id": "msg_" + uuid.uuid4().hex, "role": "assistant",
            "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}


def call(identity, name, arguments):
    return {"type": "function_call", "id": "fc_" + uuid.uuid4().hex, "call_id": identity,
            "name": name, "arguments": arguments, "status": "completed"}


def tool_schemas(schemas):
    return [{"type": "function", "name": name, "description": "Use this tool within the current request.",
             "parameters": schema, "strict": False} for name, schema in schemas.items()]


async def chat_model(client, model, base, history, instruction, schemas, effort):
    from urllib.parse import urlsplit

    deepseek = urlsplit(base).hostname == "api.deepseek.com"
    parameters = {"model": model, "messages": chat_messages(history, instruction, deepseek), "stream": False}
    if schemas:
        parameters["tools"] = [{"type": "function", "function": {key: value for key, value in row.items() if key != "type"}}
                               for row in tool_schemas(schemas)]
    if effort:
        parameters["reasoning_effort"] = effort
        if deepseek:
            parameters["extra_body"] = {"thinking": {"type": "disabled" if effort == "none" else "enabled"}}
    result = await openai_compatible.chat_completion(client, **parameters)
    if len(result.choices) != 1:
        raise ValueError("模型响应没有一个完整结果。")
    choice = result.choices[0]
    reply = choice.message
    calls = reply.tool_calls or []
    if choice.finish_reason != ("tool_calls" if calls else "stop") or getattr(reply, "refusal", None):
        raise ValueError("模型响应整体未完成，没有执行其中的工具请求。")
    output = []
    if deepseek and getattr(reply, "reasoning_content", None):
        output.append({"type": "reasoning", "content": reply.reasoning_content})
    if reply.content:
        output.append(message(reply.content))
    output.extend(call(item.id, item.function.name, item.function.arguments) for item in calls)
    usage = result.usage
    return {"output": output,
            "usage": {"input_tokens": usage.prompt_tokens, "output_tokens": usage.completion_tokens} if usage else {}}


