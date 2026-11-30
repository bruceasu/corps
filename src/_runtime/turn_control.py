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
            return True

    def steering_inputs(self):
        with self._lock:
            if self.stop.is_set():
                return []
            if self.steering_mode == "one-at-a-time":
                return [self._steering.popleft()] if self._steering else []
            messages = list(self._steering)
            self._steering.clear()
            return messages

    def steering(self):
        return [text for text, _ in self.steering_inputs()]

    def next_inputs(self, *, close_empty=False):
        with self._lock:
            queue = self._steering or self._followups
            if not queue or self.stop.is_set():
                if close_empty:
                    self.closed.set()
                return []
            if (self.followup_mode if queue is self._followups else self.steering_mode) == "all":
                messages = list(queue)
                queue.clear()
                return messages
            return [queue.popleft()]

    def take_next(self):
        return "\n\n".join(text for text, _ in self.next_inputs()) or None

    def clear_queues(self, *, close=False):
        with self._lock:
            if close:
                self.closed.set()
            messages = {"steering": [text for text, _ in self._steering], "followUp": [text for text, _ in self._followups]}
            self._steering.clear()
            self._followups.clear()
            return messages

    @property
    def pending_count(self):
        with self._lock:
            return len(self._steering) + len(self._followups)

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
