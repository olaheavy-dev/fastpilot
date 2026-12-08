"""The ``build`` and ``index`` stages, offline: fakes for Gemini, Voyage and Qdrant, synthetic sources only."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from github_fakes import BASE, issue, write_fetched

import corpus.index as index_module
from app.components.vector_names import index_settings
from app.config import get_settings
from corpus import manifest as manifests
from corpus import refresh
from corpus.budget import Budget, BudgetExceeded
from corpus.categorise import CATEGORIES
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import PreviousCorpus
from corpus.schema import Scores
from corpus.sources import template
from corpus.stages import build as build_stage
from corpus.stages import index as index_stage

RECENT = ["9000001", "9000002"]
EMAIL, KEY = "user@example.com", "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2"


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1")


@pytest.fixture(autouse=True)
def _offline_overview(monkeypatch):
    """Gitingest is not part of these tests: the overview is a one-line file."""

    def fake(clone_dir, overview_path, *, ref=None):
        # like Gitingest, the text names the local folder
        overview_path.write_text(f"# Overview\n\nRelease {ref}.\nDirectory: {clone_dir}\n", encoding="utf-8")

    monkeypatch.setattr(template, "write_overview", fake)


def fetch_ok(cfg: RefreshConfig, **write) -> None:
    """A fetched/ folder and the ok fetch manifest that goes with it."""
    sizes = {"docs": 12, "template_files": 5, "issues": 4, "discussions": 3} | write
    write_fetched(cfg.work_dir / "fetched", **sizes)
    details = {"template_ref": "v1.2.3", "recent_ids": RECENT, "pinned_problems": [{"id": "x", "reason": "y"}]}
    manifests.write(Manifest(stage="fetch", run_id=cfg.run_id, status="ok", details=details), cfg.work_dir)


class Gemini:
    """A fake categoriser: answers one category, counts calls."""

    def __init__(self, answer: str = "routing"):
        self.answer, self.prompts = answer, []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answer


def previous_corpus(category_counts: dict[str, int] | None = None, **kw) -> PreviousCorpus:
    from corpus.schema import parse_index

    version = parse_index((Path(__file__).parent / "fixtures" / "index_v1.json").read_bytes()).versions[0]
    defaults = dict(
        version=version,
        counts={},
        category_counts=category_counts or {},
        doc_hashes={},
        template_ref="v1.0.0",
        recent_ids=frozenset(),
        scores=Scores.from_dict(
            json.loads((Path(__file__).parent / "fixtures" / "bootstrap_report.json").read_text())["scores"]
        ),
        golden_sha256="a" * 64,
        # what the bootstrap index was built with: today's settings, but chunker "1"
        index_settings={**index_settings(get_settings(), "1.18.3"), "chunker_version": "1"},
    )
    return PreviousCorpus(**(defaults | kw))


def build(cfg, previous=None, call=None, budget=None, **kw) -> Manifest:
    return build_stage.run(cfg, previous, call=call or Gemini(), budget=budget or Budget(cfg), **kw)


def read_documents(cfg: RefreshConfig) -> list[dict]:
    return [json.loads(line) for line in build_stage.documents_path(cfg).read_text(encoding="utf-8").splitlines()]


# --- build: categories ---


def test_every_document_gets_a_category(cfg):
    fetch_ok(cfg)
    gemini = Gemini("routing")
    manifest = build(cfg, call=gemini)
    assert manifest.status == "ok", manifest.details
    documents = read_documents(cfg)
    assert len(documents) == manifest.counts["documents"] > 20
    assert all(d["category"] in CATEGORIES for d in documents)
    assert sum(manifest.details["category_counts"].values()) == len(documents)
    # the adapter gave the model each thread's text and its labels (not a bare Haystack document)
    assert any("Invented description" in p for p in gemini.prompts)


def test_general_share_cap():
    cfg = RefreshConfig(work_dir=Path("."), run_id="r")
    over = build_stage.category_failures(cfg, {"general": 7, "routing": 93}, None)
    assert [f["check"] for f in over] == ["general-share"]
    assert build_stage.category_failures(cfg, {"general": 6, "routing": 94}, None) == []  # exactly 6% passes


def test_a_run_with_too_many_general_documents_fails(cfg):
    fetch_ok(cfg)
    manifest = build(cfg, call=Gemini("general"))
    assert manifest.status == "failed" and manifest.details["reason"] == "invalid-build"
    assert [f["check"] for f in manifest.details["failures"]] == ["general-share"]
    assert not build_stage.documents_path(cfg).exists()


def test_a_failed_build_keeps_its_output_and_names_the_general_files(cfg):
    fetch_ok(cfg)
    manifest = build(cfg, call=Gemini("general"))
    failure = manifest.details["failures"][0]
    assert failure["check"] == "general-share"
    failed_file = build_stage.documents_path(cfg).with_name("documents.failed.jsonl")
    kept = [json.loads(line) for line in failed_file.read_text(encoding="utf-8").splitlines()]
    assert set(failure["general_files"]) == {d["file_path"] for d in kept if d["category"] == "general"}
    assert failure["general_files"]
    assert manifest.details["reasked_general"] == manifest.details["stayed_general"] > 0
    text = json.dumps(manifest.__dict__)
    for private in ("Synthetic issue", "Synthetic discussion", "Invented"):
        assert private not in text
    manifests.write(manifest, cfg.work_dir)
    with pytest.raises(RuntimeError, match="build manifest"):
        run_index(cfg)  # index refuses a failed build, and never reads the failed file


def test_the_manifest_counts_documents_asked_again_after_general(cfg):
    fetch_ok(cfg)

    class Flip(Gemini):
        def __call__(self, prompt: str) -> str:
            self.prompts.append(prompt)
            return "routing" if "most specific category" in prompt else "general"

    manifest = build(cfg, call=Flip())
    assert manifest.status == "ok", manifest.details
    assert manifest.details["reasked_general"] == manifest.details["categorised_by_model"] > 0
    assert manifest.details["stayed_general"] == 0
    assert manifest.counts["model_calls"] == 2 * manifest.details["categorised_by_model"]


def test_a_build_stopped_by_budget_keeps_its_answers_for_the_retry(cfg):
    fetch_ok(cfg)
    small = replace(cfg, max_model_calls=3)
    with pytest.raises(BudgetExceeded):
        build(small, budget=Budget(small), call=Gemini("routing"))
    saved = build_stage.cache_path(cfg)
    assert len(saved.read_text(encoding="utf-8").splitlines()) == 3
    first_line = json.loads(saved.read_text(encoding="utf-8").splitlines()[0])
    assert first_line.keys() == {"content_sha256", "category", "fingerprint"}
    retry = Gemini("routing")
    manifest = build(cfg, call=retry)
    assert manifest.status == "ok", manifest.details
    first = Gemini("routing")
    fresh_cfg = replace(cfg, work_dir=cfg.work_dir / "fresh")
    fetch_ok(fresh_cfg)
    build(fresh_cfg, call=first)
    assert len(retry.prompts) == len(first.prompts) - 3  # the three answered documents cost nothing again
    assert saved.exists()  # a later build does not delete it


def test_a_model_error_keeps_the_calls_already_made_in_the_spend(cfg, monkeypatch):
    """Codex round 2, PR #105: two answers, then Gemini raises. All three calls were sent (the third may have
    been billed), so the failed manifest's spend counts 3 and the retry starts from 3 (R8)."""
    fetch_ok(cfg)
    manifests.write(Manifest(stage="check-changes", run_id=cfg.run_id, status="ok"), cfg.work_dir)
    manifests.write(Manifest(stage="validate", run_id=cfg.run_id, status="ok"), cfg.work_dir)
    attempts: list[float] = []

    class Breaks(Gemini):
        def __call__(self, prompt: str) -> str:
            if len(self.prompts) == 2:
                self.prompts.append(prompt)
                raise RuntimeError("gemini down")
            return super().__call__(prompt)

    def stage(ctx):
        attempts.append(ctx.budget.spent()["model_calls"])
        return build_stage.run(ctx.cfg, None, call=Breaks(), budget=ctx.budget, cache={})

    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {**refresh._STAGE_FUNCS, "build": stage})
    argv = ["--work-dir", str(cfg.work_dir), "--run-id", cfg.run_id, "--stage", "build"]
    assert refresh.main(argv) == 1
    failed = manifests.read("build", cfg.work_dir)
    assert failed.details["reason"] == "error" and failed.details["spent"]["model_calls"] == 3
    assert refresh.main(argv) == 1
    assert attempts == [0, 3]
    assert manifests.read("build", cfg.work_dir).details["spent"]["model_calls"] == 6


def test_the_build_charges_each_call_once(cfg):
    fetch_ok(cfg)
    budget = Budget(cfg)
    gemini = Gemini("routing")
    manifest = build(cfg, call=gemini, budget=budget)
    assert manifest.counts["model_calls"] == len(gemini.prompts) == budget.spent()["model_calls"]


def test_saved_answers_with_a_bad_line_or_unknown_category_are_skipped(tmp_path):
    path = tmp_path / "c.jsonl"

    def rec(key, category, fingerprint="fp"):
        return json.dumps({"content_sha256": key, "category": category, "fingerprint": fingerprint})

    lines = [rec("a", "routing"), "not json", rec("b", "nope"), rec("a", "database"), "[1]", rec("c", "routing", "old")]
    lines.append('{"content_sha256": "d", "category": "routing"}')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert build_stage.load_answers(path, "fp") == {"a": "database"}  # other or missing fingerprints are skipped
    assert build_stage.load_answers(tmp_path / "missing.jsonl", "fp") == {}


def test_a_changed_model_or_prompt_does_not_use_saved_answers(cfg, monkeypatch):
    from corpus import categorise

    fetch_ok(cfg)
    first = Gemini("routing")
    build(cfg, call=first)
    same = Gemini("routing")
    build(cfg, call=same)
    assert same.prompts == []
    monkeypatch.setitem(categorise.CATEGORY_DESCRIPTIONS, "routing", "a changed description")
    changed_prompt = Gemini("routing")
    build(cfg, call=changed_prompt)
    assert len(changed_prompt.prompts) == len(first.prompts)
    monkeypatch.setattr(get_settings(), "categoriser_model", "another-model")
    changed_model = Gemini("routing")
    build(cfg, call=changed_model)
    assert len(changed_model.prompts) == len(first.prompts)


def test_a_torn_last_line_does_not_swallow_the_next_answer(tmp_path):
    path = tmp_path / "cache" / "c.jsonl"
    path.parent.mkdir()
    path.write_text('{"content_sha256": "a", "category": "rou', encoding="utf-8")  # killed mid-write
    build_stage._answer_saver(path, "fp")("b", "database")
    assert build_stage.load_answers(path, "fp") == {"b": "database"}


def test_category_shift_beyond_margin_fails():
    cfg = RefreshConfig(work_dir=Path("."), run_id="r")
    before = {"routing": 40, "database": 60}
    beyond = build_stage.category_failures(cfg, {"routing": 50, "database": 50}, before)  # 0.40 -> 0.50 = +25%
    assert [(f["check"], f["category"]) for f in beyond] == [("category-shift", "routing")]  # database: -17%, within
    within = build_stage.category_failures(cfg, {"routing": 46, "database": 54}, before)  # +15% and -10%
    assert within == []


def test_a_new_category_has_nothing_to_shift_from():
    cfg = RefreshConfig(work_dir=Path("."), run_id="r")
    assert build_stage.category_failures(cfg, {"routing": 50, "testing_debugging": 50}, {"routing": 100}) == [
        {
            "check": "category-shift",
            "category": "routing",
            "share": 0.5,
            "previous_share": 1.0,
            "max_relative": 0.2,
        }
    ]


# --- build: the category re-baseline (C1) ---


def settled_previous(category_counts: dict[str, int]) -> PreviousCorpus:
    """A previous version that is neither the bootstrap nor built with other settings: shares are compared."""
    base = previous_corpus(category_counts)
    current = index_settings(get_settings(), "1.18.3")
    return replace(base, version=replace(base.version, bootstrap=False), index_settings=current)


def test_the_first_refresh_after_the_bootstrap_rebaselines_the_category_shares(cfg):
    """Spec, "The categoriser": the first refresh re-baselines the shares (the model will not copy May's calls)."""
    fetch_ok(cfg)
    boot = previous_corpus({"core_concepts": 50, "database": 50})  # bootstrap: true, chunker "1"
    manifest = build(cfg, boot, call=Gemini("routing"))  # every share moves: routing 0% -> 100%
    assert manifest.status == "ok", manifest.details
    assert manifest.details["category_rebaseline"] is True
    # the general cap still applies on a re-baseline run
    build_stage.cache_path(cfg).unlink()  # the saved answers would otherwise stand in for the model
    general = build(cfg, boot, call=Gemini("general"))
    assert [f["check"] for f in general.details["failures"]] == ["general-share"]


def test_a_settings_migration_rebaselines_the_category_shares(cfg):
    fetch_ok(cfg)
    previous = settled_previous({"core_concepts": 50, "database": 50})
    migrated = replace(previous, index_settings={**previous.index_settings, "chunker_version": "1"})
    manifest = build(cfg, migrated, call=Gemini("routing"))
    assert manifest.status == "ok" and manifest.details["category_rebaseline"] is True


def test_a_settled_previous_still_checks_the_share_shift(cfg):
    fetch_ok(cfg)
    manifest = build(cfg, settled_previous({"core_concepts": 50, "database": 50}), call=Gemini("routing"))
    assert manifest.status == "failed" and manifest.details["category_rebaseline"] is False
    assert {f["check"] for f in manifest.details["failures"]} == {"category-shift"}


# --- build: documents, hashes, paths ---


def test_file_path_is_stable_and_safe(cfg, tmp_path):
    fetch_ok(cfg)
    build(cfg)
    first = read_documents(cfg)
    build(cfg)  # a second run over the same fetch gives the same documents in the same order
    assert read_documents(cfg) == first
    paths = [d["file_path"] for d in first]
    assert len(paths) == len(set(paths))
    assert build_stage.unsafe_paths(paths) == []
    assert any(p.startswith("official_docs::") for p in paths) and any(p.startswith("github_issue::") for p in paths)
    assert "backend/app/module_0.py" in paths and "_repo_overview.md" in paths


def test_unsafe_paths_are_named():
    bad = ["../etc/passwd", "/abs/x.py", "a\\b.py", "a/../b.py", "a\x00b", "official_docs::x//y.md", ""]
    assert build_stage.unsafe_paths(bad + ["official_docs::a/b/index.md", "backend/app/x.py"]) == bad


def test_an_unsafe_path_fails_the_build(cfg, monkeypatch):
    fetch_ok(cfg)
    monkeypatch.setattr(build_stage, "unsafe_paths", lambda paths: ["x"])
    manifest = build(cfg)
    assert manifest.status == "failed"
    assert manifest.details["failures"][0] == {"check": "unsafe-file-path", "documents": 1}


def test_redaction_at_build(cfg):
    """A thread with an email and a key loses both, in the file, in the hash and in what gets indexed."""
    fetch_ok(cfg, issues=0)
    leaky = issue(50, body=f"Mail me at {EMAIL} or use {KEY} to test.", title=f"Contact {EMAIL}")
    record = {"issue": leaky, "comments": [], "reason": "all-time"}
    (cfg.work_dir / "fetched" / "github" / "issues" / f"{leaky['number']}.json").write_text(json.dumps(record))
    manifest = build(cfg)
    assert manifest.status == "ok", manifest.details
    thread = next(d for d in read_documents(cfg) if d["source_id"] == str(leaky["number"]))
    text = (build_stage.processed_dir(cfg) / "github" / f"issue-{leaky['number']}.md").read_text(encoding="utf-8")
    assert EMAIL not in text and KEY not in text
    assert "[REDACTED-EMAIL]" in text and "[REDACTED-API_KEY_SK]" in text
    assert thread["content_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()  # hashed after redaction
    assert EMAIL not in thread["title"]
    everything = build_stage.documents_path(cfg).read_text(encoding="utf-8")
    assert EMAIL not in everything and KEY not in everything


def test_redaction_leaves_docs_and_template_alone(cfg):
    fetch_ok(cfg)
    docs = cfg.work_dir / "fetched" / "fastapi-template" / "backend" / "app" / "module_0.py"
    docs.write_text(f'CONTACT = "{EMAIL}"\n', encoding="utf-8")
    build(cfg)
    kept = (build_stage.processed_dir(cfg) / "fastapi-template" / "backend" / "app" / "module_0.py").read_text()
    assert EMAIL in kept  # source code is not redacted; only threads (people's writing) are


def test_hashes_in_documents_jsonl_match_the_processed_files(cfg):
    from corpus.build import load_documents

    fetch_ok(cfg)
    build(cfg)
    loaded = {d.meta["file_path"]: d.meta["content_sha256"] for d in load_documents(build_stage.processed_dir(cfg))}
    assert {d["file_path"]: d["content_sha256"] for d in read_documents(cfg)} == loaded


# --- build: the manifest ---


def test_manifest_carries_what_publish_needs_and_no_text(cfg):
    fetch_ok(cfg)
    manifest = build(cfg)
    d = manifest.details
    assert set(d["counts"]) == {"official_docs", "template_repo", "github_issue", "github_discussion"}
    assert sum(d["counts"].values()) == manifest.counts["documents"]
    assert d["template_ref"] == "v1.2.3" and d["recent_ids"] == RECENT  # passed through from fetch, not recomputed
    assert "pinned_problems" not in d  # that is golden-health's
    text = json.dumps(manifest.__dict__)
    for private in ("Synthetic issue", "Synthetic discussion", "Invented", "test-user"):
        assert private not in text


def test_categoriser_calls_are_charged_to_the_budget(cfg):
    fetch_ok(cfg)
    budget = Budget(cfg)
    gemini = Gemini()
    manifest = build(cfg, call=gemini, budget=budget)
    assert len(gemini.prompts) > 0
    assert manifest.counts["model_calls"] == len(gemini.prompts) == budget.spent()["model_calls"]


def test_a_spent_model_budget_stops_the_build(cfg):
    fetch_ok(cfg)
    small = replace(cfg, max_model_calls=3)
    budget = Budget(small)
    with pytest.raises(BudgetExceeded):
        build(small, budget=budget)
    assert budget.spent()["model_calls"] == 3  # the calls that were made are on the record


def test_build_needs_the_fetch_manifest(cfg):
    write_fetched(cfg.work_dir / "fetched", docs=12, template_files=5, issues=4, discussions=3)
    with pytest.raises(RuntimeError, match="fetch manifest"):
        build(cfg)


def test_stages_are_registered_by_name():
    assert refresh._STAGE_FUNCS["build"] is build_stage.stage
    assert refresh._STAGE_FUNCS["index"] is index_stage.stage


# --- index ---


class FakeQdrant:
    """The two REST calls the stage makes."""

    def __init__(self, snapshot: bytes = b"snapshot-bytes", version: str = "1.18.3"):
        self.payload, self.version_text, self.calls = snapshot, version, []

    def version(self) -> str:
        return self.version_text

    def snapshot(self, collection: str, dest: Path, max_bytes: int) -> int:
        self.calls.append((collection, max_bytes))
        if len(self.payload) > max_bytes:
            raise index_stage.SnapshotTooLarge
        dest.write_bytes(self.payload)
        return len(self.payload)


def fake_build(points: int, tokens: int = 1000):
    seen = {}

    def build_fn(documents, *, qdrant_url, api_key, collection, usage=None):
        seen.update(documents=documents, url=qdrant_url, key=api_key, collection=collection)
        if usage is not None:
            usage["embed_tokens"] = tokens
        return points

    build_fn.seen = seen
    return build_fn


@pytest.fixture
def built(cfg):
    fetch_ok(cfg)
    manifest = build(cfg)
    assert manifest.status == "ok"
    manifests.write(manifest, cfg.work_dir)
    return cfg


def run_index(
    cfg, previous=None, *, points=100, qdrant=None, budget=None, build_fn=None, qdrant_url="http://q", **kw
) -> Manifest:
    return index_stage.run(
        cfg,
        previous,
        qdrant_url=qdrant_url,
        api_key="k",
        budget=budget or Budget(cfg),
        qdrant=qdrant or FakeQdrant(),
        build=build_fn or fake_build(points),
        **kw,
    )


def test_index_writes_the_snapshot_and_its_hash(built):
    manifest = run_index(built, previous_corpus(), points=4241)
    assert manifest.status == "ok", manifest.details
    snapshot = index_stage.index_dir(built) / "rag_accelerator_capstone_final.snapshot"
    digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    assert (index_stage.index_dir(built) / f"{snapshot.name}.sha256").read_text() == f"{digest}  {snapshot.name}\n"
    assert manifest.details["snapshot_sha256"] == digest and manifest.counts["snapshot_bytes"] == len(b"snapshot-bytes")


def test_index_settings_come_from_app_settings(built, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "qdrant_collection", "custom_collection")
    monkeypatch.setattr(settings, "voyage_embed_model", "voyage-test")
    monkeypatch.setattr(settings, "voyage_dimension", 512)
    monkeypatch.setattr(settings, "sparse_model", "sparse-test")
    build_fn = fake_build(100)
    manifest = run_index(built, None, build_fn=build_fn, qdrant=FakeQdrant(version="9.9.9"))
    fingerprint = manifest.details["index_settings"]
    assert fingerprint == index_settings(settings, "9.9.9")
    assert (fingerprint["collection"], fingerprint["voyage_embed_model"]) == ("custom_collection", "voyage-test")
    assert (fingerprint["voyage_dimension"], fingerprint["sparse_model"]) == (512, "sparse-test")
    names = (fingerprint["dense"], fingerprint["sparse"], fingerprint["chunker_version"])
    assert names == ("text-dense", "text-sparse", "2")
    assert build_fn.seen["collection"] == "custom_collection"  # the collection is read from Settings too


def test_chunks_are_points_count(built, monkeypatch):
    """The real ``build_index`` against a Qdrant that holds fewer points than the writer wrote."""

    class Pipeline:
        def run(self, data, include_outputs_from=None):
            return {"writer": {"documents_written": 100}, "dense_embedder": {"meta": {"total_tokens": 1234}}}

    monkeypatch.setattr(index_module, "create_hybrid_pipeline", lambda **kw: (Pipeline(), {
        "voyage_model": "m", "embedding_dimension": 8, "sparse_model": "s"}))
    monkeypatch.setattr(index_module, "_qdrant_client", lambda url, key: SimpleNamespace(
        get_collection=lambda name: SimpleNamespace(points_count=90)))
    manifest = run_index(built, previous_corpus(), build_fn=index_module.build_index, points=0)
    assert manifest.counts["chunks"] == 90  # Qdrant's count, not the writer's 100
    assert manifest.counts["embed_tokens"] == 1234


def test_chunk_count_guard(built):
    previous = previous_corpus()  # 4241 chunks, same chunker version "1" (see below)
    same = replace(previous, index_settings={**previous.index_settings, "chunker_version": "2"})
    expected = previous.version.chunks
    ok = run_index(built, same, points=int(expected * 1.25))
    assert ok.status == "ok", ok.details
    too_many = run_index(built, same, points=int(expected * 1.25) + 5)
    assert too_many.status == "failed" and too_many.details["failures"][0]["check"] == "chunk-count"
    too_few = run_index(built, same, points=int(expected * 0.75) - 5)
    assert too_few.status == "failed" and too_few.details["failures"][0]["check"] == "chunk-count"


def test_max_chunks_applies_even_within_tolerance(built):
    previous = previous_corpus()
    same = replace(previous, index_settings={**previous.index_settings, "chunker_version": "2"})
    cfg = replace(built, max_chunks=4300)
    within_tolerance = run_index(cfg, same, points=4400)  # within 25% of 4241, above the cap
    assert within_tolerance.status == "failed"
    assert [f["check"] for f in within_tolerance.details["failures"]] == ["max-chunks"]


def test_a_chunker_version_change_skips_the_tolerance_but_not_the_cap(built):
    previous = previous_corpus()  # built with chunker "1"; this run is "2"
    assert index_stage.settings_migration(previous, index_settings(get_settings(), "1.18.3")) is True
    migrated = run_index(built, previous, points=3296)  # 22% fewer, as measured on May's data
    assert migrated.status == "ok" and migrated.details["settings_migration"] is True
    wild = run_index(built, previous, points=1000)  # far below the old count: no tolerance on this run
    assert wild.status == "ok"
    capped = run_index(replace(built, max_chunks=3000), previous, points=3296)
    assert [f["check"] for f in capped.details["failures"]] == ["max-chunks"]


@pytest.mark.parametrize("field", ["qdrant_version", "fastembed_version", "chunker_version"])
def test_a_provenance_only_difference_is_a_migration(field):
    """I3 (founder, 6 Dec 2026, "Split the list"): provenance is recorded, never blocks; it takes the migration path."""
    current = index_settings(get_settings(), "1.18.3")
    previous = replace(previous_corpus(), index_settings={**current, field: "older"})
    assert index_stage.settings_migration(previous, current) is True


def test_another_settings_change_is_not_a_migration():
    previous = previous_corpus()
    current = index_settings(get_settings(), "1.18.3")
    assert index_stage.settings_migration(previous, {**current, "voyage_embed_model": "other"}) is False
    assert index_stage.settings_migration(None, current) is False
    assert index_stage.settings_migration(replace(previous, index_settings=current), current) is False


def test_snapshot_size_cap(built):
    qdrant = FakeQdrant(snapshot=b"x" * (2 * 1024 * 1024 + 1))
    manifest = run_index(replace(built, max_snapshot_mb=2), None, qdrant=qdrant)
    assert manifest.status == "failed"
    assert manifest.details["failures"] == [{"check": "snapshot-size", "max_mb": 2}]
    assert qdrant.calls == [("rag_accelerator_capstone_final", 2 * 1024 * 1024)]
    assert not list(index_stage.index_dir(built).glob("*.snapshot*"))  # nothing oversized is kept
    exactly = run_index(replace(built, max_snapshot_mb=2), None, qdrant=FakeQdrant(snapshot=b"x" * (2 * 1024 * 1024)))
    assert exactly.status == "ok"


def test_voyage_tokens_are_charged_and_a_limit_stops_the_run(built):
    budget = Budget(built)
    run_index(built, None, budget=budget, build_fn=fake_build(100, tokens=4321))
    assert budget.spent()["embed_tokens"] == 4321
    small = replace(built, max_embed_tokens=100)
    with pytest.raises(BudgetExceeded):
        run_index(small, None, build_fn=fake_build(100, tokens=5000), budget=Budget(small))


def test_a_failed_index_charges_the_voyage_tokens_and_a_retry_starts_from_them(built, monkeypatch):
    """Codex review, PR #105: Voyage paid, then FastEmbed or Qdrant failed. The failed manifest must record the
    tokens (R8), so the retry sees what is left of ``max_embed_tokens``, not the full allowance."""
    for name in ("check-changes", "validate"):
        manifests.write(Manifest(stage=name, run_id=built.run_id, status="ok"), built.work_dir)
    attempts: list[float] = []

    def paid_then_failed(documents, *, qdrant_url, api_key, collection, usage=None):
        usage["embed_tokens"] = 3000  # the dense embedder returned; the writer then failed
        raise RuntimeError("qdrant down")

    def stage(ctx):
        attempts.append(ctx.budget.spent()["embed_tokens"])
        return run_index(ctx.cfg, None, budget=ctx.budget, build_fn=paid_then_failed)

    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {**refresh._STAGE_FUNCS, "index": stage})
    argv = ["--work-dir", str(built.work_dir), "--run-id", built.run_id, "--stage", "index"]
    assert refresh.main(argv) == 1
    failed = manifests.read("index", built.work_dir)
    assert failed.status == "failed" and failed.details["spent"]["embed_tokens"] == 3000
    assert refresh.main(argv) == 1
    assert attempts == [0, 3000]  # the retry starts from the failed attempt's tokens
    assert manifests.read("index", built.work_dir).details["spent"]["embed_tokens"] == 6000


@index_module.component
class _NoSparse:
    """Stands in for FastEmbed so no model is loaded; the run fails before it is reached."""

    def __init__(self, **kwargs):
        pass

    @index_module.component.output_types(documents=list[index_module.Document])
    def run(self, documents: list[index_module.Document]):
        return {"documents": documents}


def test_a_voyage_failure_partway_is_charged_and_carried_to_the_retry(built, monkeypatch):
    """The real ``build_index`` with Voyage failing on its second batch: the first batch's tokens are in the failed
    manifest's spend, and the retry starts from them."""
    for name in ("check-changes", "validate"):
        manifests.write(Manifest(stage=name, run_id=built.run_id, status="ok"), built.work_dir)

    class Batches:
        def __init__(self):
            self.calls = 0

        def embed(self, texts, **kwargs):
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("voyage down")
            return SimpleNamespace(embeddings=[[0.0] for _ in texts], total_tokens=250)

    real_pipeline = index_module.create_hybrid_pipeline

    def pipeline_with_fake_client(**kw):
        pipeline, config = real_pipeline(**kw)
        voyage = pipeline.get_component("dense_embedder").embedder
        voyage.client, voyage.batch_size = Batches(), 1  # one chunk per batch: the second batch fails
        return pipeline, config

    monkeypatch.setattr(index_module, "FastembedSparseDocumentEmbedder", _NoSparse)
    monkeypatch.setattr(index_module, "configure_system_trust_store", lambda: None)
    monkeypatch.setattr(index_module, "create_hybrid_pipeline", pipeline_with_fake_client)
    settings = get_settings()
    monkeypatch.setattr(settings, "voyage_api_key", "test-key")
    attempts: list[float] = []

    def stage(ctx):
        attempts.append(ctx.budget.spent()["embed_tokens"])
        return run_index(ctx.cfg, None, budget=ctx.budget, build_fn=index_module.build_index)

    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {**refresh._STAGE_FUNCS, "index": stage})
    argv = ["--work-dir", str(built.work_dir), "--run-id", built.run_id, "--stage", "index"]
    assert refresh.main(argv) == 1
    assert manifests.read("index", built.work_dir).details["spent"]["embed_tokens"] == 250
    assert refresh.main(argv) == 1
    assert attempts == [0, 250]


def test_an_embedding_that_cannot_fit_is_refused_before_voyage(built):
    tiny = replace(built, max_embed_tokens=10)
    build_fn = fake_build(100)
    with pytest.raises(BudgetExceeded):
        run_index(tiny, None, build_fn=build_fn, budget=Budget(tiny))
    assert build_fn.seen == {}  # no Voyage call was made


def test_indexed_documents_carry_their_category_and_file_path(built):
    build_fn = fake_build(100)
    run_index(built, None, build_fn=build_fn)
    docs = build_fn.seen["documents"]
    assert docs and all(d.meta["category"] in CATEGORIES and d.meta["file_path"] for d in docs)
    assert build_fn.seen["url"] == "http://q" and build_fn.seen["key"] == "k"


def test_the_manifest_has_settings_and_counts_only(built):
    text = json.dumps(run_index(built, previous_corpus(), points=3296).__dict__)
    for private in ("Synthetic", "Invented", "test-user"):
        assert private not in text


# --- the Qdrant REST helper ---


class Rest:
    """A ``requests``-like session for the snapshot calls."""

    def __init__(self, body: bytes):
        self.body, self.log = body, []

    def get(self, url, **kw):
        self.log.append(("GET", url))
        if url.endswith("/"):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"version": "1.18.3"})
        body = self.body

        class Streamed:
            def __enter__(self_):
                return self_

            def __exit__(self_, *a):
                return False

            def raise_for_status(self_):
                pass

            def iter_content(self_, chunk_size):
                yield from (body[i : i + 4] for i in range(0, len(body), 4))

        return Streamed()

    def post(self, url, **kw):
        self.log.append(("POST", url))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": {"name": "snap-1.snapshot"}})

    def delete(self, url, **kw):
        self.log.append(("DELETE", url))


def test_rest_snapshot_downloads_then_deletes_it_on_the_server(tmp_path):
    session = Rest(b"0123456789")
    qdrant = index_stage.QdrantHttp("http://q/", "key", session)
    assert qdrant.version() == "1.18.3"
    assert qdrant.snapshot("c", tmp_path / "c.snapshot", 100) == 10
    assert (tmp_path / "c.snapshot").read_bytes() == b"0123456789"
    assert [m for m, _ in session.log] == ["GET", "POST", "GET", "DELETE"]
    assert session.log[-1][1] == "http://q/collections/c/snapshots/snap-1.snapshot"


def test_rest_snapshot_stops_at_the_cap_and_still_deletes(tmp_path):
    session = Rest(b"0123456789")
    with pytest.raises(index_stage.SnapshotTooLarge):
        index_stage.QdrantHttp("http://q", "", session).snapshot("c", tmp_path / "c.snapshot", 5)
    assert session.log[-1][0] == "DELETE"


# --- the Qdrant image is written once ---


def test_qdrant_image_read_from_compose():
    workflow = Path(__file__).parents[2] / ".github" / "workflows" / "corpus-refresh.yml"
    if not workflow.exists():
        pytest.skip("skipped until Part 3 adds the corpus-refresh workflow; required from then on")
    compose = (Path(__file__).parents[2] / "deploy" / "docker-compose.prod.yml").read_text()
    text = workflow.read_text()
    assert "qdrant/qdrant:" in compose
    # it reads the image from the Compose file and pins none of its own
    assert "qdrant/qdrant:" not in text and "docker-compose.prod.yml" in text


# --- fix round 1 ---


def test_unchanged_documents_cost_no_model_call_on_the_next_run(cfg):
    """The previous version's categories are the cache: a second run asks only about what changed."""
    from corpus.previous import _categories

    fetch_ok(cfg)
    first = Gemini()
    build(cfg, call=first)
    assert first.prompts  # the first run asks the model about what no rule places
    cached = _categories(build_stage.documents_path(cfg).read_text(encoding="utf-8"))
    previous = previous_corpus(categories=cached)
    second = Gemini()
    build(cfg, previous, call=second)
    assert second.prompts == []
    # one thread changes: exactly one new question
    path = cfg.work_dir / "fetched" / "github" / "issues" / f"{BASE}.json"
    record = json.loads(path.read_text())
    record["issue"]["body"] = "Invented text that is new this month, long enough to keep."
    path.write_text(json.dumps(record))
    third = Gemini()
    build(cfg, previous, call=third)
    assert len(third.prompts) == 1


def test_categories_load_from_documents_and_skip_records_without_one(seed_store, bootstrap_version):
    from corpus.previous import load

    docs = (
        b'{"file_path": "a", "content_sha256": "' + b"a" * 64 + b'", "category": "routing"}\n'
        b'{"file_path": "b", "content_sha256": "' + b"b" * 64 + b'"}\n'
        b'{"file_path": "c", "content_sha256": "' + b"c" * 64 + b'", "category": "not-a-category"}\n'
    )
    loaded = load(seed_store(documents=docs), bootstrap_version)
    assert loaded.categories == {"a" * 64: "routing"}
    assert load(seed_store(), bootstrap_version).categories == {}  # the bootstrap's records have no category


def test_a_failed_build_leaves_no_documents_file(cfg):
    fetch_ok(cfg)
    assert build(cfg).status == "ok"
    assert build_stage.documents_path(cfg).exists()
    build_stage.cache_path(cfg).unlink()  # the saved answers would otherwise stand in for the model
    assert build(cfg, call=Gemini("general")).status == "failed"
    assert not build_stage.documents_path(cfg).exists()  # the earlier run's file is gone, not left to be indexed


def test_index_needs_the_ok_build_manifest_of_this_run(cfg):
    fetch_ok(cfg)
    manifest = build(cfg)
    with pytest.raises(RuntimeError, match="build manifest"):
        run_index(cfg)  # no build manifest written
    manifests.write(replace(manifest, run_id="another-run"), cfg.work_dir)
    with pytest.raises(RuntimeError, match="build manifest"):
        run_index(cfg)
    manifests.write(replace(manifest, status="failed"), cfg.work_dir)
    with pytest.raises(RuntimeError, match="build manifest"):
        run_index(cfg)


def test_the_overview_does_not_depend_on_where_the_build_ran(tmp_path):
    hashes = []
    for name in ("one", "two"):
        run_cfg = RefreshConfig(work_dir=tmp_path / name / "deeper", run_id="run-1")
        fetch_ok(run_cfg)
        build(run_cfg)
        overview = build_stage.processed_dir(run_cfg) / "fastapi-template" / "_repo_overview.md"
        hashes.append(hashlib.sha256(overview.read_bytes()).hexdigest())
        assert str(tmp_path) not in overview.read_text()
    assert hashes[0] == hashes[1]


# --- the index target ---


def test_the_index_stage_has_no_target_without_its_own_env(built, monkeypatch):
    monkeypatch.delenv("CORPUS_QDRANT_URL", raising=False)
    monkeypatch.setattr(get_settings(), "qdrant_url", "http://production.example.com:6333")  # never a fallback
    called = []
    monkeypatch.setattr(index_stage, "run", lambda *a, **k: called.append(k) or Manifest("index", "run-1", "ok"))
    refresh_ctx = refresh.StageContext(cfg=built, budget=Budget(built))
    store = SimpleNamespace(read_index=lambda: pytest.fail("nothing pinned: the index is never read"))
    monkeypatch.setattr("corpus.stages.check_changes.open_store", lambda: store)
    manifests.write(Manifest("check-changes", built.run_id, "ok", details={"baseline": None}), built.work_dir)
    index_stage.stage(refresh_ctx)
    assert called[0]["qdrant_url"] == ""


def test_no_target_fails_the_run(built):
    manifest = run_index(built, qdrant_url="")
    assert manifest.status == "failed" and manifest.details["reason"] == "unsafe qdrant target"


def test_a_missing_qdrant_key_fails_before_any_voyage_tokens(built):
    build_fn = fake_build(100)
    manifest = index_stage.run(
        built, None, qdrant_url="http://q", api_key="", budget=Budget(built), qdrant=FakeQdrant(), build=build_fn
    )
    assert manifest.status == "failed" and manifest.details["reason"] == "qdrant-key-missing"
    assert build_fn.seen == {}


def test_a_remote_host_is_refused_and_not_echoed(built):
    build_fn = fake_build(100)
    url = "https://user:secret@qdrant.example.com:6333"
    manifest = run_index(built, qdrant_url=url, build_fn=build_fn)
    assert manifest.status == "failed" and manifest.details["reason"] == "unsafe qdrant target"
    assert "example.com" not in json.dumps(manifest.__dict__) and "secret" not in json.dumps(manifest.__dict__)
    assert build_fn.seen == {}  # nothing was replaced
    assert run_index(built, qdrant_url="http://10.0.0.5:6333").status == "failed"
    allowed = run_index(built, qdrant_url=url, allow_remote=True)
    assert allowed.status == "ok"


LOCAL_URLS = ["http://localhost:6333", "http://127.0.0.1:6333", "http://[::1]:6333", "http://qdrant:6333"]


@pytest.mark.parametrize("url", LOCAL_URLS)
def test_local_targets_are_allowed(built, url):
    assert run_index(built, qdrant_url=url).status == "ok"
