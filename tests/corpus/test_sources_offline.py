"""corpus.sources: the three sources, offline.

HTTP is a fake session, git and Gitingest are mocked, and the HTML, template files and threads are
fixtures under ``fixtures/may/``. Nothing here touches the network (``tests/conftest.py`` blocks it).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from corpus.sources import docs_html, github, template

MAY = Path(__file__).parent / "fixtures" / "may"


def _body(markdown: str) -> str:
    """The page text after the frontmatter block."""
    return markdown.split("\n---\n", 1)[1]


# =================================================================================================
# docs_html
# =================================================================================================


def test_convert_tree_keeps_headings(tmp_path):
    written = docs_html.convert_tree(MAY / "raw" / "fastapi-docs", tmp_path)
    page = tmp_path / "tutorial" / "first-steps" / "index.md"
    assert page in written
    assert len(re.findall(r"^#{1,6} ", page.read_text(), flags=re.MULTILINE)) == 27


def test_convert_tree_reproduces_mays_pages(tmp_path):
    """The conversion gives the same text as May's processed pages (only the frontmatter slash differs)."""
    written = docs_html.convert_tree(MAY / "raw" / "fastapi-docs", tmp_path)
    assert {p.relative_to(tmp_path).as_posix() for p in written} == {
        "about/index.md",
        "resources/index.md",
        "tutorial/first-steps/index.md",
        "advanced/graphql/index.md",
    }
    for page in written:
        rel = page.relative_to(tmp_path)
        may_page = (MAY / "processed" / "fastapi-docs" / rel).read_text()
        assert _body(page.read_text()) == _body(may_page)
        assert f"source_html: {rel.with_suffix('.html').as_posix()}\n" in page.read_text()  # forward slashes


def test_convert_tree_removes_pages_that_are_gone(tmp_path):
    out = tmp_path / "out"
    stale = out / "tutorial" / "removed-page" / "index.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("# Removed upstream\n")
    other = out / "notes.txt"
    other.write_text("not a page")
    written = docs_html.convert_tree(MAY / "raw" / "fastapi-docs", out)
    assert not stale.exists() and not stale.parent.exists()
    assert other.exists()  # only Markdown pages are reconciled
    assert set(out.rglob("*.md")) == set(written)


def test_convert_tree_skips_what_is_not_a_page(tmp_path):
    raw = tmp_path / "raw"
    for rel in ("404.html", "assets/x.html", "search/index.html", "Images/y.html", "short/index.html"):
        (raw / rel).parent.mkdir(parents=True, exist_ok=True)
        words = "" if rel.startswith("short") else "text " * 30
        (raw / rel).write_text(f"<html><body><article><p>{words}</p></article></body></html>")
    assert docs_html.collect_html_files(raw) == [raw / "short" / "index.html"]
    assert docs_html.convert_tree(raw, tmp_path / "out") == []  # below the minimum length
    assert docs_html.process_html_file(raw / "short" / "index.html", raw)[0] is None


def test_process_html_file_reports_why_it_skipped(tmp_path):
    raw = tmp_path
    page = raw / "p.html"
    page.write_text("<html><body><p>tiny</p></body></html>")
    content, reason = docs_html.process_html_file(page, raw)
    assert content is None and reason.startswith("below minimum length")
    content, reason = docs_html.process_html_file(raw / "missing.html", raw)
    assert content is None and reason.startswith("read error")
    page.write_bytes(b"")  # no <body> at all
    content, reason = docs_html.process_html_file(page, raw)
    assert content is None and reason == "no content container found"


_RICH = """<html><head><title>Rich page - FastAPI</title></head><body>
<header class="md-header">NOISE-HEADER</header>
<article class="md-content__inner">
<h1>Rich<a class="headerlink" href="#rich">¶</a></h1>
<div class="admonition tip"><p class="admonition-title">Pro tip</p><p>Admonition text here.</p></div>
<div class="admonition warning"><p>Plain warning without a title element.</p></div>
<a class="glightbox" href="x.png"><img alt="A diagram" src="x.png"></a><img src="no-alt.png">
<p>Math: <span class="arithmatex"><annotation encoding="application/x-tex">y^2</annotation></span></p>
<pre><code><span class="k">def</span> f(): <b>pass</b></code></pre>
<div class="breadcrumb">NOISE-BREADCRUMB</div>
<p>Enough text to pass the minimum length of fifty characters, comfortably.</p>
</article></body></html>"""


def test_process_html_file_cleans_mkdocs_material_markup(tmp_path):
    page = tmp_path / "rich" / "index.html"
    page.parent.mkdir()
    page.write_text(_RICH)
    content, reason = docs_html.process_html_file(page, tmp_path, verbose=True)
    assert reason == ""
    assert content is not None
    assert content.startswith("---\nsource_html: rich/index.html\ntitle: Rich page - FastAPI\n---\n\n")
    body = _body(content)
    assert "NOISE" not in body and "¶" not in body
    assert "**Pro tip:**" in body and "Admonition text here." in body
    assert "**Warning:**" in body
    assert "[Image: A diagram]" in body and "no-alt" not in body
    assert "$y^2$" in body
    assert "def f(): pass" in body


def test_clean_markdown_removes_leftovers():
    text = 'A [¶](#a "Permanent link") b.1.html <span class="x">c</span> {.md-button} data-md-x="y"\n\n\n\nend '
    assert docs_html.clean_markdown(text) == "A  b.html c  \n\nend"


def test_find_content_container_falls_back(tmp_path):
    from bs4 import BeautifulSoup

    for html, tag in (
        ("<body><article><p>a</p></article></body>", "article"),
        ("<body><main><p>a</p></main></body>", "main"),
        ("<body><p>a</p></body>", "body"),
    ):
        container = docs_html.find_content_container(BeautifulSoup(html, "lxml"))
        assert container is not None and container.name == tag


# =================================================================================================
# template
# =================================================================================================


def test_preprocess_matches_mays_template_files(tmp_path):
    commit = "13652b51ea0acca7dfe243ac25e2bbdc066f3c4f"
    written = template.preprocess(MAY / "raw" / "fastapi-template", tmp_path, commit=commit)
    assert sorted(p.relative_to(tmp_path).as_posix() for p in written) == [
        "backend/app/initial_data.py",
        "backend/scripts/lint.sh",
    ]
    for page in written:
        rel = page.relative_to(tmp_path)
        assert page.read_text() == (MAY / "processed" / "fastapi-template" / rel).read_text()
    may_manifest = MAY / "processed" / "fastapi-template" / "manifest.jsonl"
    assert (tmp_path / "manifest.jsonl").read_text() == may_manifest.read_text()


def _clone(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    for rel, text in {
        "backend/app/main.py": "print('x')   \n\n\n\nprint('y')\n",
        "README.md": "# Readme  \n\n\n\ntext\n",
        "Dockerfile": "FROM python:3.12\n",
        "pyproject.toml": "   \n",  # empty after strip: skipped
        "uv.lock": "x = 1\n",  # lock file: excluded
        "frontend/app.py": "x = 1\n",  # excluded subtree
        "CONTRIBUTING.md": "# no\n",  # excluded by path
        "notes.txt": "not an included type\n",
        "big.py": "x = 1\n" * 30_000,  # over 100 KB
        "bad.py": "",
    }.items():
        (clone / rel).parent.mkdir(parents=True, exist_ok=True)
        (clone / rel).write_text(text)
    (clone / "bad.py").write_bytes(b"\xff\xfe\x00bad utf8 \xc3(")
    (clone / "x.lock").write_text("y")
    return clone


def test_preprocess_filters_and_lightly_cleans(tmp_path, capsys):
    clone = _clone(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "_repo_overview.md").write_text("keep me")
    (out / "stale.md").write_text("stale")
    (out / "stale-dir").mkdir()
    (out / "stale-dir" / "x").write_text("stale")
    written = template.preprocess(clone, out, commit="abc")
    names = sorted(p.relative_to(out).as_posix() for p in written)
    assert names == ["Dockerfile", "README.md", "backend/app/main.py"]
    assert (out / "backend/app/main.py").read_text() == "print('x')\n\nprint('y')\n"  # trailing spaces, blank runs
    assert (out / "README.md").read_text() == "# Readme  \n\n\n\ntext\n"  # .md passes through unchanged
    assert (out / "_repo_overview.md").read_text() == "keep me"
    assert not (out / "stale.md").exists() and not (out / "stale-dir").exists()
    records = [json.loads(line) for line in (out / "manifest.jsonl").read_text().splitlines()]
    assert [r["path"] for r in records] == names
    assert {r["repo_commit"] for r in records} == {"abc"}
    assert records[0]["language"] == "dockerfile" and records[2]["language"] == "python"
    printed = capsys.readouterr().out
    assert "big.py: exceeds" in printed and "bad.py: read error" in printed and "pyproject.toml: empty file" in printed


def test_preprocess_reads_the_commit_from_git(tmp_path, monkeypatch):
    clone = _clone(tmp_path)
    (clone / ".git").mkdir()
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="deadbeef\n", stderr="")

    monkeypatch.setattr(template.subprocess, "run", fake_run)
    template.preprocess(clone, tmp_path / "out")
    assert calls[0][:2] == ["git", "rev-parse"]
    assert json.loads((tmp_path / "out" / "manifest.jsonl").read_text().splitlines()[0])["repo_commit"] == "deadbeef"


def test_preprocess_needs_a_clone_when_it_must_ask_git(tmp_path):
    with pytest.raises(FileNotFoundError, match="clone not found"):
        template.preprocess(tmp_path / "nope", tmp_path / "out")
    (tmp_path / "plain").mkdir()
    with pytest.raises(FileNotFoundError, match="clone not found"):
        template.preprocess(tmp_path / "plain", tmp_path / "out")


def test_repo_commit_is_unknown_when_git_fails(tmp_path, monkeypatch):
    failed = SimpleNamespace(returncode=128, stdout="", stderr="x")
    monkeypatch.setattr(template.subprocess, "run", lambda *a, **k: failed)
    assert template.repo_commit(tmp_path) == "unknown"


def test_collect_files_applies_the_include_and_exclude_rules(tmp_path):
    clone = _clone(tmp_path)
    found = [f.relative_to(clone).as_posix() for f in template.collect_files(clone)]
    assert found == ["Dockerfile", "README.md", "backend/app/main.py", "bad.py", "big.py", "pyproject.toml"]


class _Git:
    """A fake `git` that records its calls and answers `rev-parse` from a settable commit."""

    def __init__(self, head: str | None, fail_on: str | None = None):
        self.head, self.fail_on, self.calls = head, fail_on, []

    def __call__(self, cmd, cwd=None, **kw):
        self.calls.append((cmd[1], cwd))
        if cmd[1] == self.fail_on:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        if cmd[1] == "clone":
            Path(cmd[-1], ".git").mkdir(parents=True)
        return SimpleNamespace(returncode=0, stdout=(self.head or "") + "\n", stderr="")


def test_clone_at_pinned_sha_clones_then_checks_out(tmp_path, monkeypatch):
    git = _Git(head=None)
    monkeypatch.setattr(template.subprocess, "run", git)
    clone = tmp_path / "raw" / "fastapi-template"
    template.clone_at_pinned_sha(clone)
    assert [c[0] for c in git.calls] == ["clone", "checkout"]
    assert (clone / ".git").is_dir()


def test_clone_is_skipped_when_already_at_the_pinned_sha(tmp_path, monkeypatch, capsys):
    clone = tmp_path / "c"
    (clone / ".git").mkdir(parents=True)
    git = _Git(head=template.PINNED_SHA)
    monkeypatch.setattr(template.subprocess, "run", git)
    template.clone_at_pinned_sha(clone)
    assert [c[0] for c in git.calls] == ["rev-parse"]
    assert "skipping clone" in capsys.readouterr().out


def test_clone_replaces_an_existing_clone_at_another_commit_or_with_force(tmp_path, monkeypatch):
    clone = tmp_path / "c"
    (clone / ".git").mkdir(parents=True)
    (clone / "old.txt").write_text("old")
    git = _Git(head="0" * 40)
    monkeypatch.setattr(template.subprocess, "run", git)
    template.clone_at_pinned_sha(clone)
    assert not (clone / "old.txt").exists() and [c[0] for c in git.calls] == ["rev-parse", "clone", "checkout"]
    git.calls.clear()
    git.head = template.PINNED_SHA
    template.clone_at_pinned_sha(clone, force=True)
    assert [c[0] for c in git.calls] == ["rev-parse", "clone", "checkout"]


def test_clone_refuses_to_replace_a_folder_that_is_not_a_clone(tmp_path, monkeypatch):
    clone = tmp_path / "c"
    clone.mkdir()
    (clone / "mine.txt").write_text("precious")
    monkeypatch.setattr(template.subprocess, "run", _Git(head=None))
    with pytest.raises(FileExistsError, match="not a git clone"):
        template.clone_at_pinned_sha(clone)
    assert (clone / "mine.txt").exists()
    (clone / "mine.txt").unlink()
    (clone / ".gitkeep").write_text("")  # a lone placeholder counts as empty
    template.clone_at_pinned_sha(clone)


def test_a_failing_git_command_names_the_command(tmp_path, monkeypatch):
    monkeypatch.setattr(template.subprocess, "run", _Git(head=None, fail_on="clone"))
    with pytest.raises(RuntimeError, match=r"git clone .* failed:\nboom"):
        template.clone_at_pinned_sha(tmp_path / "c")


def test_current_sha_is_none_without_a_clone_or_when_git_fails(tmp_path, monkeypatch):
    assert template.current_sha(tmp_path) is None
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(template.subprocess, "run", _Git(head=None, fail_on="rev-parse"))
    assert template.current_sha(tmp_path) is None


def test_write_overview_writes_header_summary_tree_and_contents(tmp_path, monkeypatch):
    seen = {}

    def fake_run(request):
        seen.update(request)
        return ["SUMMARY", "TREE", "CONTENT"]

    monkeypatch.setattr(template, "_run_gitingest", fake_run)
    target = tmp_path / "out" / "_repo_overview.md"
    template.write_overview(tmp_path / "clone", target)
    text = target.read_text()
    assert text.startswith("# Full Stack FastAPI Template — Repository Overview")
    assert template.PINNED_SHA in text and "## Summary\n\nSUMMARY" in text
    assert "```\nTREE\n```" in text and "CONTENT" in text
    assert seen["source"] == str(tmp_path / "clone") and seen["max_file_size"] == 100 * 1024
    assert "frontend/" in seen["exclude_patterns"] and "*.py" in seen["include_patterns"]


@pytest.fixture
def small_clone(tmp_path, monkeypatch):
    """A tiny clone, and no network for the Gitingest process: its only request (tiktoken's encoding file, for a
    token estimate it can do without) goes to a closed local port."""
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path / "tiktoken"))
    clone = tmp_path / "clone"
    (clone / "backend" / "app").mkdir(parents=True)
    (clone / "backend" / "app" / "main.py").write_text("app = 'kept'\n")
    (clone / "frontend").mkdir()
    (clone / "frontend" / "index.ts").write_text("export const left = 'out';\n")
    return clone


@pytest.mark.parametrize("token", [None, "ghs_" + "a.b-c_" * 60], ids=["no-token", "new-format-token"])
def test_write_overview_runs_the_real_gitingest_on_a_local_folder_offline(tmp_path, small_clone, monkeypatch, token):
    """The real Gitingest on a tiny folder. With a token too: Gitingest checks ``GITHUB_TOKEN`` even for a local
    folder and refuses GitHub's newer format, which GitHub Actions gives (the first refresh failed on this, #142)."""
    if token is None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    target = tmp_path / "_repo_overview.md"
    template.write_overview(small_clone, target)
    text = target.read_text()
    assert "## File Tree" in text and "main.py" in text and "app = 'kept'" in text
    assert "frontend" not in text.split("## File Tree", 1)[1]  # excluded by GITINGEST_EXCLUDE


def test_gitingest_does_not_touch_this_process_or_print(tmp_path, small_clone, capfd):
    """Importing Gitingest sends every library's log to stderr, with local values: these logs are public (#142)."""
    import logging
    import sys

    before = list(logging.root.handlers), logging.root.level, "gitingest" in sys.modules
    capfd.readouterr()
    template.write_overview(small_clone, tmp_path / "o.md")
    assert (list(logging.root.handlers), logging.root.level, "gitingest" in sys.modules) == before
    out = capfd.readouterr()
    assert out.err == "" and "Starting ingestion" not in out.out and "main.py" not in out.out


def test_gitingest_gets_no_secret(monkeypatch):
    names = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "VOYAGE_API_KEY", "R2_READ_SECRET_ACCESS_KEY", "ANYTHING_ELSE")
    for name in ("GITHUB_TOKEN", *names):
        monkeypatch.setenv(name, "MARKER-SECRET")
    monkeypatch.setenv("PATH", "/bin")
    env = template._gitingest_env()
    assert env["PATH"] == "/bin" and "MARKER-SECRET" not in env.values()


def test_a_gitingest_failure_names_the_error_type_only(tmp_path, capfd):
    with pytest.raises(RuntimeError) as caught:
        template.write_overview(tmp_path / "MARKER-MISSING", tmp_path / "o.md")
    # the runner records the type's name only, so the name must say what went wrong (#142 was found that way)
    assert type(caught.value).__name__ == "GitingestValueError" and not (tmp_path / "o.md").exists()
    assert "MARKER-MISSING" not in str(caught.value)
    assert "MARKER-MISSING" not in capfd.readouterr().err


def test_a_gitingest_that_dies_without_an_answer_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(template, "GITINGEST_RUNNER", tmp_path / "not-there.py")
    with pytest.raises(RuntimeError) as caught:
        template.write_overview(tmp_path, tmp_path / "o.md")
    assert type(caught.value).__name__ == "GitingestNoAnswer"


# =================================================================================================
# github: rendering
# =================================================================================================

ISSUE_KEYS = {"path", "source", "number", "title", "url", "labels", "state", "comment_count"}
DISCUSSION_KEYS = {
    "path", "source", "number", "title", "url", "answered", "category", "comment_count", "upvote_count",
}


def _headings(markdown: str) -> list[str]:
    return [line for line in markdown.splitlines() if re.match(r"#{1,3} ", line)]


def _read(rel: str) -> dict:
    return json.loads((MAY / "raw" / "github" / rel).read_text())


def test_synthetic_threads_render_like_may():
    """The synthetic issue and discussion have May's field set and section order."""
    md, manifest = github.render_issue(_read("issues/9000001.json"))
    assert set(manifest) == ISSUE_KEYS
    assert _headings(md) == [
        "# Synthetic issue one: invented question about widgets",
        "## Problem",
        "### Example Code",
        "### Description",
        "## Discussion",
        "### test-user-2 — maintainer (2026-01-02)",
        "### unknown (2026-01-04)",
    ]
    assert manifest["path"] == "issue-9000001.md" and manifest["labels"] == ["question", "answered"]
    assert manifest["state"] == "closed" and manifest["comment_count"] == 2
    assert "First Check" not in md and "an HTML comment" not in md and "Operating System" not in md
    assert "bot comment" not in md and "👍" not in md
    assert "**Issue #9000001** · state: closed · labels: question, answered · [https://" in md

    md, manifest = github.render_discussion(_read("discussions/9100001.json"))
    assert set(manifest) == DISCUSSION_KEYS
    assert _headings(md) == [
        "# Synthetic discussion one: invented question about gizmos",
        "## Question",
        "### Description",
        "## Accepted Answer",
        "## Discussion",
        "### test-user-3 (2026-03-03)",
    ]
    assert "_by test-user-2 on 2026-03-02_" in md
    assert "> **test-user-4 — maintainer:** Invented maintainer reply" in md
    assert "> **unknown:** Invented reply from a deleted account." in md
    assert "bot reply" not in md and "👍" not in md and "🙏" not in md
    assert manifest["answered"] is True and manifest["category"] == "Questions"
    assert manifest["comment_count"] == 2 and manifest["upvote_count"] == 3


def test_render_handles_empty_threads():
    md, manifest = github.render_issue(_read("issues/9000002.json"))
    assert "_(no description)_" in md and "### test-user-4 — maintainer (2026-02-10)" in md
    assert manifest["labels"] == ["bug"]
    md, manifest = github.render_discussion(_read("discussions/9100002.json"))
    assert _headings(md) == ["# Synthetic discussion two: invented unanswered question", "## Question"]
    assert manifest["answered"] is False and manifest["comment_count"] == 0
    bare, manifest = github.render_issue({"issue": {"number": 7}})
    assert bare.startswith("# Issue #7") and manifest["title"] == "Issue #7"
    bare, manifest = github.render_discussion({"number": 8})
    assert bare.startswith("# Discussion #8\n") and "_(no body)_" in bare and manifest["category"] == ""


def test_replies_to_the_accepted_answer_are_kept_once():
    accepted = {
        "isAnswer": True,
        "author": {"login": "test-user-1"},
        "authorAssociation": "MEMBER",
        "createdAt": "2026-03-01T00:00:00Z",
        "body": "Use Depends for the shared session.",
        "replies": {
            "nodes": [
                {"author": {"login": "test-user-2"}, "authorAssociation": "NONE", "body": "Correction: yield it."},
                {"author": {"login": "github-actions[bot]"}, "body": "bot reply"},
            ]
        },
    }
    discussion = {
        "number": 9100003,
        "title": "Synthetic discussion three",
        "isAnswered": True,
        "body": "How do I share a session?",
        "answer": {k: accepted[k] for k in ("author", "createdAt", "body")},
        "comments": {"nodes": [accepted]},
    }
    md, manifest = github.render_discussion(discussion)
    assert md.count("Use Depends for the shared session.") == 1
    assert "> **test-user-2:** Correction: yield it." in md
    assert md.index("## Accepted Answer") < md.index("Correction: yield it.")
    assert "bot reply" not in md and "## Discussion" not in md
    assert manifest["comment_count"] == 1


def test_render_matches_the_committed_processed_fixtures(tmp_path):
    written = github.preprocess(MAY / "raw" / "github" / "issues", MAY / "raw" / "github" / "discussions", tmp_path)
    assert sorted(p.name for p in written) == [
        "discussion-9100001.md", "discussion-9100002.md", "issue-9000001.md", "issue-9000002.md",
    ]
    for page in written:
        assert page.read_text() == (MAY / "processed" / "github" / page.name).read_text()
    assert (tmp_path / "manifest.jsonl").read_text() == (MAY / "processed" / "github" / "manifest.jsonl").read_text()


def test_preprocess_with_no_raw_files_warns(tmp_path, capsys):
    assert github.preprocess(tmp_path / "a", tmp_path / "b", tmp_path / "out") == []
    assert "WARNING: no raw JSON found" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", ""),
        ("### First Check\n\n- [x] a\n\n## Real\n\ntext", "## Real\n\ntext"),
        ("intro\n\n### Description\n\n_No response_", "intro"),
        (
            "### Example Code\n\n```py\n# Not a header\nx = 1\n```\n",
            "### Example Code\n\n```py\n# Not a header\nx = 1\n```",
        ),
        ("### Example Code\n\n```\nx\n### First Check\n```", "### Example Code\n\n```\nx"),
    ],
)
def test_strip_template_boilerplate(text, expected):
    assert github.strip_template_boilerplate(text) == expected


def test_small_text_helpers():
    assert github.is_bot("Dependabot") and github.is_bot("x[bot]")
    assert not github.is_bot("test-user-1") and not github.is_bot(None)
    assert github.clean_body(None) == "" and github.clean_body("a <!-- c --> \n\n\n\nb  ") == "a\n\nb"
    assert github.is_low_signal("  ") and github.is_low_signal("👍") and not github.is_low_signal("ok")


def test_load_github_token(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "  tok  ")
    assert github.load_github_token(env_file=tmp_path / "none") == "tok"
    for bad in ("", "your_github_token_here"):
        monkeypatch.setenv("GITHUB_TOKEN", bad)
        with pytest.raises(RuntimeError, match="GITHUB_TOKEN is not set"):
            github.load_github_token(env_file=tmp_path / "none")
    env = tmp_path / ".env"
    env.write_text("GITHUB_TOKEN=from-file\n")
    monkeypatch.delenv("GITHUB_TOKEN")
    assert github.load_github_token(env_file=env) == "from-file"


def test_make_session_sends_the_token_and_api_version():
    session = github.make_session("tok")
    assert session.headers["Authorization"] == "Bearer tok"
    assert session.headers["X-GitHub-Api-Version"] == "2022-11-28"
