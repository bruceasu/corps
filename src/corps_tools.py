"""Local file primitives shared by Corps and its host applications."""

import codecs
from contextlib import closing
from fnmatch import fnmatch
import hashlib
import os
from pathlib import Path
import stat
import tempfile


TEXT_LIMIT = 512_000


class UnsafeDestination(ValueError):
    """The destination failed validation before any bytes were published."""


def file_bytes(path, limit=None):
    with Path(path).open("rb") as source:
        return source.read() if limit is None else source.read(limit + 1)


def write_file(path, data, *, exclusive=False):
    path = Path(path)
    if not exclusive:
        path.write_bytes(data)
        return
    if path.resolve() != path or path.is_symlink():
        raise ValueError("目标是符号链接，未写入。")
    descriptor, temporary = tempfile.mkstemp(prefix=".aiw-draft-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        # The completed bytes become visible only if the destination is new.
        os.link(temporary, path)
        size = len(data)
        if path.is_symlink() or file_bytes(path, size) != data:
            raise OSError("Published file outcome could not be confirmed.")
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_text_file(path, text):
    write_file(path, text.replace("\n", os.linesep).encode("utf-8"))


def save_edit_backup(path, original):
    path = Path(path)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name[:48]}.corps-", suffix=".bak", dir=path.parent)
    backup = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(original)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    return backup


def restore_if_current(path, original, expected):
    """Verify and write through one exclusive Windows handle."""
    if os.name != "nt":
        return {"reason": "exclusive-write-unavailable"}
    import pywintypes
    import win32con
    import win32file
    import winerror

    path = Path(path)
    if path.resolve() != path or path.is_symlink():
        return {"reason": "changed"}
    try:
        handle = win32file.CreateFile(
            str(path), win32con.GENERIC_READ | win32con.GENERIC_WRITE, 0, None,
            win32con.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
    except pywintypes.error as error:
        if error.winerror in {winerror.ERROR_SHARING_VIOLATION, winerror.ERROR_LOCK_VIOLATION, winerror.ERROR_ACCESS_DENIED}:
            return {"reason": "busy"}
        if error.winerror in {winerror.ERROR_FILE_NOT_FOUND, winerror.ERROR_PATH_NOT_FOUND}:
            return {"reason": "changed"}
        raise
    try:
        if (win32file.GetFileType(handle) != win32file.FILE_TYPE_DISK
                or win32file.GetFileInformationByHandle(handle)[0] & win32con.FILE_ATTRIBUTE_REPARSE_POINT):
            return {"reason": "changed"}
        if win32file.GetFileSize(handle) > TEXT_LIMIT:
            return {"reason": "changed"}
        _, current = win32file.ReadFile(handle, TEXT_LIMIT + 1)
        if current == original:
            return {"reason": "already-restored"}
        if hashlib.sha256(current).hexdigest() != expected:
            return {"reason": "changed"}
        backup = save_edit_backup(path, current)
        win32file.SetFilePointer(handle, 0, win32con.FILE_BEGIN)
        if original and win32file.WriteFile(handle, original) != (0, len(original)):
            raise OSError("Restore write could not be confirmed.")
        win32file.SetEndOfFile(handle)
        win32file.FlushFileBuffers(handle)
        win32file.SetFilePointer(handle, 0, win32con.FILE_BEGIN)
        if win32file.ReadFile(handle, TEXT_LIMIT + 1)[1] != original:
            raise OSError("Restored version could not be confirmed.")
        return {"restored": True, "backupPath": backup.as_posix()}
    finally:
        handle.Close()


def file_snapshot(path):
    raw = snapshot_bytes(path)
    return raw, text_encoding(raw)


def snapshot_bytes(path):
    path = Path(path)
    if (path.resolve() != path or path.is_symlink() or not path.is_file()
            or path.stat().st_size > TEXT_LIMIT):
        raise ValueError("仅支持不超过 512 KB 的普通文本文件；未修改原文件。")
    raw = file_bytes(path, TEXT_LIMIT)
    if len(raw) > TEXT_LIMIT:
        raise ValueError("文件在读取时变化或超过上限。")
    return raw


def text_encoding(raw):
    encoding = "utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf-8"
    try:
        text = raw.decode(encoding)
    except UnicodeError:
        raise ValueError("此文件不是受支持的 UTF-8 文本，不能用普通文本工具修改。") from None
    if "\x00" in text:
        raise ValueError("文件含二进制内容，未修改。")
    return encoding


def normalize_pattern(pattern: str) -> str:
    clean = (pattern or "").strip().lstrip("\\").rstrip("$")
    if not clean or clean == "*":
        return "*"
    if clean.startswith("."):
        return f"*{clean}"
    if not any(char in clean for char in "*?[]"):
        return f"*{clean}*"
    return clean


def list_files(root: Path, pattern: str, limit: int) -> list[str]:
    resolved: list[str] = []
    clean_pattern = normalize_pattern(pattern)
    if clean_pattern == "*":
        iterator = root.rglob("*")
    else:
        iterator = root.rglob(clean_pattern)

    for path in iterator:
        if not path.is_file():
            continue
        rel_path = str(path.relative_to(root)).replace("\\", "/")
        if clean_pattern != "*" and not any(char in clean_pattern for char in "*?[]"):
            if clean_pattern.strip("*").lower() not in rel_path.lower():
                continue
        resolved.append(rel_path)
        if len(resolved) >= limit:
            break

    if not resolved and clean_pattern != "*":
        needle = clean_pattern.replace("*", "").lower()
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel_path = str(path.relative_to(root)).replace("\\", "/")
            if needle in rel_path.lower():
                resolved.append(rel_path)
                if len(resolved) >= limit:
                    break

    return sorted(resolved)


def scan_directory(root, allowed, *, recursive, max_entries=10_000):
    """Yield regular files and directories without following links or junctions.

    A None entry indicates that the scan budget was exhausted.
    """
    if not root.is_dir() or root.resolve() != root:
        raise ValueError("请选择有效的本机目录。")
    stack = [os.scandir(root)]
    try:
        for _ in range(max_entries):
            while stack:
                entry = next(stack[-1], None)
                if entry is not None:
                    break
                stack.pop().close()
            else:
                return
            path = Path(entry.path)
            if not allowed(path):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if stat.S_ISDIR(info.st_mode):
                yield path, "directory"
                if recursive and path.resolve() == path:
                    stack.append(os.scandir(path))
            elif stat.S_ISREG(info.st_mode):
                yield path, "file"
        yield None
    finally:
        for directory in reversed(stack):
            directory.close()


def list_directory(root, pattern, limit, *, allowed, recursive=False):
    pattern = normalize_pattern(pattern)
    entries = []
    truncated = False
    with closing(scan_directory(root, allowed, recursive=recursive)) as scan:
        for entry in scan:
            if entry is None:
                truncated = True
                break
            path, kind = entry
            if fnmatch(path.name, pattern):
                if len(entries) == limit:
                    truncated = True
                    break
                entries.append({"path": path.relative_to(root).as_posix(), "kind": kind})
    return sorted(entries, key=lambda item: item["path"]), truncated


def search_files(root, query, limit, *, allowed):
    """Find literal matches in small UTF-8 files within a bounded scan."""
    matches = []
    remaining_bytes = 16 * 1024 * 1024
    with closing(scan_directory(root, allowed, recursive=True)) as scan:
        for entry in scan:
            if entry is None:
                return matches, True
            path, kind = entry
            if kind != "file":
                continue
            try:
                raw = snapshot_bytes(path)
            except (OSError, ValueError):
                continue
            remaining_bytes -= len(raw)
            if remaining_bytes < 0:
                return matches, True
            try:
                text = raw.decode(text_encoding(raw))
            except ValueError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                offset = line.find(query)
                if offset >= 0:
                    if len(matches) == limit:
                        return matches, True
                    start = max(0, offset - 40)
                    matches.append({"path": path.relative_to(root).as_posix(), "line": number,
                                    "text": line[start:start + 240]})
    return matches, False


