"""Deliver one terminal input sequence to extensions before editor key bindings."""

import asyncio
import re
from contextlib import contextmanager

from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.keys import Keys


ESC = "\x1b"
PASTE_START, PASTE_END = ESC + "[200~", ESC + "[201~"
_KEY_RELEASE = re.compile(r"\x1b\[[0-9:;]*:3[u~ABCDFH]")
_KITTY_PRINTABLE = re.compile(r"\x1b\[(\d{1,7})(?::\d*)?(?::\d+)?u")
_CELL_SIZE = re.compile(r"\x1b\[6;\d+;\d+t")


class _ReplacementKey(KeyPress):
    """A remapped key carried into another prompt as typeahead."""


def _kitty_character(data):
    match = _KITTY_PRINTABLE.fullmatch(data)
    if match:
        code = int(match[1])
        if 32 <= code <= 0x10ffff and not 0xd800 <= code <= 0xdfff:
            return chr(code)
    return None


def _sequence(keys, start):
    """Return (end, raw data), or (end, None) for an incomplete escape sequence."""
    first = keys[start]
    end = start + 1
    data = first.data
    if first.key == Keys.BracketedPaste:
        return end, PASTE_START + data + PASTE_END
    if data != ESC:
        # A single VT sequence can produce multiple editor keys, with data only on the first.
        mapped = ANSI_SEQUENCES.get(data)
        if isinstance(mapped, tuple):
            for expected in mapped[1:]:
                if end >= len(keys) or keys[end].data or keys[end].key != expected:
                    break
                end += 1
        return end, data
    if end == len(keys):
        # The terminal driver has already resolved a standalone Escape via its flush timeout.
        return end, ESC
    second = keys[end]
    if second.key in (Keys.BracketedPaste, Keys.CPRResponse) or len(second.data) != 1:
        return end, ESC
    kind = second.data
    if kind == ESC and end + 1 < len(keys) and keys[end + 1].data in ("[", "]", "O", "P", "_"):
        return end, ESC
    end += 1
    if kind not in "[O]P_":
        return end, ESC + kind
    while end < len(keys):
        part = keys[end].data
        end += 1
        if kind == "O":
            break
        if kind == "[" and part and "@" <= part <= "~":
            if end == start + 3 and part == "M":  # X10 mouse coordinates follow the M.
                if end + 3 > len(keys):
                    return len(keys), None
                end += 3
            break
        if kind in "]P_" and ((part == "\x07" and kind == "]") or (part == "\\" and keys[end - 2].data == ESC)):
            break
    else:
        return end, None
    return end, "".join(key.data for key in keys[start:end])


def _replacement(data):
    if len(data) > 1 and not data.startswith(ESC):
        # A replacement string is one editor insertion, including any embedded newlines.
        return [_ReplacementKey(Keys.BracketedPaste, data)]
    keys = []
    parser = Vt100Parser(lambda key: keys.append(_ReplacementKey(key.key, key.data)))
    parser.feed(data)
    parser.flush()
    return keys


def attach_terminal_input(prompt, listeners, dispatch=None):
    dispatch = dispatch or listeners.dispatch
    attach_application_input(prompt.app, listeners, dispatch)
    dumb_prompt = prompt._dumb_prompt

    @contextmanager
    def filtered_dumb_prompt(*args, **kwargs):
        # prompt_toolkit creates a fresh Application for each read on TERM=dumb.
        with dumb_prompt(*args, **kwargs) as app:
            attach_application_input(app, listeners, dispatch)
            yield app

    prompt._dumb_prompt = filtered_dumb_prompt


def attach_application_input(app, listeners, dispatch=None):
    dispatch = dispatch or listeners.dispatch
    processor = app.key_processor
    feed = processor.feed_multiple
    empty = processor.empty_queue
    pending = []
    timer = None
    duplicate_char = None

    def deliver(data, original):
        nonlocal duplicate_char
        previous = duplicate_char
        duplicate_char = None
        if data == previous:
            return
        duplicate_char = _kitty_character(data)
        if data in ("\x1b[?997;1n", "\x1b[?997;2n"):
            return
        result = dispatch(data)
        if not result or _KEY_RELEASE.fullmatch(result) or _CELL_SIZE.fullmatch(result):
            return
        if result.startswith((ESC + "]", ESC + "P", ESC + "_")) and len(result) > 2:
            return
        char = duplicate_char if result == data else _kitty_character(result)
        if char is not None:
            feed([_ReplacementKey(char)])
        else:
            feed(original if result == data else _replacement(result))
        processor.process_keys()

    def flush_pending():
        nonlocal timer
        timer = None
        if pending and app.is_running and not app.is_done:
            original = pending.copy()
            pending.clear()
            deliver("".join(key.data for key in original), original)

    def feed_input(keys, first=False):
        nonlocal timer
        if first:  # Editor macro replay is internal input.
            return feed(keys, first=True)
        if timer:
            timer.cancel()
            timer = None
        if pending:
            keys = pending + keys
            pending.clear()
        if not listeners or not app.is_running or app.is_done:
            return feed(keys)
        start = 0
        while start < len(keys):
            if app.is_done or not listeners:
                feed(keys[start:])  # The next prompt owns unread typeahead.
                break
            key = keys[start]
            if (isinstance(key, _ReplacementKey) or key.key in (Keys.CPRResponse, Keys.WindowsMouseEvent)
                    or (not key.data and key.key != Keys.BracketedPaste)):
                feed([key])
                processor.process_keys()
                start += 1
                continue
            end, data = _sequence(keys, start)
            if data is None:
                pending.extend(keys[start:end])
                timer = asyncio.get_running_loop().call_later(0.05, flush_pending)
                break
            deliver(data, keys[start:end])
            start = end

    def remaining():
        nonlocal timer, duplicate_char
        if timer:
            timer.cancel()
            timer = None
        keys = empty() + pending
        pending.clear()
        duplicate_char = None
        return keys

    processor.feed_multiple = feed_input
    processor.empty_queue = remaining
