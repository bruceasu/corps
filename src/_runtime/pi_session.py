"""Exchange local text history and branch structure with Pi v1–v3."""

import json
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from session import ChatSession


MAX_FILE = 64 * 1024 * 1024
MAX_LINE = 1024 * 1024
SETTING_FIELDS = {"thinking_level_change": ("thinkingLevel",), "model_change": ("provider", "modelId"),
                  "session_info": ("name",)}


def message_timestamp(row):
    original = row.pi_fields.get("timestamp")
    if type(original) is int:
        return original
    if not row.timestamp:
        return 0
    stamp = datetime.fromisoformat(row.timestamp.replace("Z", "+00:00"))
    return int(stamp.timestamp() * 1000)


def pi_entry(row):
    base = {"id": row.id, "parentId": row.parent, "timestamp": row.timestamp or "1970-01-01T00:00:00.000Z"}
    fields = row.pi_fields
    text_blocks = [{"type": "text", "text": row.content}] if row.content else []
    parts = fields.get("textParts")
    if isinstance(parts, list) and all(isinstance(t, str) for t in parts) and "\n".join(parts) == row.content:
        text_blocks = [{"type": "text", "text": t} for t in parts]
    if row.role == "user":
        content = row.content
        if row.images or fields.get("blocks"):
            content = text_blocks
            content.extend({"type": "image", "mimeType": image["mime"], "data": image["data"]} for image in row.images)
        return {**base, "type": "message", "message": {"role": "user", "content": content, "timestamp": message_timestamp(row)}}
    if row.role == "assistant" and fields.get("assistant"):
        return {**base, "type": "message", "message": {**fields["assistant"], "role": "assistant",
                "content": text_blocks, "timestamp": message_timestamp(row)}}
    if row.role == "compaction":
        record = {**base, "type": "compaction", "summary": row.content, "firstKeptEntryId": row.first_kept}
        if "tokensBefore" in fields:
            record["tokensBefore"] = fields["tokensBefore"]
        return record
    if row.role == "branch-summary" and "fromId" in fields:
        return {**base, "type": "branch_summary", "summary": row.content, "fromId": fields["fromId"]}
    setting = fields.get("setting")
    if row.role == "note" and setting in SETTING_FIELDS:
        return {**base, "type": setting, **{k: fields[k] for k in SETTING_FIELDS[setting]}}
    if row.role == "assistant" and not row.tool_calls:
        # Older local replies have no measured Pi usage or provider envelope.
        return {**base, "type": "custom_message", "customType": "corps.assistant", "display": True, "content": row.content}
    return {**base, "type": "custom", "customType": "corps.history", "data": {"role": row.role, "text": row.content}}


def export_pi_session(session, path):
    if path.suffix.lower() != ".jsonl":
        raise ValueError("Provide a new .jsonl destination")
    now = datetime.now(timezone.utc).isoformat()
    header = {"type": "session", "version": 3, "id": session.session_id, "timestamp": now, "cwd": session.cwd or str(Path.cwd())}
    last = next(reversed(session.entries), None)
    total = 0
    def write(stream, record):
        nonlocal total
        line = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        total += len(line)
        if len(line) > MAX_LINE or total > MAX_FILE:
            raise ValueError("Pi session exceeds the exchange limit")
        stream.write(line)
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            write(stream, header)
            for row in session.entries.values():
                write(stream, pi_entry(row))
            if session.head != last:
                # Pi resumes at the last appended entry. A custom entry is invisible to the model.
                write(stream, {"type": "custom", "id": uuid4().hex, "parentId": session.head, "timestamp": now,
                               "customType": "corps.active-leaf"})
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def measured_usage(usage):
    """Only keep Pi's measured counters and costs, never opaque provider data."""
    if not isinstance(usage, dict) or not isinstance(usage.get("cost"), dict):
        return None
    required = ("input", "output", "cacheRead", "cacheWrite")
    if not all(type(usage.get(k)) is int and usage[k] >= 0 for k in (*required, "totalTokens")):
        return None
    cost = usage["cost"]
    if not all(type(cost.get(k)) in (int, float) and math.isfinite(cost[k]) and cost[k] >= 0
               for k in (*required, "total")):
        return None
    result = {k: usage[k] for k in (*required, "totalTokens")}
    result["cost"] = {k: cost[k] for k in (*required, "total")}
    for key in ("cacheWrite1h", "reasoning"):
        if type(usage.get(key)) is int and usage[key] >= 0:
            result[key] = usage[key]
    return result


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
        header_bytes = file.readline(MAX_LINE + 1)
        if len(header_bytes) > MAX_LINE:
            raise ValueError("Pi session exceeds the import limit")
        header = json.loads(header_bytes.decode("utf-8-sig"))
        if not isinstance(header, dict) or header.get("type") != "session" or header.get("version") not in {1, 2, 3}:
            raise ValueError("Choose a Pi v1, v2 or v3 session file")
        records, ids = [], set()
        head = None
        active_marker = False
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
            fields = {}
            role, text = "note", f"Pi entry: {kind}"
            kept = None
            active_marker = kind == "custom" and raw.get("customType") == "corps.active-leaf"
            if kind == "message" and isinstance(raw.get("message"), dict):
                message = raw["message"]
                if type(message.get("timestamp")) is int:
                    fields["timestamp"] = message["timestamp"]
                text = _content(message.get("content"))
                if message.get("role") in {"user", "assistant"}:
                    role = message["role"]
                    blocks = message.get("content")
                    only_text = isinstance(blocks, list) and all(isinstance(b, dict) and b.get("type") == "text"
                                                                 and isinstance(b.get("text"), str) for b in blocks)
                    if only_text and (len(blocks) > 1 or blocks and not text):
                        fields["textParts"] = [b["text"] for b in blocks]
                    if role == "user" and isinstance(blocks, list):
                        fields["blocks"] = True
                    if (role == "assistant" and only_text
                            and all(isinstance(message.get(k), str) for k in ("api", "provider", "model", "stopReason"))
                            and (usage := measured_usage(message.get("usage"))) is not None):
                        fields["assistant"] = {k: message[k] for k in ("api", "provider", "model", "stopReason")}
                        fields["assistant"]["usage"] = usage
                elif message.get("role") == "toolResult":
                    role = "shell"
                    text = f"Imported Pi tool result ({message.get('toolName', 'tool')}):\n{text}"
            elif kind in {"compaction", "branch_summary"} and isinstance(raw.get("summary"), str):
                role, text = "branch-summary", raw["summary"]
                first = raw.get("firstKeptEntryId")
                index = raw.get("firstKeptEntryIndex")
                if header["version"] == 1 and type(index) is int and 1 <= index <= len(records) + 1:
                    first = identity if index == len(records) + 1 else records[index - 1]["id"]
                if kind == "compaction" and isinstance(first, str) and (first == identity or first in ids):
                    role, kept = "compaction", first
                    if type(raw.get("tokensBefore")) is int:
                        fields["tokensBefore"] = raw["tokensBefore"]
                elif isinstance(raw.get("fromId"), str):
                    fields["fromId"] = raw["fromId"]
            elif kind in SETTING_FIELDS and all(isinstance(raw.get(k), str) for k in SETTING_FIELDS[kind]):
                fields = {"setting": kind, **{k: raw[k] for k in SETTING_FIELDS[kind]}}
            elif kind == "custom_message" and raw.get("customType") == "corps.assistant":
                role, text = "assistant", _content(raw.get("content"))
            elif kind == "custom" and raw.get("customType") == "corps.history" and isinstance(raw.get("data"), dict):
                text = _content(raw["data"].get("text"))
            records.append({"id": identity, "parent": parent, "timestamp": raw.get("timestamp") or "",
                            "role": role, "content": text, "first_kept": kept, "pi_fields": fields})
            ids.add(identity)
            head = identity
        if active_marker:
            head = records.pop()["parent"]
    return ChatSession.from_dict({"name": name, "session_id": header.get("id"), "entries": records,
                                  "head": head, "cwd": header.get("cwd")})
