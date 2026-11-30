"""Offline RPC comparison. CORPS_PI_CHECKOUT points to a prepared Pi source tree."""

import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

from _runtime.pi_session import export_pi_session, import_pi_session
from session import ChatSession, SessionManager


def write_jsonl(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def branch_fixture(root):
    timestamp = "2026-11-30T00:00:00.000Z"
    header = {"type": "session", "version": 3, "id": "2cbc4119-feaf-48a4-8256-34ab0a5cfe3d",
              "timestamp": timestamp, "cwd": str(root)}
    entries = [{"id": "meta", "parentId": None, "timestamp": timestamp,
                "type": "thinking_level_change", "thinkingLevel": "off"}]
    for index, (entry, parent, text) in enumerate((("one", "meta", "first"), ("left", "one", "left branch"),
                                                   ("right", "reply", "right branch"))):
        if entry == "right":
            usage = {"input": 2, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 3,
                     "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
            entries.append({"id": "reply", "parentId": "one", "type": "message", "timestamp": timestamp,
                            "message": {"role": "assistant", "api": "openai-completions", "provider": "fixture-provider",
                                        "model": "fixture", "usage": usage, "stopReason": "stop", "timestamp": 1795996800013,
                                        "content": [{"type": "text", "text": "part one"}, {"type": "text", "text": "part two"}]}})
        entries.append({"id": entry, "parentId": parent, "type": "message", "timestamp": timestamp,
                        "message": {"role": "user", "timestamp": 1795996800012 + index, "content": text}})
    return [header, *entries]


class RpcClient:
    def __init__(self, cmd, cwd, env):
        self.errors = tempfile.TemporaryFile()
        self.process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors,
                                        cwd=cwd, env=env)
        self.records = queue.Queue()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        try:
            for line in self.process.stdout:
                self.records.put(json.loads(line))
        finally:
            self.records.put(None)

    def send(self, command, **fields):
        self.process.stdin.write((json.dumps({"type": command, "id": command, **fields}) + "\n").encode())
        self.process.stdin.flush()

    def next(self):
        record = self.records.get(timeout=15)
        if record is None:
            self.errors.seek(0)
            raise AssertionError(self.errors.read().decode(errors="replace")[:1200])
        return record

    def request(self, command, **fields):
        self.send(command, **fields)
        while True:
            record = self.next()
            if record.get("id") == command:
                return record

    def close(self):
        self.process.stdin.close()
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(timeout=5)
        self.reader.join(timeout=3)
        self.process.stdout.close()
        self.errors.close()


@contextmanager
def fixture_endpoint():
    # Both clients receive static SSE bytes from loopback; no provider SDK contacts a vendor.
    awaiting_abort = threading.Event()
    release = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle(self):
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError):
                pass  # A cancelled client can close the socket before its next request.

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            paused = any("pause fixture" in str(m.get("content")) for m in body["messages"])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            def chunk(delta, finish=None):
                msg = {"id": "offline", "object": "chat.completion.chunk", "created": 1, "model": "fixture",
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(("data: " + json.dumps(msg) + "\n\n").encode())
                self.wfile.flush()
            try:
                chunk({"role": "assistant", "content": "hello"})
                if paused:
                    awaiting_abort.set()
                    release.wait(timeout=8)
                chunk({}, "stop")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", awaiting_abort, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class PiExchangeTest(unittest.TestCase):
    def test_export_preserves_all_branches_and_selected_ancestor_without_activating_notes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            original = root / "source.jsonl"
            write_jsonl(original, branch_fixture(root))
            session = import_pi_session(original, "local")
            session.add_message("system", "Historical local instruction")
            session.switch("one")
            target = root / "output.jsonl"
            export_pi_session(session, target)
            with self.assertRaises(FileExistsError):
                export_pi_session(session, target)
            records = [json.loads(line) for line in target.read_text().splitlines()]
            self.assertEqual(records[0]["id"], branch_fixture(root)[0]["id"])
            self.assertEqual(records[1:-2], branch_fixture(root)[1:])
            self.assertEqual(records[-1]["customType"], "corps.active-leaf")
            self.assertEqual(records[-2]["type"], "custom")
            restored = import_pi_session(target, "again")
            self.assertEqual(restored.head, "one")
            self.assertEqual(list(restored.entries), list(session.entries))
            self.assertEqual(restored.to_transcript(), "USER: first")

    def test_retain_none_compaction_and_legacy_index_survive_restore(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "compact.jsonl"
            rows = branch_fixture(file.parent)
            rows.append({"id": "short", "parentId": "right", "type": "compaction", "summary": "earlier work",
                         "firstKeptEntryId": "short", "tokensBefore": 37})
            write_jsonl(file, rows)
            session = import_pi_session(file, "compact")
            self.assertEqual(session.context()[1], [])
            self.assertEqual(ChatSession.from_dict(session.to_dict()).context()[0].id, "short")
            write_jsonl(file, [{"type": "session", "version": 1}, rows[2],
                               {"type": "compaction", "summary": "old", "firstKeptEntryIndex": 1}])
            summary, kept = import_pi_session(file, "old").context()
            self.assertEqual(summary.first_kept, kept[0].id)


@unittest.skipUnless(os.getenv("CORPS_PI_CHECKOUT"), "set CORPS_PI_CHECKOUT to run against the upstream CLI")
class LivePiRpcTest(unittest.TestCase):
    def clients(self, stack, base_url=None):
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        source = root / "source.jsonl"
        write_jsonl(source, branch_fixture(root))
        sessions = root / "sessions"
        SessionManager(sessions).save_session(import_pi_session(source, "fixture"))
        exported = root / "exchange.jsonl"
        subprocess.run([sys.executable, "-B", str(SRC / "main.py"), "export-pi", "fixture", str(exported),
                        "--session-dir", str(sessions)], check=True, capture_output=True, cwd=root)
        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        provider, model = ("fixture-provider", "fixture") if base_url else ("openai", "gpt-4o-mini")
        clients = []
        for kind in ("pi", "corps"):
            config = root / kind
            config.mkdir()
            env = {k: os.environ[k] for k in ("SystemRoot", "ComSpec", "PATH", "PATHEXT") if k in os.environ}
            env.update(HOME=str(config), USERPROFILE=str(config), TEMP=str(root), TMP=str(root), PI_OFFLINE="1",
                       PI_CODING_AGENT_DIR=str(config), CORPS_CONFIG_DIR=str(config), FIXTURE_KEY="offline",
                       NO_PROXY="127.0.0.1", PYTHONIOENCODING="utf-8")
            if base_url:
                record = {"baseUrl": base_url, "api": "openai-completions", "apiKey": "offline",
                          "models": [{"id": model, "name": "Fixture", "contextWindow": 32768, "maxTokens": 4096}]}
                if kind == "corps":
                    record = {"baseUrl": base_url, "apiKeyEnv": "FIXTURE_KEY", "models": [model]}
                (config / "models.json").write_text(json.dumps({"providers": {provider: record}}), encoding="utf-8")
            arguments = ["--mode", "rpc", "--provider", provider, "--model", model]
            if kind == "pi":
                cmd = [shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                       str(upstream / "src/cli.ts"), "--offline", "--no-extensions", "--no-tools", "--no-skills",
                       "--no-prompt-templates", "--session", str(exported), "--session-dir", str(config), *arguments]
            else:
                cmd = [sys.executable, "-B", str(SRC / "main.py"), "--no-mcp", "--no-extensions", "--session",
                       "fixture", "--session-dir", str(sessions), "--knowledge-dir", str(config / "knowledge"), *arguments]
            client = RpcClient(cmd, root, env)
            stack.callback(client.close)
            clients.append(client)
        return clients

    def test_same_client_can_read_exported_tree_and_fork_inactive_branch(self):
        with ExitStack() as stack:
            clients = self.clients(stack)
            for command, args in (("get_entries", {}), ("get_entries", {"since": "left"}), ("get_tree", {}),
                                  ("get_messages", {}), ("get_fork_messages", {}), ("abort", {}),
                                  ("fork", {"entryId": "left"}), ("get_messages", {}), ("clone", {}), ("get_messages", {})):
                with self.subTest(command=command, args=args):
                    pi, corps = (client.request(command, **args) for client in clients)
                    self.assertTrue(pi["success"], pi)
                    self.assertEqual(corps, pi)
            for client in clients:
                self.assertFalse(client.request("get_entries", since="unknown-id")["success"])

    def test_same_client_observes_stream_and_can_abort_next_turn(self):
        with ExitStack() as stack:
            url, paused, release = stack.enter_context(fixture_endpoint())
            clients = self.clients(stack, url)
            for client in clients:
                for abort in (False, True):
                    paused.clear()
                    release.clear()
                    client.send("prompt", message="pause fixture" if abort else "hello fixture")
                    lifecycle = []
                    abort_response = False
                    settled = False
                    while not settled or abort and not abort_response:
                        record = client.next()
                        kind = record["type"]
                        if kind == "response":
                            self.assertTrue(record["success"], record)
                            abort_response |= record["command"] == "abort"
                        elif kind == "message_update":
                            if record["assistantMessageEvent"]["type"] == "text_delta":
                                lifecycle.append("text")
                                if abort:
                                    self.assertTrue(paused.wait(timeout=3))
                                    client.send("abort")
                                    # Wait until the server has processed abort before finishing the fixture stream.
                                    client.send("get_state")
                        elif kind in ("message_start", "message_end"):
                            role = record["message"]["role"]
                            if role in ("user", "assistant"):
                                lifecycle.append((kind, role))
                                if abort and kind == "message_end" and role == "assistant":
                                    self.assertEqual(record["message"].get("stopReason"), "aborted")
                        elif kind in ("agent_start", "turn_start", "turn_end", "agent_end", "agent_settled"):
                            lifecycle.append(kind)
                            settled = kind == "agent_settled"
                        if kind == "response" and record["command"] == "get_state":
                            release.set()
                    self.assertEqual(lifecycle, ["agent_start", "turn_start", ("message_start", "user"),
                                     ("message_end", "user"), ("message_start", "assistant"), "text",
                                     ("message_end", "assistant"), "turn_end", "agent_end", "agent_settled"])
