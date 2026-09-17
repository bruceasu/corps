import sys
import time
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from _runtime.engine.model import WorkflowConfig, WorkflowEdge, WorkflowNode
from _runtime.engine.run_store import LocalRunStore
from _runtime.engine.workflow_engine import WorkflowEngine


def test_definition_validation_happens_before_execution(tmp_path):
    invoked = []
    engine = WorkflowEngine(lambda name, args: invoked.append(name), run_store=LocalRunStore(tmp_path))
    config = WorkflowConfig(
        nodes=[WorkflowNode(id="same", type="tool", toolName="a"), WorkflowNode(id="same", type="invalid")],
        edges=[WorkflowEdge(source="same", target="missing")],
    )
    with pytest.raises(ValueError, match="Duplicate workflow node ids"):
        engine.execute(config, {})
    assert invoked == []

    with pytest.raises(ValueError, match="Output key collision"):
        engine.execute(WorkflowConfig(nodes=[
            WorkflowNode(id="first", type="tool", toolName="a", outputKey="shared"),
            WorkflowNode(id="second", type="tool", toolName="b", outputKey="shared"),
        ]), {})


def test_resume_keeps_completed_node_and_uses_namespaced_context(tmp_path):
    calls = []
    def tool(name, args):
        calls.append(name)
        if name == "second" and len(calls) == 2:
            raise RuntimeError("interrupted")
        return {"value": name}
    config = WorkflowConfig(nodes=[
        WorkflowNode(id="first", type="tool", toolName="first", outputKey="firstOutput", idempotent=True),
        WorkflowNode(id="second", type="tool", toolName="second", arguments={"prior": "${firstOutput.value}"}, idempotent=True),
    ], edges=[WorkflowEdge(source="first", target="second")])
    engine = WorkflowEngine(tool, run_store=LocalRunStore(tmp_path))
    with pytest.raises(RuntimeError, match="interrupted"):
        engine.execute(config, {})
    run_id = engine.last_run_id
    resumed = engine.resume(config, run_id)
    assert calls == ["first", "second", "second"]
    assert resumed["nodes"]["first"] == {"value": "first"}
    assert resumed["firstOutput"] == {"value": "first"}


def test_retry_timeout_and_cancellation_are_inspectable(tmp_path):
    attempts = []
    engine = WorkflowEngine(lambda name, args: (attempts.append(name), (_ for _ in ()).throw(RuntimeError("nope")))[1], run_store=LocalRunStore(tmp_path))
    config = WorkflowConfig(nodes=[WorkflowNode(id="retry", type="tool", toolName="x", retryLimit=1, idempotent=True)])
    with pytest.raises(RuntimeError, match="nope"):
        engine.execute(config, {})
    run = engine.inspect(engine.last_run_id)
    assert run.nodes["retry"].attempts == 2
    assert len(engine.run_store.events(run.runId)) >= 4

    timed_out = WorkflowEngine(lambda name, args: time.sleep(0.02), run_store=LocalRunStore(tmp_path))
    with pytest.raises(RuntimeError, match="timed out"):
        timed_out.execute(WorkflowConfig(nodes=[WorkflowNode(id="slow", type="tool", toolName="x", timeoutSeconds=0.001)]), {})
    assert timed_out.inspect(timed_out.last_run_id).nodes["slow"].status.value == "timed_out"

    cancelled = engine.start(WorkflowConfig(nodes=[WorkflowNode(id="later", type="tool", toolName="x")]), {})
    engine.cancel(cancelled.runId)
    assert engine.inspect(cancelled.runId).status.value == "cancelled"


def test_existing_sequential_skill_shape_remains_compatible(tmp_path):
    from _runtime.engine.parser import SkillParser
    definition = {"steps": [
        {"id": "fetch", "type": "tool", "toolName": "fetch", "outputKey": "transcript", "arguments": {"url": "${input.url}"}},
        {"id": "summarize", "type": "tool", "toolName": "summary", "outputKey": "summary", "arguments": {"text": "${transcript}"}},
    ]}
    engine = WorkflowEngine(lambda name, args: "data" if name == "fetch" else f"summary:{args['text']}", run_store=LocalRunStore(tmp_path))
    result = engine.execute(SkillParser().parse_skill(definition), {"url": "https://example.test"})
    assert result["transcript"] == "data"
    assert result["summary"] == "summary:data"
