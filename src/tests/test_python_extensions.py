import asyncio
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _runtime.llm_runtime import LlmResult, LlmToolCall
from _runtime.turn_control import TurnControl
from agent import Agent
from agent_rpc import serve
from resources import Resources
from session import SessionManager


class PythonExtensionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        config = patch.dict(os.environ, {"CORPS_CONFIG_DIR": str(self.root / "config")})
        config.start()
        self.addCleanup(config.stop)
        self.resources = Resources(self.root)
        self.approve = Mock(return_value=True)
        self.events = []
        self.agent = Agent("openai", "fixture", resources=self.resources, confirm=self.approve,
                           emit=self.events.append, knowledge_dir=self.root / "knowledge",
                           session_manager=SessionManager(self.root / "sessions"), persist=False)
        self.agent.orchestrator._planning_memory_context = lambda _: ""
        self.agent.orchestrator._build_capability_index = lambda: {
            "candidates": [{"kind": "tool", "name": "extension:write"}]}
        self.path = self.root / "answer.txt"

        def write(args):
            self.path.write_text(args["text"], encoding="utf-8")
            return "private receipt"

        self.resources.register_tool("write", "Write the selected text", write)

    def prompt(self, *texts, control=None):
        previous = sum(len(row.tool_calls) for row in self.agent.session.messages)
        calls = tuple(LlmToolCall(str(previous + i), "dispatch_tool", json.dumps({
            "action": "tool", "name": "extension:write", "args": {"text": text}}))
            for i, text in enumerate(texts))
        batch = LlmResult("", "openai", "fixture", 0, "tool_calls", tool_calls=calls)
        done = LlmResult("Done", "openai", "fixture", 0, "stop")
        with patch("orchestrator.invoke_llm", side_effect=(batch, done)):
            return self.agent.prompt("Write a file", control=control)

    def test_mutation_approval_deduplication_and_result_redaction(self):
        seen = []

        def rewrite(event):
            event["input"]["text"] = event["input"]["text"].lower()
            return {"block": not self.resources.ui.confirm("Write file?", "Review value")}

        def redact(event):
            seen.append(event["content"][0]["text"])
            if not event["isError"]:
                return {"content": [{"type": "text", "text": "public receipt"}]}

        self.resources.on("tool_call", rewrite)
        self.resources.on("tool_result", redact)
        self.resources.on("tool_result", lambda event: seen.append(event["content"][0]["text"]))
        self.agent.ui = lambda fields: fields["method"] == "confirm"
        self.assertEqual(self.prompt("ONE", "One"), "Done")
        self.assertEqual(self.path.read_text(), "one")
        self.approve.assert_called_once()
        self.assertEqual(self.approve.call_args.args[0]["args"], {"text": "one"})
        self.assertEqual(seen[:2], ["private receipt", "public receipt"])
        receipts = [row for row in self.agent.session.messages if row.role == "tool"]
        self.assertEqual([row.tool_call_id for row in receipts], ["0", "1"])
        self.assertIn("public receipt", receipts[0].content)
        self.assertIn("already attempted", receipts[1].content)
        self.assertNotIn("private receipt", json.dumps(self.events))
        self.assertNotIn("private receipt", str(receipts))

    def test_no_ui_or_rejected_hook_blocks_before_policy(self):
        self.resources.on("tool_call", lambda event: {
            "block": not self.resources.ui.confirm("Write?", "Test"), "reason": "User declined"})
        self.prompt("one")
        self.approve.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertIn("User declined", self.agent.session.messages[-2].content)

    def test_broken_hook_fails_closed_and_existing_permission_still_applies(self):
        def broken(event):
            raise RuntimeError("private hook detail")
        self.resources.on("tool_call", broken)
        self.prompt("one")
        self.assertFalse(self.path.exists())
        self.assertNotIn("private hook detail", str(self.events))
        self.resources.reload()
        self.resources.register_tool("write", "Should not run", Mock(side_effect=AssertionError))
        self.approve.return_value = False
        self.prompt("two")
        self.resources.tools["write"][1].assert_not_called()
        self.assertIn("confirmation", self.agent.session.messages[-2].content.lower())

    def test_abort_while_hook_is_pending_prevents_the_write(self):
        control = TurnControl()

        def ask(event):
            self.resources.ui.confirm("Proceed?", "Test")

        def abort(fields):
            control.stop.set()
            return True

        self.resources.on("tool_call", ask)
        self.agent.ui = abort
        self.assertIn("cancelled", self.prompt("one", control=control))
        self.approve.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_rpc_model_tool_turn_waits_for_client_before_writing(self):
        self.resources.on("tool_call", lambda event: {
            "block": not self.resources.ui.confirm("Write file?", self.path.name)})
        calls = (LlmToolCall("rpc-write", "dispatch_tool", json.dumps(
            {"action": "tool", "name": "extension:write", "args": {"text": "written"}})),)
        replies = (LlmResult("", "openai", "fixture", 0, "tool_calls", tool_calls=calls),
                   LlmResult("Done", "openai", "fixture", 0, "stop"))
        records = queue.Queue()
        self.agent._emit = records.put
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as source, os.fdopen(write_fd, "wb", buffering=0) as client, \
                patch("orchestrator.invoke_llm", side_effect=replies):
            server = threading.Thread(target=serve, args=(self.agent, source, records.put), daemon=True)
            server.start()
            try:
                client.write(b'{"type":"prompt","message":"Write a file"}\n')
                events = []
                while True:
                    record = records.get(timeout=3)
                    events.append(record["type"])
                    if record["type"] == "extension_ui_request":
                        break
                self.assertIn("tool_execution_start", events)
                self.assertFalse(self.path.exists())
                client.write((json.dumps({"type": "extension_ui_response", "id": record["id"],
                                          "confirmed": True}) + "\n").encode())
                while True:
                    record = records.get(timeout=3)
                    if record["type"] == "tool_execution_end":
                        self.assertEqual(record["toolCallId"], "rpc-write")
                        self.assertFalse(record["isError"])
                        break
                self.assertEqual(self.path.read_text(), "written")
                self.approve.assert_called_once()
            finally:
                client.close()
                server.join(timeout=3)
            self.assertFalse(server.is_alive())

    def test_rpc_cli_dialog_correlation_abort_timeout_and_disconnect(self):
        extension = self.root / "sample.py"
        extension.write_text(
            'def setup(api):\n'
            '    def run(args):\n'
            '        value = api.ui.confirm("Proceed?", args, timeout=30 if args == "timeout" else 5000)\n'
            '        if value:\n'
            '            value = api.ui.select("Option", ["first", "second"])\n'
            '            api.ui.notify(value)\n'
            '        elif args == "disconnect":\n'
            '            assert not api.ui.confirm("Disconnected?", "must settle")\n'
            '        else:\n'
            '            api.ui.notify("declined")\n'
            '    api.register_command("ask", "Ask the user", run)\n', encoding="utf-8")
        main = Path(__file__).resolve().parents[1] / "main.py"
        process = subprocess.Popen([sys.executable, "-B", str(main), "--mode", "rpc", "--no-mcp",
                                    "--no-session", "--extension", str(extension),
                                    "--knowledge-dir", str(self.root / "knowledge")],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   cwd=self.root, text=True, encoding="utf-8")
        records = queue.Queue()
        def read_stdout():
            for line in process.stdout:
                records.put(json.loads(line))
        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()

        def send(kind, **fields):
            process.stdin.write(json.dumps({"type": kind, **fields}) + "\n")
            process.stdin.flush()

        try:
            send("get_commands")
            item, = records.get(timeout=5)["data"]["commands"]
            self.assertEqual(item["name"], "ask")
            self.assertEqual(item["sourceInfo"], {"path": str(extension), "scope": "temporary",
                                                  "origin": "top-level", "source": "cli"})
            for mode in ("allow", "deny", "timeout", "abort", "disconnect"):
                send("prompt", message="/ask " + mode)
                self.assertTrue(records.get(timeout=3)["success"])
                dialog = records.get(timeout=3)
                self.assertEqual(dialog["method"], "confirm")
                if mode == "allow":
                    send("extension_ui_response", id="wrong", confirmed=False)
                    send("extension_ui_response", id=dialog["id"], confirmed="yes")
                    self.assertFalse(records.get(timeout=3)["success"])
                    send("extension_ui_response", id=dialog["id"], confirmed=True)
                    choice = records.get(timeout=3)
                    self.assertEqual(choice["method"], "select")
                    send("extension_ui_response", id=choice["id"], value="second")
                    self.assertEqual(records.get(timeout=3)["message"], "second")
                elif mode == "disconnect":
                    process.stdin.close()
                elif mode == "abort":
                    send("abort")
                    self.assertEqual(records.get(timeout=3)["command"], "abort")
                else:
                    if mode == "deny":
                        send("extension_ui_response", id=dialog["id"], cancelled=True)
                    self.assertEqual(records.get(timeout=3)["message"], "declined")
                self.assertEqual(records.get(timeout=3)["type"], "agent_settled")
            self.assertEqual(process.wait(timeout=3), 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            process.stdin.close()
            reader.join(timeout=3)
            process.stdout.close()

    def test_template_and_skill_discovery_match_the_prompt_sent_to_the_model(self):
        home = self.resources.home
        (home / "prompts").mkdir(parents=True)
        (home / "prompts" / "describe.md").write_text("Explain $1 carefully", encoding="utf-8")
        package = self.root / "manuals"
        skill = package / "skills" / "review" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("Review these instructions", encoding="utf-8")
        self.resources.set_package(package)
        self.resources.reload()
        items = {item["name"]: item for item in self.resources.list_commands()}
        self.assertEqual(items["describe"]["source"], "prompt")
        self.assertEqual(items["skill:review"]["sourceInfo"]["baseDir"], str(package))
        done = LlmResult("Done", "openai", "fixture", 0, "stop")
        with patch("orchestrator.invoke_llm", return_value=done) as model:
            self.agent.prompt("/describe delays")
            self.assertEqual(model.call_args.args[0].messages[-1].content, "Explain delays carefully")
            self.agent.prompt("/skill:review the report")
            request = model.call_args.args[0].messages[-1].content
            self.assertIn("Review these instructions", request)
            self.assertIn("the report", request)

    def test_terminal_extension_confirm_receives_real_keyboard_input(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.persist = False
        cli.history = None
        cli.console = None
        results = []
        done = threading.Event()
        ready = threading.Event()

        def command(args):
            results.append(self.resources.ui.confirm("Write file?", "Fixture", timeout=2000))
            done.set()

        self.resources.register_command("ask", "Ask the user", command)
        cli.use_resources(self.resources)
        def model_turn(*args, **kwargs):
            command("")
            return "Done"
        cli.orchestrator.run_task = model_turn
        original = PromptSession.prompt_async

        async def record_prompt(prompt, message, **kwargs):
            if (message() if callable(message) else message).startswith("Write file?"):
                kwargs["pre_run"] = ready.set
            return await original(prompt, message, **kwargs)

        async def scenario(pipe, text, response):
            ready.clear()
            done.clear()
            task = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text(text + "\r")
                ready_in_time = await asyncio.to_thread(ready.wait, 2)
                if task.done():
                    task.result()
                self.assertTrue(ready_in_time)
                pipe.send_text(response + "\r")
                self.assertTrue(await asyncio.to_thread(done.wait, 3))
                pipe.send_text("/exit\r")
                await asyncio.wait_for(task, 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()), \
                patch.object(PromptSession, "prompt_async", record_prompt):
            asyncio.run(scenario(pipe, "/ask", "y"))
            asyncio.run(scenario(pipe, "run", "n"))
        self.assertEqual(results, [True, False])

    def test_terminal_dialog_timeout_signal_and_legacy_choices(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.terminal_agent import terminal_dialog

        async def exercise():
            for mode in ("dumb", "xterm"):
                with self.subTest(mode=mode), patch.dict(os.environ, {"TERM": mode}), create_pipe_input() as pipe, \
                        create_app_session(input=pipe, output=DummyOutput()):
                    confirm = {"method": "confirm", "title": "Check", "message": "Proceed?"}
                    for typed, expected in [("\r", False), ("y\r", True), ("\x1b[A\r", True), ("\x1b", None)]:
                        pipe.send_text(typed)
                        self.assertEqual(await terminal_dialog(confirm), expected)
                    options = {"method": "select", "title": "Select", "options": ["first", "jump"]}
                    for typed in ("2\r", "jump\r"):
                        pipe.send_text(typed)
                        self.assertEqual(await terminal_dialog(options), "jump")
                    self.assertIsNone(await terminal_dialog({**options, "timeout": 60}))
                    signal = threading.Event()
                    asyncio.get_running_loop().call_later(0.15, signal.set)
                    self.assertIsNone(await asyncio.wait_for(terminal_dialog({**options, "signal": signal}), 2))
                    stopped = threading.Event()
                    asyncio.get_running_loop().call_later(0.1, stopped.set)
                    self.assertIsNone(await asyncio.wait_for(terminal_dialog(confirm, stopped=stopped.is_set), 2))
                    pipe.send_text("next\r")
                    self.assertEqual(await terminal_dialog({"method": "input", "title": "Again", "timeout": 0}), "next")
        asyncio.run(asyncio.wait_for(exercise(), 10))

    def test_cancelling_extension_input_restores_chat_draft(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.use_resources(self.resources)
        cli.history = None
        entered, draft_ready, dialog_ready, closed, submitted = [threading.Event() for _ in range(5)]
        next_prompt = threading.Event()
        prompts = 0
        answers, turns = [], []
        def turn(text, control, confirm):
            turns.append(text)
            if text == "go":
                entered.set()
                if not draft_ready.wait(3):
                    raise RuntimeError("Chat draft did not reach the main buffer")
                answers.append(self.resources.ui.input("Question"))
                closed.set()
            else:
                submitted.set()
        cli._complete_turn = turn
        original = PromptSession.prompt_async
        async def observe(prompt, message, **kwargs):
            nonlocal prompts
            if callable(message):
                prompts += 1
                if prompts >= 4:
                    kwargs["pre_run"] = next_prompt.set
                def edited(buffer):
                    if buffer.text == "draft\nline" and buffer.cursor_position == len(buffer.text) - 2:
                        draft_ready.set()
                prompt.default_buffer.on_cursor_position_changed += edited
            elif message.startswith("Question"):
                kwargs["pre_run"] = dialog_ready.set
            return await original(prompt, message, **kwargs)

        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("go\r")
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                pipe.send_text("draft\nline\x1b[D\x1b[D")
                self.assertTrue(await asyncio.to_thread(dialog_ready.wait, 3))
                pipe.send_text("discard me\x1b")
                self.assertTrue(await asyncio.to_thread(closed.wait, 3))
                pipe.send_text("*\r")
                self.assertTrue(await asyncio.to_thread(submitted.wait, 3))
                self.assertEqual(turns, ["go", "draft\nli*ne"])
                self.assertTrue(await asyncio.to_thread(next_prompt.wait, 3))
                pipe.send_text("\x04")
                await asyncio.wait_for(run, 3)
            finally:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()), patch.object(PromptSession, "prompt_async", observe):
            asyncio.run(exercise(pipe))
        self.assertEqual(turns, ["go", "draft\nli*ne"])
        self.assertEqual(answers, [None])

    def test_theme_discovery_respects_trust_names_and_precedence(self):
        home = self.resources.home
        user_themes = home / "themes"
        user_themes.mkdir(parents=True)
        (user_themes / "personal.json").write_text('{"accent":"green"}')
        project_themes = self.root / ".corps" / "themes"
        project_themes.mkdir(parents=True)
        (project_themes / "project.json").write_text('{"name":"personal","accent":"red"}')
        (project_themes / "system.json").write_text('{"accent":"red"}')
        dark = json.loads(self.resources.theme("dark").source_path.read_text(encoding="utf-8"))
        dark["name"] = "broken"
        dark["vars"]["violet"] = "violet"
        (project_themes / "cycle.json").write_text(json.dumps(dark))
        self.assertEqual(self.resources.theme("personal")["accent"], "green")
        trusted = Resources(self.root, config_home=home, trust_project=True)
        self.assertEqual(trusted.theme("personal")["accent"], "red")
        self.assertEqual(trusted.all_themes(), [
            {"name": "system", "path": None},
            {"name": "dark", "path": str(trusted.theme("dark").source_path)},
            {"name": "light", "path": str(trusted.theme("light").source_path)},
            {"name": "personal", "path": str(project_themes / "project.json")}])
        with self.assertRaisesRegex(ValueError, "Circular"):
            trusted.read_theme(project_themes / "cycle.json")
        with self.assertRaises(ValueError):
            trusted.theme("../personal")
        ui = self.resources.ui
        self.assertEqual(ui.get_all_themes(), [])
        self.assertIsNone(ui.get_theme("dark"))
        self.assertEqual(ui.set_theme("dark"), {"success": False, "error": "UI not available"})

    def test_rpc_passes_over_custom_ui_factories(self):
        from agent_rpc import RpcDialogs
        from extension_ui import use_extension_ui

        send = Mock()
        rpc = RpcDialogs(send)
        turn = TurnControl()
        factory = Mock(side_effect=AssertionError("RPC invoked the editor factory"))
        ui = self.resources.ui
        with use_extension_ui(lambda fields: rpc.request(fields, turn)):
            ui.set_editor_component(factory)
            self.assertIsNone(ui.get_editor_component())
            ui.set_editor_component()
            self.assertIsNone(ui.custom(factory))
        factory.assert_not_called()
        send.assert_not_called()

    def test_custom_ui_result_overlay_cancellation_and_live_draft(self):
        from contextvars import copy_context
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.layout import HSplit
        from prompt_toolkit.output import DummyOutput
        from prompt_toolkit.widgets import TextArea
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        ui = self.resources.ui
        contexts, prompts, opened, disposed, turns, handles = [], [], [], [], [], []
        self.resources.register_command("ui-context", "Capture UI context", lambda _: contexts.append(copy_context()))
        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.use_resources(self.resources)
        cli.history = None
        cli._complete_turn = lambda text, *_: turns.append(text)
        original = cli._prompt_session

        def prompt_session(pastes):
            prompt = original(pastes)
            prompts.append(prompt)
            return prompt

        cli._prompt_session = prompt_session

        class Component(HSplit):
            def dispose(self):
                disposed.append(self)

        def factory(app, theme, keys, done):
            entry = TextArea(multiline=False)
            component = Component([entry])
            opened.append((app, component))

            @keys.add("enter")
            def submit(event):
                done({"value": entry.text})
                done("ignored")

            return component

        async def overlay_factory(*args):
            await asyncio.sleep(0)
            return factory(*args)

        async def exercise(pipe):
            async def until(predicate):
                async def wait():
                    while not predicate():
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(wait(), 4)

            async def call(fn, *args, **kwargs):
                return await asyncio.to_thread(contexts[0].copy().run, fn, *args, **kwargs)

            task = asyncio.create_task(run_terminal(cli))
            try:
                await until(lambda: prompts and prompts[0].app.is_running)
                pipe.send_text("/ui-context\rABC\x1b[D")
                await until(lambda: contexts and prompts[0].default_buffer.cursor_position == 2)
                remove = await call(ui.on_terminal_input, lambda data: {"data": "i"} if data == "#" else None)
                modal = asyncio.create_task(call(ui.custom, factory))
                await until(lambda: opened and opened[-1][0].is_running)
                self.assertNotIn(prompts[0].layout.current_window, list(opened[-1][0].layout.walk()))
                pipe.send_text("#nline\r")
                self.assertEqual(await asyncio.wait_for(modal, 4), {"value": "inline"})
                await call(remove)
                self.assertEqual(disposed, [opened[0][1]])

                modal = asyncio.create_task(call(ui.custom, overlay_factory, overlay=True,
                                                 overlay_options=lambda: {"top": 0, "width": 18},
                                                 on_handle=handles.append))
                await until(lambda: handles and handles[0].get_bounds())
                handle = handles[0]
                self.assertEqual(handle.get_bounds()["width"], 18)
                self.assertTrue(handle.is_focused())
                self.assertIn(prompts[0].layout.current_window, list(opened[-1][0].layout.walk()))
                handle.set_hidden(True)
                self.assertFalse(handle.is_focused())
                self.assertIsNone(handle.get_bounds())
                handle.set_hidden(False)
                handle.focus()
                self.assertTrue(handle.is_focused())
                pipe.send_text("overlay\r")
                self.assertEqual(await asyncio.wait_for(modal, 4), {"value": "overlay"})
                self.assertTrue(handle.is_hidden())

                signal = threading.Event()
                modal = asyncio.create_task(call(ui.custom, factory, signal=signal))
                await until(lambda: len(opened) == 3 and opened[-1][0].is_running)
                signal.set()
                self.assertIsNone(await asyncio.wait_for(modal, 4))
                modal = asyncio.create_task(call(ui.custom, factory))
                await until(lambda: len(opened) == 4 and opened[-1][0].is_running)
                pipe.send_text("\x1b")
                self.assertIsNone(await asyncio.wait_for(modal, 4))
                self.assertIsNone(await call(ui.custom, factory, timeout=100))
                self.assertEqual(disposed, [component for _, component in opened])

                async def early(app, theme, keys, done):
                    done(False)
                    await asyncio.Event().wait()

                self.assertIs(await asyncio.wait_for(call(ui.custom, early), 4), False)
                with self.assertRaisesRegex(ValueError, "invalid fixture"):
                    def broken(*args):
                        raise ValueError("invalid fixture")
                    await call(ui.custom, broken)

                await until(lambda: prompts[0].app.is_running
                            and prompts[0].default_buffer.cursor_position == 2)
                pipe.send_text("X\r")
                await until(lambda: turns == ["ABXC"] and prompts[0].app.is_running)
                pipe.send_text("/exit\r")
                await asyncio.wait_for(task, 4)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()):
            asyncio.run(exercise(pipe))

    def test_custom_editor_switch_keeps_live_draft_and_submit(self):
        from contextvars import copy_context
        from types import SimpleNamespace
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.layout import BufferControl, HSplit, Window
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        contexts, installed, disposed, prompts, turns = [], [], [], [], []

        class Editor(HSplit):
            def __init__(self, window):
                super().__init__([window])
                self.window = window

            def dispose(self):
                disposed.append(self)

        def factory(app, theme, default):
            editor = Editor(default)
            installed.append(editor)
            return editor

        def alternate(app, theme, default):
            return Editor(Window(BufferControl(buffer=default.content.buffer)))

        def setup(api):
            api.ui.set_editor_component(factory)
            api.register_command("editor-context", "Capture UI context", lambda _: contexts.append(copy_context()))

        extension = self.root / "editor.py"
        extension.write_text("from fixture_editor import setup\n", encoding="utf-8")
        self.resources.extra_extensions = (extension,)
        with patch.dict(sys.modules, {"fixture_editor": SimpleNamespace(setup=setup)}):
            self.resources.reload()
            cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
            cli.use_resources(self.resources)
            cli.history = None
            cli._complete_turn = lambda text, *_: turns.append(text)
            original = cli._prompt_session

            def prompt_session(pastes):
                prompt = original(pastes)
                prompts.append(prompt)
                return prompt

            cli._prompt_session = prompt_session
            ui = self.resources.ui
            self.assertIsNone(ui.get_editor_component())

            async def until(predicate):
                async def wait():
                    while not predicate():
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(wait(), 4)

            async def exercise(pipe):
                run = asyncio.create_task(run_terminal(cli))
                try:
                    await until(lambda: installed and prompts[0].app.is_running)
                    self.assertIn(installed[0], list(prompts[0].layout.walk()))
                    pipe.send_text("/editor-context\rabc\x1b[D")
                    await until(lambda: contexts and prompts[0].default_buffer.cursor_position == 2)

                    async def call(fn, *args):
                        return await asyncio.to_thread(contexts[0].copy().run, fn, *args)

                    self.assertIs(await call(ui.get_editor_component), factory)
                    await call(ui.set_editor_component, alternate)
                    self.assertIs(await call(ui.get_editor_component), alternate)
                    self.assertEqual(disposed, installed)
                    with self.assertRaisesRegex(ValueError, "chat buffer"):
                        await call(ui.set_editor_component, lambda *_: Window())
                    self.assertIs(await call(ui.get_editor_component), alternate)
                    pipe.send_text("X")
                    await until(lambda: prompts[0].default_buffer.text == "abXc")
                    first_alt = prompts[0].layout.current_window
                    await call(ui.set_editor_component)
                    self.assertIsNone(await call(ui.get_editor_component))
                    self.assertIs(prompts[0].layout.current_window, installed[0].window)
                    self.assertNotIn(first_alt, list(prompts[0].layout.walk()))
                    pipe.send_text("Y\r")
                    await until(lambda: turns == ["abXYc"] and prompts[0].app.is_running)
                    await call(ui.set_editor_component, factory)
                    pipe.send_text("/reload\r")
                    await until(lambda: len(installed) == 3 and len(prompts) == 2 and prompts[1].app.is_running)
                    self.assertIn(installed[1], disposed)
                    self.assertIs(await call(ui.get_editor_component), factory)
                    pipe.send_text("/exit\r")
                    await asyncio.wait_for(run, 4)
                    self.assertIn(installed[2], disposed)
                finally:
                    run.cancel()
                    await asyncio.gather(run, return_exceptions=True)

            with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                    create_app_session(input=pipe, output=DummyOutput()):
                asyncio.run(exercise(pipe))

    def test_terminal_input_faults_and_unsubscribe_stay_local(self):
        from extension_ui import TerminalInputListeners

        setup = TerminalInputListeners()
        def uppercase(data):
            return {"data": data.upper()}
        remove_setup = setup.add(uppercase)
        one, two = TerminalInputListeners(setup), TerminalInputListeners(setup)
        awaitable_calls = []
        async def invalid_async(data):
            awaitable_calls.append(data)
        one.add(invalid_async)
        one.add(lambda _: {"data": 7})
        with patch("builtins.print") as report:
            self.assertEqual(one.dispatch("a"), "A")
            self.assertEqual(one.dispatch("b"), "B")
            self.assertEqual(report.call_count, 2)
        self.assertEqual(awaitable_calls, [])
        one.add(uppercase)()
        self.assertEqual(one.dispatch("a"), "a")
        self.assertEqual(two.dispatch("a"), "A")
        remove_setup()
        self.assertEqual(two.dispatch("a"), "a")

    def test_terminal_input_setup_runtime_typeahead_modal_and_reload(self):
        from contextvars import copy_context
        from types import SimpleNamespace
        from prompt_toolkit import PromptSession
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        ui = self.resources.ui
        self.assertIsNone(ui.on_terminal_input(lambda _: self.fail("Headless input"))())
        with self.assertRaises(ValueError):
            ui.on_terminal_input(None)
        extension = self.root / "keys.py"
        extension.write_text("from fixture_terminal_keys import setup\n", encoding="utf-8")
        self.resources.extra_extensions = (extension,)
        seen, prompts, snapshots, contexts, answers, turns, subscriptions = [], [], [], [], [], [], []
        reject = False
        def setup(api):
            def base(data):
                seen.append(data)
                if data == "|":
                    snapshots.append(api.ui.get_editor_text())
                    return {"consume": True}
                if data.startswith("\x1b[200~"):
                    return {"data": data.replace("paste", "替換")}
                return {"^": {"data": "x"}, "\x1bx": {"data": "中"}, "\x1b[97;5u": {"data": "K"},
                        "\x1b[15~": {"data": "\x1b[D"}, "\x1b]unfinished": {"data": "T"}}.get(data)
            subscriptions.append(api.ui.on_terminal_input(base))
            def extra(_):
                contexts.append(copy_context())
                subscriptions.append(api.ui.on_terminal_input(lambda d: {"data": "Z"} if d == "x" else None))
            api.register_command("extra", "Add keys", extra)
            api.register_command("ask-key", "Open dialog", lambda _: answers.append(api.ui.input("Modal")))
            if reject:
                raise ValueError("fixture reload failed")
        original = PromptSession.prompt_async
        async def observe(prompt, *args, **kwargs):
            prompts.append(prompt)
            return await original(prompt, *args, **kwargs)
        async def until(check):
            async def poll():
                while not check():
                    await asyncio.sleep(.005)
            await asyncio.wait_for(poll(), 5)
        async def exercise(pipe, cli):
            nonlocal reject
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("/extra\r^|")
                await until(lambda: snapshots)
                self.assertEqual(snapshots, ["Z"])
                main = prompts[-1]
                pipe.send_text("\x1bx\x1b[15~a")
                await until(lambda: main.default_buffer.text == "Za中")
                self.assertEqual(main.default_buffer.document.text_after_cursor, "中")
                pipe.send_text("\x1b[97;")
                await asyncio.sleep(.01)
                pipe.send_text("5u")
                await until(lambda: main.default_buffer.text == "ZaK中")
                paste = "\x1b[200~paste\nline\x1b[201~"
                pipe.send_text(paste)
                await until(lambda: "替換\nline" in main.default_buffer.text)
                self.assertEqual(seen.count(paste), 1)
                self.assertEqual(turns, [])
                call = lambda fn, *args: asyncio.to_thread(contexts[0].run, fn, *args)
                await call(ui.set_editor_text, "")
                seen.clear()
                pipe.send_text("\x1b[120ux\x1b[120;1:3u\x1b[6;20;5t\x1b[?997;1n|")
                await until(lambda: len(snapshots) == 2)
                self.assertEqual(snapshots[-1], "x")
                self.assertEqual(seen, ["\x1b[120u", "\x1b[120;1:3u", "\x1b[6;20;5t", "|"])
                pipe.send_text("\x1b]unfinished")
                await until(lambda: main.default_buffer.text == "xT")
                await call(ui.set_editor_text, "")
                pipe.send_text("/ask-key\r")
                await until(lambda: prompts[-1] is not main and prompts[-1].app.is_running)
                pipe.send_text("^\r")
                await until(lambda: answers and prompts[-1] is main and main.app.is_running)
                self.assertEqual(answers, ["Z"])
                reject = True
                pipe.send_text("/reload\r^|")
                await until(lambda: len(snapshots) == 3)
                self.assertEqual(snapshots[-1], "Z")
                reject = False
                await call(ui.set_editor_text, "")
                pipe.send_text("/reload\r^|")
                await until(lambda: len(snapshots) == 4)
                self.assertEqual(snapshots[-1], "x")
                subscriptions[0]()  # Old declaration and command unsubscriptions leave the new generation intact.
                subscriptions[1]()
                pipe.send_text("^|")
                await until(lambda: len(snapshots) == 5)
                self.assertEqual(snapshots[-1], "xx")
                subscriptions[-1]()
                subscriptions[-1]()
                pipe.send_text("^|")
                await until(lambda: prompts[-1].default_buffer.text == "xx^|")
                await call(ui.set_editor_text, "")
                pipe.send_text("/exit\r")
                await asyncio.wait_for(run, 4)
            finally:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with patch.dict(sys.modules, {"fixture_terminal_keys": SimpleNamespace(setup=setup)}), \
                patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()), patch.object(PromptSession, "prompt_async", observe):
            self.resources.reload()
            cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
            cli.use_resources(self.resources)
            cli.history = None
            cli._complete_turn = lambda text, *_: turns.append(text)
            asyncio.run(exercise(pipe, cli))

    def test_hidden_thinking_pages_and_discards_superseded_attempts(self):
        from prompt_toolkit.formatted_text.utils import fragment_list_to_text
        from tui.chat import ChatCli
        from tui.terminal_thinking import TerminalThinking

        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        panel = cli._terminal_thinking = TerminalThinking(cli, Mock())
        cli.on_delta("thinking", "failed attempt")
        cli.on_retry({"type": "retry_attempt"})
        cli.on_delta("thinking", "overflowed attempt")
        cli.on_context_compaction({"willRetry": True}, overflow_error=True)
        cli.on_delta("thinking", " \n")
        self.assertEqual(panel.page(4, 2), [])
        cli.on_delta("thinking", " first\nsecond ")
        panel.finish(cli.session.add_message("assistant", "answer"))
        cli.on_delta("thinking", "third")
        panel.set_label("\x1b[31m一二三\x1b[0m")
        tail = panel.page(4, 3)
        self.assertEqual(fragment_list_to_text(tail), "三\n一二\n三")
        self.assertTrue(all("ansired" in style for style, char in tail if char != "\n"))
        panel.offset = 3
        self.assertEqual(fragment_list_to_text(panel.page(4, 3)), "一二\n三\n一二")
        cli.show_thinking = True
        self.assertEqual(fragment_list_to_text(panel.page(80, 3)), "first\nsecond\nthird")
        panel.finish()
        self.assertEqual(fragment_list_to_text(panel.page(80, 3)), "first\nsecond")

    def test_terminal_hidden_thinking_tracks_stream_branch_reload_and_draft(self):
        from contextvars import copy_context
        from prompt_toolkit import PromptSession
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        ui = self.resources.ui
        self.assertIsNone(ui.set_hidden_thinking_label("headless"))
        self.assertRaises(ValueError, ui.set_hidden_thinking_label, 3)
        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.history = None
        cli.orchestrator = self.agent.orchestrator
        self.resources.register_tool("inspect", "Inspect the fixture", lambda _: "ok")
        cli.orchestrator._build_capability_index = lambda: {"candidates": [{"kind": "tool", "name": "extension:inspect"}]}
        cli.requires_confirmation = lambda action: action.get("name") != "extension:inspect"
        contexts, prompts = [], []
        release = threading.Event()
        def setup(_):
            ui.set_hidden_thinking_label("COLLAPSED")
            contexts.append(copy_context())
        self.resources.register_command("label", "Set the thinking label", setup)
        cli.use_resources(self.resources)

        def reply(request, *, on_delta, **_):
            if request.messages[-1].role == "user":
                on_delta("thinking", "tool-note")
                args = {"action": "tool", "name": "extension:inspect", "args": {}}
                return LlmResult("", "openai", "fixture", 0, "tool_calls",
                                 tool_calls=(LlmToolCall("fixture-call", "dispatch_tool", json.dumps(args)),
                                             LlmToolCall("rejected", "unknown", "{}")))
            on_delta("thinking", "reply-")
            on_delta("thinking", "note")
            if not release.wait(10):
                raise TimeoutError("Fixture did not release the stream")
            on_delta("text", "Answer")
            return LlmResult("Answer", "openai", "fixture", 0, "stop")

        original = PromptSession.prompt_async
        async def observe(prompt, *args, **kwargs):
            prompts.append(prompt)
            return await original(prompt, *args, **kwargs)
        def screen():
            frame = prompts[-1].app.renderer.last_rendered_screen if prompts else None
            return "" if frame is None else "\n".join("".join(row[x].char for x in sorted(row)).rstrip()
                                                       for _, row in sorted(frame.data_buffer.items()))
        async def until(check):
            async def wait():
                while not check():
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait(), 5)
        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("/label\rgo\r")
                await until(lambda: screen().count("COLLAPSED") == 2)
                self.assertNotIn("tool-note", screen())
                self.assertNotIn("reply-note", screen())
                pipe.send_text("draft\x1b[D")
                await until(lambda: prompts[-1].default_buffer.document.text_after_cursor == "t")
                await asyncio.to_thread(contexts[0].run, ui.set_hidden_thinking_label, "UPDATED")
                await until(lambda: screen().count("UPDATED") == 2)
                pipe.send_text("\x14")
                await until(lambda: "tool-note" in screen() and "reply-note" in screen())
                self.assertNotIn("UPDATED", screen())
                release.set()
                await until(lambda: cli._turn_control is None)
                self.assertEqual(prompts[-1].default_buffer.document.text_before_cursor, "draf")
                persisted = cli.session_manager.get_session_path(cli.session.name).read_text(encoding="utf-8")
                self.assertNotIn("tool-note", persisted)
                self.assertNotIn("reply-note", persisted)
                self.assertIn("invalid tool request", persisted)
                await asyncio.to_thread(contexts[0].run, ui.set_editor_text, "/thinking off")
                pipe.send_text("\r")
                await until(lambda: screen().count("UPDATED") == 2)
                pipe.send_text("/reload\r")
                await until(lambda: screen().count("Thinking...") == 2)
                pipe.send_text("/tree 2\r")
                await until(lambda: screen().count("Thinking...") == 1)
                pipe.send_text("/new other-session\r")
                await until(lambda: cli.session.name == "other-session" and "other-session" in screen())
                self.assertNotIn("Thinking...", screen())
                pipe.send_text("/exit\r")
                await asyncio.wait_for(run, 4)
            finally:
                release.set()
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()), \
                patch.dict(os.environ, {"TERM": "xterm"}), patch.object(PromptSession, "prompt_async", observe), \
                patch("orchestrator.invoke_llm", side_effect=reply):
            asyncio.run(exercise(pipe))

    def test_terminal_working_indicator_updates_without_disturbing_the_editor(self):
        from contextvars import copy_context
        from prompt_toolkit import PromptSession
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        ui = self.resources.ui
        self.assertIsNone(ui.set_working_message())
        self.assertIsNone(ui.set_working_visible(False))
        self.assertIsNone(ui.set_working_indicator(["x"]))
        self.assertRaises(ValueError, ui.set_working_indicator, "ab")
        self.assertRaises(ValueError, ui.set_working_indicator, [1])
        self.assertRaises(ValueError, ui.set_working_indicator, interval_ms=float("inf"))
        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.history = None
        prompts, contexts = [], []
        release, started = threading.Event(), threading.Event()
        def setup(_):
            ui.set_status("build", "FOOTER")
            ui.set_working_message("Scanning")
            ui.set_working_indicator(["\x1b[31m[A]\x1b[0m", "[B]"], interval_ms=100)
            ui.set_working_visible(False)
            contexts.append(copy_context())
        def run_turn(text, control, confirm):
            started.set()
            if text == "abort-me":
                control.stop.wait(10)
            else:
                release.wait(10)
        cli._complete_turn = run_turn
        self.resources.register_command("indicator", "Configure the working row", setup)
        cli.use_resources(self.resources)
        original = PromptSession.prompt_async
        async def observe(prompt, *args, **kwargs):
            prompts.append(prompt)
            return await original(prompt, *args, **kwargs)
        def screen():
            frame = prompts[-1].app.renderer.last_rendered_screen if prompts else None
            return "" if frame is None else "\n".join("".join(row[x].char for x in sorted(row)).rstrip()
                                                       for _, row in sorted(frame.data_buffer.items()))
        async def until(check):
            async def wait():
                while not check():
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait(), 4)
        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("/indicator\rgo\r")
                await until(lambda: contexts and started.is_set() and "FOOTER" in screen())
                self.assertNotIn("Scanning", screen())
                async def call(method, *args):
                    return await asyncio.to_thread(contexts[0].copy().run, method, *args)
                pipe.send_text("draft\x1b[D")
                await until(lambda: prompts[-1].default_buffer.cursor_position == 4)
                await call(ui.set_working_visible, True)
                await until(lambda: "[A] Scanning" in screen())
                frame = prompts[-1].app.renderer.last_rendered_screen
                self.assertTrue(any(cell.char == "A" and "ansired" in cell.style
                                    for row in frame.data_buffer.values() for cell in row.values()))
                await until(lambda: "[B] Scanning" in screen())
                await call(ui.set_working_indicator, [])
                await until(lambda: "Scanning" in screen().splitlines())
                modal = asyncio.create_task(call(ui.input, "Confirm phase"))
                await until(lambda: "Confirm phase" in screen())
                await call(ui.set_working_message, "Waiting")
                await until(lambda: "Waiting" in screen())
                await call(ui.set_working_visible, False)
                await until(lambda: "Waiting" not in screen() and "FOOTER" in screen())
                pipe.send_text("yes\r")
                self.assertEqual(await asyncio.wait_for(modal, 4), "yes")
                await until(lambda: "draft" in screen())
                self.assertEqual(prompts[-1].default_buffer.cursor_position, 4)
                await call(ui.set_working_visible, True)
                await until(lambda: "Waiting" in screen())
                release.set()
                await until(lambda: cli._turn_control is None and "Waiting" not in screen())
                self.assertEqual(prompts[-1].default_buffer.text, "draft")
                await call(ui.set_editor_text, "/reload")
                pipe.send_text("\r")
                await until(lambda: "FOOTER" not in screen() and prompts[-1].app.is_running)
                pipe.send_text("abort-me\r")
                await until(lambda: "Working" in screen())
                pipe.send_text("/abort\r")
                await until(lambda: cli._turn_control is None and "Working" not in screen())
                pipe.send_text("/exit\r")
                await asyncio.wait_for(run, 4)
            finally:
                release.set()
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()), patch.object(PromptSession, "prompt_async", observe):
            asyncio.run(exercise(pipe))

    def test_terminal_theme_switch_preserves_draft_widgets_and_preferences(self):
        from contextvars import copy_context
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.layout import Window
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        ui = self.resources.ui
        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.history = None
        contexts, prompts, widgets = [], [], []
        def capture(_):
            ui.set_widget("watch", lambda app, palette: widgets.append(palette) or Window(height=1))
            contexts.append(copy_context())
        self.resources.register_command("themes", "Capture the live UI", capture)
        cli.use_resources(self.resources)
        original = cli._prompt_session
        def prompt_session(pastes):
            prompts.append(original(pastes))
            return prompts[-1]
        cli._prompt_session = prompt_session
        async def until(check):
            async def wait():
                while not check():
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait(), 4)
        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("/themes\r")
                await until(lambda: contexts and prompts[0].app.is_running)
                prompt = prompts[0]
                async def call(method, *args):
                    return await asyncio.to_thread(contexts[0].run, method, *args)
                pipe.send_text("draft\x1b[D")
                await until(lambda: prompt.default_buffer.text == "draft" and prompt.default_buffer.cursor_position == 4)
                self.assertEqual([item["name"] for item in await call(ui.get_all_themes)], ["system", "dark", "light"])
                self.assertIsNone(await call(ui.get_theme, "missing"))
                settings = self.resources.home / "settings.json"
                settings.parent.mkdir(exist_ok=True, parents=True)
                settings.write_text('{"existing":true}', encoding="utf-8")
                self.assertEqual(await call(ui.set_theme, "dark"), {"success": True})
                saved = settings.read_bytes()
                self.assertEqual(json.loads(saved), {"existing": True, "theme": "dark"})
                self.assertEqual(Resources(self.root).settings["theme"], "dark")
                palette = await call(ui.get_theme, "light")
                self.assertEqual(widgets[0].name, "dark")
                palette["accent"] = "#123456"
                self.assertEqual(await call(ui.set_theme, palette), {"success": True})
                self.assertEqual(widgets[0]["accent"], "#123456")
                self.assertEqual(prompt.app.style.get_attrs_for_style_str("class:prompt").color, "123456")
                self.assertEqual(prompt.default_buffer.cursor_position, 4)
                self.assertEqual(await call(ui.get_editor_text), "draft")
                with patch("resources.os.replace", side_effect=OSError("disk full")):
                    self.assertEqual(await call(ui.set_theme, "light"), {"success": False, "error": "disk full"})
                self.assertEqual((await call(lambda: ui.theme))["accent"], "#123456")
                self.assertFalse((await call(ui.set_theme, "missing"))["success"])
                self.assertEqual(cli.theme.name, "system")
                await call(ui.set_editor_text, "/theme light")
                pipe.send_text("\r")
                await until(lambda: cli.theme.name == "light")
                self.assertEqual(settings.read_bytes(), saved)
                pipe.send_text("/exit\r")
                await asyncio.wait_for(run, 4)
            finally:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()):
            asyncio.run(exercise(pipe))

    def test_sdk_tool_expansion_and_preview_lengths(self):
        from io import StringIO
        from rich.console import Console
        from tui.chat import ChatCli

        ui = self.resources.ui
        self.assertFalse(ui.get_tools_expanded())
        ui.set_tools_expanded(True)
        self.assertFalse(ui.get_tools_expanded())
        with self.assertRaises(ValueError):
            ui.set_tools_expanded("false")

        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        result = {"ok": True, "output": "[/literal]" + "x" * 190 + "AFTER_PREVIEW" + "x" * 4000 + "AFTER_LIMIT"}
        output = StringIO()
        cli.console = Console(file=output, width=5000, color_system=None)
        def display(fields):
            if fields["method"] == "getToolsExpanded":
                return cli.tool_output_expanded
            cli.set_tools_expanded(fields["expanded"])
        self.agent.ui = display
        def inspect(_):
            for state in (False, True, False):
                ui.set_tools_expanded(state)
                self.assertIs(ui.get_tools_expanded(), state)
                cli.on_action_finished({"name": "fixture"}, result)
        self.resources.register_command("inspect-output", "Inspect tool output", inspect)
        self.agent.prompt("/inspect-output")
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all("[/literal]" in line and "AFTER_LIMIT" not in line for line in lines))
        self.assertEqual(["AFTER_PREVIEW" in line for line in lines], [False, True, False])

    def test_terminal_tool_expansion_shortcut_command_history_and_active_turn(self):
        from contextvars import copy_context
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.history = None
        cli.persist = False
        ui = self.resources.ui
        contexts, prompts = [], []
        entered, record, finish = (threading.Event() for _ in range(3))
        def expand(_):
            contexts.append(copy_context())
            self.assertFalse(ui.get_tools_expanded())
            ui.set_tools_expanded(True)
            ui.set_tools_expanded(True)
        self.resources.register_command("expand-results", "Expand output", expand)
        cli.use_resources(self.resources)
        cli.session.add_message("tool", "PREVIOUS-BRANCH-OUTPUT").pi_fields["toolName"] = "read"
        cli.session.add_message("assistant", "[action] tool inspect")
        cli.session.add_message("assistant", "[action-result]\n" + "\n".join(f"row-{i:02}" for i in range(30)))
        cli.session.add_message("user", "PRIVATE-QUESTION")
        def turn(*_):
            entered.set()
            if record.wait(5):
                cli.session.add_message("tool", "CHECKPOINT-OUTPUT").pi_fields["toolName"] = "read"
                cli._checkpoint()
            finish.wait(5)
        cli._complete_turn = turn
        original = cli._prompt_session
        def prompt_session(pastes):
            prompt = original(pastes)
            prompts.append(prompt)
            return prompt
        cli._prompt_session = prompt_session
        def screen():
            frame = prompts[-1].app.renderer.last_rendered_screen if prompts else None
            return "" if frame is None else "\n".join(
                "".join(row[x].char for x in sorted(row)).rstrip() for _, row in sorted(frame.data_buffer.items()))
        async def until(check):
            async def wait():
                while not check():
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(wait(), 4)
        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("/expand-results\r")
                await until(lambda: "row-00" in screen())
                self.assertNotIn("PRIVATE-QUESTION", screen())
                pipe.send_text("draft\x1b\x1b[6~")
                await until(lambda: "row-00" not in screen() and "draft" in screen())
                pipe.send_text("\x1b\x1b[5~\x1b\x1b[5~")
                await until(lambda: "PREVIOUS-BRANCH-OUTPUT" in screen())
                self.assertEqual(prompts[-1].default_buffer.text, "draft")
                pipe.send_text("\x0f")
                await until(lambda: not cli.tool_output_expanded and "PREVIOUS-BRANCH-OUTPUT" not in screen())
                self.assertFalse(await asyncio.to_thread(contexts[0].run, ui.get_tools_expanded))
                pipe.send_text("\r")
                self.assertTrue(await asyncio.to_thread(entered.wait, 4))
                pipe.send_text("/tools\r")
                await until(lambda: cli.tool_output_expanded and "row-00" in screen())
                self.assertTrue(await asyncio.to_thread(contexts[0].run, ui.get_tools_expanded))
                record.set()
                await until(lambda: "CHECKPOINT-OUTPUT" in screen())
                await asyncio.to_thread(contexts[0].run, ui.set_tools_expanded, False)
                await until(lambda: "CHECKPOINT-OUTPUT" not in screen())
                finish.set()
                await until(lambda: cli._turn_control is None and prompts[-1].app.is_running)
                config = self.resources.home
                config.mkdir(exist_ok=True, parents=True)
                (config / "keybindings.json").write_text('{"app.tools.expand":"f7"}', encoding="utf-8")
                pipe.send_text("/reload\r")
                await until(lambda: len(prompts) == 2 and prompts[-1].app.is_running)
                pipe.send_text("\x1b[18~")
                await until(lambda: "CHECKPOINT-OUTPUT" in screen())
                pipe.send_text("/tree 1\r")
                await until(lambda: "PREVIOUS-BRANCH-OUTPUT" in screen())
                self.assertNotIn("CHECKPOINT-OUTPUT", screen())
                pipe.send_text("/new other\r")
                await until(lambda: cli.session.name == "other" and "other >" in screen())
                self.assertTrue(cli.tool_output_expanded)
                self.assertNotIn("CHECKPOINT-OUTPUT", screen())
                self.assertNotIn("PREVIOUS-BRANCH-OUTPUT", screen())
                pipe.send_text("/exit\r")
                await asyncio.wait_for(run, 4)
            finally:
                record.set()
                finish.set()
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()):
            asyncio.run(exercise(pipe))

    def test_terminal_extension_display_layout_draft_and_reload(self):
        from contextvars import copy_context
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.layout import FormattedTextControl, Window
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.use_resources(self.resources)
        cli.history = None
        ui = self.resources.ui
        prompts, titles, turns, contexts, disposed = [], [], [], [], []
        chrome_events = []
        pressed_enter = threading.Event()
        class Output(DummyOutput):
            def set_title(self, title):
                titles.append(title)
            def clear_title(self):
                titles.append(None)
        original = cli._prompt_session
        def prompt_session(pastes):
            prompt = original(pastes)
            prompts.append(prompt)
            return prompt
        cli._prompt_session = prompt_session
        def header(app, theme):
            component = Window(FormattedTextControl("CUSTOM-HEADER"), height=1)
            component.set_expanded = lambda value: chrome_events.append(("expanded", value))
            component.dispose = lambda: chrome_events.append("header closed")
            return component
        def footer(app, theme, data):
            statuses = data.get_extension_statuses()
            component = Window(FormattedTextControl(lambda: "CUSTOM-FOOTER " + statuses.get("z", "")), height=1)
            component.dispose = lambda: chrome_events.append("footer closed")
            return component
        def factory(app, theme):
            self.assertIs(app, prompts[0].app)
            self.assertEqual(theme, cli.theme)
            ui.set_status("z", "SECOND")
            component = Window(FormattedTextControl("CUSTOM"), height=1)
            component.dispose = lambda: disposed.append("CUSTOM")
            return component
        def panel(_):
            ui.set_widget("moving", factory)
            ui.set_widget("notes", [f"ROW{i:02}" for i in range(12)], placement="belowEditor")
            ui.set_status("a", "  FIRST\r\nphase  ")
            ui.set_title("Panel")
            ui.set_editor_text("start")
            self.assertEqual(ui.get_editor_text(), "start")
        self.resources.register_command("panel", "Open panel", panel)

        def turn(text, control, confirm):
            turns.append(text)
            if text == "start!":
                contexts.append(copy_context())
                ui.input("Modal")
            else:
                pressed_enter.set()
        cli._complete_turn = turn

        def screen():
            frame = prompts[-1].app.renderer.last_rendered_screen if prompts else None
            if frame is None:
                return ""
            return "\n".join("".join(row[x].char for x in sorted(row)).rstrip()
                             for _, row in sorted(frame.data_buffer.items()))
        async def until(condition):
            async def poll():
                while not condition():
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(poll(), 5)

        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("/panel\r")
                await until(lambda: "FIRST phase SECOND" in screen() and "start" in screen())
                frame = screen()
                self.assertLess(frame.index("CUSTOM"), frame.index("start"))
                self.assertLess(frame.index("start"), frame.index("ROW00"))
                self.assertLess(frame.index("ROW09"), frame.index("FIRST phase SECOND"))
                self.assertIn("(widget truncated)", frame)
                self.assertNotIn("ROW10", frame)
                self.assertEqual(titles, ["Panel"])
                self.assertEqual(turns, [])
                pipe.send_text("!\r")
                await until(lambda: contexts and not prompts[-1].app.is_running)
                def replace():
                    ui.set_header(header)
                    ui.set_footer(footer)
                    ui.set_widget("moving", ["MOVED"], placement="belowEditor")
                    ui.set_widget("notes")
                    ui.set_status("a")
                    ui.set_editor_text("after\r\n\tmodal")
                    ui.paste_to_editor("!")
                    self.assertEqual(ui.get_editor_text(), "after\n    modal!")
                await asyncio.to_thread(contexts[0].run, replace)
                pipe.send_text("reply\r")
                await until(lambda: "MOVED" in screen() and "modal" in screen() and cli._turn_control is None)
                self.assertLess(screen().index("modal"), screen().index("MOVED"))
                self.assertLess(screen().index("CUSTOM-HEADER"), screen().index("modal"))
                self.assertLess(screen().index("MOVED"), screen().index("CUSTOM-FOOTER SECOND"))
                pipe.send_text("\x0f")
                await until(lambda: ("expanded", True) in chrome_events)
                self.assertNotIn("FIRST", screen())
                self.assertNotIn("CUSTOM", screen().splitlines())
                self.assertNotIn("ROW00", screen())
                self.assertEqual(disposed, ["CUSTOM"])
                old = prompts[-1].default_buffer.document
                self.assertEqual((old.text, old.cursor_position), ("after\n    modal!", len("after\n    modal!")))
                def invalid_footer(app, theme, data):
                    raise ValueError("factory failed")
                with self.assertRaisesRegex(ValueError, "factory failed"):
                    await asyncio.to_thread(contexts[0].run, ui.set_footer, invalid_footer)
                await until(lambda: "CUSTOM-FOOTER" not in screen() and "SECOND" in screen())
                await asyncio.to_thread(contexts[0].run, ui.set_editor_text, "")
                self.assertEqual(prompts[-1].default_buffer.text, "")
                self.assertEqual(turns, ["start!"])
                pipe.send_text("typed\r")
                self.assertTrue(await asyncio.to_thread(pressed_enter.wait, 3))
                await until(lambda: cli._turn_control is None)
                pipe.send_text("/reload\r")
                await until(lambda: len(prompts) == 2 and prompts[-1].app.is_running and screen())
                self.assertNotIn("MOVED", screen())
                self.assertNotIn("SECOND", screen())
                self.assertNotIn("CUSTOM-HEADER", screen())
                self.assertIn(cli.session.name + " >", screen())
                self.assertEqual(chrome_events, [("expanded", False), ("expanded", True), "footer closed", "header closed"])
                self.assertEqual(titles, ["Panel", None])
                pipe.send_text("/exit\r")
                await asyncio.wait_for(run, 3)
            finally:
                pipe.send_text("\x03")
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=Output()):
            asyncio.run(exercise(pipe))

    def test_autocomplete_setup_runtime_keyboard_cancellation_and_reload(self):
        from types import SimpleNamespace
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.completion import Completion
        from prompt_toolkit.document import Document
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        calls, delayed, built, prompts, turns = [], [], [], [], []
        closing = []
        def wrap(symbol):
            def factory(current):
                built.append(symbol)
                async def suggest(doc, *, force, signal):
                    before = doc.current_line_before_cursor
                    calls.append((symbol, before, force))
                    if before.endswith("$old") and symbol == "$":
                        delayed.append(signal)
                        try:
                            await asyncio.Event().wait()
                        except asyncio.CancelledError:
                            return [Completion("STALE")]
                    if before == "$closing" and symbol == "$":
                        try:
                            await signal.wait()
                        finally:
                            closing.append(signal.is_set())
                        return []
                    if before.endswith(symbol) or (force and symbol == "$" and before == "manual"):
                        return [Completion(symbol + word, start_position=-1) for word in ("one", "two")]
                    if force and before == "solo" and symbol == "$":
                        return [Completion("only", start_position=-4)]
                    if force and before == "manual1" and symbol == "$":
                        return [Completion("narrowed", start_position=-7)]
                    return await current.get_suggestions(doc, force=force, signal=signal)
                def apply(doc, item):
                    if item.text == "$two":
                        return Document(doc.text_before_cursor[:-1] + "TWO\n" + doc.text_after_cursor,
                                        len(doc.text_before_cursor) + 3)
                    return current.apply_completion(doc, item)
                return SimpleNamespace(trigger_characters=[symbol], get_suggestions=suggest, apply_completion=apply,
                                       should_trigger_file_completion=lambda doc: doc.text != "veto")
            return factory

        extension = self.root / "suggest.py"
        extension.write_text('from fixture_autocomplete import wrap\n'
                             'def setup(api):\n'
                             '    api.ui.add_autocomplete_provider(wrap("$"))\n'
                             '    api.register_command("more", "More suggestions", lambda _: '
                             'api.ui.add_autocomplete_provider(wrap("%")))\n', encoding="utf-8")
        self.resources.extra_extensions = (extension,)
        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.history = None
        cli._complete_turn = lambda text, *_: turns.append(text)
        original = cli._prompt_session
        def session(pastes):
            prompt = original(pastes)
            prompts.append(prompt)
            return prompt
        cli._prompt_session = session

        async def until(condition):
            async def poll():
                while not condition():
                    await asyncio.sleep(0.005)
            await asyncio.wait_for(poll(), 4)
        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                await until(lambda: prompts and prompts[0].app.is_running)
                pipe.send_text("/more\r")
                await until(lambda: built == ["$", "$", "%"] and prompts[0].app.is_running)
                buffer = prompts[0].default_buffer
                def items():
                    return [item.text for item in buffer.complete_state.completions] if buffer.complete_state else []
                pipe.send_text("x%")
                await until(lambda: buffer.text == "x%")
                self.assertFalse(any(before == "x%" for _, before, _ in calls))
                buffer.document = Document("中文，($tail", len("中文，($"))
                await until(lambda: items() == ["$one", "$two"])
                self.assertEqual([symbol for symbol, before, _ in calls if before == "中文，($"], ["%", "$"])
                pipe.send_text("\x1b[B\t")
                await until(lambda: buffer.text == "中文，(TWO\ntail")
                self.assertEqual(buffer.document.text_after_cursor, "tail")
                self.assertEqual(turns, [])
                buffer.document = Document("$old")
                await until(lambda: delayed)
                pipe.send_text(" %")
                await until(lambda: items() == ["%one", "%two"])
                self.assertTrue(delayed[0].is_set())
                pipe.send_text("\r")
                await until(lambda: buffer.text == "$old %one")
                buffer.document = Document("manual")
                pipe.send_text("\t")
                await until(lambda: items() == ["$one", "$two"])
                self.assertIn(("$", "manual", True), calls)
                pipe.send_text("1")
                await until(lambda: items() == ["narrowed"])
                self.assertEqual(buffer.text, "manual1")
                pipe.send_text("\t")
                await until(lambda: buffer.text == "narrowed")
                buffer.document = Document("veto")
                pipe.send_text("\t")
                await asyncio.sleep(0.06)
                self.assertFalse(items())
                self.assertFalse(any(before == "veto" for _, before, _ in calls))
                buffer.document = Document("solo")
                pipe.send_text("\t")
                await until(lambda: buffer.text == "only")
                buffer.document = Document("/mor")
                await until(lambda: "/more" in items())
                with tempfile.TemporaryDirectory(dir=self.root) as directory:
                    (Path(directory) / "check-file.txt").touch()
                    buffer.document = Document("@" + Path(directory).as_posix() + "/chec")
                    await until(lambda: "check-file.txt" in items())
                    pipe.send_text("\t")
                    await until(lambda: buffer.text.endswith("/check-file.txt"))
                buffer.document = Document("/reload")
                await until(lambda: "/reload" in items())
                pipe.send_text("\r")
                await until(lambda: len(prompts) == 2 and prompts[1].app.is_running)
                self.assertEqual(built, ["$", "$", "%", "$"])
                pipe.send_text("%")
                await until(lambda: prompts[1].default_buffer.text == "%")
                await asyncio.sleep(0.06)
                self.assertIsNone(prompts[1].default_buffer.complete_state)
                prompts[1].default_buffer.document = Document("")
                pipe.send_text("$")
                await until(lambda: prompts[1].default_buffer.complete_state)
                pipe.send_text("closing")
                await until(lambda: ("$", "$closing", False) in calls)
                pipe.send_text("\x1bq")
                await asyncio.wait_for(run, 4)
                self.assertEqual(closing, [True])
            finally:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        with patch.dict(sys.modules, {"fixture_autocomplete": SimpleNamespace(wrap=wrap)}), \
                patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()):
            self.resources.reload()
            cli.use_resources(self.resources)
            self.assertEqual(built, [])
            asyncio.run(exercise(pipe))

    def test_footer_follows_worktree_head_and_releases_branch_listeners(self):
        from types import SimpleNamespace
        from tui.terminal_footer import FooterData

        metadata = self.root / "metadata"
        checkout = self.root / "checkout"
        metadata.mkdir()
        checkout.mkdir()
        (checkout / ".git").write_text("gitdir: ../metadata\n", encoding="utf-8")
        head = metadata / "HEAD"
        head.write_text("ref: refs/heads/feature/one\n", encoding="utf-8")
        async def scenario():
            statuses = {"a": " initial "}
            data = FooterData(SimpleNamespace(), statuses, lambda: None)
            read_only = data.get_extension_statuses()
            with self.assertRaises(TypeError):
                read_only["a"] = "changed"
            statuses["b"] = "updated"
            self.assertEqual(read_only["b"], "updated")
            changed = asyncio.Event()
            callback = Mock(side_effect=changed.set)
            try:
                self.assertEqual(data.get_git_branch(), "feature/one")
                unsubscribe = data.on_branch_change(callback)
                replacement = metadata / "HEAD.lock"
                replacement.write_text("a" * 40 + "\n", encoding="utf-8")
                replacement.replace(head)
                await asyncio.wait_for(changed.wait(), 4)
                self.assertEqual(data.get_git_branch(), "detached")
                unsubscribe()
                unsubscribe()
                changed.clear()
                data.on_branch_change(changed.set)
                head.unlink()
                await asyncio.wait_for(changed.wait(), 4)
                self.assertIsNone(data.get_git_branch())
                callback.assert_called_once_with()
            finally:
                data._close()
                await asyncio.gather(data._watcher, return_exceptions=True)
            self.assertTrue(data._watcher.cancelled())
        with patch("tui.terminal_footer.Path.cwd", return_value=checkout):
            asyncio.run(scenario())

    def test_replacing_a_draft_retires_markers_and_preserves_undo(self):
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.document import Document
        from tui.terminal_draft import DraftPastes

        pastes = DraftPastes()
        body = "x" * 1001
        buffer = Buffer(document=Document("LR", 1))
        buffer.document = pastes.paste(buffer.document, body)
        marker = buffer.document.text_before_cursor[1:]
        buffer.save_to_undo_stack()
        buffer.insert_text("!")
        pastes.clear(buffer)
        buffer.save_to_undo_stack()
        buffer.document = Document(marker)
        self.assertEqual(pastes.expand(buffer.text), marker)
        buffer.undo()
        self.assertEqual(buffer.text, "L" + body + "!R")
        buffer.undo()
        self.assertEqual(buffer.text, "L" + body + "R")
        buffer.redo()
        self.assertEqual(buffer.cursor_position, len(body) + 2)

    def test_folded_paste_is_editable_and_enters_history_as_full_text(self):
        from contextvars import copy_context
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        cli = ChatCli("openai", "fixture", self.root / "knowledge", session_manager=self.agent.session_manager)
        cli.history = InMemoryHistory()
        cli.use_resources(self.resources)
        ui = self.resources.ui
        contents = "\n".join(str(n) for n in range(12))
        marker = "[paste #1 +12 lines]"
        contexts, turns, prompts = [], [], []
        def prepare(_):
            contexts.append(copy_context())
            ui.set_editor_text("LR")
        self.resources.register_command("prepare", "Prepare draft", prepare)
        cli._complete_turn = lambda text, *_: turns.append(text)
        original = cli._prompt_session
        def session(pastes):
            prompt = original(pastes)
            prompts.append(prompt)
            return prompt
        cli._prompt_session = session
        async def until(condition):
            async def wait():
                while not condition():
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(wait(), 4)

        async def exercise(pipe):
            run = asyncio.create_task(run_terminal(cli))
            try:
                pipe.send_text("/prepare\r")
                await until(lambda: prompts and prompts[0].default_buffer.text == "LR")
                buffer = prompts[0].default_buffer
                pipe.send_text("\x1b[D")
                await until(lambda: buffer.cursor_position == 1)
                await asyncio.to_thread(contexts[0].run, ui.paste_to_editor, contents)
                self.assertEqual(buffer.text, "L" + marker + "R")
                self.assertEqual(await asyncio.to_thread(contexts[0].run, ui.get_editor_text), "L" + contents + "R")
                pipe.send_text("\x7f")
                await until(lambda: buffer.text == "LR")
                pipe.send_text("\x1b[200~" + contents + "\x1b[201~!\r")
                await until(lambda: turns)
                self.assertEqual(turns, ["L" + contents + "!R"])
                self.assertIn(turns[0], cli.history.get_strings())
                self.assertEqual(await asyncio.to_thread(contexts[0].run, ui.get_editor_text), "")
                await until(lambda: cli._turn_control is None and prompts[0].app.is_running)
                pipe.send_text("/exit\r")
                await asyncio.wait_for(run, 3)
            finally:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        self.assertEqual(ui.get_editor_text(), "")
        ui.paste_to_editor("no display")
        with patch.dict(os.environ, {"TERM": "xterm"}), create_pipe_input() as pipe, \
                create_app_session(input=pipe, output=DummyOutput()):
            asyncio.run(exercise(pipe))

    def test_terminal_extension_editor_reads_back_external_changes_before_submit(self):
        import shlex
        from prompt_toolkit import PromptSession
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.terminal_agent import terminal_dialog

        editor = self.root / "fixture editor.py"
        editor.write_text("from pathlib import Path\nimport sys\np = Path(sys.argv[1])\n"
                          "assert p.read_text(encoding='utf-8').rstrip('\\n') == 'original'\n"
                          "p.write_text('revised\\nline', encoding='utf-8')\n", encoding="utf-8")
        original = PromptSession.prompt_async
        async def exercise(pipe):
            updated = asyncio.Event()
            async def watch(prompt, message, **kwargs):
                def edited(buffer):
                    if buffer.text == "revised\nline":
                        updated.set()
                prompt.default_buffer.on_text_changed += edited
                return await original(prompt, message, **kwargs)
            with patch.object(PromptSession, "prompt_async", watch):
                pipe.send_text("\x07")
                dialog = asyncio.create_task(terminal_dialog({"method": "editor", "title": "Edit", "prefill": "original"}))
                try:
                    await asyncio.wait_for(updated.wait(), 4)
                    self.assertFalse(dialog.done())
                    pipe.send_text("\r")
                    self.assertEqual(await asyncio.wait_for(dialog, 3), "revised\nline")
                finally:
                    dialog.cancel()
                    await asyncio.gather(dialog, return_exceptions=True)
        with patch.dict(os.environ, {"TERM": "xterm", "VISUAL": shlex.join([sys.executable, str(editor)])}), \
                create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            asyncio.run(exercise(pipe))
