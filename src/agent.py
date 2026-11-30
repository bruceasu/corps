"""Python entry point for a local Corps session and its events."""

import json
from pathlib import Path
from contextlib import nullcontext
from copy import deepcopy
from time import time_ns
from threading import Lock
from uuid import uuid4

from _runtime.context import compact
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
        self._assistant = {"role": "assistant", "content": [], "provider": self.provider, "model": self.model,
                           "timestamp": time_ns() // 1_000_000, "stopReason": "pending"}
        self.emit({"type": "message_start", "message": self._assistant.copy()})

    def on_tool_batch(self, row, batch):
        content = [{"type": "text", "text": row.content}] if row.content else []
        for call, action, _ in batch:
            block = {"type": "toolCall", "id": call.id, "name": action["name"] if action else call.name,
                     "arguments": deepcopy(action["args"]) if action else {}}
            # The provider streams dispatch_tool. Its public tool name becomes known after validation.
            for phase, part in (("start", {**block, "arguments": {}}), ("delta", block), ("end", block)):
                partial = {**self._assistant, "content": [*content, part]}
                update = {"type": "toolcall_" + phase, "contentIndex": len(content), "partial": partial}
                if phase == "delta":
                    update["delta"] = json.dumps(block["arguments"], ensure_ascii=False, allow_nan=False)
                elif phase == "end":
                    update["toolCall"] = block
                self.emit({"type": "message_update", "message": partial, "assistantMessageEvent": update})
            content.append(block)
        self._assistant = {**self._assistant, "content": content, "stopReason": "toolUse"}
        self._messages.append(self._assistant)
        self._finish_assistant(self._assistant)
        self._receipts = []

    def on_tool_receipt(self, row, name, result):
        value = result.get("output" if result["ok"] else "error", "")
        receipt = {"role": "toolResult", "toolCallId": row.tool_call_id, "toolName": name,
                   "content": [{"type": "text", "text": str(value)}], "isError": not result["ok"],
                   "timestamp": message_timestamp(row)}
        self._receipts.append(receipt)
        self._messages.append(receipt)
        self.emit({"type": "message_start", "message": receipt})
        self.emit({"type": "message_end", "message": receipt})

    def on_tool_turn_end(self):
        self.emit({"type": "turn_end", "message": self._assistant, "toolResults": self._receipts})
        self._assistant = None

    def on_continuation(self, steering):
        self.emit({"type": "turn_start"})
        for row in steering:
            message = pi_entry(row)["message"]
            self._messages.append(message)
            self.emit({"type": "message_start", "message": message})
            self.emit({"type": "message_end", "message": message})
        self._start_assistant()

    def _end_failed_response(self, reason):
        if self._assistant is not None:
            message = {**self._assistant, "stopReason": "error", "errorMessage": reason}
            self._messages.append(message)
            self.emit({"type": "message_end", "message": message})
            self.emit({"type": "turn_end", "message": message, "toolResults": []})
            self._assistant = None

    def _finish_assistant(self, message):
        self.emit({"type": "message_end", "message": message})
        if self._retry_end and self._retry_end["success"]:
            self._emit_retry_end()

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
                for text, attachments in inputs:
                    if resources is not None and text.startswith("/") and text[1:].strip():
                        name, *rest = text[1:].split(None, 1)
                        args = rest[0] if rest else ""
                        if name in resources.commands:
                            if attachments:
                                raise ValueError("Extension commands accept text only")
                            value = resources.commands[name][1](args)
                            answer = "" if value is None else str(value)
                            continue
                        expanded = resources.slash_prompt(name, args)
                        if expanded is not None:
                            text = expanded
                    rows.append(self.session.add_message("user", text, images=list(attachments)))
                if not rows:
                    inputs = self.control.next_inputs(close_empty=True)
                    continue
                self.emit({"type": "agent_start"})
                self.save()
                self._messages = []
                self.on_continuation(rows)
                usage = {}
                answer = self.orchestrator.run_task(self.session, self.provider, self.model,
                    observer=self, confirm_func=self.confirm, checkpoint=self.save, control=self.control,
                    on_delta=self._on_delta, final_usage=usage)
                if self._assistant is not None:
                    self.session.add_message("assistant", answer, usage=usage)
                    self.save()
                    message = {**self._assistant, "content": [{"type": "text", "text": answer}] if answer else [],
                               "stopReason": "aborted" if self.control.stop.is_set() else "stop"}
                    self._messages.append(message)
                    self._finish_assistant(message)
                    self.emit({"type": "turn_end", "message": message, "toolResults": []})
                if not self._run_ended:
                    self.emit({"type": "agent_end", "messages": self._messages, "willRetry": False})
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
            self.emit({"type": "message_update", "assistantMessageEvent": {
                "type": kind + "_delta", "contentIndex": 0, "delta": text}})

    def new_control(self):
        return TurnControl(steering_mode=self.steering_mode, followup_mode=self.followup_mode,
                           auto_compact=self.auto_compact, reasoning=self.reasoning, auto_retry=self.auto_retry,
                           max_retries=self.max_retries, retry_delay_ms=self.retry_delay_ms)

    def compact(self, instructions=""):
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A session turn is already active")
        try:
            summary = compact(self.session, self.provider, self.model, instructions)
            self.save()
            return summary
        finally:
            self._turn_lock.release()
