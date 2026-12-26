"""One baseline per run (I2) and the local ``--bootstrap-baseline`` run (C2), through the stage adapters.

check-changes pins the version it compared against; every later stage's ``stage(ctx)`` adapter loads exactly that
version, never "the latest" again, and a pinned version that has gone fails the stage as ``baseline-gone``. With
nothing published, ``--bootstrap-baseline`` lets golden-health take every question as valid (no judge call) and
decide apply the floors only; without it both fail closed as before. Fakes only: no network, no model, no docker.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from test_decide import scores
from test_golden_health import make_golden
from test_publish import version

from corpus import manifest as manifests
from corpus import preflight, refresh
from corpus.budget import Budget
from corpus.config import BOOTSTRAP_TAG, RefreshConfig
from corpus.manifest import STAGES, Manifest
from corpus.previous import BaselineGone, baseline_ref, load_baseline, pinned_baseline
from corpus.refresh import StageContext
from corpus.schema import Index
from corpus.stages import build as build_stage
from corpus.stages import check_changes, decide, evaluate, golden_health, validate
from corpus.stages import index as index_stage
from corpus.store import FakeStore

FIXTURES = Path(__file__).parent / "fixtures"
OLD = version(1, BOOTSTRAP_TAG, bootstrap=True)
NEW = version(2, "corpus-2026-11-01")


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1")


def two_versions() -> FakeStore:
    """A bucket listing OLD and NEW; each version's documents.jsonl names its own tag in one file_path."""
    store = FakeStore()
    report = (FIXTURES / "bootstrap_report.json").read_bytes()
    for v in (OLD, NEW):
        store.put(f"corpus/{v.tag}/report.json", report)
        line = {"file_path": f"official_docs::{v.tag}/index.md", "source": "official_docs", "content_sha256": "x"}
        store.put(f"corpus/{v.tag}/documents.jsonl", (json.dumps(line) + "\n").encode())
    store.write_index(Index(1, [OLD, NEW]), if_match=None)
    return store


def pin(cfg: RefreshConfig, ref) -> None:
    manifests.write(Manifest("check-changes", cfg.run_id, "ok", details={"baseline": ref}), cfg.work_dir)


def loaded_tag(previous) -> str:
    return next(iter(previous.doc_hashes)).removeprefix("official_docs::").removesuffix("/index.md")


# --- check-changes pins, the helpers load exactly that ---------------------------------------------------------


def test_check_changes_pins_the_version_it_compared_against(cfg, seed_store, bootstrap_version):
    from corpus.previous import load

    previous = load(seed_store(), bootstrap_version)
    probe = check_changes.FixtureProbe(docs={}, template="v9", recent=frozenset())
    for m in (
        check_changes.run(cfg, previous, probe, today=date(2026, 6, 1)),
        check_changes.run(cfg, previous, probe, force=True),
        check_changes.run(cfg, previous, check_changes.FixtureProbe(docs_error=RuntimeError("x"))),
    ):
        assert m.details["baseline"] == {"tag": bootstrap_version.tag, "seq": 1, "snapshot_sha256": "1" * 64}
    assert check_changes.run(cfg, None, probe).details["baseline"] is None


def test_the_check_changes_adapter_records_the_latest_published(cfg, monkeypatch):
    store = two_versions()
    monkeypatch.setattr(check_changes, "open_store", lambda: store)
    monkeypatch.setattr(check_changes, "LiveProbe", lambda c: check_changes.FixtureProbe())
    m = check_changes.stage(StageContext(cfg=cfg, budget=Budget(cfg), force=True))
    assert m.details["baseline"] == baseline_ref(NEW)


def test_load_baseline_loads_the_pinned_version_not_the_latest(cfg):
    store = two_versions()
    pin(cfg, baseline_ref(OLD))
    assert loaded_tag(load_baseline(store, cfg.work_dir, cfg.run_id)) == OLD.tag
    pin(cfg, None)
    assert load_baseline(store, cfg.work_dir, cfg.run_id) is None


@pytest.mark.parametrize(
    "ref",
    [
        {"tag": "corpus-2026-10-01", "seq": 9, "snapshot_sha256": "1" * 64},  # never listed (or removed since)
        {**baseline_ref(OLD), "snapshot_sha256": "f" * 64},  # same tag and seq, another snapshot
        {**baseline_ref(OLD), "seq": 7},  # same tag, another seq
    ],
)
def test_a_pinned_version_that_is_gone_fails(cfg, ref):
    pin(cfg, ref)
    with pytest.raises(BaselineGone):
        load_baseline(two_versions(), cfg.work_dir, cfg.run_id)


def test_a_missing_index_json_reads_as_gone_never_as_latest(cfg):
    """R7: a missing index.json is an empty index, so a pinned version is gone; nothing pinned still works."""
    pin(cfg, baseline_ref(OLD))
    with pytest.raises(BaselineGone):
        load_baseline(FakeStore(), cfg.work_dir, cfg.run_id)
    pin(cfg, None)
    assert load_baseline(FakeStore(), cfg.work_dir, cfg.run_id) is None


@pytest.mark.parametrize("details", [{}, {"baseline": "corpus-2026-05-14"}, {"baseline": {"tag": "../x"}}])
def test_a_manifest_that_pins_nothing_readable_fails(cfg, details):
    manifests.write(Manifest("check-changes", cfg.run_id, "ok", details=details), cfg.work_dir)
    with pytest.raises(BaselineGone):
        pinned_baseline(cfg.work_dir, cfg.run_id)


def test_another_runs_check_changes_manifest_is_not_this_runs_baseline(cfg):
    manifests.write(Manifest("check-changes", "run-0", "ok", details={"baseline": None}), cfg.work_dir)
    with pytest.raises(BaselineGone):
        pinned_baseline(cfg.work_dir, cfg.run_id)


# --- every later adapter loads the pinned version ---------------------------------------------------------------


def _capture(monkeypatch, module, seen: dict, *, key: str):
    def fake_run(*args, **kwargs):
        seen["previous"] = kwargs.get("previous", args[1] if len(args) > 1 else None)
        if key == "validate":
            seen["previous"] = args[2]
        return Manifest(module.STAGE, "run-1", "ok")

    monkeypatch.setattr(module, "run", fake_run)


def _upstream(cfg: RefreshConfig, until: str, **details) -> None:
    for name in STAGES[: STAGES.index(until)]:
        if name != "check-changes":
            manifests.write(Manifest(name, cfg.run_id, "ok", details=details.get(name, {})), cfg.work_dir)


@pytest.fixture
def pinned_old(cfg, monkeypatch):
    """The bucket lists OLD and the newer NEW; this run pinned OLD."""
    store = two_versions()
    monkeypatch.setattr(check_changes, "open_store", lambda: store)
    monkeypatch.setattr(evaluate, "open_store", lambda: store)
    pin(cfg, baseline_ref(OLD))
    return store


def test_validate_build_and_index_adapters_load_the_pinned_version(cfg, pinned_old, monkeypatch):
    import corpus.categorise as categorise

    monkeypatch.setattr(categorise, "gemini_call", lambda model: (lambda prompt: "routing"))
    monkeypatch.setattr(preflight, "problems", lambda budget: [])
    for module, key in ((validate, "validate"), (build_stage, "build"), (index_stage, "index")):
        seen: dict = {}
        _capture(monkeypatch, module, seen, key=key)
        module.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
        assert loaded_tag(seen["previous"]) == OLD.tag, module.STAGE


def test_golden_health_adapter_loads_the_pinned_version(cfg, pinned_old):
    assert loaded_tag(golden_health.load_previous(cfg)) == OLD.tag


def test_evaluate_adapter_loads_the_pinned_version(cfg, pinned_old, monkeypatch):
    _upstream(cfg, "evaluate", **{"golden-health": {"valid": [], "stale": []}, "index": {"index_settings": {}}})
    documents = build_stage.documents_path(cfg)
    documents.parent.mkdir(parents=True, exist_ok=True)
    documents.write_text("")
    seen: dict = {}
    _capture(monkeypatch, evaluate, seen, key="evaluate")
    monkeypatch.setattr(evaluate, "load_golden", lambda: make_golden())
    monkeypatch.setenv("CORPUS_QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("CORPUS_QDRANT_API_KEY", "k")
    monkeypatch.setenv("CORPUS_BACKEND_IMAGE", "b")
    monkeypatch.setenv("CORPUS_RUNNER_IMAGE", "r")
    evaluate.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert loaded_tag(seen["previous"]) == OLD.tag


@pytest.mark.parametrize("stage", ["validate", "build", "index", "golden-health", "evaluate"])
def test_a_gone_baseline_fails_each_stage_as_baseline_gone(cfg, monkeypatch, stage):
    store = FakeStore()
    store.write_index(Index(1, [NEW]), if_match=None)  # OLD has been removed since check-changes ran
    monkeypatch.setattr(check_changes, "open_store", lambda: store)
    monkeypatch.setattr(evaluate, "open_store", lambda: store)
    monkeypatch.setenv("CORPUS_QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("CORPUS_QDRANT_API_KEY", "k")
    monkeypatch.setenv("CORPUS_BACKEND_IMAGE", "b")
    monkeypatch.setenv("CORPUS_RUNNER_IMAGE", "r")
    pin(cfg, baseline_ref(OLD))
    _upstream(cfg, stage, **{"golden-health": {"valid": [], "stale": []}, "index": {"index_settings": {}}})
    import corpus.stages  # noqa: F401  (the real adapters are registered)

    found = refresh._run_stage(stage, StageContext(cfg=cfg, budget=Budget(cfg)))
    assert found.status == "failed" and found.details["reason"] == "baseline-gone"


# --- --bootstrap-baseline (C2) ----------------------------------------------------------------------------------


def _golden_health_ready(cfg: RefreshConfig, monkeypatch) -> None:
    pin(cfg, None)  # nothing was published when check-changes ran
    _upstream(cfg, "golden-health", fetch={"pinned_problems": []})
    monkeypatch.setattr(golden_health, "load_golden", lambda: make_golden())
    monkeypatch.setattr(check_changes, "open_store", lambda: FakeStore())  # no index.json at all (R7)
    monkeypatch.setattr(
        golden_health, "live_judge", lambda *a: pytest.fail("the bootstrap baseline asks no judge")
    )


def test_bootstrap_baseline_takes_every_golden_question_as_valid(cfg, monkeypatch):
    _golden_health_ready(cfg, monkeypatch)
    m = golden_health.stage(StageContext(cfg=cfg, budget=Budget(cfg), bootstrap_baseline=True))
    assert m.status == "ok" and m.details["bootstrap_baseline"] is True
    assert m.details["valid"] == [f"Q{n}" for n in range(1, 13)] and m.details["stale"] == []
    assert m.counts["judged"] == 0


def test_without_the_flag_golden_health_still_fails_closed(cfg, monkeypatch):
    _golden_health_ready(cfg, monkeypatch)
    m = golden_health.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert m.status == "failed" and m.details["reason"] == "no-previous-corpus"


def _decide_ready(cfg: RefreshConfig, new_scores, *, pinned=None) -> None:
    pin(cfg, pinned)
    _upstream(cfg, "evaluate")
    details = {
        "scores": new_scores.to_dict(), "baseline_scores": None, "rerun": None,
        "valid_ids": [f"q{n}" for n in range(1, 13)], "stale": [], "golden_sha256": "g" * 64,
    }  # fmt: skip
    manifests.write(Manifest("evaluate", cfg.run_id, "ok", details=details), cfg.work_dir)


def test_bootstrap_baseline_decides_on_the_floors_only(cfg):
    _decide_ready(cfg, scores())
    ok = decide.stage(StageContext(cfg=cfg, budget=Budget(cfg), bootstrap_baseline=True))
    assert ok.status == "ok" and ok.details["bootstrap_baseline"] is True
    _decide_ready(cfg, scores(faith=0.5))
    low = decide.stage(StageContext(cfg=cfg, budget=Budget(cfg), bootstrap_baseline=True))
    assert low.status == "failed" and low.details["reasons"] == ["floor-faithfulness"]


def test_without_the_flag_no_baseline_fails_closed(cfg):
    _decide_ready(cfg, scores())
    m = decide.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert m.status == "failed" and m.details["reasons"] == ["no-baseline"]


def test_the_flag_never_waives_a_pinned_baseline(cfg):
    """With a published version pinned, a missing baseline score still fails closed, flag or not."""
    _decide_ready(cfg, scores(), pinned=baseline_ref(OLD))
    m = decide.stage(StageContext(cfg=cfg, budget=Budget(cfg), bootstrap_baseline=True))
    assert m.status == "failed" and m.details["reasons"] == ["no-baseline"]


def test_the_flag_reaches_every_stage_and_goes_with_stage_runs_only(tmp_path, monkeypatch):
    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {})
    seen: list[StageContext] = []
    for name in STAGES:
        refresh.register_stage(name, lambda ctx, n=name: seen.append(ctx) or Manifest(n, ctx.cfg.run_id, "ok"))
    argv = ["--work-dir", str(tmp_path), "--run-id", "run-1", "--bootstrap-baseline"]
    assert refresh.main([*argv, "--until", "fetch"]) == 0
    assert [ctx.bootstrap_baseline for ctx in seen] == [True, True]
    assert refresh.main([*argv, "--stage", "validate"]) == 0
    assert refresh.main(["--work-dir", str(tmp_path), "--run-id", "run-1", "--stage", "validate"]) == 0
    assert [ctx.bootstrap_baseline for ctx in seen[2:]] == [True, False]
    for mode in (["--rollback", "corpus-2026-12-02"], ["--report-failure"]):
        with pytest.raises(SystemExit):
            refresh.parse_args(["--bootstrap-baseline", *mode])


def _register_bootstrap_run(monkeypatch) -> None:
    """Fake stages up to evaluate; golden-health and decide are the real adapters; nothing is published."""
    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {})

    def check(ctx):
        return Manifest("check-changes", ctx.cfg.run_id, "ok", details={"baseline": None})

    def simple(name, **details):
        return lambda ctx: Manifest(name, ctx.cfg.run_id, "ok", details=details)

    def evaluated(ctx):
        valid = manifests.read("golden-health", ctx.cfg.work_dir).details["valid"]
        per = scores(ids=valid)
        details = {
            "scores": per.to_dict(), "baseline_scores": None, "rerun": None, "valid_ids": valid, "stale": [],
            "golden_sha256": "g" * 64,
        }  # fmt: skip
        return Manifest("evaluate", ctx.cfg.run_id, "ok", details=details)

    stages = {
        "check-changes": check, "fetch": simple("fetch", pinned_problems=[]), "validate": simple("validate"),
        "build": simple("build"), "index": simple("index"), "golden-health": golden_health.stage,
        "evaluate": evaluated, "decide": decide.stage, "publish": simple("publish"),
    }  # fmt: skip
    for name, fn in stages.items():
        refresh.register_stage(name, fn)
    monkeypatch.setattr(golden_health, "load_golden", lambda: make_golden())
    monkeypatch.setattr(check_changes, "open_store", lambda: FakeStore())


def test_a_run_with_the_flag_reaches_decide_and_applies_the_floors(tmp_path, monkeypatch):
    """C2 end to end through the runner: nothing published, golden-health and decide are the real adapters."""
    _register_bootstrap_run(monkeypatch)
    argv = ["--work-dir", str(tmp_path), "--run-id", "run-1", "--until", "decide"]
    assert refresh.main([*argv, "--bootstrap-baseline"]) == 0
    assert manifests.read("decide", tmp_path).details["bootstrap_baseline"] is True
    assert refresh.main(argv) == 1  # the same run without the flag fails closed at golden-health
    assert manifests.read("golden-health", tmp_path).details["reason"] == "no-previous-corpus"


def test_a_bootstrap_decision_cannot_be_published_by_a_later_publish_stage(tmp_path, monkeypatch):
    """Codex round 2, PR #105: ``--bootstrap-baseline --until decide``, then ``--stage publish --publish`` with the
    same work dir and run id. The command line refuses the flag with ``--publish``; the gate must refuse too."""
    from corpus.issues import KNOWN_REASONS
    from corpus.stages import publish

    _register_bootstrap_run(monkeypatch)
    refresh.register_stage("publish", publish.stage)
    store = FakeStore()
    monkeypatch.setattr(publish, "open_write_store", lambda: store)
    monkeypatch.setattr(publish.GitHubIssues, "from_env", classmethod(lambda cls: None))
    base = ["--work-dir", str(tmp_path), "--run-id", "run-1"]
    assert refresh.main([*base, "--bootstrap-baseline", "--until", "decide"]) == 0
    assert refresh.main([*base, "--stage", "publish", "--publish"]) == 1
    refused = manifests.read("publish", tmp_path)
    assert refused.status == "failed" and refused.details["reason"] == "bootstrap-decision"
    assert "bootstrap-decision" in KNOWN_REASONS
    assert store.objects == {} and store.deleted == []  # nothing claimed, uploaded or listed


def test_the_publish_gate_refuses_a_bootstrap_golden_health_too(tmp_path):
    """A decide manifest without the mark, after a bootstrap golden-health, is refused as well."""
    from corpus.stages import publish

    cfg = RefreshConfig(work_dir=tmp_path, run_id="run-1")
    for name in ("build", "index", "evaluate", "decide"):
        manifests.write(Manifest(name, "run-1", "ok", details={}), tmp_path)
    manifests.write(Manifest("golden-health", "run-1", "ok", details={"bootstrap_baseline": True}), tmp_path)
    store = FakeStore()
    refused = publish.run(cfg, store=store, gh=None)
    assert refused.details["reason"] == "bootstrap-decision" and store.objects == {}


def test_a_bootstrap_run_is_refused_before_any_store_is_opened(tmp_path, monkeypatch):
    """On a machine without R2 write keys the refusal must still read ``bootstrap-decision``, not a key error."""
    from corpus.stages import publish

    for name in ("R2_ENDPOINT", "R2_WRITE_ACCESS_KEY_ID", "R2_WRITE_SECRET_ACCESS_KEY", "R2_READ_ACCESS_KEY_ID",
                 "R2_READ_SECRET_ACCESS_KEY", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    _register_bootstrap_run(monkeypatch)
    refresh.register_stage("publish", publish.stage)
    base = ["--work-dir", str(tmp_path), "--run-id", "run-1"]
    assert refresh.main([*base, "--bootstrap-baseline", "--until", "decide"]) == 0
    for flags in (["--publish"], []):  # the dry run opens the read store: refused before that too
        assert refresh.main([*base, "--stage", "publish", *flags]) == 1
        assert manifests.read("publish", tmp_path).details["reason"] == "bootstrap-decision"
