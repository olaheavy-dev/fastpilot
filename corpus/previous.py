"""The previous corpus: what the last published version recorded, read back for the next refresh.

Every stage that compares against the last corpus (check-changes, validate, build, golden-health, evaluate)
takes a ``PreviousCorpus``. It comes from two files of the published version: ``report.json`` (counts,
template release, the recent thread ids, scores, the golden set's hash and the index settings) and
``documents.jsonl`` (one line per document, giving each ``file_path`` and its ``content_sha256``).

``load`` refuses an incomplete version by naming the missing field, never a value: the run then fails
instead of comparing against a guess. An error message holds field and file names only, no corpus text.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from corpus.categorise import CATEGORIES
from corpus.schema import Scores, Version
from corpus.store import CORPUS_PREFIX, CorpusStore, FakeStore, StoreError

REPORT_NAME = "report.json"
DOCUMENTS_NAME = "documents.jsonl"


class PreviousIncomplete(ValueError):
    """The previous version's files lack something a refresh needs. The message names the missing field."""


@dataclass(frozen=True)
class PreviousCorpus:
    version: Version
    counts: dict[str, int]  # documents per source
    category_counts: dict[str, int]
    doc_hashes: dict[str, str]  # file_path -> content_sha256 (docs: the converted Markdown)
    template_ref: str
    recent_ids: frozenset[str]
    scores: Scores
    golden_sha256: str
    index_settings: dict[str, Any]
    # content_sha256 -> category, from the documents.jsonl lines that have one (the categoriser's cache)
    categories: dict[str, str] = field(default_factory=dict)
    # golden questions the previous version marked stale: [{"question_id", "reason"}]; empty when report.json
    # has no ``stale`` key (the bootstrap's older shape is still readable)
    stale: list[dict[str, Any]] = field(default_factory=list)


def _read(store: CorpusStore | FakeStore, version: Version, name: str, scratch: Path) -> str:
    try:
        path = store.download(f"{CORPUS_PREFIX}{version.tag}/{name}", scratch / name)
    except StoreError:
        raise PreviousIncomplete(f"{name} is missing from {version.tag}") from None
    return path.read_text(encoding="utf-8")


def _field(report: dict[str, Any], name: str, kind: type) -> Any:
    if name not in report:
        raise PreviousIncomplete(f"{REPORT_NAME} is missing {name}")
    if not isinstance(report[name], kind):
        raise PreviousIncomplete(f"{REPORT_NAME}: {name} must be {kind.__name__}")
    return report[name]


def _int_map(report: dict[str, Any], name: str) -> dict[str, int]:
    value = _field(report, name, dict)
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in value.values()):
        raise PreviousIncomplete(f"{REPORT_NAME}: {name} must map names to whole numbers")
    return value


def _doc_hashes(text: str) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            raise PreviousIncomplete(f"{DOCUMENTS_NAME} line {number} is not JSON") from None
        for name in ("file_path", "content_sha256"):
            if not isinstance(record, dict) or not isinstance(record.get(name), str):
                raise PreviousIncomplete(f"{DOCUMENTS_NAME} line {number} is missing {name}")
        hashes[record["file_path"]] = record["content_sha256"]
    return hashes


def _categories(text: str) -> dict[str, str]:
    """The known categories by ``content_sha256``; lines without a valid category (the bootstrap's) are skipped."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue  # _doc_hashes has already named a line that is not JSON
        if isinstance(record, dict) and record.get("category") in CATEGORIES and isinstance(
            record.get("content_sha256"), str
        ):
            found[record["content_sha256"]] = record["category"]
    return found


def _stale(report: dict[str, Any]) -> list[dict[str, Any]]:
    stale = report.get("stale", [])
    valid = isinstance(stale, list) and all(isinstance(s, dict) and "question_id" in s for s in stale)
    if not valid:
        raise PreviousIncomplete(f"{REPORT_NAME}: stale must be a list of question ids and reasons")
    return stale


def load(store: CorpusStore | FakeStore, version: Version) -> PreviousCorpus:
    """The ``PreviousCorpus`` of ``version``; raises ``PreviousIncomplete`` naming what is missing."""
    with tempfile.TemporaryDirectory(prefix="previous-") as scratch:
        report_text = _read(store, version, REPORT_NAME, Path(scratch))
        documents_text = _read(store, version, DOCUMENTS_NAME, Path(scratch))
    try:
        report = json.loads(report_text)
    except ValueError:
        raise PreviousIncomplete(f"{REPORT_NAME} is not JSON") from None
    if not isinstance(report, dict):
        raise PreviousIncomplete(f"{REPORT_NAME} is not an object")
    recent = _field(report, "recent_ids", list)
    if not all(isinstance(i, str) for i in recent):
        raise PreviousIncomplete(f"{REPORT_NAME}: recent_ids must be a list of strings")
    try:
        scores = Scores.from_dict(_field(report, "scores", dict))
    except (ValueError, TypeError):
        raise PreviousIncomplete(f"{REPORT_NAME}: scores are incomplete") from None
    return PreviousCorpus(
        version=version,
        counts=_int_map(report, "counts"),
        category_counts=_int_map(report, "category_counts"),
        doc_hashes=_doc_hashes(documents_text),
        template_ref=_field(report, "template_ref", str),
        recent_ids=frozenset(recent),
        scores=scores,
        golden_sha256=_field(report, "golden_sha256", str),
        index_settings=_field(report, "index_settings", dict),
        categories=_categories(documents_text),
        stale=_stale(report),
    )
