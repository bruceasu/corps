"""Python entry point for a local Corps session and its events."""

from pathlib import Path
from contextlib import nullcontext
from copy import deepcopy
from threading import Lock
from uuid import uuid4

from _runtime.context import auto_compaction_enabled, compact, context_limits
from _runtime.assistant_events import AssistantEvents
from _runtime.llm_runtime import LlmInvocationError
from _runtime.model_catalog import effective_thinking, thinking_efforts
from _runtime.turn_control import TurnControl
from _runtime.pi_session import message_timestamp, pi_entry
from extension_ui import use_extension_ui
from knowledge import ProblemKnowledgeStore
from orchestrator import DPEFOrchestrator
from session import ChatSession, SessionManager


class Agent:
    def __init__(self, provider, model, *, session=None, session_manager=None, persist=True,
                 knowledge_dir=None, confirm=None, emit=None, resources=None, ui=None):
        self.provider = provider
        self.model = model
        self.session = session or ChatSession("session-" + uuid4().hex[:12])
        self.session_manager = session_manager or SessionManager()
        self.persist = persist
        self.confirm = confirm
        self.ui = ui
        self._emit = emit or (lambda event: None)
        self.orchestrator = DPEFOrchestrator(ProblemKnowledgeStore(
            knowledge_dir or Path.home() / ".config" / "corps" / "knowledge"))
        self.orchestrator.resources = resources
        self.control = None
        settings = getattr(resources, "settings", {})
        self.steering_mode = settings.get("steeringMode", "one-at-a-time")
        self.followup_mode = settings.get("followUpMode", "one-at-a-time")
        if any(mode not in ("one-at-a-time", "all") for mode in (self.steering_mode, self.followup_mode)):
            raise ValueError("Invalid steeringMode or followUpMode")
        compaction = settings.get("compaction", {})
        if not isinstance(compaction, dict) or "enabled" in compaction and type(compaction["enabled"]) is not bool:
            raise ValueError("Invalid compaction settings")
        self.auto_compact = compaction.get("enabled")
        saved_level = self.session.latest_setting("thinking_level_change").get("thinkingLevel")
        self.reasoning = effective_thinking(thinking_efforts(provider, model), saved_level)
        retry = getattr(resources, "settings", {}).get("retry", {})
        if not isinstance(retry, dict):
            raise ValueError("Invalid retry settings")
        self.auto_retry = retry.get("enabled", True)
        self.max_retries = retry.get("maxRetries", 3)
        self.retry_delay_ms = retry.get("baseDelayMs", 2000)
        if (type(self.auto_retry) is not bool or type(self.max_retries) is not int or not 0 <= self.max_retries <= 10
                or type(self.retry_delay_ms) is not int or not 0 <= self.retry_delay_ms <= 60000):
            raise ValueError("Invalid retry settings")
        self._turn_lock = Lock()
        self._retry_end = None
        self._assistant = self._messages = None

    def save(self):
        if self.persist:
            self.session_manager.save_session(self.session)

    def emit(self, event):
        self._emit(event)
        if self.orchestrator.resources is not None:
            self.orchestrator.resources.notify(event["type"], event=event.copy())

    def on_action_started(self, action):
        self.emit({"type": "tool_execution_start", "toolName": action["name"],
                   "toolCallId": action["toolCallId"], "args": deepcopy(action["args"])})

    def on_action_finished(self, action, result):
        value = result.get("output" if result["ok"] else "error", "")
        self.emit({"type": "tool_execution_end", "toolName": action["name"], "toolCallId": action["toolCallId"],
                   "result": {"content": [{"type": "text", "text": str(value)}]}, "isError": not result["ok"]})

    def _start_assistant(self):
        self._assistant = AssistantEvents(self.provider, self.model, self.control.reasoning, self.emit)

    def on_stream_info(self, **fields):
        self._assistant.metadata(**fields)

    def on_tool_batch(self, row, batch):
        calls = [{"type": "toolCall", "id": call.id, "name": action["name"] if action else call.name,
                  "arguments": deepcopy(action["args"]) if action else {}} for call, action, _ in batch]
        self._finish_assistant("toolUse", answer=row.content, calls=calls)
        self._receipts = []

    def on_tool_receipt(self, row, name, result):
        value = result.get("output" if result["ok"] else "error", "")
        receipt = {"role": "toolResult", "toolCallId": row.tool_call_id, "toolName": name,
                   "content": [{"type": "text", "text": str(value)}], "isError": not result["ok"],
                   "timestamp": message_timestamp(row)}
        self._receipts.append(receipt)

    def on_tool_turn_end(self):
        assistant = self._messages[-1]
        for receipt in self._receipts:
            self._messages.append(receipt)
            self.emit({"type": "message_start", "message": receipt})
            self.emit({"type": "message_end", "message": receipt})
        self.emit({"type": "turn_end", "message": assistant, "toolResults": self._receipts})

    def on_continuation(self, steering, input_texts=None):
        self.emit({"type": "turn_start"})
        for i, row in enumerate(steering):
            self.control.input_started(input_texts[i] if input_texts is not None else row.content)
            message = pi_entry(row)["message"]
            self._messages.append(message)
            self.emit({"type": "message_start", "message": message})
            self.emit({"type": "message_end", "message": message})
        self._start_assistant()

    def _end_failed_response(self, reason):
        if self._assistant is not None:
            message = self._finish_assistant("error", error=reason)
            self.emit({"type": "turn_end", "message": message, "toolResults": []})

    def on_context_compaction(self, event, *, overflow_error):
        if event["type"] == "compaction_start":
            if overflow_error:
                self._end_failed_response("context_overflow")
            else:
                message = self._finish_assistant("length")
                self.emit({"type": "turn_end", "message": message, "toolResults": []})
            self.emit({"type": "agent_end", "messages": self._messages, "willRetry": False})
            self._run_ended = True
        self.emit(event)
        if event.get("willRetry") and not self.control.stop.is_set():
            self._messages = []
            self._run_ended = False
            self.emit({"type": "agent_start"})
            self.on_continuation([])

    def _finish_assistant(self, reason, *, save_usage=None, **fields):
        message = self._assistant.finish(reason, **fields)
        if save_usage is not None:
            self.session.add_message("assistant", AssistantEvents.text(message["content"]), usage=save_usage)
            self.save()
        self._assistant = None
        self._messages.append(message)
        self.emit({"type": "message_end", "message": message})
        if self._retry_end and self._retry_end["success"]:
            self._emit_retry_end()
        return message

    def _emit_retry_end(self):
        if self._retry_end:
            self.emit(self._retry_end)
            self._retry_end = None

    def on_retry(self, event):
        if event["type"] == "auto_retry_start":
            self._end_failed_response(event["errorMessage"])
            self.emit({"type": "agent_end", "messages": self._messages, "willRetry": True})
            self._run_ended = True
        elif event["type"] == "retry_attempt":
            self._run_ended = False
            self._messages = []
            self.emit({"type": "agent_start"})
            self.on_continuation([])
            return
        elif event["type"] == "auto_retry_end" and self._assistant is not None:
            self._retry_end = event
            return
        self.emit(event)

    def prompt(self, text, *, control=None, images=()):
        with use_extension_ui(self.ui) if self.ui is not None else nullcontext():
            return self._prompt(text, control, images)

    def _prompt(self, text, control, images):
        if not isinstance(text, str) or not (text.strip() or images):
            raise ValueError("Provide a non-empty prompt")
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A session turn is already active")
        self.control = control or self.new_control()
        try:
            answer = ""
            inputs = [(text, images)]
            while inputs and not self.control.stop.is_set():
                self._run_ended = False
                resources = self.orchestrator.resources
                rows = []
                input_texts = []
                for text, attachments in inputs:
                    original = text
                    if resources is not None and text.startswith("/") and text[1:].strip():
                        name, *rest = text[1:].split(None, 1)
                        args = rest[0] if rest else ""
                        if name in resources.commands:
                            self.control.input_started(original)
                            if attachments:
                                raise ValueError("Extension commands accept text only")
                            value = resources.commands[name][1](args)
                            answer = "" if value is None else str(value)
                            continue
                        expanded = resources.slash_prompt(name, args)
                        if expanded is not None:
                            text = expanded
                    rows.append(self.session.add_message("user", text, images=list(attachments)))
                    input_texts.append(original)
                if not rows:
                    inputs = self.control.next_inputs(close_empty=True)
                    continue
                self.emit({"type": "agent_start"})
                self.save()
                self._messages = []
                self.on_continuation(rows, input_texts)
                usage = {}
                previous_summary = self.session.context()[0]
                answer = self.orchestrator.run_task(self.session, self.provider, self.model,
                    observer=self, confirm_func=self.confirm, checkpoint=self.save, control=self.control,
                    on_delta=self._on_delta, final_usage=usage)
                if self._assistant is not None:
                    raw = self._assistant.message.get("rawStopReason")
                    if self.control.stop.is_set():
                        message = self._finish_assistant("aborted", save_usage=usage, error="Request was aborted")
                    elif raw == "length":
                        message = self._finish_assistant("length", save_usage=usage)
                    elif raw and raw not in ("stop", "end", "tool_calls", "function_call"):
                        message = self._finish_assistant("error", save_usage=usage, error=f"Provider finish_reason: {raw}")
                    else:
                        message = self._finish_assistant("stop", save_usage=usage, answer=answer)
                    self.emit({"type": "turn_end", "message": message, "toolResults": []})
                if not self._run_ended:
                    self.emit({"type": "agent_end", "messages": self._messages, "willRetry": False})
                    self._run_ended = True
                if (usage.get("totalTokens") and auto_compaction_enabled(self.control.auto_compact)
                        and not self.control.stop.is_set() and usage["totalTokens"] > context_limits()[0]
                        and previous_summary is self.session.context()[0]):
                    try:
                        compact(self.session, self.provider, self.model, reason="threshold", emit=self.emit,
                                cancelled=self.control.stop.is_set, checkpoint=self.save)
                    except (OSError, RuntimeError):
                        pass  # The completed answer is saved and compaction_end contains the failure.
                self._emit_retry_end()
                inputs = self.control.next_inputs(close_empty=True)
            return answer
        except LlmInvocationError as error:
            self._end_failed_response(error.kind.value)
            if not self._run_ended:
                self.emit({"type": "agent_end", "messages": self._messages or [], "willRetry": False})
            self._emit_retry_end()
            self.emit({"type": "agent_error", "error": error.kind.value})
            raise
        except Exception:
            self.emit({"type": "agent_error", "error": "Agent run failed"})
            raise
        finally:
            current = self.control
            self.control = None
            self._messages = self._receipts = self._assistant = None
            self._retry_end = None
            self._turn_lock.release()
            self.emit({"type": "agent_settled", "drafts": current.recover(close=True)})

    def _on_delta(self, kind, text):
        if kind == "notice":
            self.emit({"type": "notice", "message": text})
        else:
            self._assistant.delta(kind, text)

    def new_control(self):
        return TurnControl(steering_mode=self.steering_mode, followup_mode=self.followup_mode,
                           auto_compact=self.auto_compact, reasoning=self.reasoning, auto_retry=self.auto_retry,
                           max_retries=self.max_retries, retry_delay_ms=self.retry_delay_ms)

    def compact(self, instructions="", *, cancelled=None, report=None):
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A session turn is already active")
        try:
            return compact(self.session, self.provider, self.model, instructions, cancelled=cancelled, checkpoint=self.save,
                           reason="manual" if report else None, emit=report)
        finally:
            self._turn_lock.release()
