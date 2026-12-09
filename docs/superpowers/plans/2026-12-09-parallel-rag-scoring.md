# Parallel RAG Scoring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Score up to N RAG asks at the same time, so one refresh scoring run takes about 15 to 20 minutes instead of 57 to 64, then set the Part 3 timeout from a measured run.

**Architecture:** `evaluations.run_rag.run` gains `workers: int = 1`. Each ask (answer, judge, coverage) becomes one unit of work; with `workers == 1` the asks run in a plain loop exactly as today, with more they go through a `concurrent.futures.ThreadPoolExecutor`. `corpus.budget.Budget.charge` takes a lock. The refresh passes a new `RefreshConfig.rag_workers` (default 4).

**Tech Stack:** Python 3.11+ standard library (`concurrent.futures`, `threading`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-09-parallel-rag-scoring-design.md`

## Global Constraints

- `workers=1` behaves exactly as today: same calls, same order, same errors. The by-hand scripts default to 1.
- Every ask makes exactly today's calls; no change to the judge's prompts, steps or `PAUSE`.
- Results are built in `valid_ids` order; `per_ask[qid]` keeps ask order.
- The first error stops the run: asks not yet started never start, running asks finish, that first error is raised.
- Agent scoring is out of scope.
- Default suite stays hermetic. The CI check, run before every push: `uv run --frozen ruff check . && scripts/export_constraints.sh --check && uv run --frozen pytest --cov=app --cov=runner --cov=corpus --cov=evaluations --cov-fail-under=90`.
- No `Co-Authored-By` or "generated with" lines in commits or the pull request.

## Review Focus

1. A `BudgetExceeded` raised by one thread while others are mid-ask: only the first error is raised, and no ask starts after it → Task 2, `test_a_stop_starts_no_new_ask`.
2. Two threads charging at the same moment: totals exact, and the lock is released when `charge` raises → Task 1, both tests.
3. `workers` below 1 → `ValueError`, like `asks` → Task 2, `test_workers_must_be_at_least_one`.
4. The default coverage function shares one Voyage client across threads; give each thread its own client (`threading.local`) → Task 2, `test_default_coverage_gives_each_thread_its_own_client`.
5. An answer that does not count under `workers > 1` still gets its one retry, then raises `EvaluationContaminated` with the id only → Task 2, `test_parallel_run_matches_the_serial_run` covers the retry; the existing contamination test runs at `workers=4` too (parametrise it).

---

### Task 1: A thread-safe spend counter

**Files:**
- Modify: `corpus/budget.py:29-60` (`Budget`)
- Test: `tests/corpus/test_budget.py` (create; there is no budget test file yet)

**Interfaces:**
- Produces: `Budget.charge(...)`, `Budget.seed(...)` and `Budget.spent()` safe to call from several threads.

- [ ] **Step 1: Write the failing tests**

```python
def test_charges_from_many_threads_are_all_counted(cfg):
    budget = Budget(dataclasses.replace(cfg, max_model_calls=10**9))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: [budget.charge(model_calls=1) for _ in range(2_000)], range(8)))
    assert budget.spent()["model_calls"] == 16_000

def test_a_charge_that_crosses_the_limit_releases_the_lock(cfg):
    budget = Budget(dataclasses.replace(cfg, max_model_calls=1))
    with pytest.raises(BudgetExceeded):
        budget.charge(model_calls=2)
    t = threading.Thread(target=lambda: pytest.raises(BudgetExceeded, budget.charge, model_calls=1)); t.start(); t.join(5)
    assert not t.is_alive()
```

The first test can pass by luck without a lock; make it reliable by patching `sys.setswitchinterval(1e-6)` for the test (restore after). Build settings with a local fixture `cfg(tmp_path) -> RefreshConfig(work_dir=tmp_path, run_id="run-1")`, as `tests/corpus/test_evaluate.py:41` does.

- [ ] **Step 2:** `uv run pytest tests/corpus/test_budget.py -v`. Expected: the many-threads test FAILS (count below 16,000).
- [ ] **Step 3:** Add `self._lock = threading.Lock()` in `__init__`; wrap the bodies of `charge`, `seed` and `spent` in `with self._lock:`. `spent()` returns a copy.
- [ ] **Step 4:** `uv run pytest tests/corpus/test_budget.py tests/corpus -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Budget: count charges from several threads correctly (#118)"`.

### Task 2: Score several asks at once

**Files:**
- Modify: `evaluations/run_rag.py` (`_default_coverage`, `run`)
- Modify: `corpus/config.py:107` (add `rag_workers`), `corpus/stages/evaluate.py:194-196` (pass it)
- Modify: `scripts/05_run_rag_eval.py` (`--workers`, default 1; record `workers` in the summary)
- Test: `tests/corpus/test_evaluate.py` (next to `test_rag_run_charges_the_budget`)

**Interfaces:**
- Consumes: Task 1's thread-safe `Budget`.
- Produces: `run_rag.run(golden, *, valid_ids, base_url, judge_model, budget, post=None, judge=None, coverage=None, asks=1, workers=1) -> RagResult`; `RefreshConfig.rag_workers: int = 4`.

- [ ] **Step 1: Write the failing tests** (reuse `Backend`, `rag_kwargs`, `golden()`, `IDS`)

```python
def test_parallel_run_matches_the_serial_run(cfg):
    # a fake judge whose score depends on question and ask, with random sleeps (0-20 ms) so threads interleave;
    # one question gets one bad first answer (bad={"question q2": "cache_hit"})
    serial = run_rag.run(..., asks=3, workers=1)
    parallel = run_rag.run(..., asks=3, workers=4)
    assert parallel.per_question == serial.per_question
    assert parallel.per_ask == serial.per_ask            # ask order kept
    assert list(parallel.per_question) == IDS            # valid_ids order kept
    assert parallel.collection == serial.collection

def test_asks_really_run_at_the_same_time(cfg):
    # the fake judge records the most threads inside it at once (a counter under a lock, 50 ms sleep)
    run_rag.run(..., asks=3, workers=4)
    assert peak == 4

def test_a_stop_starts_no_new_ask(cfg):
    # fake judge: raises BudgetExceeded on its 3rd call; counts the asks that reached the backend
    with pytest.raises(BudgetExceeded):
        run_rag.run(..., asks=3, workers=4)
    assert asked <= 3 + 3   # the asks running when it tripped, plus at most workers - 1 more already started

def test_workers_must_be_at_least_one(cfg):
    with pytest.raises(ValueError, match="workers"):
        run_rag.run(..., workers=0)

def test_default_coverage_gives_each_thread_its_own_client(monkeypatch):
    # patch ec.voyage_client to return a new object() per call and greedy_match_fraction to record id(client)
    # call the coverage function from 3 threads: 3 distinct clients; twice from one thread: the same client

def test_the_refresh_scores_with_its_configured_workers(cfg):
    # through evaluate.run with a recording rag_run: kwargs["workers"] == cfg.rag_workers == 4
```

Parametrise `test_contaminated_answers_never_scored` over `workers` in `(1, 4)`; for `workers=4` drop the `len(judged) == 1` line (other questions may already be judged) and keep the id-only message check.

- [ ] **Step 2:** `uv run pytest tests/corpus/test_evaluate.py -q`. Expected: the new tests FAIL (`unexpected keyword argument 'workers'`).
- [ ] **Step 3: Implement.**
  - Move one ask's body (the two-attempt answer loop, judge, coverage) into a local `score_ask(qid: str) -> tuple[QScore, str]` (the score and the answer's collection).
  - `workers == 1`: loop over `valid_ids` × `asks` in order and call it, as today.
  - `workers > 1`: submit every (qid, ask number) in that order to `ThreadPoolExecutor(max_workers=workers)`; read results with `as_completed`; on the first exception call `pool.shutdown(wait=True, cancel_futures=True)` and re-raise it. Store each result under `(qid, ask)`, then build `per_ask`, `per_question` (via `_mean`) and the collection set in `valid_ids` and ask order.
  - `_default_coverage`: hold the client in a `threading.local()`; create it on first use in each thread.
  - Validate `workers >= 1` next to the `asks` check. Update the docstring: one line on `workers`.
  - `RefreshConfig`: `rag_workers: int = 4` under `rag_asks`, with a comment: "asks scored at once (founder, 9 Dec 2026: 'Faster scoring generally'); re-check against the measured run".
  - `evaluate.py`: pass `workers=cfg.rag_workers`.
  - `scripts/05_run_rag_eval.py`: `--workers` (int, default 1, help "asks scored at once (the refresh uses 4)"); pass it; add `"workers"` to the summary.
- [ ] **Step 4:** `uv run pytest -q && uv run ruff check .`. Expected: all pass, coverage at or above 90%.
- [ ] **Step 5:** Commit: `git commit -m "Score several RAG asks at once in the refresh (#118)"`.

### Task 3: Measure, set the timeout, update the docs

**Files:**
- Modify: `docs/superpowers/plans/2026-11-24-corpus-refresh.md:329,339`, `wiki/corpus-refresh.md:168,198`, `docs/evaluation-strategy.md` (where it describes how scoring runs), `wiki/log.md`, `docs/planning/status.md`

- [ ] **Step 1: Check the rate limit.** Read Google's official Gemini API rate-limits page for the judge model and the `fastpilot-refresh` project's tier. If 4 asks at once (up to 4 judge calls in flight, plus the backend's own answer calls) could pass its requests-per-minute limit, stop and ask the founder before measuring.
- [ ] **Step 2: Measured run (founder's paid key; costs about one scoring run).** Start the local stack (Qdrant on 6333 and 6334, the backend on the 4,241-point snapshot). Run `OPIK_API_KEY= uv run python scripts/05_run_rag_eval.py --asks 3 --workers 4` with the key from `~/.config/fastpilot/eval.env`. Record: wall time, model calls, 429 retries (count the retry log lines), faithfulness and coverage against the 8 Dec run. Expected: about 15 to 20 minutes; scores within the #109 noise (0.03 on the average).
- [ ] **Step 3: Work out the timeout.** Worst case = check-changes to index (about 11 min) + 4 × (measured RAG scoring + Agent scoring at about 14 min). `timeout-minutes` = 2 × the worst case, at least 120, rounded up to 10. If it is over 350, stop and ask the founder.
- [ ] **Step 4: Update the docs.** Replace the "re-derive it before this task (#118)" notes in the plan (lines 329 and 339) and in `wiki/corpus-refresh.md` (lines 168 and 198) with the measured figures, the new timeout and the founder's choices with their words ("(c) Parallel judge calls"; "Faster scoring generally"; "B: several asks at once (Recommended)"). Note in `wiki/corpus-refresh.md` what changed. Add the `workers` setting to `docs/evaluation-strategy.md` where it describes a scoring run. Add a `wiki/log.md` entry (newest first). Update `docs/planning/status.md`: #118 decided, the next step is planning Part 3. Search the repository for "#118", "120 minutes", "330" and "57 to 64" and fix anything now stale.
- [ ] **Step 5:** `uv run pytest -q && uv run ruff check .`, then commit: `git commit -m "Part 3 timeout from the measured parallel run; close #118"`. The pull request body says "Closes #118".
