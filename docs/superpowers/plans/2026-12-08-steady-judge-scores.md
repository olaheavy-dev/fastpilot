# Steady the refresh gate's scores (#109) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ask each golden question 3 times per scoring and compare the average of the two side-by-side runs in the gate (rule C), so real drops are caught and noise is not.

**Architecture:** `evaluations/run_rag.run` gains an `asks` count and averages each question's per-ask scores. The `evaluate` stage passes `cfg.rag_asks`. In `decide`, the RAG part of the "real drop" check compares the mean of the two runs. The Agent part keeps the rule "both runs worse by 2 or more tasks".

**Tech Stack:** Python 3.12, pytest, ruff (`E/F/I/B`, line length 120). The check command is `uv run ruff check . && scripts/export_constraints.sh --check && uv run pytest`, the same as CI.

**Spec:** `docs/superpowers/specs/2026-12-08-steady-judge-scores-design.md`

## Global Constraints

- `rag_asks` defaults to **3** for the refresh. `scripts/05_run_rag_eval.py` defaults to **1** and takes `--asks N`.
- `dip_rag_max` stays at **0.03**. `dip_agent_tasks` stays at **2**, on both runs. The floors stay at **0.80 / 0.90 / 0.80**.
- `max_model_calls` changes from **1000** to **1700**. The comment shows the working: about 72 × 3 RAG calls plus about 50 Agent calls ≈ 266 per scoring, and 483 + 4 × 266 ≈ 1,550 in the worst case.
- `Scores.per_question` values stay flat numbers (`Scores.mean` averages every metric name). Per-ask detail lives only in `RagResult.per_ask`.
- The hermetic test run stays green, with coverage at or above 90%. No new packages.
- No agent attribution lines in commits or the pull request (house rule).

## Review Focus

1. **An ask that does not count.** With 3 asks, a rate-limited or fallback answer on ask 2 must be re-asked once, and a second failure must raise `EvaluationContaminated`, as for a single ask. Test: `test_rag_asks_retry_each_ask_once` (Task 1).
2. **Budget charged per ask.** Each ask is charged `ANSWER_CALLS` before it is sent, so with `asks=3` a budget that holds only one question's asks stops at the fourth. Test: `test_rag_asks_charge_each_ask` (Task 1).
3. **Averaging with a missing score.** A rerun whose `Scores` lacks a valid id must still fail closed with `missing-score`, not average over fewer questions. Test: `test_average_rule_missing_score_fails_closed` (Task 2).
4. **A dip only on coverage.** Rule C applies to coverage as it does to faithfulness. Test: `test_average_rule_applies_to_coverage` (Task 2).
5. **Old manifests.** An `evaluate` manifest written before this change (no `rag_asks` in its details) must still be read by `decide`. Test: `test_adapter_reads_a_manifest_without_rag_asks` (Task 3).

---

### Task 1: `run_rag.run` asks each question N times

**Files:**
- Modify: `evaluations/run_rag.py` (`RagResult`, `run`)
- Modify: `scripts/05_run_rag_eval.py` (`--asks`, recorded in the summary as `"asks"`)
- Test: `tests/corpus/test_probes_and_runners.py`

**Interfaces:**
- Produces: `run(golden, *, valid_ids, base_url, judge_model, budget, post=None, judge=None, coverage=None, asks: int = 1) -> RagResult`.
- Produces: `RagResult.per_ask: dict[str, list[QScore]]` (default empty dict, `field(default_factory=dict)`).
- Produces: `RagResult.per_question[qid]` is the field-by-field **mean** of that question's asks.
- Produces: `asks < 1` raises `ValueError`.

- [ ] **Step 1: Write the failing tests.** Use fake `post`, `judge` and `coverage` callables, as the existing runner tests do.
  - `test_rag_asks_average_per_question`: the judge returns faithfulness 0.9, 0.6 and 0.9 on three asks. Assert `per_question["q1"].faithfulness == pytest.approx(0.8)`, `len(per_ask["q1"]) == 3`, and that `post` was called 3 times for `q1`.
  - `test_rag_asks_default_is_one`: no `asks` argument means one `post` per question.
  - `test_rag_asks_retry_each_ask_once`: ask 2's first answer has `metadata.fallback_used=True` and its retry is fine. Assert 4 posts and 3 scores. A second test makes the retry fail too and expects `EvaluationContaminated`.
  - `test_rag_asks_charge_each_ask`: a budget that raises `BudgetExceeded` once more than `3 * ANSWER_CALLS` calls are charged stops at the fourth ask.
  - `test_rag_asks_rejects_zero`: `asks=0` raises `ValueError`.
- [ ] **Step 2: Run the tests and see them fail.** `uv run pytest tests/corpus/test_probes_and_runners.py -k rag_asks -v`. Expected: FAIL (unexpected keyword `asks`).
- [ ] **Step 3: Implement.** Wrap the existing per-question ask, judge and coverage block in `for _ in range(asks)`, collect the `QScore`s, and store their mean. The collection check covers every ask.
- [ ] **Step 4: Add `--asks`** (type int, default 1) to `scripts/05_run_rag_eval.py`, pass it to `run_rag.run`, and add `"asks": args.asks` to the summary.
- [ ] **Step 5: Run the tests and see them pass.** Same command. Expected: PASS. Then run `uv run pytest tests/corpus -q`. Expected: no new failures.
- [ ] **Step 6: Commit.** `git commit -m "run_rag: ask each golden question N times and average (#109)"`

### Task 2: Gate rule C (average of the two runs)

**Files:**
- Modify: `corpus/stages/decide.py` (the module docstring's "Dip rule" paragraph, `_worse`, `decide`)
- Test: `tests/corpus/test_decide.py`

**Interfaces:**
- Consumes: `Scores`, `_figures`, `RefreshConfig.dip_rag_max`, `RefreshConfig.dip_agent_tasks`.
- Produces: `_blocked(first: tuple[Scores, Scores], second: tuple[Scores, Scores], valid_ids: list[str], cfg: RefreshConfig) -> bool`. Each pair is `(new, current)`. The function returns True when any of these hold:
  - the mean of the new corpus's faithfulness over the two runs is lower than the mean of the live corpus's by more than `dip_rag_max + _EPS`;
  - the same holds for coverage;
  - the Agent is lower by `dip_agent_tasks` or more tasks on **both** runs.
- Produces: `decide` uses `_blocked((new, current), second, ...)` in place of `_worse(...) and _worse(...)`. `_worse` is removed.

- [ ] **Step 1: Write the failing tests.** The existing helpers build the `Scores`, and the agent tasks are equal on both sides unless stated.
  - `test_average_rule_blocks_0031`: faithfulness drops of 0.031 and 0.031 → `failed`, `["regression"]`.
  - `test_average_rule_passes_0029`: drops of 0.029 and 0.029 → `ok`.
  - `test_average_rule_one_big_dip_blocks`: drops of 0.07 and 0.0 (average 0.035) → `failed`.
  - `test_average_rule_one_moderate_dip_passes`: drops of 0.05 and 0.0 (average 0.025) → `ok`.
  - `test_average_rule_applies_to_coverage`: coverage drops of 0.04 and 0.03, faithfulness equal → `failed`.
  - `test_average_rule_missing_score_fails_closed`: the rerun's new `Scores` lacks one valid id → `["missing-score"]`.
  - Update `test_dip_reruns_once_and_blocks_only_if_worse_twice` to the new rule: rename it `test_dip_reruns_once_and_blocks_on_the_average`, and keep the "rerun called at most once" assertion.
  - The Agent tests (`test_agent_one_task_dip_never_blocks`, `test_agent_two_task_dip_twice_blocks`) stay as they are and must still pass.
- [ ] **Step 2: Run the tests and see them fail.** `uv run pytest tests/corpus/test_decide.py -v`. Expected: the new `average_rule` tests FAIL.
- [ ] **Step 3: Implement `_blocked`** and switch `decide` over to it. Rewrite the docstring's "Dip rule" paragraph to say that faithfulness and coverage are compared on the **average of the two side-by-side runs** (founder, 8 Dec 2026, #109), and that the Agent rule is unchanged.
- [ ] **Step 4: Run the tests and see them pass.** `uv run pytest tests/corpus/test_decide.py -v`. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "decide: block on the average of the two side-by-side runs (#109, rule C)"`

### Task 3: Wire `rag_asks` into the refresh, raise the call limit

**Files:**
- Modify: `corpus/config.py` (add `rag_asks: int = 3` next to the gate numbers; `max_model_calls = 1700` with the new working comment)
- Modify: `corpus/stages/evaluate.py` (`score()` passes `asks=cfg.rag_asks` to `rag_run`; `details["rag_asks"] = cfg.rag_asks`; update the module docstring's `details` list)
- Test: `tests/corpus/test_evaluate.py`, `tests/corpus/test_manifest.py:73`, `tests/corpus/test_decide.py`

**Interfaces:**
- Consumes: `run_rag.run(..., asks=...)` from Task 1.
- Produces: `RefreshConfig.rag_asks: int = 3`, and `evaluate` manifest details gain `"rag_asks": int`.

- [ ] **Step 1: Write the failing tests.**
  - `test_evaluate_passes_rag_asks`: the world's fake `rag_run` records its `asks` keyword. Assert that it is 3 for every call, and that `manifest.details["rag_asks"] == 3`. Make the fake accept `asks` wherever `test_evaluate.py` defines `rag` fakes.
  - Change `test_manifest.py:73` to expect `(1700, 5.00, 4_500_000)`.
  - `test_adapter_reads_a_manifest_without_rag_asks` in `test_decide.py`: an `evaluate` manifest without the key still decides `ok`.
- [ ] **Step 2: Run the tests and see them fail.** `uv run pytest tests/corpus/test_evaluate.py tests/corpus/test_manifest.py tests/corpus/test_decide.py -q`. Expected: FAIL on `rag_asks` and on 1700.
- [ ] **Step 3: Implement** the config fields and the evaluate wiring.
- [ ] **Step 4: Check the spend limit.** Work out the worst case: judge calls 4 scorings × 12 questions × 3 asks × 4 ≈ 576, at `USD_PER_JUDGE_CALL` ($0.003), is about $1.73. Add the categoriser's measured $0.42 share and the answers' `cost_usd`. If the total stays under $5.00, leave `max_spend_usd` as it is and write the sum in the config comment. Otherwise raise it to the next whole dollar above the sum and say so in the pull request.
- [ ] **Step 5: Run the full check.** `uv run ruff check . && scripts/export_constraints.sh --check && uv run pytest`. Expected: all pass, coverage ≥ 90%.
- [ ] **Step 6: Commit.** `git commit -m "Refresh: ask 3 times per question; call limit 1,700 (#109)"`

### Task 4: Records and handover

**Files:**
- Modify: `docs/production-decisions.md` (one row)
- Modify: `wiki/corpus-refresh.md` (the gate rule, the asks, the 8 Dec measurement, the new limits)
- Modify: `wiki/log.md` (entry, newest first)
- Modify: `docs/planning/status.md` (#109 done; "Before Part 3" list; record that #107 and #108 merged on 8 Dec)
- Modify: `evaluations/` docs or `docs/evaluation-strategy.md` where they describe one ask per question (pre-flight)

- [ ] **Step 1: Pre-flight search.** `grep -rn -iE "both runs|worse on \*\*both|122 per scoring|max_model_calls|1,000 calls|1000 calls|dip_rag_max|0\.03" docs wiki corpus evaluations scripts --include='*.md' --include='*.py'`. Fix every statement this change makes stale. Leave history lines in `wiki/log.md` and in dated "Done" entries as they are.
- [ ] **Step 2: Decision row** in `docs/production-decisions.md`, with the founder's words: "Measure first (Recommended)", "Ask 3 + widen the margin", and "C: average, 0.03 (Recommended)" (8 Dec 2026). Give the reason: a false block keeps the live corpus one more month, while a missed drop puts a worse corpus live. Include the measurement: judge share 49%, spreads 0.022 and 0.033.
- [ ] **Step 3: Wiki and status.** Update `wiki/corpus-refresh.md` and add the `wiki/log.md` entry ("Pages touched"). In the status file, remove #109 from "Before Part 3" and mark it done in this pull request.
- [ ] **Step 4: Run the full check.** Same command as Task 3 Step 5. Expected: pass.
- [ ] **Step 5: Commit.** `git commit -m "Docs: #109 decision, gate rule C, measurement, status"`
