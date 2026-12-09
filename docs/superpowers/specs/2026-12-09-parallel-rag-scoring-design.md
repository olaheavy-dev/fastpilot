# Parallel RAG scoring: several asks at once

**Date:** 9 Dec 2026 · **Issue:** #118 (Part 3 timeout) · **Size:** small change

## Why

One RAG scoring run takes about 57 to 64 minutes (measured 8 Dec 2026): 12 golden questions × 3 asks = 36 asks, one after
another, about 84 s per ask, most of it the judge's four Gemini calls in a row. The refresh's worst case is
4 scoring runs, about 245 to 275 minutes, against GitHub's 360-minute job limit, so the plan's rule "timeout =
2× the wall time" cannot fit.

Founder's choices, 9 Dec 2026:
- Timeout option: "(c) Parallel judge calls" (over a 330-minute timeout and over scoring the two corpora at once).
- Reason: "Faster scoring generally": quicker scoring for its own sake, by hand and in CI, not only to fit the limit.
- Approach: "B: several asks at once (Recommended)".

## Goals, non-goals, anti-goals

- **Goal:** a scoring run of about 15 to 20 minutes, so the worst case is about 90 minutes and the 2× rule fits again.
- **Goal:** the same scores as today, within the noise measured in #109. Every ask makes exactly today's calls.
- **Non-goal:** Agent scoring (6.7 to 14 minutes; leave it as it is). Changing the judge's prompts or steps.
- **Anti-goal:** any change to what a score means (for example, criteria pulled once per question). That would
  break comparison with the #109 measurements and the gate's margin.
- **Anti-goal:** a spend counter that counts wrong, or a run that keeps spending after a stop.

## Approaches

| | What | Speed-up | Trade-off |
|---|---|---|---|
| A | The judge's two chains (claims; criteria) at once inside one ask | about 1.7× | Smallest change; the 2× rule still does not fit |
| **B (chosen)** | A thread pool scores several asks at once; each ask unchanged | about 3.5 to 4× | Thread-safe budget, clean stop, 4 requests at once to the backend under evaluation |
| C | A and B together | most | Up to 8 Gemini calls at once: more 429 retries, harder to reason about |

Dropped: pulling criteria once per question (changes what a score means).

## Design

- `run_rag.run(..., workers: int = 1)`. With `workers=1` it behaves exactly as today. The refresh passes
  `cfg.rag_workers`, a new `RefreshConfig` field, default **4** (agent's call; re-check after the measured run).
- **Unit of work:** one ask (question + ask number): answer, judge, coverage. Up to `workers` asks run at once
  in a `concurrent.futures.ThreadPoolExecutor`. Each ask keeps its own two-attempt retry for an answer that does
  not count.
- **Order:** results are gathered by question id and ask number, then built in `valid_ids` order, so
  `per_question`, `per_ask` and the report read the same as a one-at-a-time run.
- **Budget:** `corpus.budget.Budget.charge` gets a lock, so threads that add at the same moment never lose a
  count and the limit check sees the true total.
- **Stopping:** the first `BudgetExceeded`, `EvaluationContaminated` or other error cancels every ask not yet
  started; asks already running finish (a thread cannot be killed mid-request); then that first error is raised
  as today. At most `workers − 1` asks finish after a stop, so the overshoot past a limit is at most about
  3 × 4 Gemini requests plus their answers. The limits already sit above the measured worst case.
- **Collection check:** unchanged, on all asks together.
- **Rate limit:** the judge already waits and retries on a 429 (`call_gemini_json`). Before choosing the default
  of 4, check the official Gemini rate-limit page for the `fastpilot-refresh` project's tier.

## Measuring and the timeout

1. Unit tests with fake answers and a fake judge: same results as `workers=1`; order kept; budget totals exact
   under threads; a stop cancels the asks not yet started and raises the first error.
2. One local scoring run at `workers=4` (paid key, `OPIK_API_KEY=` empty): record wall time, 429 retries, model
   calls, and the scores against the 8 Dec run.
3. Set the Part 3 `timeout-minutes` to 2× the measured worst case (4 scoring runs + the other stages), at least
   120. Update the plan, `wiki/corpus-refresh.md`, `docs/evaluation-strategy.md` if it describes the order, and
   the status file; close #118.

## Left to the builder

The `RefreshConfig` field name and test names; whether the by-hand script gets a `--workers` flag (default 1).
