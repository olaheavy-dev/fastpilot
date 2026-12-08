"""No corpus text in public places (Task 2.6): the whole refresh runs on fixtures that carry a marker string.

The marker sits in page text, thread text and titles. The run goes through ``corpus.refresh.main`` with the real
``validate``, ``build``, ``index``, ``golden-health``, ``evaluate``, ``decide`` and ``publish`` (fakes for the
network, the models, Qdrant, the containers, the bucket and GitHub), then a second run fails on purpose and the
failure report runs. The marker must never reach stdout, stderr, logs at any level, a manifest, the run summary,
the report file or an issue body. It must reach the build's own files, or the test proves nothing.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from github_fakes import write_fetched
from test_build_stage import FakeQdrant as FakeIndexQdrant
from test_build_stage import fake_build
from test_evaluate import TASKS, FakeBackends, World, scores_for
from test_evaluate import FakeQdrant as FakeEvalQdrant
from test_evaluate import previous_corpus as evaluate_previous
from test_publish import FakeSession, bodies, github, make_store, version

from corpus import manifest as manifests
from corpus import refresh
from corpus.config import BOOTSTRAP_TAG, RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import baseline_ref
from corpus.refresh import StageContext
from corpus.sources import template
from corpus.stages import build as build_stage
from corpus.stages import decide as decide_stage
from corpus.stages import evaluate as evaluate_stage
from corpus.stages import golden_health, publish, validate
from corpus.stages import index as index_stage
from evaluations.golden import Golden

MARKER = "ZQXJ-MARKER-7391"


def inject_marker(root: Path) -> None:
    """Put the marker into every page, thread body, comment and title under ``root``."""
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in {".html", ".json"}:
            text = path.read_text(encoding="utf-8")
            for word in ("Invented", "Synthetic", "<h1>Page"):
                text = text.replace(word, f"{MARKER} {word}" if word != "<h1>Page" else f"<h1>{MARKER} Page")
            path.write_text(text, encoding="utf-8")


def public_text(cfg: RefreshConfig, session: FakeSession, summary: Path, capsys, caplog) -> dict[str, str]:
    captured = capsys.readouterr()
    found = {"stdout": captured.out, "stderr": captured.err, "logs": caplog.text}
    for path in sorted((cfg.work_dir / "manifests").glob("*.json")):
        found[f"manifest:{path.name}"] = path.read_text(encoding="utf-8")
    found["summary"] = summary.read_text(encoding="utf-8") if summary.exists() else ""
    found["issues"] = "\n".join(bodies(session))
    report = cfg.work_dir / "publish" / "report.json"
    found["report.json"] = report.read_text(encoding="utf-8") if report.exists() else ""
    return found


@pytest.fixture(autouse=True)
def _offline_overview(monkeypatch):
    def fake(clone_dir, overview_path, *, ref=None):
        overview_path.write_text(f"# Overview\n\nRelease {ref}.\n", encoding="utf-8")

    monkeypatch.setattr(template, "write_overview", fake)


def test_no_corpus_text_in_outputs(tmp_path, monkeypatch, capsys, caplog):
    caplog.set_level(0)  # logs at every level
    logging.getLogger().setLevel(0)
    cfg = RefreshConfig(work_dir=tmp_path / "work", run_id="run-1")
    summary = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    session = FakeSession()
    previous_version = version(1, BOOTSTRAP_TAG, bootstrap=True)
    store = make_store(previous_version)

    golden = Golden(
        [
            {"id": "Q1", "question": f"{MARKER} question one", "sources": []},
            {"id": "Q2", "question": f"{MARKER} question two", "sources": []},
        ],
        "g" * 64,
        {"Q1": f"{MARKER} answer", "Q2": f"{MARKER} answer"},
    )
    previous = evaluate_previous(scores=scores_for(["Q1"], sha=golden.sha256), sha=golden.sha256)
    previous = replace(previous, category_counts={})
    fingerprint = previous.index_settings

    def fetch(ctx: StageContext) -> Manifest:
        write_fetched(ctx.cfg.work_dir / "fetched", docs=12, template_files=5, issues=4, discussions=3)
        inject_marker(ctx.cfg.work_dir / "fetched")
        details = {"template_ref": "v1.2.3", "recent_ids": ["9000001", "9000002", "9000003"], "pinned_problems": []}
        return Manifest("fetch", ctx.cfg.run_id, "ok", {}, details)

    def check(ctx: StageContext) -> Manifest:
        pinned = {"baseline": baseline_ref(previous_version)}
        return Manifest("check-changes", ctx.cfg.run_id, "ok", {"docs_changed": 5}, pinned)

    def validate_stage(ctx: StageContext) -> Manifest:
        loose = replace(ctx.cfg, docs_tolerance=1.0, issues_expected=4, discussions_expected=3, template_min_files=5)
        found = validate.run(loose, ctx.cfg.work_dir / "fetched", None)
        assert found.status == "ok", found.details
        return found

    def build(ctx: StageContext) -> Manifest:
        return build_stage.run(ctx.cfg, previous, call=lambda prompt: "routing", budget=ctx.budget)

    def index(ctx: StageContext) -> Manifest:
        return index_stage.run(
            ctx.cfg, previous, qdrant_url="http://q", api_key="k", budget=ctx.budget,
            qdrant=FakeIndexQdrant(), build=fake_build(100),
        )  # fmt: skip

    def health(ctx: StageContext) -> Manifest:
        lines = [json.loads(x) for x in (ctx.cfg.work_dir / "build" / "documents.jsonl").read_text().splitlines()]
        assert any(MARKER in line["title"] for line in lines), "the marker must reach the build's own files"
        new_docs = {d["file_path"]: d["content_sha256"] for d in lines}
        first, second = lines[0]["file_path"], "official_docs::gone/index.md"
        question = lambda qid, path: {  # noqa: E731
            "id": qid,
            "question": f"{MARKER} {qid}",
            "sources": [{"file_path": path, "source_id": "x", "content_sha256": "h"}],
        }
        asked = Golden([question("Q1", first), question("Q2", second)], golden.sha256, golden.answers)
        old_docs = {**new_docs, second: "h"}
        return golden_health.run(
            ctx.cfg, asked, old_docs, new_docs, still_true=lambda q, c: True, budget=ctx.budget, floor=1,
        )  # fmt: skip

    def evaluate(ctx: StageContext) -> Manifest:
        indexed = manifests.read("index", ctx.cfg.work_dir)
        healthy = manifests.read("golden-health", ctx.cfg.work_dir)
        world = World({"new": [(0.95, 0.95, 10)]})
        return evaluate_stage.run(
            ctx.cfg, valid_ids=healthy.details["valid"], previous=previous,
            backends=FakeBackends(indexed.details["index_settings"]), store=store, budget=ctx.budget,
            golden=golden, agent_tasks=TASKS, qdrant=FakeEvalQdrant(), stale=healthy.details["stale"],
            rag_run=world.rag, agent_run=world.agent,
            pages=evaluate_stage.changed_pages(evaluate_stage.documents(ctx.cfg), previous),  # titles hold the marker
            retrieve=lambda q: ["official_docs::x"],
        )  # fmt: skip

    def publish_stage(ctx: StageContext) -> Manifest:
        return publish.run(ctx.cfg, store=store, gh=github(session))

    assert fingerprint["chunker_version"]
    stages = {
        "check-changes": check, "fetch": fetch, "validate": validate_stage, "build": build, "index": index,
        "golden-health": health, "evaluate": evaluate, "decide": decide_stage.stage, "publish": publish_stage,
    }  # fmt: skip
    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {})
    for name, fn in stages.items():
        refresh.register_stage(name, fn)
    assert refresh.main(["--work-dir", str(cfg.work_dir), "--run-id", cfg.run_id, "--publish"]) == 0
    assert manifests.read("publish", cfg.work_dir).status == "ok"
    assert any("Q2" in text for text in bodies(session))  # the stale question reached an issue, by id only

    # a second run that fails with the marker in the exception, then the failure report
    bad = RefreshConfig(work_dir=tmp_path / "bad", run_id="run-2")

    def exploding(ctx: StageContext) -> Manifest:
        raise RuntimeError(f"{MARKER} thread text in an exception message")

    refresh.register_stage("check-changes", exploding)
    assert refresh.main(["--work-dir", str(bad.work_dir), "--run-id", bad.run_id]) == 1
    assert publish.report_failure(bad, store=store, gh=github(session)).status == "ok"

    # the marker really went into the pipeline's own files (so the checks above and below mean something)
    assert MARKER in (cfg.work_dir / "build" / "documents.jsonl").read_text()
    assert MARKER in "".join(p.read_text() for p in (cfg.work_dir / "processed").rglob("*.md"))

    leaks = {}
    for run_cfg in (cfg, bad):
        for name, text in public_text(run_cfg, session, summary, capsys, caplog).items():
            if MARKER in text:
                leaks[f"{run_cfg.run_id}:{name}"] = True
    assert not leaks, f"corpus text reached: {sorted(leaks)}"
    assert MARKER not in "\n".join(bodies(session))
