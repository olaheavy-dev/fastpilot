"""``check-changes``: build only when something worth a month's work changed; a broken probe is never quiet."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from github_fakes import write_fetched

from corpus import refresh
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import load
from corpus.refresh import StageContext
from corpus.schema import Index
from corpus.stages import check_changes
from corpus.stages.check_changes import FixtureProbe, LiveProbe, markdown_hashes, run
from corpus.store import FakeStore

FIXTURES = Path(__file__).parent / "fixtures"

LAST = date(2026, 5, 14)  # the bootstrap version's date


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1")


@pytest.fixture
def previous(seed_store, bootstrap_version):
    return load(seed_store(), bootstrap_version)


def docs_now(previous, changed: int = 0, added: int = 0, removed: int = 0) -> dict[str, str]:
    """Today's docs hashes: the previous docs with some pages changed, added or removed."""
    docs = {k: v for k, v in previous.doc_hashes.items() if k.startswith("official_docs::")}
    names = sorted(docs)
    for name in names[:changed]:
        docs[name] = "f" * 64
    for name in names[changed : changed + removed]:
        del docs[name]
    for i in range(added):
        docs[f"official_docs::new/page-{i}/index.md"] = "e" * 64
    return docs


def probe(previous, *, docs=None, template=None, recent_new: int = 0, **kwargs) -> FixtureProbe:
    recent = frozenset(previous.recent_ids | {f"new-{i}" for i in range(recent_new)})
    return FixtureProbe(
        docs=docs if docs is not None else docs_now(previous),
        template=template if template is not None else previous.template_ref,
        recent=recent,
        **kwargs,
    )


def today(days: int) -> date:
    return LAST + timedelta(days=days)


def test_no_change_below_every_threshold(cfg, previous):
    p = probe(previous, docs=docs_now(previous, changed=4), recent_new=19)
    m = run(cfg, previous, p, today=today(89))
    assert m.status == "no-change"
    assert m.stage == "check-changes" and m.run_id == "run-1"
    assert m.counts["docs_changed"] == 4 and m.counts["threads_entered"] == 19


def test_five_docs_pages_trigger(cfg, previous):
    m = run(cfg, previous, probe(previous, docs=docs_now(previous, changed=2, added=2, removed=1)), today=today(1))
    assert m.status == "ok"
    assert m.counts["docs_changed"] == 2 and m.counts["docs_added"] == 2 and m.counts["docs_removed"] == 1
    assert "docs" in m.details["triggers"]


def test_new_template_release_triggers(cfg, previous):
    m = run(cfg, previous, probe(previous, template="v0.9.0"), today=today(1))
    assert m.status == "ok" and m.details["triggers"] == ["template"]


def test_twenty_new_recent_ids_trigger(cfg, previous):
    m = run(cfg, previous, probe(previous, recent_new=20), today=today(1))
    assert m.status == "ok" and m.details["triggers"] == ["threads"]


def test_ninety_days_trigger(cfg, previous):
    m = run(cfg, previous, probe(previous), today=today(90))
    assert m.status == "ok" and m.details["triggers"] == ["age"]
    assert m.details["days_since_last"] == 90


def test_thresholds_come_from_the_config(tmp_path: Path, previous):
    cfg = RefreshConfig(work_dir=tmp_path, run_id="run-1", min_docs_changed=2)
    assert run(cfg, previous, probe(previous, docs=docs_now(previous, changed=2)), today=today(1)).status == "ok"


def test_html_build_noise_is_not_a_change(tmp_path: Path):
    source = FIXTURES / "may" / "raw" / "fastapi-docs" / "tutorial" / "first-steps" / "index.html"
    html = source.read_text(encoding="utf-8")
    assert "main.484c7ddc.min.css" in html
    noisy = html.replace("main.484c7ddc.min.css", "main.0badc0de.min.css").replace(
        "bundle.79ae519e.min.js", "bundle.deadbeef.min.js"
    ).replace("mkdocs-material-9.7.6", "mkdocs-material-9.9.9")
    assert noisy != html
    for name, text in (("a", html), ("b", noisy)):
        page = tmp_path / name / "tutorial" / "first-steps"
        page.mkdir(parents=True)
        (page / "index.html").write_text(text, encoding="utf-8")
    one, two = markdown_hashes(tmp_path / "a"), markdown_hashes(tmp_path / "b")
    assert list(one) == ["official_docs::tutorial/first-steps/index.md"]
    assert one == two


def test_a_real_content_change_is_a_change(tmp_path: Path):
    source = FIXTURES / "may" / "raw" / "fastapi-docs" / "tutorial" / "first-steps" / "index.html"
    html = source.read_text(encoding="utf-8")
    changed = html.replace("<h1", "<p>A new sentence about FastAPI first steps.</p><h1", 1)
    assert changed != html
    for name, text in (("a", html), ("b", changed)):
        page = tmp_path / name
        page.mkdir()
        (page / "index.html").write_text(text, encoding="utf-8")
    assert markdown_hashes(tmp_path / "a") != markdown_hashes(tmp_path / "b")


@pytest.mark.parametrize("broken", ["docs", "template", "recent"])
def test_probe_error_fails_not_no_change(cfg, previous, broken: str):
    p = probe(previous, **{f"{broken}_error": RuntimeError("boom: secret page text")})
    m = run(cfg, previous, p, today=today(1))
    assert m.status == "failed"
    assert m.details["reason"] == "probe-error"
    assert m.details["probe"] == broken
    assert m.details["error_type"] == "RuntimeError"
    assert "secret" not in json.dumps(m.details)


def test_force_always_builds(cfg, previous):
    m = run(cfg, previous, probe(previous), today=today(1), force=True)
    assert m.status == "ok" and m.details["triggers"] == ["forced"]


def test_force_builds_even_when_a_probe_is_down(cfg, previous):
    p = probe(previous, docs_error=RuntimeError("down"))
    assert run(cfg, previous, p, today=today(1), force=True).status == "ok"


def test_no_previous_corpus_builds(cfg, previous):
    m = run(cfg, None, probe(previous), today=today(1))
    assert m.status == "ok" and m.details["triggers"] == ["no-previous-corpus"]


def test_manifest_holds_counts_not_corpus_text(cfg, previous):
    m = run(cfg, previous, probe(previous, docs=docs_now(previous, changed=5), recent_new=3), today=today(1))
    text = json.dumps([m.counts, m.details])
    assert "official_docs::" not in text and "new-" not in text


def test_every_stage_accepts_bootstrap_previous(cfg, seed_store, bootstrap_version, monkeypatch):
    """R2: the bootstrap's ``PreviousCorpus`` (a bootstrap-shaped report.json) satisfies check-changes.

    Task 2.4 added build and index; Tasks 2.5 (golden-health) and 2.6 (evaluate) each add their stage here.
    """
    assert bootstrap_version.bootstrap
    previous = load(seed_store(), bootstrap_version)
    same = probe(previous)
    assert run(cfg, previous, same, today=today(1)).status == "no-change"

    # validate (Task 2.3): a fetch the size of the bootstrap's own counts passes against the bootstrap's previous
    from corpus.stages import validate

    docs = previous.counts["official_docs"]
    fetched = write_fetched(cfg.work_dir / "fetched", docs=docs)
    m = validate.run(cfg, fetched, previous)
    assert m.status == "ok" and m.counts["docs_pages"] == docs

    # build and index (Task 2.4): the bootstrap's previous corpus is read without a missing field, and the first
    # refresh after it re-baselines the category shares (spec, "The categoriser"; C1): every share of the real-shaped
    # bootstrap moves when the model answers "routing" for everything, and the build is still ok.
    import shutil

    from test_build_stage import FakeQdrant, fake_build, fetch_ok

    from corpus.budget import Budget
    from corpus.sources import template
    from corpus.stages import build as build_stage
    from corpus.stages import index as index_stage

    monkeypatch.setattr(template, "write_overview", lambda clone, path, *, ref=None: path.write_text("# Overview\n"))
    shutil.rmtree(cfg.work_dir / "fetched")
    fetch_ok(cfg)
    ok_build = build_stage.run(cfg, previous, call=lambda prompt: "routing", budget=Budget(cfg))
    assert ok_build.status == "ok", ok_build.details
    assert ok_build.details["category_rebaseline"] is True
    assert set(ok_build.details["counts"]) == set(previous.counts)  # the same per-source keys as the bootstrap
    from corpus import manifest as manifests

    manifests.write(ok_build, cfg.work_dir)
    indexed = index_stage.run(
        cfg, previous, qdrant_url="http://q", api_key="k", budget=Budget(cfg),
        qdrant=FakeQdrant(), build=fake_build(4241),
    )
    assert indexed.status == "ok" and indexed.counts["chunks"] == 4241

    # golden-health (Task 2.5): the bootstrap's doc_hashes and its (empty) stale list satisfy the stage. The
    # bootstrap's golden set is not the repository's, so a question that cites a thread the bootstrap lacks
    # fails the run clearly instead of passing; what matters here is that nothing is missing from the load.
    from corpus.stages import golden_health

    assert previous.stale == []
    from evaluations.golden import Golden

    cited = next(iter(previous.doc_hashes))
    source = {"file_path": cited, "source_id": "x", "content_sha256": "x"}
    one = Golden([{"id": "Q1", "question": "q", "sources": [source]}], "g")
    healthy = golden_health.run(
        cfg, one, previous.doc_hashes, dict(previous.doc_hashes), still_true=lambda q, c: True, budget=Budget(cfg),
        previous_stale=previous.stale, golden_changed=one.sha256 != previous.golden_sha256,
        floor=1,
    )
    assert healthy.status == "ok" and healthy.details["valid"] == ["Q1"]

    # evaluate (Task 2.6): the bootstrap's report has one score row and no Agent scores, and its chunker is "1".
    # That is the settings-migration path: the baseline is rescored (not trusted) and the stage reads every field.
    import hashlib

    from test_evaluate import SNAPSHOT, TASKS, FakeBackends, FakeQdrant, World, golden
    from test_evaluate import run as evaluate_run

    from corpus.store import FakeStore as _FakeStore

    snap_version = replace(previous.version, snapshot_sha256=hashlib.sha256(SNAPSHOT).hexdigest())
    boot = replace(previous, version=snap_version)
    fingerprint = {**previous.index_settings, "chunker_version": "2"}
    assert previous.index_settings["chunker_version"] == "1"
    snaps = _FakeStore()
    snaps.put(f"corpus/{snap_version.tag}/rag_accelerator_capstone_final.snapshot", SNAPSHOT)
    one_golden = replace(golden(), questions=golden().questions[:1])
    world = World({"new": [(0.95, 0.95, 10)], "prev": [(0.95, 0.95, 10)]})
    scored, _, qdrant = evaluate_run(
        cfg, world, previous=boot, valid_ids=["q1"], backends=FakeBackends(fingerprint), store=snaps,
        qdrant=FakeQdrant(), g=one_golden,
    )
    assert scored.status == "ok" and scored.details["settings_migration"] is True
    assert scored.details["rescored_previous"] is True and len(TASKS) == 10

    # publish (Task 2.6): the bootstrap's report and documents are read for the new-thread list and the probes,
    # and the version it writes loads back as a complete PreviousCorpus.
    from test_publish import NOW, TODAY, github, make_store, pin, seed
    from test_publish import version as listed_version

    from corpus import previous as previous_module
    from corpus.stages import publish

    published_cfg = replace(cfg, work_dir=cfg.work_dir / "publish-run")
    seed(published_cfg)
    release_store = make_store(listed_version(1, "corpus-2026-05-14", bootstrap=True))
    pin(published_cfg, release_store)
    result = publish.run(published_cfg, store=release_store, gh=github(), today=TODAY, now=NOW)
    assert result.status == "ok" and result.details["tag"] == "corpus-2026-12-06"
    again = previous_module.load(release_store, release_store.read_index()[0].versions[-1])
    assert again.stale and again.scores.golden_sha256 == again.golden_sha256


# --- the adapter and the live probe ------------------------------------------------------------------------


def test_stage_is_registered_by_name():
    assert refresh._STAGE_FUNCS["check-changes"] is check_changes.stage


def test_adapter_uses_the_latest_published_version(cfg, seed_store, bootstrap_version, monkeypatch):
    store = seed_store()
    store.write_index(Index(schema_version=1, versions=[bootstrap_version]), if_match=None)
    seen = {}

    def fake_run(cfg, prev, probe_, *, force=False, today=None):
        seen["previous"], seen["force"] = prev, force
        return Manifest(stage="check-changes", run_id=cfg.run_id, status="ok")

    monkeypatch.setattr(check_changes, "run", fake_run)
    monkeypatch.setattr(check_changes, "open_store", lambda: store)
    monkeypatch.setattr(check_changes, "LiveProbe", lambda cfg: "probe")
    ctx = StageContext(cfg=cfg, budget=None, force=True)  # type: ignore[arg-type]
    assert check_changes.stage(ctx).status == "ok"
    assert seen["previous"].version.tag == "corpus-2026-05-14"
    assert seen["force"] is True


def test_adapter_passes_none_when_nothing_is_published(cfg, monkeypatch):
    seen = {}

    def fake_run(cfg, prev, probe_, *, force=False, today=None):
        seen["previous"] = prev
        return Manifest(stage="check-changes", run_id=cfg.run_id, status="ok")

    monkeypatch.setattr(check_changes, "run", fake_run)
    monkeypatch.setattr(check_changes, "open_store", lambda: FakeStore())
    monkeypatch.setattr(check_changes, "LiveProbe", lambda cfg: "probe")
    check_changes.stage(StageContext(cfg=cfg, budget=None))  # type: ignore[arg-type]
    assert seen["previous"] is None


def test_open_store_needs_the_read_secrets(monkeypatch):
    for name in ("R2_ENDPOINT", "R2_READ_ACCESS_KEY_ID", "R2_READ_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="R2_ENDPOINT"):
        check_changes.open_store()


class FakeResponse:
    def __init__(self, body: bytes = b"", status: int = 200, payload: dict | None = None):
        self.content, self.status_code, self._payload = body, status, payload or {}
        self.text = body.decode()

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, routes: dict[str, FakeResponse]):
        self.routes, self.calls = routes, []

    def get(self, url: str, **kwargs) -> FakeResponse:
        self.calls.append(url)
        return self.routes.get(url, FakeResponse(status=404))


def test_live_probe_template_latest_is_the_release_tag(cfg):
    url = "https://api.github.com/repos/fastapi/full-stack-fastapi-template/releases/latest"
    session = FakeSession({url: FakeResponse(payload={"tag_name": "v0.9.0"})})
    assert LiveProbe(cfg, session=session).template_latest() == "v0.9.0"
    with pytest.raises(RuntimeError):
        LiveProbe(cfg, session=FakeSession({})).template_latest()
    with pytest.raises(RuntimeError, match="tag"):
        LiveProbe(cfg, session=FakeSession({url: FakeResponse(payload={})})).template_latest()


def mirror_probe(cfg, site) -> LiveProbe:
    return LiveProbe(cfg, session=site, sleep=lambda _: None)


def test_live_probe_docs_hashes_crawl_like_the_fetch_and_convert(cfg):
    """I1: check-changes lists pages with the fetch's own mirror, so the two can never disagree on the page set."""
    from test_docs_mirror import BASE, Site, html

    page = (FIXTURES / "may" / "raw" / "fastapi-docs" / "tutorial" / "first-steps" / "index.html").read_bytes()
    site = Site({BASE: html("tutorial/first-steps/", "es/tutorial/first-steps/"), BASE + "tutorial/first-steps/": page})
    hashes = mirror_probe(cfg, site).docs_markdown_hashes()
    assert "official_docs::tutorial/first-steps/index.md" in hashes
    assert not any("/es/" in call for call in site.calls)
    assert all(kwargs.get("allow_redirects") is False for kwargs in site.kwargs)  # redirects are followed by hand


def test_check_changes_and_fetch_share_one_page_lister():
    from corpus.sources import docs_mirror

    assert check_changes.DOCS_BASE_URL is docs_mirror.DOCS_BASE_URL
    assert not hasattr(check_changes, "_LANGUAGE_DIR") and not hasattr(check_changes, "_LOC")


def test_live_probe_never_writes_or_asks_outside_the_docs(cfg, tmp_path, monkeypatch):
    """A ``..`` link cannot climb out of the scratch folder, and only the docs host is ever asked."""
    import tempfile

    from test_docs_mirror import BASE, Site, html

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    site = Site({BASE: html("../../../../escape/", "%2e%2e/%2e%2e/escape2/", "a/../../b/"), BASE + "escape/": html()})
    mirror_probe(cfg, site).docs_markdown_hashes()
    assert all(call.startswith(BASE) for call in site.calls)
    assert [p.name for p in tmp_path.iterdir()] == ["scratch"] and list(scratch.iterdir()) == []


def test_live_probe_never_requests_an_off_host_redirect(cfg):
    from test_docs_mirror import BASE, Page, Site, html

    site = Site({BASE: html("moved/"), BASE + "moved/": Page(b"", 302, {"Location": "https://evil.example/x/"})})
    mirror_probe(cfg, site).docs_markdown_hashes()
    assert not any("evil.example" in call for call in site.calls)


def test_live_probe_refuses_an_oversized_page(tmp_path: Path):
    from test_docs_mirror import BASE, Site, html

    from corpus.sources.docs_mirror import MirrorError

    cfg = RefreshConfig(work_dir=tmp_path, run_id="run-1", max_page_mb=1)
    site = Site({BASE: html("big/"), BASE + "big/": b"x" * (1024 * 1024 + 1)})
    with pytest.raises(MirrorError, match="page cap"):
        mirror_probe(cfg, site).docs_markdown_hashes()


def test_live_recent_selection_is_what_the_selection_rules_pick_today(cfg):
    """(a) The probe asks ``corpus.selection`` (through a fake GitHub), never a stub."""
    from github_fakes import NOW, FakeGitHub, comment, discussion, issue

    from corpus.sources.github import Client

    old = [issue(n, comments=90 - n, closed_days_ago=900) for n in range(1, 5)]
    fresh = [issue(20 + n, comments=1 + n, closed_days_ago=15) for n in range(4)]
    github = FakeGitHub(
        issues=old + fresh,
        comments={i["number"]: [comment("MEMBER")] for i in old + fresh},
        discussions=[
            discussion(1, votes=9),
            discussion(2, association="NONE"),
            discussion(3, answered_days_ago=700),
            discussion(4, votes=1, answered_days_ago=20),
        ],
    )
    small = RefreshConfig(
        work_dir=cfg.work_dir, run_id="run-1", issues_all_time=2, issues_recent=2, discussions_all_time=1,
        discussions_recent=1,
    )  # fmt: skip
    probe = LiveProbe(small, session=FakeSession({}), github=Client(github, sleep=lambda _: None), now=NOW)
    found = probe.recent_selection()
    assert found == {str(issue(n)["number"]) for n in (23, 22)} | {str(discussion(1)[0]["number"])}
    # the recent selection is the window's best, even a thread that is also an all-time pick (discussion 1)


def test_live_recent_selection_builds_its_own_client_from_the_token(cfg, monkeypatch):
    from corpus.stages import check_changes as module

    seen = {}
    monkeypatch.setattr(module, "make_session", lambda token: seen.setdefault("token", token) and "session")
    monkeypatch.setattr(module, "Client", lambda session: ("client", session))
    monkeypatch.setattr(module.fetch, "recent_ids", lambda client, c, now: frozenset({"1"}))
    probe = LiveProbe(cfg, session=FakeSession({}), token="tok")
    assert probe.recent_selection() == {"1"} and seen["token"] == "tok"


RELEASE = "https://api.github.com/repos/fastapi/full-stack-fastapi-template/releases/latest"
TREE = "https://api.github.com/repos/fastapi/full-stack-fastapi-template/git/trees/main"


def test_template_uses_latest_release_tag_else_main(cfg, previous):
    """(b) A repo with no release (404) falls back to ``main``, named by its tree, not by its commit."""
    tag = FakeSession({RELEASE: FakeResponse(payload={"tag_name": "v0.9.0"})})
    assert LiveProbe(cfg, session=tag).template_latest() == "v0.9.0"
    assert TREE not in tag.calls  # a release is enough

    no_release = FakeSession({TREE: FakeResponse(payload={"sha": "aaa111"})})  # the release URL answers 404
    assert LiveProbe(cfg, session=no_release).template_latest() == "main:aaa111"
    assert no_release.calls == [RELEASE, TREE]

    # With ``main``, new commits that leave the tree alone (a revert pair) are not a change: the ref is equal.
    same_tree = LiveProbe(cfg, session=FakeSession({TREE: FakeResponse(payload={"sha": "aaa111"})})).template_latest()
    new_tree = LiveProbe(cfg, session=FakeSession({TREE: FakeResponse(payload={"sha": "bbb222"})})).template_latest()
    held = replace(previous, template_ref=same_tree)
    unchanged = run(cfg, held, probe(held, template=same_tree), today=today(1))
    assert unchanged.status == "no-change"
    changed = run(cfg, held, probe(held, template=new_tree), today=today(1))
    assert changed.status == "ok" and changed.details["triggers"] == ["template"]


def test_template_ref_errors_other_than_a_missing_release_fail(cfg):
    class Down(FakeSession):
        def get(self, url, **kwargs):
            self.calls.append(url)
            return FakeResponse(status=500)

    with pytest.raises(RuntimeError, match="500"):
        LiveProbe(cfg, session=Down({})).template_latest()
    with pytest.raises(RuntimeError, match="tree sha"):
        LiveProbe(cfg, session=FakeSession({TREE: FakeResponse(payload={})})).template_latest()


def test_a_docs_outage_fails_check_changes_and_never_reads_as_removed_pages(cfg, previous):
    """Codex review, PR #105: a page answering 503 must not look like a deleted page to the change count."""
    from test_docs_mirror import BASE, Page, Site, html

    site = Site({BASE: html("tutorial/first-steps/"), BASE + "tutorial/first-steps/": Page(b"", 503)})
    live = mirror_probe(cfg, site)
    live.template_latest = lambda: previous.template_ref
    live.recent_selection = lambda: frozenset(previous.recent_ids)
    manifest = run(cfg, previous, live, today=today(1))
    assert manifest.status == "failed"
    details = {k: v for k, v in manifest.details.items() if k != "baseline"}
    assert details == {"reason": "probe-error", "probe": "docs", "error_type": "DocsUnavailable"}
    assert manifest.counts == {"docs_pages_unavailable": 1}  # a count, never a page path


def test_a_blocked_docs_page_fails_check_changes(cfg, previous):
    from test_docs_mirror import BASE, Page, Site, html

    site = Site({BASE: html("tutorial/first-steps/"), BASE + "tutorial/first-steps/": Page(b"", 403)})
    live = mirror_probe(cfg, site)
    live.template_latest = lambda: previous.template_ref
    live.recent_selection = lambda: frozenset(previous.recent_ids)
    manifest = run(cfg, previous, live, today=today(1))
    assert manifest.status == "failed" and manifest.details["reason"] == "probe-error"
    assert manifest.details["error_type"] == "DocsUnavailable" and manifest.counts == {"docs_pages_unavailable": 1}
