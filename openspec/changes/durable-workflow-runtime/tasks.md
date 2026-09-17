## 1. Validation and run model

- [x] 1.1 Add pre-execution validation for node ids, edges, node types, output keys, and variable references.
- [x] 1.2 Define WorkflowRun, node lifecycle, event, checkpoint, retry, timeout, and idempotency contracts.
- [x] 1.3 Replace flat output merges with namespaced context and compatibility reads for existing sequential skills.

## 2. Durable execution

- [x] 2.1 Implement a local append-only run store with snapshots and inspect/resume APIs.
- [x] 2.2 Persist lifecycle transitions around every node execution and resume without replaying completed nodes.
- [x] 2.3 Add bounded retry, timeout, and cancellation adapters for tool and agent nodes.

## 3. Integration and verification

- [x] 3.1 Integrate durable runs into skill execution while preserving the existing execute API.
- [x] 3.2 Add tests for definition validation, checkpoints/resume, context collision, retry exhaustion, timeout, and cancellation.
- [x] 3.3 Add a compatibility test for an existing sequential skill definition.

## TODO

- [x] Keep scheduling sequential and local; do not add distributed workers or automatic replay of non-idempotent tools.

## Verification

- [x] Run focused workflow-engine and skill-runtime tests after implementation approval (16 focused tests passed on 2026-09-18).

## Notes

- %% Decide the default local run-store retention limit before enabling durable storage by default.
