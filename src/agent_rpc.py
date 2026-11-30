"""JSONL automation transport for the Python Agent."""

import json
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Lock
from uuid import uuid4

from _runtime.llm_runtime import get_rotator
from _runtime.model_catalog import list_models
from _runtime.pi_session import pi_entry
from _runtime.turn_control import TurnControl
from extension_ui import use_extension_ui
from session import ChatSession


MAX_RECORD = 1024 * 1024
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def session_entry(row):
    entry = pi_entry(row)
    if entry["type"] in ("custom", "custom_message") and row.role != "note":
        # Corps histories also contain tool receipts whose raw provider arguments were never saved.
        return {"type": "message", "id": row.id, "parentId": row.parent,
                "timestamp": row.timestamp, "message": row.to_dict()}
    return entry


def json_writer(out):
    lock = Lock()

    def send(record):
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with lock:
            if hasattr(out, "buffer"):
                out.buffer.write(line.encode("utf-8"))
                out.buffer.flush()
            else:
                out.write(line)
                out.flush()

    return send


class RpcDialogs:
    def __init__(self, send):
        self.send = send
        self.lock = Lock()
        self.pending = {}
        self.closed = False

    def request(self, fields, turn):
        dialog_id = uuid4().hex
        reply = Future()
        try:
            with self.lock:
                if self.closed or turn.stop.is_set():
                    return None
                if fields["method"] != "notify":
                    self.pending[dialog_id] = (fields, reply)
                self.send({"type": "extension_ui_request", "id": dialog_id, **fields})
            if fields["method"] == "notify":
                return None
            timeout = fields.get("timeout")
            return reply.result(timeout=None if timeout is None else timeout / 1000)
        except TimeoutError:
            return None
        finally:
            with self.lock:
                self.pending.pop(dialog_id, None)

    def respond(self, dialog_id, record):
        with self.lock:
            pending = self.pending.get(dialog_id)
            if pending is None:
                return
            fields, reply = pending
            if reply.done():
                return
            if record.get("cancelled") is True:
                value = None
            elif fields["method"] == "confirm":
                value = record.get("confirmed")
                if type(value) is not bool:
                    raise ValueError("Expected a boolean confirmation")
            else:
                value = record.get("value")
                if not isinstance(value, str) or fields["method"] == "select" and value not in fields["options"]:
                    raise ValueError("Invalid dialog response")
            reply.set_result(value)

    def cancel(self, *, close=False):
        with self.lock:
            self.closed |= close
            for _, reply in self.pending.values():
                if not reply.done():
                    reply.set_result(None)


def serve(agent, source, send):
    dialogs = RpcDialogs(send)
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            _serve_commands(agent, source, send, dialogs, executor)
        finally:
            dialogs.cancel(close=True)


def _serve_commands(agent, source, send, dialogs, executor):
    worker = None
    control = None

    def running():
        return worker is not None and not worker.done() and not control.closed.is_set()

    def state():
        return {"model": {"provider": agent.provider, "id": agent.model}, "isStreaming": running(),
                "sessionId": agent.session.session_id, "sessionName": agent.session.name,
                "sessionFile": str(agent.session_manager.get_session_path(agent.session.name)) if agent.persist else None}

    def execute(text, turn):
        try:
            with use_extension_ui(lambda fields: dialogs.request(fields, turn)):
                agent.prompt(text, control=turn)
        except Exception:
            return

    while line := source.readline(MAX_RECORD + 1):
        request_id = None
        command = "parse"
        try:
            if len(line) > MAX_RECORD or not line.endswith(b"\n"):
                while line and not line.endswith(b"\n"):
                    line = source.readline(MAX_RECORD + 1)
                raise ValueError("JSONL record is too large or incomplete")
            request = json.loads(line.decode("utf-8"))
            if not isinstance(request, dict) or not isinstance(request.get("type"), str):
                raise ValueError("Expected a command object")
            request_id = request.get("id")
            if request_id is not None and not isinstance(request_id, str):
                request_id = None
                raise ValueError("Command id must be a string")
            command = request["type"]
            if command == "extension_ui_response":
                dialogs.respond(request_id, request)
                continue
            response = {"type": "response", "command": command, "success": True}
            if request_id is not None:
                response["id"] = request_id
            active = running()
            if command == "prompt" and not active:
                text = request.get("message")
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("Provide a non-empty message")
                control = agent.new_control() if hasattr(agent, "new_control") else TurnControl()
                send({**response, "data": {"disposition": "started"}})
                worker = executor.submit(execute, text, control)
                continue
            if command in {"prompt", "steer", "follow_up"}:
                text = request.get("message")
                followup = command == "follow_up" or request.get("streamingBehavior") == "followUp"
                behavior = request.get("streamingBehavior")
                if not active or not isinstance(text, str) or not text.strip() or command == "prompt" and behavior not in {"steer", "followUp"}:
                    raise ValueError("An active run and an explicit queue behavior are required")
                if not control.enqueue(text, followup=followup):
                    raise ValueError("The turn is stopping or its queue is full")
                response["data"] = {"disposition": "queued"}
            elif command == "get_state":
                response["data"] = state()
            elif command == "abort":
                if active:
                    control.stop.set()
                    dialogs.cancel()
            elif command == "clear_queue":
                response["data"] = {"messages": control.recover() if active else []}
            elif active:
                raise ValueError("Wait for agent_settled before using this command")
            elif command == "get_messages":
                messages = []
                for row in agent.session.messages:
                    if row.role != "note":
                        entry = session_entry(row)
                        messages.append(entry["message"] if "message" in entry else row.to_dict())
                response["data"] = {"messages": messages}
            elif command == "get_entries":
                entries = list(agent.session.entries.values())
                cursor = request.get("since")
                if cursor is not None:
                    ids = list(agent.session.entries)
                    if cursor not in ids:
                        raise ValueError("Unknown session entry cursor")
                    entries = entries[ids.index(cursor) + 1:]
                response["data"] = {"entries": [session_entry(row) for row in entries], "leafId": agent.session.head}
            elif command == "get_tree":
                nodes, roots = {}, []
                for row in agent.session.entries.values():
                    node = {"entry": session_entry(row), "children": []}
                    nodes[row.id] = node
                    (nodes[row.parent]["children"] if row.parent in nodes else roots).append(node)
                response["data"] = {"tree": roots, "leafId": agent.session.head}
            elif command == "get_fork_messages":
                response["data"] = {"messages": [{"entryId": row.id, "text": row.content}
                                                  for row in agent.session.entries.values() if row.role == "user"]}
            elif command in {"clone", "fork"}:
                previous = agent.session
                head = previous.head
                text = ""
                try:
                    if command == "fork":
                        entry_id = request.get("entryId")
                        row = previous.entries.get(entry_id)
                        if row is None or row.role != "user":
                            raise ValueError("Choose a user message from the session tree")
                        text = row.content
                        previous.switch(row.parent)
                    elif head is None:
                        raise ValueError("Cannot clone session: no current entry selected")
                    successor = previous.clone("session-" + uuid4().hex[:12])
                finally:
                    previous.switch(head)
                if agent.persist:
                    agent.session_manager.save_session(successor, overwrite=False)
                agent.session = successor
                response["data"] = {"cancelled": False}
                if command == "fork":
                    response["data"]["text"] = text
            elif command == "get_last_assistant_text":
                response["data"] = {"text": next((row.content for row in reversed(agent.session.messages)
                                                if row.role == "assistant" and not row.tool_calls), None)}
            elif command == "get_session_stats":
                response["data"] = {**state(), "messageCount": len(agent.session.messages), **agent.session.usage_stats()}
            elif command == "new_session":
                agent.session = ChatSession("session-" + uuid4().hex[:12])
                agent.save()
                response["data"] = state()
            elif command == "switch_session":
                path = Path(request.get("sessionPath", ""))
                name = path.stem
                expected = agent.session_manager.get_session_path(name)
                if path.suffix.lower() != ".json" or path.resolve() != expected.resolve():
                    raise ValueError("Choose a session file from the configured session directory")
                agent.session = agent.session_manager.load_session(name)
                response["data"] = state()
            elif command == "set_model":
                provider, model = request.get("provider"), request.get("modelId")
                if not all(isinstance(item, str) and item.strip() for item in (provider, model)):
                    raise ValueError("Provider and modelId are required")
                agent.provider, agent.model = provider, model
                response["data"] = state()["model"]
            elif command == "get_available_models":
                response["data"] = {"models": [{"provider": entry["provider"], "id": entry["model"]}
                                               for entry in list_models(get_rotator())]}
            elif command == "get_available_thinking_levels":
                response["data"] = {"levels": THINKING_LEVELS}
            elif command == "set_thinking_level":
                level = request.get("level")
                if level not in THINKING_LEVELS:
                    raise ValueError("Unknown thinking level")
                agent.reasoning = level
            elif command in {"set_steering_mode", "set_follow_up_mode"}:
                mode = request.get("mode")
                if mode not in {"all", "one-at-a-time"}:
                    raise ValueError("Unknown queue mode")
                setattr(agent, "steering_mode" if command == "set_steering_mode" else "followup_mode", mode)
            elif command == "set_auto_compaction":
                enabled = request.get("enabled")
                if type(enabled) is not bool:
                    raise ValueError("enabled must be a boolean")
                agent.auto_compact = enabled
            elif command == "get_commands":
                resources = agent.orchestrator.resources
                response["data"] = {"commands": resources.list_commands() if resources is not None else []}
            elif command == "compact":
                summary = agent.compact(request.get("customInstructions", ""))
                response["data"] = {"compaction": summary.to_dict() if summary else None}
            elif command == "export_html":
                path = Path(request.get("outputPath", "")).expanduser()
                if path.suffix.lower() != ".html":
                    raise ValueError("Provide a new .html outputPath")
                agent.session.export(path)
                response["data"] = {"path": str(path)}
            else:
                raise ValueError("Unsupported RPC command")
            send(response)
        except (ValueError, TypeError, OSError, RuntimeError) as error:
            response = {"type": "response", "command": command, "success": False, "error": str(error)}
            if request_id is not None:
                response["id"] = request_id
            send(response)
