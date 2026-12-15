import io
import json
import os
import subprocess
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _runtime.context import compact
from _runtime.clients.anthropic import anthropic_request, anthropic_response
from _runtime.clients.gemini import gemini_request, gemini_response
from _runtime.llm_runtime import LlmErrorKind, LlmInvocationError, LlmMessage, LlmRequest, LlmResult, LlmToolCall, \
    StructuredOutputContract, _read_native_stream, generate_llm_text, invoke_structured_llm
from _runtime.turn_control import TurnControl
from agent_rpc import json_writer, serve
from orchestrator import DPEFOrchestrator
from resources import Resources
from session import ChatSession, SessionManager


class PiRuntimeTest(unittest.TestCase):
    def test_rpc_rejects_invalid_and_oversized_images_before_starting_turn(self):
        import base64
        from agent import Agent
        from agent_rpc import MAX_IMAGE_BYTES

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = Agent("openai", "fixture", knowledge_dir=root / "kb", session_manager=SessionManager(root / "sessions"))
            payload = base64.b64encode(b"x" * (MAX_IMAGE_BYTES + 1)).decode()
            valid = {"type": "image", "mimeType": "image/png", "data": "eA=="}
            inputs = [[{**valid, "data": payload}], [{**valid, "data": "not base64"}], [valid] * 5,
                      [{**valid, "mimeType": "text/html"}], {"invalid": True}]
            source = io.BytesIO(b"".join((json.dumps({"id": str(i), "type": "prompt", "message": "look", "images": items})
                                          + "\n").encode() for i, items in enumerate(inputs)))
            records = []
            with patch.object(agent, "prompt") as prompt:
                serve(agent, source, records.append)
            prompt.assert_not_called()
            self.assertEqual([(r["id"], r["success"]) for r in records], [(str(i), False) for i in range(len(inputs))])

    def test_rpc_accepts_large_image_only_prompt_through_jsonl(self):
        import base64
        import random
        from PIL import Image
        from agent import Agent

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = Agent("openai", "fixture", knowledge_dir=root / "kb", session_manager=SessionManager(root / "sessions"))
            png = io.BytesIO()
            Image.frombytes("RGB", (640, 640), random.Random(1).randbytes(640 * 640 * 3)).save(png, format="PNG")
            data = base64.b64encode(png.getvalue()).decode()
            msg = {"type": "prompt", "id": "picture", "message": "",
                   "images": [{"type": "image", "mimeType": "image/png", "data": data}]}
            records = []
            received = []
            def answer(request, **kwargs):
                received.append(request.messages[-1].images[0]["data"])
                return LlmResult("picture received", "openai", "fixture", 0, "stop")
            with patch("orchestrator.invoke_llm", side_effect=answer):
                serve(agent, io.BytesIO((json.dumps(msg) + "\n").encode()), records.append)
            self.assertTrue(records[0]["success"])
            self.assertGreater(len(data), 1024 * 1024)
            self.assertTrue(received == [data])

    def test_rpc_title_model_and_global_retry_setting_survive_process_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            config.mkdir()
            (config / "settings.json").write_text('{"retry":{"baseDelayMs":1234},"theme":"keep"}', encoding="utf-8")
            (config / "models.json").write_text(json.dumps({"providers": {"fixture-api": {
                "baseUrl": "http://127.0.0.1:9/v1", "apiKeyEnv": "FIXTURE_KEY",
                "models": ["one", {"id": "two", "reasoning": True}]}}}), encoding="utf-8")
            manager = SessionManager(root / "sessions")
            manager.save_session(ChatSession("original"))
            env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root), "CORPS_CONFIG_DIR": str(config),
                   "FIXTURE_KEY": "offline"}
            cmd = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "main.py"), "--mode", "rpc",
                   "--no-mcp", "--no-extensions", "--session", "original", "--session-dir", str(manager.session_dir)]
            def run(extra, *commands):
                payload = "".join(json.dumps(command) + "\n" for command in commands)
                out = subprocess.run(cmd + extra, cwd=root, env=env, input=payload.encode(), capture_output=True,
                                     timeout=10, check=True)
                records = [json.loads(line) for line in out.stdout.splitlines()]
                replies = [r for r in records if r["type"] == "response"]
                self.assertEqual([r["command"] for r in replies], [cmd["type"] for cmd in commands])
                self.assertTrue(all(r["success"] for r in replies), records)
                return replies
            run(["--provider", "fixture-api", "--model", "one"], {"type": "set_session_name", "name": "My review"},
                {"type": "set_model", "provider": "fixture-api", "modelId": "two"},
                {"type": "set_thinking_level", "level": "high"}, {"type": "set_auto_retry", "enabled": False})
            state = run([], {"type": "get_state"})[0]["data"]
            self.assertEqual((state["sessionId"], state["sessionName"], state["model"]["id"], state["thinkingLevel"]),
                             ("original", "My review", "two", "high"))
            self.assertEqual(Path(state["sessionFile"]), manager.get_session_path("original"))
            self.assertEqual(json.loads((config / "settings.json").read_text()),
                             {"retry": {"enabled": False, "baseDelayMs": 1234}, "theme": "keep"})

    def test_steering_image_survives_a_tool_boundary_and_grouped_followups_stay_distinct(self):
        from agent import Agent
        image = {"mime": "image/png", "data": "eA=="}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = Agent("openai", "fixture", knowledge_dir=root / "kb", session_manager=SessionManager(root / "sessions"))
            agent.followup_mode = "all"
            control = agent.new_control()
            call = LlmToolCall("once", "dispatch_tool", json.dumps({"action": "tool", "name": "read-file", "args": {"path": "fixture"}}))
            seen = []
            def respond(request, **kwargs):
                seen.append([(m.content, list(m.images)) for m in request.messages if m.role == "user"])
                if len(seen) == 1:
                    control.enqueue("inspect", images=[image])
                    control.enqueue("next", followup=True)
                    control.enqueue("last", images=[image], followup=True)
                    return LlmResult("", "openai", "fixture", 1, "tool_calls", tool_calls=(call,))
                return LlmResult("ok", "openai", "fixture", 1, "stop")
            with patch("orchestrator.invoke_llm", side_effect=respond), patch.object(
                    agent.orchestrator, "_execute_action", return_value={"ok": True, "output": "read"}) as execute:
                agent.prompt("start", control=control)
            execute.assert_called_once()
            self.assertEqual(len(seen), 3)
            self.assertEqual(seen[1][-1], ("inspect", [image]))
            self.assertEqual(seen[2][-2:], [("next", []), ("last", [image])])
            restored = agent.session_manager.load_session(agent.session.name)
            self.assertEqual([(r.content, r.images) for r in restored.messages if r.role == "user"], seen[2])

    def test_transient_retry_budget_and_permanent_errors(self):
        from agent import Agent
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for kind, expected in ((LlmErrorKind.TRANSIENT, 3), (LlmErrorKind.AUTHENTICATION, 1)):
                events = []
                agent = Agent("openai", "fixture", persist=False, knowledge_dir=root / "kb",
                              session_manager=SessionManager(root / "sessions"), emit=events.append)
                agent.max_retries, agent.retry_delay_ms = 2, 0
                with patch("orchestrator.invoke_llm", side_effect=LlmInvocationError("failed", kind)) as invoke:
                    with self.assertRaises(LlmInvocationError):
                        agent.prompt("summarize")
                self.assertEqual(invoke.call_count, expected)
                self.assertEqual([r["attempt"] for r in events if r["type"] == "auto_retry_start"],
                                 list(range(1, expected)))
                ends = [r["success"] for r in events if r["type"] == "auto_retry_end"]
                self.assertEqual(ends, [False] if expected > 1 else [])

    def test_context_retry_starts_a_fresh_stream_after_truncation(self):
        from agent import Agent

        with tempfile.TemporaryDirectory() as tmp:
            events = []
            agent = Agent("openai", "fixture", knowledge_dir=Path(tmp) / "knowledge",
                          session_manager=SessionManager(Path(tmp) / "sessions"), emit=events.append)
            replies = iter([("first", "length"), ("second", "stop")])

            def reply(request, *, on_delta, on_stream_info, **_):
                text, reason = next(replies)
                on_stream_info(rawStopReason=reason, responseId=text)
                on_delta("text", text)
                return LlmResult(text, "openai", "fixture", 1, reason)

            control = agent.new_control()
            control.auto_compact = True
            agent.session.add_message("user", "earlier request")
            agent.session.add_message("assistant", "earlier reply")
            with patch("_runtime.context.summarize", return_value="summary") as compact, patch("orchestrator.invoke_llm", side_effect=reply):
                self.assertEqual(agent.prompt("go", control=control), "second")
            compact.assert_called_once()
            ended = [e["message"] for e in events if e["type"] == "turn_end"]
            self.assertEqual([(m["stopReason"], m["responseId"], m["content"][0]["text"]) for m in ended],
                             [("length", "first", "first"), ("stop", "second", "second")])

    def test_cancel_during_tool_batch_records_skipped_call_without_running_it(self):
        from agent import Agent

        with tempfile.TemporaryDirectory() as tmp:
            events = []
            agent = Agent("openai", "fixture", knowledge_dir=Path(tmp) / "knowledge",
                          session_manager=SessionManager(Path(tmp) / "sessions"), emit=events.append)
            control = agent.new_control()
            calls = tuple(LlmToolCall(f"call_{index}", "dispatch_tool", json.dumps(
                {"action": "tool", "name": "read-file", "args": {"path": str(index)}})) for index in range(2))
            batch = LlmResult("", "openai", "fixture", 1, "tool_calls", tool_calls=calls)

            def first(*_args):
                control.stop.set()
                return {"ok": True, "output": "completed"}

            with patch("orchestrator.invoke_llm", return_value=batch) as invoke, patch.object(
                    agent.orchestrator, "_execute_action", side_effect=first) as execute:
                agent.prompt("read both", control=control)
            execute.assert_called_once()
            invoke.assert_called_once()
            turns = [event for event in events if event["type"] == "turn_end"]
            self.assertEqual(len(turns), 1)
            self.assertEqual([(r["toolCallId"], r["isError"]) for r in turns[0]["toolResults"]],
                             [("call_0", False), ("call_1", True)])
            self.assertIn("skipped", turns[0]["toolResults"][1]["content"][0]["text"])
            lifecycle = [(e["type"], e.get("isError")) for e in events if e.get("toolCallId") == "call_1"]
            self.assertEqual(lifecycle, [("tool_execution_start", None), ("tool_execution_end", True)])
            self.assertEqual([event["type"] for event in events[-3:]], ["turn_end", "agent_end", "agent_settled"])
            restored = agent.session_manager.load_session(agent.session.name)
            self.assertEqual([row.tool_call_id for row in restored.messages if row.role == "tool"], ["call_0", "call_1"])

    def test_terminal_session_picker_opens_filtered_name_and_can_cancel(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.session_picker import pick_from_names

        for text, expected in (("old\r", "project-old"), ("zzz\x03", None), ("\x1b", None)):
            with self.subTest(text=text), create_pipe_input() as pipe:
                pipe.send_text(text)
                self.assertEqual(pick_from_names(["latest", "project-old"],
                                 PromptSession(input=pipe, output=DummyOutput())), expected)

    def test_resume_without_a_tty_lists_sessions_and_exits_before_chat(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sessions = SessionManager(root / "sessions")
            sessions.save_session(ChatSession("previous"))
            env = {**os.environ, "CORPS_CONFIG_DIR": str(root / "config"), "PYTHONIOENCODING": "utf-8"}
            command = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "main.py"),
                       "--no-mcp", "--no-extensions", "--session-dir", str(sessions.session_dir), "--resume"]
            listing = subprocess.run(command, input="", capture_output=True, text=True, cwd=root, env=env, timeout=10)
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertIn("previous", listing.stderr.splitlines())
            self.assertEqual(listing.stdout, "")
            self.assertEqual([p.stem for p in sessions.list_sessions()], ["previous"])

    def test_terminal_resume_command_opens_selected_session_inside_running_loop(self):
        import asyncio
        from threading import get_ident
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal
        from tui import session_picker

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sessions = SessionManager(root / "sessions")
            sessions.save_session(ChatSession("project-old"))
            cli = ChatCli("openai", "fixture", root / "knowledge", session_manager=sessions)
            cli.console = None
            resources = Resources(root, config_home=root / "config")
            ui_thread = get_ident()
            callback_threads = []
            def remap(data):
                if data == "#":
                    callback_threads.append(get_ident())
                    return {"data": "old"}
            resources.register_command("map-key", "Map a picker key", lambda _: resources.ui.on_terminal_input(remap))
            cli.use_resources(resources)
            opened, selected = Event(), Event()
            pick = session_picker.pick_from_names

            def choose(names, prompt):
                opened.set()
                result = pick(names, prompt)
                selected.set()
                return result

            async def scenario(pipe):
                task = asyncio.create_task(run_terminal(cli))
                try:
                    pipe.send_text("/map-key\r/resume\r")
                    self.assertTrue(await asyncio.to_thread(opened.wait, 3))
                    pipe.send_text("#\r")
                    self.assertTrue(await asyncio.to_thread(selected.wait, 3))
                    pipe.send_text("/exit\r")
                    await asyncio.wait_for(task, 3)
                finally:
                    pipe.send_text("\x03")
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            class TerminalOutput(DummyOutput):
                stdout = sys.stdout

            with patch.dict(os.environ, {"TERM": "dumb"}), create_pipe_input() as pipe, \
                 create_app_session(input=pipe, output=TerminalOutput()), \
                 patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True), \
                 patch("tui.session_picker.pick_from_names", side_effect=choose):
                asyncio.run(scenario(pipe))
            self.assertEqual(cli.session.name, "project-old")
            self.assertEqual(callback_threads, [ui_thread])

    def test_clipboard_image_is_only_attached_when_its_draft_marker_is_submitted(self):
        from tui.chat import ChatCli
        from prompt_toolkit.buffer import Buffer
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is unavailable in this interpreter")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cli = ChatCli("openai", "fixture", root / "knowledge", session_manager=SessionManager(root / "sessions"))
            cli.console = None
            cli.orchestrator.run_task = Mock(return_value="done")
            draft = Buffer()
            with patch("PIL.ImageGrab.grabclipboard", side_effect=lambda: Image.new("RGB", (1, 1))):
                cli._paste_image(draft)
                dropped = draft.text
                draft.reset()
                cli._paste_image(draft)
            self.assertNotIn(dropped, cli._clipboard_images)
            marker = draft.text
            cli._complete_turn(f"describe {marker}")
            restored = cli.session_manager.load_session(cli.session.name)
            self.assertEqual(restored.messages[0].content, "describe [Image attachment: clipboard]")
            self.assertEqual(restored.messages[0].images[0]["mime"], "image/png")
            self.assertTrue(restored.messages[0].images[0]["data"].startswith("iVBOR"))
            with self.assertRaisesRegex(ValueError, "again"):
                cli._complete_turn(marker)

    def test_gemini_replays_opaque_tool_signature_and_matches_response(self):
        part = {"functionCall": {"name": "dispatch_tool", "args": {"name": "read"}, "id": "call"},
                "thoughtSignature": "opaque-signature"}
        response = SimpleNamespace(json=lambda: {"candidates": [{"finishReason": "STOP", "content": {"parts": [part]}}]})
        result = gemini_response(response, "fixture", False, None, None)
        self.assertEqual(result.finish_reason, "tool_calls")
        body = gemini_request([LlmMessage("user", "go"), LlmMessage("assistant", "", result.tool_calls),
                              LlmMessage("tool", "actual result", tool_call_id="call")], ())
        self.assertEqual(body["contents"][1]["parts"][0], part)
        self.assertEqual(body["contents"][2]["parts"][0]["functionResponse"]["id"], "call")

    def test_anthropic_completion_requires_message_stop_and_keeps_tool_pairs(self):
        call = LlmToolCall("alpha", "dispatch_tool", "{}")
        body = anthropic_request("fixture", [LlmMessage("user", "go"), LlmMessage("assistant", "", (call,)),
                                              LlmMessage("tool", "tool result", tool_call_id="alpha")], (), True)
        self.assertEqual(body["messages"][-1]["content"][0]["tool_use_id"], "alpha")
        events = [
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "alpha", "name": "dispatch_tool"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
        ]
        finish = [{"type": "message_delta", "delta": {"stop_reason": "tool_use"}}, {"type": "message_stop"}]

        def complete(records):
            response = SimpleNamespace(iter_lines=lambda: (b"data: " + json.dumps(item).encode() for item in records))
            return anthropic_response(response, "fixture", True, None, None)

        self.assertEqual(complete(events).finish_reason, "unknown")
        self.assertEqual(complete([*events, *finish]).finish_reason, "unknown")
        result = complete([*events, {"type": "content_block_stop", "index": 0}, *finish])
        self.assertEqual((result.finish_reason, result.tool_calls), ("tool_calls", (call,)))

    def test_stream_waits_for_complete_tool_parts_and_closes(self):
        def chunk(text=None, tool_calls=(), finish=None):
            delta = SimpleNamespace(content=text, tool_calls=tool_calls)
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)])

        def fragment(identity, name, args):
            return SimpleNamespace(index=0, id=identity, function=SimpleNamespace(name=name, arguments=args))

        stream = Mock()
        stream.__iter__ = lambda _: iter([chunk("hello"), chunk(tool_calls=[fragment("tool-1", "dispatch_tool", '{"a":')]),
                                           chunk(tool_calls=[fragment(None, None, '1}')], finish="tool_calls")])
        shown = Mock()
        response = _read_native_stream(stream, "openai", "test", shown, None)
        self.assertEqual(response.tool_calls, (LlmToolCall("tool-1", "dispatch_tool", '{"a":1}'),))
        self.assertEqual(response.finish_reason, "tool_calls")
        shown.assert_called_once_with("text", "hello")
        stream.close.assert_called_once()

    def test_stop_during_tool_batch_records_skips_and_recovers_queued_input(self):
        control = TurnControl()
        control.enqueue("later", followup=True)
        session = ChatSession("runtime")
        session.add_message("user", "Run both tasks")
        loop = DPEFOrchestrator.__new__(DPEFOrchestrator)
        loop.max_steps = 5
        loop.knowledge_store = SimpleNamespace(_bounded_redacted_text=lambda text, limit: text[:limit])
        loop._build_capability_index = lambda: {"candidates": [{"name": "tool", "kind": "tool"}]}
        loop._planning_memory_context = lambda _: ""
        calls = tuple(LlmToolCall(str(index), "dispatch_tool", json.dumps({"action": "tool", "name": "tool", "args": {"n": index}}))
                      for index in range(2))

        def execute(*args):
            control.stop.set()
            return {"ok": True, "output": "Finished the first operation"}

        with patch("orchestrator.invoke_llm", return_value=LlmResult("", "openai", "test", 0, "tool_calls", tool_calls=calls)), \
                patch.object(loop, "_execute_action", side_effect=execute) as dispatch:
            self.assertIn("cancelled", loop.run_task(session, "openai", "test", control=control))
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual([row.tool_call_id for row in session.messages if row.role == "tool"], ["0", "1"])
        self.assertIn("skipped", session.messages[-1].content)
        self.assertEqual(control.recover(), ["later"])

    def test_rotation_cancelled_during_provider_response_never_dispatches(self):
        control = TurnControl()
        session = ChatSession("rotation")
        session.add_message("user", "Run the task")
        loop = DPEFOrchestrator.__new__(DPEFOrchestrator)
        loop.max_steps = 3
        loop._build_prompt_for_state = Mock(return_value="fixture")
        fake = LlmResult('{"action":"tool","name":"tool","args":{}}', "fixture", "fixture", 0, "stop")

        def cancel_during_request(*args, **kwargs):
            control.stop.set()
            return fake, {}

        with patch("orchestrator.generate_llm_text", return_value="- [ ] Run the tool"), \
                patch("orchestrator.invoke_structured_llm", side_effect=cancel_during_request), \
                patch.object(loop, "_execute_action") as dispatch:
            result = loop.run_task(session, "rotation", "rotation", control=control)
        self.assertIn("cancelled", result)
        dispatch.assert_not_called()

    def test_cancellation_stops_rotation_and_structured_repair_requests(self):
        stop = Event()

        def fail(*args, **kwargs):
            stop.set()
            raise OSError("cancelled fixture")

        entries = [{"provider": "test", "model": "one"}, {"provider": "test", "model": "two"}]
        with patch("_runtime.llm_runtime._rotator.get_available_models", return_value=entries), \
                patch("_runtime.llm_runtime._generate_single_llm", side_effect=fail) as call:
            with self.assertRaises(LlmInvocationError) as caught:
                generate_llm_text("rotation", "rotation", "fixture", cancelled=stop.is_set)
        self.assertEqual(caught.exception.kind, LlmErrorKind.CANCELLED)
        call.assert_called_once()

        stop.clear()
        request = LlmRequest.from_prompt("openai", "fixture", "request", output_contract=StructuredOutputContract("action", ["name"]))

        def invalid(*args, **kwargs):
            stop.set()
            return LlmResult("not-json", "fixture", "fixture", 0, "stop")

        with patch("_runtime.llm_runtime.invoke_llm", side_effect=invalid) as call:
            with self.assertRaises(LlmInvocationError) as caught:
                invoke_structured_llm(request, cancelled=stop.is_set)
        self.assertEqual(caught.exception.kind, LlmErrorKind.CANCELLED)
        call.assert_called_once()

    def test_deepseek_reasoning_is_replayed_during_the_turn_but_not_saved(self):
        session = ChatSession("runtime")
        session.add_message("user", "look up the status")
        loop = DPEFOrchestrator.__new__(DPEFOrchestrator)
        loop.max_steps = 3
        loop.knowledge_store = SimpleNamespace(_bounded_redacted_text=lambda text, limit: text[:limit])
        loop._build_capability_index = lambda: {"candidates": [{"name": "read", "kind": "tool"}]}
        loop._planning_memory_context = lambda _: ""

        def invoke(request, **kwargs):
            if request.messages[-1].role == "tool":
                self.assertEqual(request.messages[-2].wire()["reasoning_content"], "transient thought")
                return LlmResult("Found", "deepseek", "fixture", 0, "stop")
            tool = LlmToolCall("one", "dispatch_tool", '{"action":"tool","name":"read","args":{}}')
            return LlmResult("", "deepseek", "fixture", 0, "tool_calls", tool_calls=(tool,), reasoning="transient thought")

        with patch("orchestrator.invoke_llm", side_effect=invoke), patch.object(
                loop, "_execute_action", return_value={"ok": True, "output": "Actual status"}):
            self.assertEqual(loop.run_task(session, "deepseek", "fixture"), "Found")
        self.assertNotIn("transient thought", json.dumps(session.to_dict()))

    def test_steering_is_present_before_the_next_response(self):
        control = TurnControl()
        session = ChatSession("runtime")
        session.add_message("user", "Start the task")
        loop = DPEFOrchestrator.__new__(DPEFOrchestrator)
        loop.max_steps = 2
        loop.knowledge_store = SimpleNamespace(_bounded_redacted_text=lambda text, limit: text[:limit])
        loop._build_capability_index = lambda: {"candidates": [{"name": "read", "kind": "tool"}]}
        loop._planning_memory_context = lambda _: ""
        call = LlmToolCall("one", "dispatch_tool", '{"action":"tool","name":"read","args":{}}')

        def invoke(request, **options):
            if request.messages[-1].content == "Start the task":
                control.enqueue("Use the revised goal")
                return LlmResult("", "openai", "test", 0, "tool_calls", tool_calls=(call,))
            self.assertEqual([row.role for row in request.messages][-2:], ["tool", "user"])
            self.assertEqual(request.messages[-1].content, "Use the revised goal")
            return LlmResult("Accepted", "openai", "test", 0, "stop")

        with patch("orchestrator.invoke_llm", side_effect=invoke), patch.object(
                loop, "_execute_action", return_value={"ok": True, "output": "actual result"}):
            self.assertEqual(loop.run_task(session, "openai", "test", control=control), "Accepted")

    def test_session_migration_branch_and_compaction_are_local_to_the_active_history(self):
        session = ChatSession.from_dict({"name": "old", "messages": [{"role": "user", "content": "old request"},
                                                                      {"role": "assistant", "content": "old response"}]})
        old = session.head
        kept = session.add_message("user", "latest request")
        with patch("_runtime.context.invoke_llm", return_value=LlmResult("Earlier work summary", "openai", "test", 0, "stop")):
            self.assertEqual(compact(session, "openai", "test", keep=1).first_kept, kept.id)
        summarized = session.head
        with tempfile.TemporaryDirectory() as temp:
            manager = SessionManager(Path(temp))
            manager.save_session(session)
            reopened = manager.load_session("old")
            stale = manager.load_session("old")
            summary, context = reopened.context()
            self.assertEqual(summary.content, "Earlier work summary")
            self.assertEqual([entry.content for entry in context], ["latest request"])
            reopened.switch(old)
            self.assertIsNone(reopened.context()[0])
            reopened.add_message("user", "alternative")
            self.assertNotIn(summarized, {entry.id for entry in reopened.clone("fork").messages})
            self.assertIn(summarized, reopened.entries)
            with self.assertRaises(FileExistsError):
                manager.save_session(reopened, overwrite=False)
            manager.save_session(reopened)
            with self.assertRaisesRegex(RuntimeError, "another process"):
                manager.save_session(stale)
            manager.archive_session("old")
            with self.assertRaisesRegex(FileNotFoundError, "was deleted"):
                manager.save_session(reopened)
            manager.save_session(ChatSession("old"))
            with self.assertRaises(FileExistsError):
                manager.unarchive_session("old")

    def test_compaction_checkpoint_failure_reports_idle_and_restores_history(self):
        session = ChatSession("checkpoint")
        session.add_message("user", "first")
        session.add_message("assistant", "reply")
        session.add_message("user", "second")
        before = session.to_dict()
        observed = []
        with patch("_runtime.context.summarize", return_value="summary"), self.assertRaises(OSError):
            compact(session, "openai", "fixture", keep=1, reason="overflow",
                    emit=lambda event: observed.append((session.compacting, event)),
                    checkpoint=Mock(side_effect=OSError("checkpoint failed")))
        self.assertEqual(session.to_dict(), before)
        self.assertEqual(observed, [
            (True, {"type": "compaction_start", "reason": "overflow"}),
            (False, {"type": "compaction_end", "reason": "overflow", "aborted": False, "willRetry": False,
                     "errorMessage": "Context overflow recovery failed: checkpoint failed"})])

    def test_threshold_save_failure_preserves_completed_answer(self):
        from agent import Agent

        with tempfile.TemporaryDirectory() as tmp:
            events = []
            agent = Agent("openai", "fixture", knowledge_dir=Path(tmp) / "knowledge",
                          session_manager=SessionManager(Path(tmp) / "sessions"), emit=events.append)
            agent.session.add_message("user", "earlier request")
            agent.session.add_message("assistant", "earlier answer")
            save = agent.save
            def checkpoint():
                if agent.session.entries[agent.session.head].role == "compaction":
                    raise OSError("checkpoint failed")
                save()
            reply = LlmResult("answer", "openai", "fixture", 1, "stop", usage={"total_tokens": 100000})
            with patch.object(agent, "save", side_effect=checkpoint), patch("orchestrator.invoke_llm", return_value=reply), \
                    patch("_runtime.context.summarize", return_value="summary"):
                self.assertEqual(agent.prompt("go"), "answer")
            end, = [e for e in events if e["type"] == "compaction_end"]
            self.assertNotIn("result", end)
            self.assertEqual(end["errorMessage"], "Auto-compaction failed: checkpoint failed")
            self.assertEqual(events[-1]["type"], "agent_settled")
            saved = agent.session_manager.load_session(agent.session.name)
            self.assertEqual(saved.head, agent.session.head)
            self.assertEqual(saved.entries[saved.head].content, "answer")

    def test_failed_compaction_keeps_history(self):
        session = ChatSession("original")
        session.add_message("user", "earlier")
        session.add_message("assistant", "record")
        session.add_message("user", "later")
        original = session.to_dict()
        with patch("_runtime.context.invoke_llm", side_effect=LlmInvocationError("provider error", LlmErrorKind.TRANSIENT)):
            with self.assertRaises(LlmInvocationError):
                compact(session, "openai", "test", keep=1)
        self.assertEqual(session.to_dict(), original)
        self.assertFalse(session.compacting)

    def test_model_listing_only_exposes_public_fields_and_locally_usable_accounts(self):
        from _runtime.model_catalog import rpc_model, rpc_models
        from _runtime.auth.oauth import registration_digest
        provider = {"baseUrl": "https://example.invalid/v1", "apiKeyEnv": "FIXTURE_KEY", "models": ["one"],
                    "headers": {"Authorization": "hidden-header"}}
        account = {"baseUrl": "https://oauth.invalid/v1", "models": [{"id": "two", "token": "hidden-model"}], "oauth": {}}
        providers = {"fixture": provider, "signed": account}
        with patch.dict(os.environ, {"FIXTURE_KEY": "hidden-key"}, clear=True), \
                patch("_runtime.model_catalog.configured_providers", return_value=providers), \
                patch("_runtime.auth.credential_store.credential") as token, patch("_runtime.auth.oauth.oauth_config", return_value={"resource": account["baseUrl"]}), \
                patch("_runtime.auth.oauth.access_token", side_effect=AssertionError("listing must not refresh credentials")):
            token.return_value = None
            self.assertEqual([m["id"] for m in rpc_models("signed", "two")], ["one"])
            token.return_value = {"registration": "previous", "refresh_token": "hidden-refresh"}
            self.assertEqual([m["id"] for m in rpc_models("signed", "two")], ["one"])
            token.return_value["registration"] = registration_digest({"resource": account["baseUrl"]})
            models = rpc_models("signed", "two")
            self.assertEqual([m["id"] for m in models], ["one", "two"])
            self.assertNotIn("hidden-", json.dumps(models))
            self.assertEqual(rpc_model("signed", "two"), models[1])
            self.assertEqual((models[0]["contextWindow"], models[0]["maxTokens"], models[0]["input"]), (128000, 16384, ["text"]))

    def test_pi_model_key_aliases_are_credential_blind(self):
        from _runtime.llm_runtime import _compatible_connection
        from _runtime.model_catalog import endpoint, rpc_models

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "CORPS_CONFIG_DIR": temp, "FIXTURE_KEY": "test-secret",
        }, clear=True):
            record = {"baseUrl": "https://example.invalid/v1", "api": "openai-completions", "models": [{"id": "one"}]}
            path = Path(temp) / "models.json"
            for alias in ("$FIXTURE_KEY", "${FIXTURE_KEY}"):
                path.write_text(json.dumps({"providers": {"fixture": {**record, "apiKey": alias}}}), encoding="utf-8")
                self.assertEqual(_compatible_connection("fixture", "one"), ("test-secret", record["baseUrl"], "one"))
                exposed = json.dumps(rpc_models("fixture", "one"))
                self.assertIn('"id": "one"', exposed)
                self.assertNotIn("test-secret", exposed)
                self.assertNotIn("FIXTURE_KEY", exposed)
            for unsupported in ({"apiKey": "!command"}, {"apiKey": "literal"}, {"api": "anthropic-messages"}):
                with self.assertRaises(ValueError):
                    endpoint("fixture", {"fixture": {**record, "apiKey": "$FIXTURE_KEY", **unsupported}})
            self.assertEqual(endpoint("fixture", {"fixture": {**record, "apiKey": "$IGNORED_KEY",
                                                               "apiKeyEnv": "FIXTURE_KEY"}})[1], "FIXTURE_KEY")

    def test_mcp_stdio_config_layers_are_trust_gated(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from _runtime.mcp_runtime import _MCP_AVAILABLE, MCPManager

        if not _MCP_AVAILABLE:
            self.skipTest("MCP SDK is unavailable")
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "MCP_SERVER_CLOCK": "environment-command",
            "MCP_SERVER_LEGACY": "legacy-command legacy-arg",
        }, clear=True), redirect_stderr(StringIO()) as errors:
            root = Path(temp).resolve()
            home, project = root / "agent", root / "project"
            for folder in (home, project / ".pi", project / ".corps"):
                folder.mkdir(parents=True)
            (home / "mcp.json").write_text(json.dumps({"mcpServers": {
                "clock": {"command": "global-command", "env": {"PRIVATE": "test-secret"}, "cwd": "runtime"},
                "other": {"command": "other-command"},
            }}), encoding="utf-8")
            (project / ".pi" / "mcp.json").write_text(json.dumps({"mcpServers": {
                "clock": {"command": "project-command", "args": ["with space"], "cwd": "tools"},
                "other": {"enabled": False},
                "invalid": {"url": "https://example.invalid", "headers": {"Authorization": "test-secret"}},
            }}), encoding="utf-8")
            user = MCPManager()
            user.initialize_from_env()
            user.load_config(home)
            self.assertEqual(user.server_params["clock"].command, "global-command")
            self.assertEqual(Path(user.server_params["clock"].cwd), home / "runtime")
            self.assertIn("other", user.server_params)
            self.assertEqual(errors.getvalue(), "")

            project_only = MCPManager()
            project_only.initialize_from_env()
            project_only.load_config(home, project)
            self.assertNotIn("other", project_only.server_params)
            (project / ".corps" / "mcp.json").write_text('{"mcpServers":{"other":{"enabled":true}}}', encoding="utf-8")

            trusted = MCPManager()
            trusted.initialize_from_env()
            trusted.load_config(home, project)
            clock = trusted.server_params["clock"]
            self.assertEqual((clock.command, clock.args, clock.env), ("project-command", ["with space"], None))
            self.assertEqual(Path(clock.cwd), project / "tools")
            self.assertEqual(trusted.server_params["other"].command, "other-command")
            self.assertEqual(trusted.server_params["legacy"].args, ["legacy-arg"])
            self.assertNotIn("invalid", trusted.server_params)
            self.assertIn("unsupported stdio server invalid", errors.getvalue())
            self.assertNotIn("test-secret", errors.getvalue())
            self.assertFalse(trusted.sessions)

    def test_configured_mcp_stdio_handshake_and_recovery(self):
        import asyncio
        from contextlib import redirect_stderr
        from io import StringIO
        from _runtime.mcp_runtime import _MCP_AVAILABLE, MCPManager

        if not _MCP_AVAILABLE:
            self.skipTest("MCP SDK is unavailable")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server = root / "fixture.py"
            server.write_text(
                "from mcp.server.fastmcp import FastMCP\n"
                "mcp = FastMCP('fixture')\n"
                "@mcp.tool()\n"
                "def echo(value: str) -> str:\n"
                "    return value\n"
                "mcp.run(transport='stdio')\n",
                encoding="utf-8",
            )
            config = root / "mcp.json"
            manager = MCPManager()

            def load(script):
                config.write_text(json.dumps({"mcpServers": {"fixture": {
                    "command": sys.executable, "args": ["-B", str(script)],
                }}}), encoding="utf-8")
                manager.load_config(root)
                return manager.server_params["fixture"]

            async def exercise():
                manager._loop = asyncio.get_running_loop()
                with redirect_stderr(StringIO()) as errors:
                    failure = load(root / "absent.py")
                    await asyncio.wait_for(manager._run_session("fixture", failure), 8)
                    self.assertIn("connection error", errors.getvalue())
                    self.assertFalse(manager.sessions)

                params = load(server)
                task = asyncio.create_task(manager._run_session("fixture", params))
                try:
                    async def ready():
                        while "fixture" not in manager.sessions:
                            if task.done():
                                self.fail("MCP session ended before the handshake")
                            await asyncio.sleep(0.02)

                    await asyncio.wait_for(ready(), 8)
                    tools = await asyncio.to_thread(manager.list_tools)
                    self.assertEqual([tool["name"] for tool in tools], ["mcp_fixture_echo"])
                    result = await asyncio.to_thread(manager.call_tool, "fixture", "echo", {"value": "offline"})
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["output"], "offline")
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self.assertFalse(manager.sessions)

            asyncio.run(exercise())

    def test_rpc_prompt_acceptance_precedes_execution_events(self):
        output = io.StringIO()
        write = json_writer(output)
        agent = SimpleNamespace(provider="openai", model="test", persist=False, session=ChatSession("rpc"))
        agent.prompt = lambda text, control: write({"type": "agent_settled", "message": text})
        stream = io.BytesIO(b'{"id":"one","type":"get_state"}\n{"id":"two","type":"prompt","message":"go"}\n')
        serve(agent, stream, write)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(records[0]["id"], "one")
        self.assertEqual(records[1]["data"]["disposition"], "started")
        self.assertEqual(records[2], {"type": "agent_settled", "message": "go"})

    def test_rpc_starts_through_the_regular_cli_with_protocol_only_on_stdout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = Path(__file__).resolve().parents[1] / "main.py"
            result = subprocess.run([sys.executable, "-B", str(main), "--mode", "rpc", "--no-session",
                "--no-mcp", "--no-extensions", "--session-dir", str(root / "sessions"), "--provider", "openai",
                "--model", "offline-fixture"], input=b'{"id":"state","type":"get_state"}\n',
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root, timeout=8,
                env={**os.environ, "CORPS_CONFIG_DIR": str(root)}, check=True)
            (record,) = map(json.loads, result.stdout.splitlines())
            self.assertEqual(record["data"]["model"]["id"], "offline-fixture")
            self.assertIsNone(record["data"]["sessionFile"])
            self.assertFalse(list((root / "sessions").glob("*.json")))

    def test_untrusted_project_extension_is_not_loaded_and_templates_expand(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            home = root / "agent"
            ext = project / ".corps" / "extensions"
            prompts = home / "prompts"
            ext.mkdir(parents=True)
            prompts.mkdir(parents=True)
            (ext / "private.py").write_text("def setup(api):\n    api.register_tool('local', 'Local tool', lambda args: 'one')", encoding="utf-8")
            (prompts / "focused.md").write_text("${1:-default} $@ ${@:2:1}", encoding="utf-8")
            (project / "AGENTS.md").write_text("Please use the project style.", encoding="utf-8")
            with patch.dict(os.environ, {"CORPS_CONFIG_DIR": str(home)}):
                resources = Resources(project)
                self.assertEqual(resources.tools, {})
                self.assertIn("project style", resources.instructions)
                self.assertEqual(resources.expand("focused", '"two words" last'), "two words two words last last")
                self.assertIn("local", Resources(project, trust_project=True).tools)

    def test_instruction_discovery_declines_reparse_points(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            file = project / "AGENTS.md"
            file.write_text("reparse contents must stay private", encoding="utf-8")
            original = Path.lstat

            def lstat(path):
                if path == file:
                    return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return original(path)

            with patch.dict(os.environ, {"CORPS_CONFIG_DIR": str(root / "home")}), patch.object(Path, "lstat", lstat):
                self.assertNotIn("reparse contents", Resources(project).instructions)

    def test_instruction_discovery_in_nested_worktree(self):
        with tempfile.TemporaryDirectory() as temp:
            outer = Path(temp).resolve()
            main = outer / "main"
            worktree = main / ".wt" / "feature"
            cwd = worktree / "src"
            cwd.mkdir(parents=True)
            gitdir = main / ".git" / "worktrees" / "feature"
            gitdir.mkdir(parents=True)
            (gitdir / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
            (main / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
            (worktree / ".git").write_text("gitdir: ../../.git/worktrees/feature\n", encoding="utf-8")
            (outer / "AGENTS.md").write_text("outer guidelines", encoding="utf-8")
            (main / "AGENTS.md").write_text("main guidelines", encoding="utf-8")
            (main / "CLAUDE.md").write_text("independent main guidelines", encoding="utf-8")
            (worktree / "AGENTS.md").write_text("worktree guidelines", encoding="utf-8")
            (cwd / "AGENTS.override.md").write_text("task guidelines", encoding="utf-8")
            (cwd / "AGENTS.md").write_text("superseded task guidelines", encoding="utf-8")

            instructions = Resources(cwd, config_home=outer).instructions
            self.assertEqual(instructions.count("outer guidelines"), 1)
            self.assertNotIn("main guidelines", instructions)
            self.assertNotIn("superseded task guidelines", instructions)
            self.assertLess(instructions.index("outer guidelines"), instructions.index("worktree guidelines"))
            self.assertLess(instructions.index("worktree guidelines"), instructions.index("task guidelines"))

            (main / "AGENTS.md").unlink()
            instructions = Resources(cwd, config_home=outer).instructions
            self.assertLess(instructions.index("independent main guidelines"), instructions.index("worktree guidelines"))
            (main / "AGENTS.md").write_text("main guidelines", encoding="utf-8")
            (worktree / "AGENTS.md").unlink()
            self.assertIn("main guidelines", Resources(cwd, config_home=outer).instructions)

            (worktree / "AGENTS.md").write_text("worktree guidelines", encoding="utf-8")
            (gitdir / "commondir").write_text("missing\n", encoding="utf-8")
            self.assertIn("main guidelines", Resources(cwd, config_home=outer).instructions)

    def test_no_context_files_skips_context_only_and_persists_on_reload(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp).resolve()
            home = cwd / "config"
            home.mkdir()
            (home / "SYSTEM.md").write_text("system rules", encoding="utf-8")
            (home / "APPEND_SYSTEM.md").write_text("extra rules", encoding="utf-8")
            (home / "CLAUDE.md").write_text("global context", encoding="utf-8")
            (cwd / "AGENTS.md").write_text("x" * 32769, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "32 KiB"):
                Resources(cwd, config_home=home)
            resources = Resources(cwd, config_home=home, load_context_files=False)
            resources.reload()
            self.assertEqual(resources.instructions, "system rules\n\nextra rules")

            main = Path(__file__).resolve().parents[1] / "main.py"
            for args in (["--no-context-files"], ["chat", "-nc"]):
                with self.subTest(args=args):
                    result = subprocess.run([sys.executable, "-B", str(main), *args, "--mode", "rpc",
                        "--no-session", "--no-mcp", "--no-extensions", "--model", "offline-fixture"],
                        input=b'{"id":"state","type":"get_state"}\n', capture_output=True, cwd=cwd,
                        timeout=8, env={**os.environ, "CORPS_CONFIG_DIR": str(home)}, check=True)
                    (response,) = map(json.loads, result.stdout.splitlines())
                    self.assertEqual(response["data"]["model"]["id"], "offline-fixture")

    def test_terminal_remains_available_for_steering_during_a_real_prompt_session(self):
        import asyncio
        try:
            from prompt_toolkit.application import create_app_session
            from prompt_toolkit.input import create_pipe_input
            from prompt_toolkit.output import DummyOutput
        except ImportError:
            self.skipTest("prompt_toolkit is unavailable in this interpreter")
        from tui.chat import ChatCli
        from tui.terminal_agent import run_terminal

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cli = ChatCli("openai", "fixture", root / "knowledge", session_manager=SessionManager(root / "sessions"))
            cli.console = None
            started, steered = Event(), Event()
            actual = []

            def run_task(*args, control, **kwargs):
                started.set()
                for _ in range(100):
                    incoming = control.steering()
                    if incoming:
                        actual.extend(incoming)
                        steered.set()
                        return "Done"
                    if control.stop.wait(0.02):
                        break
                return "No steering received"

            cli.orchestrator.run_task = run_task

            async def scenario(pipe):
                task = asyncio.create_task(run_terminal(cli))
                try:
                    pipe.send_text("original\r")
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    pipe.send_text("updated direction\r")
                    self.assertTrue(await asyncio.to_thread(steered.wait, 2))
                    pipe.send_text("/exit\r")
                    await asyncio.wait_for(task, 3)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
                asyncio.run(scenario(pipe))
            self.assertEqual(actual, ["updated direction"])


if __name__ == "__main__":
    unittest.main()
