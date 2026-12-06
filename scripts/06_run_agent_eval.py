"""Agent mode evaluation (Phase 4 gate): the golden tasks through a running backend's POST /agent/stream.

A thin wrapper over ``evaluations.run_agent`` (the same code the monthly corpus refresh runs against the
published images). Start the backend first (with the code runner, ``EXECUTOR_MODE=runner``, or the local executor)
and point this at it. Reports success WITH self-correction (the agent's final verdict) and WITHOUT it (whether
attempt 1 already passed); the difference is the self-correction result (augmentation-decisions.md). Exits
non-zero below the 0.80 gate and writes ``evaluations/eval_results/agent_eval.json``.

Usage (from the repo root; the backend is running, ideally started with ``OPIK_API_KEY=``):
    uv run python scripts/06_run_agent_eval.py [--base-url http://localhost:8000]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import _bootstrap  # noqa: F401

from evaluations import run_agent  # noqa: E402
from evaluations.run_rag import NoBudget  # noqa: E402

_SUBMISSION = Path(__file__).resolve().parent.parent
TASKS = _SUBMISSION / "evaluations" / "agent_tasks.json"
OUT_DIR = _SUBMISSION / "evaluations" / "eval_results"
GATE = 0.80


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default=os.environ.get("FASTPILOT_EVAL_URL", "http://localhost:8000"))
    args = parser.parse_args(argv)
    tasks = json.loads(TASKS.read_text())
    result = run_agent.run(tasks, base_url=args.base_url, budget=NoBudget())
    results = []
    for t in tasks:
        r = result.per_task[t["id"]]
        results.append(
            {"id": t["id"], "concept": t["concept"], "first_attempt_ok": r.first_attempt_ok, "success": r.success,
             "attempts": r.attempts}
        )
        flag = "PASS" if r.success else "FAIL"
        print(f"  {flag}  {t['id']:<20} attempts={r.attempts} first_try={r.first_attempt_ok}")

    rates = run_agent.success_rates(result)
    on, off = rates["success_with_correction"], rates["success_first_attempt_only"]
    summary = {"n": len(results), **rates, "results": results}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "agent_eval.json").write_text(json.dumps(summary, indent=2))

    print("\n" + "=" * 60)
    print(f"  with self-correction : {on:.0%}")
    print(f"  first attempt only   : {off:.0%}")
    print(f"  self-correction gain : {on - off:+.0%}  (this is the augmentation result)")
    print("=" * 60)
    if on < GATE:
        print(f"  FAIL — below the {GATE:.0%} gate.")
        return 1
    print("  PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
