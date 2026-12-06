"""The one definition of ``corpus/index.json``, version tags and recorded scores.

``index.json`` is the single list of corpus versions that the server's updater and the next refresh read
(Global Constraints, ``index.json`` schema). Both sides refuse anything that does not match it exactly: an
unknown ``schema_version``, a tag outside ``TAG_RE``, a missing or extra field, a duplicate ``seq`` or tag.
"Newest" is always the highest ``seq`` among ``published`` entries, never tag text order
(``corpus-2026-12-02.10`` sorts before ``corpus-2026-12-02.2`` as text).

The shared fixture ``tests/corpus/fixtures/index_v1.json`` is copied byte for byte into the infra
repository, so a change here is a change on the server too.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Literal

SCHEMA_VERSION = 1
TAG_RE = re.compile(r"^corpus-\d{4}-\d{2}-\d{2}(\.\d+)?\Z")
STATUSES = ("published", "rolled-back")
INDEX_SETTINGS_FIELDS: dict[str, type] = {
    "collection": str,
    "voyage_embed_model": str,
    "voyage_dimension": int,
    "sparse_model": str,
    "fastembed_version": str,
    "dense": str,
    "sparse": str,
    "chunker_version": str,
    "qdrant_version": str,
}
_VERSION_FIELDS: dict[str, type] = {
    "seq": int,
    "tag": str,
    "date": str,
    "status": str,
    "chunks": int,
    "snapshot_sha256": str,
    "snapshot_bytes": int,
    "index_settings": dict,
    "qdrant_version": str,
    "backend_image": str,
    "bootstrap": bool,
}


class IndexInvalid(ValueError):
    """``index.json`` does not match the schema. The reader refuses it rather than guess."""


class MissingScore(ValueError):
    """A question (or one of its metrics) has no recorded score, so no fair mean can be taken (#35)."""


@dataclass(frozen=True)
class Version:
    """One entry in ``index.json``."""

    seq: int
    tag: str
    date: str
    status: Literal["published", "rolled-back"]
    chunks: int
    snapshot_sha256: str
    snapshot_bytes: int
    index_settings: dict[str, Any]
    qdrant_version: str
    backend_image: str
    bootstrap: bool


@dataclass
class Index:
    schema_version: int
    versions: list[Version] = field(default_factory=list)

    def to_json(self) -> bytes:
        """The bytes written to the bucket: indented, keys in schema order, a final newline."""
        raw = {"schema_version": self.schema_version, "versions": [asdict(v) for v in self.versions]}
        return (json.dumps(raw, indent=2, ensure_ascii=False) + "\n").encode()


def _is(value: Any, kind: type) -> bool:
    # bool is a subclass of int; a JSON ``true`` is never a valid count or sequence number.
    if kind is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, kind)


def _check_fields(raw: Any, fields: dict[str, type], where: str) -> None:
    if not isinstance(raw, dict):
        raise IndexInvalid(f"{where} is not an object")
    missing = sorted(set(fields) - set(raw))
    extra = sorted(set(raw) - set(fields))
    if missing or extra:
        raise IndexInvalid(f"{where}: missing fields {missing}, extra fields {extra}")
    for name, kind in fields.items():
        if not _is(raw[name], kind):
            raise IndexInvalid(f"{where}: field {name} must be {kind.__name__}")


def _parse_version(raw: Any, position: int) -> Version:
    where = f"versions[{position}]"
    _check_fields(raw, _VERSION_FIELDS, where)
    if not TAG_RE.match(raw["tag"]):
        raise IndexInvalid(f"{where}: tag does not match {TAG_RE.pattern}")
    if raw["status"] not in STATUSES:
        raise IndexInvalid(f"{where}: status must be one of {STATUSES}")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw["date"]):
            raise ValueError
        date.fromisoformat(raw["date"])
    except ValueError:
        raise IndexInvalid(f"{where}: date must be YYYY-MM-DD") from None
    if raw["tag"].removeprefix("corpus-")[:10] != raw["date"]:
        raise IndexInvalid(f"{where}: date does not match the tag")
    _check_fields(raw["index_settings"], INDEX_SETTINGS_FIELDS, f"{where}.index_settings")
    if raw["qdrant_version"] != raw["index_settings"]["qdrant_version"]:
        raise IndexInvalid(f"{where}: qdrant_version does not match index_settings.qdrant_version")
    return Version(**raw)


def parse_index(raw: bytes) -> Index:
    """Parse and check ``index.json``. Raises ``IndexInvalid`` on anything outside the schema."""
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise IndexInvalid("index.json is not valid JSON") from None
    if not isinstance(data, dict) or set(data) != {"schema_version", "versions"}:
        raise IndexInvalid("index.json must hold exactly schema_version and versions")
    if not _is(data["schema_version"], int) or data["schema_version"] != SCHEMA_VERSION:
        raise IndexInvalid(f"unknown schema_version (this reader knows {SCHEMA_VERSION})")
    if not isinstance(data["versions"], list):
        raise IndexInvalid("versions must be a list")
    versions = [_parse_version(entry, i) for i, entry in enumerate(data["versions"])]
    seqs = [v.seq for v in versions]
    if len(set(seqs)) != len(seqs):
        raise IndexInvalid("duplicate seq")
    tags = [v.tag for v in versions]
    if len(set(tags)) != len(tags):
        raise IndexInvalid("duplicate tag")
    return Index(schema_version=SCHEMA_VERSION, versions=versions)


def latest_published(idx: Index) -> Version | None:
    """The newest ``published`` version: the highest ``seq``, never tag text order."""
    published = [v for v in idx.versions if v.status == "published"]
    return max(published, key=lambda v: v.seq, default=None)


def next_seq(idx: Index) -> int:
    return max((v.seq for v in idx.versions), default=0) + 1


def next_tag(idx: Index, today: date, *, taken: set[str]) -> str:
    """The first free tag for ``today``: ``corpus-YYYY-MM-DD``, then ``.2``, ``.3`` and so on.

    A tag is taken when ``index.json`` lists it **or** ``taken`` holds it (the tags with a ``corpus/<tag>/``
    folder in the bucket), so a folder left by a crashed publish moves the next run to the next suffix (#34).
    """
    used = {v.tag for v in idx.versions} | set(taken)
    base = f"corpus-{today.isoformat()}"
    if base not in used:
        return base
    suffix = 2
    while f"{base}.{suffix}" in used:
        suffix += 1
    return f"{base}.{suffix}"


_SCORE_FIELDS = (
    "model",
    "fallback_model",
    "judge_model",
    "voyage_embed_model",
    "rerank_model",
    "backend_image",
    "golden_sha256",
)


@dataclass(frozen=True)
class Scores:
    """What every evaluation records (Global Constraints): the models and images used, and per-question scores.

    ``per_question`` maps a golden question id to its metrics, e.g. ``{"faithfulness": 0.9, "coverage": 1.0}``.
    Means are only ever taken over a given set of ``valid_ids``, so two runs are compared on the same questions.
    """

    model: str
    fallback_model: str
    judge_model: str
    voyage_embed_model: str
    rerank_model: str
    backend_image: str
    golden_sha256: str
    per_question: dict[str, dict] = field(default_factory=dict)

    def mean(self, valid_ids: Iterable[str]) -> dict[str, float]:
        """The mean of each metric over exactly ``valid_ids``.

        Raises ``MissingScore`` when there are no ids, when an id has no score, or when a question lacks a
        metric the others have: a mean is never taken over fewer questions than asked (#35).
        """
        ids = list(dict.fromkeys(valid_ids))
        if not ids:
            raise MissingScore("no valid question ids to average over")
        missing = [qid for qid in ids if qid not in self.per_question]
        if missing:
            raise MissingScore(f"no per-question score for {missing}")
        metrics = sorted({name for qid in ids for name in self.per_question[qid]})
        means: dict[str, float] = {}
        for name in metrics:
            values = []
            for qid in ids:
                value = self.per_question[qid].get(name)
                if not isinstance(value, (int, float)) or (isinstance(value, float) and math.isnan(value)):
                    raise MissingScore(f"question {qid} has no numeric {name}")
                values.append(float(value))
            means[name] = sum(values) / len(values)
        return means

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Scores:
        missing = [name for name in (*_SCORE_FIELDS, "per_question") if name not in raw]
        if missing:
            raise ValueError(f"scores are missing {missing}")
        if not isinstance(raw["per_question"], dict):
            raise ValueError("per_question must be an object")
        return cls(**{name: raw[name] for name in (*_SCORE_FIELDS, "per_question")})
