"""The previous corpus: what the last published version recorded, read back for the next refresh.

Every stage that compares against the last corpus (check-changes, validate, build, golden-health, evaluate)
takes a ``PreviousCorpus``. It comes from two files of the published version: ``report.json`` (counts,
template release, the recent thread ids, scores, the golden set's hash and the index settings) and
``documents.jsonl`` (one line per document, giving each ``file_path`` and its ``content_sha256``).

``load`` refuses an incomplete version by naming the missing field, never a value: the run then fails
instead of comparing against a guess. An error message holds field and file names only, no corpus text.

**One baseline per run.** check-changes records the version it compared against in its manifest
(``details["baseline"]``: ``{tag, seq, snapshot_sha256}``, or ``None`` when nothing is published), and every
later stage loads exactly that version through ``load_baseline``, never "the latest" again: a version published
or rolled back while a run is under way cannot change the yardstick halfway. A pinned version that is no longer
listed raises ``BaselineGone`` (the runner records reason ``baseline-gone``); publish refuses with
``baseline-moved`` when the newest published version is no longer the pinned one.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from corpus import manifest as manifests
from corpus.categorise import CATEGORIES
from corpus.schema import TAG_RE, Index, Scores, Version
from corpus.store import CORPUS_PREFIX, CorpusStore, FakeStore, StoreError

REPORT_NAME = "report.json"
DOCUMENTS_NAME = "documents.jsonl"


class PreviousIncomplete(ValueError):
    """The previous version's files lack something a refresh needs. The message names the missing field."""


class BaselineGone(RuntimeError):
    """The baseline check-changes pinned for this run is unknown or no longer listed in ``index.json``."""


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


# --- the run's pinned baseline ---------------------------------------------------------------------------------

BASELINE_KEY = "baseline"
CHECK_CHANGES = "check-changes"


def baseline_ref(version: Version | None) -> dict[str, Any] | None:
    """What check-changes records: the compared version's ``tag``, ``seq`` and ``snapshot_sha256``, or ``None``."""
    if version is None:
        return None
    return {"tag": version.tag, "seq": version.seq, "snapshot_sha256": version.snapshot_sha256}


def pinned_baseline(work_dir: Path, run_id: str) -> dict[str, Any] | None:
    """The baseline this run's check-changes manifest pinned (``None``: nothing was published then).

    Raises ``BaselineGone`` when there is no such manifest from this run, or it pins nothing readable: the run
    never falls back to "the latest".
    """
    try:
        found = manifests.read(CHECK_CHANGES, work_dir)
    except ValueError:
        found = None
    if found is None or found.run_id != run_id or BASELINE_KEY not in found.details:
        raise BaselineGone("this run's check-changes manifest pins no baseline")
    ref = found.details[BASELINE_KEY]
    if ref is None:
        return None
    valid = (
        isinstance(ref, dict)
        and isinstance(ref.get("tag"), str)
        and bool(TAG_RE.match(ref["tag"]))
        and isinstance(ref.get("seq"), int)
        and not isinstance(ref.get("seq"), bool)
        and isinstance(ref.get("snapshot_sha256"), str)
    )
    if not valid:
        raise BaselineGone("the pinned baseline is not a tag, seq and snapshot hash")
    return ref


def find_baseline(idx: Index, ref: dict[str, Any]) -> Version | None:
    """The ``index.json`` entry with exactly the pinned tag, seq and snapshot hash, or ``None``."""
    for version in idx.versions:
        if (version.tag, version.seq, version.snapshot_sha256) == (ref["tag"], ref["seq"], ref["snapshot_sha256"]):
            return version
    return None


def load_baseline(store: CorpusStore | FakeStore, work_dir: Path, run_id: str) -> PreviousCorpus | None:
    """The ``PreviousCorpus`` of this run's pinned baseline, or ``None`` when check-changes pinned none.

    A missing ``index.json`` reads as an empty index (R7), so a pinned version then counts as gone.
    """
    ref = pinned_baseline(work_dir, run_id)
    if ref is None:
        return None
    version = find_baseline(store.read_index()[0], ref)
    if version is None:
        raise BaselineGone(f"the pinned baseline {ref['tag']} is no longer listed")
    return load(store, version)
