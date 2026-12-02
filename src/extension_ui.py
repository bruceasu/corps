"""Python extension UI, scoped to the calling session thread."""

from contextlib import contextmanager
from contextvars import ContextVar
from inspect import iscoroutine
from math import isfinite
from themes import builtin_theme


_display = ContextVar("corps_extension_display", default=None)
DIALOG_METHODS = frozenset(("select", "confirm", "input", "editor", "custom"))


@contextmanager
def use_extension_ui(display):
    token = _display.set(display)
    try:
        yield
    finally:
        _display.reset(token)


class _InputSubscription:
    def __init__(self, handler):
        self._handler = handler

    @property
    def callback(self):
        if isinstance(self._handler, _InputSubscription):
            return self._handler.callback
        return self._handler

    def remove(self):
        self._handler = None


class TerminalInputListeners:
    def __init__(self, declarations=None):
        self._entries = []
        if declarations is not None:
            self._entries = [_InputSubscription(entry) for entry in declarations._entries if entry.callback is not None]
        self._dispatching = 0

    def __bool__(self):
        return any(entry.callback is not None for entry in self._entries)

    def add(self, handler):
        if not self._dispatching:
            self._entries[:] = [entry for entry in self._entries if entry.callback is not None]
        for entry in self._entries:
            if entry.callback is handler:
                return entry.remove
        entry = _InputSubscription(handler)
        self._entries.append(entry)
        return entry.remove

    def dispatch(self, data):
        self._dispatching += 1
        try:
            for entry in self._entries:
                handler = entry.callback
                if handler is None:
                    continue
                try:
                    result = handler(data)
                    if result is None:
                        continue
                    if iscoroutine(result):
                        result.close()
                        raise ValueError("Terminal input listeners must return synchronously")
                    if not isinstance(result, dict) or not isinstance(result.get("consume", False), bool):
                        raise ValueError("Expected None or a dict with optional consume and data fields")
                    if result.get("consume"):
                        return ""
                    if "data" in result:
                        if not isinstance(result["data"], str):
                            raise ValueError("Replacement terminal input must be text")
                        data = result["data"]
                except Exception as error:
                    entry.remove()
                    print(f"Terminal input listener disabled: {error}", flush=True)
            return data
        finally:
            self._dispatching -= 1

    def clear(self):
        for entry in self._entries:
            entry.remove()
        self._entries.clear()


class ExtensionUI:
    def __init__(self, configured_theme=None):
        self._configured_theme = configured_theme
        self._setup_factories = None
        self._setup_inputs = None
        self._setup_editor = None

    @contextmanager
    def collecting_terminal_setup(self, factories, inputs, editor):
        self._setup_factories = factories
        self._setup_inputs = inputs
        self._setup_editor = editor
        try:
            yield
        finally:
            self._setup_factories = None
            self._setup_inputs = None
            self._setup_editor = None

    @property
    def available(self):
        return _display.get() is not None

    def _request(self, method, fields, timeout=None, signal=None):
        if timeout is not None:
            if type(timeout) is not int or not 0 <= timeout <= 2_147_483_647:
                raise ValueError("Dialog timeout must be a non-negative integer in milliseconds")
            fields["timeout"] = timeout
        if signal is not None:
            if signal.is_set():
                return None
            fields["signal"] = signal
        display = _display.get()
        return display({"method": method, **fields}) if display else None

    def confirm(self, title, message, *, timeout=None, signal=None):
        return self._request("confirm", {"title": title, "message": message}, timeout, signal) is True

    def select(self, title, options, *, timeout=None, signal=None):
        options = list(options)
        if not options or not all(isinstance(item, str) for item in options):
            raise ValueError("Provide at least one text option")
        value = self._request("select", {"title": title, "options": options}, timeout, signal)
        return value if value in options else None

    def input(self, title, placeholder=None, *, timeout=None, signal=None):
        fields = {"title": title}
        if placeholder is not None:
            fields["placeholder"] = placeholder
        return self._request("input", fields, timeout, signal)

    def editor(self, title, prefill=None, *, timeout=None):
        fields = {"title": title}
        if prefill is not None:
            fields["prefill"] = prefill
        return self._request("editor", fields, timeout)

    def custom(self, factory, *, overlay=False, overlay_options=None, on_handle=None, timeout=None, signal=None):
        if not callable(factory):
            raise ValueError("Custom UI requires a component factory")
        if not isinstance(overlay, bool):
            raise ValueError("Custom UI overlay requires True or False")
        if overlay_options is not None and not isinstance(overlay_options, dict) and not callable(overlay_options):
            raise ValueError("Overlay options require a dictionary or a callable")
        if on_handle is not None and not callable(on_handle):
            raise ValueError("Overlay handle callback must be callable")
        return self._request("custom", {"factory": factory, "overlay": overlay,
                                       "overlay_options": overlay_options, "on_handle": on_handle}, timeout, signal)

    def notify(self, message, level=None):
        if level not in (None, "info", "warning", "error"):
            raise ValueError("Unknown notification level")
        self._request("notify", {"message": message, **({"notifyType": level} if level else {})})

    def set_status(self, key: str, text: str | None = None):
        fields = {"statusKey": key}
        if text is not None:
            fields["statusText"] = text
        self._request("setStatus", fields)

    def set_working_message(self, message: str | None = None):
        if message is not None and not isinstance(message, str):
            raise ValueError("Working message must be text")
        self._request("setWorkingMessage", {} if message is None else {"message": message})

    def set_hidden_thinking_label(self, label: str | None = None):
        if label is not None and not isinstance(label, str):
            raise ValueError("Hidden thinking label must be text")
        self._request("setHiddenThinkingLabel", {} if label is None else {"label": label})

    def set_working_visible(self, visible: bool):
        if not isinstance(visible, bool):
            raise ValueError("Working visibility requires True or False")
        self._request("setWorkingVisible", {"visible": visible})

    def set_working_indicator(self, frames=None, *, interval_ms=None):
        fields = {}
        if frames is not None:
            if not isinstance(frames, (list, tuple)) or not all(isinstance(frame, str) for frame in frames):
                raise ValueError("Working indicator frames must be a list of strings")
            fields["frames"] = list(frames)
        if interval_ms is not None:
            if type(interval_ms) not in (int, float) or (type(interval_ms) is float and not isfinite(interval_ms)):
                raise ValueError("Working indicator interval must be a finite number of milliseconds")
            fields["intervalMs"] = interval_ms
        self._request("setWorkingIndicator", fields)

    def set_widget(self, key: str, content=None, *, placement=None):
        fields = {"widgetKey": key}
        if placement is not None:
            if placement not in ("aboveEditor", "belowEditor"):
                raise ValueError("Widget placement must be aboveEditor or belowEditor")
            fields["widgetPlacement"] = placement
        if callable(content):
            fields["widgetFactory"] = content
        elif content is not None:
            if not isinstance(content, (list, tuple)) or not all(isinstance(line, str) for line in content):
                raise ValueError("Provide widget text lines or a component factory")
            fields["widgetLines"] = list(content)
        self._request("setWidget", fields)

    def set_title(self, title: str):
        self._request("setTitle", {"title": title})

    def set_header(self, factory=None):
        if factory is not None and not callable(factory):
            raise ValueError("Header requires a component factory")
        self._request("setHeader", {"factory": factory})

    def set_footer(self, factory=None):
        if factory is not None and not callable(factory):
            raise ValueError("Footer requires a component factory")
        self._request("setFooter", {"factory": factory})

    def set_editor_text(self, text: str):
        self._request("set_editor_text", {"text": text})

    def set_editor_component(self, factory=None):
        if factory is not None and not callable(factory):
            raise ValueError("Editor requires a component factory")
        if self._setup_editor is not None:
            self._setup_editor[:] = [factory]
        else:
            self._request("setEditorComponent", {"factory": factory})

    def get_editor_component(self):
        return self._request("getEditorComponent", {})

    def add_autocomplete_provider(self, factory):
        if not callable(factory):
            raise ValueError("Autocomplete requires a provider factory")
        if self._setup_factories is not None:
            self._setup_factories.append(factory)
        else:
            self._request("addAutocompleteProvider", {"factory": factory})

    def on_terminal_input(self, handler):
        if not callable(handler):
            raise ValueError("Terminal input requires a callable handler")
        if self._setup_inputs is not None:
            return self._setup_inputs.add(handler)
        remove = self._request("onTerminalInput", {"handler": handler})
        return remove if callable(remove) else lambda: None

    def get_editor_text(self) -> str:
        value = self._request("getEditorText", {})
        return value if isinstance(value, str) else ""

    def paste_to_editor(self, text: str):
        self._request("pasteToEditor", {"text": text})

    def get_tools_expanded(self) -> bool:
        return self._request("getToolsExpanded", {}) is True

    def get_all_themes(self):
        return self._request("getAllThemes", {}) or []

    @property
    def theme(self):
        current = self._request("getCurrentTheme", {})
        if current is not None:
            return current
        return self._configured_theme() if self._configured_theme else builtin_theme("system")

    def get_theme(self, name: str):
        return self._request("getTheme", {"name": name})

    def set_theme(self, theme_or_name):
        return self._request("setTheme", {"theme": theme_or_name}) or {"success": False, "error": "UI not available"}

    def set_tools_expanded(self, expanded: bool):
        if not isinstance(expanded, bool):
            raise ValueError("Tool output expansion requires True or False")
        self._request("setToolsExpanded", {"expanded": expanded})
