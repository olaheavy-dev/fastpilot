"""``validate``: a fetch that answers but is wrong must fail with the source named (Review Focus 1)."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from github_fakes import docs_page, must_exist_page, plain_page, write_fetched

from corpus import refresh
from corpus.config import RefreshConfig
from corpus.previous import load
from corpus.stages import validate
from corpus.stages.validate import MUST_EXIST, code_blocks, navigation_ratio, run


@pytest.fixture(scope="module")
def good(tmp_path_factory) -> Path:
    return write_fetched(tmp_path_factory.mktemp("good"))


@pytest.fixture
def fetched(good: Path, tmp_path: Path) -> Path:
    target = tmp_path / "fetched"
    shutil.copytree(good, target)
    return target


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1")


@pytest.fixture
def previous(seed_store, bootstrap_version):
    return replace(load(seed_store(), bootstrap_version), counts={"official_docs": 100})


def failures(m) -> set[tuple[str, str]]:
    return {(f["source"], f["check"]) for f in m.details.get("failures", [])}


def test_a_good_fetch_passes(cfg, fetched, previous):
    m = run(cfg, fetched, previous)
    assert m.status == "ok" and m.stage == "validate" and m.run_id == "run-1"
    assert m.counts["docs_pages"] == 100 and m.counts["template_files"] == 40
    assert m.counts["issues"] == 200 and m.counts["discussions"] == 100


def test_without_a_previous_corpus_the_docs_bound_is_skipped(cfg, fetched):
    assert run(cfg, fetched, None).status == "ok"


def test_validate_rejects_mostly_empty_docs(cfg, fetched, previous):
    """A site that answers with its 404 or a cookie page for every URL, whatever the path."""
    for page in list((fetched / "fastapi-docs" / "section").iterdir())[:30]:
        (page / "index.html").write_text(docs_page("<p>Cookies</p>"), encoding="utf-8")  # below the minimum length
    m = run(cfg, fetched, previous)
    assert m.status == "failed" and ("docs", "mostly-empty") in failures(m)


def test_a_404_page_for_every_url_fails_as_empty_or_duplicate(cfg, fetched, previous):
    same = docs_page("<h1>Not found</h1><p>This page is not here, but this banner is long enough to be kept.</p>")
    for page in (fetched / "fastapi-docs").rglob("index.html"):
        page.write_text(same, encoding="utf-8")
    m = run(cfg, fetched, previous)
    assert m.status == "failed"
    assert {("docs", "duplicates"), ("docs", "must-exist-headings")} <= failures(m)


def test_an_empty_docs_folder_fails(cfg, tmp_path, previous):
    m = run(cfg, tmp_path / "nothing", previous)
    assert m.status == "failed"
    assert {("docs", "mostly-empty"), ("template", "min-files"), ("issues", "count-bound")} <= failures(m)


def remove_docs(fetched: Path, count: int) -> None:
    pages = sorted((fetched / "fastapi-docs" / "section").iterdir())
    for page in pages[:count]:
        shutil.rmtree(page)


def test_validate_bounds(cfg, fetched, previous, tmp_path):
    remove_docs(fetched, 15)  # 85 of 100: exactly -15%, allowed
    assert run(cfg, fetched, previous).status == "ok"
    remove_docs(fetched, 16)  # 84 of 100: -16%
    m = run(cfg, fetched, previous)
    assert m.status == "failed" and ("docs", "count-bound") in failures(m)
    assert m.details["failures"][0]["source"] == "docs"  # the source is named


def test_docs_above_the_bound_fail_too(cfg, fetched, previous):
    for n in range(16):
        (fetched / "fastapi-docs" / "extra" / f"p{n}").mkdir(parents=True)
        (fetched / "fastapi-docs" / "extra" / f"p{n}" / "index.html").write_text(plain_page(1000 + n), encoding="utf-8")
    assert ("docs", "count-bound") in failures(run(cfg, fetched, previous))


def test_template_needs_forty_files(cfg, tmp_path, previous):
    ok = write_fetched(tmp_path / "ok", template_files=40)
    assert run(cfg, ok, previous).status == "ok"
    short = write_fetched(tmp_path / "short", template_files=39)
    m = run(cfg, short, previous)
    assert ("template", "min-files") in failures(m) and m.counts["template_files"] == 39


def test_template_files_that_the_build_would_skip_do_not_count(cfg, tmp_path, previous):
    root = write_fetched(tmp_path / "t", template_files=39)
    (root / "fastapi-template" / "backend" / "app" / "empty.py").write_text("", encoding="utf-8")
    (root / "fastapi-template" / "uv.lock").write_text("x = 1\n", encoding="utf-8")
    (root / "fastapi-template" / "logo.png").write_bytes(b"\x89PNG")
    assert ("template", "min-files") in failures(run(cfg, root, previous))


@pytest.mark.parametrize(
    ("source", "good_counts", "bad_counts"),
    [("issues", (180, 220), (179, 221)), ("discussions", (90, 110), (89, 111))],
)
def test_thread_counts_are_within_ten_percent(cfg, tmp_path, previous, source, good_counts, bad_counts):
    for count in good_counts:
        root = write_fetched(tmp_path / f"{source}-{count}", **{source: count})
        assert run(cfg, root, previous).status == "ok", count
    for count in bad_counts:
        root = write_fetched(tmp_path / f"{source}-{count}", **{source: count})
        m = run(cfg, root, previous)
        assert (source, "count-bound") in failures(m), count


def test_must_exist_pages(cfg, fetched, previous):
    for page, (headings, blocks) in MUST_EXIST.items():
        path = fetched / "fastapi-docs" / page / "index.html"
        original = path.read_text(encoding="utf-8")

        path.unlink()  # the page is gone
        assert ("docs", "must-exist-missing") in failures(run(cfg, fetched, previous)), page

        path.write_text(must_exist_page(headings[1:], blocks), encoding="utf-8")  # a known heading is gone
        assert ("docs", "must-exist-headings") in failures(run(cfg, fetched, previous)), page

        path.write_text(must_exist_page(headings, blocks - 1), encoding="utf-8")  # one code block fewer
        m = run(cfg, fetched, previous)
        assert ("docs", "must-exist-code-blocks") in failures(m), page

        path.write_text(must_exist_page(headings, blocks + 3), encoding="utf-8")  # more is fine
        assert run(cfg, fetched, previous).status == "ok", page
        path.write_text(original, encoding="utf-8")


def test_the_three_must_exist_pages_are_the_health_query_pages():
    from corpus.config import HEALTH_QUERIES

    wanted = {"official_docs::" + page + "/index.md" for page in MUST_EXIST}
    assert wanted == {q.file_path for q in HEALTH_QUERIES}


def test_navigation_ratio():
    prose = "A paragraph of real text about path operations.\n\n- [One](a)\n- [Two](b)\n\nMore real text here."
    assert 0 < navigation_ratio(prose) < 0.3
    assert navigation_ratio("- [A](a)\n- [B](b)\n[C](c)") == 1.0
    assert navigation_ratio("") == 0.0
    assert code_blocks("```py\nx\n```\ntext\n```\ny\n```\n") == 2


def test_site_wide_menu_text_fails_the_navigation_ratio(cfg, fetched, previous):
    menu = "".join(f"<ul><li><a href='/x{n}/'>Menu entry number {n}</a></li></ul>" for n in range(12))
    for page in (fetched / "fastapi-docs" / "section").rglob("index.html"):
        page.write_text(docs_page("<h1>Heading</h1>" + menu + f"<p>Own text of {page.parent.name}, kept.</p>"), "utf-8")
    assert ("docs", "navigation-ratio") in failures(run(cfg, fetched, previous))


def test_one_link_heavy_page_is_fine(cfg, fetched, previous):
    people = "".join(f"<ul><li><a href='/u{n}/'>Invented contributor {n}</a></li></ul>" for n in range(30))
    (fetched / "fastapi-docs" / "section" / "p0" / "index.html").write_text(docs_page(people), encoding="utf-8")
    assert run(cfg, fetched, previous).status == "ok"


def test_non_english_page_fails_by_html_lang(cfg, fetched, previous):
    page = fetched / "fastapi-docs" / "section" / "p1" / "index.html"
    page.write_text(plain_page(1).replace("lang='en'", "lang='fr'"), encoding="utf-8")
    m = run(cfg, fetched, previous)
    assert ("docs", "not-english") in failures(m) and m.details["failures"][0]["pages"] == 1
    page.write_text(plain_page(1).replace("lang='en'", ""), encoding="utf-8")  # no lang at all is not English
    assert ("docs", "not-english") in failures(run(cfg, fetched, previous))
    page.write_text(plain_page(1).replace("lang='en'", "lang='en-GB'"), encoding="utf-8")
    assert run(cfg, fetched, previous).status == "ok"


def test_a_language_folder_fails_even_when_the_page_says_en(cfg, fetched, previous):
    folder = fetched / "fastapi-docs" / "zh-hant" / "tutorial"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text(plain_page(5000), encoding="utf-8")  # lang='en', but a /zh-hant/ path
    assert ("docs", "not-english") in failures(run(cfg, fetched, previous))


def test_duplicates_fail(cfg, fetched, previous):
    pages = sorted((fetched / "fastapi-docs" / "section").rglob("index.html"))
    pages[1].write_text(pages[0].read_text(encoding="utf-8"), encoding="utf-8")
    assert ("docs", "duplicates") in failures(run(cfg, fetched, previous))


def test_the_same_thread_twice_fails(cfg, fetched, previous):
    folder = fetched / "github" / "issues"
    first = sorted(folder.glob("*.json"))[0]
    shutil.copy(first, folder / "copy.json")
    m = run(cfg, fetched, previous)
    assert ("threads", "duplicates") in failures(m)


def test_only_fastapi_repo_threads(cfg, fetched, previous):
    path = sorted((fetched / "github" / "issues").glob("*.json"))[0]
    record = json.loads(path.read_text())
    record["issue"]["html_url"] = "https://github.com/someone-else/repo/issues/1"
    path.write_text(json.dumps(record))
    d = sorted((fetched / "github" / "discussions").glob("*.json"))[0]
    record = json.loads(d.read_text())
    record["url"] = "https://github.com/fastapi/fastapi-other/discussions/1"
    d.write_text(json.dumps(record))
    m = run(cfg, fetched, previous)
    assert {("issues", "record"), ("discussions", "record")} <= failures(m)
    assert {f["problem"] for f in m.details["failures"] if "problem" in f} == {"other-repository"}


def test_required_fields_and_min_length(cfg, fetched, previous):
    issues = sorted((fetched / "github" / "issues").glob("*.json"))
    rate_limit = {"message": "API rate limit exceeded for user ID 1.", "documentation_url": "x"}  # sent as a file
    issues[0].write_text(json.dumps(rate_limit))
    issues[1].write_text("not json at all")
    record = json.loads(issues[2].read_text())
    record["issue"]["title"] = ""
    issues[2].write_text(json.dumps(record))
    record = json.loads(issues[3].read_text())
    record["issue"]["body"] = "too short"
    issues[3].write_text(json.dumps(record))
    discussions = sorted((fetched / "github" / "discussions").glob("*.json"))
    record = json.loads(discussions[0].read_text())
    record["answer"] = None
    discussions[0].write_text(json.dumps(record))
    record = json.loads(discussions[1].read_text())
    record["body"] = ""
    discussions[1].write_text(json.dumps(record))
    m = run(cfg, fetched, previous)
    problems = {(f["source"], f["problem"]) for f in m.details["failures"] if "problem" in f}
    assert problems == {
        ("issues", "missing-issue-or-comments"),
        ("issues", "not-an-object"),
        ("issues", "missing-title"),
        ("issues", "body-too-short"),
        ("discussions", "missing-answer"),
        ("discussions", "body-too-short"),
    }


def test_a_failed_manifest_holds_check_names_and_numbers_never_text(cfg, fetched, previous):
    path = sorted((fetched / "github" / "issues").glob("*.json"))[0]
    record = json.loads(path.read_text())
    record["issue"]["title"] = "SECRET-TITLE-TEXT"
    record["issue"]["body"] = "tiny"
    record["issue"]["user"] = {"login": "secret-user"}
    path.write_text(json.dumps(record))
    m = run(cfg, fetched, previous)
    assert m.status == "failed"
    text = json.dumps([m.counts, m.details])
    assert "SECRET" not in text and "secret-user" not in text and "tiny" not in text


def test_stage_is_registered_and_uses_the_pinned_baseline(cfg, fetched, previous, monkeypatch):
    from corpus.manifest import Manifest, write
    from corpus.previous import baseline_ref
    from corpus.refresh import StageContext
    from corpus.schema import Index
    from corpus.stages import check_changes

    assert refresh._STAGE_FUNCS["validate"] is validate.stage

    class Store:
        def read_index(self):
            return Index(schema_version=1, versions=[previous.version]), None

    def pin(version):
        details = {"baseline": baseline_ref(version)}
        write(Manifest("check-changes", cfg.run_id, "ok", details=details), cfg.work_dir)

    pin(previous.version)
    monkeypatch.setattr(check_changes, "open_store", lambda: Store())
    monkeypatch.setattr("corpus.previous.load", lambda store, version: previous)
    monkeypatch.setattr(validate, "fetched_path", lambda c: fetched)
    m = validate.stage(StageContext(cfg=cfg, budget=None))  # type: ignore[arg-type]
    assert m.status == "ok"
    monkeypatch.setattr("corpus.previous.load", lambda store, version: pytest.fail("no version to load"))
    pin(None)  # nothing was published when check-changes ran
    assert validate.stage(StageContext(cfg=cfg, budget=None)).status == "ok"  # type: ignore[arg-type]
