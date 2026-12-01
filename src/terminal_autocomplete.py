"""Compose extension providers around the main prompt's command and file completer."""

import asyncio
import re
from inspect import isawaitable

from prompt_toolkit.buffer import CompletionState
from prompt_toolkit.completion import CompleteEvent, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition


# Pi's token separators include punctuation shared by Han, Kana, Hangul and Bopomofo.
_SEPARATORS = (r"\s\ufeff·—‘’“”…\u3001-\u3003\u3008-\u3011\u3014-\u301f"
               r"\u3030\u303d\u30a0\u30fb\ufe45\ufe46！（），．：；？［］｛｝\uff61-\uff65\U00016fe2")


class PromptProvider:
    def __init__(self, completer):
        self.completer = completer

    async def get_suggestions(self, document, *, force, signal):
        event = CompleteEvent(completion_requested=force, text_inserted=not force)
        return list(self.completer.get_completions(document, event))

    def apply_completion(self, document, item):
        start = document.cursor_position + item.start_position
        return Document(document.text[:start] + item.text + document.text_after_cursor, start + len(item.text))

    def should_trigger_file_completion(self, document):
        before = document.current_line_before_cursor.strip()
        return not (before.startswith("/") and " " not in before)


class SuggestionMenu(CompletionState):
    @property
    def submit_on_accept(self):
        document = self.original_document
        before = document.current_line_before_cursor.lstrip()
        return document.cursor_position_row == 0 and before.startswith("/") and " " not in before

    def new_text_and_position(self):
        # Navigation highlights an item. Only acceptance calls the provider or edits the draft.
        return self.original_document.text, self.original_document.cursor_position

    @classmethod
    def from_items(cls, document, items):
        index = None
        for i, item in enumerate(items):
            start = document.cursor_position + item.start_position
            prefix = document.text[start:document.cursor_position]
            if prefix and item.text == prefix:
                return cls(document, items, i)
            if index is None and prefix and item.text.startswith(prefix):
                index = i
        return cls(document, items, index or 0)


class TerminalAutocomplete:
    def __init__(self, prompt):
        self.prompt = prompt
        self.buffer = prompt.default_buffer
        self.factories = []
        self.provider = None
        self.task = self.signal = None
        self.query_lock = asyncio.Lock()
        self.applying = False
        self.menu_force = None

    def add(self, factory):
        factories = [*self.factories, factory]
        provider = PromptProvider(self.prompt.completer)
        triggers = {"@", "#"}
        for wrap in factories:
            provider = wrap(provider)
            if not all(callable(getattr(provider, name, None)) for name in ("get_suggestions", "apply_completion")):
                raise ValueError("Autocomplete provider needs get_suggestions and apply_completion")
            for char in getattr(provider, "trigger_characters", ()):
                if isinstance(char, str) and len(char) == 1 and ord(char) <= 0xffff and not char.isspace() and char not in "/\ufeff":
                    triggers.add(char)
        symbols = re.escape("".join(sorted(triggers)))
        self.trigger = re.compile(rf'(?:^|[{_SEPARATORS}])[(\[{{<\x60]*(?:@"[^"]*|[{symbols}][^{_SEPARATORS}]*)\Z')
        if not self.factories:
            self._attach()
        self.cancel()
        self.provider, self.factories = provider, factories

    def _attach(self):
        self.prompt.complete_while_typing = False
        self.buffer.complete_state = None
        self.buffer.on_text_changed += self._changed
        self.buffer.on_cursor_position_changed += self._changed
        original_apply = self.buffer.apply_completion
        def apply(item):
            if isinstance(self.buffer.complete_state, SuggestionMenu):
                return self._accept(item)
            return original_apply(item)
        self.buffer.apply_completion = apply
        keys = self.prompt.key_bindings
        menu = Condition(lambda: isinstance(self.buffer.complete_state, SuggestionMenu))

        @keys.add("tab")
        def tab(event):
            if menu():
                self._accept(self.buffer.complete_state.current_completion)
            else:
                self.request(explicit=True)

        @keys.add("escape", filter=menu)
        def dismiss(event):
            self.cancel()

        @keys.add("up", filter=menu)
        @keys.add("down", filter=menu)
        @keys.add("left", filter=menu)
        @keys.add("right", filter=menu)
        def move(event):
            state = self.buffer.complete_state
            delta = -1 if event.key_sequence[-1].key in ("up", "left") else 1
            state.go_to_index((state.complete_index + delta) % len(state.completions))

    def _changed(self, buffer):
        if not self.applying and self.prompt.app.is_running and not self.prompt.app.is_done:
            self.request()

    def cancel(self):
        self.menu_force = None
        if self.signal is not None:
            self.signal.set()
            self.signal = None
        if self.task is not None:
            if self.task is not asyncio.current_task():
                self.task.cancel()
            self.task = None
        if isinstance(self.buffer.complete_state, SuggestionMenu):
            self.buffer.complete_state = None
            self.prompt.app.invalidate()

    def request(self, *, explicit=False):
        previous_mode = self.menu_force
        self.cancel()
        document = self.buffer.document
        before = document.current_line_before_cursor
        slash = document.cursor_position_row == 0 and before.lstrip().startswith("/")
        force = not (slash and " " not in before.lstrip()) if explicit else bool(previous_mode)
        if not explicit and previous_mode is None and not slash and not self.trigger.search(before):
            return
        self.menu_force = previous_mode
        signal = self.signal = asyncio.Event()
        self.task = self.prompt.app.create_background_task(self._query(document, signal, force=force, explicit=explicit,
                                                                     debounce=not (explicit or force or slash)))

    async def _query(self, document, signal, *, force, explicit, debounce):
        try:
            gate = getattr(self.provider, "should_trigger_file_completion", None)
            if force and gate and not gate(document):
                return
            if debounce:
                await asyncio.sleep(0.020)
            async with self.query_lock:
                items = self.provider.get_suggestions(document, force=force, signal=signal)
                if isawaitable(items):
                    items = await items
            if signal.is_set() or self.buffer.document != document:
                return
            items = list(items or ())
            if not items:
                return
            if not all(isinstance(item, Completion) and -document.cursor_position <= item.start_position <= 0
                       for item in items):
                raise ValueError("Expected Completion items with a replacement range before the cursor")
            if explicit and force and len(items) == 1:
                self._accept(items[0])
            else:
                self.menu_force = force
                self.buffer.complete_state = SuggestionMenu.from_items(document, items)
                self.buffer.on_completions_changed.fire()
                self.prompt.app.invalidate()
        except Exception as error:
            if not signal.is_set():
                print(f"Autocomplete: {error}", flush=True)
        finally:
            if self.signal is signal:
                self.task = self.signal = None
                if not isinstance(self.buffer.complete_state, SuggestionMenu):
                    self.menu_force = None

    def _accept(self, item):
        document = self.buffer.document
        self.cancel()
        try:
            updated = self.provider.apply_completion(document, item)
            if not isinstance(updated, Document):
                raise ValueError("apply_completion must return a Document")
            self.applying = True
            self.buffer.save_to_undo_stack()
            self.buffer.document = updated
            return True
        except Exception as error:
            print(f"Autocomplete: {error}", flush=True)
        finally:
            self.applying = False
