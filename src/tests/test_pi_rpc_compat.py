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

    def send(self, kind, **fields):
        self.process.stdin.write((json.dumps({"type": kind, "id": kind, **fields}) + "\n").encode())
        self.process.stdin.flush()

    def next(self):
        record = self.records.get(timeout=15)
        if record is None:
            self.errors.seek(0)
            raise AssertionError(self.errors.read().decode(errors="replace")[:1200])
        return record

    def request(self, kind, *, on_event=None, **fields):
        self.send(kind, **fields)
        while True:
            record = self.next()
            if record.get("id") == kind and record["type"] == "response":
                return record
            if on_event:
                on_event(record)

    def close(self):
        self.process.stdin.close()
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(timeout=5)
        self.reader.join(timeout=3)
        self.process.stdout.close()
        self.errors.close()

    def until_settled(self, on_event=None):
        events = []
        while not events or events[-1]["type"] != "agent_settled":
            record = self.next()
            events.append(record)
            if on_event:
                on_event(record)
        return events


@contextmanager
def fixture_endpoint(read_paths=(), inspect_request=None, *, deltas=None, usage=None, finish="stop"):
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
            status = inspect_request(body) if inspect_request else None
            if status:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                message = "This model's maximum context length is 32768 tokens" if status == 400 else f"{status} Service Unavailable"
                self.wfile.write(json.dumps({"error": {"message": message, "type": "server_error"}}).encode())
                return
            if not body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"id": "offline", "object": "chat.completion", "created": 1, "model": "fixture",
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "summary"}}]}).encode())
                return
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
                if read_paths and body["messages"][-1]["role"] != "tool":
                    tools = {item["function"]["name"] for item in body.get("tools", [])}
                    dispatch = "dispatch_tool" in tools
                    for index, path in enumerate(read_paths):
                        args = {"path": str(path)}
                        if dispatch:
                            args = {"action": "tool", "name": "read-file", "args": args}
                        chunk({"role": "assistant", "tool_calls": [{"index": index, "id": f"read_{index}",
                               "type": "function", "function": {"name": "dispatch_tool" if dispatch else "read",
                                                               "arguments": json.dumps(args)}}]})
                    chunk({}, "tool_calls")
                else:
                    results = [m for m in body["messages"] if m["role"] == "tool"]
                    text = "hello"
                    if read_paths and ([m.get("tool_call_id") for m in results] != ["read_0", "read_1"] or
                                       "offline read succeeded" not in str(results[0].get("content"))):
                        text = "Missing tool results"
                    for fragment in deltas or [{"role": "assistant", "content": text}]:
                        chunk(fragment)
                    if paused:
                        awaiting_abort.set()
                        release.wait(timeout=8)
                    chunk({}, finish(body) if callable(finish) else finish)
                report = {"id": "offline", "object": "chat.completion.chunk", "created": 1, "model": "fixture",
                          "choices": [], "usage": usage or {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}}
                self.wfile.write(("data: " + json.dumps(report) + "\n\n").encode())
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
    def test_local_receipts_keep_call_identity_error_and_measured_usage_after_exchange(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "local.jsonl"
            session = ChatSession("local")
            call = session.add_message("assistant", "Checking files", usage={"input": 4}, tool_calls=[
                {"id": "one", "name": "dispatch_tool", "arguments": "local-secret"},
                {"id": "two", "name": "dispatch_tool", "arguments": "{}"}])
            call.pi_fields["toolNames"] = ["read-file", "read-file"]
            for identity, error in (("one", False), ("two", True)):
                row = session.add_message("tool", "missing" if error else "found", tool_call_id=identity)
                row.pi_fields.update(toolName="read-file", isError=error)
            session.switch(call.id)
            export_pi_session(session, path)
            self.assertNotIn("local-secret", path.read_text())
            restored = import_pi_session(path, "again")
            self.assertEqual(restored.head, call.id)
            self.assertEqual(restored.usage_stats(), session.usage_stats())
            saved_call = restored.entries[call.id]
            self.assertEqual(saved_call.tool_calls, [{**c, "arguments": "{}"} for c in call.tool_calls])
            self.assertEqual(saved_call.pi_fields["toolNames"], ["read-file", "read-file"])
            receipts = [r for r in restored.entries.values() if r.role == "tool"]
            self.assertEqual([(r.tool_call_id, r.pi_fields["toolName"], r.pi_fields["isError"]) for r in receipts],
                             [("one", "read-file", False), ("two", "read-file", True)])

    def test_image_exchange_limits_count_binary_separately(self):
        import base64
        from io import BytesIO
        from PIL import Image
        from _runtime.pi_session import MAX_LINE
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            file = root / "source.jsonl"
            rows = branch_fixture(root)
            png = BytesIO()
            Image.new("RGB", (650, 650)).save(png, format="PNG", compress_level=0)
            image = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png.getvalue()).decode()}
            rows[-1]["message"]["content"] = [image]
            write_jsonl(file, rows)
            target = root / "export.jsonl"
            export_pi_session(import_pi_session(file, "local"), target)
            self.assertEqual(import_pi_session(target, "again").messages[-1].images[0]["data"], image["data"])
            for blocks in ([{**image, "data": "bad!"}], [image] * 5, [image, {"type": "text", "text": "x" * MAX_LINE}]):
                rows[-1]["message"]["content"] = blocks
                write_jsonl(file, rows)
                with self.assertRaises(ValueError):
                    import_pi_session(file, "invalid")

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
    def clients(self, stack, base_url=None, reads=False, extra_models=(), settings=None, root=None, records=None, extra_env=None,
                extensions=None):
        root = root or Path(stack.enter_context(tempfile.TemporaryDirectory()))
        source = root / "source.jsonl"
        write_jsonl(source, records or branch_fixture(root))
        sessions = root / "sessions"
        subprocess.run([sys.executable, "-B", str(SRC / "main.py"), "import-pi", str(source), "--name", "fixture",
                        "--session-dir", str(sessions)], check=True, capture_output=True, cwd=root)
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
            env.update(extra_env or {})
            if base_url:
                specs = [{"id": model, "input": ["text", "image"], "contextWindow": 32768, "maxTokens": 4096}, *extra_models]
                record = {"baseUrl": base_url, "api": "openai-completions", "apiKey": "offline",
                          "models": specs}
                if kind == "corps":
                    record = {"baseUrl": base_url, "apiKeyEnv": "FIXTURE_KEY", "models": specs}
                (config / "models.json").write_text(json.dumps({"providers": {provider: record}}), encoding="utf-8")
            if settings:
                (config / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            arguments = ["--mode", "rpc", "--provider", provider, "--model", model]
            extension_args = ["--extension", str(extensions[kind])] if extensions else ["--no-extensions"]
            if kind == "pi":
                cmd = [shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                       str(upstream / "src/cli.ts"), "--offline", *extension_args,
                       *(["--tools", "read"] if reads else ["--no-tools"]), "--no-skills",
                       "--no-prompt-templates", "--session", str(exported), "--session-dir", str(config), *arguments]
            else:
                cmd = [sys.executable, "-B", str(SRC / "main.py"), "--no-mcp", *extension_args,
                       *(["--tools", "read"] if reads else []), "--session",
                       "fixture", "--session-dir", str(sessions), "--knowledge-dir", str(config / "knowledge"), *arguments]
            client = RpcClient(cmd, root, env)
            stack.callback(client.close)
            clients.append(client)
        return clients

    def test_terminal_dialog_keys_match_pi_components(self):
        import asyncio
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.terminal_agent import terminal_dialog

        cases = [
            ("select", ["\r"], "first"), ("select", ["\x1b[B", "\r"], "second"),
            ("select", ["j", "j", "j", "k", "\r"], "second"), ("select", ["\x1b"], None),
            ("input", ["草", "稿", "\r"], "草稿"), ("input", ["\r"], ""),
            ("input", ["x", "\x03"], None), ("editor", ["\n", "B", "\r"], "A\nB"),
            ("editor", ["\x1b[13;2u", "B", "\r"], "A\nB"), ("editor", ["\x1b"], None)]
        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        script = """
import { readFileSync } from "node:fs";
import { ProcessTerminal, TuiMainScreen } from "@earendil-works/pi-tui";
import { KeybindingsManager } from "./src/core/keybindings.ts";
import { initTheme } from "./src/modes/interactive/theme/theme.ts";
import { ExtensionSelectorComponent } from "./src/modes/interactive/components/extension-selector.ts";
import { ExtensionEditorComponent } from "./src/modes/interactive/components/extension-editor.ts";
import { ExtensionInputComponent } from "./src/modes/interactive/components/extension-input.ts";
initTheme("dark");
const tui = new TuiMainScreen(new ProcessTerminal());
const result = JSON.parse(readFileSync(0, "utf8")).map(([method, keys]) => {
    let value;
    const submit = (v) => {value = v}, cancel = () => {value = null};
    const dialog = method === "editor" ? new ExtensionEditorComponent(tui, new KeybindingsManager(), "Edit", "A", submit, cancel)
        : method === "select" ? new ExtensionSelectorComponent("Select", ["first", "second", "third"], submit, cancel)
        : new ExtensionInputComponent("Input", undefined, submit, cancel);
    for (const key of keys) dialog.handleInput(key);
    if (value === undefined) throw new Error(method + " did not finish");
    return value;
});
console.log(JSON.stringify(result));
"""
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "PI_OFFLINE": "1", "PI_CODING_AGENT_DIR": directory, "HOME": directory, "USERPROFILE": directory}
            pi = subprocess.run([shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                                 "--input-type=module", "-e", script], cwd=upstream, env=env,
                                capture_output=True, input=json.dumps(cases).encode(), timeout=15)
            self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
        self.assertEqual(json.loads(pi.stdout), [expected for _, _, expected in cases])

        async def exercise():
            for method, keys, expected in cases:
                with self.subTest(method=method, keys=keys), create_pipe_input() as pipe, \
                        create_app_session(input=pipe, output=DummyOutput()):
                    fields = {"method": method, "title": method}
                    if method == "editor":
                        fields["prefill"] = "A"
                    if method == "select":
                        fields["options"] = ["first", "second", "third"]
                    pipe.send_text("".join(keys))
                    self.assertEqual(await asyncio.wait_for(terminal_dialog(fields), 3), expected)
        asyncio.run(exercise())

    def test_extension_dialog_wire_contract_and_cancellation(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            pi, corps = root / "dialogs.ts", root / "dialogs.py"
            pi.write_text("""export default function (pi) {
    pi.registerCommand("dialogs", { description: "Exercise dialogs", handler: async (_, ctx) => {
        const ui = ctx.ui, values = [];
        values.push(await ui.confirm("Approve", "Review", {timeout: 0}));
        values.push(await ui.select("Choose", ["one", "two"]));
        values.push(await ui.input("Blank"));
        values.push(await ui.input("Input", "hint"));
        values.push(await ui.editor("Edit", "old\\ntext"));
        values.push(await ui.editor("Cancel"));
        values.push(await ui.input("Timeout", undefined, {timeout: 80}));
        const ctrl = new AbortController();
        const pending = ui.select("Signal", ["one"], {signal: ctrl.signal});
        setTimeout(() => ctrl.abort(), 150);
        values.push(await pending);
        values.push(await ui.confirm("Already cancelled", "", {signal: ctrl.signal}));
        ui.notify(JSON.stringify(values));
    }});
}""", encoding="utf-8")
            corps.write_text("""import json
from threading import Event, Timer

def setup(api):
    def run(_):
        ui = api.ui
        values = [ui.confirm("Approve", "Review", timeout=0), ui.select("Choose", ["one", "two"]),
                  ui.input("Blank"), ui.input("Input", "hint"), ui.editor("Edit", "old\\ntext"), ui.editor("Cancel"),
                  ui.input("Timeout", timeout=80)]
        signal = Event()
        timer = Timer(0.15, signal.set)
        timer.start()
        try:
            values.append(ui.select("Signal", ["one"], signal=signal))
            values.append(ui.confirm("Already cancelled", "", signal=signal))
        finally:
            timer.cancel()
        ui.notify(json.dumps(values))
    api.register_command("dialogs", "Exercise dialogs", run)
""", encoding="utf-8")
            expected = [
                ({"method": "confirm", "title": "Approve", "message": "Review", "timeout": 0}, {"confirmed": True}),
                ({"method": "select", "title": "Choose", "options": ["one", "two"]}, {"value": "two"}),
                ({"method": "input", "title": "Blank"}, {"value": ""}),
                ({"method": "input", "title": "Input", "placeholder": "hint"}, {"value": "草稿"}),
                ({"method": "editor", "title": "Edit", "prefill": "old\ntext"}, {"value": "new\ntext"}),
                ({"method": "editor", "title": "Cancel"}, {"cancelled": True}),
                ({"method": "input", "title": "Timeout", "timeout": 80}, None),
                ({"method": "select", "title": "Signal", "options": ["one"]}, None)]
            for client in self.clients(stack, root=root, extensions={"pi": pi, "corps": corps}):
                client.send("prompt", message="/dialogs")
                def next_ui():
                    while True:
                        event = client.next()
                        if event["type"] == "extension_ui_request":
                            return event
                        if event["type"] == "response":
                            self.assertTrue(event["success"], event)
                ids = []
                for fields, response in expected:
                    request = next_ui()
                    dialog_id = request.pop("id")
                    self.assertTrue(dialog_id)
                    self.assertNotIn(dialog_id, ids)
                    self.assertEqual(request, {"type": "extension_ui_request", **fields})
                    if ids:
                        client.send("extension_ui_response", id=ids[-1], cancelled=True)
                    ids.append(dialog_id)
                    if response:
                        client.send("extension_ui_response", id=dialog_id, **response)
                result = next_ui()
                self.assertEqual(set(result), {"type", "id", "method", "message"})
                self.assertEqual(result["method"], "notify")
                self.assertEqual(json.loads(result["message"]), [True, "two", "", "草稿", "new\ntext", None, None, None, False])

    def test_pasted_drafts_match_pi_editor(self):
        from prompt_toolkit.document import Document
        from tui.terminal_draft import DraftPastes

        cases = [
            ("AB", 1, "/tmp/test"), ("草B", 1, "/tmp"), ("AZ", 1, "x\r\n\t\x00y\rz"),
            ("A", 1, "\x1b[106;5uX\x1b[73;5uY"), ("B", 0, ""), ("left\n", 0, ".path"),
            ("", 0, "\n".join(["x"] * 10)), ("LR", 1, "\n".join(["x"] * 11)),
            ("", 0, "a" * 1000), ("XY", 1, "😀" * 500 + "x"),
        ]
        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/tui"
        script = r"""
import {readFileSync} from "node:fs";
import {Editor, ProcessTerminal, TuiMainScreen} from "./src/index.ts";
import {defaultEditorTheme} from "./test/test-themes.ts";
const output = JSON.parse(readFileSync(0, "utf8")).map(([initial, left, paste]) => {
    const editor = new Editor(new TuiMainScreen(new ProcessTerminal()), defaultEditorTheme);
    editor.setText(initial);
    for (let i = 0; i < left; i++) editor.handleInput("\x1b[D");
    editor.handleInput("\x1b[200~" + paste + "\x1b[201~");
    const result = [editor.getText(), editor.getExpandedText()];
    editor.handleInput("!");
    result.push(editor.getExpandedText());
    return result;
});
console.log(JSON.stringify(output));
"""
        loader = upstream.parent / "coding-agent/src/experimental/source-resolver.ts"
        pi = subprocess.run([shutil.which("node"), "--import", loader.as_uri(), "--input-type=module", "-e", script],
                            input=json.dumps(cases).encode(), capture_output=True, cwd=upstream, timeout=15)
        self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
        for (initial, left, text), expected in zip(cases, json.loads(pi.stdout), strict=True):
            with self.subTest(initial=initial, length=len(text)):
                pastes = DraftPastes()
                draft = pastes.paste(Document(initial, len(initial) - left), text)
                continued = draft.text_before_cursor + "!" + draft.text_after_cursor
                self.assertEqual([draft.text, pastes.expand(draft.text), pastes.expand(continued)], expected)

    def test_terminal_theme_catalog_and_palettes_match_pi(self):
        from tui.chat import ChatCli
        from resources import Resources
        from themes import parse_theme

        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {**os.environ, "PI_OFFLINE": "1", "PI_CODING_AGENT_DIR": directory,
                   "HOME": directory, "USERPROFILE": directory}
            script = """
import { getResolvedThemeColors, stopThemeWatcher } from "./src/modes/interactive/theme/theme.ts";
import { InteractiveMode } from "./src/modes/interactive/interactive-mode.ts";
import { InteractiveThemeController } from "./src/modes/interactive/theme/theme-controller.ts";
import { colorToHex, parseColor } from "@earendil-works/pi-tui";
const cases = ["#AbC", "oklch(70% 0.4 270)", "oklch(100% 0.3 150)", "okhsl(75 0% 40%)", "okhsl(200 100% 100%)"];
let saved;
const settingsManager = { getThemeSetting: () => saved, getTheme: () => saved, setTheme: name => { saved = name; } };
const host = { onTerminalColorSchemeChange: () => () => {}, invalidate() {}, setTerminalColorSchemeNotifications() {} };
const themeController = new InteractiveThemeController(host, {getSettingsManager: () => settingsManager, onChanged() {}});
const ui = InteractiveMode.prototype.createExtensionUIContext.call({ themeController, settingsManager });
const switches = ["dark", ui.getTheme("light"), "absent"].map(value => [ui.setTheme(value), ui.theme.name, saved]);
console.log(JSON.stringify({
    catalog: ui.getAllThemes().map(t => [t.name, Boolean(t.path)]),
    palettes: ["dark", "light"].map(name => [ui.getTheme(name).appearance, getResolvedThemeColors(name)]),
    samples: cases.map(value => [value, colorToHex(parseColor(value))]),
    switches,
}));
themeController.dispose();
stopThemeWatcher();
"""
            pi = subprocess.run([shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                                 "--input-type=module", "-e", script], cwd=upstream, env=env,
                                capture_output=True, timeout=20)
            self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
            expected = json.loads(pi.stdout)
            resources = Resources(root, config_home=root)
            cli = ChatCli("openai", "fixture", root / "knowledge", session_manager=SessionManager(root / "sessions"))
            cli.use_resources(resources)
            switches = []
            for value in ("dark", resources.theme("light"), "absent"):
                result = cli.apply_theme(value, persist=True)
                switches.append([result, cli.theme.name, resources.settings.get("theme")])
            self.assertEqual(switches, expected["switches"])
            self.assertEqual([[t["name"], bool(t["path"])] for t in resources.all_themes()], expected["catalog"])
            for name, (appearance, colors) in zip(("dark", "light"), expected["palettes"]):
                theme = resources.theme(name)
                self.assertEqual(theme.appearance, appearance)
                self.assertEqual({k: v for k, v in theme.items() if k != "assistant"}, colors)
            source = json.loads(resources.theme("dark").source_path.read_text(encoding="utf-8"))
            for value, rgb in expected["samples"]:
                source["colors"]["accent"] = value
                self.assertEqual(parse_theme(source)["accent"], rgb, value)

    def test_working_indicator_matches_pi_during_live_updates(self):
        from unittest.mock import Mock, patch
        from prompt_toolkit.formatted_text.utils import fragment_list_to_text
        from tui.terminal_indicator import WorkingIndicator

        actions = [
            ["visible", True], ["start"], ["tick"], ["message", "Scanning"], ["tick"],
            ["indicator", {"frames": ["A", "B"], "intervalMs": 250}], ["tick"], ["visible", True],
            ["visible", False], ["message", ""], ["visible", True], ["tick"],
            ["indicator", {"frames": ["●"]}], ["message", None], ["indicator", {"frames": []}],
            ["indicator", {"frames": ["", "X"], "intervalMs": 0}], ["tick"],
            ["indicator", None], ["end"], ["message", "Next"], ["start"], ["end"]]
        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        script = """
import { readFileSync } from "node:fs";
import { stripVTControlCharacters } from "node:util";
import { InteractiveMode } from "./src/modes/interactive/interactive-mode.ts";
import { initTheme } from "./src/modes/interactive/theme/theme.ts";
initTheme("dark");
let tick, interval = null;
globalThis.setInterval = (fn, ms) => {tick = fn; interval = ms; return {};};
globalThis.clearInterval = () => {tick = undefined; interval = null;};
const mode = Object.create(InteractiveMode.prototype);
Object.assign(mode, {ui: {requestRender() {}}, editor: {}, defaultEditor: {setWorkingStatusIndicator() {}},
    statusContainer: {clear() {}, addChild() {}}, options: {}, workingVisible: true, defaultWorkingMessage: "Working"});
Object.defineProperty(mode, "session", {value: {isStreaming: false}});
const ui = mode.createExtensionUIContext();
const snapshots = JSON.parse(readFileSync(0, "utf8")).map(([action, value]) => {
    if (action === "start") {mode.session.isStreaming = true; if (mode.workingVisible) mode.showWorkingStatusIndicator();}
    if (action === "end") {mode.session.isStreaming = false; mode.clearStatusIndicator("working");}
    if (action === "visible") ui.setWorkingVisible(value);
    if (action === "message") ui.setWorkingMessage(value ?? undefined);
    if (action === "indicator") ui.setWorkingIndicator(value ?? undefined);
    if (action === "tick") tick();
    const indicator = mode.activeStatusIndicator;
    return [indicator ? stripVTControlCharacters(indicator.renderInBorder(80)) : null, interval];
});
console.log(JSON.stringify(snapshots));
"""
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "PI_OFFLINE": "1", "PI_CODING_AGENT_DIR": directory,
                   "HOME": directory, "USERPROFILE": directory}
            pi = subprocess.run([shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                                 "--input-type=module", "-e", script], cwd=upstream, env=env,
                                input=json.dumps(actions).encode(), capture_output=True, timeout=20)
        self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
        indicator = WorkingIndicator(lambda: None)
        with patch("tui.terminal_indicator.asyncio.get_running_loop") as loop:
            schedule = loop.return_value.call_later
            schedule.side_effect = lambda delay, callback: Mock()
            for operation, expected in zip(actions, json.loads(pi.stdout), strict=True):
                action, *args = operation
                previous = indicator.timer
                if action == "start" or action == "end":
                    indicator.set_active(action == "start")
                elif action == "visible":
                    indicator.set_visible(args[0])
                elif action == "message":
                    indicator.set_message(args[0])
                elif action == "indicator":
                    options = args[0] or {}
                    indicator.set_indicator(options.get("frames"), options.get("intervalMs"))
                else:
                    schedule.call_args.args[1]()
                if previous is not None and previous is not indicator.timer and action != "tick":
                    previous.cancel.assert_called_once_with()
                line = fragment_list_to_text(indicator.render()) if indicator.shown else None
                delay = schedule.call_args.args[0] * 1000 if indicator.timer is not None else None
                self.assertEqual([line, delay], expected, operation)

    def test_interactive_header_footer_lifecycle_matches_pi(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch
        from prompt_toolkit import PromptSession
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Window
        from prompt_toolkit.output import DummyOutput
        from _runtime.model_catalog import API_KEYS
        from tui.terminal_agent import TerminalExtensionView
        from themes import builtin_theme

        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        script = """
import {InteractiveMode} from "./src/modes/interactive/interactive-mode.ts";
import {initTheme} from "./src/modes/interactive/theme/theme.ts";
import {FooterDataProvider} from "./src/core/footer-data-provider.ts";
import {Container} from "@earendil-works/pi-tui";
initTheme("dark");
const mode = Object.create(InteractiveMode.prototype), trace = [];
Object.assign(mode, {ui: {requestRender() {}}, builtInHeader: {}, footer: {}, toolOutputExpanded: false,
    headerContainer: new Container(), footerContainer: new Container(), loadedResourcesContainer: new Container(),
    chatContainer: new Container(), footerDataProvider: new FooterDataProvider(process.env.PI_CODING_AGENT_DIR), showStatus() {}});
mode.headerContainer.addChild(mode.builtInHeader);
mode.footerDataProvider.setExtensionStatus("task", " A  B ");
mode.footerDataProvider.setAvailableProviderCount(2);
const ui = mode.createExtensionUIContext();
const header = name => (app, theme) => {
    trace.push([name, app === mode.ui, theme.name]);
    return {setExpanded: v => trace.push([name,v]), dispose: () => trace.push(["dispose",name])};
};
ui.setHeader(header("one")); ui.setToolsExpanded(true); ui.setToolsExpanded(true); ui.setHeader(header("two"));
ui.setFooter((app, theme, data) => {
    trace.push([app === mode.ui, theme.name, data.getGitBranch(), data.getExtensionStatuses().get("task"), data.getAvailableProviderCount()]);
    return {dispose: () => trace.push(["dispose","footer"])};
});
ui.setHeader(undefined); ui.setFooter(undefined);
trace.push([mode.headerContainer.children.includes(mode.builtInHeader), mode.footerContainer.children.includes(mode.footer)]);
mode.footerDataProvider.dispose(); console.log(JSON.stringify(trace));
"""
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ, "PI_CODING_AGENT_DIR": root, "PI_OFFLINE": "1", "HOME": root, "USERPROFILE": root}
            pi = subprocess.run([shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                                 "--input-type=module", "-e", script], cwd=upstream, env=env, capture_output=True, timeout=20)
            self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
            trace = []
            async def exercise():
                prompt = PromptSession(key_bindings=KeyBindings())
                cli = SimpleNamespace(theme=builtin_theme("dark"), tool_output_expanded=False, provider="p", model="m")
                view = TerminalExtensionView(prompt, cli)
                view.update({"method": "setStatus", "statusKey": "task", "statusText": " A  B "}, cli.theme)
                def header(name):
                    def build(app, theme):
                        trace.append([name, app is prompt.app, theme.name])
                        window = Window()
                        window.set_expanded = lambda v: trace.append([name, v])
                        window.dispose = lambda: trace.append(["dispose", name])
                        return window
                    return build
                def footer(app, theme, data):
                    trace.append([app is prompt.app, theme.name, data.get_git_branch(),
                                  data.get_extension_statuses()["task"], data.get_available_provider_count()])
                    window = Window()
                    window.dispose = lambda: trace.append(["dispose", "footer"])
                    return window
                view.set_bar("header", header("one"))
                cli.tool_output_expanded = True
                view.header_expanded(True)
                view.set_bar("header", header("two"))
                view.set_bar("footer", footer)
                view.set_bar("header", None)
                view.set_bar("footer", None)
                trace.append([not view.header.children, not view.footer.children])
            config = {name: {"baseUrl": "http://127.0.0.1:9/v1", "apiKeyEnv": "FIXTURE_KEY", "models": ids}
                      for name, ids in (("billing", ["one", "two"]), ("reports", ["three"]))}
            (Path(root) / "models.json").write_text(json.dumps({"providers": config}), encoding="utf-8")
            fixtures = dict.fromkeys(API_KEYS.values(), "")
            fixtures.update(CORPS_CONFIG_DIR=root, FIXTURE_KEY="offline")
            with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()), \
                    patch("tui.terminal_footer.Path.cwd", return_value=Path(root)), \
                    patch.dict(os.environ, fixtures):
                asyncio.run(exercise())
            self.assertEqual(trace, json.loads(pi.stdout))

    def test_interactive_autocomplete_stack_and_token_boundaries_match_pi(self):
        import asyncio
        from types import SimpleNamespace
        from prompt_toolkit import PromptSession
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.completion import Completion, WordCompleter
        from prompt_toolkit.document import Document
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.output import DummyOutput
        from tui.terminal_autocomplete import TerminalAutocomplete

        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        tokens = ["$", "in$word", "回覆，($事", "回覆・%事", "use [%", "@\"a b", "#1", "%name x", "x/y"]
        script = """
import {InteractiveMode} from "./src/modes/interactive/interactive-mode.ts";
import {Editor} from "@earendil-works/pi-tui";
import {readFileSync} from "node:fs";
const trace = [], mode = Object.create(InteractiveMode.prototype), editor = Object.create(Editor.prototype);
mode.editor = mode.defaultEditor = {setAutocompleteProvider(p) {editor.setAutocompleteTriggerCharacters(p.triggerCharacters ?? []);}};
mode.autocompleteProviderWrappers = [];
mode.createBaseAutocompleteProvider = () => ({
    async getSuggestions() {return {prefix:"", items:[{value:"ok",label:"ok"}]};},
    applyCompletion(lines,row,col,item) {const text=lines[row]; return [text.slice(0,col)+item.value+text.slice(col),col+item.value.length];},
    shouldTriggerFileCompletion() {return true;}
});
const ui = mode.createExtensionUIContext();
for (const symbol of ["$","%"]) ui.addAutocompleteProvider(current => {
    trace.push(["build",symbol]);
    return {triggerCharacters:[symbol,symbol,"/"," "],
        shouldTriggerFileCompletion(...a){trace.push(["allow",symbol]); return current.shouldTriggerFileCompletion(...a);},
        async getSuggestions(...a){trace.push(["get",symbol,a[3].force]); return current.getSuggestions(...a);},
        applyCompletion(...a){trace.push(["apply",symbol]); return current.applyCompletion(...a);}
    };
});
const p=mode.autocompleteProvider, doc=[["tail"],0,0];
p.shouldTriggerFileCompletion(...doc);
const result=await p.getSuggestions(...doc,{force:true,signal:new AbortController().signal});
trace.push(p.applyCompletion(...doc,result.items[0],result.prefix));
trace.push(JSON.parse(readFileSync(0,"utf8")).map(t => editor.autocompleteTriggerPattern.test(t)));
console.log(JSON.stringify(trace));
"""
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ, "PI_CODING_AGENT_DIR": root, "PI_OFFLINE": "1", "HOME": root, "USERPROFILE": root}
            pi = subprocess.run([shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                                 "--input-type=module", "-e", script], cwd=upstream, env=env,
                                input=json.dumps(tokens).encode(), capture_output=True, timeout=20)
        self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
        trace = []
        def wrapper(symbol):
            def build(current):
                trace.append(["build", symbol])
                def allow(doc):
                    trace.append(["allow", symbol])
                    return current.should_trigger_file_completion(doc)
                async def suggest(doc, *, force, signal):
                    trace.append(["get", symbol, force])
                    return await current.get_suggestions(doc, force=force, signal=signal)
                def apply(doc, item):
                    trace.append(["apply", symbol])
                    return current.apply_completion(doc, item)
                return SimpleNamespace(trigger_characters=[symbol, symbol, "/", " "], should_trigger_file_completion=allow,
                                       get_suggestions=suggest, apply_completion=apply)
            return build
        async def exercise():
            prompt = PromptSession(completer=WordCompleter(["ok"]), key_bindings=KeyBindings())
            controller = TerminalAutocomplete(prompt)
            controller.add(wrapper("$"))
            controller.add(wrapper("%"))
            provider = controller.provider
            doc = Document("tail", 0)
            self.assertTrue(provider.should_trigger_file_completion(doc))
            items = await provider.get_suggestions(doc, force=True, signal=asyncio.Event())
            self.assertIsInstance(items[0], Completion)
            updated = provider.apply_completion(doc, items[0])
            trace.append([updated.text, updated.cursor_position])
            trace.append([bool(controller.trigger.search(t)) for t in tokens])
            self.assertEqual(trace, json.loads(pi.stdout))
            with self.assertRaisesRegex(ValueError, "get_suggestions"):
                controller.add(lambda _: object())
            self.assertIs(controller.provider, provider)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            asyncio.run(exercise())

    def test_hidden_thinking_labels_match_pi_for_completed_and_live_messages(self):
        from types import SimpleNamespace
        from prompt_toolkit.formatted_text.utils import fragment_list_to_text
        from session import ChatSession
        from tui.terminal_thinking import TerminalThinking

        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        script = r"""
import {stripVTControlCharacters} from "node:util";
import {InteractiveMode} from "./src/modes/interactive/interactive-mode.ts";
import {AssistantMessageComponent} from "./src/modes/interactive/components/assistant-message.ts";
import {initTheme} from "./src/modes/interactive/theme/theme.ts";
initTheme("dark");
const mode=Object.create(InteractiveMode.prototype);
Object.assign(mode,{ui:{requestRender(){}},defaultHiddenThinkingLabel:"Thinking...",hiddenThinkingLabel:"Thinking...",
    chatContainer:{children:[]}});
const ui=mode.createExtensionUIContext(), trace=[];
const think=thinking=>({type:"thinking",thinking});
function message(content){return {role:"assistant",stopReason:"stop",content};}
function create(content){return new AssistantMessageComponent(message(content),true,undefined,mode.hiddenThinkingLabel);}
function snapshot(){
    const components=[...mode.chatContainer.children,mode.streamingComponent].filter(Boolean);
    trace.push(components.flatMap(c=>c.render(80).map(s=>stripVTControlCharacters(s).trim())
        .filter(s=>s && s!=="SEPARATOR")).join("\n"));
}
const old=create([think("alpha"),think(" "),{type:"text",text:"SEPARATOR"},think("beta")]);
mode.chatContainer.children.push(old); snapshot();
ui.setHiddenThinkingLabel("檢查"); snapshot();
const live=mode.streamingComponent=create([think("  ")]); snapshot();
live.updateContent(message([think("gamma")]),true); snapshot();
ui.setHiddenThinkingLabel(""); snapshot();
old.setHideThinkingBlock(false); live.setHideThinkingBlock(false); snapshot();
ui.setHiddenThinkingLabel("first\nsecond"); snapshot();
old.setHideThinkingBlock(true); live.setHideThinkingBlock(true); snapshot();
mode.chatContainer.children.push(live); mode.streamingComponent=undefined;
ui.setHiddenThinkingLabel(); snapshot();
console.log(JSON.stringify(trace));
"""
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ, "PI_CODING_AGENT_DIR": root, "PI_OFFLINE": "1", "HOME": root, "USERPROFILE": root}
            pi = subprocess.run([shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                                 "--input-type=module", "-e", script], cwd=upstream, env=env,
                                capture_output=True, timeout=20)
        self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
        cli = SimpleNamespace(session=ChatSession("sample"), show_thinking=False)
        panel = TerminalThinking(cli, lambda: None)
        trace = []
        def snapshot():
            trace.append(fragment_list_to_text(panel.page(80, 50)))
        panel.delta("thinking", "alpha ")
        panel.delta("thinking", " ")
        panel.delta("text", "SEPARATOR")
        panel.delta("thinking", "beta")
        panel.finish(cli.session.add_message("assistant", "SEPARATOR"))
        snapshot()
        panel.set_label("檢查")
        snapshot()
        panel.delta("thinking", "  ")
        snapshot()
        panel.delta("thinking", "gamma")
        snapshot()
        panel.set_label("")
        snapshot()
        cli.show_thinking = True
        snapshot()
        panel.set_label("first\nsecond")
        snapshot()
        cli.show_thinking = False
        snapshot()
        panel.finish(cli.session.add_message("assistant", ""))
        panel.set_label(None)
        snapshot()
        self.assertEqual(trace, json.loads(pi.stdout))

    def test_terminal_input_listener_chain_matches_pi(self):
        from extension_ui import TerminalInputListeners

        upstream = Path(os.environ["CORPS_PI_CHECKOUT"]) / "packages/coding-agent"
        inputs = ["a", "\x1b[A", "!", "-", "?", "+", "中", "\x1b[200~x\ny\x1b[201~", "#"]
        chunks = ["a\x1b", "[A!-?", "+中\x1b[200~x", "\ny\x1b[201~#"]
        script = r"""
import {readFileSync} from "node:fs";
import {InteractiveMode} from "./src/modes/interactive/interactive-mode.ts";
import {StdinBuffer,TuiMainScreen} from "@earendil-works/pi-tui";
const trace=[], tui=new TuiMainScreen({});
tui.requestImmediateRender=tui.requestRender=()=>{};
tui.setFocus({handleInput(data){trace.push(["editor",data]);}});
const mode=Object.create(InteractiveMode.prototype);
Object.assign(mode,{ui:tui,extensionTerminalInputSubscriptions:new Set()});
const ui=mode.createExtensionUIContext();
const third=d=>{trace.push(["third",d]);};
function first(d){
    trace.push(["first",d]);
    if(d==="a") return {data:"A"};
    if(d==="!") return {consume:true,data:"ignored"};
    if(d==="-") return {data:""};
    if(d==="+"){unsub();ui.onTerminalInput(third);}
}
function second(d){
    trace.push(["second",d]);
    if(d==="") return {data:"restored"};
    if(d==="?") return {data:""};
}
ui.onTerminalInput(first);
const unsub=ui.onTerminalInput(second);
ui.onTerminalInput(second);
const input=new StdinBuffer();
input.on("data", d=>tui.handleTerminalInput(d));
input.on("paste", d=>tui.handleTerminalInput("\x1b[200~"+d+"\x1b[201~"));
for(const chunk of JSON.parse(readFileSync(0,"utf8"))) input.process(chunk);
input.destroy();
unsub();mode.clearExtensionTerminalInputListeners();tui.handleTerminalInput("z");
console.log(JSON.stringify(trace));
"""
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ, "PI_CODING_AGENT_DIR": root, "PI_OFFLINE": "1", "HOME": root, "USERPROFILE": root}
            pi = subprocess.run([shutil.which("node"), "--import", (upstream / "src/experimental/source-resolver.ts").as_uri(),
                                 "--input-type=module", "-e", script], cwd=upstream, env=env,
                                input=json.dumps(chunks).encode(), capture_output=True, timeout=20)
        self.assertEqual(pi.returncode, 0, pi.stderr.decode(errors="replace"))
        listeners, trace = TerminalInputListeners(), []
        def third(data):
            trace.append(["third", data])
        def first(data):
            trace.append(["first", data])
            if data == "+":
                unsub()
                listeners.add(third)
            return {"a": {"data": "A"}, "!": {"consume": True, "data": "ignored"}, "-": {"data": ""}}.get(data)
        def second(data):
            trace.append(["second", data])
            return {"": {"data": "restored"}, "?": {"data": ""}}.get(data)
        listeners.add(first)
        unsub = listeners.add(second)
        listeners.add(second)
        for data in inputs:
            result = listeners.dispatch(data)
            if result:
                trace.append(["editor", result])
        unsub()
        listeners.clear()
        trace.append(["editor", listeners.dispatch("z")])
        self.assertEqual(trace, json.loads(pi.stdout))

    def test_extension_display_updates_need_no_reply(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            pi, corps = root / "display.ts", root / "display.py"
            pi.write_text("""export default function (pi) {
    pi.registerCommand("display", { description: "Update UI", handler: async (_, {ui}) => {
        ui.setStatus("build", "Running"); ui.setStatus("build", ""); ui.setStatus("build", undefined);
        ui.setWidget("notes", ["one", "two"]); ui.setWidget("notes", [], {placement: "belowEditor"});
        ui.setWidget("notes", () => { throw Error("RPC invoked a widget factory"); });
        const unsupportedFactory = () => { throw Error("RPC invoked a header/footer factory"); };
        ui.setHeader(unsupportedFactory); ui.setFooter(unsupportedFactory); ui.setHeader(); ui.setFooter();
        ui.addAutocompleteProvider(unsupportedFactory);
        ui.setEditorComponent(unsupportedFactory);
        if (ui.getEditorComponent() !== undefined) throw Error("RPC exposed an editor factory");
        ui.setEditorComponent();
        if (await ui.custom(unsupportedFactory) !== undefined) throw Error("RPC returned custom UI result");
        const unsubscribe = ui.onTerminalInput(unsupportedFactory); unsubscribe(); unsubscribe();
        ui.setHiddenThinkingLabel("Custom"); ui.setHiddenThinkingLabel(""); ui.setHiddenThinkingLabel();
        ui.setWidget("notes", undefined, {placement: "aboveEditor"});
        ui.setTitle("窗口"); ui.setEditorText("草稿\\r\\n\\tend"); ui.setEditorText("");
        ui.pasteToEditor("raw\\r\\n\\ttext");
        ui.notify("read=" + ui.getEditorText());
        ui.pasteToEditor("");
        const expanded = [ui.getToolsExpanded()];
        for (const value of [true, true, false]) {
            ui.setToolsExpanded(value);
            expanded.push(ui.getToolsExpanded());
        }
        ui.notify(JSON.stringify(expanded));
        ui.setWorkingMessage("Scanning"); ui.setWorkingVisible(false);
        ui.setWorkingIndicator({frames: ["A", "B"], intervalMs: 100}); ui.setWorkingIndicator({frames: []});
        ui.setWorkingMessage(); ui.setWorkingIndicator(); ui.setWorkingVisible(true);
        ui.notify(JSON.stringify([ui.theme.name, ui.getAllThemes(), ui.getTheme("dark") ?? null, ui.setTheme("light"), ui.setTheme(ui.theme)]));
        ui.notify("done");
    }});
}""", encoding="utf-8")
            corps.write_text("""def setup(api):
    def update(_):
        ui = api.ui
        ui.set_status("build", "Running")
        ui.set_status("build", "")
        ui.set_status("build")
        ui.set_widget("notes", ["one", "two"])
        ui.set_widget("notes", [], placement="belowEditor")
        def factory(app, theme):
            raise AssertionError("RPC invoked a widget factory")
        ui.set_widget("notes", factory)
        ui.set_header(factory)
        ui.set_footer(factory)
        ui.add_autocomplete_provider(factory)
        ui.set_editor_component(factory)
        assert ui.get_editor_component() is None
        ui.set_editor_component()
        assert ui.custom(factory) is None
        unsubscribe = ui.on_terminal_input(factory)
        unsubscribe()
        unsubscribe()
        ui.set_hidden_thinking_label("Custom")
        ui.set_hidden_thinking_label("")
        ui.set_hidden_thinking_label()
        ui.set_header()
        ui.set_footer()
        ui.set_widget("notes", None, placement="aboveEditor")
        ui.set_title("窗口")
        ui.set_editor_text("草稿\\r\\n\\tend")
        ui.set_editor_text("")
        ui.paste_to_editor("raw\\r\\n\\ttext")
        ui.notify("read=" + ui.get_editor_text())
        ui.paste_to_editor("")
        import json
        expanded = [ui.get_tools_expanded()]
        for value in (True, True, False):
            ui.set_tools_expanded(value)
            expanded.append(ui.get_tools_expanded())
        ui.notify(json.dumps(expanded, separators=(",", ":")))
        ui.set_working_message("Scanning")
        ui.set_working_visible(False)
        ui.set_working_indicator(["A", "B"], interval_ms=100)
        ui.set_working_indicator([])
        ui.set_working_message()
        ui.set_working_indicator()
        ui.set_working_visible(True)
        ui.notify(json.dumps([ui.theme.name, ui.get_all_themes(), ui.get_theme("dark"), ui.set_theme("light"), ui.set_theme(ui.theme)], separators=(",", ":")))
        ui.notify("done")
    api.register_command("display", "Update UI", update)
""", encoding="utf-8")
            unsupported = {"success": False, "error": "Theme switching not supported in RPC mode"}
            expected = [
                {"method": "setStatus", "statusKey": "build", "statusText": "Running"},
                {"method": "setStatus", "statusKey": "build", "statusText": ""},
                {"method": "setStatus", "statusKey": "build"},
                {"method": "setWidget", "widgetKey": "notes", "widgetLines": ["one", "two"]},
                {"method": "setWidget", "widgetKey": "notes", "widgetLines": [], "widgetPlacement": "belowEditor"},
                {"method": "setWidget", "widgetKey": "notes", "widgetPlacement": "aboveEditor"},
                {"method": "setTitle", "title": "窗口"},
                {"method": "set_editor_text", "text": "草稿\r\n\tend"},
                {"method": "set_editor_text", "text": ""},
                {"method": "set_editor_text", "text": "raw\r\n\ttext"},
                {"method": "notify", "message": "read="},
                {"method": "set_editor_text", "text": ""},
                {"method": "notify", "message": "[false,false,false,false]"},
                {"method": "notify", "message": json.dumps(["dark", [], None, unsupported, unsupported], separators=(",", ":"))},
                {"method": "notify", "message": "done"},
            ]
            for client in self.clients(stack, root=root, settings={"theme": "dark"}, extensions={"pi": pi, "corps": corps}):
                client.send("prompt", message="/display")
                ids = set()
                for fields in expected:
                    while True:
                        record = client.next()
                        if record["type"] == "extension_ui_request":
                            break
                        if record["type"] == "response":
                            self.assertTrue(record["success"], record)
                    request_id = record.pop("id")
                    self.assertTrue(request_id)
                    self.assertNotIn(request_id, ids)
                    ids.add(request_id)
                    self.assertEqual(record, {"type": "extension_ui_request", **fields})
                self.assertTrue(client.request("get_state")["success"])

    def test_public_model_definitions_and_live_queue_state(self):
        with ExitStack() as stack:
            url, paused, release = stack.enter_context(fixture_endpoint())
            spec = {"id": "thinker", "name": "Local Thinker", "reasoning": True, "input": ["text"],
                    "thinkingLevelMap": {"minimal": None}, "cost": {"input": 1, "output": 2, "cacheRead": 0.5, "cacheWrite": 3}}
            spec["cost"]["tiers"] = [{**spec["cost"], "inputTokensAbove": 32000, "output": 4}]
            settings = {"steeringMode": "all", "compaction": {"enabled": False}}
            clients = self.clients(stack, url, extra_models=[spec], settings=settings)
            snapshots = []
            for client in clients:
                paused.clear()
                release.clear()
                models = client.request("get_available_models")["data"]["models"]
                state = client.request("get_state")["data"]
                state.pop("sessionFile")  # Each CLI owns its own storage path.
                self.assertEqual(state["model"], models[0])
                self.assertNotIn("sessionName", state)
                self.assertFalse(state["autoCompactionEnabled"])
                self.assertEqual((state["steeringMode"], state["messageCount"]), ("all", 3))
                self.assertEqual(len(models), 2)
                self.assertNotIn("apiKey", str(models))
                self.assertEqual(client.request("set_model", provider="fixture-provider", modelId="thinker")["data"], models[1])
                self.assertEqual(client.request("get_state")["data"]["model"], models[1])
                self.assertEqual(client.request("cycle_model")["data"]["model"], models[0])
                self.assertFalse(client.request("set_model", provider="fixture-provider", modelId="missing")["success"])
                client.send("prompt", message="pause fixture")
                self.assertTrue(paused.wait(10))
                self.assertTrue(client.request("steer", message="adjust")["success"])
                self.assertTrue(client.request("follow_up", message="after")["success"])
                busy = client.request("get_state")["data"]
                self.assertTrue(busy["isStreaming"])
                self.assertFalse(busy["isCompacting"])
                self.assertEqual(busy["pendingMessageCount"], 2)
                self.assertEqual(client.request("get_available_models")["data"]["models"], models)
                client.request("clear_queue")
                self.assertEqual(client.request("get_state")["data"]["pendingMessageCount"], 0)
                release.set()
                client.until_settled()
                settled = client.request("get_state")["data"]
                self.assertFalse(settled["isStreaming"])
                self.assertEqual(settled["messageCount"], len(client.request("get_messages")["data"]["messages"]))
                snapshots.append((models, state))
            self.assertEqual(*snapshots)

    def test_queue_snapshots_precede_acknowledgment_and_each_delivered_message(self):
        with ExitStack() as stack:
            url, waiting, release = stack.enter_context(fixture_endpoint())
            for client in self.clients(stack, url, settings={"steeringMode": "all"}):
                def queue_command(kind, steering, follow_up, **fields):
                    events = []
                    reply = client.request(kind, on_event=events.append, **fields)
                    self.assertTrue(reply["success"], reply)
                    self.assertEqual([e for e in events if e["type"] == "queue_update"],
                                     [{"type": "queue_update", "steering": steering, "followUp": follow_up}])

                waiting.clear()
                release.clear()
                queue_command("clear_queue", [], [])
                client.send("prompt", message="pause fixture")
                try:
                    self.assertTrue(waiting.wait(10))
                    queue_command("follow_up", [], ["discard"], message="discard")
                    queue_command("clear_queue", [], [])
                    queue_command("steer", ["one"], [], message="one")
                    queue_command("steer", ["one", "two"], [], message="two")
                    queue_command("follow_up", ["one", "two"], ["one"], message="one")
                finally:
                    release.set()
                delivery = []
                for event in client.until_settled():
                    if event["type"] == "queue_update":
                        delivery.append((event["steering"], event["followUp"]))
                    if event["type"] == "message_start" and event["message"]["role"] == "user":
                        parts = event["message"]["content"]
                        delivery.append(parts if isinstance(parts, str) else "".join(p["text"] for p in parts))
                self.assertEqual(delivery, [(["two"], ["one"]), "one", ([], ["one"]), "two", ([], []), "one"])
                self.assertEqual(client.request("get_state")["data"]["pendingMessageCount"], 0)

    def test_builtin_model_catalog_uses_offline_provider_definitions(self):
        with ExitStack() as stack:
            providers = {"openai", "groq", "anthropic", "deepseek", "gemini"}
            keys = {p.upper() + "_API_KEY": "offline-test-only" for p in providers}
            pi, corps = self.clients(stack, extra_env=keys)
            expected = {}
            for item in pi.request("get_available_models")["data"]["models"]:
                if item["provider"] == "google":
                    item["provider"] = "gemini"
                if item["provider"] not in providers:
                    continue
                if item["provider"] == "openai":
                    self.assertEqual(item["api"], "openai-responses")
                    item["api"] = "openai-completions"
                    item.pop("compat", None)  # Pi's Responses API options do not describe the corps transport.
                elif item["provider"] == "deepseek":
                    item["baseUrl"] = "https://api.deepseek.com/v1"
                expected[item["provider"], item["id"]] = item
            actual = {(m["provider"], m["id"]): m for m in corps.request("get_available_models")["data"]["models"]}
            self.assertEqual(len(expected), 91)
            self.assertEqual(actual, expected)

    def test_state_is_readable_during_manual_compaction(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            rows = branch_fixture(root)
            for i in range(6):
                rows.append({**rows[-1], "id": f"turn{i}", "parentId": rows[-1]["id"],
                             "message": {**rows[-1]["message"], "content": "previous work " * 250}})
            waiting, release = threading.Event(), threading.Event()
            def pause_request(_body):
                waiting.set()
                release.wait(10)
            url, _, _ = stack.enter_context(fixture_endpoint(inspect_request=pause_request))
            clients = self.clients(stack, url, records=rows, root=root, settings={"compaction": {"keepRecentTokens": 32}},
                                   extra_env={"CORPS_CONTEXT_KEEP": "32"})
            for client in clients:
                waiting.clear()
                release.clear()
                before = client.request("get_state")["data"]["messageCount"]
                client.send("compact")
                try:
                    self.assertTrue(waiting.wait(10))
                    events = []
                    state = client.request("get_state", on_event=events.append)["data"]
                    self.assertEqual([e for e in events if e["type"].startswith("compaction_")],
                                     [{"type": "compaction_start", "reason": "manual"}])
                    self.assertTrue(state["isCompacting"])
                    self.assertFalse(state["isStreaming"])
                    self.assertEqual(state["messageCount"], before)
                    if client is clients[1]:
                        self.assertFalse(client.request("new_session")["success"])
                        self.assertEqual(client.request("get_state")["data"]["sessionId"], state["sessionId"])
                finally:
                    release.set()
                while True:
                    event = client.next()
                    events.append(event)
                    if event.get("command") == "compact":
                        self.assertTrue(event["success"], event)
                        break
                end, = [e for e in events if e["type"] == "compaction_end"]
                self.assertEqual((end["reason"], end["aborted"], end["willRetry"]), ("manual", False, False))
                result = end["result"]
                self.assertTrue(result["summary"])
                self.assertIn(result["firstKeptEntryId"], [r["id"] for r in rows])
                self.assertGreater(result["tokensBefore"], result["estimatedTokensAfter"])
                self.assertEqual({k: event["data"][k] for k in result}, result)
                after = client.request("get_state")["data"]
                self.assertFalse(after["isCompacting"])
                self.assertLess(after["messageCount"], before)
                self.assertEqual(after["messageCount"], len(client.request("get_messages")["data"]["messages"]))
                failed = []
                self.assertFalse(client.request("compact", on_event=failed.append)["success"])
                self.assertEqual([e for e in failed if e["type"].startswith("compaction_")], [
                    {"type": "compaction_start", "reason": "manual"},
                    {"type": "compaction_end", "reason": "manual", "aborted": False, "willRetry": False,
                     "errorMessage": "Compaction failed: Already compacted"}])

    def test_automatic_compaction_is_visible_during_a_python_turn(self):
        with ExitStack() as stack:
            waiting, release = threading.Event(), threading.Event()
            def pause_summary(body):
                if "Summarize these conversation records" in body["messages"][0]["content"]:
                    waiting.set()
                    release.wait(10)
            url, _, _ = stack.enter_context(fixture_endpoint(inspect_request=pause_summary))
            _, client = self.clients(stack, url, extra_env={"CORPS_CONTEXT_WINDOW": "1024", "CORPS_CONTEXT_RESERVE": "128",
                                                            "CORPS_CONTEXT_KEEP": "16"})
            client.send("prompt", message="evaluate " * 1100)
            try:
                self.assertTrue(waiting.wait(10))
                events = []
                state = client.request("get_state", on_event=events.append)["data"]
                self.assertTrue(state["isStreaming"] and state["isCompacting"])
            finally:
                release.set()
            events.extend(client.until_settled())
            notices = [e for e in events if e["type"].startswith("compaction_")]
            self.assertEqual([e["type"] for e in notices], ["compaction_start", "compaction_end"])
            self.assertEqual([e["reason"] for e in notices], ["threshold", "threshold"])
            self.assertFalse(notices[1]["aborted"] or notices[1]["willRetry"])
            self.assertIn("result", notices[1])
            self.assertFalse(client.request("get_state")["data"]["isCompacting"])

    def test_abort_manual_compaction_leaves_the_branch_available(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            rows = branch_fixture(root)
            for i in range(4):
                rows.append({**rows[-1], "id": f"turn{i}", "parentId": rows[-1]["id"],
                             "message": {**rows[-1]["message"], "content": "prior work " * 200}})
            waiting, release = threading.Event(), threading.Event()
            def pause(_):
                waiting.set()
                release.wait(10)
            url, _, _ = stack.enter_context(fixture_endpoint(inspect_request=pause))
            for client in self.clients(stack, url, root=root, records=rows, settings={"compaction": {"keepRecentTokens": 32}},
                                       extra_env={"CORPS_CONTEXT_KEEP": "32"}):
                waiting.clear()
                release.clear()
                before = client.request("get_messages")["data"]
                client.send("compact")
                events = []
                try:
                    self.assertTrue(waiting.wait(10))
                    client.send("abort")
                    client.request("get_state", on_event=events.append)
                finally:
                    release.set()
                while not {"abort", "compact"}.issubset({e.get("command") for e in events}):
                    events.append(client.next())
                self.assertEqual([e for e in events if e["type"].startswith("compaction_")], [
                    {"type": "compaction_start", "reason": "manual"},
                    {"type": "compaction_end", "reason": "manual", "aborted": True, "willRetry": False}])
                self.assertFalse(next(e for e in events if e.get("command") == "compact")["success"])
                self.assertFalse(client.request("get_state")["data"]["isCompacting"])
                self.assertEqual(client.request("get_messages")["data"], before)
                self.assertTrue(client.request("compact")["success"])

    def test_automatic_compaction_events_for_threshold_and_recovery(self):
        for scenario in ("threshold", "length", "context_error"):
            reason = "threshold" if scenario == "threshold" else "overflow"
            with self.subTest(scenario=scenario), ExitStack() as stack:
                first_reply = True
                def fail_once(body):
                    nonlocal first_reply
                    if first_reply and scenario == "context_error":
                        first_reply = False
                        return 400

                def finish(body):
                    nonlocal first_reply
                    if first_reply and scenario == "length":
                        first_reply = False
                        return "length"
                    return "stop"
                url, _, _ = stack.enter_context(fixture_endpoint(inspect_request=fail_once, finish=finish, usage={
                    "prompt_tokens": 19000, "completion_tokens": 2, "total_tokens": 19002}))
                spec = {"keepRecentTokens": 32, "reserveTokens": 16000 if reason == "threshold" else 256}
                env = {"CORPS_CONTEXT_KEEP": "32", "CORPS_CONTEXT_RESERVE": str(spec["reserveTokens"])}
                for client in self.clients(stack, url, settings={"compaction": spec}, extra_env=env):
                    first_reply = True
                    client.send("prompt", message="evaluate " * 40)
                    events = client.until_settled()
                    notices = [e for e in events if e["type"].startswith("compaction_")]
                    self.assertEqual([(e["type"], e["reason"]) for e in notices],
                                     [("compaction_start", reason), ("compaction_end", reason)])
                    self.assertEqual(notices[1]["willRetry"], reason == "overflow")
                    self.assertFalse(notices[1]["aborted"])
                    self.assertIn("firstKeptEntryId", notices[1]["result"])
                    lifecycle = [e["type"] for e in events if e["type"] in ("agent_start", "turn_start", "turn_end", "agent_end",
                                                                            "compaction_start", "compaction_end", "agent_settled")]
                    turn = ["agent_start", "turn_start", "turn_end", "agent_end"]
                    self.assertEqual(lifecycle, turn + ["compaction_start", "compaction_end"] +
                                     (turn if reason == "overflow" else []) + ["agent_settled"])
                    if reason == "overflow":
                        first_stop = "length" if scenario == "length" else "error"
                        self.assertEqual([e["message"]["stopReason"] for e in events if e["type"] == "turn_end"], [first_stop, "stop"])

    def test_reopen_images_receipts_and_branches_in_real_clients(self):
        import base64
        from io import BytesIO
        from PIL import Image
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            seen = []
            url, _, _ = stack.enter_context(fixture_endpoint(inspect_request=seen.append))
            rows = branch_fixture(root)
            photos = []
            for color in ("red", "blue"):
                png = BytesIO()
                Image.new("RGB", (1, 1), color).save(png, format="PNG")
                photos.append({"type": "image", "mimeType": "image/png", "data": base64.b64encode(png.getvalue()).decode()})
            caption = [{"type": "text", "text": "before"}, photos[0], {"type": "text", "text": "after"}]
            rows[2]["message"]["content"] = caption
            rows[4]["message"].update(stopReason="toolUse", content=[{"type": "toolCall", "name": "read",
                "id": "r1", "arguments": {"path": "local-secret"}}])
            rows[-1]["parentId"] = "private"
            rows[5:5] = [
                {**rows[4], "id": "result", "parentId": "reply", "message": {"role": "toolResult", "toolName": "read",
                 "toolCallId": "r1", "isError": True, "timestamp": 12, "content": [{"type": "text", "text": "missing"}, photos[1]]}},
                {**rows[4], "id": "private", "parentId": "result", "message": {"role": "bashExecution", "command": "echo hidden-33",
                 "output": "hidden-33", "cancelled": False, "exitCode": 0, "truncated": False, "excludeFromContext": True, "timestamp": 13}},
            ]
            clients = self.clients(stack, url, root=root, records=rows)
            target = root / "exchange.jsonl"
            self.assertNotIn("local-secret", target.read_text())
            restored = import_pi_session(target, "roundtrip")
            self.assertEqual(restored.head, "right")
            self.assertEqual(restored.entries["left"].parent, "one")
            self.assertEqual(restored.entries["result"].images[0]["data"], photos[1]["data"])
            for client in clients:
                entries = client.request("get_entries")["data"]["entries"]
                messages = {r["id"]: r["message"] for r in entries if r["type"] == "message"}
                self.assertEqual(messages["one"]["content"], caption)
                self.assertEqual(messages["reply"]["content"][0], {"type": "toolCall", "name": "read", "id": "r1", "arguments": {}})
                self.assertEqual(messages["result"], rows[5]["message"])
                self.assertEqual(messages["private"], rows[6]["message"])
                self.assertEqual(messages["left"]["content"], "left branch")
                client.send("prompt", message="resume the selected branch")
                client.until_settled()
                history = seen[-1]["messages"]
                self.assertNotIn("hidden-33", str(history))
                self.assertNotIn("left branch", str(history))
                self.assertIn("right branch", str(history))
                self.assertTrue(any(m.get("tool_call_id") == "r1" and "missing" in str(m["content"]) for m in history))
                multimodal = [m["content"] for m in history if isinstance(m.get("content"), list)
                              and any(p.get("type") == "image_url" for p in m["content"])]
                self.assertEqual([p["type"] for p in multimodal[0]], ["text", "image_url", "text"])
                self.assertEqual([p["image_url"]["url"] for parts in multimodal for p in parts if p["type"] == "image_url"],
                                 ["data:image/png;base64," + image["data"] for image in photos])

    def test_bash_workdir_status_context_and_child_cancellation(self):
        import shlex
        import socket
        import time

        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            seen = []
            url, _, _ = stack.enter_context(fixture_endpoint(inspect_request=seen.append))
            (root / "check.py").write_text("import os,sys\nprint(os.path.realpath('.'))\nsys.exit(int(sys.argv[1]))\n")
            (root / "child.py").write_text("import os,socket,time\ns=socket.socket()\ns.bind(('127.0.0.1',0))\n"
                "s.listen()\nprint('READY',s.getsockname()[1],os.getpid(),flush=True)\ntime.sleep(30)\n")
            (root / "parent.py").write_text("import subprocess,sys\nsubprocess.run([sys.executable,'child.py'],check=True)\n")
            python = shlex.quote(Path(sys.executable).as_posix())
            for client in self.clients(stack, url, root=root):
                for code in (0, 7):
                    result = client.request("bash", command=f"{python} check.py {code}")
                    self.assertTrue(result["success"], result)
                    self.assertEqual(result["data"]["exitCode"], code)
                    self.assertEqual(Path(result["data"]["output"].strip()).resolve(), root.resolve())
                for private, tag in ((True, "private-77"), (False, "public-22")):
                    self.assertTrue(client.request("bash", command="echo " + tag, excludeFromContext=private)["success"])
                client.send("prompt", message="check the command history")
                client.until_settled()
                self.assertIn("public-22", json.dumps(seen[-1]["messages"]))
                self.assertNotIn("private-77", json.dumps(seen[-1]["messages"]))
                client.send("bash", command=f"{python} parent.py")
                output = ""
                while "\n" not in output:
                    event = client.next()
                    if event["type"] == "bash_execution_update":
                        self.assertEqual(event["id"], "bash")
                        output += event["delta"]
                    else:
                        self.assertNotEqual(event.get("command"), "bash", event)
                port, pid = map(int, output.split("READY ")[1].split())
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    pass
                if os.name == "nt":
                    import _winapi
                    child = _winapi.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
                    stack.callback(_winapi.CloseHandle, child)
                client.send("abort_bash")
                replies = {}
                while set(replies) != {"bash", "abort_bash"}:
                    event = client.next()
                    if event["type"] == "response":
                        replies[event["command"]] = event
                self.assertTrue(replies["abort_bash"]["success"])
                self.assertTrue(replies["bash"]["data"]["cancelled"])
                self.assertIsNone(replies["bash"]["data"].get("exitCode"))
                if os.name == "nt":
                    self.assertEqual(_winapi.WaitForSingleObject(child, 3000), 0, "grandchild is still running")
                else:
                    deadline = time.monotonic() + 3
                    while True:
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=1):
                                pass
                        except ConnectionRefusedError:
                            break
                        self.assertLess(time.monotonic(), deadline, "child process still owns its listening socket")
                        time.sleep(0.05)
                self.assertEqual(client.request("bash", command="echo resumed")["data"]["output"], "resumed\n")
                command = "for ((i=0;i<2500;i++)); do echo line-$i; done"
                limited = client.request("bash", command=command, excludeFromContext=True)["data"]
                self.assertTrue(limited["truncated"])
                self.assertEqual(limited["output"].splitlines(), [f"line-{i}" for i in range(500, 2500)])
                log = Path(limited["fullOutputPath"]).resolve()
                self.assertTrue(log.is_relative_to(root.resolve()))
                deadline = time.monotonic() + 3
                while (not log.is_file() or log.stat().st_size < len("line-0\n") * 2500) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(log.read_text().splitlines(), [f"line-{i}" for i in range(2500)])

    def test_images_reach_model_for_prompt_steer_and_follow_up_and_clear_discards_them(self):
        import base64
        from io import BytesIO
        from PIL import Image

        def picture(color):
            stream = BytesIO()
            Image.new("RGB", (1, 1), color).save(stream, format="PNG")
            return {"type": "image", "mimeType": "image/png", "data": base64.b64encode(stream.getvalue()).decode()}

        pictures = {k: picture(color) for k, color in (("pause fixture initial", "red"), ("adjust", "blue"),
                    ("afterwards", "green"), ("discard", "yellow"))}
        with ExitStack() as stack:
            seen = []
            url, paused, release = stack.enter_context(fixture_endpoint(inspect_request=seen.append))
            for client in self.clients(stack, url):
                seen.clear()
                paused.clear()
                release.clear()
                self.assertTrue(client.request("prompt", message="pause fixture initial", images=[pictures["pause fixture initial"]])["success"])
                self.assertTrue(paused.wait(timeout=5))
                for cmd in ("steer", "follow_up"):
                    self.assertTrue(client.request(cmd, message="discard", images=[pictures["discard"]])["success"])
                cleared = client.request("clear_queue")["data"]
                self.assertEqual((cleared["steering"], cleared["followUp"]), (["discard"], ["discard"]))
                for cmd, title in (("steer", "adjust"), ("follow_up", "afterwards")):
                    self.assertTrue(client.request(cmd, message=title, images=[pictures[title]])["success"])
                release.set()
                client.until_settled()
                delivered = []
                for request in seen:
                    last = [m for m in request["messages"] if m["role"] == "user"][-1]["content"]
                    title = next(p["text"] for p in last if p["type"] == "text")
                    urls = [p["image_url"]["url"] for p in last if p["type"] == "image_url"]
                    self.assertEqual(urls, ["data:image/png;base64," + pictures[title]["data"]])
                    self.assertNotIn(pictures["discard"]["data"], json.dumps(request))
                    delivered.append(title)
                self.assertEqual(delivered, ["pause fixture initial", "adjust", "afterwards"])

    def test_session_title_and_model_controls_match_upstream(self):
        with ExitStack() as stack:
            bodies = []
            url, _, _ = stack.enter_context(fixture_endpoint(inspect_request=bodies.append))
            specs = [{"id": "fixture-thinker", "reasoning": True, "thinkingLevelMap": {"minimal": None}}]
            for client in self.clients(stack, url, extra_models=specs):
                def setting(kind, expected, **fields):
                    events = []
                    response = client.request(kind, on_event=events.append, **fields)
                    self.assertEqual([e for e in events if e["type"] in ("session_info_changed", "thinking_level_changed")], expected)
                    return response

                before = client.request("get_state")["data"]
                title = [{"type": "session_info_changed", "name": "Bug triage"}]
                self.assertTrue(setting("set_session_name", title, name="  Bug triage  ")["success"])
                self.assertTrue(setting("set_session_name", title, name="Bug triage")["success"])
                self.assertFalse(setting("set_session_name", [], name="  ")["success"])
                state = client.request("get_state")["data"]
                self.assertEqual((state["sessionId"], state["sessionFile"], state["sessionName"]),
                                 (before["sessionId"], before["sessionFile"], "Bug triage"))
                self.assertIsNone(client.request("cycle_thinking_level").get("data"))
                next_model = client.request("cycle_model")["data"]
                self.assertEqual(next_model["model"]["id"], "fixture-thinker")
                self.assertFalse(next_model["isScoped"])
                self.assertTrue(client.request("set_thinking_level", level="off")["success"])
                self.assertEqual(client.request("get_available_thinking_levels")["data"]["levels"], ["off", "low", "medium", "high"])
                self.assertEqual(setting("cycle_thinking_level", [{"type": "thinking_level_changed", "level": "low"}])["data"]["level"], "low")
                self.assertTrue(setting("set_thinking_level", [], level="low")["success"])
                client.send("prompt", message="check switched model")
                client.until_settled()
                self.assertEqual(bodies[-1]["model"], "fixture-thinker")
                self.assertEqual(bodies[-1]["reasoning_effort"], "low")
                self.assertEqual(setting("cycle_model", [{"type": "thinking_level_changed", "level": "off"}])["data"]["model"]["id"], "fixture")
                self.assertTrue(client.request("new_session")["success"])
                self.assertTrue(client.request("switch_session", sessionPath=before["sessionFile"])["success"])
                reopened = client.request("get_state")["data"]
                self.assertEqual(reopened["sessionName"], "Bug triage")

    def test_retry_after_tools_success_cancel_or_disabled(self):
        for mode in ("recover", "cancel", "disabled"):
            with self.subTest(mode=mode), ExitStack() as stack:
                root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                path = root / "available.txt"
                path.write_text("offline read succeeded", encoding="utf-8")
                requests = []

                def fail_first_after_tools(body):
                    if body["messages"][-1]["role"] == "tool":
                        requests.append(body["messages"])
                        if len(requests) == 1:
                            return 503

                url, _, _ = stack.enter_context(fixture_endpoint([path, root / "missing.txt"], fail_first_after_tools))
                settings = {"retry": {"maxRetries": 2, "baseDelayMs": 1000, "provider": {"maxRetries": 0}}}
                for client in self.clients(stack, url, reads=True, settings=settings):
                    requests.clear()
                    self.assertTrue(client.request("set_auto_retry", enabled=mode != "disabled")["success"])
                    client.send("prompt", message="Read both files and summarize.")

                    def cancel(event):
                        if mode == "cancel" and event["type"] == "auto_retry_start":
                            client.send("abort_retry")

                    events = client.until_settled(cancel)
                    retries = [e for e in events if e["type"] in ("auto_retry_start", "auto_retry_end")]
                    starts = [e["toolCallId"] for e in events if e["type"] == "tool_execution_start"]
                    self.assertEqual(starts, ["read_0", "read_1"])
                    self.assertEqual(len(requests), 2 if mode == "recover" else 1)
                    if mode == "disabled":
                        self.assertEqual(retries, [])
                    else:
                        self.assertEqual([e["type"] for e in retries], ["auto_retry_start", "auto_retry_end"])
                        self.assertEqual(retries[0]["attempt"], 1)
                        self.assertEqual(retries[-1]["success"], mode == "recover")
                        lifecycle = [(e["type"], e.get("willRetry")) for e in events
                                     if e["type"] in ("agent_start", "agent_end", "auto_retry_start", "auto_retry_end", "agent_settled")]
                        expected = [("agent_start", None), ("agent_end", True), ("auto_retry_start", None)]
                        if mode == "recover":
                            expected += [("agent_start", None), ("auto_retry_end", None), ("agent_end", False)]
                        else:
                            expected.append(("auto_retry_end", None))
                        self.assertEqual(lifecycle, [*expected, ("agent_settled", None)])
                    if mode == "recover":
                        self.assertEqual(requests[0], requests[1])
                        self.assertEqual(client.request("get_last_assistant_text")["data"]["text"], "hello")

    def test_tool_batch_events_and_receipts_match_both_clients(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            paths = (root / "available.txt", root / "missing.txt")
            paths[0].write_text("offline read succeeded", encoding="utf-8")
            url, _, _ = stack.enter_context(fixture_endpoint(paths))
            for kind, client in zip(("pi", "corps"), self.clients(stack, url, reads=True, root=root)):
                client.send("prompt", message="Read the two fixture files.")
                events = []
                while not events or events[-1]["type"] != "agent_settled":
                    try:
                        events.append(client.next())
                    except queue.Empty:
                        self.fail(f"{kind} timed out after {[(e['type'], e.get('toolCallId')) for e in events]}")
                turns = [e for e in events if e["type"] == "turn_end"]
                self.assertEqual(len(turns), 2, events)
                batch, final = turns
                self.assertEqual(batch["message"]["stopReason"], "toolUse")
                calls = [p for p in batch["message"]["content"] if p["type"] == "toolCall"]
                self.assertEqual([c["id"] for c in calls], ["read_0", "read_1"])
                updates = [e["assistantMessageEvent"] for e in events if e["type"] == "message_update"]
                tool_updates = [u for u in updates if u["type"].startswith("toolcall_")]
                self.assertEqual([(u["type"], u["contentIndex"]) for u in tool_updates], [
                    ("toolcall_start", 0), ("toolcall_delta", 0), ("toolcall_start", 1), ("toolcall_delta", 1),
                    ("toolcall_end", 0), ("toolcall_end", 1)])
                for update in tool_updates:
                    call = calls[update["contentIndex"]]
                    self.assertNotIn("partial", update)
                    if update["type"] == "toolcall_start":
                        self.assertEqual((update["id"], update["toolName"]), (call["id"], call["name"]))
                    elif update["type"] == "toolcall_delta":
                        self.assertEqual(json.loads(update["delta"]), call["arguments"])
                last_execution = max(i for i, e in enumerate(events) if e["type"] == "tool_execution_end")
                first_receipt = next(i for i, e in enumerate(events) if e["type"] == "message_start" and e["message"]["role"] == "toolResult")
                self.assertLess(last_execution, first_receipt)
                self.assertEqual([u["toolCall"] for u in updates if u["type"] == "toolcall_end"], calls)
                self.assertEqual(final["message"]["stopReason"], "stop")
                self.assertEqual(final["message"]["content"][0]["text"], "hello")
                self.assertEqual(final["toolResults"], [])
                self.assertEqual([r["isError"] for r in batch["toolResults"]], [False, True], batch)
                self.assertIn("offline read succeeded", batch["toolResults"][0]["content"][0]["text"])
                self.assertIn("missing.txt", batch["toolResults"][1]["content"][0]["text"])
                # Pi can also announce its tool list when reopening the imported session.
                messages = [e["message"] for e in events if e["type"] == "message_end" and e["message"]["role"] != "system"]
                self.assertEqual([m["role"] for m in messages], ["user", "assistant", "toolResult", "toolResult", "assistant"])
                self.assertEqual(batch["toolResults"], messages[2:4])
                ended = next(e for e in events if e["type"] == "agent_end")["messages"]
                self.assertEqual([m for m in ended if m["role"] != "system"], messages)
                for call, receipt, path in zip(calls, batch["toolResults"], paths):
                    call_id = call["id"]
                    self.assertEqual(call["arguments"]["path"], str(path))
                    self.assertEqual((receipt["toolCallId"], receipt["toolName"]), (call_id, call["name"]))
                    order = [e["type"] for e in events if e.get("toolCallId") == call_id or
                             e["type"] in ("message_start", "message_end") and e["message"].get("toolCallId") == call_id]
                    self.assertEqual([k for k in order if k != "tool_execution_update"],
                                     ["tool_execution_start", "tool_execution_end", "message_start", "message_end"])
                if kind == "corps":
                    stats = client.request("get_session_stats")["data"]
                    # The imported assistant reported 3 tokens, and each fixture call reported 6.
                    self.assertEqual(stats["tokens"]["total"], 15)
                    self.assertEqual(stats["usageReports"]["total"], 3)
                    self.assertEqual(stats["usageReports"]["cost"], 1)
                    saved = client.request("get_messages")["data"]["messages"]
                    self.assertEqual([(m["toolCallId"], m["toolName"], m["isError"]) for m in saved if m["role"] == "toolResult"],
                                     [("read_0", "read-file", False), ("read_1", "read-file", True)])
                    local = SessionManager(root / "sessions").load_session("fixture")
                    target = root / "completed.jsonl"
                    export_pi_session(local, target)
                    reopened = import_pi_session(target, "completed")
                    self.assertEqual(reopened.usage_stats(), local.usage_stats())
                    self.assertEqual([(r.tool_call_id, r.pi_fields["toolName"], r.pi_fields["isError"])
                                      for r in reopened.messages if r.role == "tool"],
                                     [("read_0", "read-file", False), ("read_1", "read-file", True)])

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

    def test_abort_after_both_tool_receipts_retains_completed_turn(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            present = root / "one.txt"
            present.write_text("offline read succeeded", encoding="utf-8")
            url, paused, release = stack.enter_context(fixture_endpoint([present, root / "missing.txt"]))
            for client in self.clients(stack, url, reads=True):
                paused.clear()
                release.clear()
                client.send("prompt", message="Read both, then pause fixture")
                turns, starts = [], []
                while True:
                    event = client.next()
                    if event["type"] == "tool_execution_start":
                        starts.append(event["toolCallId"])
                    elif event["type"] == "turn_end":
                        turns.append(event)
                    elif event["type"] == "message_update" and event["assistantMessageEvent"]["type"] == "text_delta":
                        self.assertTrue(paused.wait(timeout=3))
                        client.send("abort")
                        client.send("get_state")
                    elif event["type"] == "response" and event["command"] == "get_state":
                        release.set()
                    elif event["type"] == "agent_settled":
                        break
                self.assertEqual(starts, ["read_0", "read_1"])
                self.assertEqual([e["message"]["stopReason"] for e in turns], ["toolUse", "aborted"])
                self.assertEqual([r["toolCallId"] for r in turns[0]["toolResults"]], starts)
                self.assertEqual(turns[1]["toolResults"], [])

    def test_thinking_and_text_blocks_report_provider_usage_and_cost(self):
        with ExitStack() as stack:
            fragments = [{"role": "assistant", "reasoning_content": "plan "}, {"reasoning_content": "B"},
                         {"content": "hel"}, {"content": "lo"}]
            usage = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14,
                     "prompt_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
                     "completion_tokens_details": {"reasoning_tokens": 2}}
            url, _, _ = stack.enter_context(fixture_endpoint(deltas=fragments, usage=usage))
            rates = {"input": 1, "output": 2, "cacheRead": 0.5, "cacheWrite": 3}
            model = {"id": "thinker", "reasoning": True, "cost": {**rates, "tiers": [{**rates, "inputTokensAbove": 9, "output": 4}]}}
            observed = []
            for client in self.clients(stack, url, extra_models=[model]):
                self.assertTrue(client.request("set_model", provider="fixture-provider", modelId="thinker")["success"])
                client.send("prompt", message="Explain the fixture")
                events = client.until_settled()
                updates = []
                for event in events:
                    if event["type"] == "message_update":
                        self.assertEqual(set(event), {"type", "usage", "assistantMessageEvent"})
                        updates.append(event["assistantMessageEvent"])
                final = next(e["message"] for e in events if e["type"] == "turn_end")
                self.assertIsInstance(final.pop("timestamp"), int)
                observed.append((updates, final))
            self.assertEqual(observed[0], observed[1])
            updates, final = observed[0]
            self.assertEqual([(u["type"], u["contentIndex"]) for u in updates], [
                ("thinking_start", 0), ("thinking_delta", 0), ("thinking_delta", 0),
                ("text_start", 1), ("text_delta", 1), ("text_delta", 1), ("thinking_end", 0), ("text_end", 1)])
            self.assertEqual([u["content"] for u in updates[-2:]], ["plan B", "hello"])
            self.assertEqual((final["responseId"], final["responseModel"], final["rawStopReason"]), ("offline", "fixture", "stop"))
            self.assertEqual([final["usage"][k] for k in ("input", "output", "cacheRead", "cacheWrite", "reasoning", "totalTokens")],
                             [5, 4, 3, 2, 2, 14])
            self.assertAlmostEqual(final["usage"]["cost"]["total"], 28.5 / 1_000_000)

    def test_length_stop_keeps_received_text(self):
        with ExitStack() as stack:
            url, _, _ = stack.enter_context(fixture_endpoint(finish="length"))
            for client in self.clients(stack, url, settings={"compaction": {"enabled": False}}):
                client.send("prompt", message="Short fixture")
                events = client.until_settled()
                ended = [e["message"] for e in events if e["type"] == "turn_end"]
                self.assertEqual(len(ended), 1)
                self.assertEqual((ended[0]["stopReason"], ended[0]["rawStopReason"]), ("length", "length"))
                self.assertEqual(ended[0]["content"], [{"type": "text", "text": "hello"}])
                self.assertEqual(client.request("get_last_assistant_text")["data"]["text"], "hello")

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
                            self.assertEqual(set(record), {"type", "usage", "assistantMessageEvent"})
                            update = record["assistantMessageEvent"]
                            self.assertNotIn("partial", update)
                            self.assertEqual(update["contentIndex"], 0)
                            lifecycle.append(update["type"])
                            if update["type"] == "text_end":
                                self.assertEqual(update["content"], "hello")
                            if update["type"] == "text_delta":
                                self.assertEqual(update["delta"], "hello")
                                if abort:
                                    self.assertTrue(paused.wait(timeout=3))
                                    client.send("abort")
                                    # Wait until the server has processed abort before finishing the fixture stream.
                                    client.send("get_state")
                        elif kind in ("message_start", "message_end"):
                            role = record["message"]["role"]
                            if role in ("user", "assistant"):
                                lifecycle.append((kind, role))
                                if kind == "message_end" and role == "assistant":
                                    message = record["message"]
                                    self.assertEqual(message["stopReason"], "aborted" if abort else "stop")
                                    self.assertEqual(message["content"], [{"type": "text", "text": "hello"}])
                                    self.assertEqual(message["responseId"], "offline")
                                    if abort:
                                        self.assertEqual(message["errorMessage"], "Request was aborted")
                                    else:
                                        self.assertEqual(message["usage"]["totalTokens"], 6)
                        elif kind in ("agent_start", "turn_start", "turn_end", "agent_end", "agent_settled"):
                            lifecycle.append(kind)
                            settled = kind == "agent_settled"
                            if settled:
                                self.assertEqual(record, {"type": "agent_settled"})
                        if kind == "response" and record["command"] == "get_state":
                            release.set()
                    self.assertEqual(lifecycle, ["agent_start", "turn_start", ("message_start", "user"),
                                     ("message_end", "user"), ("message_start", "assistant"), "text_start", "text_delta", "text_end",
                                     ("message_end", "assistant"), "turn_end", "agent_end", "agent_settled"])
                    self.assertEqual(client.request("get_last_assistant_text")["data"]["text"], "hello")
