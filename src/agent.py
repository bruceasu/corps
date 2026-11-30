"""Python entry point for a local Corps session and its events."""

import json
from pathlib import Path
from contextlib import nullcontext
from copy import deepcopy
from time import time_ns
from threading import Lock
from uuid import uuid4

from _runtime.context import compact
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
        self.steering_mode = "one-at-a-time"
        self.followup_mode = "one-at-a-time"
        self.auto_compact = None
        self.reasoning = None
        self._turn_lock = Lock()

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
        self.emit({"type": "message_end", "message": self._assistant})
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

    def prompt(self, text, *, control=None):
        with use_extension_ui(self.ui) if self.ui is not None else nullcontext():
            return self._prompt(text, control)

    def _prompt(self, text, control):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Provide a non-empty prompt")
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A session turn is already active")
        self.control = control or self.new_control()
        try:
            answer = ""
            while text and not self.control.stop.is_set():
                resources = self.orchestrator.resources
                if resources is not None and text.startswith("/") and text[1:].strip():
                    name, *rest = text[1:].split(None, 1)
                    args = rest[0] if rest else ""
                    if name in resources.commands:
                        value = resources.commands[name][1](args)
                        answer = "" if value is None else str(value)
                        text = self.control.take_next()
                        continue
                    expanded = resources.slash_prompt(name, args)
                    if expanded is not None:
                        text = expanded
                self.emit({"type": "agent_start"})
                row = self.session.add_message("user", text)
                self.save()
                self.emit({"type": "turn_start"})
                user_message = pi_entry(row)["message"]
                self._messages = [user_message]
                self.emit({"type": "message_start", "message": user_message})
                self.emit({"type": "message_end", "message": user_message})
                self._start_assistant()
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
                    self.emit({"type": "message_end", "message": message})
                    self.emit({"type": "turn_end", "message": message, "toolResults": []})
                self.emit({"type": "agent_end", "messages": self._messages, "willRetry": False})
                text = self.control.take_next()
            return answer
        except Exception:
            self.emit({"type": "agent_error", "error": "Agent run failed"})
            raise
        finally:
            current = self.control
            self.control = None
            self._messages = self._receipts = self._assistant = None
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
                           auto_compact=self.auto_compact, reasoning=self.reasoning)

    def compact(self, instructions=""):
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A session turn is already active")
        try:
            summary = compact(self.session, self.provider, self.model, instructions)
            self.save()
            return summary
        finally:
            self._turn_lock.release()
