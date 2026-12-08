# #114 "before Part 3" items Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** The Agent runner asks again on a request error and then marks the run contaminated, and the four Part 3/5 items are written into the refresh plan.
**Architecture:** One `try` around reading the stream in `evaluations/run_agent.run`. Docs only for the rest.
**Tech Stack:** Python 3.12, pytest, requests.
**Spec:** `docs/superpowers/specs/2026-12-08-before-part-3-items-design.md`

## Global Constraints
- Error messages carry task ids only, never task text.
- Each attempt is charged `AGENT_CALLS` and `USD_PER_AGENT_TASK` before it is sent, as today.
- CI's exact check (`ruff check .`, the constraints check, `pytest --cov… --cov-fail-under=90`) stays green.

## Review Focus
1. **A stream that breaks after some lines** (`ChunkedEncodingError` part-way): it counts as a failed attempt, not a crash. Test: `test_agent_stream_that_breaks_midway_is_asked_once_more` (Task 1).

---

### Task 1: Agent runner retries a request error once
**Files:** Modify `evaluations/run_agent.py` (`run`, module docstring). Test: `tests/corpus/test_evaluate.py`, next to `test_bad_agent_results_are_asked_once_more_then_contaminate`.
- [ ] **Step 1: Write the failing tests.**
  - `test_agent_request_error_is_asked_once_more_then_contaminates`: the first `post_stream` raises `requests.HTTPError("503")` and the second returns a good stream, so the result is a success after 2 calls. Then two raises give `EvaluationContaminated`, after exactly 2 calls.
  - `test_agent_stream_that_breaks_midway_is_asked_once_more`: the first stream yields one line, then raises `requests.exceptions.ChunkedEncodingError`; the second is good, so the result is a success.
- [ ] **Step 2: Run them and see them fail.** `uv run pytest tests/corpus/test_evaluate.py -k "agent_request_error or breaks_midway" -q`. Expected: FAIL (the error escapes).
- [ ] **Step 3: Implement.** In `run`, wrap `_read(post_stream(...))` in `try`/`except requests.RequestException`, and treat the error as `limited = True`.
- [ ] **Step 4: Run them and see them pass.** Same command. Expected: PASS. Then run `uv run pytest tests/corpus -q`.
- [ ] **Step 5: Commit.** `git commit -m "run_agent: ask once more on a request error, then mark contaminated (#114)"`

### Task 2: Plan notes, #114, status
**Files:** `docs/superpowers/plans/2026-11-24-corpus-refresh.md` (the Part 3 and Part 5 notes), `docs/planning/status.md`, `wiki/log.md`, `wiki/corpus-refresh.md` (if it describes the Agent retry).
- [ ] **Step 1: Pre-flight.** `grep -rn -iE "agent.*(5xx|rate limited|asked once more)|6334|bootstrap-baseline|parse_index" docs wiki --include='*.md'`. Update what this makes stale.
- [ ] **Step 2: Write the four notes** in the plan's Part 3 and Part 5 sections, each with "(from #114, 8 Dec 2026)".
- [ ] **Step 3: Status and log.** In the status file, mark the #114 "before Part 3" items as done in this pull request. Add a log entry.
- [ ] **Step 4: Run the full CI check.** Expected: green.
- [ ] **Step 5: Commit.** `git commit -m "Docs: #114 before-Part-3 items into the refresh plan; status"`
