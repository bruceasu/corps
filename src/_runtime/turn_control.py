"""Local input shared by the terminal and an active Agent turn."""

from collections import deque
from threading import Event, Lock


class TurnControl:
    def __init__(self, *, steering_mode="one-at-a-time", followup_mode="one-at-a-time", auto_compact=None, reasoning=None):
        self.stop = Event()
        self.closed = Event()
        self._lock = Lock()
        self._steering = deque()
        self._followups = deque()
        self.steering_mode = steering_mode
        self.followup_mode = followup_mode
        self.auto_compact = auto_compact
        self.reasoning = reasoning

    def enqueue(self, text, *, followup=False):
        with self._lock:
            if self.stop.is_set() or self.closed.is_set() or len(self._steering) + len(self._followups) >= 32:
                return False
            (self._followups if followup else self._steering).append(text)
            return True

    def steering(self):
        with self._lock:
            if self.stop.is_set():
                return []
            if self.steering_mode == "one-at-a-time":
                return [self._steering.popleft()] if self._steering else []
            messages = list(self._steering)
            self._steering.clear()
            return messages

    def take_next(self):
        with self._lock:
            queue = self._steering or self._followups
            if not queue or self.stop.is_set():
                return None
            if queue is self._followups and self.followup_mode == "all":
                text = "\n\n".join(queue)
                queue.clear()
                return text
            return queue.popleft()

    def recover(self, *, close=False):
        with self._lock:
            if close:
                self.closed.set()
            messages = [*self._steering, *self._followups]
            self._steering.clear()
            self._followups.clear()
            return messages
