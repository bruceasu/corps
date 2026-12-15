"""Thinking runs received in this terminal, scoped to their session and branch."""

from io import StringIO
from threading import Lock
from weakref import WeakKeyDictionary

from prompt_toolkit.filters import Condition, is_done
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.layout import ConditionalContainer, FormattedTextControl, Window
from prompt_toolkit.utils import get_cwidth

from .terminal_tools import display_lines


def _wrap_label(label, width):
    if not label:
        return []
    text = label.replace("\x01", "").replace("\x02", "").replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    rows = []
    for line in split_lines(to_formatted_text(ANSI(text))):
        row, used = [], 0
        for style, part in line:
            for char in part:
                if not char.isprintable():
                    continue
                cells = get_cwidth(char)
                if used and used + cells > width:
                    rows.append(row)
                    row, used = [], 0
                row.append((style, char))
                used += cells
        rows.append(row)
    return rows


class TerminalThinking:
    def __init__(self, cli, invalidate):
        self.cli = cli
        self.invalidate = invalidate
        self.label = "Thinking..."
        self.history = WeakKeyDictionary()
        self.lock = Lock()
        self.runs = []
        self.in_run = False
        self.cache_key = None
        self.saved_lines = []
        self.label_lines = []
        self.offset = 0

    def set_label(self, label):
        self.label = "Thinking..." if label is None else label
        self.invalidate()

    def delta(self, kind, text):
        with self.lock:
            if kind != "thinking":
                self.in_run = False
                return
            redraw = self.cli.show_thinking or not self.in_run
            if not self.in_run:
                text = text.lstrip()
                if not text:
                    return
                self.runs.append(StringIO())
                self.in_run = True
            self.runs[-1].write(text)
        if redraw:
            self.invalidate()

    def finish(self, row=None):
        with self.lock:
            if not self.runs:
                return
            if row is not None:
                values = tuple(run.getvalue().rstrip() for run in self.runs)
                self.history.setdefault(self.cli.session, {})[row.id] = values
                self.cache_key = None
            self.runs.clear()
            self.in_run = False
        self.invalidate()

    def page(self, width, height):
        session = self.cli.session
        with self.lock:
            saved = self.history.get(session)
            key = (session, session.head, width, self.cli.show_thinking, self.label)
            if key != self.cache_key:
                self.offset = 0
                self.label_lines = _wrap_label(self.label, width)
                self.saved_lines = []
                if saved:
                    for row in session.visible_messages():
                        for value in saved.get(row.id, ()):
                            self.saved_lines.extend(self._lines(value, width))
                self.cache_key = key
            if self.cli.show_thinking:
                live = [line for run in self.runs for line in self._lines(run.getvalue().rstrip(), width)]
            else:
                live = self.label_lines * len(self.runs)
            total = len(self.saved_lines) + len(live)
            self.offset = min(self.offset, max(0, total - height))
            end = total - self.offset
            start = max(0, end - height)
            boundary = len(self.saved_lines)
            rows = self.saved_lines[start:end] + live[max(0, start - boundary):max(0, end - boundary)]
        fragments = []
        for index, line in enumerate(rows):
            if index:
                fragments.append(("", "\n"))
            fragments.extend(line)
        return fragments

    def _lines(self, value, width):
        if self.cli.show_thinking:
            return [[("", line)] for line in display_lines(value, width)]
        return self.label_lines

    def attach(self, prompt):
        def height():
            return max(1, prompt.output.get_size().rows // 3)

        def page():
            return self.page(max(1, prompt.output.get_size().columns), height())

        visible = ~is_done & Condition(lambda: bool(page()))

        @prompt.key_bindings.add("c-pageup", filter=visible)
        def older(event):
            self.offset += height()

        @prompt.key_bindings.add("c-pagedown", filter=visible)
        def newer(event):
            self.offset = max(0, self.offset - height())

        return ConditionalContainer(Window(FormattedTextControl(page), style="class:thinking",
                                           dont_extend_height=True), visible)
