"""Verify CLI edits retain recoverable original bytes."""

from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


def load_tool():
    script = Path(__file__).resolve().parents[1] / "builtin" / "tools" / "edit-file" / "run.py"
    spec = importlib.util.spec_from_file_location("corps_edit_backup_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EditBackupTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.folder / "example.txt"
        self.original = b"\xef\xbb\xbffirst\r\nsecond\n"
        self.path.write_bytes(self.original)

    def invoke(self, replacement):
        argv = ["edit-file", "--path", str(self.path), "--old-text", "second", "--new-text", replacement]
        capture = io.StringIO()
        with patch("sys.argv", argv), redirect_stdout(capture):
            self.tool.main()
        return json.loads(capture.getvalue())

    def test_successive_edits_keep_distinct_exact_backups(self):
        first = self.invoke("second changed")
        after_first = self.path.read_bytes()
        second = self.invoke("second twice")
        first_backup = Path(first["data"]["backupPath"])
        second_backup = Path(second["data"]["backupPath"])
        self.assertNotEqual(first_backup, second_backup)
        self.assertEqual(first_backup.read_bytes(), self.original)
        self.assertEqual(second_backup.read_bytes(), after_first)
        self.assertIn(b"second twice", self.path.read_bytes())
        self.assertIn(first_backup.name, first["output"])

    def test_backup_failure_leaves_original_untouched(self):
        with patch.object(self.tool, "save_edit_backup", side_effect=OSError("backup failed")), \
                self.assertRaises(SystemExit):
            self.invoke("never saved")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(self.folder.glob("*.bak")), [])
