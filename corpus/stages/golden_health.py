"""Stage 6, ``golden-health``: which golden questions are still valid against the new corpus.

A golden question cites sources (``file_path``). For each question:

* A source missing from the new corpus (not built, or listed in the fetch manifest's ``pinned_problems``) makes
  the question stale. The reason says why: ``source removed``, ``source dropped by input guard`` or
  ``source missing required fields``, so the founder can tell a real removal from a false positive of the guard.
* A source whose ``content_sha256`` differs between the previous and the new corpus is *changed*. The judge model
  (``still_true``) compares the passages the answer was written from (in the private golden file) with the
  source's new text: only a change that makes the answer wrong, or removes something it relies on, makes the
  question stale. Passages that still stand word for word need no model call.
  Hashes that change only because build-time redaction rewrote a thread count as changed too (ruling R3), so
  the first run makes a few extra judge calls.
* A source absent from the previous corpus fails the run (the golden set was written against another corpus),
  unless the golden set itself changed: then it is a newly cited source, judged like a changed one.
* A question the previous version marked stale stays excluded while its sources and the golden set are
  unchanged. When one of them changes it is judged again, on all its sources: the one that made it stale may
  not have changed since.

Source ids are compared as strings on both sides (ruling R4: the golden file holds ``"791"``, the loaded GitHub
document has the integer 791). At least ``cfg.golden_valid_min`` questions must stay valid, else the stage fails.

The manifest holds question ids and reason codes only: never question text, answer text or document text.
``details``: ``valid`` (ids), ``stale`` (``question_id``, ``reason``, ``sources``), ``golden_changed``, and on a
failure ``reason`` (``golden-floor``, ``source-missing-from-previous`` or ``no-previous-corpus``). With nothing
published and the local ``--bootstrap-baseline`` flag, every question is valid with no judge call
(``bootstrap_baseline: true``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from corpus import manifest as manifests
from corpus.budget import Budget
from corpus.categorise import QUOTED_MATERIAL_LINE, neutralise, with_retries
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import PreviousCorpus
from corpus.refresh import StageContext, register_stage
from corpus.stages import build as build_stage
from evaluations import golden as golden_module
from evaluations.golden import Golden

STAGE = "golden-health"
STILL_TRUE = Callable[[str, list[str]], bool]

REASON_JUDGED = "answer no longer supported"
REASON_CARRIED = "previously stale"  # only when the previous entry has no reason
REASON_REMOVED = "source removed"
_PINNED_REASONS = {
    "source removed": REASON_REMOVED,
    "dropped by input guard": "source dropped by input guard",
    "missing required fields": "source missing required fields",
}


JUDGE_TIMEOUT_SECONDS = 180.0  # the prompt holds whole pages: about 200,000 characters for the longest
# claude-haiku-5-5, measured 28 Dec 2026 over 94 calls: $4e-8, thinking included; $7.8e-8 for a prompt of 840,000
# characters, because a prompt above 100,000 tokens costs five times as much a token.
USD_PER_CHAR = 1e-7
# Such a prompt at the most it can cost: $0.50 per million tokens at 3 characters a token, rounded up.
LONG_PROMPT_CHARS = 300_000
USD_PER_CHAR_LONG = 2e-7
VERDICT_ASKS = 3
_VERDICT = re.compile(r"\W*(YES|NO)\b", re.IGNORECASE)


def _problems(pinned: Iterable[dict[str, Any]]) -> dict[str, str]:
    """``file_path -> stale reason`` from the fetch manifest's pinned problems (ids compared as strings)."""
    found: dict[str, str] = {}
    for p in pinned:
        reason = str(p.get("reason"))
        if reason not in _PINNED_REASONS:  # fetch and golden health must agree on the reason codes
            raise ValueError(f"unknown pinned-problem reason {reason!r}")
        found[str(p["id"])] = _PINNED_REASONS[reason]
    return found


def run(
    cfg: RefreshConfig,
    golden: Golden,
    old_docs: dict[str, str],
    new_docs: dict[str, str],
    *,
    still_true: STILL_TRUE,
    budget: Budget,
    pinned_problems: Iterable[dict[str, Any]] = (),
    previous_stale: Iterable[dict[str, Any]] = (),
    golden_changed: bool = False,
    floor: int | None = None,
) -> Manifest:
    """Sort the golden questions into valid and stale; ``failed`` below the floor or with a source unknown before.

    ``still_true(question_id, file_paths)`` is the judge (the live one compares each
    given source with the passages the answer was written from). ``BudgetExceeded`` from it is not caught.
    ``previous_stale`` and ``golden_changed`` come from the previous version's ``report.json``.
    """
    floor = cfg.golden_valid_min if floor is None else floor
    sources = golden_module.sources_by_question(golden)
    problems = _problems(pinned_problems)
    before = {s["question_id"]: s for s in previous_stale}

    # A source the previous corpus lacks means the golden set was written against another corpus, unless the
    # golden set itself changed: then it is a newly cited source and is judged like a changed one.
    unknown = (
        []
        if golden_changed
        else [qid for qid, paths in sources.items() if qid not in before and any(p not in old_docs for p in paths)]
    )
    if unknown:
        return Manifest(
            stage=STAGE,
            run_id=cfg.run_id,
            status="failed",
            counts={"questions": len(sources), "unknown": len(unknown)},
            details={"reason": "source-missing-from-previous", "questions": unknown},
        )

    valid: list[str] = []
    stale: list[dict[str, Any]] = []
    judged = 0
    for qid, paths in sources.items():
        gone = [p for p in paths if p in problems or p not in new_docs]
        if gone:
            reason = problems.get(gone[0], REASON_REMOVED)
            stale.append({"question_id": qid, "reason": reason, "sources": gone})
            continue
        changed = [p for p in paths if old_docs.get(p) != new_docs[p]]
        if qid in before and not changed and not golden_changed:
            kept = before[qid]  # keep the precise reason and sources the previous version recorded
            stale.append(
                {
                    "question_id": qid,
                    "reason": kept.get("reason", REASON_CARRIED),
                    "sources": list(kept.get("sources", [])),
                    "carried": True,
                }
            )
        elif not changed and qid not in before:
            valid.append(qid)
        else:
            judged += 1
            # A stale question is compared on all its sources: the one that made it stale may not have changed since.
            compared = paths if qid in before else changed
            if still_true(qid, compared):
                valid.append(qid)
            else:
                stale.append({"question_id": qid, "reason": REASON_JUDGED, "sources": compared})

    counts = {"questions": len(sources), "valid": len(valid), "stale": len(stale), "judged": judged}
    details: dict[str, Any] = {"valid": valid, "stale": stale, "golden_changed": golden_changed}
    if len(valid) < floor:
        details |= {"reason": "golden-floor", "floor": floor}
        return Manifest(stage=STAGE, run_id=cfg.run_id, status="failed", counts=counts, details=details)
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts, details=details)


# --- the live judge ---


_TOKEN = re.compile(r"\w+|[^\w\s]")


def _tokens(text: str) -> str:
    """Words and signs, one space apart and at both ends, so a match is whole tokens only. Case counts: names in
    code are case-sensitive. Spacing does not, so a change of indentation alone is not seen."""
    return " " + " ".join(_TOKEN.findall(text)) + " "


def judge_prompt(question: str, answer: str, old: dict[str, list[str]], new: dict[str, str]) -> str:
    """The prompt: the answer, the passages it was written from that changed, and those sources' text today.

    Both texts are untrusted (thread and page text), so they sit inside the categoriser's ``<context>`` block,
    neutralised so they cannot close it, after the line that says never to follow instructions inside it.
    """

    def section(path: str, text: str) -> str:
        return f"--- {neutralise(path)} ---\n{neutralise(text)}"

    before = "\n\n".join(section(path, passage) for path, passages in old.items() for passage in passages)
    after = "\n\n".join(section(path, text) for path, text in new.items())
    return (
        "A reference answer was written from source documents that have since been updated. "
        "Decide whether the update makes the answer out of date.\n"
        f"Question: {question}\nReference answer: {answer}\n\n"
        f"{QUOTED_MATERIAL_LINE}\n"
        "<context>\n"
        f"OLD PASSAGES the answer was written from:\n{before}\n\n"
        f"NEW TEXT of the same documents, in full:\n{after}\n"
        "</context>\n\n"
        "Judge only the difference between the old passages and the new text. The answer may hold details that "
        "neither text states, or that come from other sources: ignore those. Changes of wording, layout, links "
        "or order do not matter.\n"
        "Reply NO if the new text contradicts something the answer says, or no longer has a fact, step or code "
        "from the old passages that the answer relies on. A function, class, setting, file, package or command that "
        "the answer names and the update renamed or removed counts as contradicted. Otherwise reply YES. "
        "Reply with YES or NO only."
    )


def make_judge(
    golden: Golden,
    text_of: Callable[[str], str | None],
    model: Callable[[str], str],
    budget: Budget,
) -> STILL_TRUE:
    """A ``still_true`` that compares the passages an answer was written from with today's text of the changed
    sources. It needs the private full golden file, which holds those passages.

    A passage that still stands word for word (spacing aside) needs no model. For the others it asks
    ``model`` once per question and charges one model call each, before it is sent (so a call that fails is in
    the spend too). A reply that is neither YES nor NO (declined, cut off, empty) says nothing about the answer: it is
    asked again, and after ``VERDICT_ASKS`` such replies the stage fails. A changed source with no text, or no passage
    to compare, answers False and asks nothing.
    """
    questions = golden_module.by_id(golden)

    def charged(prompt: str) -> str:
        # before the call: one that then fails may still have been billed
        price = USD_PER_CHAR_LONG if len(prompt) > LONG_PROMPT_CHARS else USD_PER_CHAR
        budget.charge(model_calls=1, usd=len(prompt) * price)
        return model(prompt)

    ask = with_retries(charged)

    def still_true(question_id: str, changed: list[str]) -> bool:
        answer = golden_module.reference_answers(golden)[question_id]  # fails clearly without the full file
        passages = golden_module.reference_passages(golden)[question_id]
        old: dict[str, list[str]] = {}
        new: dict[str, str] = {}
        for path in changed:
            text = text_of(path)
            if text is None or not passages.get(path):
                return False
            page = _tokens(text)
            if lost := [p for p in passages[path] if _tokens(p) not in page]:
                old[path], new[path] = lost, text
        if not old:
            return True
        prompt = judge_prompt(questions[question_id]["question"], answer, old, new)
        for _ in range(VERDICT_ASKS):
            if verdict := _VERDICT.match(ask(prompt)):
                return verdict[1].upper() == "YES"
        raise RuntimeError(f"golden question {question_id}: the judge did not answer YES or NO {VERDICT_ASKS} times")

    return still_true


def live_judge(cfg: RefreshConfig, golden: Golden, budget: Budget) -> STILL_TRUE:
    """The judge model (``JUDGE_MODEL``) over the built documents; loaded lazily, on the first judged question."""
    from app.config import get_settings
    from corpus import build as documents_build
    from corpus.categorise import model_call

    texts: dict[str, str] | None = None

    def text_of(file_path: str) -> str | None:
        nonlocal texts
        if texts is None:
            docs = documents_build.load_documents(build_stage.processed_dir(cfg), require_all_sources=True)
            texts = {str(d.meta["file_path"]): d.content or "" for d in docs}
        return texts.get(file_path)

    return make_judge(golden, text_of, model_call(get_settings().judge_model, timeout=JUDGE_TIMEOUT_SECONDS), budget)


# --- the adapter ---


def load_golden() -> Golden:
    return golden_module.load_with_env_full()


def load_previous(cfg: RefreshConfig) -> PreviousCorpus | None:
    """The baseline check-changes pinned for this run (``None`` when nothing was published)."""
    from corpus.previous import load_baseline
    from corpus.stages.check_changes import open_store

    return load_baseline(open_store(), cfg.work_dir, cfg.run_id)


def bootstrap_baseline(cfg: RefreshConfig, golden: Golden) -> Manifest:
    """``--bootstrap-baseline`` with nothing published: every golden question is valid, and no judge is asked."""
    valid = list(golden_module.sources_by_question(golden))
    counts = {"questions": len(valid), "valid": len(valid), "stale": 0, "judged": 0}
    details = {"valid": valid, "stale": [], "golden_changed": False, "bootstrap_baseline": True}
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts, details=details)


def _new_docs(cfg: RefreshConfig) -> dict[str, str]:
    path = build_stage.documents_path(cfg)
    docs: dict[str, str] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            docs[record["file_path"]] = record["content_sha256"]
    return docs


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: the baseline check-changes pinned is the old corpus, ``build`` wrote the new one.

    With nothing published the stage fails closed (``no-previous-corpus``), unless the local
    ``--bootstrap-baseline`` run asks for every question to count as valid.
    """
    cfg = ctx.cfg
    manifests.require_ok(STAGE, cfg.work_dir, cfg.run_id)
    fetch = manifests.read("fetch", cfg.work_dir)
    pinned = fetch.details.get("pinned_problems", []) if fetch else []
    previous = load_previous(cfg)
    if previous is None:
        if ctx.bootstrap_baseline:
            return bootstrap_baseline(cfg, load_golden())
        return Manifest(stage=STAGE, run_id=cfg.run_id, status="failed", details={"reason": "no-previous-corpus"})
    golden = load_golden()
    return run(
        cfg,
        golden,
        previous.doc_hashes,
        _new_docs(cfg),
        still_true=live_judge(cfg, golden, ctx.budget),
        budget=ctx.budget,
        pinned_problems=pinned,
        previous_stale=previous.stale,
        golden_changed=golden.sha256 != previous.golden_sha256,
    )


register_stage(STAGE, stage)
