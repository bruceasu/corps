"""Read-only tool output from the active terminal session branch."""

from prompt_toolkit.filters import Condition, is_done
from prompt_toolkit.layout import ConditionalContainer, FormattedTextControl, Window
from prompt_toolkit.utils import get_cwidth


def tool_outputs(session):
    previous = None
    for row in session.messages:
        if row.role == "tool":
            name = str(row.pi_fields.get("toolName") or "Tool")
            if row.pi_fields.get("isError"):
                name += " · failed"
            yield name, row.content
        elif (row.role == "assistant" and row.content.startswith("[action-result]\n")
              and previous is not None and previous.role == "assistant" and previous.content.startswith("[action] ")):
            yield previous.content.removeprefix("[action] "), row.content.removeprefix("[action-result]\n")
        previous = row


def display_lines(text, width):
    for line in text.expandtabs(4).split("\n"):
        chars = []
        used = 0
        for char in line:
            if not char.isprintable():
                continue
            size = get_cwidth(char)
            if used and used + size > width:
                yield "".join(chars)
                chars = []
                used = 0
            chars.append(char)
            used += size
        yield "".join(chars)


class ToolOutputHistory:
    def __init__(self, cli):
        self.cli = cli
        self.snapshot = None
        self.outputs = []
        self.index = 0
        self.wrapped = None
        self.lines = []
        self.offset = 0

    def attach(self, prompt):
        def visible():
            if not self.cli.tool_output_expanded:
                self.snapshot = self.wrapped = None
                self.outputs = []
                self.lines = []
                return False
            session = self.cli.session
            snapshot = (session, session.head)
            if self.snapshot != snapshot:
                outputs = list(tool_outputs(session))
                if (not self.outputs or self.snapshot[0] is not session or self.index >= len(outputs)
                        or self.index == len(self.outputs) - 1 or self.outputs[self.index] != outputs[self.index]):
                    self.index = max(0, len(outputs) - 1)
                self.outputs = outputs
                self.snapshot = snapshot
            if not self.outputs:
                self.wrapped = None
                self.lines = []
                return False
            name, content = self.outputs[self.index]
            width = max(1, prompt.output.get_size().columns)
            wrapped = (self.index, name, content, width)
            if self.wrapped != wrapped:
                self.lines = list(display_lines(content, width))
                self.wrapped = wrapped
                self.offset = 0
            return True

        def page_size():
            return max(1, prompt.output.get_size().rows // 3 - 1)

        def page():
            size = page_size()
            self.offset = min(self.offset, max(0, len(self.lines) - size))
            end = min(self.offset + size, len(self.lines))
            title = "".join(c for c in self.outputs[self.index][0] if c.isprintable())
            if len(self.outputs) > 1:
                title += f"  {self.index + 1}/{len(self.outputs)}"
            if len(self.lines) > size:
                title += f"  lines {self.offset + 1}–{end}/{len(self.lines)}"
            if len(self.outputs) > 1 or len(self.lines) > size:
                title += "  Esc PgUp/PgDn"
            return "\n".join([title, *self.lines[self.offset:end]])

        enabled = ~is_done & Condition(visible)

        @prompt.key_bindings.add("escape", "pageup", filter=enabled)
        def older(event):
            if self.offset:
                self.offset = max(0, self.offset - page_size())
            elif self.index:
                self.index -= 1
                visible()
                self.offset = max(0, len(self.lines) - page_size())

        @prompt.key_bindings.add("escape", "pagedown", filter=enabled)
        def newer(event):
            if self.offset + page_size() < len(self.lines):
                self.offset = min(self.offset + page_size(), len(self.lines) - page_size())
            elif self.index + 1 < len(self.outputs):
                self.index += 1

        return ConditionalContainer(Window(FormattedTextControl(page), dont_extend_height=True), enabled)
