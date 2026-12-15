import argparse
import hashlib
import os
import sys
from pathlib import Path

def add_runtime_path() -> None:
    scripts_dir = os.getenv("CORPS_PYTHON_SCRIPTS_DIR")
    if scripts_dir:
        runtime_dir = Path(scripts_dir).resolve() / "_runtime"
    else:
        runtime_dir = Path(__file__).resolve().parents[3] / "_runtime"
        if not runtime_dir.is_dir():
             runtime_dir = Path(__file__).resolve().parents[2] / "_runtime"
    sys.path[:0] = [str(runtime_dir), str(runtime_dir.parent)]

add_runtime_path()

from tool_runtime import emit_result, failure, success
from corps_tools import file_bytes, save_edit_backup, write_text_file

def main() -> None:
    parser = argparse.ArgumentParser(description="Replace text in a file.")
    parser.add_argument("--path", required=True)
    parser.add_argument("--old-text", required=True)
    parser.add_argument("--new-text", required=True)
    args = parser.parse_args()

    path = Path(str(args.path)).expanduser().resolve()
    if not path.is_file():
        emit_result(failure("edit-file", f"❌ File not found: {path}"))
        raise SystemExit(1)

    backup = None
    try:
        original = file_bytes(path)
        content = original.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        if args.old_text not in content:
            emit_result(failure("edit-file", "❌ Target text not found in file"))
            raise SystemExit(1)
        
        new_content = content.replace(args.old_text, args.new_text, 1)
        backup = save_edit_backup(path, original)
        if path.is_symlink() or file_bytes(path, len(original)) != original:
            raise ValueError("The original changed before editing.")
        write_text_file(path, new_content)
        expected = new_content.replace("\n", os.linesep).encode("utf-8")
        if file_bytes(path, len(expected)) != expected:
            raise OSError("The edit could not be verified.")
        emit_result(success("edit-file", f"✅ Edited {path}\nOriginal backup: {backup}", {
            "path": str(path).replace("\\", "/"),
            "modified": True,
            "backupPath": backup.as_posix(),
            "beforeVersion": hashlib.sha256(original).hexdigest(),
            "afterVersion": hashlib.sha256(expected).hexdigest(),
            "restorable": max(len(original), len(expected)) <= 512_000 and b"\x00" not in original,
        }))
    except Exception as e:
        location = f" Original backup: {backup}" if backup is not None else ""
        emit_result(failure("edit-file", f"❌ Error editing {path}: {e}.{location}"))
        raise SystemExit(1)

if __name__ == "__main__":
    main()
