"""Text and folded pastes belonging to one interactive chat draft."""

import re

from prompt_toolkit.application import get_app
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition


_CONTROL_KEY = re.compile(r"\x1b\[([0-9]+);5u")
_MARKER = re.compile(r"\[paste #[0-9]+ (?:\+[0-9]+ lines|[0-9]+ chars)\]")


def normalize_text(text):
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")


def _decode_control_key(match):
    digits = match[1].lstrip("0")
    code = int(digits) if 0 < len(digits) <= 3 else 0
    if 65 <= code <= 90 or 97 <= code <= 122:
        return chr(code & 31)
    return match[0]


class DraftPastes:
    def __init__(self):
        self.contents = {}

    def expand(self, text):
        if not self.contents:
            return text
        return _MARKER.sub(lambda m: self.contents.get(m[0], m[0]), text)

    def expanded_document(self, doc):
        text = self.expand(doc.text)
        if text == doc.text:
            return doc
        cursor = min(len(self.expand(doc.text_before_cursor)), len(text))
        return Document(text, cursor)

    def clear(self, buffer=None):
        if self.contents and buffer is not None:
            buffer.document = self.expanded_document(buffer.document)
            # Buffer stores undo/redo as (text, cursor) pairs, with no paste registry.
            # Materialize retained snapshots before these marker IDs can be reused.
            for stack in (buffer._undo_stack, buffer._redo_stack):
                for i, (text, cursor) in enumerate(stack):
                    if "[paste #" in text:
                        snapshot = self.expanded_document(Document(text, cursor))
                        stack[i] = (snapshot.text, snapshot.cursor_position)
        self.contents.clear()

    def bind_keys(self, keys):
        @keys.add("<bracketed-paste>")
        def paste_event(event):
            buffer = event.current_buffer
            buffer.cancel_completion()
            buffer.document = self.paste(buffer.document, event.data)

        def adjacent(doc, backward):
            if self.contents:
                col = doc.cursor_position_col
                offset = doc.cursor_position - col
                for match in _MARKER.finditer(doc.current_line):
                    inside = match.start() < col <= match.end() if backward else match.start() <= col < match.end()
                    if inside and match[0] in self.contents:
                        return offset + match.start(), offset + match.end()
            return None

        def bind_marker(key, backward, delete):
            @keys.add(key, filter=Condition(lambda: bool(adjacent(get_app().current_buffer.document, backward))))
            def edit(event):
                buffer = event.current_buffer
                start, end = adjacent(buffer.document, backward)
                if delete:
                    buffer.document = Document(buffer.text[:start] + buffer.text[end:], start)
                else:
                    buffer.cursor_position = start if backward else end

        bind_marker("left", True, False)
        bind_marker("right", False, False)
        bind_marker("backspace", True, True)
        bind_marker("delete", False, True)

    def paste(self, doc, text):
        text = normalize_text(_CONTROL_KEY.sub(_decode_control_key, text))
        text = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
        if not text:
            return doc
        before = doc.text_before_cursor
        if text[0] in "/~." and re.search(r"[a-zA-Z0-9_]\Z", before):
            text = " " + text
        lines = text.count("\n") + 1
        # Pi's JavaScript editor counts UTF-16 code units for the character limit.
        size = len(text.encode("utf-16-le", errors="surrogatepass")) // 2
        if lines > 10 or size > 1000:
            label = f"+{lines} lines" if lines > 10 else f"{size} chars"
            number = len(self.contents) + 1
            marker = f"[paste #{number} {label}]"
            while marker in self.contents or marker in doc.text or marker in text:
                number += 1
                marker = f"[paste #{number} {label}]"
            self.contents[marker] = text
            text = marker
        return Document(before + text + doc.text_after_cursor, len(before) + len(text))
