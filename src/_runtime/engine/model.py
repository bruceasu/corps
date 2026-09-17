"""Public contracts for the local, durable workflow runtime."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from uuid import uuid4


class RunStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class NodeStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    SKIPPED = "skipped"


@dataclass
class WorkflowNode:
    id: str
    type: str
    toolName: Optional[str] = None
    outputKey: Optional[str] = None
    arguments: Dict[str, Any] = field(default_factory=dict)
    retryLimit: int = 0
    timeoutSeconds: Optional[float] = None
    idempotent: bool = False


@dataclass
class WorkflowEdge:
    source: str
    target: str


@dataclass
class WorkflowConfig:
    nodes: List[WorkflowNode] = field(default_factory=list)
    edges: List[WorkflowEdge] = field(default_factory=list)


@dataclass
class WorkflowNodeRun:
    nodeId: str
    outputKey: str = ""
    status: NodeStatus = NodeStatus.PENDING
    attempts: int = 0
    output: Any = None
    error: str = ""
    startedAt: str = ""
    finishedAt: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WorkflowNodeRun":
        return cls(nodeId=str(data.get("nodeId") or ""), outputKey=str(data.get("outputKey") or ""), status=NodeStatus(str(data.get("status") or NodeStatus.PENDING.value)), attempts=int(data.get("attempts") or 0), output=data.get("output"), error=str(data.get("error") or ""), startedAt=str(data.get("startedAt") or ""), finishedAt=str(data.get("finishedAt") or ""))


@dataclass
class WorkflowRun:
    runId: str = field(default_factory=lambda: uuid4().hex)
    status: RunStatus = RunStatus.CREATED
    input: Dict[str, Any] = field(default_factory=dict)
    nodes: Dict[str, WorkflowNodeRun] = field(default_factory=dict)
    createdAt: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updatedAt: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    error: str = ""
    cancelled: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"runId": self.runId, "status": self.status.value, "input": self.input, "nodes": {node_id: node.to_dict() for node_id, node in self.nodes.items()}, "createdAt": self.createdAt, "updatedAt": self.updatedAt, "error": self.error, "cancelled": self.cancelled}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WorkflowRun":
        return cls(runId=str(data.get("runId") or uuid4().hex), status=RunStatus(str(data.get("status") or RunStatus.CREATED.value)), input=dict(data.get("input") or {}), nodes={key: WorkflowNodeRun.from_dict(value) for key, value in dict(data.get("nodes") or {}).items()}, createdAt=str(data.get("createdAt") or datetime.now(timezone.utc).isoformat()), updatedAt=str(data.get("updatedAt") or datetime.now(timezone.utc).isoformat()), error=str(data.get("error") or ""), cancelled=bool(data.get("cancelled")))
