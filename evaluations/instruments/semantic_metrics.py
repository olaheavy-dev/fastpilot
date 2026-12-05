"""Deterministic semantic retrieval metrics (Voyage rerank-2.5).

No LLM and no generation: every score comes from the same Voyage rerank-2.5 model used in production
retrieval, so the metrics are reproducible from run to run. They are the judge-independent anchor: when an LLM
judge and these metrics disagree, the deterministic signal is the tie-breaker to inspect.

Metrics per question (top-k contexts, against the golden set):
  Retrieval quality
    - contextual_relevance : 1/rank-weighted fraction of retrieved contexts scored relevant to the QUESTION
    - contextual_precision : fraction of retrieved contexts matching a golden reference context (greedy
                             best match at or above the threshold)
    - contextual_recall    : fraction of golden reference contexts that were retrieved
  Answer attribution
    - answer_coverage      : fraction of reference-answer sentences attributable to some retrieved context
    - mrr_at_k             : reciprocal rank of the first answer-supporting context
    - ndcg_at_k            : position-aware quality using graded relevance (the number of answer sentences
                             each context supports)
  Ground-truth attribution (judge-free, from the test-question metadata)
    - expected_file_hit    : did the named expected_file appear in any top-k chunk?
    - expected_source_recall: fraction of expected_sources present in the top-k chunks
"""

from __future__ import annotations

import math
from statistics import mean, pstdev
from typing import Any

from . import eval_common as ec

THRESHOLD = 0.5
K = 10


def weighted_precision(flags: list[float]) -> float:
    if not flags:
        return 0.0
    weights = [1.0 / r for r in range(1, len(flags) + 1)]
    return sum(f * w for f, w in zip(flags, weights, strict=True)) / sum(weights)


def dcg(rel: list[float]) -> float:
    if not rel:
        return 0.0
    return rel[0] + sum(r / math.log2(i + 2) for i, r in enumerate(rel[1:], start=1))


def ndcg(rel: list[float]) -> float:
    ideal = dcg(sorted(rel, reverse=True))
    return dcg(rel) / ideal if ideal > 0 else 0.0


def mrr(binary: list[float]) -> float:
    for i, b in enumerate(binary):
        if b > 0:
            return 1.0 / (i + 1)
    return 0.0


def greedy_match_fraction(client, queries: list[str], pool: list[str], threshold: float) -> tuple[float, int]:
    """Fraction of `queries` whose best match in `pool` clears the threshold."""
    if not queries or not pool:
        return 0.0, 0
    matched = 0
    for q in queries:
        score, _ = ec.best_match_score(client, q, pool)
        if score >= threshold:
            matched += 1
    return matched / len(queries), matched


def _bare_path(path: object) -> str:
    """A file path, lower case, without the corpus's ``<source>::`` prefix."""
    return str(path).strip().lower().split("::")[-1].strip("/")


def _same_file(a: str, b: str) -> bool:
    """True when one path is the other, or ends with it at a folder boundary (``x/app/a.py`` and ``app/a.py``)."""
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def evaluate_question(
    client,
    question: str,
    reference_answer: str,
    reference_contexts: list[str],
    retrieved_contexts: list[str],
    test_meta: dict[str, Any],
    retrieved_metadata: list[dict[str, Any]],
    threshold: float,
    k: int,
) -> dict[str, Any]:
    retrieved = retrieved_contexts[:k]

    # contextual_relevance -- question vs retrieved contexts
    rel_scores = ec.rerank_scores(client, question, retrieved)
    rel_flags = [1.0 if s >= threshold else 0.0 for s in rel_scores]
    contextual_relevance = weighted_precision(rel_flags)

    # contextual_precision / recall -- retrieved <-> reference contexts
    contextual_precision, _ = greedy_match_fraction(client, retrieved, reference_contexts, threshold)
    contextual_recall, _ = greedy_match_fraction(client, reference_contexts, retrieved, threshold)

    # answer_coverage -- reference-answer sentences vs retrieved contexts
    ref_sentences = ec.split_sentences(reference_answer)
    answer_coverage, n_attr = greedy_match_fraction(client, ref_sentences, retrieved, threshold)

    # graded relevance per context = # answer sentences each context supports
    graded: list[float] = []
    for ctx in retrieved:
        if not ref_sentences:
            graded.append(0.0)
            continue
        sent_scores = ec.rerank_scores(client, ctx, ref_sentences)
        graded.append(float(sum(1 for s in sent_scores if s >= threshold)))
    binary = [1.0 if g > 0 else 0.0 for g in graded]

    # ground-truth attribution from the test metadata (judge-free)
    expected_file = test_meta.get("expected_file")
    file_paths = [_bare_path(m.get("file_path", "")) for m in retrieved_metadata[:k]]
    if expected_file:
        named = [_bare_path(p) for p in str(expected_file).replace("+", " ").split() if "/" in p]
        expected_file_hit = any(_same_file(nf, fp) for nf in named for fp in file_paths if fp) if named else None
    else:
        expected_file_hit = None
    expected_sources = test_meta.get("expected_sources", []) or []
    sources_present = {str(m.get("source", "")).lower() for m in retrieved_metadata[:k]}
    expected_source_recall = (
        round(sum(1 for s in expected_sources if s.lower() in sources_present) / len(expected_sources), 3)
        if expected_sources
        else None
    )

    return {
        "contextual_relevance": round(contextual_relevance, 4),
        "contextual_precision": round(contextual_precision, 4),
        "contextual_recall": round(contextual_recall, 4),
        "answer_coverage": round(answer_coverage, 4),
        "mrr_at_k": round(mrr(binary), 4),
        "ndcg_at_k": round(ndcg(graded), 4),
        "n_answer_sentences": len(ref_sentences),
        "n_attributable": n_attr,
        "expected_file_hit": expected_file_hit,
        "expected_source_recall": expected_source_recall,
        "rel_scores": [round(s, 3) for s in rel_scores],
        "graded_relevance": graded,
    }


def aggregate(per_q: list[dict[str, Any]], field: str) -> dict[str, float]:
    vals = [q["metrics"][field] for q in per_q if isinstance(q["metrics"].get(field), (int, float))]
    if not vals:
        return {"mean": 0.0, "std": 0.0}
    return {"mean": round(mean(vals), 4), "std": round(pstdev(vals), 4)}
