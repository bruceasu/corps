"""Synchronous Python extension dialogs, scoped to the calling session thread."""

from contextlib import contextmanager
from contextvars import ContextVar


_display = ContextVar("corps_extension_display", default=None)


@contextmanager
def use_extension_ui(display):
    token = _display.set(display)
    try:
        yield
    finally:
        _display.reset(token)


class ExtensionUI:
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

    def notify(self, message, level=None):
        if level not in (None, "info", "warning", "error"):
            raise ValueError("Unknown notification level")
        self._request("notify", {"message": message, **({"notifyType": level} if level else {})})
