"""Keep terminal input live while one worker advances the conversation."""

import asyncio
from functools import lru_cache
from math import ceil
from threading import get_ident

from prompt_toolkit import PromptSession
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.application.current import set_app
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, is_done
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, FormattedTextControl, HSplit, Window, to_container
from prompt_toolkit.layout.containers import DynamicContainer
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.layout import walk
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.search import stop_search
from prompt_toolkit.styles import DynamicStyle, Style
from prompt_toolkit.utils import is_dumb_terminal

from _runtime.turn_control import TurnControl
from extension_ui import DIALOG_METHODS, TerminalInputListeners, use_extension_ui
from .terminal_autocomplete import TerminalAutocomplete
from .terminal_custom import show_custom
from .terminal_draft import DraftPastes, normalize_text
from .terminal_footer import FooterData
from .terminal_indicator import WorkingIndicator
from .terminal_input import attach_terminal_input
from .terminal_thinking import TerminalThinking
from .terminal_tools import ToolOutputHistory


def _dialog_choices(keys, options, confirm):
    selected = 1 if confirm else 0

    def highlighted(text):
        index = selected
        if text and all(key in "jk" for key in text):
            for key in text:
                index = min(len(options) - 1, index + 1) if key == "j" else max(0, index - 1)
        return index

    @keys.add("up")
    @keys.add("down")
    def move(event):
        nonlocal selected
        index = highlighted(event.current_buffer.text)
        step = 1 if event.key_sequence[-1].key == "down" else -1
        selected = max(0, min(len(options) - 1, index + step))
        event.current_buffer.text = ""

    def choose(text):
        typed = text.strip()
        if confirm and typed.casefold() in ("y", "yes", "n", "no"):
            value = typed.casefold() in ("y", "yes")
        elif not confirm and typed.isascii() and typed.isdigit() and len(typed) <= 8 and 1 <= int(typed) <= len(options):
            value = options[int(typed) - 1]
        elif not confirm and text in options:
            value = text
        elif not typed or all(key in "jk" for key in typed):
            value = options[highlighted(typed)]
            if confirm:
                value = value == "Yes"
        else:
            value = False if confirm else None
        return value

    def menu(text):
        index = highlighted(text)
        first = max(0, min(index - 3, len(options) - 7))
        return "\n".join(f"{'>' if i == index else ' '} {i + 1}. {options[i]}" for i in range(first, min(first + 7, len(options))))

    return menu, choose


def bind_editor_newlines(keys):
    @keys.add("c-j")
    @keys.add("escape", "[", "1", "3", ";", "2", "u")
    @keys.add("escape", "[", "1", "3", ";", "2", "~")
    def newline(event):
        event.current_buffer.insert_text("\n")


async def edit_in_external_editor(event):
    buffer = event.current_buffer
    await buffer.open_in_editor()
    document = buffer.document
    def normalize(text):
        return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    text = normalize(document.text)
    if text != document.text:
        buffer.document = Document(text, len(normalize(document.text_before_cursor)))


async def _read_until_cancelled(read, cancelled):
    task = asyncio.create_task(read)
    try:
        while not cancelled():
            done, _ = await asyncio.wait([task], timeout=0.05)
            if done:
                return None if cancelled() else task.result()
        return None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _prompt_color(value):
    try:
        from rich.color import Color, ColorType
    except ImportError:
        return value if value.startswith("#") else "default"
    color = Color.parse(value)
    if color.is_default:
        return "default"
    if color.type == ColorType.STANDARD:
        return ("ansiblack", "ansired", "ansigreen", "ansiyellow", "ansiblue", "ansimagenta",
                "ansicyan", "ansiwhite", "ansibrightblack", "ansibrightred", "ansibrightgreen",
                "ansibrightyellow", "ansibrightblue", "ansibrightmagenta", "ansibrightcyan",
                "ansibrightwhite")[color.number]
    return color.get_truecolor().hex


@lru_cache(maxsize=8)
def _prompt_style(accent, muted, thinking):
    return Style.from_dict({"prompt": _prompt_color(accent), "prompt-continuation": _prompt_color(muted),
                            "bottom-toolbar": _prompt_color(muted), "working.frame": _prompt_color(accent),
                            "working.message": _prompt_color(muted), "thinking": "italic " + _prompt_color(thinking)})


class TerminalExtensionView:
    def __init__(self, prompt, cli, thinking=None):
        self.prompt = prompt
        self.cli = cli
        self.theme = cli.theme
        self.tool_history = ToolOutputHistory(cli)
        resources = getattr(cli, "resources", None)
        self.input_listeners = TerminalInputListeners(resources.terminal_input_listeners if resources else None)
        self.thinking = thinking or TerminalThinking(cli, self.invalidate)
        self.thinking.invalidate = self.invalidate
        self.dialog_app = None
        self.statuses = {}
        self.widgets = {}
        self.bars = {}
        self.header = HSplit([])
        self.footer = HSplit([])
        self.footer_data = None
        self.panels = {placement: HSplit([]) for placement in ("aboveEditor", "belowEditor")}
        self.title_set = False
        self.working = WorkingIndicator(self.invalidate)
        self.default_editor = prompt.layout.current_window
        self.editor_window = self.default_editor
        self.editor_container = self.default_editor
        self.editor_component = None
        self.editor_factory = None
        self.switching_editor = False
        self.editor_slot = next(container for container in prompt.layout.walk()
                                if isinstance(container, ConditionalContainer) and container.content is self.default_editor)
        self.editor_slot.content = DynamicContainer(lambda: self.editor_container)
        self.attach(prompt)

    def set_editor(self, factory):
        if self.switching_editor:
            raise RuntimeError("Cannot replace the editor while its factory or dispose method is running")
        self.switching_editor = True
        try:
            self._replace_editor(factory)
        finally:
            self.switching_editor = False

    def _replace_editor(self, factory):
        layout = self.prompt.layout
        component = None
        container = window = self.default_editor
        if factory is not None:
            component = factory(self.prompt.app, self.theme, self.default_editor)
            try:
                container = to_container(component)
                windows = [node for node in walk(container)
                           if isinstance(node, Window) and isinstance(node.content, BufferControl)
                           and node.content.buffer is self.prompt.default_buffer and node.content.is_focusable()]
                if len(windows) != 1:
                    raise ValueError("Custom editor must contain exactly one window using the chat buffer")
                window = windows[0]
            except Exception:
                if component is not self.editor_component:
                    self._dispose_editor(component)
                raise

        previous = self.editor_component
        if (layout.search_target_buffer_control is self.editor_window.content
                and window.content is not self.editor_window.content):
            with set_app(self.prompt.app):
                stop_search()
        focused = layout.current_window is self.editor_window
        self.editor_factory = factory
        self.editor_component = component
        self.editor_container = container
        self.editor_window = window
        layout.update_parents_relations()
        if focused:
            layout.focus(window)
        if previous is not component:
            self._dispose_editor(previous)
        self.invalidate()

    @staticmethod
    def _dispose_editor(component):
        dispose = getattr(component, "dispose", None)
        if dispose:
            try:
                dispose()
            except Exception as error:
                asyncio.get_running_loop().call_exception_handler(
                    {"message": "Failed to dispose extension editor", "exception": error})

    def attach(self, prompt):
        attach_terminal_input(prompt, self.input_listeners)
        prompt.style = DynamicStyle(lambda: _prompt_style(self.theme["accent"], self.theme.get("muted", self.theme["accent"]),
                                                          self.theme.get("thinkingText", self.theme["accent"])))
        above, below = self.panels["aboveEditor"], self.panels["belowEditor"]
        def status_line():
            return " ".join(" ".join(value.split()) for _, value in sorted(self.statuses.items()))
        status = Window(FormattedTextControl(status_line),
                        height=1, style="class:bottom-toolbar")
        prompt.layout.container = HSplit([
            ConditionalContainer(self.header, ~is_done & Condition(lambda: bool(self.header.children))),
            self.tool_history.attach(prompt),
            self.thinking.attach(prompt),
            ConditionalContainer(Window(FormattedTextControl(self.working.render), height=1),
                                 ~is_done & Condition(lambda: self.working.shown)),
            ConditionalContainer(above, ~is_done & Condition(lambda: bool(above.children))),
            prompt.layout.container,
            ConditionalContainer(below, ~is_done & Condition(lambda: bool(below.children))),
            ConditionalContainer(self.footer, ~is_done & Condition(lambda: bool(self.footer.children))),
            ConditionalContainer(status, ~is_done & Condition(lambda: bool(self.statuses) and not self.footer.children)),
        ])

    def header_expanded(self, expanded):
        setter = getattr(self.bars.get("header"), "set_expanded", None)
        if setter:
            setter(expanded)

    def set_bar(self, name, factory):
        panel = self.header if name == "header" else self.footer
        panel.children.clear()
        previous = self.bars.pop(name, None)
        old_data = self.footer_data if name == "footer" else None
        if old_data:
            self.footer_data = None
        try:
            dispose = getattr(previous, "dispose", None)
            if dispose:
                dispose()
        finally:
            if old_data:
                old_data._close()
            self.invalidate()
        if factory is None or name in self.bars:
            return
        component = None
        data = FooterData(self.cli, self.statuses, self.invalidate) if name == "footer" else None
        try:
            if data is not None:
                component = factory(self.prompt.app, self.theme, data)
            else:
                component = factory(self.prompt.app, self.theme)
                setter = getattr(component, "set_expanded", None)
                if setter:
                    setter(self.cli.tool_output_expanded)
            if name not in self.bars:
                panel.children.append(to_container(component))
                self.bars[name] = component
                if data is not None:
                    self.footer_data = data
        finally:
            if component is None or self.bars.get(name) is not component:
                if data is not None:
                    data._close()
                dispose = getattr(component, "dispose", None)
                if dispose:
                    dispose()
        self.invalidate()

    def set_widget(self, fields, theme):
        key = fields["widgetKey"]
        self.remove_widget(key)
        component = None
        if "widgetFactory" in fields:
            component = fields["widgetFactory"](self.prompt.app, theme)
        elif "widgetLines" in fields:
            lines = fields["widgetLines"]
            visible = lines[:10]
            if len(lines) > 10:
                visible.append("... (widget truncated)")
            if visible:
                component = Window(FormattedTextControl("\n".join(visible)), dont_extend_height=True, wrap_lines=True)

        container = to_container(component) if component is not None else None
        if container is not None:
            panel = self.panels[fields.get("widgetPlacement", "aboveEditor")]
            panel.children.append(container)
            self.widgets[key] = (panel, container, component)

    def remove_widget(self, key):
        previous = self.widgets.pop(key, None)
        if previous is not None:
            panel, container, component = previous
            panel.children.remove(container)
            dispose = getattr(component, "dispose", None)
            if dispose:
                dispose()

    def reset(self):
        self.input_listeners.clear()
        self.working.set_active(False)
        self.set_editor(None)
        for name in list(self.bars):
            try:
                self.set_bar(name, None)
            except Exception as error:
                asyncio.get_running_loop().call_exception_handler(
                    {"message": f"Failed to dispose extension {name}", "exception": error})
        for key in list(self.widgets):
            self.remove_widget(key)
        self.statuses.clear()
        if self.title_set:
            self.prompt.output.clear_title()
            self.prompt.output.flush()
            self.title_set = False

    def update(self, fields, theme):
        method = fields["method"]
        if method == "setStatus":
            key = fields["statusKey"]
            if "statusText" in fields:
                self.statuses[key] = fields["statusText"]
            else:
                self.statuses.pop(key, None)
        elif method == "setWidget":
            self.set_widget(fields, theme)
        elif method == "setTitle":
            self.prompt.output.set_title("".join(ch for ch in fields["title"] if ch.isprintable()))
            self.prompt.output.flush()
            self.title_set = True
        elif method == "setWorkingMessage":
            self.working.set_message(fields.get("message"))
            return
        elif method == "setWorkingVisible":
            self.working.set_visible(fields["visible"])
            return
        elif method == "setWorkingIndicator":
            self.working.set_indicator(fields.get("frames"), fields.get("intervalMs"))
            return
        self.invalidate()

    def invalidate(self):
        self.prompt.app.invalidate()
        dialog = self.dialog_app
        if dialog is not None:
            dialog.invalidate()


async def terminal_dialog(fields, *, stopped=None, view=None):
    method = fields["method"]
    if method == "notify":
        print(fields["message"], flush=True)
        return
    signal = fields.get("signal")
    def cancelled():
        return (signal is not None and signal.is_set()) or (stopped is not None and stopped())

    if cancelled():
        return None
    if method == "custom":
        if view is None:
            return None
        timeout = fields.get("timeout")
        read = show_custom(fields, view)
        if signal is not None or stopped is not None:
            read = _read_until_cancelled(read, cancelled)
        try:
            return await asyncio.wait_for(read, timeout / 1000 if timeout else None)
        except (EOFError, KeyboardInterrupt, asyncio.TimeoutError):
            return None
    keys = KeyBindings()

    @keys.add("escape")
    @keys.add("c-c")
    def cancel(event):
        event.app.exit(result=None)

    label = fields["title"]
    choose = None
    if method in ("select", "confirm"):
        confirm = method == "confirm"
        if confirm:
            label += "\n" + fields["message"]
        options = ["Yes", "No"] if confirm else fields["options"]
        menu, choose = _dialog_choices(keys, options, confirm)
        if confirm:
            label += " [y/N]"
        title = label
        if is_dumb_terminal():
            label = title + "\n" + "\n".join(f"{i}. {item}" for i, item in enumerate(options, 1)) + "\n> "
        else:
            def choice_prompt():
                return title + "\n" + menu(prompt.default_buffer.text) + "\n↑/↓ select · Enter accept · Esc cancel\n> "
            label = choice_prompt
    else:
        @keys.add("enter")
        def submit(event):
            event.app.exit(result=event.current_buffer.text)

        if method == "editor":
            bind_editor_newlines(keys)
            @keys.add("escape", "enter")
            def newline(event):
                event.current_buffer.insert_text("\n")

            keys.add("c-g")(edit_in_external_editor)
            label += "\nCtrl+J newline · Enter submit · Esc cancel"
        label += "\n> "
    timeout = fields.get("timeout")
    deadline = asyncio.get_running_loop().time() + timeout / 1000 if timeout else None
    def remaining():
        return f"{max(0, ceil(deadline - asyncio.get_running_loop().time()))}s"
    prompt = PromptSession(multiline=method == "editor", key_bindings=keys,
                           rprompt=remaining if timeout else None, refresh_interval=0.25 if timeout else 0)
    prompt.app.timeoutlen = 0.15
    if view is not None:
        view.attach(prompt)
        view.dialog_app = prompt.app
    try:
        read = prompt.prompt_async(label, default=fields.get("prefill", ""),
                                   placeholder=fields.get("placeholder", ""))
        if signal is not None or stopped is not None:
            read = _read_until_cancelled(read, cancelled)
        value = await asyncio.wait_for(read, timeout / 1000 if timeout else None)
        return choose(value) if choose and value is not None else value
    except (EOFError, KeyboardInterrupt, asyncio.TimeoutError):
        return None
    finally:
        if view is not None:
            view.dialog_app = None


async def run_terminal(cli):
    pastes = DraftPastes()
    prompt = cli._prompt_session(pastes)
    view = TerminalExtensionView(prompt, cli)
    autocomplete = TerminalAutocomplete(prompt)
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    reader = None
    worker = None
    control = None
    dialog = None
    dialog_lock = asyncio.Lock()
    resume_draft = None
    reader_draft = ""
    reading_chat = False
    closing = False

    async def read_chat():
        nonlocal reading_chat
        reading_chat = True
        def on_ready():
            # Signal providers before PromptSession waits for their background tasks to exit.
            prompt.app.future.add_done_callback(lambda _: autocomplete.cancel())
        try:
            return await prompt.prompt_async(lambda: "" if view.header.children else cli._build_prompt_label(),
                                             default=reader_draft, pre_run=on_ready)
        finally:
            reading_chat = False
            autocomplete.cancel()

    def install_extension_editor():
        if cli.resources:
            for factory in cli.resources.autocomplete_factories:
                try:
                    autocomplete.add(factory)
                except Exception as error:
                    print(f"Autocomplete: {error}", flush=True)
            if cli.resources.editor_factory:
                try:
                    view.set_editor(cli.resources.editor_factory[0])
                except Exception as error:
                    print(f"Editor: {error}", flush=True)

    def update_display(fields):
        nonlocal resume_draft, reader_draft
        if closing or (control is not None and control.stop.is_set()):
            return
        method = fields["method"]
        if method == "onTerminalInput":
            return view.input_listeners.add(fields["handler"])
        if method == "setHiddenThinkingLabel":
            return view.thinking.set_label(fields.get("label"))
        if method == "addAutocompleteProvider":
            return autocomplete.add(fields["factory"])
        if method == "setEditorComponent":
            return view.set_editor(fields["factory"])
        if method == "getEditorComponent":
            return view.editor_factory
        if method in ("setHeader", "setFooter"):
            return view.set_bar("header" if method == "setHeader" else "footer", fields["factory"])
        if method == "getAllThemes":
            return cli.resources.all_themes() if cli.resources else []
        if method == "getCurrentTheme":
            return cli.theme.copy()
        if method == "getTheme":
            try:
                return cli.resources.theme(fields["name"]) if cli.resources else None
            except (ValueError, OSError):
                return None
        if method == "setTheme":
            result = cli.apply_theme(fields["theme"], persist=True)
            view.invalidate()
            return result
        if method == "getToolsExpanded":
            return cli.tool_output_expanded
        if method == "setToolsExpanded":
            cli.set_tools_expanded(fields["expanded"])
        elif method in ("setStatus", "setWidget", "setTitle", "setWorkingMessage", "setWorkingVisible", "setWorkingIndicator"):
            view.update(fields, cli.theme)
        elif method in ("getEditorText", "pasteToEditor", "set_editor_text"):
            pending = reader is not None and not reader.done() and not prompt.app.is_done and dialog is None
            buffer = prompt.default_buffer if pending and reading_chat else None
            if buffer is not None:
                if method != "getEditorText":
                    buffer.cancel_completion()
                draft = buffer.document
            else:
                draft = reader_draft if pending else resume_draft
                if draft is None:
                    draft = cli._next_draft
                    pastes.clear()
                if isinstance(draft, str):
                    draft = Document(draft)
            if method == "getEditorText":
                return pastes.expand(draft.text)
            if method == "pasteToEditor":
                updated = pastes.paste(draft, fields["text"])
            else:
                pastes.clear(buffer)
                updated = Document(normalize_text(fields["text"]))
            if buffer is not None:
                if buffer.text != updated.text:
                    buffer.save_to_undo_stack()
                buffer.document = updated
            elif pending:
                reader_draft = updated
            else:
                if resume_draft is None:
                    cli._next_draft = ""
                resume_draft = updated
        elif method == "notify":
            print(fields["message"], flush=True)

    async def handle_display(fields):
        nonlocal dialog, resume_draft
        if fields["method"] not in DIALOG_METHODS:
            return update_display(fields)
        async with dialog_lock:
            if closing or (control is not None and control.stop.is_set()):
                return None
            dialog = asyncio.current_task()
            try:
                if reader is not None and not reader.done():
                    # A suspended prompt can still flush pending Escape keys on Windows.
                    # Finish its input task before giving the same keyboard to the dialog.
                    if not prompt.app.is_done:
                        resume_draft = prompt.default_buffer.document if reading_chat else reader_draft
                        reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                return await terminal_dialog(fields, stopped=control.stop.is_set if control else None, view=view)
            except asyncio.CancelledError:
                return None
            finally:
                dialog = None

    def display(fields):
        if get_ident() == loop_thread:
            if fields["method"] in DIALOG_METHODS:
                raise RuntimeError("Open extension dialogs from a command or turn handler")
            return update_display(fields)
        return asyncio.run_coroutine_threadsafe(handle_display(fields), loop).result()

    def start(text):
        view.working.set_active(True)
        def confirm(action):
            if control.stop.is_set():
                return False
            if not cli.requires_confirmation(action):
                return True

            async def ask():
                return await run_in_terminal(lambda: cli.confirm_action(action), in_executor=True)

            accepted = asyncio.run_coroutine_threadsafe(ask(), loop).result()
            return accepted and not control.stop.is_set()

        return asyncio.create_task(asyncio.to_thread(cli._complete_turn, text, control, confirm))

    def attach_picker_input(picker):
        # The synchronous session picker reads on a worker thread. Run extensions on the UI loop.
        async def dispatch(data):
            return view.input_listeners.dispatch(data)
        attach_terminal_input(picker, view.input_listeners,
                              lambda data: asyncio.run_coroutine_threadsafe(dispatch(data), loop).result())

    with patch_stdout(), use_extension_ui(display):
        cli._refresh_tool_history = lambda: view.invalidate()
        cli._on_tools_expanded = lambda expanded: view.header_expanded(expanded)
        cli._terminal_thinking = view.thinking
        cli._attach_picker_input = attach_picker_input
        try:
            install_extension_editor()
            while True:
                if reader is None:
                    if dialog is not None:
                        await asyncio.wait({dialog})
                        continue
                    if resume_draft is not None:
                        reader_draft, resume_draft = resume_draft, None
                    else:
                        pastes.clear()
                        reader_draft, cli._next_draft = cli._next_draft, ""
                    reader = asyncio.create_task(read_chat())
                pending = {reader} if worker is None else {reader, worker}
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if reader in done:
                    if reader.cancelled():
                        reader = None
                        continue
                    try:
                        text = reader.result().strip()
                    except EOFError:
                        break
                    except KeyboardInterrupt:
                        text = "/abort"
                    reader = None
                    if text == "/exit":
                        break
                    if worker is None:
                        try:
                            expanded = cli._resource_prompt(text)
                        except ValueError as error:
                            print(f"Error: {error}")
                            continue
                    else:
                        expanded = None
                    if worker is not None:
                        if text == "/abort":
                            control.stop.set()
                            print("Stopping after the current operation settles…")
                        elif text == "/tools":
                            cli._cmd_tools("")
                        elif text.split(maxsplit=1)[:1] == ["/thinking"]:
                            try:
                                cli._cmd_thinking(text[len("/thinking"):])
                            except ValueError as error:
                                print(f"Error: {error}")
                        elif text.startswith(("/follow ", "/steer ")) or text and not text.startswith(("/", "!")):
                            followup = text.startswith("/follow ")
                            content = text.split(None, 1)[1] if text.startswith(("/follow ", "/steer ")) else text
                            if control.enqueue(content, followup=followup):
                                print("Queued after this turn." if followup else "Steering queued for the next model response.")
                            else:
                                cli._next_draft = content
                                print("Queue unavailable. The draft was kept.")
                        elif text:
                            print("This command is available after the active turn finishes.")
                    elif expanded is not None:
                        control = cli._turn_control = TurnControl()
                        worker = start(expanded)
                    elif text and text != "/abort":
                        if text.startswith(("/", "!")):
                            try:
                                name = text[1:].split(None, 1) if text.startswith("/") else []
                                reload_resources = bool(name and name[0].lower() == "reload")
                                if text.strip() == "/resume" or reload_resources or (name and cli.resources is not None
                                        and name[0] in cli.resources.commands and name[0] not in cli._builtin_commands):
                                    await asyncio.to_thread(cli._handle_command, text)
                                elif cli._handle_command(text):
                                    break
                                if view.footer_data and name and name[0].lower() in ("login", "logout", "set"):
                                    view.footer_data._model_settings_changed()
                                if reload_resources:
                                    view.reset()
                                    prompt = cli._prompt_session(pastes)
                                    view = TerminalExtensionView(prompt, cli, view.thinking)
                                    view.thinking.set_label(None)
                                    autocomplete = TerminalAutocomplete(prompt)
                                    install_extension_editor()
                            except Exception as error:
                                print(f"Error: {error}")
                        else:
                            control = cli._turn_control = TurnControl()
                            worker = start(text)
                if worker is not None and worker in done:
                    view.working.set_active(False)
                    view.thinking.finish()
                    try:
                        worker.result()
                    except Exception as error:
                        print(f"Error: {error}")
                        control.stop.set()
                    next_text = control.take_next()
                    if next_text is not None:
                        worker = start(next_text)
                    else:
                        drafts = control.recover()
                        if drafts:
                            if reader is not None and not reader.done():
                                text = pastes.expand(prompt.default_buffer.text)
                                cli._next_draft = "\n\n".join([*drafts, *([text] if text else [])])
                                reader.cancel()
                                await asyncio.gather(reader, return_exceptions=True)
                                pastes.clear()
                                reader = None
                            else:
                                cli._next_draft = "\n\n".join([*drafts, cli._next_draft]).strip()
                        worker = cli._turn_control = None
        finally:
            closing = True
            view.working.set_active(False)
            cli._refresh_tool_history = None
            cli._on_tools_expanded = None
            if dialog is not None:
                dialog.cancel()
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            if worker is not None:
                control.stop.set()
                results = await asyncio.gather(worker, return_exceptions=True)
                if isinstance(results[0], Exception):
                    print(f"Error: {results[0]}")
            cli._turn_control = None
            cli._terminal_thinking = None
            cli._attach_picker_input = None
            view.reset()
