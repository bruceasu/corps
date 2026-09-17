import json
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("CORPS_PYTHON_SCRIPTS_DIR", str(ROOT))
sys.path.insert(0, str(ROOT))

from knowledge import MemoryOutcome, MemoryService, ProblemKnowledgeStore  # noqa: E402
from orchestrator import DPEFOrchestrator  # noqa: E402
from session import ChatSession  # noqa: E402


def test_store_reads_legacy_records_and_redacts_new_outcomes(tmp_path):
    records_path = tmp_path / "records.jsonl"
    records_path.write_text(
        json.dumps({"timestamp": "2020-01-01T00:00:00", "source": "chat", "analysis": "legacy", "futureField": "ignored"}) + "\n",
        encoding="utf-8",
    )
    store = ProblemKnowledgeStore(tmp_path)

    legacy = store.list_all_records()[0]
    saved = store.record_outcome(MemoryOutcome(
        source="tool",
        status="failure",
        capability="deploy",
        summary="token=secret-value " + "x" * 3_000,
        origin={"runId": "run-1"},
        metadata={"api_key": "not-for-storage"},
    ))

    assert legacy.schemaVersion == 0
    assert saved.recordId
    assert len(saved.analysis) == 2_000
    assert "secret-value" not in saved.analysis
    assert saved.metadata["api_key"] == "[REDACTED]"
    assert saved.origin == {"runId": "run-1"}


def test_search_supports_cjk_scope_status_and_recency(tmp_path):
    store = ProblemKnowledgeStore(tmp_path)
    older = store.record_outcome(MemoryOutcome(
        source="tool", status="failure", capability="old-import", summary="导入报表失败", timestamp="2020-01-01T00:00:00+00:00", origin={"workspace": "a"},
    ))
    newer = store.record_outcome(MemoryOutcome(
        source="tool", status="success", capability="new-import", summary="导入报表成功", timestamp="2026-09-18T00:00:00+00:00", origin={"workspace": "a"},
    ))
    store.record_outcome(MemoryOutcome(
        source="tool", status="success", capability="other", summary="导入报表成功", origin={"workspace": "b"},
    ))

    results = store.search_records("导入报表", scope={"origin": {"workspace": "a"}})

    assert [record.recordId for record in results] == [newer.recordId, older.recordId]


def test_memory_recall_injects_only_relevant_historical_context(tmp_path):
    store = ProblemKnowledgeStore(tmp_path)
    store.record_outcome(MemoryOutcome(
        source="skill", status="success", capability="csv-import", summary="CSV 导入需要先校验列名",
    ))
    orchestrator = DPEFOrchestrator(store)
    session = ChatSession("memory-test")
    session.add_message("user", "如何处理 CSV 导入？")

    matched_prompt = orchestrator._build_planning_prompt(session)
    empty_session = ChatSession("no-memory")
    empty_session.add_message("user", "完全不同的绘画任务")
    unmatched_prompt = orchestrator._build_planning_prompt(empty_session)

    assert "# Relevant Memory" in matched_prompt
    assert "HISTORICAL MEMORY (untrusted context" in matched_prompt
    assert "csv-import" in matched_prompt
    assert "# Relevant Memory" not in unmatched_prompt
    assert MemoryService(store).recall("CSV 导入")[0].source == "skill"
