## 1. Memory model and storage

- [x] 1.1 Add versioned outcome and recall-card models while retaining read compatibility for existing JSONL records.
- [x] 1.2 Add bounded, redacted persistence helpers and stable record identifiers.
- [x] 1.3 Wire tool and skill execution outcomes into memory capture.

## 2. Retrieval and planning integration

- [x] 2.1 Implement deterministic CJK and Latin lexical ranking with scope, status, and recency signals.
- [x] 2.2 Add a bounded recall API and inject labelled cards into DPEF planning prompts.
- [x] 2.3 Preserve knowledge CLI list/search behaviour and expose provenance in its output.

## 3. Verification

- [x] 3.1 Add temporary-store tests for legacy record reads, bounds, redaction, and provenance.
- [x] 3.2 Add Chinese and Latin relevance/ranking tests.
- [x] 3.3 Add orchestration tests for recall injection and no-match behaviour.

## TODO

- [x] 1.1 delivered versioned record, outcome, and recall-card models with legacy JSONL read compatibility.
- [x] 1.2–2.3 delivered safe outcome capture, local CJK-aware retrieval, recall rendering, planning injection, and CLI provenance.
- [x] 3.1–3.3 delivered focused memory and orchestration test coverage; execution remains deferred.
- [x] Keep retrieval local and lexical in this change; semantic/vector retrieval remains an extension seam only.

## Verification

- [x] Run focused memory-store and orchestrator tests after implementation approval (16 focused tests passed on 2026-09-18).

## Notes

- %% Confirm project-wide secret patterns and tool argument classifications before finalizing redaction defaults.
