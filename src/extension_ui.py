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

    def _request(self, method, fields, timeout=None):
        if timeout is not None:
            if type(timeout) is not int or not 0 <= timeout <= 2_147_483_647:
                raise ValueError("Dialog timeout must be a non-negative integer in milliseconds")
            fields["timeout"] = timeout
        display = _display.get()
        return display({"method": method, **fields}) if display else None

    def confirm(self, title, message, *, timeout=None):
        return self._request("confirm", {"title": title, "message": message}, timeout) is True

    def select(self, title, options, *, timeout=None):
        options = list(options)
        if not options or not all(isinstance(item, str) for item in options):
            raise ValueError("Provide at least one text option")
        value = self._request("select", {"title": title, "options": options}, timeout)
        return value if value in options else None

    def input(self, title, placeholder="", *, timeout=None):
        return self._request("input", {"title": title, "placeholder": placeholder}, timeout)

    def editor(self, title, prefill="", *, timeout=None):
        return self._request("editor", {"title": title, "prefill": prefill}, timeout)

    def notify(self, message, level="info"):
        if level not in ("info", "warning", "error"):
            raise ValueError("Unknown notification level")
        self._request("notify", {"message": message, "notifyType": level})
