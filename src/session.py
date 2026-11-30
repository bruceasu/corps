import html
import hashlib
import os
import json
import tempfile
from pathlib import Path
from dataclasses import dataclass, field
from _runtime.file_lock import file_lock
from datetime import datetime
from typing import List, Dict, Any, Optional
from uuid import uuid4

@dataclass
class ChatMessage:
    role: str
    content: str
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    tool_calls: List[Dict[str, str]] = field(default_factory=list)
    tool_call_id: Optional[str] = None
    id: str = field(default_factory=lambda: uuid4().hex)
    parent: Optional[str] = None
    first_kept: Optional[str] = None
    images: List[Dict[str, str]] = field(default_factory=list)
    pi_fields: Dict[str, Any] = field(default_factory=dict)
    usage: Dict[str, int] = field(default_factory=dict)

    @property
    def excluded(self):
        return self.role == "shell" and self.pi_fields.get("bash", {}).get("excludeFromContext") is True

    def context_text(self):
        bash = self.pi_fields.get("bash") if self.role == "shell" else None
        if bash is None:
            return self.content
        status = "cancelled" if bash.get("cancelled") else f"exit {bash.get('exitCode', 'unknown')}"
        return f"Command: {bash['command']} ({status})\n{self.content}"

    def to_dict(self):
        data = {
            "role": self.role,
            "content": self.content,
            "timestamp": self.timestamp,
            "id": self.id,
            "parent": self.parent,
        }
        if self.tool_calls:
            data["tool_calls"] = self.tool_calls
        if self.tool_call_id:
            data["tool_call_id"] = self.tool_call_id
        if self.first_kept:
            data["first_kept"] = self.first_kept
        if self.images:
            data["images"] = self.images
        if self.pi_fields:
            data["pi_fields"] = self.pi_fields
        if self.usage:
            data["usage"] = self.usage
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]):
        return cls(
            role=data["role"],
            content=data["content"],
            timestamp=data.get("timestamp", datetime.now().isoformat()),
            tool_calls=data.get("tool_calls", []),
            tool_call_id=data.get("tool_call_id"),
            id=data.get("id") or uuid4().hex,
            parent=data.get("parent"),
            first_kept=data.get("first_kept"),
            images=data.get("images", []),
            pi_fields=data.get("pi_fields", {}),
            usage=data.get("usage", {}),
        )

class ChatSession:
    def __init__(self, name: str):
        self.name = name
        self.session_id = name
        self.cwd = str(Path.cwd().resolve())
        self.entries: Dict[str, ChatMessage] = {}
        self.head: Optional[str] = None
        self._saved_path = None
        self._saved_digest = None
        self.compacting = False

    @property
    def messages(self) -> List[ChatMessage]:
        branch = []
        cursor = self.head
        while cursor is not None:
            row = self.entries[cursor]
            branch.append(row)
            cursor = row.parent
        return branch[::-1]

    def add_message(self, role: str, content: str, *, tool_calls=None, tool_call_id=None, first_kept=None, images=None, usage=None):
        message = ChatMessage(role, content, tool_calls=tool_calls or [], tool_call_id=tool_call_id,
                              parent=self.head, first_kept=first_kept, images=images or [], usage=usage or {})
        self.entries[message.id] = message
        self.head = message.id
        return message

    def usage_stats(self):
        rows = self.entries.values()
        replies = [row for row in rows if row.role == "assistant"]
        totals, counts = {}, {}
        for row in replies:
            usage = row.usage or row.pi_fields.get("assistant", {}).get("usage", {})
            for key in ("input", "output", "cacheRead", "cacheWrite", "total", "cost"):
                value = usage.get("totalTokens" if key == "total" else key)
                if key == "cost" and isinstance(value, dict):
                    value = value.get("total")
                if type(value) not in (int, float) or value < 0:
                    continue
                totals[key] = totals.get(key, 0) + value
                counts[key] = counts.get(key, 0) + 1
        users = sum(row.role == "user" for row in rows)
        receipts = sum(row.role == "tool" for row in rows)
        return {
            "userMessages": users, "assistantMessages": len(replies),
            "toolCalls": sum(len(row.tool_calls) for row in replies), "toolResults": receipts,
            "totalMessages": users + len(replies) + receipts,
            "tokens": {key: totals.get(key) for key in ("input", "output", "cacheRead", "cacheWrite", "total")},
            "cost": totals.get("cost"), "usageReports": counts,
        }

    def switch(self, entry_id):
        if entry_id is not None and entry_id not in self.entries:
            raise ValueError("Session entry does not exist")
        self.head = entry_id

    def clone(self, name):
        return ChatSession.from_dict({"name": name, "cwd": self.cwd, "head": self.head,
                                      "entries": [row.to_dict() for row in self.messages]})

    def context(self, *, include_excluded=False):
        branch = self.messages
        summary = next((row for row in reversed(branch) if row.role == "compaction"), None)
        if summary is None:
            return None, [row for row in branch if include_excluded or not row.excluded]
        cut = next(index for index, row in enumerate(branch) if row.id == summary.first_kept)
        return summary, [row for index, row in enumerate(branch)
                         if (include_excluded or not row.excluded) and (row.role == "system" or index >= cut and row.role != "compaction")]

    def visible_messages(self):
        summary, kept = self.context(include_excluded=True)
        return ([summary] if summary else []) + [row for row in kept if row.role != "note"]

    def to_transcript(self) -> str:
        transcript = []
        for msg in self.messages:
            if not msg.excluded and msg.role not in {"compaction", "branch-summary", "note"}:
                transcript.append(f"{msg.role.upper()}: {msg.context_text()}")
        return "\n\n".join(transcript)

    def rename(self, new_name: str):
        self.name = new_name
        return self

    def latest_setting(self, kind):
        rows = tuple(self.entries.values()) if kind == "session_info" else self.messages
        return next((row.pi_fields for row in reversed(rows) if row.role == "note"
                     and row.pi_fields.get("setting") == kind), {})

    def to_dict(self):
        return {
            "name": self.name,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "head": self.head,
            "entries": [msg.to_dict() for msg in self.entries.values()],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]):
        session = cls(name=data["name"])
        if isinstance(data.get("session_id"), str) and data["session_id"]:
            session.session_id = data["session_id"]
        session.cwd = data.get("cwd")
        if "entries" not in data:
            for raw in data.get("messages", []):
                row = ChatMessage.from_dict(raw)
                row.parent = session.head
                session.entries[row.id] = row
                session.head = row.id
            return session
        for raw in data["entries"]:
            row = ChatMessage.from_dict(raw)
            if row.id in session.entries or row.parent is not None and row.parent not in session.entries:
                raise ValueError("Invalid session tree")
            if row.role == "compaction" and row.first_kept != row.id:
                cursor = row.parent
                while cursor is not None and cursor != row.first_kept:
                    cursor = session.entries[cursor].parent
                if cursor is None:
                    raise ValueError("Invalid compaction boundary")
            session.entries[row.id] = row
        session.switch(data.get("head"))
        return session

    def export(self, path):
        if path.suffix.lower() == ".jsonl":
            rows = [{"type": "corps-session", "name": self.name, "head": self.head},
                    *(row.to_dict() for row in self.messages)]
            text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        elif path.suffix.lower() == ".html":
            title = html.escape(self.name)
            body = "\n".join(f"<h2>{html.escape(row.role)}</h2><pre>{html.escape(row.content)}</pre>"
                             for row in self.messages)
            text = f'<!doctype html><meta charset="utf-8"><title>{title}</title><h1>{title}</h1>{body}'
        else:
            raise ValueError("Choose a .jsonl or .html destination")
        with path.open("x", encoding="utf-8") as stream:
            stream.write(text)

class SessionManager:
    """Manages session persistence, archiving, and listing."""
    
    def __init__(self, session_dir: Optional[Path] = None):
        if session_dir is None:
            self.session_dir = Path.home() / ".config" / "corps" / "sessions"
        else:
            self.session_dir = session_dir
        self.archive_dir = self.session_dir / "archived"
        self.ensure_dirs()

    def ensure_dirs(self):
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)

    def get_session_path(self, name: str) -> Path:
        return self.session_dir / self._filename(name)

    def get_archive_path(self, name: str) -> Path:
        return self.archive_dir / self._filename(name)

    @staticmethod
    def _filename(name):
        if not name or name in {".", ".."} or any(char in name for char in '/\\:*?"<>|\0'):
            raise ValueError("Provide a simple session name")
        return f"{name}.json"

    def save_session(self, session: ChatSession, *, overwrite=True) -> Path:
        path = self.get_session_path(session.name)
        data = json.dumps(session.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        with self._write_lock():
            if path.is_file():
                if not overwrite or session._saved_path != path:
                    raise FileExistsError(f"Session '{session.name}' already exists")
                if hashlib.sha256(path.read_bytes()).digest() != session._saved_digest:
                    raise RuntimeError("Session changed in another process. Reload or clone it before saving.")
            elif session._saved_path == path:
                raise FileNotFoundError("Session moved or was deleted. Clone it to preserve your work.")
            file = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
            try:
                temporary = Path(file.name)
                with file:
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        session._saved_path = path
        session._saved_digest = hashlib.sha256(data).digest()
        return path

    def remove_if_unchanged(self, path, digest):
        with self._write_lock():
            if path.is_file() and digest is not None and hashlib.sha256(path.read_bytes()).digest() == digest:
                path.unlink()

    def _write_lock(self):
        return file_lock(self.session_dir / ".write.lock")

    def load_session(self, name: str) -> ChatSession:
        path = self.get_session_path(name)
        if not path.is_file():
            raise FileNotFoundError(f"Session '{name}' not found.")
        raw = path.read_bytes()
        session = ChatSession.from_dict(json.loads(raw.decode("utf-8-sig")))
        session.name = name
        session._saved_path = path
        session._saved_digest = hashlib.sha256(raw).digest()
        return session

    def delete_session(self, name: str):
        with self._write_lock():
            self.get_session_path(name).unlink()

    def archive_session(self, name: str):
        src = self.get_session_path(name)
        dst = self.get_archive_path(name)
        self._move(src, dst)

    def unarchive_session(self, name: str):
        src = self.get_archive_path(name)
        dst = self.get_session_path(name)
        self._move(src, dst)

    def delete_archive(self, name: str):
        with self._write_lock():
            self.get_archive_path(name).unlink()

    def _move(self, source, target):
        with self._write_lock():
            if target.exists():
                raise FileExistsError(f"Session '{target.stem}' already exists at the destination")
            source.replace(target)

    def list_sessions(self, cwd=None) -> List[Path]:
        paths = sorted(self.session_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
        if cwd is None:
            return paths
        project = os.path.normcase(str(Path(cwd).resolve()))
        matches = []
        for path in paths:
            try:
                with path.open(encoding="utf-8") as stream:
                    source = json.load(stream).get("cwd")
            except (OSError, ValueError):
                continue
            if isinstance(source, str) and os.path.normcase(source) == project:
                matches.append(path)
        return matches

    def list_archives(self) -> List[Path]:
        return sorted(self.archive_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
