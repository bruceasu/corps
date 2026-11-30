"""Local input shared by the terminal and an active Agent turn."""

from collections import deque
from threading import Event, Lock


class TurnControl:
    def __init__(self, *, steering_mode="one-at-a-time", followup_mode="one-at-a-time", auto_compact=None,
                 reasoning=None, auto_retry=None, max_retries=3, retry_delay_ms=2000):
        self.stop = Event()
        self.closed = Event()
        self._lock = Lock()
        self._steering = deque()
        self._followups = deque()
        # RPC keeps selected inputs visible until their user message starts.
        self._selected = []
        self.queue_event = None
        self.steering_mode = steering_mode
        self.followup_mode = followup_mode
        self.auto_compact = auto_compact
        self.reasoning = reasoning
        self.auto_retry = auto_retry
        self.max_retries = max_retries
        self.retry_delay_ms = retry_delay_ms
        self.retry_wait = Event()
        self.waiting_for_retry = False

    def enqueue(self, text, *, followup=False, images=()):
        with self._lock:
            if self.stop.is_set() or self.closed.is_set() or len(self._steering) + len(self._followups) >= 32:
                return False
            if images:
                queued = sum(len(img["data"]) for queue in (self._steering, self._followups)
                             for _, attachments in queue for img in attachments)
                if queued + sum(len(img["data"]) for img in images) > 12 * 1024 * 1024:
                    return False
            (self._followups if followup else self._steering).append((text, images))
            self._emit_queue()
            return True

    def _snapshot(self):
        return {key: [text for kind, text in self._selected if kind == key] + [text for text, _ in queue]
                for key, queue in (("steering", self._steering), ("followUp", self._followups))}

    def _emit_queue(self):
        # Only the RPC output writer is attached here. Serialize snapshots in mutation order.
        if self.queue_event:
            self.queue_event({"type": "queue_update", **self._snapshot()})

    def _take(self, queue, mode):
        count = len(queue) if mode == "all" else min(1, len(queue))
        messages = [queue.popleft() for _ in range(count)]
        if self.queue_event:
            kind = "steering" if queue is self._steering else "followUp"
            self._selected.extend((kind, text) for text, _ in messages)
        return messages

    def input_started(self, text):
        with self._lock:
            for i, (_, selected) in enumerate(self._selected):
                if selected == text:
                    self._selected.pop(i)
                    self._emit_queue()
                    break

    def steering_inputs(self):
        with self._lock:
            if self.stop.is_set():
                return []
            return self._take(self._steering, self.steering_mode)

    def steering(self):
        messages = [text for text, _ in self.steering_inputs()]
        for text in messages:
            self.input_started(text)
        return messages

    def next_inputs(self, *, close_empty=False):
        with self._lock:
            queue = self._steering or self._followups
            if not queue or self.stop.is_set():
                if close_empty:
                    self.closed.set()
                return []
            return self._take(queue, self.followup_mode if queue is self._followups else self.steering_mode)

    def take_next(self):
        return "\n\n".join(text for text, _ in self.next_inputs()) or None

    def clear_queues(self, *, close=False):
        with self._lock:
            if close:
                self.closed.set()
            messages = self._snapshot()
            self._steering.clear()
            self._followups.clear()
            self._selected.clear()
            if not close or any(messages.values()):
                self._emit_queue()
            return messages

    @property
    def pending_count(self):
        with self._lock:
            return len(self._steering) + len(self._followups) + len(self._selected)

    def recover(self, *, close=False):
        queues = self.clear_queues(close=close)
        return queues["steering"] + queues["followUp"]

    def begin_retry(self):
        with self._lock:
            self.retry_wait.clear()
            self.waiting_for_retry = True
            if self.stop.is_set() or not self.auto_retry:
                self.retry_wait.set()

    def finish_retry_wait(self):
        with self._lock:
            self.waiting_for_retry = False
            return not self.retry_wait.is_set() and not self.stop.is_set()

    def abort_retry(self):
        with self._lock:
            if self.waiting_for_retry:
                self.retry_wait.set()
