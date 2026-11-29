"""Import Pi JSONL session history without importing its active instructions."""

import json
from uuid import uuid4

from session import ChatSession


MAX_FILE = 64 * 1024 * 1024
MAX_LINE = 1024 * 1024


def _content(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    text = []
    for part in value:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            text.append(part["text"])
        elif isinstance(part, dict) and part.get("type") == "image":
            text.append("[Image kept in the original Pi session]")
    return "\n".join(text)


def import_pi_session(path, name):
    with path.open("rb") as file:
        header = json.loads(file.readline(MAX_LINE + 1).decode("utf-8-sig"))
        if not isinstance(header, dict) or header.get("type") != "session" or header.get("version") not in {1, 2, 3}:
            raise ValueError("Choose a Pi v1, v2 or v3 session file")
        records, ids = [], set()
        head = None
        total = file.tell()
        while line := file.readline(MAX_LINE + 1):
            total += len(line)
            if len(line) > MAX_LINE or total > MAX_FILE:
                raise ValueError("Pi session exceeds the import limit")
            if not line.strip():
                continue
            raw = json.loads(line.decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("Invalid Pi entry")
            identity = raw.get("id") if header["version"] != 1 else raw.get("id") or uuid4().hex
            parent = raw.get("parentId") if header["version"] != 1 else head
            if not isinstance(identity, str) or not identity or identity in ids or (
                    parent is not None and (not isinstance(parent, str) or parent not in ids)):
                raise ValueError("Invalid Pi session tree")
            kind = raw.get("type")
            role, text = "note", f"Pi entry: {kind}"
            kept = None
            if kind == "message" and isinstance(raw.get("message"), dict):
                message = raw["message"]
                text = _content(message.get("content"))
                if message.get("role") in {"user", "assistant"}:
                    role = message["role"]
                elif message.get("role") == "toolResult":
                    role = "shell"
                    text = f"Imported Pi tool result ({message.get('toolName', 'tool')}):\n{text}"
            elif kind in {"compaction", "branch_summary"} and isinstance(raw.get("summary"), str):
                role, text = "branch-summary", raw["summary"]
                first = raw.get("firstKeptEntryId")
                if kind == "compaction" and isinstance(first, str) and first in ids:
                    role, kept = "compaction", first
            records.append({"id": identity, "parent": parent, "timestamp": raw.get("timestamp") or "",
                            "role": role, "content": text, "first_kept": kept})
            ids.add(identity)
            head = identity
    return ChatSession.from_dict({"name": name, "entries": records, "head": head, "cwd": header.get("cwd")})
