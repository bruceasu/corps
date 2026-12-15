"""Working indicator for the active interactive turn, shared by the chat and dialog prompts."""

import asyncio

from prompt_toolkit.formatted_text import ANSI, to_formatted_text


DEFAULT_FRAMES = tuple("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
DEFAULT_INTERVAL_MS = 80


def _fragments(text, style):
    # Keep SGR colors in extension text. Do not pass through raw terminal escapes
    # via prompt_toolkit's special zero-width markers. The indicator occupies one row.
    text = text.replace("\x01", "").replace("\x02", "").replace("\r\n", " ").translate(
        {ord("\r"): " ", ord("\n"): " ", ord("\t"): " "})
    return to_formatted_text(ANSI(text), style=style)


class WorkingIndicator:
    def __init__(self, invalidate):
        self.invalidate = invalidate
        self.active = False
        self.visible = True
        self.timer = None
        self.set_message(None)
        self.set_indicator()

    @property
    def shown(self):
        return self.active and self.visible

    def set_message(self, message):
        self.message = _fragments("Working" if message is None else message, "class:working.message")
        self.invalidate()

    def set_indicator(self, frames=None, interval_ms=None):
        style = "class:working.frame" if frames is None and interval_ms is None else ""
        self.frames = [_fragments(frame, style) for frame in (DEFAULT_FRAMES if frames is None else frames)]
        interval = interval_ms if interval_ms is not None and interval_ms > 0 else DEFAULT_INTERVAL_MS
        # Match Node timers' millisecond precision and signed 32-bit range.
        self.interval = (max(1, int(interval)) if interval <= 2_147_483_647 else 1) / 1000
        self._restart()

    def set_active(self, active):
        if self.active != active:
            self.active = active
            self._restart()

    def set_visible(self, visible):
        if self.visible != visible:
            self.visible = visible
            self._restart()

    def _restart(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.index = 0
        if self.shown and len(self.frames) > 1:
            self.timer = asyncio.get_running_loop().call_later(self.interval, self._advance)
        self.invalidate()

    def _advance(self):
        self.index = (self.index + 1) % len(self.frames)
        self.timer = asyncio.get_running_loop().call_later(self.interval, self._advance)
        self.invalidate()

    def render(self):
        frame = self.frames[self.index] if self.frames else []
        return [*frame, ("", " "), *self.message] if frame else self.message
