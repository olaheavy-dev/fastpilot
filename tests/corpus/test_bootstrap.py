"""``--bootstrap`` (Task 4.1): May's corpus becomes ``corpus-2026-05-14``, the first version. Fakes only."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
from datetime import date
from pathlib import Path

import pytest

import corpus.refresh as refresh
from app.components.vector_names import index_settings
from app.config import get_settings
from corpus import previous as previous_module
from corpus.build import load_documents, write_documents_jsonl
from corpus.config import BOOTSTRAP_TAG, RefreshConfig
from corpus.schema import Scores
from corpus.stages import check_changes, decide, evaluate, publish
from corpus.stages.index import settings_migration, snapshot_name
from corpus.store import INDEX_KEY, FakeStore, IndexConflict, StoreError
from evaluations import golden as golden_module
from evaluations.golden import Golden

FOLDER = f"corpus/{BOOTSTRAP_TAG}/"
SNAPSHOT = b"the running index"
SETTINGS = {
    "collection": "rag_accelerator_capstone_final",
    "voyage_embed_model": "voyage-4-lite",
    "voyage_dimension": 2048,
    "sparse_model": "Qdrant/bm25",
    "fastembed_version": "0.8.0",
    "dense": "text-dense",
    "sparse": "text-sparse",
    "chunker_version": "1",
    "qdrant_version": "unknown",
}
GOLDEN = Golden(
    questions=[
        {
            "id": "Q1",
            "question": "q",
            "sources": [{"file_path": "official_docs::about/index.md"}, {"file_path": "github_issue::9000001"}],
        }
    ],
    sha256="g" * 64,
)


def facts(**changes) -> dict:
    per = {"Q1": {"faithfulness": 0.9, "coverage": 0.95, "completeness": 0.5}}
    per |= {f"agent:t{n}": {"success": 1.0, "first_attempt": 1.0} for n in range(10)}
    scores = Scores("m", "fm", "j", "voyage-4-lite", "rerank-2.5", "unrecorded", "g" * 64, per).to_dict()
    return {
        "snapshot_sha256": hashlib.sha256(SNAPSHOT).hexdigest(),
        "chunks": 4241,
        "documents": 9,
        "index_settings": SETTINGS,
        "scores": scores,
        **changes,
    }


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path / "work", run_id="run-1")


@pytest.fixture
def inputs(tmp_path: Path, processed: Path) -> dict[str, Path]:
    """The four files the founder passes, in the shapes they have on the Mac."""
    snapshot = tmp_path / "rag_accelerator_capstone_final-123-2026-11-23.snapshot"
    snapshot.write_bytes(SNAPSHOT)
    sources = tmp_path / "sources"
    shutil.copytree(processed, sources)
    # as on the Mac: the docs folder is a symbolic link to another project's folder
    (sources / "fastapi-docs").rename(tmp_path / "docs-elsewhere")
    (sources / "fastapi-docs").symlink_to(tmp_path / "docs-elsewhere")
    docs = load_documents(sources, require_all_sources=True)
    documents = tmp_path / "documents.jsonl"
    write_documents_jsonl(docs, documents)
    scores = tmp_path / "scores.json"
    scores.write_text(json.dumps(facts(documents=len(docs))), encoding="utf-8")
    return {"snapshot": snapshot, "documents": documents, "sources_dir": sources, "scores": scores}


def bootstrap(cfg, inputs, store, **kw):
    kw.setdefault("golden", GOLDEN)
    return publish.bootstrap(cfg, **inputs, store=store, **kw)


def edit(path: Path, **changes) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}), encoding="utf-8")


def test_bootstrap_version(cfg, inputs):
    store = FakeStore()
    result = bootstrap(cfg, inputs, store)
    assert (result.stage, result.status) == ("bootstrap", "ok"), result.details
    name = snapshot_name(SETTINGS["collection"])  # the name evaluate downloads, not the Mac's file name
    assert {k.removeprefix(FOLDER) for k in store.objects if k.startswith(FOLDER)} == {
        ".claim", name, f"{name}.sha256", "documents.jsonl", "sources.tar.gz", "manifests.tar.gz", "report.json",
    }  # fmt: skip
    digest = hashlib.sha256(SNAPSHOT).hexdigest()
    assert store.objects[FOLDER + name] == SNAPSHOT
    assert store.objects[f"{FOLDER}{name}.sha256"] == f"{digest}  {name}\n".encode()
    (entry,) = store.read_index()[0].versions
    assert (entry.seq, entry.tag, entry.date, entry.status, entry.bootstrap) == (
        1, BOOTSTRAP_TAG, "2026-05-14", "published", True,
    )  # fmt: skip
    assert (entry.chunks, entry.snapshot_sha256, entry.snapshot_bytes) == (4241, digest, len(SNAPSHOT))
    assert entry.index_settings == SETTINGS

    report = json.loads(store.objects[FOLDER + "report.json"])
    docs = load_documents(inputs["sources_dir"])
    assert report["bootstrap"] is True and report["tag"] == BOOTSTRAP_TAG
    assert (report["chunks"], report["documents"]) == (4241, len(docs))
    assert report["scores"]["per_question"]["Q1"]["faithfulness"] == 0.9
    assert report["means"] == {"faithfulness": 0.9, "coverage": 0.95, "agent_success": 1.0}
    assert report["golden_sha256"] == "g" * 64 and report["backend_image"] == "unrecorded"
    assert sum(report["category_counts"].values()) == len(docs) == sum(report["counts"].values())


def test_bootstrap_loads_as_a_complete_previous_corpus(cfg, inputs):
    store = FakeStore()
    bootstrap(cfg, inputs, store)
    previous = previous_module.load(store, store.read_index()[0].versions[0])
    docs = load_documents(inputs["sources_dir"])
    assert previous.doc_hashes == {d.meta["file_path"]: d.meta["content_sha256"] for d in docs}
    threads = {str(d.meta["source_id"]) for d in docs if d.meta["source"].startswith("github_")}
    assert previous.recent_ids == threads and threads
    assert previous.template_ref == next(d.meta["repo_commit"] for d in docs if d.meta["source"] == "template_repo")


def test_first_refresh_after_the_bootstrap_builds_and_rescores_it(cfg, inputs):
    """The recorded scores are never the yardstick: the chunker changed, so evaluate rescores May's snapshot."""
    store = FakeStore()
    bootstrap(cfg, inputs, store)
    previous = previous_module.load(store, store.read_index()[0].versions[0])
    pages = {k: v for k, v in previous.doc_hashes.items() if k.startswith(check_changes.DOCS_PREFIX)}
    probe = check_changes.FixtureProbe(docs=pages, template=previous.template_ref)
    assert check_changes.run(cfg, previous, probe, today=date(2026, 12, 24)).details["triggers"] == ["age"]
    current = index_settings(get_settings(), "1.18.3")
    migration = settings_migration(previous, current)
    assert evaluate.rescore_reasons(previous, GOLDEN, ["Q1"], ["agent:t0"], migration=migration)[0] == (
        "settings-migration"
    )

    class Qdrant:
        def restore(self, collection: str, path: Path) -> None:
            self.restored = (collection, path.read_bytes())

    class Backends:
        fingerprint = current

        def collection(self, which: str) -> str:
            return f"{current['collection']}_{which}"

    qdrant = Qdrant()
    evaluate._Previous(cfg, previous, Backends(), store, qdrant).ensure()  # downloads by name, checks the hash
    assert qdrant.restored == (f"{current['collection']}_prev", SNAPSHOT)


def test_the_sources_archive_restores_every_document(cfg, inputs, tmp_path):
    store = FakeStore()
    (inputs["sources_dir"] / "documents.jsonl").write_text("{}")  # May's folder holds the full text here too
    bootstrap(cfg, inputs, store)
    out = tmp_path / "restored"
    with tarfile.open(fileobj=io.BytesIO(store.objects[FOLDER + "sources.tar.gz"])) as archive:
        archive.extractall(out, filter="data")
    assert {p.name for p in (out / "sources").iterdir()} == {"fastapi-docs", "fastapi-template", "github"}

    def hashes(folder: Path) -> dict[str, str]:
        return {d.meta["file_path"]: d.meta["content_sha256"] for d in load_documents(folder, require_all_sources=True)}

    assert hashes(out / "sources") == hashes(inputs["sources_dir"])


def test_the_manifests_archive_holds_the_scores_file(cfg, inputs):
    store = FakeStore()
    bootstrap(cfg, inputs, store)
    with tarfile.open(fileobj=io.BytesIO(store.objects[FOLDER + "manifests.tar.gz"])) as archive:
        kept = archive.extractfile("manifests/bootstrap-scores.json").read()
    assert kept == inputs["scores"].read_bytes()


@pytest.mark.parametrize("target", [None, "store"])
def test_an_archive_that_does_not_restore_is_refused(cfg, inputs, monkeypatch, target):
    """The archive is locked for good, so a dry run checks it too."""
    monkeypatch.setattr(publish, "SUBFOLDERS", ("fastapi-template", "github"))
    store = FakeStore() if target else None
    result = bootstrap(cfg, inputs, store)
    assert result.details["reason"] == "archive-incomplete" and not (store and store.objects)


def test_documents_lines_hold_no_text(cfg, inputs):
    store = FakeStore()
    bootstrap(cfg, inputs, store)
    lines = [json.loads(x) for x in store.objects[FOLDER + "documents.jsonl"].decode().splitlines()]
    allowed = {"file_path", "source", "source_id", "content_sha256", "title", "category"}
    assert lines and all(set(line) <= allowed for line in lines)


def test_dry_run_checks_everything_and_touches_no_bucket(cfg, inputs):
    result = bootstrap(cfg, inputs, None)
    assert result.status == "ok" and result.details["dry_run"] is True
    name = snapshot_name(SETTINGS["collection"])
    assert {p.name for p in (cfg.work_dir / "bootstrap").iterdir()} == {
        f"{name}.sha256", "documents.jsonl", "sources.tar.gz", "manifests.tar.gz", "report.json",
    }  # fmt: skip


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"snapshot_sha256": "0" * 64}, "snapshot-changed"),
        ({"documents": 3}, "documents-mismatch"),
        ({"index_settings": {**SETTINGS, "collection": "other"}}, "settings-mismatch"),
        ({"index_settings": {"collection": "x"}}, "settings-mismatch"),
        ({"scores": {}}, "scores-incomplete"),
        ({"chunks": 0}, "scores-incomplete"),
    ],
)
def test_wrong_facts_are_refused_before_any_write(cfg, inputs, change, reason):
    edit(inputs["scores"], **change)
    store = FakeStore()
    result = bootstrap(cfg, inputs, store)
    assert (result.status, result.details["reason"]) == ("failed", reason) and store.objects == {}


def test_a_question_without_a_score_is_refused(cfg, inputs):
    more = Golden([*GOLDEN.questions, {"id": "Q2", "question": "q", "sources": []}], GOLDEN.sha256)
    result = bootstrap(cfg, inputs, FakeStore(), golden=more)
    assert result.details["reason"] == "scores-incomplete"


def test_scores_from_another_golden_set_are_refused(cfg, inputs):
    result = bootstrap(cfg, inputs, FakeStore(), golden=Golden(GOLDEN.questions, "h" * 64))
    assert result.details["reason"] == "golden-mismatch"


def test_a_golden_source_missing_from_the_corpus_is_refused(cfg, inputs):
    odd = Golden([{"id": "Q1", "question": "q", "sources": [{"file_path": "github_issue::1"}]}], GOLDEN.sha256)
    result = bootstrap(cfg, inputs, FakeStore(), golden=odd)
    assert result.details["reason"] == "golden-mismatch"


def test_sources_that_differ_from_the_recorded_documents_are_refused(cfg, inputs):
    page = inputs["sources_dir"] / "fastapi-docs" / "about" / "index.md"
    page.write_text(page.read_text() + "\nchanged since May\n")
    store = FakeStore()
    result = bootstrap(cfg, inputs, store)
    assert result.details["reason"] == "documents-mismatch" and store.objects == {}


def test_two_pages_with_swapped_contents_are_refused(cfg, inputs):
    """The texts are all there, but under the wrong pages: the next refresh would compare against a wrong map."""
    docs = inputs["sources_dir"] / "fastapi-docs"
    one, two = docs / "about" / "index.md", docs / "resources" / "index.md"
    first, second = one.read_text(), two.read_text()
    one.write_text(second)
    two.write_text(first)
    assert bootstrap(cfg, inputs, FakeStore()).details["reason"] == "documents-mismatch"


def test_bootstrap_refuses_when_an_index_exists(cfg, inputs, bootstrap_version):
    store = FakeStore()
    assert bootstrap(cfg, inputs, store).status == "ok"
    before = dict(store.objects)
    for clean in (False, True):  # listed: --clean-partial must refuse too
        result = bootstrap(cfg, inputs, store, clean_partial=clean)
        assert result.details["reason"] == "already-published"
    assert store.objects == before and store.deleted == []


def test_bootstrap_retry_after_partial_upload(tmp_path, inputs):
    class Dying(FakeStore):
        broken = True

        def _put_file_new(self, key: str, path: Path) -> None:
            if self.broken and key.endswith("report.json"):
                raise StoreError("connection lost")
            super()._put_file_new(key, path)

    def config(run_id: str) -> RefreshConfig:
        return RefreshConfig(work_dir=tmp_path / run_id, run_id=run_id)

    store = Dying()
    assert bootstrap(config("run-1"), inputs, store).details["reason"] == "store-error"
    assert INDEX_KEY not in store.objects and FOLDER + ".claim" in store.objects
    store.broken = False
    assert bootstrap(config("run-2"), inputs, store).details["reason"] == "version exists"
    assert store.deleted == []  # never cleaned without being asked
    store.put("corpus/corpus-2026-05-14.2/keep", b"x")
    assert bootstrap(config("run-3"), inputs, store, clean_partial=True).status == "ok"
    assert store.objects[FOLDER + ".claim"] == b"run-3"
    assert store.deleted and all(key.startswith(FOLDER) for key in store.deleted)
    assert store.deleted[-1] == FOLDER + ".claim"  # last, so an interrupted clean still looks claimed


def test_clean_partial_refuses_a_listed_version_by_itself(cfg, inputs):
    store = FakeStore()
    bootstrap(cfg, inputs, store)
    with pytest.raises(ValueError, match="lists a version"):
        store.clean_partial_bootstrap()
    assert store.deleted == []


def test_a_clean_during_an_upload_stops_that_upload_from_being_listed(cfg, inputs):
    """``index.json`` is the lock: even a clean straight before the index write makes that write a conflict."""

    class Cleaned(FakeStore):
        def write_index(self, idx, *, if_match):
            self.clean_partial_bootstrap()  # another run's --clean-partial, in the last possible moment
            super().write_index(idx, if_match=if_match)

    store = Cleaned()
    assert bootstrap(cfg, inputs, store).details["reason"] == "index-conflict"
    assert store.read_index()[0].versions == []


def test_a_second_clean_takes_the_lock_from_the_first():
    store = FakeStore()
    first = store.clean_partial_bootstrap()
    second = store.clean_partial_bootstrap()
    assert first != second == store.read_index()[1]
    with pytest.raises(IndexConflict):
        store.write_index(store.read_index()[0], if_match=first)


def test_two_cleans_at_once_never_both_hold_the_lock():
    class Racing(FakeStore):
        raced = False

        def _put_bytes(self, key, body, *, if_match, content_type=None):
            if not self.raced:
                self.raced = True
                self.clean_partial_bootstrap()
            super()._put_bytes(key, body, if_match=if_match, content_type=content_type)

    store = Racing()
    store.put(FOLDER + "report.json", b"x")
    with pytest.raises(IndexConflict):
        store.clean_partial_bootstrap()


def test_clean_partial_deletes_nothing_when_an_input_is_wrong(cfg, inputs):
    store = FakeStore()
    store.put(FOLDER + ".claim", b"old")
    edit(inputs["scores"], snapshot_sha256="0" * 64)
    assert bootstrap(cfg, inputs, store, clean_partial=True).status == "failed"
    assert store.deleted == []


def test_an_index_written_during_the_upload_is_a_conflict(cfg, inputs):
    class Racing(FakeStore):
        def _put_file_new(self, key: str, path: Path) -> None:
            super()._put_file_new(key, path)
            if INDEX_KEY not in self.objects:
                self.put(INDEX_KEY, b'{"schema_version": 1, "versions": []}')

    result = bootstrap(cfg, inputs, Racing())
    assert result.details["reason"] == "index-conflict"


# --- the command line ---


def argv(cfg, inputs, *extra: str) -> list[str]:
    return [
        "--bootstrap", "--snapshot", str(inputs["snapshot"]), "--documents", str(inputs["documents"]),
        "--sources", str(inputs["sources_dir"]), "--scores", str(inputs["scores"]),
        "--work-dir", str(cfg.work_dir), "--run-id", "run-1", *extra,
    ]  # fmt: skip


def test_the_command_is_a_dry_run_without_publish(cfg, inputs, monkeypatch, capsys):
    monkeypatch.setattr(golden_module, "load_with_env_full", lambda: GOLDEN)
    monkeypatch.setattr(publish, "open_write_store", lambda: pytest.fail("a dry run opens no store"))
    assert refresh.main(argv(cfg, inputs)) == 0
    assert "stage=bootstrap status=ok" in (out := capsys.readouterr().out) and "dry run" in out


def test_the_command_publishes_with_publish(cfg, inputs, monkeypatch, capsys):
    store = FakeStore()
    monkeypatch.setattr(golden_module, "load_with_env_full", lambda: GOLDEN)
    monkeypatch.setattr(publish, "open_write_store", lambda: store)
    assert refresh.main(argv(cfg, inputs, "--publish")) == 0
    assert store.read_index()[0].versions[0].tag == BOOTSTRAP_TAG
    assert refresh.main(argv(cfg, inputs, "--publish", "--clean-partial")) == 1
    assert "already-published" in capsys.readouterr().err


# --- the committed facts about May's corpus ---


def test_committed_facts_are_the_5_december_results():
    """Pinned here, not read from ``eval_results/``: the next evaluation run overwrites those files."""
    recorded = json.loads((golden_module.PUBLIC_PATH.parent / "bootstrap_scores.json").read_text())
    scores = Scores.from_dict(recorded["scores"])
    questions = [q["id"] for q in golden_module.load().questions]
    means = decide.figures(scores, questions, decide.agent_ids(scores))
    assert means == pytest.approx({"faithfulness": 0.900, "coverage": 0.935, "agent_success": 0.9}, abs=1e-6)
    assert (scores.model, scores.judge_model) == ("gemini-3.8-flash", "gemini-3.8-flash")
    assert len(scores.per_question) == 12 + 10
    assert scores.per_question["Q1"] == {"faithfulness": 1.0, "coverage": 0.8519, "completeness": 1.0}
    pinned = json.dumps(scores.per_question, sort_keys=True).encode()
    assert hashlib.sha256(pinned).hexdigest() == "3f0808e49af569746405564f490bdef501eea1297a05892f13c98dad8cbdf396"
    assert (recorded["chunks"], recorded["documents"]) == (4241, 514)
    assert recorded["snapshot_sha256"].startswith("762a6402")
    assert recorded["index_settings"]["chunker_version"] == "1"
