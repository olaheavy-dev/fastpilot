"""``corpus.schema``: the one definition of ``index.json``, tags, sequence numbers and recorded scores."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import pytest

from corpus.schema import (
    TAG_RE,
    Index,
    IndexInvalid,
    MissingScore,
    Scores,
    Version,
    latest_published,
    next_seq,
    next_tag,
    parse_index,
)

FIXTURE = Path(__file__).parent / "fixtures" / "index_v1.json"


def _raw() -> dict:
    return json.loads(FIXTURE.read_bytes())


def _entry(seq: int, tag: str, status: str = "published") -> dict:
    entry = copy.deepcopy(_raw()["versions"][2])
    entry.update(seq=seq, tag=tag, date=tag.removeprefix("corpus-")[:10], status=status)
    return entry


def _index(*entries: dict) -> Index:
    return parse_index(json.dumps({"schema_version": 1, "versions": list(entries)}).encode())


def test_parse_index_fixture():
    idx = parse_index(FIXTURE.read_bytes())
    assert idx.schema_version == 1
    assert [v.tag for v in idx.versions] == ["corpus-2026-05-14", "corpus-2027-01-02", "corpus-2027-01-02.2"]
    first = idx.versions[0]
    assert isinstance(first, Version)
    assert first.bootstrap is True and first.chunks == 4241 and first.index_settings["chunker_version"] == "1"
    # The serialised form parses back to the same index (publish writes what the server reads).
    assert parse_index(idx.to_json()) == idx


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda raw: raw.update(schema_version=2), "schema_version"),
        (lambda raw: raw.pop("schema_version"), "schema_version"),
        (lambda raw: raw["versions"][1].update(tag="corpus-2027-1-2"), "tag"),
        (lambda raw: raw["versions"][1].update(tag="../corpus-2027-01-02"), "tag"),
        (lambda raw: raw["versions"][1].update(seq=1), "duplicate seq"),
        (lambda raw: raw["versions"][1].update(tag="corpus-2026-05-14", date="2026-05-14"), "duplicate tag"),
        (lambda raw: raw["versions"][1].update(status="draft"), "status"),
        (lambda raw: raw["versions"][1].update(seq=True), "seq"),
        (lambda raw: raw["versions"][1].update(date="02/01/2027"), "date"),
        (lambda raw: raw["versions"][1].pop("chunks"), "chunks"),
        (lambda raw: raw["versions"][1].update(extra=1), "extra"),
        (lambda raw: raw["versions"][1]["index_settings"].pop("chunker_version"), "index_settings"),
    ],
)
def test_parse_index_rejects_unknown_schema_bad_tag_duplicate_seq(mutate, message):
    raw = _raw()
    mutate(raw)
    with pytest.raises(IndexInvalid, match=message):
        parse_index(json.dumps(raw).encode())


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"schema_version": 1, "versions": {}}'])
def test_parse_index_rejects_malformed_documents(raw):
    with pytest.raises(IndexInvalid):
        parse_index(raw)


def test_tag_re_matches_only_corpus_tags():
    assert TAG_RE.match("corpus-2026-05-14") and TAG_RE.match("corpus-2026-05-14.12")
    for bad in (
        "corpus-2026-05-14.",
        "corpus-2026-05-14/x",
        "corpus-26-05-14",
        "Corpus-2026-05-14",
        "corpus-2026-05-14\n",
    ):
        assert not TAG_RE.match(bad), bad


def test_latest_published_uses_seq_not_tag_text():
    idx = _index(
        _entry(11, "corpus-2026-12-02.2"),
        _entry(12, "corpus-2026-12-02.10"),
        _entry(13, "corpus-2026-12-03", status="rolled-back"),
    )
    latest = latest_published(idx)
    assert latest is not None and latest.tag == "corpus-2026-12-02.10" and latest.seq == 12
    assert latest_published(Index(schema_version=1, versions=[])) is None


def test_next_seq():
    assert next_seq(Index(schema_version=1, versions=[])) == 1
    assert next_seq(parse_index(FIXTURE.read_bytes())) == 4


def test_next_tag_adds_suffix_when_taken():
    idx = _index(_entry(1, "corpus-2026-12-02"), _entry(2, "corpus-2026-12-02.2"))
    assert next_tag(idx, date(2026, 12, 2), taken=set()) == "corpus-2026-12-02.3"
    assert next_tag(idx, date(2026, 12, 3), taken=set()) == "corpus-2026-12-03"


def test_next_tag_skips_a_folder_not_in_the_index():
    # #34: a crashed publish left corpus/corpus-2026-12-02/ behind without an index entry.
    idx = Index(schema_version=1, versions=[])
    assert next_tag(idx, date(2026, 12, 2), taken={"corpus-2026-12-02"}) == "corpus-2026-12-02.2"
    assert next_tag(idx, date(2026, 12, 2), taken={"corpus-2026-12-02", "corpus-2026-12-02.2"}) == "corpus-2026-12-02.3"


def _scores(per_question: dict[str, dict]) -> Scores:
    return Scores(
        model="gemini-3.8-flash",
        fallback_model="gemini-3.5-flash-lite",
        judge_model="gemini-3.8-flash",
        voyage_embed_model="voyage-4-lite",
        rerank_model="rerank-2.5",
        backend_image="ghcr.io/olaheavy-dev/fastpilot-backend:sha-1234567",
        golden_sha256="ab" * 32,
        per_question=per_question,
    )


def test_scores_mean_over_valid_ids_only():
    scores = _scores(
        {
            "q1": {"faithfulness": 1.0, "coverage": 0.5},
            "q2": {"faithfulness": 0.5, "coverage": 1.0},
            "q3": {"faithfulness": 0.0, "coverage": 0.0},
        }
    )
    assert scores.mean(["q1", "q2"]) == {"faithfulness": 0.75, "coverage": 0.75}
    assert Scores.from_dict(scores.to_dict()) == scores


def test_scores_mean_raises_on_missing_question():
    # #35: a mean is never taken over fewer questions than asked.
    scores = _scores({"q1": {"faithfulness": 1.0}, "q2": {"faithfulness": 0.5}})
    with pytest.raises(MissingScore, match="q3"):
        scores.mean(["q1", "q2", "q3"])
    partly = _scores({"q1": {"faithfulness": 1.0, "coverage": 1.0}, "q2": {"faithfulness": 0.5}})
    with pytest.raises(MissingScore, match="coverage"):
        partly.mean(["q1", "q2"])
    with pytest.raises(MissingScore):
        scores.mean([])


def test_scores_from_dict_requires_every_recorded_field():
    raw = _scores({"q1": {"success": 1}}).to_dict()
    raw.pop("golden_sha256")
    with pytest.raises(ValueError, match="golden_sha256"):
        Scores.from_dict(raw)


# --- the entry must agree with itself (Task 2.6b, follow-up b) ---------------------------------------------


def test_parse_index_refuses_a_date_that_does_not_match_the_tag():
    entry = _entry(1, "corpus-2026-12-02")
    entry["date"] = "2026-12-03"
    with pytest.raises(IndexInvalid, match="date"):
        _index(entry)


def test_a_suffixed_tag_matches_its_base_date():
    assert _index(_entry(1, "corpus-2026-12-02.2")).versions[0].date == "2026-12-02"


def test_parse_index_refuses_a_qdrant_version_that_differs_from_the_settings():
    entry = _entry(1, "corpus-2026-12-02")
    entry["qdrant_version"] = "9.9.9"
    with pytest.raises(IndexInvalid, match="qdrant_version"):
        _index(entry)
