# #114 "before Part 3" items: design

**Date:** 8 Dec 2026 · **Issue:** #114 · **Size:** a small change · **Status:** approved by the founder, 8 Dec 2026 ("Approve (Recommended)")

## Why
#114 lists five review findings from Part 2 to settle before Part 3. Four belong to Part 3 or Part 5 work that does not exist yet. One is a code fix that can be made now.

## Approaches
- **Chosen:** fix the Agent runner now, and write the other four items into the Part 3 and Part 5 notes of the corpus refresh plan, so whoever builds those parts sees them.
- **Rejected:** building parts of Part 3 now, before it is planned.
- **Rejected:** leaving all five in #114. They would be easy to miss when Part 3 is planned.

## Design
1. **Agent runner** (`evaluations/run_agent.run`):
   - A `requests.RequestException` while posting to or reading `/agent/stream` counts as an answer that does not count. That covers a 5xx, a dropped connection and a stream that breaks part-way.
   - The task is asked once more. A second failure raises `EvaluationContaminated` (task id only).
   - This is the same rule as `run_rag` uses. Each attempt is still charged before it is sent.
2. **Plan notes** in `docs/superpowers/plans/2026-11-24-corpus-refresh.md`:
   - **Part 3:** open the CI Qdrant service's gRPC port 6334, which the probes need.
   - **Part 3 and Part 5:** use a Qdrant container separate from production's `qdrant`, because the target guard cannot tell them apart on one server.
   - **Task 3.1:** connect `--bootstrap-baseline` to `allow_no_baseline` in the workflow.
   - **Part 5:** infra's index reader must accept only what `parse_index` accepts.
3. **#114:** tick these five items and keep the issue open for its smaller findings. Record the work in `docs/planning/status.md`.

## Goals, non-goals
- **Goal:** no "before Part 3" item can be lost, and a flaky Agent call never stops a refresh without a reason code.
- **Non-goals:** the other #114 findings, and any Part 3 workflow code.
