"""The golden set: 12 questions, in a public form and a private full form.

The repository holds only the public form (``evaluations/golden_dataset.json``): per question an ``id``, the
``question`` and ``sources`` (``file_path``, ``source_id`` and the corpus's document-level ``content_sha256``).
The reference answers and the reference context text stay private, because they contain names and words of
real GitHub users (founder, 5 Dec 2026: "Answers private"). They live in the full file, which is never
committed; point at it with ``FASTPILOT_GOLDEN_FULL``. ``strip`` turns the full form into the public one.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PUBLIC_PATH = Path(__file__).resolve().parent / "golden_dataset.json"
FULL_ENV = "FASTPILOT_GOLDEN_FULL"


@dataclass(frozen=True)
class Golden:
    """The public questions and a SHA-256; with the full file also the reference answers and their passages.

    ``passages`` maps a question id to ``file_path -> texts``: the source text each answer was written from.

    The SHA-256 covers the full file when given, else the public file. ``load`` refuses two files that differ in
    questions or sources, so an edit to only one of them cannot pass unseen.
    """

    questions: list[dict[str, Any]]
    sha256: str
    answers: dict[str, str] | None = None
    passages: dict[str, dict[str, list[str]]] | None = None


def _source_id(file_path: str) -> str:
    """``github_issue::791`` -> ``791``; ``official_docs::tutorial/x/index.md`` -> ``tutorial/x/index.md``."""
    return file_path.split("::", 1)[1] if "::" in file_path else file_path


def _full_questions(full: dict[str, Any]) -> list[dict[str, Any]]:
    return full.get("questions") or full.get("golden_questions") or []


def _passages(question: dict[str, Any]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for c in question.get("reference_contexts", []):
        found.setdefault(str(c["metadata"]["file_path"]), []).append(c["content"])
    return found


def strip(full: dict[str, Any], doc_hashes: dict[str, str]) -> dict[str, Any]:
    """Reduce the full golden set to its public form: ids, questions and sources only.

    ``doc_hashes`` maps each corpus ``file_path`` to its document ``content_sha256`` (from the documents the
    golden set was written against). A source missing from it is an error: the hash would be meaningless.
    """
    questions = []
    for q in _full_questions(full):
        file_paths = dict.fromkeys(str(c["metadata"]["file_path"]) for c in q.get("reference_contexts", []))
        missing = [p for p in file_paths if p not in doc_hashes]
        if missing:
            raise KeyError(f"{q['question_id']}: no corpus document for {missing}")
        questions.append(
            {
                "id": q["question_id"],
                "question": q.get("user_input") or q.get("question", ""),
                "sources": [
                    {"file_path": p, "source_id": _source_id(p), "content_sha256": doc_hashes[p]} for p in file_paths
                ],
            }
        )
    return {"questions": questions}


def load(public: Path = PUBLIC_PATH, full: Path | None = None) -> Golden:
    """Read the public golden set; with the private full file also read the reference answers."""
    public_raw = public.read_bytes()
    questions = json.loads(public_raw)["questions"]
    if full is None:
        return Golden(questions, hashlib.sha256(public_raw).hexdigest())
    full_raw = full.read_bytes()
    full_questions = _full_questions(json.loads(full_raw))
    public_pairs = [(q["id"], q["question"]) for q in questions]
    full_pairs = [(q["question_id"], q.get("user_input") or q.get("question", "")) for q in full_questions]
    if public_pairs != full_pairs:
        raise ValueError("the public and full golden files list different questions (ids or question text)")
    answers = {q["question_id"]: q["reference_answer"] for q in full_questions}
    passages = {q["question_id"]: _passages(q) for q in full_questions}
    differ = [q["id"] for q in questions if {s["file_path"] for s in q["sources"]} != set(passages[q["id"]])]
    if differ:
        raise ValueError(f"the public and full golden files cite different sources: {', '.join(differ)}")
    return Golden(questions, hashlib.sha256(full_raw).hexdigest(), answers, passages)


def load_with_env_full(public: Path = PUBLIC_PATH) -> Golden:
    """``load`` using the full file named by ``FASTPILOT_GOLDEN_FULL``, if set."""
    env = os.environ.get(FULL_ENV)
    return load(public, Path(env).expanduser() if env else None)


def reference_answers(g: Golden) -> dict[str, str]:
    """The reference answers by question id; they exist only when the full file was loaded."""
    if g.answers is None:
        raise RuntimeError(f"The reference answers are private. Set {FULL_ENV} to the full golden file.")
    return g.answers


def reference_passages(g: Golden) -> dict[str, dict[str, list[str]]]:
    """The passages each answer was written from, by question id and ``file_path`` (full file only)."""
    if g.passages is None:
        raise RuntimeError(f"The reference passages are private. Set {FULL_ENV} to the full golden file.")
    return g.passages


def by_id(g: Golden) -> dict[str, dict[str, Any]]:
    return {q["id"]: q for q in g.questions}


def sources_by_question(g: Golden) -> dict[str, list[str]]:
    """The ``file_path`` of every source of each question, once each, in order."""
    return {q["id"]: list(dict.fromkeys(s["file_path"] for s in q["sources"])) for q in g.questions}
