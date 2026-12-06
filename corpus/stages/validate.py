"""Stage 3, ``validate``: refuse a fetch that answered but is wrong, before anything is built from it.

A source can answer and still be useless: the docs site returning its 404 or a cookie page for every URL,
GitHub returning an empty page or rate-limit JSON. This stage checks the files in ``<work_dir>/fetched/``
against fixed bounds and fails with the source named (``docs``, ``template``, ``issues``, ``discussions``):

* docs: within ``docs_tolerance`` of the previous corpus; no mostly-empty pages; every page English
  (``<html lang="en">``, no language folder); no two pages with the same content; the link-only share of the
  site (navigation leaking into the content) low; the three must-exist pages present with their known
  headings and at least their recorded number of code blocks;
* template: at least ``template_min_files`` kept files;
* threads: ``issues_expected`` and ``discussions_expected`` within ``threads_tolerance``; every record has its
  required fields and a real opening post; every URL is in ``fastapi/fastapi``; no URL twice.

The manifest lists failed checks by name, source and numbers: never page or thread text, never a title.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from corpus.build import _parse_frontmatter
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import PreviousCorpus
from corpus.refresh import StageContext, register_stage
from corpus.selection import MIN_BODY_CHARS
from corpus.sources import docs_mirror, template
from corpus.sources.docs_html import collect_html_files, process_html_file
from corpus.stages.fetch import DOCS_DIR, GITHUB_DIR, TEMPLATE_DIR, fetched_dir

STAGE = "validate"
THREAD_URL_PREFIX = "https://github.com/fastapi/fastapi/"
MAX_EMPTY_SHARE = 0.10  # share of pages the converter drops as empty
MAX_NAVIGATION_MEAN = 0.25  # mean link-only share of a page's text
MAX_NAVIGATION_PAGE = 0.50  # a page above this is link-heavy
MAX_NAVIGATION_PAGES = 0.10  # share of link-heavy pages (a people listing is one; a site-wide menu is all)

# Page -> (headings it must keep, fewest code blocks). Measured on the live site on 6 Dec 2026; raise or lower
# a number on purpose when the docs are restructured, never to quiet a failure.
MUST_EXIST: dict[str, tuple[tuple[str, ...], int]] = {
    "tutorial/first-steps": (("# First Steps", "### Check it", "### OpenAPI", "## Recap"), 22),
    "tutorial/security/oauth2-jwt": (
        ("## About JWT", "## Password hashing", "## Handle JWT tokens", "## Recap"),
        14,
    ),
    "advanced/websockets": (
        ("## Create a `websocket`", "## Try it", "## Handling disconnections and multiple clients"),
        11,
    ),
}
_HTML_LANG = re.compile(r"<html\b[^>]*\blang\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_LINK_ONLY_LINE = re.compile(r"[-*\s]*\[[^\]]*\]\([^)]*\)\s*")
_CODE_FENCE = re.compile(r"(?m)^```")


def navigation_ratio(body: str) -> float:
    """The share of a page's text that sits on lines holding nothing but a link (menus, link lists)."""
    lines = [line for line in body.splitlines() if line.strip()]
    total = sum(len(line) for line in lines)
    if not total:
        return 0.0
    return sum(len(line) for line in lines if _LINK_ONLY_LINE.fullmatch(line)) / total


def code_blocks(body: str) -> int:
    return len(_CODE_FENCE.findall(body)) // 2


class _Failures:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, source: str, check: str, **numbers: Any) -> None:
        self.items.append({"source": source, "check": check, **numbers})


def _within(found: int, expected: float, tolerance: float) -> bool:
    return expected * (1 - tolerance) - 1e-9 <= found <= expected * (1 + tolerance) + 1e-9


def _check_docs(
    cfg: RefreshConfig, docs_dir: Path, previous: PreviousCorpus | None, failures: _Failures
) -> dict[str, int]:
    files = collect_html_files(docs_dir) if docs_dir.is_dir() else []
    bodies: dict[str, str] = {}
    not_english = 0
    for html_file in files:
        rel = html_file.relative_to(docs_dir)
        raw = html_file.read_text(encoding="utf-8", errors="replace")
        match = _HTML_LANG.search(raw)
        language = (match.group(1) if match else "").lower()
        if docs_mirror.is_language_path(rel.parts[0]) or not (language == "en" or language.startswith("en-")):
            not_english += 1
        converted, _reason = process_html_file(html_file, docs_dir)
        if converted is not None:
            bodies[rel.parent.as_posix() if rel.name == "index.html" else rel.with_suffix("").as_posix()] = (
                _parse_frontmatter(converted)[1]
            )
    counts = {"docs_html": len(files), "docs_pages": len(bodies)}

    empty = len(files) - len(bodies)
    if not files or empty / len(files) > MAX_EMPTY_SHARE:
        failures.add("docs", "mostly-empty", html_pages=len(files), empty=empty)
    if not_english:
        failures.add("docs", "not-english", pages=not_english)
    if previous is not None:
        expected = previous.counts.get("official_docs", 0)
        if not _within(len(bodies), expected, cfg.docs_tolerance):
            failures.add("docs", "count-bound", found=len(bodies), previous=expected, tolerance=cfg.docs_tolerance)

    hashes = [hashlib.sha256(body.encode("utf-8")).hexdigest() for body in bodies.values()]
    if len(hashes) != len(set(hashes)):
        failures.add("docs", "duplicates", pages=len(hashes) - len(set(hashes)))

    ratios = [navigation_ratio(body) for body in bodies.values()]
    heavy = sum(1 for ratio in ratios if ratio > MAX_NAVIGATION_PAGE)
    if ratios and (sum(ratios) / len(ratios) > MAX_NAVIGATION_MEAN or heavy / len(ratios) > MAX_NAVIGATION_PAGES):
        failures.add("docs", "navigation-ratio", link_heavy_pages=heavy, pages=len(ratios))

    for page, (headings, fewest_blocks) in MUST_EXIST.items():
        body = bodies.get(page)
        if body is None:
            failures.add("docs", "must-exist-missing", page=page)
            continue
        present = {line.strip() for line in body.splitlines()}
        missing = [h for h in headings if h not in present]
        if missing:
            failures.add("docs", "must-exist-headings", page=page, missing=len(missing))
        if code_blocks(body) < fewest_blocks:
            failures.add("docs", "must-exist-code-blocks", page=page, found=code_blocks(body), fewest=fewest_blocks)
    return counts


def _check_template(cfg: RefreshConfig, template_dir: Path, failures: _Failures) -> dict[str, int]:
    kept = 0
    if template_dir.is_dir():
        for path in template.collect_files(template_dir):
            if 0 < path.stat().st_size <= template.MAX_FILE_SIZE:
                kept += 1
    if kept < cfg.template_min_files:
        failures.add("template", "min-files", found=kept, fewest=cfg.template_min_files)
    return {"template_files": kept}


def _thread_problem(record: Any, source: str) -> str | None:
    """Why a thread file is not a good record (a field name or a rule, never its text); ``None`` when fine."""
    if not isinstance(record, dict):
        return "not-an-object"
    if source == "issues":
        issue = record.get("issue")
        if not isinstance(issue, dict) or not isinstance(record.get("comments"), list):
            return "missing-issue-or-comments"
        fields = {"number": issue.get("number"), "title": issue.get("title"), "html_url": issue.get("html_url")}
        url, body = issue.get("html_url"), issue.get("body")
    else:
        fields = {"number": record.get("number"), "title": record.get("title"), "url": record.get("url")}
        if not isinstance(record.get("answer"), dict):
            return "missing-answer"
        url, body = record.get("url"), record.get("body")
    for name, value in fields.items():
        if value in (None, "", 0):
            return f"missing-{name}"
    if not isinstance(body, str) or len(body.strip()) < MIN_BODY_CHARS:
        return "body-too-short"
    if not str(url).startswith(THREAD_URL_PREFIX):
        return "other-repository"
    return None


def _check_threads(cfg: RefreshConfig, github_dir: Path, failures: _Failures) -> dict[str, int]:
    counts: dict[str, int] = {}
    urls: list[str] = []
    for source, expected in (("issues", cfg.issues_expected), ("discussions", cfg.discussions_expected)):
        files = sorted((github_dir / source).glob("*.json")) if (github_dir / source).is_dir() else []
        counts[source] = len(files)
        if not _within(len(files), expected, cfg.threads_tolerance):
            failures.add(source, "count-bound", found=len(files), expected=expected, tolerance=cfg.threads_tolerance)
        problems: dict[str, int] = {}
        for file in files:
            try:
                record = json.loads(file.read_text(encoding="utf-8"))
            except ValueError:
                record = None
            problem = _thread_problem(record, source)
            if problem:
                problems[problem] = problems.get(problem, 0) + 1
            else:
                body = record["issue"] if source == "issues" else record
                urls.append(str(body.get("html_url") or body.get("url")))
        for problem, number in sorted(problems.items()):
            failures.add(source, "record", problem=problem, records=number)
    if len(urls) != len(set(urls)):
        failures.add("threads", "duplicates", records=len(urls) - len(set(urls)))
    return counts


def run(cfg: RefreshConfig, fetched: Path, previous: PreviousCorpus | None) -> Manifest:
    """``ok`` when every check passes; else ``failed`` with ``details["failures"]`` naming source and check."""
    failures = _Failures()
    counts: dict[str, int] = {}
    counts |= _check_docs(cfg, fetched / DOCS_DIR, previous, failures)
    counts |= _check_template(cfg, fetched / TEMPLATE_DIR, failures)
    counts |= _check_threads(cfg, fetched / GITHUB_DIR, failures)
    if failures.items:
        details = {"reason": "invalid-source", "failures": failures.items}
        return Manifest(stage=STAGE, run_id=cfg.run_id, status="failed", counts=counts, details=details)
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts, details={"failures": []})


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: validate this run's fetched files against the latest published version."""
    from corpus.previous import load
    from corpus.schema import latest_published
    from corpus.stages.check_changes import open_store

    store = open_store()
    version = latest_published(store.read_index()[0])
    previous = load(store, version) if version is not None else None
    return run(ctx.cfg, fetched_dir(ctx.cfg), previous)


register_stage(STAGE, stage)
