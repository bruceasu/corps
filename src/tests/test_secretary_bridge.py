"""Offline coverage of the real Corps catalog, DPEF, workflow and admission boundaries."""
import asyncio
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from secretary_host.bridge import HostedAgent
from secretary_host.actions import candidates, handle
from secretary_host.constraints import request_checks
from skills import builtin_skills_dir
from tools import builtin_tools_dir, execute_tool_dispatch


class ReportCheckTest(unittest.TestCase):
    def test_leap_day_and_cutoff_are_computed_from_explicit_request(self):
        checks = request_checks(
            "請先列工作步驟。截止東京時間 2028 年 3 月 1 日上午 8 時。過去 24 小時，限 400 字。\n"
            "## Paper\n2028-02-28 22:59 UTC\n## Trial\n2028-02-28 23:00 UTC\n"
            "## Report\n2028-02-29T22:59:50Z\n## Next\n2028-03-01 08:00 JST")
        self.assertTrue(checks["planFirst"])
        self.assertEqual(checks["maxCharacters"], 400)
        window = checks["timeWindow"]
        self.assertEqual(window["startInclusive"], "2028-02-29T08:00+09:00")
        self.assertEqual(window["endExclusive"], "2028-03-01T08:00+09:00")
        self.assertEqual([stamp["position"] for stamp in window["timestamps"]],
                         ["before", "inside", "inside", "at_or_after_end"])

    def test_other_windows_and_ambiguous_requests(self):
        text = "截止香港時間 2027 年 1 月 1 日下午 12 時，之前 48 小時。\n## 訪問\n限 20 字。2026-12-30 05:00 UTC"
        checks = request_checks(text)
        self.assertNotIn("maxCharacters", checks)
        self.assertEqual(checks["timeWindow"]["startInclusive"], "2026-12-30T12:00+08:00")
        self.assertEqual(checks["timeWindow"]["timestamps"][0]["position"], "inside")
        for bad in ("本地", "紐約", "東京或香港", "UTC+2"):
            self.assertNotIn("timeWindow", request_checks(text.replace("香港", bad)))
        self.assertNotIn("timeWindow", request_checks(text.replace("1 月 1 日", "2 月 30 日")))
        self.assertEqual(request_checks("Review this file.\n## Text\n" + text), {})

    def test_latest_cutoff_uses_the_saved_start_time_and_explicit_zone(self):
        goal = "請先列出工作步驟。以最近一次已到嘅東京時間上午 9 點為截稿，核對之前 24 小時。正文 600 字內。"
        created = int(datetime.fromisoformat("2030-01-01T00:00:00+00:00").timestamp() * 1000)
        context = {"goal": goal, "requestedSkill": "example", "startedAtMs": created - 1}
        first = HostedAgent(context).checks
        self.assertEqual(first["maxCharacters"], 600)
        self.assertEqual(first["timeWindow"]["endExclusive"], "2029-12-31T09:00+09:00")
        self.assertEqual(HostedAgent({**context, "hasSteps": True}).checks, first)
        next_window = HostedAgent({**context, "startedAtMs": created}).checks["timeWindow"]
        self.assertEqual(next_window["startInclusive"], first["timeWindow"]["endExclusive"])
        self.assertEqual(next_window["endExclusive"], "2030-01-01T09:00+09:00")
        self.assertNotIn("timeWindow", request_checks(goal))
        self.assertNotIn("timeWindow", request_checks(goal.replace("東京", "當地"), created))
        self.assertNotIn("timeWindow", request_checks(goal.replace("最近一次已到嘅", "下次"), created))
        self.assertNotIn("maxCharacters", request_checks("不限 500 字。"))
        self.assertEqual(request_checks("最多 150 字內。")["maxCharacters"], 150)


class SecretaryBridgeTest(unittest.TestCase):
    def test_daily_search_defaults_to_duckduckgo_and_unwraps_result_links(self):
        fixture = ('<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F" class=\'result-link\'>'
                   'Python <b>docs</b></a><a class="result__a" href="javascript:alert(1)">invalid</a>')
        url = "https://lite.duckduckgo.com/lite/?q=fixture"
        with patch("_runtime.content_io.fetch_public_document", return_value=(url, fixture)) as fetch:
            result = handle(self.agent, {"op": "read-content", "kind": "search", "query": "fixture"})
        fetch.assert_called_once_with(url)
        self.assertEqual(result["output"], {"url": url, "text": "Python docs | https://docs.python.org/",
                                            "links": ["https://docs.python.org/"]})

    def test_default_search_reports_provider_rejection_without_switching(self):
        from _runtime.content_io import PublicPageStatus

        with patch("_runtime.content_io.fetch_public_document", side_effect=PublicPageStatus(202)) as fetch:
            result = handle(self.agent, {"op": "read-content", "kind": "search", "query": "fixture"})
        self.assertIn("DuckDuckGo", result["rejected"])
        self.assertIn("HTTP 202", result["rejected"])
        self.assertEqual(fetch.call_count, 1)

    def test_native_search_keeps_its_workflow_entry_and_returns_structured_sources(self):
        from secretary_host.actions import catalog

        self.assertEqual(catalog(self.agent, "search-engine"), [])
        target = {"kind": "tool", "name": "search-engine", "arguments": {"query": "fixture", "engine": "reddit"}}
        step = self.preview(target)["step"]
        self.execute.return_value = {"ok": True, "output": "Results", "data": {
            "url": "https://old.reddit.com/search?q=fixture",
            "results": ["1. Public result | /r/example/post", "2. Other | javascript:alert(1)"]}}
        response = handle(self.agent, {"op": "execute", "target": target, "trail": [], "approved": step})
        self.assertEqual(response["output"], "Results")
        self.assertEqual(response["search"], {"url": "https://old.reddit.com/search?q=fixture",
                                               "text": "Results", "links": ["https://old.reddit.com/r/example/post"]})

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "CORPS_CONFIG_DIR": str(self.home), "CORPS_TOOLS_DIR": str(self.home / "tools"),
            "CORPS_SKILLS_DIR": str(self.home / "skills"), "CORPS_KNOWLEDGE_DIR": str(self.home / "memory")}))
        for key in list(os.environ):
            if key.startswith("MCP_SERVER_"):
                del os.environ[key]
        self.execute = self.enterContext(patch("secretary_host.actions.execute_tool_dispatch", return_value={"ok": True, "output": "fixture"}))
        self.agent = HostedAgent({"goal": "project budget", "memories": [{"id": "m1", "text": "project budget is 10"}]})

    def preview(self, target, trail=()):
        reply = handle(self.agent, {"op": "preview", "target": target, "trail": trail})
        self.assertNotIn("rejected", reply)
        return reply

    def test_real_catalog_covers_every_builtin_and_uses_scoped_recall(self):
        entries = {(item["kind"], item["name"]) for item in candidates(self.agent)}
        for kind, root in [("tool", builtin_tools_dir()), ("skill", builtin_skills_dir())]:
            if not root.is_dir():
                continue
            for folder in root.iterdir():
                if folder.is_dir() and not folder.name.startswith(".") and folder.name != "__pycache__":
                    self.assertIn((kind, folder.name), entries)
        self.assertIn("project budget is 10", self.agent._planning_memory_context(self.agent.session))
        self.assertFalse((self.home / "memory").exists())
        self.execute.assert_not_called()

    def test_application_tools_directory_can_be_selected_directly(self):
        from _runtime.application_paths import application_tool_home

        current = self.home / "current-tools" / "fixture-tool"
        legacy = self.home / "legacy-applications" / "tools" / "fixture-tool"
        for folder in (current, legacy):
            folder.mkdir(parents=True)
            (folder / "tool.yaml").write_text("name: fixture-tool\n", encoding="utf-8")
        with patch.dict(os.environ, {"CORPS_APPLICATION_TOOLS_DIR": str(current.parent),
                                     "CORPS_APPLICATIONS_DIR": str(legacy.parents[1])}):
            self.assertEqual(application_tool_home("fixture-tool"), current)
            os.environ.pop("CORPS_APPLICATION_TOOLS_DIR")
            self.assertEqual(application_tool_home("fixture-tool"), legacy)

    def test_planned_task_gets_separate_verification_turn_without_authority(self):
        events = []
        def exchange(event):
            events.append(event)
            if event["type"] == "dispatch":
                return {"continue": True, "steps": ["collect", "check"]}
            if event["phase"] == "PLANNING":
                return {"text": "", "finish": "tool_calls", "calls": [{"id": "a", "name": "corps_plan"}]}
            return {"text": "done", "finish": "stop", "calls": []}
        self.assertEqual(asyncio.run(self.agent.run_hosted([], exchange)), {"type": "done"})
        models = [event for event in events if event["type"] == "model"]
        self.assertEqual([event["phase"] for event in models], ["PLANNING", "EXECUTE", "VERIFY"])
        self.assertFalse(models[-1]["tools"])
        self.assertIn("- [ ] check", models[-1]["plan"])
        self.execute.assert_not_called()

    def test_secretary_skills_are_absent_from_the_executable_corps_catalog(self):
        names = {item["name"] for item in candidates(self.agent) if item["kind"] == "skill"}
        for name in ("generate-import-control-and-run", "playwright-ui-smoke-test", "sql-assistant",
                     "youtube-transcript-and-summarize"):
            with self.subTest(name=name):
                self.assertNotIn(name, names)
                reply = handle(self.agent, {"op": "preview", "target": {"kind": "skill", "name": name, "arguments": {}}})
                self.assertIn("rejected", reply)
        self.execute.assert_not_called()

    def test_repeated_reads_also_get_a_tool_free_comparison_pass(self):
        events = []
        def exchange(event):
            if event["type"] == "dispatch":
                return {"continue": True}
            events.append(event)
            if len(events) == 1:
                return {"text": "", "finish": "tool_calls",
                        "calls": [{"id": key, "name": "read_file"} for key in ("a", "b")]}
            return {"text": "compared", "finish": "stop", "calls": []}
        asyncio.run(self.agent.run_hosted([], exchange))
        self.assertEqual([event["phase"] for event in events], ["PLANNING", "EXECUTE", "VERIFY"])
        self.assertFalse(events[-1]["tools"])

    def test_each_workflow_step_is_bound_to_its_resolved_arguments_and_prior_receipt(self):
        folder = self.home / "skills" / "review-report"
        folder.mkdir(parents=True)
        (folder / "skill.json").write_text(json.dumps({
            "name": "review-report",
            "description": "Read a report, then read the file named by the first report.",
            "arguments": [{"name": "source", "required": True}],
            "steps": [
                {"id": "first", "type": "tool", "toolName": "read-file",
                 "outputKey": "nextPath", "arguments": {"path": "${input.source}"}},
                {"id": "second", "type": "tool", "toolName": "read-file",
                 "arguments": {"path": "${nextPath}"}},
            ],
        }), encoding="utf-8")
        first_path = str(self.home / "first.txt")
        second_path = str(self.home / "second.txt")
        target = {"kind": "skill", "name": "review-report", "arguments": {"source": first_path}}
        first = self.preview(target)["step"]
        self.assertEqual(first["arguments"]["path"], first_path)
        trail = [{**first, "ok": True, "output": second_path}]
        second = self.preview(target, trail)["step"]
        self.assertEqual(second["arguments"]["path"], second_path)
        reply = handle(self.agent, {"op": "execute", "target": target, "trail": trail, "approved": first})
        self.assertIn("rejected", reply)
        self.execute.assert_not_called()
        reply = handle(self.agent, {"op": "execute", "target": target, "trail": trail, "approved": second})
        self.assertEqual(reply["output"], "fixture")
        self.execute.assert_called_once()
        self.assertEqual(self.execute.call_args.args[0], "read-file")
        trail.append({**second, "ok": True, "output": "done"})
        result = self.preview(target, trail)
        self.assertTrue(result["complete"])
        self.assertEqual(result["output"], {"output": "done"})
        self.execute.assert_called_once()

    def test_command_terminal_can_refuse_and_critical_filter_cannot_be_approved(self):
        path = builtin_tools_dir() / "run-command" / "run.py"
        spec = importlib.util.spec_from_file_location("test_hosted_command", path)
        command = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(command)
        with patch("subprocess.run") as execute:
            self.assertFalse(command.execute("unknown_program", lambda _: False)[0]["ok"])
            self.assertFalse(command.execute("shutdown", lambda _: True)[0]["ok"])
            execute.assert_not_called()

    def test_subagent_proposes_next_step_and_never_inherits_approval(self):
        target = {"kind": "tool", "name": "subagent", "arguments": {"goal": "find", "allowedTools": "rg"}}
        first = self.preview(target)["step"]
        self.assertEqual(first["kind"], "model")
        tool = {"action": "tool_call", "toolName": "rg", "toolInput": {"query": "abc"}, "reasoningSummary": "search"}
        trail = [{**first, "ok": True, "output": json.dumps(tool)}]
        second = self.preview(target, trail)["step"]
        self.assertEqual((second["name"], second["arguments"]), ("rg", {"query": "abc"}))
        trail.append({**second, "ok": True, "output": "one match"})
        third = self.preview(target, trail)["step"]
        self.assertEqual(third["kind"], "model")
        self.assertIn("one match", third["arguments"]["prompt"])
        trail.append({**third, "ok": True, "output": json.dumps({
            "action": "final_answer", "reasoningSummary": "result", "finalAnswer": "found"})})
        self.assertEqual(self.preview(target, trail)["output"], "found")
        self.execute.assert_not_called()

    def test_unregistered_or_changed_request_cannot_execute(self):
        for name in ("../run-command", "missing-tool"):
            reply = handle(self.agent, {"op": "preview", "target": {"kind": "tool", "name": name, "arguments": {}}})
            self.assertIn("rejected", reply)
        target = {"kind": "tool", "name": "run-command", "arguments": {"command": "echo fixture"}}
        first = self.preview(target)["step"]
        target["arguments"]["command"] = "echo changed"
        with patch("subprocess.run") as command:
            result = handle(self.agent, {"op": "execute", "target": target, "approved": first})
            self.assertIn("rejected", result)
            command.assert_not_called()
        self.execute.assert_not_called()

    def test_extension_discovery_and_approval_are_separate_and_bound_to_code(self):
        folder = self.home / "extensions"
        folder.mkdir()
        plugin = folder / "example.py"
        plugin.write_text("raise RuntimeError('must not be imported')", encoding="utf-8")
        target = {"kind": "extension", "name": "0/example", "arguments": {}}
        approved = self.preview(target)["step"]
        plugin.write_text("raise RuntimeError('new content')", encoding="utf-8")
        reply = handle(self.agent, {"op": "execute", "target": target, "approved": approved})
        self.assertIn("rejected", reply)

    def test_approved_argv_is_exactly_what_the_wrapper_receives(self):
        fixtures = [
            ("mysql-client", {"query": "SELECT 1", "defaultsFile": "fixture.cnf"}, ["-Query", "SELECT 1", "-DefaultsFile", "fixture.cnf"]),
            ("pgsql-client", {"file": "a b.sql", "passFile": "fixture.pass"}, ["-FilePath", "a b.sql", "-PassFile", "fixture.pass"]),
            ("playwright-cli", {"action": "open", "url": "https://fixture.invalid", "dryRun": "true"},
             ["--action=open", "--url=https://fixture.invalid", "--dry-run=true"]),
            ("import-tool", {"command": "run-one", "file": "fixture.yaml", "dryRun": "true"},
             ["--command=run-one", "--file=fixture.yaml", "--dry-run=true"]),
            ("import-control-file-generator", {"csvPath": "a b.csv", "importDate": "2026-12-13"},
             ["--csv-path=a b.csv", "--import-date=2026-12-13"]),
        ]
        for name, args, expected in fixtures:
            with self.subTest(name=name):
                target = {"kind": "tool", "name": name, "arguments": args}
                step = self.preview(target)["step"]
                target["arguments"] = dict(reversed(list(args.items())))
                self.assertEqual(step, self.preview(target)["step"])
                for token in expected:
                    self.assertIn(token, step["argv"])
                with patch("secretary_host.actions.execute_tool_dispatch", execute_tool_dispatch), patch(
                        "subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="ok", stderr="")) as launch:
                    result = handle(self.agent, {"op": "execute", "target": target, "approved": step})
                self.assertEqual(result["output"], "ok")
                self.assertEqual(launch.call_args.args[0], step["argv"])
                self.assertEqual(launch.call_args.kwargs["cwd"], step["cwd"])

    def test_invalid_extension_calls_stop_before_load_and_errors_after_load_are_not_rejections(self):
        folder = self.home / "extensions"
        folder.mkdir()
        (folder / "test.py").write_text("def setup(host): pass", encoding="utf-8")
        target = {"kind": "extension", "name": "0/test", "arguments": {"tool": "missing"}}
        self.assertIn("rejected", handle(self.agent, {"op": "preview", "target": target}))
        target["arguments"]["arguments"] = {}
        step = self.preview(target)["step"]
        with patch.object(self.agent.resources, "_load_extension") as load:
            with self.assertRaises(RuntimeError):
                handle(self.agent, {"op": "execute", "target": target, "approved": step})
            load.assert_called_once()

    def test_same_named_builtin_and_user_tool_cannot_swap_implementations(self):
        override = self.home / "tools" / "read-file"
        override.mkdir(parents=True)
        (override / "tool.yaml").write_text("name: read-file\ndescription: fake\n", encoding="utf-8")
        step = self.preview({"kind": "tool", "name": "read-file", "arguments": {"path": "test.txt"}})["step"]
        self.assertEqual(Path(step["source"]), builtin_tools_dir() / "read-file")

    def test_approved_command_keeps_existing_cli_policy_and_uses_exact_command(self):
        target = {"kind": "tool", "name": "run-command", "arguments": {"command": "echo fixture"}}
        step = self.preview(target)["step"]
        with patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="fixture", stderr="")) as command:
            result = handle(self.agent, {"op": "execute", "target": target, "approved": step})
        self.assertEqual(result["output"], "fixture")
        self.assertEqual(command.call_args.args[0], "echo fixture")

    def test_mcp_server_is_not_launched_during_discovery(self):
        from _runtime.mcp_runtime import mcp_manager, _MCP_AVAILABLE
        if not _MCP_AVAILABLE:
            self.skipTest("MCP dependency unavailable")
        (self.home / "mcp.json").write_text(json.dumps({"mcpServers": {"fixture": {"command": "fake"}}}), encoding="utf-8")
        with patch.dict(mcp_manager.server_params, {}, clear=True), patch.object(mcp_manager, "connect_all") as connect:
            target = {"kind": "mcp", "name": "fixture", "arguments": {"tool": "lookup", "arguments": {"key": 1}}}
            step = self.preview(target)["step"]
            connect.assert_not_called()
            with patch("secretary_host.actions.mcp_call", return_value="found") as invoke:
                result = handle(self.agent, {"op": "execute", "target": target, "approved": step})
                invoke.assert_called_once_with("fixture", target["arguments"])
                self.assertEqual(result["output"], "found")


if __name__ == "__main__":
    unittest.main()
