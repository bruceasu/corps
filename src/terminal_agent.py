"""Keep terminal input live while one worker advances the conversation."""

import asyncio
from math import ceil

from prompt_toolkit import PromptSession
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.utils import is_dumb_terminal

from _runtime.turn_control import TurnControl
from extension_ui import use_extension_ui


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


async def terminal_dialog(fields, *, stopped=None):
    method = fields["method"]
    if method == "notify":
        print(fields["message"], flush=True)
        return
    signal = fields.get("signal")
    def cancelled():
        return (signal is not None and signal.is_set()) or (stopped is not None and stopped())

    if cancelled():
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
    try:
        read = prompt.prompt_async(label, default=fields.get("prefill", ""),
                                   placeholder=fields.get("placeholder", ""))
        if signal is not None or stopped is not None:
            read = _read_until_cancelled(read, cancelled)
        value = await asyncio.wait_for(read, timeout / 1000 if timeout else None)
        return choose(value) if choose and value is not None else value
    except (EOFError, KeyboardInterrupt, asyncio.TimeoutError):
        return None


async def run_terminal(cli):
    prompt = cli._prompt_session()
    loop = asyncio.get_running_loop()
    reader = None
    worker = None
    control = None
    dialog = None
    dialog_lock = asyncio.Lock()
    resume_draft = None
    reader_draft = ""
    reading_chat = False
    closing = False

    async def read_chat(draft):
        nonlocal reading_chat
        reading_chat = True
        try:
            return await prompt.prompt_async(cli._build_prompt_label, default=draft)
        finally:
            reading_chat = False

    async def show_dialog(fields):
        nonlocal dialog, resume_draft
        async with dialog_lock:
            if closing or (control is not None and control.stop.is_set()):
                return None
            if fields["method"] == "notify":
                print(fields["message"], flush=True)
                return None
            dialog = asyncio.current_task()
            try:
                if reader is not None and not reader.done():
                    # A suspended prompt can still flush pending Escape keys on Windows.
                    # Finish its input task before giving the same keyboard to the dialog.
                    resume_draft = prompt.default_buffer.document if reading_chat else reader_draft
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                return await terminal_dialog(fields, stopped=control.stop.is_set if control else None)
            except asyncio.CancelledError:
                return None
            finally:
                dialog = None

    def display(fields):
        return asyncio.run_coroutine_threadsafe(show_dialog(fields), loop).result()

    def start(text):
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

    with patch_stdout(), use_extension_ui(display):
        try:
            while True:
                if reader is None:
                    if dialog is not None:
                        await asyncio.wait({dialog})
                        continue
                    if resume_draft is not None:
                        reader_draft, resume_draft = resume_draft, None
                    else:
                        reader_draft, cli._next_draft = cli._next_draft, ""
                    reader = asyncio.create_task(read_chat(reader_draft))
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
                                if text.strip() == "/resume" or (name and cli.resources is not None
                                        and name[0] in cli.resources.commands and name[0] not in cli._builtin_commands):
                                    await asyncio.to_thread(cli._handle_command, text)
                                elif cli._handle_command(text):
                                    break
                                if text == "/reload":
                                    prompt = cli._prompt_session()
                            except Exception as error:
                                print(f"Error: {error}")
                        else:
                            control = cli._turn_control = TurnControl()
                            worker = start(text)
                if worker is not None and worker in done:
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
                                text = prompt.app.current_buffer.text
                                cli._next_draft = "\n\n".join([*drafts, *([text] if text else [])])
                                reader.cancel()
                                await asyncio.gather(reader, return_exceptions=True)
                                reader = None
                            else:
                                cli._next_draft = "\n\n".join([*drafts, cli._next_draft]).strip()
                        worker = cli._turn_control = None
        finally:
            closing = True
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
