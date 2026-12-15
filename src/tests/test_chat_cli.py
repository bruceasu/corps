"""Offline checks for the Corps CLI and its interactive TUI entry point."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

from tui.chat import ChatCli


class ChatCliTest(unittest.TestCase):
    def make_cli(self):
        cli = ChatCli.__new__(ChatCli)
        cli.session = SimpleNamespace(name="session-test")
        cli.provider = "groq"
        cli.model = "llama-3.1-8b-instant"
        cli.console = None
        cli.command_meta = {}
        cli.session_manager = None
        cli.history = None
        return cli

    def test_startup_banner_includes_provider_and_model(self):
        self.assertEqual(self.make_cli()._build_startup_banner(), [
            "Chat session started: session-test",
            "Provider: groq",
            "Model: llama-3.1-8b-instant",
        ])

    def test_cli_entry_loads_environment_without_loading_tui(self):
        import env_loader

        with TemporaryDirectory() as folder:
            project = Path(folder)
            with (
                patch.object(env_loader, "find_project_root", return_value=project) as find,
                patch.object(env_loader, "load_project_envs") as load,
                patch.object(sys, "path", list(sys.path)),
                patch.dict(sys.modules, {"tui.chat": None}),
            ):
                runpy.run_path(str(SRC / "main.py"), run_name="corps_test_entry")
        find.assert_called_once_with(SRC)
        load.assert_called_once_with(project)

    def test_fallback_input_uses_the_plain_multiline_reader(self):
        cli = self.make_cli()
        with patch("builtins.input", return_value="hello world") as read:
            self.assertEqual(cli._read_input(), "hello world")
        read.assert_called_once_with(cli._build_prompt_label())

    def test_read_multiline_prompt_collects_backslash_continuation(self):
        calls = []
        lines = iter(["first line " + chr(92), "second line"])

        def read(prompt):
            calls.append(prompt)
            return next(lines)

        result = self.make_cli()._read_multiline_prompt(read, "session-test > ")
        self.assertEqual(result, "first line " + chr(92) + chr(10) + "second line")
        self.assertEqual(calls, ["session-test > ", "... "])

    def test_interactive_chat_uses_the_terminal_entry_point(self):
        cli = self.make_cli()
        streams = SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: True),
                                  stdout=SimpleNamespace(isatty=lambda: True))
        with (
            patch("tui.chat.sys", streams),
            patch("tui.chat._PROMPT_TOOLKIT_AVAILABLE", True),
            patch("tui.terminal_agent.run_terminal", new_callable=AsyncMock) as terminal,
            redirect_stdout(StringIO()),
        ):
            cli.run()
        terminal.assert_awaited_once_with(cli)

    def test_prompt_session_uses_multiline_and_existing_key_bindings(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.filters import to_filter
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from tui.terminal_draft import DraftPastes

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = self.make_cli()._prompt_session(DraftPastes())
        self.assertTrue(to_filter(prompt.multiline)())
        self.assertTrue(prompt.key_bindings.get_bindings_for_keys(("escape", "s")))
        self.assertTrue(prompt.key_bindings.get_bindings_for_keys(("c-q",)))

    def test_chat_orchestrator_defaults_to_five_steps(self):
        from orchestrator import DPEFOrchestrator

        self.assertEqual(DPEFOrchestrator(knowledge_store=object()).max_steps, 5)


if __name__ == "__main__":
    unittest.main()
