"""Production parity eval (AC4.1): the golden questions through a running backend's POST /query, cache off.

A thin wrapper over ``evaluations.run_rag`` (the same code the monthly corpus refresh runs against the published
images). Start the backend first (``uv run uvicorn app.main:app`` or a container) and point this at it. Faithfulness
is the v3 decomposed Claude judge (the ``judge_model`` setting) and answer coverage the deterministic Voyage
rerank metric, the instruments that produced the baseline. The reference answers are private: set
``FASTPILOT_GOLDEN_FULL`` to the full golden file. Gate (AC4.1): both >= 0.90. Writes
``evaluations/eval_results/production_parity.json``; exits non-zero below the gate.

Usage (from the repo root; the backend is running, ideally started with ``OPIK_API_KEY=``):
    uv run python scripts/05_run_rag_eval.py [--base-url http://localhost:8000]
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import _bootstrap  # noqa: F401  (repo on path, telemetry off)

from app.config import get_settings  # noqa: E402
from evaluations import golden as golden_set  # noqa: E402
from evaluations import run_rag  # noqa: E402
from evaluations.instruments import eval_common as ec  # noqa: E402
from evaluations.parity import baseline_delta  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "evaluations" / "eval_results" / "production_parity.json"
BASELINE = {"faithfulness": 0.952, "answer_coverage": 0.941}
BASELINE_JUDGE_MODEL = "gemini-2.5-flash"  # the judge that scored BASELINE
GATE = 0.90


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default=os.environ.get("FASTPILOT_EVAL_URL", "http://localhost:8000"))
    parser.add_argument("--asks", type=int, default=1, help="asks per question, averaged (the refresh uses 3)")
    parser.add_argument("--workers", type=int, default=1, help="asks scored at the same time (the refresh uses 4)")
    args = parser.parse_args(argv)
    ec.load_environment(require=["ANTHROPIC_API_KEY", "VOYAGE_API_KEY"])
    gold = golden_set.load_with_env_full()
    golden_set.reference_answers(gold)  # stops here, clearly, without the full file
    settings = get_settings()
    ids = [q["id"] for q in gold.questions]
    print(f"Asking {len(ids)} golden questions at {args.base_url} (cache off, {args.asks} ask(s) each)…")
    result = run_rag.run(
        gold, valid_ids=ids, base_url=args.base_url, judge_model=settings.judge_model, budget=run_rag.NoBudget(),
        asks=args.asks, workers=args.workers,
    )
    agg = run_rag.aggregate(result)
    delta = baseline_delta(agg, BASELINE, BASELINE_JUDGE_MODEL, settings.judge_model)
    summary = {
        "method": "production_parity: v3 decomposed judge + Voyage semantic, via POST /query (cache off)",
        "n": len(ids),
        "asks": args.asks,
        "workers": args.workers,
        "model": settings.llm_model,
        "fallback_model": settings.llm_fallback_model,
        "judge_model": settings.judge_model,
        "baseline_judge_model": BASELINE_JUDGE_MODEL,
        "voyage_embed_model": settings.voyage_embed_model,
        "rerank_model": settings.voyage_rerank_model,
        "golden_sha256": gold.sha256,
        "collection": result.collection,
        "baseline_offline_t1b": BASELINE,
        "gate": GATE,
        "aggregate": agg,
        "delta_vs_baseline": delta,
        "per_question": [{"question_id": q, **s.to_dict()} for q, s in result.per_question.items()],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(summary, indent=2))

    print("\n" + "=" * 64)
    for k in ("faithfulness", "answer_coverage"):
        d = delta[k] if isinstance(delta[k], str) else f"{delta[k]:+.3f}"
        print(f"  {k:<16}: {agg[k]:.3f}   baseline {BASELINE[k]}   Δ {d}   gate {GATE}")
    print("=" * 64)
    ok = agg["faithfulness"] >= GATE and agg["answer_coverage"] >= GATE
    print("  PASS" if ok else "  FAIL — explain the delta honestly in production-decisions.md")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
