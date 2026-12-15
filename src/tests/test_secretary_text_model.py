import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from secretary_host.model import model_response


class SecretaryTextModelTest(unittest.TestCase):
    def test_codex_receives_an_ephemeral_model_only_turn(self):
        session = Mock()
        calls = {}

        def rpc(method, params):
            calls[method] = params
            if method == "initialize":
                return {"userAgent": "fixture"}
            if method == "account/read":
                return {"account": {"type": "chatgpt"}}
            if method in {"thread/start", "thread/read"}:
                return {"thread": {"id": "thread", "ephemeral": True, "path": None},
                        "cwd": params.get("cwd"), "approvalPolicy": "never",
                        "sandbox": {"type": "readOnly", "networkAccess": False}}
            if method == "turn/start":
                return {"turn": {"id": "turn"}}
            self.fail(method)

        session.rpc.side_effect = rpc
        session.next_event.return_value = {"method": "turn/completed", "params": {
            "threadId": "thread", "turnId": "turn", "turn": {"id": "turn", "status": "completed", "items": [
                {"id": "answer", "type": "agentMessage", "phase": "commentary",
                 "text": '{"action":"pc_status"}'}]}}}
        with (
            patch("_runtime.clients.codex.preflight", return_value="fixture-codex"),
            patch("_runtime.clients.codex.StdioSession", return_value=session) as process,
        ):
            result = asyncio.run(model_response({
                "purpose": "turn", "instruction": "Fixture prompt", "config": {
                    "provider": "codex-app-server", "model": "fixture", "effort": "low"},
            }))
        self.assertEqual(json.loads(result["text"]), {"action": "pc_status"})
        self.assertEqual(result["evidence"]["runtime"], "codex-app-server")
        self.assertEqual(calls["thread/start"]["dynamicTools"], [])
        self.assertEqual(calls["thread/start"]["config"]["features.shell_tool"], False)
        self.assertEqual(calls["turn/start"]["approvalPolicy"], "never")
        self.assertEqual(calls["turn/start"]["effort"], "low")
        handler = process.call_args.kwargs["request_handler"]
        self.assertEqual(handler({"id": "approval", "method": "item/commandExecution/requestApproval"})["result"],
                         {"decision": "decline"})
        session.close.assert_called_once()

    def test_command_preserves_the_image_envelope_and_working_directory(self):
        with TemporaryDirectory() as folder:
            script = ("import json, os, sys; "
                      "request=json.load(sys.stdin); "
                      "assert request['format']=='aiw.private-model.images.v1'; "
                      "assert request['images'][0]['id']=='fixture'; "
                      "print(request['instruction'] + ' in ' + os.getcwd())")
            result = asyncio.run(model_response({
                "purpose": "text", "instruction": "Fixture", "images": [{"id": "fixture"}],
                "config": {"provider": "command", "command": [sys.executable, "-B", "-c", script],
                           "cwd": str(Path(folder).resolve())},
            }))
            self.assertEqual(result.get("text"), f"Fixture in {Path(folder).resolve()}", result)


if __name__ == "__main__":
    unittest.main()
