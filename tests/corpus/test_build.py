"""corpus.build: the unified document stream.

The fixtures are a slice of May's corpus: 4 docs pages and 2 template files (MIT upstream) plus 4
synthetic GitHub threads. The expected hashes below were taken from May's ``documents.jsonl`` lines
for the same pages and files, so a change to how the build reads or labels a document shows up here.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from corpus.build import (
    COMMON_FIELDS,
    PRIORITY,
    check_common_fields,
    load_documents,
    write_documents_jsonl,
)

FIXTURES = Path(__file__).parent / "fixtures"
MAY = FIXTURES / "may"

# file_path -> (source, SHA-256 of the content) for the same pages and files in May's documents.jsonl.
MAY_LINES = {
    "official_docs::about/index.md": (
        "official_docs",
        "7500691cfc747c2ff24eeb6bfd30cac73934b9f59f835a42e81c905fe2a3e65b",
    ),
    "official_docs::advanced/graphql/index.md": (
        "official_docs",
        "5bf560922c5e95a49131f74836c39b7cb9cc37638c4711f98d9197941fa05ea8",
    ),
    "official_docs::resources/index.md": (
        "official_docs",
        "3f20ec915b1ba3190ab78d37edb1f71a8f90a49b8b78b968ec252782962ac2d3",
    ),
    "official_docs::tutorial/first-steps/index.md": (
        "official_docs",
        "8f118e16df01f77f99763166583d89e3b7f1094df675a9dd02cc69f3b0715f12",
    ),
    "backend/app/initial_data.py": (
        "template_repo",
        "4fe468f7c0b42d5f9fcac5257c2f8fb239885d4e472d0f66f55ccaa82c9d3c05",
    ),
    "backend/scripts/lint.sh": (
        "template_repo",
        "b30c99ea9cb24ec7292e5a075226381fab2781261732b78b41b24b8ccf0d429b",
    ),
}


def test_load_documents_matches_may_fixtures(processed):
    docs = {d.meta["file_path"]: d for d in load_documents(processed)}
    for file_path, (source, sha) in MAY_LINES.items():
        doc = docs[file_path]
        assert doc.meta["source"] == source
        assert doc.meta["content_sha256"] == sha
        assert hashlib.sha256(doc.content.encode()).hexdigest() == sha
        assert doc.meta["priority"] == PRIORITY[source]


def test_every_document_has_the_common_fields_and_a_forward_slash_path(processed):
    docs = load_documents(processed)
    assert {d.meta["source"] for d in docs} == set(PRIORITY)  # all four sources, in a fixed order
    assert [d.meta["source"] for d in docs] == sorted((d.meta["source"] for d in docs), key=list(PRIORITY).index)
    assert check_common_fields(docs) == []
    for doc in docs:
        assert all(doc.meta[f] not in (None, "") for f in COMMON_FIELDS)
        assert "\\" not in doc.meta["file_path"]
        assert re.fullmatch(r"[0-9a-f]{64}", doc.meta["content_sha256"])
    threads = [d for d in docs if d.meta["source"].startswith("github")]
    assert len(threads) == 4
    assert {d.meta["file_path"] for d in threads} == {
        "github_issue::9000001",
        "github_issue::9000002",
        "github_discussion::9100001",
        "github_discussion::9100002",
    }
    assert all(d.meta["source_id"] in (9000001, 9000002, 9100001, 9100002) for d in threads)


def test_file_path_uses_forward_slashes(tmp_path):
    # A Windows build wrote `source_html: tutorial\first-steps\index.html` (May's files still do).
    page = tmp_path / "fastapi-docs" / "tutorial" / "first-steps" / "index.md"
    page.parent.mkdir(parents=True)
    page.write_text("---\nsource_html: tutorial\\first-steps\\index.html\ntitle: First Steps\n---\n\n# First Steps\n")
    (doc,) = load_documents(tmp_path)
    assert doc.meta["file_path"] == "official_docs::tutorial/first-steps/index.md"
    assert doc.meta["source_html"] == "tutorial/first-steps/index.html"
    assert doc.meta["url"] == "https://fastapi.tiangolo.com/tutorial/first-steps/"
    assert doc.meta["page"] == "tutorial/first-steps/index"


@pytest.mark.parametrize(
    ("source_html", "url"),
    [
        ("index.html", "https://fastapi.tiangolo.com/"),
        ("about/index.html", "https://fastapi.tiangolo.com/about/"),
        ("release-notes.html", "https://fastapi.tiangolo.com/release-notes/"),
    ],
)
def test_docs_url_is_derived_from_source_html(tmp_path, source_html, url):
    page = tmp_path / "fastapi-docs" / "page.md"
    page.parent.mkdir()
    page.write_text(f"---\nsource_html: {source_html}\ntitle: T\n---\n\nbody\n")
    (doc,) = load_documents(tmp_path)
    assert doc.meta["url"] == url


def test_a_page_without_frontmatter_keeps_its_whole_text_and_falls_back_to_its_path(tmp_path):
    page = tmp_path / "fastapi-docs" / "notes.md"
    page.parent.mkdir()
    page.write_text("---\nno closing line\n")  # starts like frontmatter but never ends
    (doc,) = load_documents(tmp_path)
    assert doc.content == "---\nno closing line\n"
    assert doc.meta["title"] == "notes.md"
    assert doc.meta["url"] == ""
    assert doc.meta["file_path"] == "official_docs::notes.md"


def test_the_template_overview_is_a_document_and_missing_files_are_skipped(tmp_path):
    template = tmp_path / "fastapi-template"
    template.mkdir()
    (template / "manifest.jsonl").write_text(
        json.dumps({"path": "a.py", "file_type": ".py", "language": "python", "repo_commit": "abc"})
        + "\n\n"
        + json.dumps({"path": "gone.py"})
        + "\n"
    )
    (template / "a.py").write_text("x = 1\n")
    (template / "_repo_overview.md").write_text("# Overview\n")
    docs = load_documents(tmp_path)
    assert [d.meta["file_path"] for d in docs] == ["a.py", "_repo_overview.md"]
    assert docs[1].meta["repo_commit"] == "abc"  # the overview carries the commit of the manifest


def test_an_empty_processed_folder_gives_no_documents(tmp_path):
    assert load_documents(tmp_path) == []


def test_check_common_fields_reports_what_is_missing(processed):
    docs = load_documents(processed)
    docs[0].meta["title"] = ""
    assert check_common_fields(docs) == [(docs[0].meta["source_id"], "title")]


def test_write_documents_jsonl_round_trips(processed, tmp_path):
    docs = load_documents(processed)
    out = tmp_path / "documents.jsonl"
    write_documents_jsonl(docs, out)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["id"] for r in rows] == [d.id for d in docs]
    assert rows[0]["meta"]["file_path"] == docs[0].meta["file_path"]
    assert rows[0]["content"] == docs[0].content


# --- Privacy: the GitHub fixtures are synthetic -------------------------------------------------

SYNTHETIC_LOGIN = re.compile(r"test-user-\d+")
SYNTHETIC_BOT = "test-bot[bot]"  # an invented bot name: the renderer drops it because it ends in [bot]
DELETED_ACCOUNT = "unknown"  # what the renderer writes for a deleted account
THREAD_NUMBERS = range(9_000_000, 9_200_000)


def _github_fixtures() -> list[Path]:
    return sorted(p for p in MAY.rglob("*") if p.is_file() and "github" in p.relative_to(MAY).parts)


def test_no_real_thread_text_in_fixtures():
    """Every GitHub fixture is synthetic, checked against an allowlist (nothing real is needed to check it).

    Logins are ``test-user-N``, the invented bot, or missing (a deleted account); thread numbers are in
    9000000-9199999; titles start with "Synthetic"; the only @-mentions are of ``test-user-N``. Docs and
    template fixtures are MIT-licensed upstream copies (see ``fixtures/NOTICE``) and are not checked here.
    """
    files = _github_fixtures()
    assert len(files) == 9  # 4 raw + 4 processed threads and the manifest
    for path in files:
        text = path.read_text(encoding="utf-8")
        for login in _logins_in(text):
            assert SYNTHETIC_LOGIN.fullmatch(login) or login in {SYNTHETIC_BOT, DELETED_ACCOUNT}, (
                f"{path.name}: {login}"
            )
        assert '"login": null' not in text  # a deleted account is written as a null user, not a null login
        for number in _numbers_in(text):
            assert int(number) in THREAD_NUMBERS, f"{path.name}: thread number {number}"
        for title in _titles_in(text):
            assert title.startswith("Synthetic"), f"{path.name}: title {title!r}"
        for mention in re.findall(r"@([A-Za-z0-9-]+)", text):
            assert SYNTHETIC_LOGIN.fullmatch(mention), f"{path.name}: mention @{mention}"
        for line in text.splitlines():
            if path.suffix == ".md" and line.startswith("# "):
                assert line.startswith("# Synthetic"), f"{path.name}: heading {line!r}"


def _titles_in(text: str) -> list[str]:
    """Every thread title in raw JSON and in the manifest."""
    return re.findall(r'"title":\s*"([^"]*)"', text)


def test_the_allowlist_rejects_real_looking_values():
    """The check is not empty decoration: values outside the allowlist are caught by the same helpers."""
    sample = '{"title": "How do I deploy?", "number": 4521, "user": {"login": "someone"}}'
    assert [login for login in _logins_in(sample) if not SYNTHETIC_LOGIN.fullmatch(login)] == ["someone"]
    assert [n for n in _numbers_in(sample) if int(n) not in THREAD_NUMBERS] == ["4521"]
    assert [t for t in _titles_in(sample) if not t.startswith("Synthetic")] == ["How do I deploy?"]


def _logins_in(text: str) -> list[str]:
    """Every user name written where a thread names its author (raw JSON and rendered Markdown)."""
    return [
        *re.findall(r'"login":\s*"([^"]+)"', text),
        *re.findall(r"^### (\S+?)(?: — maintainer)? \(", text, flags=re.MULTILINE),
        *re.findall(r"^_by (\S+) on ", text, flags=re.MULTILINE),
        *re.findall(r"^> \*\*(\S+?)(?: — maintainer)?:\*\*", text, flags=re.MULTILINE),
    ]


def _numbers_in(text: str) -> list[str]:
    """Every thread number written as one: ``#N``, ``issues/N``, ``issue-N``, ``"number": N``."""
    return re.findall(r'(?:#|issues/|discussions/|issue-|discussion-|"number":\s*)(\d+)', text)


def test_the_privacy_check_finds_logins_and_numbers_where_threads_put_them():
    sample = '{"user": {"login": "a-b"}}\n### c (2026-01-01)\n### d — maintainer (x)\n_by e on 2026\n> **f:** hi'
    assert _logins_in(sample) == ["a-b", "c", "d", "e", "f"]
    assert _numbers_in('**Issue #12** [x](https://h/issues/34) issue-56.md "number": 78') == ["12", "34", "56", "78"]


def test_strict_loading_refuses_a_folder_without_every_source(tmp_path):
    (tmp_path / "fastapi-docs").mkdir()
    with pytest.raises(FileNotFoundError, match="fastapi-template/, github/"):
        load_documents(tmp_path, require_all_sources=True)


def test_strict_loading_refuses_a_folder_with_no_documents(tmp_path):
    for name in ("fastapi-docs", "fastapi-template", "github"):
        (tmp_path / name).mkdir()
    with pytest.raises(ValueError, match="no documents"):
        load_documents(tmp_path, require_all_sources=True)


def test_strict_loading_reads_a_full_folder(processed):
    assert load_documents(processed, require_all_sources=True) == load_documents(processed)
