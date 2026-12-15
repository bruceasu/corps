import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

from secretary_host.connections import ModelConnections
from secretary_host.model import chat_messages, model_response


class SecretaryModelTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.connections = ModelConnections(self.folder)

    def record(self):
        return {"account": "fixture", "clientId": "fixture-client", "expiresAt": time.time() + 3600,
                "accessToken": "fixture-access", "refreshToken": "fixture-refresh"}

    @unittest.skipUnless(os.name == "nt", "Windows protected ChatGPT connection")
    def test_browser_callback_saves_validated_login_for_direct_model_requests(self):
        with (
            patch("_runtime.auth.chatgpt.request_json", return_value={"fixture": True}) as exchange,
            patch("_runtime.auth.chatgpt.validate", return_value=self.record()) as verify,
        ):
            authorization = self.connections.begin_login()
            self.addCleanup(self.connections.cancel_login)
            parameters = parse_qs(urlsplit(authorization["authorizationUrl"]).query)
            callback = parameters["redirect_uri"][0] + "?" + urlencode(
                {"state": parameters["state"][0], "code": "fixture-code"})
            with urlopen(callback, timeout=5) as result:
                self.assertEqual(result.status, 200)
            self.assertEqual(exchange.call_args.args[1]["code"], "fixture-code")
            self.assertEqual(verify.call_args.kwargs["nonce"], parameters["nonce"][0])
        public = self.connections.public()
        self.assertEqual(public["login"]["state"], "SUCCEEDED")
        self.assertNotIn("fixture-access", json.dumps(public))
        self.assertNotIn(b"fixture-access", self.connections.path.read_bytes())
        identity = public["connections"][0]["id"]
        config = {"directory": str(self.folder), "connectionId": identity, "connectionVersion": 1,
                  "authMode": "chatgpt", "model": "fixture"}
        request = {"config": config, "purpose": "turn", "instruction": "Check the computer.",
                   "history": [], "schemas": {"pc_status": {}}}

        def response(token, _model, instruction, _history, _check, completed, *_options):
            self.assertEqual(token, "fixture-access")
            self.assertIn("pc_status", instruction)
            completed({"id": "fixture-response"})
            return '{"action":"tool","name":"pc_status","arguments":{}}', {"input_tokens": 1}, "fixture-response"

        with patch("secretary_host.model.oauth_text", side_effect=response):
            result = asyncio.run(model_response(request))
            self.assertEqual(result["output"][0]["name"], "pc_status")
            self.assertEqual(result["wire"]["id"], "fixture-response")
            config["connectionVersion"] = 2
            result = asyncio.run(model_response(request))
            self.assertIn("authRequired", result)

    def test_chat_conversion_keeps_tool_arguments_results_and_reasoning(self):
        history = [
            {"role": "user", "content": [{"type": "input_text", "text": "Check it"}]},
            {"type": "reasoning", "content": "Check the available observations."},
            {"type": "function_call", "call_id": "call_1", "name": "pc_status", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_1", "output": "success"},
        ]
        rows = chat_messages(history, "Instructions", replay_reasoning=True)
        self.assertEqual(rows[-1], {"role": "tool", "tool_call_id": "call_1", "content": "success"})
        self.assertEqual(rows[-2]["tool_calls"][0]["function"]["arguments"], "{}")
        self.assertEqual(rows[-2]["reasoning_content"], history[1]["content"])
        self.assertNotIn("reasoning_content", chat_messages(history, "", replay_reasoning=False)[-2])


if __name__ == "__main__":
    unittest.main()
