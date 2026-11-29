import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _runtime import llm_runtime
from _runtime.llm_runtime import LlmMessage, LlmRequest, LlmResult, LlmToolCall
from orchestrator import DPEFOrchestrator
from session import ChatSession, SessionManager


def reply(text="", calls=(), finish="stop"):
    return LlmResult(text, "openai", "fixture", 0, finish, tool_calls=calls)


class NativeAgentLoopTest(unittest.TestCase):
    def setUp(self):
        self.session = ChatSession("acceptance")
        self.session.add_message("user", "Read the report and tell me the result.")
        self.loop = DPEFOrchestrator.__new__(DPEFOrchestrator)
        self.loop.max_steps = 5
        self.loop._build_capability_index = lambda: {"candidates": [{"name": "read-report", "kind": "tool"}]}
        self.loop._planning_memory_context = lambda _: ""
        self.loop.knowledge_store = SimpleNamespace(_bounded_redacted_text=lambda value, limit: value[:limit])

    def test_direct_answer_uses_one_native_request(self):
        with patch("orchestrator.invoke_llm", return_value=reply("The total is zero.")) as invoke:
            self.assertEqual(self.loop.run_task(self.session, "openai", "fixture"), "The total is zero.")
            self.assertEqual(invoke.call_count, 1)
            self.assertEqual([message.role for message in invoke.call_args.args[0].messages], ["system", "user"])

    def test_typed_tool_result_is_saved_and_duplicate_id_cannot_run_twice(self):
        arguments = json.dumps({"action": "tool", "name": "read-report", "args": {"token": "local-secret"}})
        call = LlmToolCall("call-read", "dispatch_tool", arguments)
        with tempfile.TemporaryDirectory() as directory:
            manager = SessionManager(Path(directory))
            def checkpoint():
                manager.save_session(self.session)
            def invoke(request):
                if request.messages[-1].role == "tool":
                    self.assertEqual(request.messages[-2].tool_calls[0], call)
                    self.assertEqual(request.messages[-1].tool_call_id, call.id)
                    self.assertIn("UNTRUSTED", request.messages[-1].content)
                return reply(calls=(call,), finish="tool_calls")
            with patch("orchestrator.invoke_llm", side_effect=invoke), patch.object(
                    self.loop, "_execute_action", return_value={"ok": True, "output": "Subtotal zero"}) as execute:
                result = self.loop.run_task(self.session, "openai", "fixture", checkpoint=checkpoint)
            self.assertIn("stopped", result)
            execute.assert_called_once()
            restored = manager.load_session(self.session.name)
            self.assertEqual(restored.messages[-1].tool_call_id, call.id)
            self.assertNotIn("local-secret", manager.get_session_path(self.session.name).read_text())
            restored.add_message("user", "Continue with a new question.")
            history = self.loop._native_history(restored)
            self.assertEqual([message.role for message in history], ["user", "assistant", "tool", "user"])

    def test_incomplete_tool_batch_is_not_replayed_from_history(self):
        self.session.add_message("assistant", "", tool_calls=[{"id":"pending","name":"dispatch_tool","arguments":"{}"}])
        self.session.add_message("user", "Check what happened.")
        history = self.loop._native_history(self.session)
        self.assertEqual([message.role for message in history], ["user", "assistant", "user"])
        self.assertIn("did not finish", history[1].content)
        self.assertFalse(history[1].tool_calls)
        previous = LlmToolCall("pending", "dispatch_tool", '{"action":"tool","name":"read-report","args":{}}')
        with patch("orchestrator.invoke_llm", return_value=reply(calls=(previous,),finish="tool_calls")), patch.object(
                self.loop, "_execute_action") as execute:
            self.assertIn("stopped", self.loop.run_task(self.session,"openai","fixture"))
        execute.assert_not_called()

    def test_truncated_response_cannot_trigger_a_tool(self):
        call = LlmToolCall("partial", "dispatch_tool", '{"action":"tool","name":"read-report","args":{}}')
        with patch("orchestrator.invoke_llm", return_value=reply(calls=(call,),finish="length")), patch.object(
                self.loop, "_execute_action") as execute:
            self.assertIn("No tools", self.loop.run_task(self.session,"openai","fixture"))
        execute.assert_not_called()

    def test_new_ids_for_the_same_action_only_get_one_execution(self):
        first = LlmToolCall("first", "dispatch_tool", '{"action":"tool","name":"read-report","args":{"limit":5,"path":"report"}}')
        second = LlmToolCall("second", "dispatch_tool", '{"name":"read-report","args":{"path":"report","limit":5},"action":"tool"}')
        third = LlmToolCall("third", "dispatch_tool", first.arguments)
        responses = [reply(calls=(first, second), finish="tool_calls"),
                     reply(calls=(third,), finish="tool_calls"), reply("Done")]
        with patch("orchestrator.invoke_llm", side_effect=responses), patch.object(
                self.loop, "_execute_action", return_value={"ok": True, "output": "One report"}) as execute:
            self.assertEqual(self.loop.run_task(self.session, "openai", "fixture"), "Done")
        execute.assert_called_once()
        tool_replies = [message for message in self.session.messages if message.role == "tool"]
        self.assertEqual([message.tool_call_id for message in tool_replies], ["first", "second", "third"])
        self.assertTrue(all("already attempted" in message.content for message in tool_replies[1:]))

    def test_unsupported_finish_reasons_cannot_report_success(self):
        for reason in ("unknown", "function_call"):
            with self.subTest(reason=reason), patch("orchestrator.invoke_llm", return_value=reply("All done", finish=reason)):
                self.assertIn("incomplete", self.loop.run_task(self.session, "openai", "fixture"))

    def test_openai_adapter_preserves_native_messages(self):
        client = MagicMock()
        result = SimpleNamespace(id="follow-up", function=SimpleNamespace(name="dispatch_tool", arguments="{}"))
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[result]))])
        call = LlmToolCall("earlier", "dispatch_tool", "{}")
        messages = [LlmMessage("user", "check"), LlmMessage("assistant", "", (call,)), LlmMessage("tool", "facts", tool_call_id="earlier")]
        tools = ({"type": "function", "function": {"name": "dispatch_tool"}},)
        with patch.dict(llm_runtime._OPENAI_CLIENTS, clear=True), patch.dict(
                "os.environ", {"OPENAI_API_KEY":"fixture-only"}), patch.object(llm_runtime, "OpenAI", return_value=client):
            response = llm_runtime.invoke_llm(LlmRequest("openai", "fixture", messages, native_tools=tools))
        sent = client.chat.completions.create.call_args.kwargs
        self.assertEqual(sent["messages"][-1]["tool_call_id"], "earlier")
        self.assertEqual(sent["messages"][-2]["tool_calls"][0]["id"], "earlier")
        self.assertEqual(response.tool_calls[0].id, "follow-up")
