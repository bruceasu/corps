"""Keep terminal input live while one worker advances the conversation."""

import asyncio

from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.patch_stdout import patch_stdout

from _runtime.turn_control import TurnControl


async def run_terminal(cli):
    prompt = cli._prompt_session()
    loop = asyncio.get_running_loop()
    reader = None
    worker = None
    control = None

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

    with patch_stdout():
        try:
            while True:
                if reader is None:
                    draft, cli._next_draft = cli._next_draft, ""
                    reader = asyncio.create_task(prompt.prompt_async(cli._build_prompt_label, default=draft))
                pending = {reader} if worker is None else {reader, worker}
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if reader in done:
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
                                if cli._handle_command(text):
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
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            if worker is not None:
                control.stop.set()
                results = await asyncio.gather(worker, return_exceptions=True)
                if isinstance(results[0], Exception):
                    print(f"Error: {results[0]}")
            cli._turn_control = None
