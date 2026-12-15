"""Run an extension component on the terminal that owns the chat prompt."""

import asyncio
from inspect import isawaitable
from threading import get_ident

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    ConditionalContainer, Float, FloatContainer, FormattedTextControl, HSplit, Layout, Window, to_container,
)
from prompt_toolkit.layout.layout import walk

from .terminal_input import attach_application_input


class CustomOverlay:
    def __init__(self, app, layer, container, fallback):
        self._app = app
        self._layer = layer
        self._container = container
        self._fallback = fallback
        self._hidden = False
        self._removed = False

    def hide(self):
        if not self._removed:
            self.unfocus()
            self._layer.floats.clear()
            self._removed = True
            self._app.invalidate()

    def set_hidden(self, hidden):
        if self._removed:
            return
        if hidden:
            self.unfocus()
        self._hidden = hidden
        self._app.invalidate()

    def is_hidden(self):
        return self._hidden or self._removed

    def focus(self):
        if not self.is_hidden():
            _focus_component(self._app.layout, self._container, self._fallback)
            self._app.invalidate()

    def unfocus(self):
        if self.is_focused():
            self._app.layout.focus(self._fallback)
            self._app.invalidate()

    def is_focused(self):
        return not self.is_hidden() and self._app.layout.has_focus(self._container)

    def get_bounds(self):
        screen = self._app.renderer.last_rendered_screen
        if self.is_hidden() or screen is None:
            return None
        positions = screen.visible_windows_to_write_positions
        boxes = [positions[window] for window in walk(self._container)
                 if isinstance(window, Window) and window in positions]
        if not boxes:
            return None
        left = min(box.xpos for box in boxes)
        top = min(box.ypos for box in boxes)
        return {"row": top, "col": left, "width": max(box.xpos + box.width for box in boxes) - left,
                "height": max(box.ypos + box.height for box in boxes) - top}


def _focus_component(layout, container, fallback):
    window = next((window for window in walk(container, skip_hidden=True)
                   if isinstance(window, Window) and window.content.is_focusable()), fallback)
    layout.focus(window)


async def show_custom(fields, view):
    loop = asyncio.get_running_loop()
    owner = get_ident()
    result = loop.create_future()
    keys = KeyBindings()
    fallback = Window(FormattedTextControl("", focusable=True), height=0)
    prompt = view.prompt
    app = Application(layout=Layout(fallback), key_bindings=keys, style=prompt.style,
                      input=prompt.input, output=prompt.output, erase_when_done=True,
                      full_screen=fields["overlay"])
    app.timeoutlen = 0.15

    def finish(value):
        if result.done():
            return
        result.set_result(value)
        if app.is_running and app.future is not None and not app.future.done():
            app.exit(result=value)

    def done(value=None):
        if get_ident() == owner:
            finish(value)
        elif not loop.is_closed():
            loop.call_soon_threadsafe(finish, value)

    @keys.add("escape")
    @keys.add("c-c")
    @keys.add("c-d")
    def cancel(event):
        done()

    component = handle = None
    slot = view.editor_slot
    saved_content = slot.content
    try:
        component = fields["factory"](app, view.theme, keys, done)
        if isawaitable(component):
            factory = asyncio.ensure_future(component)
            component = None
            try:
                await asyncio.wait((factory, result), return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not factory.done():
                    factory.cancel()
                outcome, = await asyncio.gather(factory, return_exceptions=True)
                if not isinstance(outcome, BaseException):
                    component = outcome
            if not result.done():
                component = factory.result()
        if result.done():
            return result.result()
        container = to_container(component)
        root = HSplit([prompt.layout.container, fallback])
        if fields["overlay"]:
            options = fields["overlay_options"]
            options = dict((options() if callable(options) else options) or {})
            capture = not options.pop("non_capturing", False)
            options.setdefault("allow_cover_cursor", True)
            layer = FloatContainer(root, [])
            handle = CustomOverlay(app, layer, container, fallback)
            visible = ConditionalContainer(container, Condition(lambda: not handle.is_hidden()))
            layer.floats.append(Float(visible, **options))
            root = layer
        else:
            slot.content = container
            capture = True
        app.layout = Layout(root, focused_element=fallback)
        if capture:
            _focus_component(app.layout, container, fallback)
        attach_application_input(app, view.input_listeners)
        view.dialog_app = app

        def ready():
            if handle is not None and fields["on_handle"] is not None:
                fields["on_handle"](handle)

        return await app.run_async(pre_run=ready)
    finally:
        if not result.done():
            result.cancel()
        view.dialog_app = None
        slot.content = saved_content
        if handle is not None:
            handle.hide()
        dispose = getattr(component, "dispose", None)
        if dispose:
            try:
                dispose()
            except Exception as error:
                loop.call_exception_handler({"message": "Failed to dispose custom extension UI", "exception": error})
