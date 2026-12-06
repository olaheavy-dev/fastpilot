"""``corpus.previous``: the last published corpus, read back from its ``report.json`` and ``documents.jsonl``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corpus.previous import PreviousCorpus, PreviousIncomplete, load
from corpus.store import FakeStore

FIXTURES = Path(__file__).parent / "fixtures"


def test_load_reads_the_bootstrap_shaped_files(seed_store, bootstrap_version):
    previous = load(seed_store(), bootstrap_version)
    assert isinstance(previous, PreviousCorpus)
    assert previous.version == bootstrap_version
    assert previous.counts["official_docs"] == 8
    assert previous.category_counts["core_concepts"] == 4
    assert previous.template_ref == "v0.8.0"
    assert previous.recent_ids == frozenset({"9000001", "9000002"})
    assert previous.golden_sha256 == "a" * 64
    assert previous.scores.per_question["q1"]["coverage"] == 1.0
    assert previous.index_settings["collection"] == "rag_accelerator_capstone_final"
    assert len(previous.doc_hashes) == 11
    assert previous.doc_hashes["app/main.py"]


@pytest.mark.parametrize(
    "field", ["counts", "category_counts", "template_ref", "recent_ids", "scores", "golden_sha256", "index_settings"]
)
def test_load_raises_on_missing_field(field: str, seed_store, bootstrap_version):
    report = json.loads((FIXTURES / "bootstrap_report.json").read_text())
    del report[field]
    with pytest.raises(PreviousIncomplete, match=field):
        load(seed_store(report), bootstrap_version)


def test_load_raises_on_wrong_type(seed_store, bootstrap_version):
    report = json.loads((FIXTURES / "bootstrap_report.json").read_text())
    report["recent_ids"] = "9000001"
    with pytest.raises(PreviousIncomplete, match="recent_ids"):
        load(seed_store(report), bootstrap_version)


def test_load_raises_when_scores_are_incomplete(seed_store, bootstrap_version):
    report = json.loads((FIXTURES / "bootstrap_report.json").read_text())
    del report["scores"]["judge_model"]
    with pytest.raises(PreviousIncomplete, match="scores"):
        load(seed_store(report), bootstrap_version)


def test_load_raises_when_a_file_is_missing_from_the_bucket(seed_store, bootstrap_version):
    store = seed_store()
    del store.objects[f"corpus/{bootstrap_version.tag}/documents.jsonl"]
    with pytest.raises(PreviousIncomplete, match="documents.jsonl"):
        load(store, bootstrap_version)
    with pytest.raises(PreviousIncomplete, match="report.json"):
        load(FakeStore(), bootstrap_version)


def test_load_raises_on_a_document_line_without_a_hash(seed_store, bootstrap_version):
    docs = b'{"file_path": "official_docs::a.md", "source": "official_docs"}\n'
    with pytest.raises(PreviousIncomplete, match="content_sha256"):
        load(seed_store(documents=docs), bootstrap_version)
    with pytest.raises(PreviousIncomplete, match="documents.jsonl"):
        load(seed_store(documents=b"not json\n"), bootstrap_version)


def test_load_raises_when_report_is_not_json(seed_store, bootstrap_version):
    store = seed_store()
    store.put(f"corpus/{bootstrap_version.tag}/report.json", b"[1]")
    with pytest.raises(PreviousIncomplete, match="report.json"):
        load(store, bootstrap_version)


def test_stale_list_is_read_and_optional(seed_store, bootstrap_version):
    import json
    from pathlib import Path

    report = json.loads((Path(__file__).parent / "fixtures" / "bootstrap_report.json").read_text())
    stale = [{"question_id": "Q4", "reason": "source removed"}]
    assert load(seed_store(report={**report, "stale": stale}), bootstrap_version).stale == stale
    report.pop("stale")
    assert load(seed_store(report=report), bootstrap_version).stale == []
