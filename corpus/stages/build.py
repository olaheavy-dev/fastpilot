"""Stage 4, ``build``: turn the validated fetch into the documents that get indexed.

``stage`` first tries the keys and files that later stages need (``corpus.preflight``); ``run`` then does this:

1. **Process** ``<work_dir>/fetched/`` into ``<work_dir>/processed/`` (the folder layout ``corpus.build``
   reads): docs pages to Markdown, template files cleaned plus the one repository overview, threads rendered.
2. **Redact** emails and key-like strings in the threads (the patterns of ``OutputValidator``: ``EMAIL``,
   ``API_KEY_SK``, ``API_KEY_AWS``). The redacted text is written back, so the files, ``documents.jsonl`` and
   the index all hold the same text; ``content_sha256`` is computed **after** redaction. This changes the hash
   of every thread it touches, and golden health treats such a source as changed (ruling R3).
3. **Categorise** every document: rules first, a model for the rest (``corpus.categorise``). The model calls
   are charged to the run's ``Budget``.
4. **Check** the bounds: ``general`` at most ``general_max_share`` of the documents, each category's share
   within ``category_shift_max`` (relative) of the previous corpus, every ``file_path`` safe. The share check
   is skipped once, as a **re-baseline** (``details["category_rebaseline"]``, shown in the notice), when the
   previous version is the bootstrap or this run is a settings migration (its index settings differ only in
   provenance): spec, "The categoriser": "The first refresh re-baselines the category shares, as it does for
   the chunker change", because the model will not copy May's calls exactly. The ``general`` cap always applies.
   Every valid model answer is also appended at once to ``<work_dir>/cache/categories.jsonl`` (never deleted by
   this stage), so a stopped or failed build does not pay for the same answers again. A model answer of
   ``general`` is asked once more for the most specific category; ``reasked_general`` and ``stayed_general``
   in the manifest count those documents.
5. **Write** ``<work_dir>/build/documents.jsonl``: one line per document with ``file_path``, ``source``,
   ``source_id``, ``content_sha256``, ``title`` and ``category`` (no text), the file the previous-corpus loader
   and golden health read.

The manifest holds counts, ids and settings only: never a title or any text. Its ``details`` carry what the
publish stage needs for ``report.json``: ``counts`` (documents per source), ``category_counts``,
``template_ref`` and ``recent_ids``, both passed through from the fetch manifest.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from haystack import Document

from app.augmentations.security import OutputValidator
from app.components.vector_names import UNKNOWN, index_settings, provenance_only_difference
from app.config import get_settings
from corpus import build as documents_build
from corpus import manifest as manifests
from corpus.budget import Budget
from corpus.categorise import CATEGORIES, THREAD_SOURCES, categorise_documents, prompt_fingerprint
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import PreviousCorpus
from corpus.refresh import StageContext, register_stage
from corpus.sources import docs_html, template
from corpus.sources import github as github_source
from corpus.stages.fetch import DOCS_DIR, GITHUB_DIR, TEMPLATE_DIR
from corpus.stages.fetch import fetched_dir as fetched_path

STAGE = "build"
# gpt-6-luna, measured 28 Dec 2026 over 494 calls: $0.00018 ($0.125 input with the cache write, $0.50 output per
# million tokens).
USD_PER_CATEGORISER_CALL = 0.0002
DOCUMENTS_NAME = "documents.jsonl"
FAILED_DOCUMENTS_NAME = "documents.failed.jsonl"  # a failed build's output, kept to see what went wrong; never indexed
CACHE_NAME = "categories.jsonl"
REDACTED_TAGS = ("EMAIL", "API_KEY_SK", "API_KEY_AWS")
UNSAFE_PATH = re.compile(r"[\x00-\x1f\x7f\\]")


def processed_dir(cfg: RefreshConfig) -> Path:
    return cfg.work_dir / "processed"


def documents_path(cfg: RefreshConfig) -> Path:
    return cfg.work_dir / "build" / DOCUMENTS_NAME


def cache_path(cfg: RefreshConfig) -> Path:
    """The categoriser's answers, kept across failed or stopped builds (``run`` never deletes it)."""
    return cfg.work_dir / "cache" / CACHE_NAME


def load_answers(path: Path, fingerprint: str) -> dict[str, str]:
    """The answers saved by earlier attempts: ``{"content_sha256", "category", "fingerprint"}`` per line, last
    one wins. A line is skipped when it is not JSON, names an unknown category or has another fingerprint (a
    different model or prompt) or none."""
    answers: dict[str, str] = {}
    if not path.exists():
        return answers
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
            key, category = record["content_sha256"], record["category"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(key, str) and category in CATEGORIES and record.get("fingerprint") == fingerprint:
            answers[key] = category
    return answers


def _answer_saver(path: Path, fingerprint: str) -> Callable[[str, str], None]:
    path.parent.mkdir(parents=True, exist_ok=True)

    def save(key: str, category: str) -> None:
        # a run killed mid-write can leave a last line without a newline: start a fresh line, never glue on to it
        torn = path.exists() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
        record = {"content_sha256": key, "category": category, "fingerprint": fingerprint}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(("\n" if torn else "") + json.dumps(record) + "\n")

    return save


# --- processing and redaction ---


def _redactor() -> Callable[[str], str]:
    """A function that removes emails and key-like strings, using ``OutputValidator``'s own patterns."""
    patterns = [
        re.compile(pattern, re.IGNORECASE)
        for tag, pattern in OutputValidator.REDACTION_PATTERNS
        if tag in REDACTED_TAGS
    ]
    tags = [tag for tag, _ in OutputValidator.REDACTION_PATTERNS if tag in REDACTED_TAGS]

    def redact(text: str) -> str:
        for tag, pattern in zip(tags, patterns, strict=True):
            text = pattern.sub(f"[REDACTED-{tag}]", text)
        return text

    return redact


def _redact_threads(github_dir: Path) -> None:
    """Rewrite every thread file and its manifest record with emails and key-like strings removed."""
    redact = _redactor()
    for path in sorted(github_dir.glob("*.md")):
        path.write_text(redact(path.read_text(encoding="utf-8")), encoding="utf-8")
    manifest = github_dir / "manifest.jsonl"
    if manifest.exists():
        lines = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if line.strip():
                record = json.loads(line)
                record["title"] = redact(str(record.get("title") or ""))
                line = json.dumps(record)
            lines.append(line)
        manifest.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


_DIRECTORY_LINE = re.compile(r"(?m)^Directory: .*$")


def _stabilise_overview(path: Path) -> None:
    """Remove the local folder path Gitingest writes, so the overview's hash does not change with the machine."""
    text = path.read_text(encoding="utf-8")
    path.write_text(_DIRECTORY_LINE.sub(f"Directory: {TEMPLATE_DIR}", text), encoding="utf-8")


def process_fetched(cfg: RefreshConfig, template_ref: str) -> Path:
    """Build ``processed/`` from ``fetched/`` (replacing what an earlier attempt left); returns its path."""
    fetched, out = fetched_path(cfg), processed_dir(cfg)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    docs_out = out / documents_build.SUBFOLDERS[0]
    docs_out.mkdir()
    docs_in = fetched / DOCS_DIR
    for html_file in docs_html.collect_html_files(docs_in) if docs_in.is_dir() else []:
        markdown, _reason = docs_html.process_html_file(html_file, docs_in)
        if markdown is not None:
            target = docs_out / html_file.relative_to(docs_in).with_suffix(".md")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(markdown, encoding="utf-8")

    template_in, template_out = fetched / TEMPLATE_DIR, out / documents_build.SUBFOLDERS[1]
    with contextlib.redirect_stdout(io.StringIO()):  # the helpers print file names; nothing is printed here
        template.preprocess(template_in, template_out, commit=template_ref)
        overview = template_out / template.OVERVIEW_NAME
        template.write_overview(template_in, overview, ref=template_ref)
        _stabilise_overview(overview)
        github_out = out / documents_build.SUBFOLDERS[2]
        github_source.preprocess(
            fetched / GITHUB_DIR / "issues", fetched / GITHUB_DIR / "discussions", github_out
        )
    _redact_threads(github_out)
    return out


# --- categorising and checking ---


def categoriser_input(doc: Document) -> dict[str, Any]:
    """The mapping ``categorise_documents`` wants: the text is ``body`` for a thread and ``content`` otherwise."""
    text_key = "body" if doc.meta.get("source") in THREAD_SOURCES else "content"
    return {**doc.meta, text_key: doc.content or ""}


def unsafe_paths(file_paths: Iterable[str]) -> list[str]:
    """The ``file_path``s that are empty, absolute, hold ``..``, a backslash or a control character."""
    bad = []
    for path in file_paths:
        key = path.split("::", 1)[-1]
        parts = key.split("/")
        if not path or key.startswith("/") or ".." in parts or UNSAFE_PATH.search(path) or "" in parts:
            bad.append(path)
    return bad


def category_failures(
    cfg: RefreshConfig,
    category_counts: Mapping[str, int],
    previous_counts: Mapping[str, int] | None,
    general_paths: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Failed checks on the category counts: the ``general`` cap, and each share's move since the last corpus.

    ``general_paths`` are the ``file_path``s filed as ``general``; they are listed in the ``general-share``
    failure (ids only, never a title or text) so the founder can see which documents.
    """
    failures: list[dict[str, Any]] = []
    total = sum(category_counts.values())
    general = category_counts.get("general", 0)
    if total and general / total > cfg.general_max_share:
        failures.append(
            {
                "check": "general-share",
                "general": general,
                "documents": total,
                "max": cfg.general_max_share,
                "general_files": sorted(general_paths),
            }
        )
    before = sum(previous_counts.values()) if previous_counts else 0
    if total and before:
        for category in sorted(set(category_counts) | set(previous_counts or {})):
            old = (previous_counts or {}).get(category, 0) / before
            new = category_counts.get(category, 0) / total
            if old == 0:
                continue  # a category with no past share has nothing to move from
            if abs(new - old) / old > cfg.category_shift_max + 1e-9:
                failures.append(
                    {
                        "check": "category-shift",
                        "category": category,
                        "share": round(new, 4),
                        "previous_share": round(old, 4),
                        "max_relative": cfg.category_shift_max,
                    }
                )
    return failures


def category_rebaseline(previous: PreviousCorpus | None) -> bool:
    """True when this run re-baselines the category shares: the previous version is the bootstrap, or the run is a
    settings migration. Build cannot see Qdrant, so it compares the previous settings with today's using the
    previous Qdrant version: a Qdrant-only change does not move categories (index and evaluate handle it)."""
    if previous is None:
        return False
    if previous.version.bootstrap:
        return True
    qdrant_version = str(previous.index_settings.get("qdrant_version", UNKNOWN))
    return provenance_only_difference(previous.index_settings, index_settings(get_settings(), qdrant_version))


def _fetch_details(cfg: RefreshConfig) -> dict[str, Any]:
    fetch = manifests.read("fetch", cfg.work_dir)
    if fetch is None or fetch.status != "ok":
        raise RuntimeError("build needs the fetch manifest of this run")
    return fetch.details


def _write_documents(path: Path, docs: list[Document], categories: Mapping[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for doc in docs:
            meta = doc.meta
            record = {
                "file_path": meta["file_path"],
                "source": meta["source"],
                "source_id": str(meta["source_id"]),
                "content_sha256": meta["content_sha256"],
                "title": meta["title"],
                "category": categories[meta["content_sha256"]],
            }
            handle.write(json.dumps(record) + "\n")


def run(
    cfg: RefreshConfig,
    previous: PreviousCorpus | None,
    *,
    call: Callable[[str], str],
    budget: Budget,
    cache: dict[str, str] | None = None,
) -> Manifest:
    """Process, redact, categorise and check; ``ok`` with ``documents.jsonl`` written, else ``failed``.

    ``call`` is the model call for the categoriser (tests pass a fake); each call is charged to ``budget`` as it is
    sent, so a failure of any kind leaves every call made in the spend.
    A budget crossing raises ``BudgetExceeded``, which the runner turns into a failed "budget" run.
    """
    fetch_details = _fetch_details(cfg)
    shutil.rmtree(documents_path(cfg).parent, ignore_errors=True)  # an earlier attempt's output is never this run's
    fingerprint = prompt_fingerprint(get_settings().categoriser_model)
    if cache is None:  # answers for documents that did not change cost no model call
        cache = {**load_answers(cache_path(cfg), fingerprint), **(previous.categories if previous else {})}
    template_ref = str(fetch_details["template_ref"])
    processed = process_fetched(cfg, template_ref)
    docs = documents_build.load_documents(processed, require_all_sources=True)

    counts = dict(sorted(Counter(str(d.meta["source"]) for d in docs).items()))
    failures: list[dict[str, Any]] = []
    bad = unsafe_paths(d.meta["file_path"] for d in docs)
    if bad:
        failures.append({"check": "unsafe-file-path", "documents": len(bad)})
    missing = documents_build.check_common_fields(docs)
    if missing:
        failures.append({"check": "missing-fields", "documents": len(missing)})

    allowed = max(0, cfg.max_model_calls - int(budget.spent()["model_calls"]))

    def charged(prompt: str) -> str:
        # Charged before it is sent: a call that then fails (a network or API error) may still have been billed,
        # and whatever ends the stage, the budget already holds every call made (R8 carries it to a retry).
        budget.charge(model_calls=1, usd=USD_PER_CATEGORISER_CALL)
        return call(prompt)

    result = categorise_documents(
        [categoriser_input(d) for d in docs],
        call=charged,
        cache=cache,
        max_calls=allowed,  # stops before the call that would pass the limit (BudgetExceeded, ruling R1)
        on_answer=_answer_saver(cache_path(cfg), fingerprint),  # each answer is on disk before the next call
    )

    category_counts = dict(sorted(Counter(result.categories[d.meta["content_sha256"]] for d in docs).items()))
    rebaseline = category_rebaseline(previous)
    compared = previous.category_counts if previous is not None and not rebaseline else None
    general_paths = [d.meta["file_path"] for d in docs if result.categories[d.meta["content_sha256"]] == "general"]
    failures += category_failures(cfg, category_counts, compared, general_paths)

    run_counts = {**counts, "documents": len(docs), "model_calls": result.calls}
    details: dict[str, Any] = {
        "counts": counts,
        "category_counts": category_counts,
        "template_ref": template_ref,
        "recent_ids": [str(i) for i in fetch_details["recent_ids"]],
        "categorised_by_rules": result.by_rules,
        "categorised_by_model": result.by_model,
        "reasked_general": result.reasked,
        "stayed_general": result.stayed_general,
        "category_rebaseline": rebaseline,
    }
    if failures:
        # kept only to see what went wrong; the manifest is failed, so index refuses the build
        _write_documents(documents_path(cfg).with_name(FAILED_DOCUMENTS_NAME), docs, result.categories)
        return Manifest(
            stage=STAGE,
            run_id=cfg.run_id,
            status="failed",
            counts=run_counts,
            details={**details, "reason": "invalid-build", "failures": failures},
        )
    _write_documents(documents_path(cfg), docs, result.categories)
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="ok", counts=run_counts, details=details)


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: the baseline check-changes pinned; the model files what no rule places. This is the first
    stage that pays for anything, so it first tries the keys and files every later stage needs."""
    from corpus import preflight
    from corpus.categorise import model_call
    from corpus.previous import load_baseline
    from corpus.stages.check_changes import open_store

    previous = load_baseline(open_store(), ctx.cfg.work_dir, ctx.cfg.run_id)  # the version check-changes pinned
    if problems := preflight.problems(ctx.budget):
        print(f"stage={STAGE} preflight: {', '.join(problems)}", file=sys.stderr)
        details = {"reason": "preflight", "reasons": problems}
        return Manifest(stage=STAGE, run_id=ctx.cfg.run_id, status="failed", details=details)
    call = model_call(get_settings().categoriser_model)
    return run(ctx.cfg, previous, call=call, budget=ctx.budget)


register_stage(STAGE, stage)
