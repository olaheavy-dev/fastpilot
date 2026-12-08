# Steady the refresh gate's scores (#109): design

**Date:** 8 Dec 2026 · **Issue:** #109 · **Size:** a small change · **Status:** approved by the founder, 8 Dec 2026 ("Approve (Recommended)")

## Why

The corpus refresh gate (`corpus/stages/decide.py`) compares the new corpus with the live one on faithfulness and coverage. With only 12 golden questions, the faithfulness score moves by about 0.05 between runs even when nothing changes. That is larger than the gate's 0.03 "real drop" margin. Today the gate rarely blocks an unchanged corpus, but it **misses about half of the real 0.05 drops**, so a worse corpus can go live. Part 3 schedules the refresh, so this must be fixed first.

## What we measured (8 Dec 2026)

The production backend image `sha-ae644cc` ran locally against the 4,241-point snapshot, with the v3 judge on `gemini-3.8-flash`. It answered the 12 questions 5 times, scored one set of answers 5 times, and scored each other set once.

| | Faithfulness | Spread (standard deviation) |
|---|---|---|
| Same answers, judged 5 times (judge noise only) | 0.874 – 0.927 | 0.022 |
| Fresh answers each time (answer and judge noise) | 0.859 – 0.927 | 0.033 |

- **Split:** the judge causes 49% of the noise and the changing answers cause 51%.
- **Coverage:** steady (0.932 – 0.935).
- **Most unsteady questions:** Q3 and Q12 for the judge, Q4 for the answers.
- **Judge cost:** about 4 judge calls per question.
- **Caution:** these are estimates from 5 runs.

## Approaches considered

| Approach | Real 0.05 drop caught | False block | Verdict |
|---|---|---|---|
| Judge each answer 3 times (median) | 51% | 4% | Rejected. It removes only the judge's half of the noise, for the same extra calls as asking 3 times. |
| 36 golden questions | 62% | 1.4% | Rejected for now. It works as well as asking 3 times, but needs 24 new private reference answers written and checked. |
| **Ask each question 3 times + average two runs (rule C)** | **87%** | **4.7%** | **Chosen.** |

Founder's choices, 8 Dec 2026:
- "Measure first (Recommended)".
- "Ask 3 + widen the margin".
- "C: average, 0.03 (Recommended)", meaning: average the two side-by-side runs, keep the 0.03 margin.

The reason: a false block only keeps the live corpus one more month, but a missed drop puts a worse corpus live.

## Design

1. **Ask 3 times.** `evaluations/run_rag.py` asks each valid golden question `rag_asks` times (a new `RefreshConfig` setting, default 3). Each ask gets a fresh answer, with the cache off. The judge scores each answer once, and coverage is worked out for each answer.
   - A question's score is the **mean** of its asks.
   - The existing rule for answers that do not count (`does_not_count`, ask once more, then `EvaluationContaminated`) applies to each ask.
   - The per-ask scores are kept in the result (`QScore` gains the per-ask lists, or a sibling field) so that a report can show the spread.
   - The by-hand script `scripts/05_run_rag_eval.py` keeps 1 ask unless it is given `--asks`.
2. **Gate rule C.** In `decide`, when the first side-by-side run shows any dip, the second run happens as today. The new rule: **block when the average of the two runs is lower than the live corpus by more than `dip_rag_max` (0.03)**, for faithfulness or for coverage.
   - The two runs are averaged per figure: (run 1 + run 2) / 2 for the new corpus and for the live one, then compared.
   - The Agent rule is unchanged (my call): block when 2 or more tasks are fewer on both runs.
   - The floors (`min_faithfulness` 0.80 and the others) are unchanged.
3. **Limits.** `max_model_calls` is re-derived from the new count.
   - One scoring is about 72 × 3 RAG calls plus about 50 Agent calls, so about 266.
   - The worst case is about 483 + 4 × 266 ≈ 1,550 calls; set the limit to **1,700**.
   - The comment in `corpus/config.py` shows the working.
   - The builder checks `max_spend_usd` ($5) against the same worst case, at `USD_PER_JUDGE_CALL`, and raises it only if needed.
   - Re-measure on the first Part 3 run, as already planned.
4. **Records.**
   - `docs/production-decisions.md` gains one row with the founder's three choices, in their words.
   - `wiki/corpus-refresh.md` documents the gate rule and the asks, with the 8 Dec measurement.
   - `wiki/log.md` gains an entry.
   - `docs/planning/status.md` marks #109 as done.
   - The pull request closes #109.

## Goals, non-goals, anti-goals

- **Goal:** a real 0.05 drop in faithfulness or coverage is blocked most of the time (about 87%), and an unchanged corpus is blocked rarely (about 1 refresh in 20).
- **Non-goals:**
  - no change to the judge prompt, the judge model, the temperature or the golden set;
  - no change to the Agent evaluation.
- **Anti-goal:** the gate must not get easier to pass than it is today. Rule C, with the same 0.03 margin on a steadier average, is stricter, not looser.

## Left to the builder

- The exact shape of the per-ask record.
- Whether `RagResult` keeps the per-question mean or each ask.
- Test cases: the averaging rule must block an average drop of 0.031 and pass 0.029; one run 0.07 lower and one equal (average 0.035) blocks; one run 0.05 lower and one equal (average 0.025) passes. (The first draft said "pass when only one run dips"; that contradicts rule C and was corrected before planning.)
