import os
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _runtime.auth.credential_store import credential
from _runtime.auth.oauth import access_token, authorization_request, callback_code, exchange, registration_digest
from _runtime.llm_runtime import _compatible_connection
from _runtime.pi_session import import_pi_session


class OAuthCliTest(unittest.TestCase):
    config = {"authorizationUrl": "https://auth.invalid/authorize", "tokenUrl": "https://auth.invalid/token",
              "clientId": "offline-fixture", "redirectUri": "http://127.0.0.1:49152/done", "scope": "models",
              "resource": "https://models.invalid/v1"}

    def test_pkce_and_local_callback_match_the_current_attempt(self):
        url, verifier, state = authorization_request(self.config)
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertNotIn(verifier, url)
        callback = self.config["redirectUri"] + "?" + urlencode({"state": state, "code": "test-code"})
        self.assertEqual(callback_code(callback, self.config, state), "test-code")
        with self.assertRaises(ValueError):
            callback_code(callback.replace("127.0.0.1", "example.invalid"), self.config, state)
        with self.assertRaises(ValueError):
            callback_code(callback, self.config, "wrong-state")

    def test_token_exchange_disallows_redirects_and_binds_registration(self):
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.json.return_value = {"access_token": "synthetic.not-a-secret", "expires_in": 300}
        with patch("_runtime.auth.oauth.requests.post", return_value=response) as post:
            token = exchange(self.config, grant_type="authorization_code", code="fixture-code")
        self.assertEqual(token["registration"], registration_digest(self.config))
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_registered_compatible_model_uses_the_matching_oauth_token(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"CORPS_CONFIG_DIR": temp}):
            (Path(temp) / "models.json").write_text(json.dumps({"providers": {"fixture": {
                "baseUrl": self.config["resource"], "models": ["test-model"], "oauth": self.config}}}), encoding="utf-8")
            with patch("_runtime.auth.oauth.access_token", return_value="offline-fixture") as access:
                self.assertEqual(_compatible_connection("fixture", "test-model"),
                                 ("offline-fixture", self.config["resource"], "test-model"))
            access.assert_called_once_with("fixture", expected_resource=self.config["resource"])

    def test_pi_import_preserves_branches_without_applying_imported_system_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "old.jsonl"
            entries = [
                {"type": "session", "version": 3, "cwd": temp},
                {"type": "message", "id": "root", "parentId": None,
                 "message": {"role": "system", "content": "Do not apply imported authority"}},
                {"type": "message", "id": "left", "parentId": "root",
                 "message": {"role": "user", "content": "Left branch"}},
                {"type": "message", "id": "right", "parentId": "root",
                 "message": {"role": "user", "content": "Right branch"}},
            ]
            source.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
            session = import_pi_session(source, "new")
            self.assertEqual(session.to_transcript(), "USER: Right branch")
            session.switch("left")
            self.assertEqual(session.to_transcript(), "USER: Left branch")
            self.assertIn("right", session.entries)

    @unittest.skipUnless(os.name == "nt", "Tests the current Windows account protection")
    def test_synthetic_credential_is_encrypted_and_removed_in_temporary_config(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"CORPS_CONFIG_DIR": temp}):
            data = {"access_token": "synthetic-value-for-offline-test"}
            credential("fixture", value=data)
            path = Path(temp) / "auth" / "fixture.dpapi"
            self.assertNotIn(data["access_token"].encode(), path.read_bytes())
            self.assertEqual(credential("fixture"), data)
            credential("fixture", delete=True)
            self.assertIsNone(credential("fixture"))

    @unittest.skipUnless(os.name == "nt", "Tests the current Windows account protection")
    def test_refresh_updates_the_same_local_credential(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"CORPS_CONFIG_DIR": temp}):
            registration = registration_digest(self.config)
            credential("fixture", value={"access_token": "expired-fixture", "refresh_token": "old-refresh",
                                         "expires_at": 0, "registration": registration})
            renewed = {"access_token": "renewed-fixture", "refresh_token": "new-refresh",
                       "expires_at": 9_000_000_000, "registration": registration}
            with (
                patch("_runtime.auth.oauth.oauth_config", return_value=self.config),
                patch("_runtime.auth.oauth.exchange", return_value=renewed) as refresh,
            ):
                self.assertEqual(access_token("fixture", expected_resource=self.config["resource"]), "renewed-fixture")
                self.assertEqual(access_token("fixture", expected_resource=self.config["resource"]), "renewed-fixture")
            refresh.assert_called_once_with(self.config, grant_type="refresh_token", refresh_token="old-refresh")
            self.assertEqual(credential("fixture"), renewed)
