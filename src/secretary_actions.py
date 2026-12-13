"""Concrete operations for the secretary. Discovery never imports an extension or starts MCP."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import time

from _runtime.engine.model import WorkflowNode
from _runtime.engine.executor import AgentNodeExecutor
from _runtime.engine.parser import SkillParser
from _runtime.engine.workflow_engine import WorkflowEngine
from _runtime.execution_policy import ExecutionPolicyInput, evaluate_execution_policy
from _runtime.mcp_runtime import mcp_manager
from knowledge import MemoryService, get_default_knowledge_store, resolve_knowledge_dir
from resources import Resources, config_dir
from skills import builtin_skills_dir, load_skill_definition
from tools import apply_defaults, builtin_tools_dir, execute_tool_dispatch, external_command, load_tool_definition, missing_required_args


class InvalidRequest(ValueError):
    """A safe public explanation, with no forwarded exception text."""


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                      separators=(",", ":")).encode()).hexdigest()


def code_hash(directory):
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix.lower() in {".py", ".sh", ".ps1", ".cmd", ".yaml", ".yml", ".json", ".js"}:
            digest.update(str(path.relative_to(directory)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def candidates(agent):
    if hasattr(agent, "hosted_catalog"):
        return agent.hosted_catalog
    home = config_dir()
    if os.getenv("CORPS_CONFIG_DIR"):
        if not os.getenv("CORPS_TOOLS_DIR"):
            agent.tools_dir = home / "tools"
        if not os.getenv("CORPS_SKILLS_DIR"):
            agent.skills_dir = home / "skills"
    resources = Resources(load_extensions=False, load_context_files=False, config_home=home)
    agent.resources = resources
    rows = agent._build_capability_index()["candidates"]
    agent.extension_paths = {}
    for index, directory in enumerate(resources.layers):
        for path in sorted((directory / "extensions").glob("*.py")):
            key = str(index) + "/" + path.stem
            agent.extension_paths[key] = path.resolve()
            rows.append({"kind": "extension", "name": key, "summary": "Load this extension to list or invoke one of its tools or commands."})
    mcp_manager.initialize_from_env()
    for key in list(os.environ):
        if key.startswith("MCP_SERVER_"):
            os.environ.pop(key)
    mcp_manager.load_config(home)
    for key in mcp_manager.server_params:
        rows.append({"kind": "mcp", "name": key, "summary": "Connect to this configured MCP server to list or invoke one tool."})
    rows.extend({"kind": "prompt", "name": key, "summary": "Expand this prompt as untrusted reference text."} for key in resources.templates)
    rows.append({"kind": "memory", "name": "recall", "summary": "Search the separate local Corps memory for this explicit query."})
    agent.hosted_catalog = rows
    return rows


def definition(agent, kind, name):
    if not re.fullmatch(r"[\w.-]+", name) or name in {".", ".."}:
        raise InvalidRequest("无效的 Corps 工具或工作流名称。")
    builtin, personal, reader = ((builtin_tools_dir(), agent.tools_dir, load_tool_definition)
                                 if kind == "tool" else (builtin_skills_dir(), agent.skills_dir, load_skill_definition))
    directory = builtin / name if (builtin / name).is_dir() else personal / name
    if not directory.is_dir() or directory.resolve().parent != directory.parent.resolve():
        raise InvalidRequest("找不到目录内的原始工具或工作流。")
    spec = reader(directory)
    if spec.get("name") != name:
        raise InvalidRequest("能力名称与本地定义不一致。")
    if kind == "tool" and name in {"rg", "fzf"}:
        extra = {"name": "path", "description": "Absolute folder to search."} if name == "rg" else {
            "name": "query", "description": "Filter the supplied input lines without opening a terminal."}
        spec["arguments"].append(extra)
    return directory.resolve(), spec


def catalog(agent, name):
    matches = [row for row in candidates(agent) if not name or row["name"] == name]
    result = []
    for row in matches:
        kind, key = row["kind"], row["name"]
        item = {"kind": kind, "name": key, "description": str(row.get("summary") or "")[:300]}
        if name and kind in {"tool", "skill"} and not key.startswith("skill:"):
            _, spec = definition(agent, kind, key)
            item["arguments"] = [{field: arg[field] for field in ("name", "description", "type", "required") if field in arg}
                                 for arg in spec.get("arguments", [])]
            if kind == "skill":
                item["steps"] = [{field: node[field] for field in ("id", "type", "toolName") if field in node}
                                 for node in spec.get("steps", [])]
        elif kind in {"mcp", "extension"}:
            item["usage"] = "Use {} to list, then use {tool: name, arguments: {...}} for one call."
            if kind == "extension":
                item["usage"] += " For one command use {command: name, text: parameters}."
        elif kind == "memory":
            item["usage"] = "Use {query: text} to request a separate local memory search."
        elif kind == "prompt":
            item["usage"] = "Use {text: parameters}."
        result.append(item)
    return result


def checked_args(spec, values):
    allowed = {item["name"] for item in spec.get("arguments", [])}
    if set(values) - allowed:
        raise InvalidRequest("工具参数与 Corps 目录不匹配，请先查阅能力详情。")
    args = apply_defaults(spec, dict(values))
    if missing_required_args(spec, args):
        raise InvalidRequest("工具缺少必要参数，未自动补充。")
    for key, value in args.items():
        if value and re.search(r"password|api.?key|secret|token", key, re.I):
            raise InvalidRequest("请在本地连接中配置凭据，不要把密钥放入工具参数。")
    return args


class PendingStep(BaseException):
    """Suspend even through workflow executors that convert ordinary errors to values."""

    def __init__(self, step):
        self.step = step


class TransientRun:
    """Workflow state is reconstructed from private host receipts, never a second database."""

    def create(self, run):
        pass

    def append_event(self, *args):
        pass

    def save_snapshot(self, run):
        pass


class Operation:
    def __init__(self, agent, target, trail):
        self.agent, self.target, self.trail = agent, target, trail
        self.index = 0
        self.sources = []
        self.allowed = {(row["kind"], row["name"]) for row in candidates(agent)}

    def require(self, kind, name):
        if (kind, name) not in self.allowed:
            raise InvalidRequest("这项 Corps 能力未登记或已停用。请查看当前目录。")

    def step(self, kind, name, args, source, version, **details):
        if self.index >= 12:
            raise InvalidRequest("这项工作达到工具上限，未继续执行。")
        step = {"kind": kind, "name": name, "arguments": args, "source": str(source),
                "ordinal": self.index + 1, **details}
        step["signature"] = fingerprint([self.target, self.sources, step, version])
        if self.index == len(self.trail):
            raise PendingStep(step)
        previous = self.trail[self.index]
        self.index += 1
        if previous.get("signature") != step["signature"] or previous.get("ok") is not True:
            raise InvalidRequest("工具定义、执行顺序或先前回执已变化，未重放。")
        return previous["output"]

    def model(self, _provider, _model, prompt):
        return self.step("model", "llm", {"prompt": prompt}, "secretary", "model-v1")

    def tool(self, name, values, **_options):
        self.require("tool", name)
        path, spec = definition(self.agent, "tool", name)
        args = checked_args(spec, values)
        version = code_hash(path)
        if name in {"llm", "subagent"}:
            # Never start a nested model client with implicit credentials or blanket consent.
            if args.get("provider") not in {None, "", "secretary"} or args.get("model") not in {None, "", "selected"}:
                raise InvalidRequest("子任务必须使用秘书本次已选择的模型连接。")
            self.sources.append(version)
        if name == "llm":
            prompt = args.get("prompt") or ""
            if args.get("promptFile"):
                prompt = self.tool("read-file", {"path": args["promptFile"], "maxChars": 24000})
            if not prompt:
                raise InvalidRequest("模型步骤缺少输入内容。")
            return self.model("", "", str(args.get("systemPrompt") or "") + "\n" + str(prompt))
        if name == "subagent":
            node = WorkflowNode(id="subagent", type="agent", arguments={
                "userPrompt": args["goal"], "systemPrompt": args.get("systemPrompt", ""),
                "allowedTools": args.get("allowedTools", ""), "maxSteps": min(12, int(args["maxSteps"]))})
            result = AgentNodeExecutor(self.tool, self.model).execute(node, {"provider": "secretary", "model": "selected"})
            if (result.get("error") or not result.get("trace") or result["trace"][-1].get("action") != "final_answer"
                    or not result.get("output")):
                raise InvalidRequest("子代理未能完成任务，已停止。")
            return result["output"]
        if name in {"read-file", "write-file", "edit-file", "list-files", "rg"} and args.get("path"):
            path_arg = Path(args["path"]).expanduser()
            args["path"] = str(path_arg if path_arg.is_absolute() else Path.cwd() / path_arg)
        if name == "run-command":
            return self.step("tool", name, args, path, version, cwd=str(Path.cwd()), program="system shell")
        command = external_command(name, path, spec, args, "secretary")
        return self.step("tool", name, args, path, version, cwd=str(path), argv=command)

    def run(self):
        kind, name, args = (self.target[key] for key in ("kind", "name", "arguments"))
        self.require(kind, name)
        resources = self.agent.resources
        if kind == "tool":
            return self.tool(name, args)
        if kind == "skill" and not name.startswith("skill:"):
            path, spec = definition(self.agent, kind, name)
            self.sources.append(code_hash(path))
            config = SkillParser().parse_skill(spec)
            if not config.nodes:
                raise InvalidRequest("工作流没有可执行步骤。")
            inputs = {**{field["name"]: "" for field in spec.get("arguments", [])},
                      **checked_args(spec, args), "provider": "secretary", "model": "selected"}
            # Older skill files keep agent prompts at step level and use flat input references.
            for node, step in zip(config.nodes, spec["steps"]):
                node.retryLimit = 0
                if node.type == "agent":
                    for field in ("userPrompt", "systemPrompt", "maxSteps", "allowedTools"):
                        if field in step:
                            node.arguments.setdefault(field, step[field])
                for key, value in node.arguments.items():
                    if isinstance(value, str):
                        node.arguments[key] = re.sub(r"\$\{(\w+)\}",
                            lambda m: "${input." + m[1] + "}" if m[1] in inputs else m[0], value)
            engine = WorkflowEngine(self.tool, self.model, run_store=TransientRun())
            result = engine.execute(config, inputs)
            key = spec["steps"][-1].get("outputKey") or "output"
            value = result.get(key, result.get(spec["steps"][-1]["id"]))
            if isinstance(value, dict) and "trace" in value and "output" in value:
                if not value["trace"] or value["trace"][-1].get("action") != "final_answer":
                    raise InvalidRequest("工作流的子代理尚未取得最终结果。")
                value = value["output"]
            if "report" in result:
                return {"report": result["report"], "last": value}
            if value is None or isinstance(value, dict) and value.get("error"):
                raise InvalidRequest("工作流未返回完成结果，请核对原始步骤。")
            return value
        if kind == "skill":
            if args:
                raise InvalidRequest("说明类技能不需要参数。")
            _, source, content = resources.skills[name.removeprefix("skill:")]
            return self.step(kind, name, {}, source, fingerprint(content))
        if kind in {"extension", "mcp"} and args:
            tool = (set(args) == {"tool", "arguments"} and isinstance(args["tool"], str)
                    and args["tool"].strip() and isinstance(args["arguments"], dict))
            command = (kind == "extension" and set(args) == {"command", "text"}
                       and isinstance(args["command"], str) and args["command"].strip()
                       and isinstance(args["text"], str))
            if not (tool or command):
                raise InvalidRequest("请先查阅工具目录，提供一个工具名称和参数，或用空对象列出工具。")
        if kind == "extension":
            path = self.agent.extension_paths[name]
            return self.step(kind, name, args, path, code_hash(path.parent))
        if kind == "mcp":
            params = mcp_manager.server_params[name]
            # Bind private launch parameters without copying server credentials into the journal.
            version = fingerprint([params.command, params.args, params.env, str(params.cwd)])
            return self.step(kind, name, args, params.command, version, cwd=str(params.cwd or Path.cwd()))
        if kind == "prompt":
            if set(args) - {"text"} or not isinstance(args.get("text", ""), str):
                raise InvalidRequest("提示模板只接受文本参数。")
            return self.step(kind, name, args, "Corps prompt", fingerprint(resources.templates[name]))
        if kind == "memory":
            if not isinstance(args.get("query"), str) or not args["query"].strip() or set(args) != {"query"}:
                raise InvalidRequest("需要提供具体的记忆查询内容。")
            return self.step(kind, name, args, resolve_knowledge_dir().resolve(), "recall-v1")
        raise InvalidRequest("未支持的能力类型。")


def mcp_call(name, args):
    params = mcp_manager.server_params[name]
    mcp_manager.server_params = {name: params}
    try:
        mcp_manager.connect_all()
        deadline = time.monotonic() + 12
        while name not in mcp_manager.sessions and time.monotonic() < deadline:
            time.sleep(0.05)
        if name not in mcp_manager.sessions:
            raise RuntimeError("MCP connection unconfirmed")
        tools = {item["original_name"]: item for item in mcp_manager.list_tools() if item["mcp_server"] == name}
        if not args:
            return list(tools.values())
        if args["tool"] not in tools:
            raise RuntimeError("MCP server started but requested tool was unavailable")
        reply = mcp_manager.call_tool(name, args["tool"], args["arguments"])
        if not reply.get("ok"):
            raise RuntimeError("MCP result unconfirmed")
        return reply["output"]
    finally:
        mcp_manager.shutdown()


def execute(agent, step, approved):
    """Dispatch exactly the concrete step re-derived from the host's saved receipt."""
    kind, name, args = (step[key] for key in ("kind", "name", "arguments"))
    resources = agent.resources
    if kind == "tool":
        path = Path(step["source"])
        if path == builtin_tools_dir() / "run-command":
            spec = importlib.util.spec_from_file_location("corps_command", path / "run.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            envelope, _ = module.execute(args["command"], lambda command: command == approved["arguments"]["command"].strip())
        else:
            envelope = execute_tool_dispatch(name, args, approved == step, "secretary", "selected", path.parent,
                                             agent.knowledge_store, origin="secretary")
        if not envelope.get("ok"):
            raise RuntimeError("Tool outcome unconfirmed")
        return envelope.get("output", "")
    if kind == "skill":
        return resources.skills[name.removeprefix("skill:")][2]
    if kind == "prompt":
        return resources.expand(name, args.get("text", ""))
    if kind == "memory":
        service = MemoryService(get_default_knowledge_store())
        return service.render_recall_context(service.recall(args["query"], limit=3))
    if kind == "extension":
        resources._load_extension(agent.extension_paths[name])
        if not args:
            return {"tools": {k: v[0] for k, v in resources.tools.items()},
                    "commands": {k: v[0] for k, v in resources.commands.items()}}
        if set(args) == {"command", "text"} and args["command"] in resources.commands:
            return resources.commands[args["command"]][1](args["text"])
        if set(args) == {"tool", "arguments"} and args["tool"] in resources.tools and isinstance(args["arguments"], dict):
            return resources.tools[args["tool"]][1](args["arguments"])
        raise RuntimeError("Extension loaded but requested entry was unavailable")
    if kind == "mcp":
        return mcp_call(name, args)
    raise InvalidRequest("这个步骤必须由原模型连接执行。")


def handle(agent, request):
    op = request["op"]
    try:
        if op == "catalog":
            return {"type": op, "items": catalog(agent, request.get("name"))}
        if op not in {"preview", "execute"}:
            raise InvalidRequest("未知的本机请求。")
        operation = Operation(agent, request["target"], request.get("trail", []))
        try:
            output = operation.run()
        except PendingStep as pending:
            step = pending.step
        else:
            if op != "preview" or operation.index != len(operation.trail):
                raise InvalidRequest("没有与原授权匹配的待执行步骤。")
            return {"type": op, "complete": True, "output": output}
        if op == "preview":
            return {"type": op, "step": step}
        approved = request.get("approved")
        decision = evaluate_execution_policy(ExecutionPolicyInput(step["name"], step["kind"], {},
            "secretary", allowlisted=(step["kind"], step["name"]) in operation.allowed or step["kind"] == "model",
            human_confirmed=approved == step))
        if not decision.allowed:
            raise InvalidRequest("工具、参数或代码已变化，原批准已失效。")
        if step["kind"] == "model":
            return {"type": op, "model": True}
    except InvalidRequest as exc:
        return {"type": op, "rejected": str(exc)}
    # Once a program or extension can have started, even an error is an uncertain
    # result. Never report it as a rejection that is safe to replay.
    return {"type": op, "output": execute(agent, step, approved)}
