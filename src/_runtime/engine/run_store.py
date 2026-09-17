"""Append-only local persistence for workflow lifecycle events and snapshots."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .model import WorkflowRun


def resolve_run_store_dir() -> Path:
    configured = os.getenv("CORPS_WORKFLOW_RUN_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".config" / "corps" / "workflow-runs"


class LocalRunStore:
    """Stores JSONL events and the latest compact snapshot per local run."""

    def __init__(self, root: Optional[Path] = None):
        self.root = (root or resolve_run_store_dir()).expanduser().resolve()

    def create(self, run: WorkflowRun) -> None:
        self.append_event(run.runId, "run_created", {"status": run.status.value})
        self.save_snapshot(run)

    def append_event(self, run_id: str, event: str, data: Optional[Dict[str, Any]] = None) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        record = {"timestamp": datetime.now(timezone.utc).isoformat(), "event": event, "data": data or {}}
        with self._event_path(run_id).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def save_snapshot(self, run: WorkflowRun) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        run.updatedAt = datetime.now(timezone.utc).isoformat()
        target = self._snapshot_path(run.runId)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(run.to_dict(), ensure_ascii=False, default=str), encoding="utf-8")
        temporary.replace(target)

    def inspect(self, run_id: str) -> WorkflowRun:
        path = self._snapshot_path(run_id)
        if not path.is_file():
            raise ValueError(f"Unknown workflow run: {run_id}")
        return WorkflowRun.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def events(self, run_id: str) -> list[Dict[str, Any]]:
        path = self._event_path(run_id)
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _event_path(self, run_id: str) -> Path:
        return self.root / f"{run_id}.events.jsonl"

    def _snapshot_path(self, run_id: str) -> Path:
        return self.root / f"{run_id}.snapshot.json"
