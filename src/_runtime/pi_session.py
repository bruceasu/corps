"""Exchange conversation history and branch structure with Pi v1–v3."""

import base64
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
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_RECORD = MAX_LINE + 4 * ((MAX_IMAGE_BYTES + 2) // 3 * 4)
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


def image_attachment(part):
    if not isinstance(part, dict) or part.get("type") != "image" or part.get("mimeType") not in (
            "image/png", "image/jpeg", "image/gif", "image/webp"):
        raise ValueError("Expected a PNG, JPEG, GIF or WebP image block")
    data = part.get("data")
    if not isinstance(data, str) or not data or len(data) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
        raise ValueError("Image data must be base64 and at most 2 MiB decoded")
    if len(base64.b64decode(data, validate=True)) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds 2 MiB")
    return {"mime": part["mimeType"], "data": data}


def message_blocks(row):
    parts = row.pi_fields.get("textParts")
    if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts) or "\n".join(parts) != row.content:
        parts = [row.content] if row.content else []
    groups = {
        "text": [{"type": "text", "text": t} for t in parts],
        "image": [{"type": "image", "mimeType": i["mime"], "data": i["data"]} for i in row.images],
        "toolCall": [{"type": "toolCall", "id": c["id"], "name": c["name"], "arguments": {}} for c in row.tool_calls],
    }
    order = row.pi_fields.get("blockOrder", [])
    if order and all(order.count(kind) == len(blocks) for kind, blocks in groups.items()) and all(k in groups for k in order):
        streams = {k: iter(v) for k, v in groups.items()}
        return [next(streams[k]) for k in order]
    return [block for blocks in groups.values() for block in blocks]


def pi_entry(row, *, rpc=False):
    base = {"id": row.id, "parentId": row.parent, "timestamp": row.timestamp or "1970-01-01T00:00:00.000Z"}
    fields = row.pi_fields
    if row.role == "shell" and "bash" in fields:
        return {**base, "type": "message", "message": {**fields["bash"], "role": "bashExecution",
                "output": row.content, "timestamp": message_timestamp(row)}}
    blocks = message_blocks(row)
    if row.role == "user":
        content = blocks if row.images or fields.get("blocks") else row.content
        return {**base, "type": "message", "message": {"role": "user", "content": content, "timestamp": message_timestamp(row)}}
    if row.role == "assistant" and fields.get("assistant"):
        return {**base, "type": "message", "message": {**fields["assistant"], "role": "assistant",
                "content": blocks, "timestamp": message_timestamp(row)}}
    if row.role == "assistant" and rpc and row.tool_calls and "toolNames" in fields:
        for call, name in zip((b for b in blocks if b["type"] == "toolCall"), fields["toolNames"]):
            call["name"] = name
        message = {"role": "assistant", "content": blocks, "stopReason": "toolUse", "timestamp": message_timestamp(row)}
        if row.usage:
            message["usage"] = row.usage
        return {**base, "type": "message", "message": message}
    if row.role == "tool" and row.tool_call_id and (fields.get("nativeToolResult") or rpc and "toolName" in fields and "isError" in fields):
        return {**base, "type": "message", "message": {"role": "toolResult", "toolCallId": row.tool_call_id,
                "toolName": fields["toolName"], "isError": fields["isError"],
                "content": blocks, "timestamp": message_timestamp(row)}}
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
    if row.role in ("assistant", "tool"):
        # Local replies without a Pi provider envelope are visible history in Pi.
        # Never manufacture provider usage or expose the original tool arguments.
        details = {}
        if row.usage:
            details["usage"] = row.usage
        if row.tool_calls:
            details["calls"] = [{"id": c["id"], "name": c["name"]} for c in row.tool_calls]
        if row.tool_call_id:
            details["toolCallId"] = row.tool_call_id
        for key in ("toolName", "isError", "toolNames", "timestamp"):
            if key in fields:
                details[key] = fields[key]
        content = [b for b in blocks if b["type"] != "toolCall"] if row.images else row.content
        record = {**base, "type": "custom_message", "customType": "corps." + row.role, "display": True, "content": content}
        if details:
            record["details"] = details
        return record
    return {**base, "type": "custom", "customType": "corps.history", "data": {"role": row.role, "text": row.content}}


def check_record_size(record, size):
    message = record.get("message")
    content = None
    if record.get("type") == "message" and isinstance(message, dict) and message.get("role") in ("user", "assistant", "toolResult"):
        content = message.get("content")
    elif record.get("type") == "custom_message" and record.get("customType") in ("corps.assistant", "corps.tool"):
        content = record.get("content")
    images = [p for p in content if isinstance(p, dict) and p.get("type") == "image"] if isinstance(content, list) else []
    if len(images) > 4 or size > MAX_IMAGE_RECORD:
        raise ValueError("Pi session exceeds the exchange limit")
    attachments = [image_attachment(p) for p in images]
    if size - sum(len(p["data"]) for p in attachments) > MAX_LINE:
        raise ValueError("Pi session exceeds the exchange limit")
    return attachments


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
        check_record_size(record, len(line))
        if total > MAX_FILE:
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
    return "\n".join(text)


def saved_calls(calls):
    saved = []
    for call in calls:
        if not isinstance(call, dict) or not all(isinstance(call.get(k), str) and call[k] for k in ("id", "name")):
            raise ValueError("Pi tool call requires an ID and name")
        saved.append({"id": call["id"], "name": call["name"], "arguments": "{}"})
    return saved


def read_message(message, images, *, custom=False):
    role = message.get("role")
    fields = {}
    if type(message.get("timestamp")) is int:
        fields["timestamp"] = message["timestamp"]
    if role == "bashExecution":
        if not all(isinstance(message.get(k), str) for k in ("command", "output")):
            raise ValueError("Invalid Pi bash entry")
        bash = {"command": message["command"]}
        for key, expected in (("exitCode", int), ("cancelled", bool), ("truncated", bool),
                              ("excludeFromContext", bool), ("fullOutputPath", str)):
            if message.get(key) is not None:
                if type(message[key]) is not expected:
                    raise ValueError(f"Invalid Pi bash field: {key}")
                bash[key] = message[key]
        fields["bash"] = bash
        return {"role": "shell", "content": message["output"], "pi_fields": fields}

    content = message.get("content")
    text = _content(content)
    if role not in ("user", "assistant", "toolResult"):
        return {"role": "note", "content": text}
    row = {"role": role if role != "toolResult" else "tool", "content": text, "pi_fields": fields}
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if isinstance(content, list) and role == "user":
        fields["blocks"] = True
    if images:
        row["images"] = images
    parts = [b["text"] for b in blocks if b.get("type") == "text" and isinstance(b.get("text"), str)]
    if len(parts) > 1 or parts == [""]:
        fields["textParts"] = parts
    order = [b["type"] for b in blocks if b.get("type") in ("text", "image", "toolCall")]
    if len(set(order)) > 1:
        fields["blockOrder"] = order
    if role == "assistant":
        calls = saved_calls(b for b in blocks if b.get("type") == "toolCall")
        if calls:
            row["tool_calls"] = calls
        envelope = ("api", "provider", "model", "stopReason")
        if (not custom and isinstance(content, list) and all(isinstance(message.get(k), str) for k in envelope)
                and (usage := measured_usage(message.get("usage"))) is not None):
            fields["assistant"] = {**{k: message[k] for k in envelope}, "usage": usage}
    if role == "toolResult":
        if isinstance(message.get("toolCallId"), str) and message["toolCallId"]:
            row["tool_call_id"] = message["toolCallId"]
        if isinstance(message.get("toolName"), str):
            fields["toolName"] = message["toolName"]
        if type(message.get("isError")) is bool:
            fields["isError"] = message["isError"]
        if not custom and row.get("tool_call_id") and "toolName" in fields and "isError" in fields:
            fields["nativeToolResult"] = True
    return row


def read_local_message(raw, images):
    details = raw.get("details", {})
    if not isinstance(details, dict):
        raise ValueError("Invalid corps message details")
    role = "assistant" if raw["customType"] == "corps.assistant" else "toolResult"
    row = read_message({**details, "role": role, "content": raw.get("content")}, images, custom=True)
    if role == "assistant":
        row["tool_calls"] = saved_calls(details.get("calls", []))
        names = details.get("toolNames")
        if isinstance(names, list) and len(names) == len(row["tool_calls"]) and all(isinstance(n, str) for n in names):
            row["pi_fields"]["toolNames"] = names
        usage = details.get("usage")
        if isinstance(usage, dict):
            row["usage"] = {k: usage[k] for k in ("input", "output", "cacheRead", "cacheWrite", "totalTokens")
                            if type(usage.get(k)) is int and usage[k] >= 0}
    return row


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
        while line := file.readline(MAX_IMAGE_RECORD + 1):
            total += len(line)
            if len(line) > MAX_IMAGE_RECORD or total > MAX_FILE:
                raise ValueError("Pi session exceeds the import limit")
            if not line.strip():
                continue
            raw = json.loads(line.decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("Invalid Pi entry")
            images = check_record_size(raw, len(line))
            identity = raw.get("id") if header["version"] != 1 else raw.get("id") or uuid4().hex
            parent = raw.get("parentId") if header["version"] != 1 else head
            if not isinstance(identity, str) or not identity or identity in ids or (
                    parent is not None and (not isinstance(parent, str) or parent not in ids)):
                raise ValueError("Invalid Pi session tree")
            kind = raw.get("type")
            fields = {}
            role, text = "note", f"Pi entry: {kind}"
            kept = None
            payload = {}
            active_marker = kind == "custom" and raw.get("customType") == "corps.active-leaf"
            if kind == "message" and isinstance(raw.get("message"), dict):
                payload = read_message(raw["message"], images)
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
            elif kind == "custom_message" and raw.get("customType") in ("corps.assistant", "corps.tool"):
                payload = read_local_message(raw, images)
            elif kind == "custom" and raw.get("customType") == "corps.history" and isinstance(raw.get("data"), dict):
                text = _content(raw["data"].get("text"))
            records.append({"id": identity, "parent": parent, "timestamp": raw.get("timestamp") or "",
                            "role": role, "content": text, "first_kept": kept, "pi_fields": fields, **payload})
            ids.add(identity)
            head = identity
        if active_marker:
            head = records.pop()["parent"]
    return ChatSession.from_dict({"name": name, "session_id": header.get("id"), "entries": records,
                                  "head": head, "cwd": header.get("cwd")})
