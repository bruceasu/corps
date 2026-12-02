import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

from resource_packages import MANIFEST, PackageStore
from resources import Resources


class ResourcePackageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "config"
        self.store = PackageStore(self.home)
        self.project = self.root / "project"
        self.project.mkdir()

    def package(self, directory, version, name="reports", code=None):
        directory.mkdir(exist_ok=True)
        (directory / MANIFEST).write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")
        for folder in ("extensions", "prompts", "skills/check", "themes"):
            (directory / folder).mkdir(parents=True, exist_ok=True)
        if code is None:
            code = (f'VERSION = {version!r}\n'
                    'def setup(api):\n'
                    '    api.register_command("release", "Installed release", lambda args: VERSION)\n'
                    '    api.register_tool("report", "Read report", lambda args: VERSION)\n')
        (directory / "extensions" / "reports.py").write_text(code, encoding="utf-8")
        (directory / "prompts" / "outline.md").write_text("Review $1", encoding="utf-8")
        (directory / "skills" / "check" / "SKILL.md").write_text("Check the input", encoding="utf-8")
        (directory / "themes" / "report.json").write_text('{"accent": "green"}', encoding="utf-8")
        return directory

    def cli(self, *args, ok=True, inputs=None):
        result = subprocess.run([sys.executable, "-B", str(SRC / "main.py"), *map(str, args)],
                                input=inputs, text=True, encoding="utf-8", capture_output=True,
                                cwd=self.project, timeout=12,
                                env={**os.environ, "CORPS_CONFIG_DIR": str(self.home),
                                     "USERPROFILE": str(self.root), "HOME": str(self.root),
                                     "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout if ok else result.stderr

    def running_version(self):
        return self.cli("--no-mcp", "--no-session", "--knowledge-dir", self.root / "knowledge",
                        "-p", "chat", "/release").strip()

    def test_resource_layer_precedence_merges_settings_and_tracks_winning_sources(self):
        package = self.package(self.root / "package", "1")
        pi = self.project / ".pi"
        corps = self.project / ".corps"

        def layer(directory, label, settings):
            for subdir in ("prompts", "skills/check"):
                (directory / subdir).mkdir(parents=True, exist_ok=True)
            (directory / "prompts" / "outline.md").write_text(f"{label} prompt", encoding="utf-8")
            (directory / "skills" / "check" / "SKILL.md").write_text(f"{label} skill", encoding="utf-8")
            (directory / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

        layer(self.home, "user", {"retry": {"enabled": False, "maxRetries": 2, "baseDelayMs": 80},
                                  "compaction": {"enabled": False}, "enabledModels": ["user"], "fallback": {"a": 1}})
        layer(package, "package", {"retry": {"baseDelayMs": 50}, "enabledModels": ["package"]})
        layer(pi, "Pi project", {"retry": {"maxRetries": 4}, "fallback": None})
        layer(corps, "corps project", {"retry": {"enabled": True}, "enabledModels": []})
        self.store.install(package)

        def assert_source(resources, directory, label, scope):
            self.assertEqual(resources.slash_prompt("outline", ""), f"{label} prompt")
            self.assertIn(f"{label} skill", resources.slash_prompt("skill:check", "request"))
            commands = {command["name"]: command["sourceInfo"] for command in resources.list_commands()}
            self.assertEqual(Path(commands["outline"]["path"]), directory / "prompts" / "outline.md")
            self.assertEqual(Path(commands["skill:check"]["path"]), directory / "skills" / "check" / "SKILL.md")
            self.assertEqual(commands["outline"]["scope"], scope)

        untrusted = Resources(self.project, config_home=self.home)
        installed = untrusted.packages()[0]
        assert_source(untrusted, installed, "package", "user")
        self.assertEqual(untrusted.settings["retry"], {"enabled": False, "maxRetries": 2, "baseDelayMs": 50})

        trusted = Resources(self.project, config_home=self.home, trust_project=True)
        assert_source(trusted, corps, "corps project", "project")
        self.assertEqual(trusted.settings, {"retry": {"enabled": True, "maxRetries": 4, "baseDelayMs": 50},
                                            "compaction": {"enabled": False}, "enabledModels": [], "fallback": None})
        (corps / "settings.json").write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "must contain an object"):
            trusted.reload()
        assert_source(trusted, corps, "corps project", "project")
        self.assertTrue(trusted.settings["retry"]["enabled"])
        for relative_path in ("settings.json", "prompts/outline.md", "skills/check/SKILL.md"):
            (corps / relative_path).unlink()
        trusted.reload()
        assert_source(trusted, pi, "Pi project", "project")
        self.assertEqual(trusted.settings["retry"], {"enabled": False, "maxRetries": 4, "baseDelayMs": 50})

    def test_cli_install_update_failed_update_disable_enable_remove(self):
        source = self.package(self.root / "src", "1.0")
        self.cli("package", "install", source)
        self.assertIn("reports\t1.0\tenabled", self.cli("package", "list"))
        self.assertEqual(self.running_version(), "1.0")
        details = json.loads(self.cli("package", "show", "reports"))
        self.assertEqual(details["source"], str(source))
        self.assertEqual(details["exports"], {"commands": ["release"], "tools": ["report"],
                                               "prompts": ["outline"], "skills": ["check"], "themes": ["report"]})
        editor = Resources(self.project, config_home=self.home)
        self.package(source, "2.0")
        self.assertEqual(self.running_version(), "1.0")
        self.cli("package", "update", "reports")
        self.assertEqual(self.running_version(), "2.0")
        self.assertEqual(editor.commands["release"][1](""), "1.0")
        editor.reload()
        self.assertEqual(editor.commands["release"][1](""), "2.0")
        origin = editor.command_sources["extension", "release"]
        self.assertEqual((origin["packageVersion"], origin["packageSource"]), ("2.0", str(source)))
        registry = self.store.registry.read_bytes()
        installed = set(self.store.cache.iterdir())
        self.package(source, "3.0", code='def setup(api):\n    raise ValueError("broken release")')
        self.assertIn("broken release", self.cli("package", "update", "reports", ok=False))
        self.assertEqual(self.store.registry.read_bytes(), registry)
        self.assertEqual(set(self.store.cache.iterdir()), installed)
        self.assertEqual(self.running_version(), "2.0")
        self.cli("package", "disable", "reports")
        editor.reload()
        self.assertFalse(editor.commands or editor.templates or editor.skills or editor.tools)
        self.assertFalse(json.loads(self.cli("package", "show", "reports"))["enabled"])
        self.cli("package", "enable", "reports")
        self.assertEqual(self.running_version(), "2.0")
        self.cli("package", "remove", "reports")
        self.assertEqual(self.cli("package", "list"), "")
        self.assertTrue((source / MANIFEST).exists())
        self.assertFalse(Resources(self.project, config_home=self.home).commands)

    def test_legacy_link_and_conversion_to_a_disabled_versioned_package(self):
        source = self.package(self.root / "linked", "1.0")
        self.home.mkdir()
        self.store.registry.write_text(json.dumps([str(source)]), encoding="utf-8")
        self.assertEqual(self.cli("package", "list").strip(), str(source))
        self.store.change("disable", source)
        self.store.install(source)
        other = self.package(self.root / "next", "2.0")
        row = self.store.install(other, update="reports")
        self.assertFalse(row["enabled"])
        self.assertEqual(Path(row["source"]), other)
        self.assertFalse(Resources(self.project, config_home=self.home).tools)
        self.store.change("enable", "reports")
        self.assertEqual(Resources(self.project, config_home=self.home).tools["report"][1]({}), "2.0")

    def test_invalid_assets_name_and_duplicate_registration_leave_old_revision_active(self):
        source = self.package(self.root / "original", "1")
        original = self.store.install(source)
        other = self.package(self.root / "other", "2", name="different")
        with self.assertRaisesRegex(ValueError, "keep the package name"):
            self.store.install(other, update="reports")
        with self.assertRaisesRegex(ValueError, "already registered"):
            self.store.install(other)
        self.package(other, "2")
        (other / "themes" / "report.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "Expected an object"):
            self.store.install(other, update="reports")
        (other / "themes" / "report.json").write_text("{}")
        (other / "keybindings.json").write_text('{"tui.input.submit":"unknown-key"}')
        with self.assertRaises(ValueError):
            self.store.install(other, update="reports")
        self.assertEqual(self.store.records(), [original])

    def test_stale_registry_cannot_overwrite_another_change(self):
        source = self.package(self.root / "candidate", "1")
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        validate = self.store._validate

        def concurrent_change(rows, candidate):
            exports = validate(rows, candidate)
            PackageStore(self.home).link(unrelated)
            return exports

        with patch.object(self.store, "_validate", side_effect=concurrent_change), \
                self.assertRaisesRegex(ValueError, "changed during"):
            self.store.install(source)
        self.assertEqual(self.store.records(), [{"source": str(unrelated), "enabled": True}])
        self.assertEqual(list(self.store.cache.iterdir()), [])

    def test_snapshot_rejects_linked_entries_and_skips_unrelated_files(self):
        source = self.package(self.root / "src", "1")
        (source / ".env").write_text("fixture")
        plugin = source / "extensions" / "reports.py"
        original_lstat = Path.lstat
        def lstat(path):
            if path == plugin:
                return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original_lstat(path)
        with patch.object(Path, "lstat", lstat), self.assertRaisesRegex(ValueError, "Linked entries"):
            self.store.install(source)
        installed = self.store.location(self.store.install(source))
        self.assertFalse((installed / ".env").exists())

    def test_recovery_commands_do_not_import_extensions_and_reload_keeps_previous_tools(self):
        linked = self.package(self.root / "live", "1")
        self.store.link(linked)
        current = Resources(self.project, config_home=self.home)
        shutdown = []
        current.on("shutdown", lambda _: shutdown.append(True))
        self.package(linked, "bad", code='raise AssertionError("broken live extension")')
        with self.assertRaisesRegex(AssertionError, "broken live"):
            current.reload()
        self.assertEqual(current.tools["report"][1]({}), "1")
        self.assertEqual(shutdown, [])
        self.cli("package", "list")
        self.cli("package", "show", linked)
        self.cli("package", "disable", linked)
        self.cli("package", "remove", linked)
        current.reload()
        self.assertFalse(current.tools)
        self.assertEqual(shutdown, [True])
