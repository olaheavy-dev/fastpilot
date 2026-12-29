"""Score the golden questions through a running backend's ``POST /query`` (the published image in a refresh).

Each valid golden question is asked with the cache off. An answer that does not count (``rate_limited``,
``refused`` or ``fallback_used`` true in its metadata, or no contexts) is asked once more; if it happens again
the run fails with ``EvaluationContaminated`` and the answer is never scored. Scoring uses the same
instruments as the Week-4 baseline: the v3 decomposed judge (faithfulness, completeness) and the
deterministic Voyage rerank metric (coverage), so a number here is comparable with the old ones.

``RagResult.collection`` is the collection every answer's metadata reported (``CollectionMismatch`` when they
disagree), so the caller can check that each backend answered from the collection it was asked about.
Errors carry question ids only, never question or answer text.

``workers`` asks are scored at the same time (#118); each ask makes exactly the calls it makes alone. The first
error stops the run: asks not yet started never start, asks already running finish, and that error is raised.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from typing import Any

import requests

from evaluations import golden as golden_module
from evaluations.golden import Golden

THRESHOLD = 0.5  # Voyage rerank relevance threshold (the same as the semantic metrics)
# Model calls behind one answer (classify and generate). These run inside the backend container, so their
# retries cannot be seen from here: both figures are charged per ask.
ANSWER_CALLS = 2
# Measured 28 Dec 2026 from the tokens billed, with nothing cached: gpt-6-luna, 36 golden answers ($0.125 input with the
# cache write, $0.50 output per million tokens); claude-haiku-5-5 as judge, 288 and 48 requests ($0.10 and $0.50 up to
# 100,000 input tokens), $0.0008 and $0.00095 each. Measure again when a model or its price changes.
USD_PER_ANSWER = 0.0013
USD_PER_JUDGE_CALL = 0.001  # per judge request; a retry is another request
QUERY_TIMEOUT_SECONDS = 180

Post = Callable[[str, dict], dict]
Judge = Callable[[str, str, str, list[str]], dict]
Coverage = Callable[[str, list[str]], float]


class EvaluationContaminated(RuntimeError):
    """An answer that does not count came back twice for the same question."""


class CollectionMismatch(RuntimeError):
    """The answers did not all come from one collection."""


@dataclass(frozen=True)
class QScore:
    faithfulness: float
    coverage: float
    completeness: float  # reported only, never compared

    def to_dict(self) -> dict[str, float]:
        return asdict(self)


@dataclass(frozen=True)
class RagResult:
    per_question: dict[str, QScore]  # the mean of the question's asks
    collection: str
    per_ask: dict[str, list[QScore]] = field(default_factory=dict)  # every ask's own score (#109)


def _mean(scores: list[QScore]) -> QScore:
    n = len(scores)
    return QScore(
        faithfulness=sum(s.faithfulness for s in scores) / n,
        coverage=sum(s.coverage for s in scores) / n,
        completeness=sum(s.completeness for s in scores) / n,
    )


def http_post(url: str, payload: dict) -> dict:
    response = requests.post(url, json=payload, timeout=QUERY_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def does_not_count(body: dict[str, Any]) -> bool:
    meta = body.get("metadata") or {}
    flags = ("rate_limited", "refused", "fallback_used", "cache_hit")  # a cache hit was not made by this corpus run
    return any(meta.get(flag) for flag in flags) or not body.get("contexts")


def _default_judge(judge_model: str, on_attempt: Callable[[], None]) -> Judge:
    """The v3 judge; ``on_attempt`` runs before every judge request it sends, retries included."""
    from evaluations.instruments import eval_common as ec
    from evaluations.instruments.decomposed_judge import judge_answer

    def call(prompt: str, schema: dict[str, Any]) -> Any:
        return ec.call_judge_json(prompt, judge_model, schema, on_attempt=on_attempt)

    def judge(question: str, answer: str, reference: str, contexts: list[str]) -> dict:
        return judge_answer("v3", question, answer, reference, contexts, call=call, judge_model=judge_model)

    return judge


def _default_coverage() -> Coverage:
    from evaluations.instruments import eval_common as ec
    from evaluations.instruments.semantic_metrics import greedy_match_fraction

    local = threading.local()  # one Voyage client per thread: parallel asks never share one

    def coverage(reference: str, contexts: list[str]) -> float:
        if not hasattr(local, "client"):
            local.client = ec.voyage_client()
        return greedy_match_fraction(local.client, ec.split_sentences(reference), contexts, THRESHOLD)[0]

    return coverage


def run(
    golden: Golden,
    *,
    valid_ids: list[str],
    base_url: str,
    judge_model: str,
    budget: Any,
    post: Post | None = None,
    judge: Judge | None = None,
    coverage: Coverage | None = None,
    asks: int = 1,
    workers: int = 1,
) -> RagResult:
    """Ask and score every question of ``valid_ids`` against ``base_url``. ``BudgetExceeded`` is not caught.

    Each question is asked ``asks`` times (fresh answers, cache off); its score is the mean of its asks. The
    refresh asks 3 times, because the answers vary as much as the judge does (#109, measured 8 Dec 2026).
    Up to ``workers`` asks run at the same time (the refresh uses 4, #118); results keep question and ask order.
    """
    if asks < 1:
        raise ValueError("asks must be at least 1")
    if workers < 1:
        raise ValueError("workers must be at least 1")
    post = post or http_post
    references = golden_module.reference_answers(golden)  # fails clearly without the private full file
    questions = golden_module.by_id(golden)
    def charge_judge_attempt() -> None:
        # one judge request, charged before it is sent (a retry too): the call limit holds at the request level
        budget.charge(model_calls=1, usd=USD_PER_JUDGE_CALL)

    judge = judge or _default_judge(judge_model, charge_judge_attempt)  # an injected judge charges for itself
    coverage = coverage or _default_coverage()

    def score_ask(qid: str) -> tuple[QScore, str]:
        """Ask once (twice if the first answer does not count), judge and measure: the ask's score and collection."""
        question = questions[qid]["question"]
        for attempt in (1, 2):
            # Calls are charged before they are sent, so any failure leaves them in the spend (a failed request
            # may still have been billed).
            budget.charge(model_calls=ANSWER_CALLS, usd=USD_PER_ANSWER)
            try:
                body = post(f"{base_url}/query", {"query": question, "use_cache": False})
            except requests.RequestException:  # a 5xx or a dropped connection is not a score
                body = {}
            meta = body.get("metadata") or {}
            if not does_not_count(body):
                break
            if attempt == 2:
                raise EvaluationContaminated(f"evaluation contaminated at {qid}")
        contexts = [c.get("content", "") for c in body["contexts"]]
        judged = judge(question, body["answer"], references[qid], contexts)
        score = QScore(
            faithfulness=float(judged["faithfulness"]),
            coverage=float(coverage(references[qid], contexts)),
            completeness=float(judged["completeness"]),
        )
        return score, str(meta.get("collection") or "")

    jobs = [(qid, n) for qid in valid_ids for n in range(asks)]
    done: dict[tuple[str, int], tuple[QScore, str]] = {}
    if workers == 1:
        for job in jobs:
            done[job] = score_ask(job[0])
    else:
        stop = threading.Event()  # set by the first error: an ask that has not started yet never starts
        errors: list[BaseException] = []  # the first error, recorded when it happens
        lock = threading.Lock()

        def run_job(job: tuple[str, int]) -> tuple[QScore, str] | None:
            if stop.is_set():
                return None  # skipped: nothing sent, nothing charged
            try:
                return score_ask(job[0])
            except BaseException as error:
                with lock:
                    if not errors:
                        errors.append(error)
                stop.set()
                raise

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rag-ask")
        try:
            futures = {pool.submit(run_job, job): job for job in jobs}
            wait(futures, return_when=FIRST_EXCEPTION)
        finally:
            stop.set()  # after an error or a Ctrl-C, queued asks are cancelled or skip; running asks finish
            pool.shutdown(wait=True, cancel_futures=True)
        if errors:
            raise errors[0]
        for future, job in futures.items():
            done[job] = future.result()
    per_ask = {qid: [done[(qid, n)][0] for n in range(asks)] for qid in valid_ids}
    results = {qid: _mean(scored) for qid, scored in per_ask.items()}
    collections = {collection for _, collection in done.values()}
    if len(collections) != 1 or "" in collections:
        raise CollectionMismatch("the answers did not report one collection")
    return RagResult(per_question=results, collection=collections.pop(), per_ask=per_ask)


class NoBudget:
    """A budget that counts nothing: the by-hand scripts have no spend limit, only the refresh does."""

    def charge(self, model_calls: int = 0, usd: float = 0, embed_tokens: int = 0) -> None:
        return None


def aggregate(result: RagResult) -> dict[str, float]:
    """The mean of each metric over the questions scored."""
    rows = list(result.per_question.values())
    return {
        "faithfulness": round(sum(r.faithfulness for r in rows) / len(rows), 4),
        "answer_coverage": round(sum(r.coverage for r in rows) / len(rows), 4),
        "completeness": round(sum(r.completeness for r in rows) / len(rows), 4),
    }
