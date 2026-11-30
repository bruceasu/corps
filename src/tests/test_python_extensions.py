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
        from chat import ChatCli
        from terminal_agent import run_terminal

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
            if isinstance(message, str) and message.startswith("Write file?"):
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
