"""The decomposed LLM judge, in three versions of the same rubric.

The same answer and retrieval quality question is asked three ways so the evolution of the measurement
instrument stays visible, with score deltas on the same questions:

  v1  holistic   -- one prompt, 1-5 scores for faithfulness and completeness. Fast, but inflates: the model
                   rewards fluent answers it cannot ground.
  v2  decomposed -- extract atomic claims from the answer (contexts hidden, to avoid confirmation bias), then
                   verify each claim against the retrieved contexts, requiring a VERBATIM quote to count as
                   supported. Completeness = reference criteria satisfied. Catches inflation but is too
                   strict on paraphrases.
  v3  calibrated -- v2 plus claim-granularity guidance (15-30 claims, code blocks kept whole), explicit
                   paraphrase tolerance (a faithful semantic paraphrase counts as supported, with the
                   supporting quote) and meta/hedging exclusion. ``judge_retrieval`` adds contextual
                   precision (Average Precision over the top k) and claim-based contextual recall.

Faithfulness and completeness are normalised to [0, 1] in every version, so v1, v2 and v3 are directly
comparable. Each prompt goes out with a JSON Schema for its reply (``SCHEMAS``), and a verdict counts once per
numbered claim or criterion (``_ask_each``). The judge model is the ``judge_model`` setting (``JUDGE_MODEL``); every
result records it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from app.config import get_settings
from app.prompts.templates import CONTEXT_IS_QUOTED

from . import eval_common as ec

PAUSE = 2.0

# The model call is threaded through every judge function, so tests drive the same rubric with a fake. It gets the
# prompt and the JSON Schema its reply must follow.
CallFn = Callable[[str, dict[str, Any]], Any]


def _object(**properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False,
    }


def _array(items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": items}


_TEXT, _INT, _BOOL = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
_VERDICT = {"type": "string", "enum": ["supported", "unsupported"]}
# The reply shapes the prompts ask for, by prompt. claims, verifications, criteria and checks are the ones the judge
# was tested with on 28 Dec 2026 (evaluations/eval_results/judge_comparison.json).
SCHEMAS: dict[str, dict[str, Any]] = {
    "holistic": _object(faithfulness=_INT, completeness=_INT, overall=_INT, reasoning=_TEXT),
    "claims": _object(claims=_array(_TEXT)),
    "verifications": _object(verifications=_array(_object(claim_num=_INT, verdict=_VERDICT, quote=_TEXT))),
    "criteria": _object(criteria=_array(_TEXT)),
    "checks": _object(checks=_array(_object(criterion_num=_INT, satisfied=_BOOL))),
    "contexts": _object(contexts=_array(_object(rank=_INT, relevant=_BOOL, context_quote=_TEXT, answer_quote=_TEXT))),
    "attributions": _object(attributions=_array(_object(claim_num=_INT, attributed=_BOOL, context_rank=_INT))),
}


def _as_list(resp: Any, key: str) -> list[Any]:
    """Extract a list from a judge response that may be ``{key: [...]}`` or a bare ``[...]``.

    A judge without a schema can return a top-level array instead of the requested object; tolerate both so one
    stray response does not abort a run.
    """
    if isinstance(resp, dict):
        val = resp.get(key, [])
        return val if isinstance(val, list) else []
    if isinstance(resp, list):
        return resp
    return []


VERDICT_ASKS = 2


def _ask_each(call: CallFn, prompt: str, key: str, number: str, count: int, yes: Callable[[Any], bool]) -> tuple[Any, int]:
    """The judge's rows for ``count`` numbered items, and how many items got a yes.

    A schema cannot demand exactly one row per item, so a reply that repeats, skips or invents a number is asked for
    once more. If the second reply is no better, an item counts only when it has a row and all its rows say yes: such a
    reply can lower a score but never raise it, and no score passes 1.
    """
    rows: list[Any] = []
    for _ in range(VERDICT_ASKS):
        rows = _as_list(call(prompt, SCHEMAS[key]), key)
        if sorted(int(row.get(number, 0)) for row in rows) == list(range(1, count + 1)):
            break
    said = {i: [yes(row) for row in rows if int(row.get(number, 0)) == i] for i in range(1, count + 1)}
    return rows, sum(1 for answers in said.values() if answers and all(answers))


def _resolve(call: CallFn | None, judge_model: str | None) -> tuple[CallFn, str]:
    """The judge model (the setting unless given) and the call that asks it."""
    model = judge_model or get_settings().judge_model
    return call or (lambda prompt, schema: ec.call_judge_json(prompt, model, schema)), model


# -- Prompt builders ---------------------------------------------------------
def _contexts_block(contexts: list[str], k: int = 10) -> str:
    return "\n\n".join(f"[CONTEXT {i + 1}]\n{c}" for i, c in enumerate(contexts[:k]))


def prompt_holistic(question: str, answer: str, reference: str, contexts: list[str]) -> str:
    return f"""You are grading a RAG system's answer. Read the question, the generated answer, the reference answer, and the retrieved contexts, then score holistically.

QUESTION:
{question}

GENERATED ANSWER:
{answer}

REFERENCE ANSWER:
{reference}

{CONTEXT_IS_QUOTED}

RETRIEVED CONTEXTS:
{_contexts_block(contexts)}

Score on a 1-5 scale (5 = best):
- faithfulness: is the generated answer grounded in the retrieved contexts (no invented facts)?
- completeness: does it cover what the reference answer covers?

Return JSON:
{{"faithfulness": <1-5>, "completeness": <1-5>, "overall": <1-5>, "reasoning": "<2-3 sentences>"}}"""


def prompt_extract_claims(answer: str, calibrated: bool) -> str:
    guidance = ""
    if calibrated:
        guidance = """
GRANULARITY:
- Aim for 15-30 atomic claims. If you exceed 30 you are too granular -- merge related claims.
- Treat a code example as ONE claim; do not split code line-by-line.
- Do not make a separate claim per list item unless each is substantively different.
EXCLUDE: transitions, hedging ("it depends"), and meta-statements ("as shown above")."""
    return f"""You are a claim extractor. Break the answer below into atomic, independently checkable factual claims. Do NOT add information or judge correctness.{guidance}

ANSWER:
{answer}

Return JSON: {{"claims": ["<claim 1>", "<claim 2>", ...]}}"""


def prompt_verify_claims(claims: list[str], contexts: list[str], calibrated: bool) -> str:
    numbered = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(claims))
    if calibrated:
        rule = """SUPPORTED means the claim is stated OR faithfully paraphrased in at least one context.
- A correct semantic paraphrase counts as supported even if wording differs; cite the closest supporting quote.
- UNSUPPORTED means no context states or implies the claim."""
    else:
        rule = """SUPPORTED means the claim is stated in at least one context AND you can give a verbatim quote (5-30 words) copied exactly from a context. If you cannot copy an exact quote, the verdict MUST be unsupported."""
    return f"""You are a claim verifier. For each claim decide if the RETRIEVED CONTEXTS support it.

{rule}

CLAIMS:
{numbered}

{CONTEXT_IS_QUOTED}

RETRIEVED CONTEXTS:
{_contexts_block(contexts)}

Return JSON: {{"verifications": [{{"claim_num": <int>, "verdict": "supported"|"unsupported", "quote": "<supporting quote or empty>"}}]}}"""


def prompt_extract_criteria(reference: str) -> str:
    return f"""Extract the key points a complete answer to this reference must cover. Each criterion is one essential fact or step.

REFERENCE ANSWER:
{reference}

Return JSON: {{"criteria": ["<criterion 1>", "<criterion 2>", ...]}}"""


def prompt_check_criteria(criteria: list[str], answer: str) -> str:
    numbered = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(criteria))
    return f"""For each criterion, decide whether the GENERATED ANSWER satisfies it (covers that point).

CRITERIA:
{numbered}

GENERATED ANSWER:
{answer}

Return JSON: {{"checks": [{{"criterion_num": <int>, "satisfied": true|false}}]}}"""


def prompt_retrieval_precision(question: str, reference: str, contexts: list[str]) -> str:
    return f"""Judge retrieval precision. For EACH retrieved context, decide whether it contains information that appears in (or directly supports) the reference answer to the question.

QUESTION:
{question}

REFERENCE ANSWER:
{reference}

{CONTEXT_IS_QUOTED}

RETRIEVED CONTEXTS:
{_contexts_block(contexts)}

For each context give a binary verdict with a short context quote and the matching answer quote when relevant.
Return JSON: {{"contexts": [{{"rank": <int>, "relevant": true|false, "context_quote": "<...>", "answer_quote": "<...>"}}]}}"""


def prompt_retrieval_recall(ref_claims: list[str], contexts: list[str]) -> str:
    numbered = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(ref_claims))
    return f"""For each reference-answer claim, decide whether it is attributable to ANY retrieved context.

REFERENCE CLAIMS:
{numbered}

{CONTEXT_IS_QUOTED}

RETRIEVED CONTEXTS:
{_contexts_block(contexts)}

Return JSON: {{"attributions": [{{"claim_num": <int>, "attributed": true|false, "context_rank": <int or 0>}}]}}"""


# -- Judge runners -----------------------------------------------------------
def judge_answer(
    version: str,
    question: str,
    answer: str,
    reference: str,
    contexts: list[str],
    *,
    call: CallFn | None = None,
    judge_model: str | None = None,
) -> dict[str, Any]:
    call, model = _resolve(call, judge_model)
    if version == "v1":
        out = call(prompt_holistic(question, answer, reference, contexts), SCHEMAS["holistic"])
        f = float(out.get("faithfulness", 0)) / 5.0
        c = float(out.get("completeness", 0)) / 5.0
        return {
            "judge_model": model,
            "faithfulness": round(f, 3),
            "completeness": round(c, 3),
            "detail": {"holistic": out},
        }

    calibrated = version == "v3"
    # faithfulness via claim extraction + verification
    claims = _as_list(call(prompt_extract_claims(answer, calibrated), SCHEMAS["claims"]), "claims")
    time.sleep(PAUSE)
    if claims:
        verifs, supported = _ask_each(
            call, prompt_verify_claims(claims, contexts, calibrated), "verifications", "claim_num", len(claims),
            lambda row: str(row.get("verdict", "")).lower() == "supported",
        )
        faithfulness = supported / len(claims)
    else:
        verifs, supported, faithfulness = [], 0, 0.0
    time.sleep(PAUSE)
    # completeness via reference criteria
    criteria = _as_list(call(prompt_extract_criteria(reference), SCHEMAS["criteria"]), "criteria")
    time.sleep(PAUSE)
    if criteria:
        checks, satisfied = _ask_each(
            call, prompt_check_criteria(criteria, answer), "checks", "criterion_num", len(criteria),
            lambda row: bool(row.get("satisfied")),
        )
        completeness = satisfied / len(criteria)
    else:
        checks, satisfied, completeness = [], 0, 0.0
    return {
        "judge_model": model,
        "faithfulness": round(faithfulness, 3),
        "completeness": round(completeness, 3),
        "detail": {
            "n_claims": len(claims),
            "n_supported": supported,
            "n_criteria": len(criteria),
            "n_satisfied": satisfied,
            "claims": claims,
            "verifications": verifs,
            "criteria": criteria,
            "checks": checks,
        },
    }


def judge_retrieval(
    question: str,
    reference: str,
    contexts: list[str],
    *,
    call: CallFn | None = None,
    judge_model: str | None = None,
) -> dict[str, Any]:
    """Contextual precision (Average Precision) + claim-based recall (v3 only)."""
    call, model = _resolve(call, judge_model)
    prec = _as_list(call(prompt_retrieval_precision(question, reference, contexts), SCHEMAS["contexts"]), "contexts")
    time.sleep(PAUSE)
    # Average Precision over the ranked list
    flags = []
    for i in range(min(len(contexts), 10)):
        match = next((c for c in prec if int(c.get("rank", -1)) == i + 1), None)
        flags.append(1 if (match and match.get("relevant")) else 0)
    ap, hits = 0.0, 0
    for i, f in enumerate(flags):
        if f:
            hits += 1
            ap += hits / (i + 1)
    contextual_precision_ap = ap / hits if hits else 0.0

    ref_claims = _as_list(call(prompt_extract_criteria(reference), SCHEMAS["criteria"]), "criteria")
    time.sleep(PAUSE)
    if ref_claims:
        _, attributed = _ask_each(
            call, prompt_retrieval_recall(ref_claims, contexts), "attributions", "claim_num", len(ref_claims),
            lambda row: bool(row.get("attributed")),
        )
        contextual_recall = attributed / len(ref_claims)
    else:
        attributed, contextual_recall = 0, 0.0
    return {
        "judge_model": model,
        "contextual_precision_ap": round(contextual_precision_ap, 3),
        "contextual_recall": round(contextual_recall, 3),
        "detail": {"precision_flags": flags, "n_ref_claims": len(ref_claims), "n_attributed": attributed},
    }
