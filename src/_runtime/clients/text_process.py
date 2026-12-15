"""Codex and configured command transports for the embedded Corps."""
from __future__ import annotations

import tempfile
import threading
import time
from types import SimpleNamespace

from .codex import CodexAppServerRuntime
from .command import command_model


MAX_INPUT_BYTES = 240_000
MAX_OUTPUT_BYTES = 32_000
ATTEMPT_TIMEOUT_SECONDS = 120
SHUTDOWN = threading.Event()


class _Evidence:
    """Retain only bounded status metadata, never private prompts or replies."""
    def __init__(self):
        self.terminal = None

    def record(self, event, **values):
        if event == "model-terminal":
            allowed = {"status", "runtime", "usageKnown", "usageSource", "inputTokens", "outputTokens", "cachedTokens", "unknown"}
            self.terminal = {key: value for key, value in values.items() if key in allowed}


class _Attempt:
    """Bound one request and deliver shutdown/timeout cancellation to its backend."""
    def __init__(self, force_event):
        self.deadline = time.monotonic() + ATTEMPT_TIMEOUT_SECONDS
        self.force_event = force_event or threading.Event()
        self.cancelled = threading.Event()
        self.closed = threading.Event()
        self.evidence = _Evidence()
        self.resource_uncertain = False
        self._lock = threading.Lock()
        self._callbacks = []
        self._notified = False
        self._watcher = threading.Thread(target=self._watch, daemon=True)
        self._watcher.start()

    def _watch(self):
        while not self.closed.wait(0.05):
            if self.force_event.is_set() or time.monotonic() >= self.deadline:
                self.cancel()
                return

    def cancel(self):
        already_cancelled = self.cancelled.is_set()
        self.cancelled.set()
        with self._lock:
            callbacks = tuple(self._callbacks) if not self._notified else ()
            self._notified = True
        if not already_cancelled or callbacks:
            for callback in callbacks:
                try:
                    callback()
                except Exception:
                    pass

    def add_cancel_callback(self, callback):
        with self._lock:
            self._callbacks.append(callback)
            cancelled = self.cancelled.is_set() or self.force_event.is_set()
        if cancelled:
            try:
                callback()
            except Exception:
                pass

    def remove_cancel_callback(self, callback):
        with self._lock:
            self._callbacks = [item for item in self._callbacks if item is not callback]

    def check(self):
        if self.force_event.is_set() or time.monotonic() >= self.deadline:
            self.cancel()
        if self.cancelled.is_set():
            raise RuntimeError("ATTEMPT_CANCELLED")

    def remaining(self):
        self.check()
        return max(0.001, self.deadline - time.monotonic())

    def close(self):
        self.closed.set()
        self._watcher.join(timeout=1)


def text_model(config, instruction, images):
    """Run the selected text provider and return its output and bounded evidence."""
    if not isinstance(instruction, str) or len(instruction.encode("utf-8")) > MAX_INPUT_BYTES:
        raise RuntimeError("MODEL_INPUT_BUDGET_EXCEEDED")
    attempt = _Attempt(SHUTDOWN)
    try:
        attempt.check()
        provider = config["provider"]
        if provider == "codex-app-server":
            with tempfile.TemporaryDirectory(prefix="aiw-personal-model-") as workspace:
                request = SimpleNamespace(
                    attempt=attempt, workspace=workspace, profile=SimpleNamespace(writable=False),
                    instruction=instruction, model=config.get("model"), reasoning_effort=config.get("effort") or "",
                    service_tier=None, sandbox="read-only", approval_mode="never", broker=None,
                    model_only=True, images=images, executable=config.get("executable"),
                )
                reply = CodexAppServerRuntime().run(None, request, lambda *_args: None)
        else:
            reply = command_model(config, instruction, images, attempt)
        attempt.check()
        if attempt.resource_uncertain:
            raise RuntimeError("PROCESS_TREE_UNCERTAIN")
        limit = MAX_OUTPUT_BYTES if provider == "codex-app-server" else 64_000
        if not isinstance(reply, str) or not reply.strip() or len(reply.encode("utf-8")) > limit:
            raise RuntimeError("AGENT_OUTPUT_INVALID")
        return {"text": reply.strip(), "usage": {}, "evidence": attempt.evidence.terminal}
    finally:
        attempt.close()
