"""JSONL automation transport for the Python Agent."""

import json
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from uuid import uuid4

from _runtime.bash_command import BashCommand
from _runtime.context import auto_compaction_enabled
from _runtime.llm_runtime import supports_native_tools
from _runtime.model_catalog import THINKING_LEVELS, effective_thinking, rpc_model, rpc_models, thinking_efforts
from _runtime.pi_session import MAX_IMAGE_BYTES, MAX_IMAGE_RECORD, image_attachment, pi_entry
from _runtime.turn_control import TurnControl
from extension_ui import DIALOG_METHODS, use_extension_ui
from session import ChatSession


MAX_RECORD = 1024 * 1024


def prompt_images(request, agent):
    parts = request.get("images", [])
    if not isinstance(parts, list) or len(parts) > 4:
        raise ValueError("Provide up to four image blocks")
    images = [image_attachment(part) for part in parts]
    if images:
        inputs = rpc_model(agent.provider, agent.model).get("input")
        if not supports_native_tools(agent.provider, agent.model) or (inputs is not None and "image" not in inputs):
            raise ValueError("The selected model cannot accept images")
    return images


def session_entry(row):
    entry = pi_entry(row, rpc=True)
    if entry["type"] in ("custom", "custom_message") and row.role != "note":
        # Corps histories also contain tool receipts whose raw provider arguments were never saved.
        return {"type": "message", "id": row.id, "parentId": row.parent,
                "timestamp": row.timestamp, "message": row.to_dict()}
    return entry


def json_writer(out):
    lock = Lock()

    def send(record):
        if record["type"] == "message_update":
            update = {k: v for k, v in record["assistantMessageEvent"].items() if k != "partial"}
            record = {"type": "message_update", "usage": record["usage"], "assistantMessageEvent": update}
        elif record["type"] == "agent_settled" and not record.get("drafts"):
            record = {k: v for k, v in record.items() if k != "drafts"}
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
        if fields["method"] == "getAllThemes":
            return []
        if fields["method"] in ("getTheme", "getCurrentTheme"):
            return None
        if fields["method"] == "setTheme":
            return {"success": False, "error": "Theme switching not supported in RPC mode"}
        if fields["method"] == "getToolsExpanded":
            return False
        if fields["method"] in ("setToolsExpanded", "setWorkingMessage", "setWorkingVisible", "setWorkingIndicator",
                                "setHeader", "setFooter", "addAutocompleteProvider", "setHiddenThinkingLabel",
                                "onTerminalInput", "setEditorComponent", "getEditorComponent", "custom"):
            return None
        if fields["method"] == "getEditorText":
            return ""
        if "widgetFactory" in fields:
            return None
        dialog_id = str(uuid4())
        fields = fields.copy()
        if fields["method"] == "pasteToEditor":
            fields["method"] = "set_editor_text"
        signal = fields.pop("signal", None)
        reply = Future() if fields["method"] in DIALOG_METHODS else None
        try:
            with self.lock:
                if self.closed or turn.stop.is_set() or signal is not None and signal.is_set():
                    return None
                if reply is not None:
                    self.pending[dialog_id] = (fields, reply)
                self.send({"type": "extension_ui_request", "id": dialog_id, **fields})
            if reply is None:
                return None
            timeout = fields.get("timeout")
            seconds = timeout / 1000 if timeout else None
            if signal is None:
                return reply.result(timeout=seconds)
            deadline = monotonic() + seconds if seconds is not None else None
            while not signal.is_set():
                wait = 0.05 if deadline is None else min(0.05, deadline - monotonic())
                if wait <= 0:
                    break
                try:
                    value = reply.result(timeout=wait)
                    return None if signal.is_set() else value
                except TimeoutError:
                    continue
            return None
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
    with ThreadPoolExecutor(max_workers=1) as executor, ThreadPoolExecutor(max_workers=4) as shells:
        try:
            _serve_commands(agent, source, send, dialogs, executor, shells)
        finally:
            dialogs.cancel(close=True)


def _serve_commands(agent, source, send, dialogs, executor, shells):
    worker = None
    control = None
    manual_compaction = None
    state_lock = Lock()
    bash_commands = set()
    pending_bash = []

    def running():
        return worker is not None and not worker.done() and not control.closed.is_set()

    def state():
        active = running()
        data = {"isStreaming": active and not (agent.session.compacting and getattr(agent, "_run_ended", False)),
                "isCompacting": manual_compaction is not None or agent.session.compacting,
                "steeringMode": getattr(agent, "steering_mode", "one-at-a-time"),
                "followUpMode": getattr(agent, "followup_mode", "one-at-a-time"),
                "autoCompactionEnabled": auto_compaction_enabled(getattr(agent, "auto_compact", None)),
                "messageCount": len(agent.session.visible_messages()), "pendingMessageCount": control.pending_count if active else 0,
                "thinkingLevel": effective_thinking(thinking_efforts(agent.provider, agent.model), getattr(agent, "reasoning", None)),
                "sessionId": agent.session.session_id,
                "sessionFile": str(agent.session_manager.get_session_path(agent.session.name)) if agent.persist else None}
        if agent.provider and agent.model:
            data["model"] = rpc_model(agent.provider, agent.model)
        name = agent.session.latest_setting("session_info").get("name")
        if name:
            data["sessionName"] = name
        return data

    def record_settings(*settings):
        old_head = agent.session.head
        added = []
        try:
            for kind, values in settings:
                row = agent.session.add_message("note", "")
                row.pi_fields = {"setting": kind, **values}
                added.append(row.id)
            agent.save()
        except Exception:
            for key in added:
                del agent.session.entries[key]
            agent.session.head = old_head
            raise

    def select_model(provider, model):
        previous = agent.reasoning
        level = effective_thinking(thinking_efforts(provider, model), agent.reasoning)
        record_settings(("model_change", {"provider": provider, "modelId": model, "localSelection": True}),
                        ("thinking_level_change", {"thinkingLevel": level}))
        agent.provider, agent.model, agent.reasoning = provider, model, level
        if level != previous:
            send({"type": "thinking_level_changed", "level": level})

    def save_bash(session, message, result):
        head = session.head
        row = session.add_message("shell", result["output"])
        row.pi_fields["bash"] = {**message, **{k: v for k, v in result.items() if k != "output"}}
        try:
            if agent.persist:
                agent.session_manager.save_session(session)
        except Exception:
            del session.entries[row.id]
            session.head = head
            raise

    def flush_bash():
        # A tool call and its receipts must remain adjacent while the model turn is running.
        while pending_bash:
            session, message, result, response = pending_bash.pop(0)
            try:
                save_bash(session, message, result)
            except (OSError, ValueError, RuntimeError) as error:
                send({"type": "agent_error", "error": f"Saving bash history failed: {error}", "id": response.get("id")})

    def run_bash(job, session, message, settings, response):
        def update(delta):
            event = {"type": "bash_execution_update", "delta": delta}
            if "id" in response:
                event["id"] = response["id"]
            send(event)

        try:
            result = job.run(message["command"], session.cwd or Path.cwd(), settings, update)
            with state_lock:
                if session is agent.session and (running() or manual_compaction):
                    pending_bash.append((session, message, result, response))
                else:
                    save_bash(session, message, result)
            send({**response, "data": result})
        except Exception as error:
            send({**response, "success": False, "error": str(error)})
        finally:
            with state_lock:
                bash_commands.discard(job)

    def execute(text, turn, images):
        try:
            with use_extension_ui(lambda fields: dialogs.request(fields, turn)):
                agent.prompt(text, control=turn, **({"images": images} if images else {}))
        except Exception:
            return
        finally:
            with state_lock:
                flush_bash()

    def run_compaction(instructions, response, cancel):
        nonlocal manual_compaction
        ended = None

        def report(event):
            nonlocal ended
            if event["type"] == "compaction_end":
                ended = event
            else:
                send(event)

        try:
            summary = agent.compact(instructions, cancelled=cancel.is_set, report=report)
            response["data"] = {**ended["result"], "compaction": summary.to_dict()}
        except Exception as error:
            response.update(success=False, error=str(error))
        finally:
            with state_lock:
                manual_compaction = None
                flush_bash()
                if ended:
                    send(ended)
                send(response)

    def handle(line):
        nonlocal control, worker, manual_compaction
        request_id = None
        command = "parse"
        try:
            if len(line) > MAX_IMAGE_RECORD or not line.endswith(b"\n"):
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
            images = prompt_images(request, agent) if command in {"prompt", "steer", "follow_up"} else []
            if len(line) - sum(len(img["data"]) for img in images) > MAX_RECORD:
                raise ValueError("JSONL record is too large")
            if command == "extension_ui_response":
                dialogs.respond(request_id, request)
                return
            response = {"type": "response", "command": command, "success": True}
            if request_id is not None:
                response["id"] = request_id
            active = running()
            if not active and not manual_compaction:
                flush_bash()
            if command == "get_state":
                send({**response, "data": state()})
                return
            if command == "get_available_models":
                send({**response, "data": {"models": rpc_models(agent.provider, agent.model)}})
                return
            if manual_compaction and command == "abort":
                manual_compaction.set()
                send(response)
                return
            if manual_compaction and command != "abort_bash":
                raise ValueError("Wait for the current compaction to finish")
            if command == "bash":
                script = request.get("command")
                if not isinstance(script, str) or not script.strip() or "\x00" in script:
                    raise ValueError("Provide a Bash command")
                message = {"command": script}
                if "excludeFromContext" in request:
                    if type(request["excludeFromContext"]) is not bool:
                        raise ValueError("excludeFromContext must be a boolean")
                    message["excludeFromContext"] = request["excludeFromContext"]
                job = BashCommand()
                bash_commands.add(job)
                settings = getattr(agent.orchestrator.resources, "settings", {})
                shells.submit(run_bash, job, agent.session, message, settings, response)
                return
            if command == "abort_bash":
                for job in bash_commands:
                    job.abort()
                send(response)
                return
            if command == "prompt" and not active:
                text = request.get("message")
                if not isinstance(text, str) or not (text.strip() or images):
                    raise ValueError("Provide a non-empty message")
                control = agent.new_control() if hasattr(agent, "new_control") else TurnControl()
                control.queue_event = send
                send({**response, "data": {"disposition": "started"}})
                worker = executor.submit(execute, text, control, images)
                return
            if command in {"prompt", "steer", "follow_up"}:
                text = request.get("message")
                followup = command == "follow_up" or request.get("streamingBehavior") == "followUp"
                behavior = request.get("streamingBehavior")
                if not active or not isinstance(text, str) or not (text.strip() or images) or command == "prompt" and behavior not in {"steer", "followUp"}:
                    raise ValueError("An active run and an explicit queue behavior are required")
                if not control.enqueue(text, followup=followup, images=images):
                    raise ValueError("The turn is stopping or its queue is full")
                response["data"] = {"disposition": "queued"}
            elif command == "abort":
                if active:
                    control.stop.set()
                    control.abort_retry()
                    dialogs.cancel()
            elif command == "clear_queue":
                queues = control.clear_queues() if active else {"steering": [], "followUp": []}
                if not active:
                    send({"type": "queue_update", **queues})
                response["data"] = {**queues, "messages": queues["steering"] + queues["followUp"]}
            elif command == "abort_retry":
                if active:
                    control.abort_retry()
            elif command == "set_auto_retry":
                enabled = request.get("enabled")
                if type(enabled) is not bool:
                    raise ValueError("enabled must be a boolean")
                resources = agent.orchestrator.resources
                if resources is not None:
                    resources.set_retry_enabled(enabled)
                agent.auto_retry = enabled
                if active:
                    control.auto_retry = enabled
                    if not enabled:
                        control.abort_retry()
            elif active:
                raise ValueError("Wait for agent_settled before using this command")
            elif command == "get_messages":
                messages = []
                for row in agent.session.visible_messages():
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
                response["data"] = {**state(), **agent.session.usage_stats()}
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
                chosen = agent.session.latest_setting("model_change")
                if chosen.get("localSelection"):
                    agent.provider, agent.model = chosen["provider"], chosen["modelId"]
                level = agent.session.latest_setting("thinking_level_change").get("thinkingLevel")
                agent.reasoning = effective_thinking(thinking_efforts(agent.provider, agent.model), level)
                response["data"] = state()
            elif command == "set_session_name":
                name = request.get("name")
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("Session name cannot be empty")
                record_settings(("session_info", {"name": name.strip()}))
                send({"type": "session_info_changed", "name": name.strip()})
            elif command == "set_model":
                provider, model = request.get("provider"), request.get("modelId")
                if not all(isinstance(item, str) and item.strip() for item in (provider, model)):
                    raise ValueError("Provider and modelId are required")
                models = rpc_models(agent.provider, agent.model)
                choice = next((m for m in models if (m["provider"], m["id"]) == (provider, model)), None)
                if choice is None:
                    raise ValueError(f"Model not found: {provider}/{model}")
                select_model(provider, model)
                response["data"] = choice
            elif command == "cycle_model":
                models = rpc_models(agent.provider, agent.model)
                if len(models) < 2:
                    response["data"] = None
                else:
                    current = next((i for i, m in enumerate(models) if (m["provider"], m["id"]) == (agent.provider, agent.model)), -1)
                    choice = models[(current + 1) % len(models)]
                    select_model(choice["provider"], choice["id"])
                    response["data"] = {"model": choice, "thinkingLevel": agent.reasoning, "isScoped": False}
            elif command == "get_available_thinking_levels":
                response["data"] = {"levels": list(thinking_efforts(agent.provider, agent.model))}
            elif command in {"cycle_thinking_level", "set_thinking_level"}:
                efforts = thinking_efforts(agent.provider, agent.model)
                levels = list(efforts)
                if command == "set_thinking_level":
                    if request.get("level") not in THINKING_LEVELS:
                        raise ValueError("Unknown thinking level")
                    level = effective_thinking(efforts, request["level"])
                else:
                    current = effective_thinking(efforts, agent.reasoning)
                    level = levels[(levels.index(current) + 1) % len(levels)]
                    response["data"] = {"level": level} if len(levels) > 1 else None
                if level != agent.reasoning:
                    record_settings(("thinking_level_change", {"thinkingLevel": level}))
                    agent.reasoning = level
                    send({"type": "thinking_level_changed", "level": level})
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
                manual_compaction = Event()
                executor.submit(run_compaction, request.get("customInstructions", ""), response, manual_compaction)
                return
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
    try:
        while line := source.readline(MAX_IMAGE_RECORD + 1):
            with state_lock:
                handle(line)
    finally:
        with state_lock:
            if manual_compaction:
                manual_compaction.set()
            for job in bash_commands:
                job.abort()
            if control is not None:
                control.auto_retry = False
                control.abort_retry()
