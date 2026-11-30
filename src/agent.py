"""Python entry point for a local Corps session and its events."""

from pathlib import Path
from contextlib import nullcontext
from copy import deepcopy
from time import time_ns
from threading import Lock
from uuid import uuid4

from _runtime.context import compact
from _runtime.turn_control import TurnControl
from _runtime.pi_session import pi_entry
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
                self.emit({"type": "message_start", "message": user_message})
                self.emit({"type": "message_end", "message": user_message})
                self.emit({"type": "message_start", "message": {"role": "assistant", "content": [],
                           "provider": self.provider, "model": self.model, "stopReason": "pending",
                           "timestamp": time_ns() // 1_000_000}})
                answer = self.orchestrator.run_task(self.session, self.provider, self.model,
                    observer=self, confirm_func=self.confirm, checkpoint=self.save, control=self.control,
                    on_delta=self._on_delta)
                row = self.session.add_message("assistant", answer)
                self.save()
                message = row.to_dict()
                if self.control.stop.is_set():
                    message["stopReason"] = "aborted"
                self.emit({"type": "message_end", "message": message})
                self.emit({"type": "turn_end", "message": message})
                self.emit({"type": "agent_end", "messages": [user_message, message], "willRetry": False})
                text = self.control.take_next()
            return answer
        except Exception:
            self.emit({"type": "agent_error", "error": "Agent run failed"})
            raise
        finally:
            current = self.control
            self.control = None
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
