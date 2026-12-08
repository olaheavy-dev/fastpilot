"""The unified document stream: harmonised metadata across the three processed sources.

``load_documents`` reads a processed folder::

    <processed_dir>/fastapi-docs/       one ``.md`` per page, ``source_html`` + ``title`` frontmatter
    <processed_dir>/fastapi-template/   ``manifest.jsonl``, the kept files, ``_repo_overview.md``
    <processed_dir>/github/             ``manifest.jsonl`` and one ``.md`` per thread

and returns Haystack ``Document`` objects. Every document carries ``source``, ``priority``,
``title``, ``source_id``, ``file_path`` (always with ``/``) and ``content_sha256`` plus source-specific
fields; chunk-level fields belong to the chunker.

  official_docs      url, page, source_html        priority 1.0
  template_repo      file, file_type, language,    priority 0.85
                     repo_url, repo_commit
  github_issue       issue_number, labels, state,  priority 0.6
                     url
  github_discussion  discussion_number, answered,  priority 0.6
                     category, url
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

from haystack import Document

from corpus.sources.docs_mirror import DOCS_BASE_URL

# Retrieval-weighting support baked in now; the weighting logic itself is downstream.
PRIORITY = {
    "official_docs": 1.0,
    "template_repo": 0.85,
    "github_issue": 0.6,
    "github_discussion": 0.6,
}
COMMON_FIELDS = ("source", "priority", "title", "source_id")

TEMPLATE_REPO_URL = "https://github.com/fastapi/full-stack-fastapi-template"


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split the simple ``key: value`` YAML frontmatter written by the docs converter from the body."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    meta: dict[str, str] = {}
    for line in text[3:end].strip().splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    return meta, text[end + 4 :].lstrip("\n")


def _docs_url(source_html: str) -> str:
    """Derive the public FastAPI docs URL from a ``source_html`` path."""
    rel = source_html.replace("\\", "/").strip("/")
    if rel.endswith(".html"):
        rel = rel[:-5]
    if rel == "index" or rel.endswith("/index"):
        rel = rel[: -len("index")]
    rel = rel.rstrip("/")
    return DOCS_BASE_URL + (rel + "/" if rel else "")


def _document(content: str, meta: dict) -> Document:
    """A document with its ``file_path`` and ``content_sha256`` set.

    ``file_path`` is the key the category map and the sources panel use: the template file's own
    path, otherwise ``<source>::<source_id>``. It always uses ``/``.
    """
    if meta["source"] == "template_repo" and meta.get("file"):
        file_path = meta["file"]
    else:
        file_path = f"{meta['source']}::{meta['source_id']}"
    meta["file_path"] = file_path.replace("\\", "/")
    meta["content_sha256"] = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return Document(content=content, meta=meta)


def _load_official_docs(docs_dir: Path) -> Iterator[Document]:
    """The processed FastAPI documentation."""
    if not docs_dir.exists():
        return
    for md_path in sorted(docs_dir.rglob("*.md")):
        frontmatter, body = parse_frontmatter(md_path.read_text(encoding="utf-8"))
        rel = md_path.relative_to(docs_dir).as_posix()
        source_html = (frontmatter.get("source_html") or "").replace("\\", "/")
        yield _document(
            body,
            {
                "source": "official_docs",
                "priority": PRIORITY["official_docs"],
                "title": frontmatter.get("title") or rel,
                "source_id": rel,
                "url": _docs_url(source_html) if source_html else "",
                "page": rel[:-3] if rel.endswith(".md") else rel,
                "source_html": source_html,
            },
        )


def _load_template_repo(template_dir: Path) -> Iterator[Document]:
    """Full Stack FastAPI Template files plus the one-shot overview."""
    manifest_path = template_dir / "manifest.jsonl"
    repo_commit = ""
    if manifest_path.exists():
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            repo_commit = record.get("repo_commit", repo_commit)
            file_path = template_dir / record["path"]
            if not file_path.exists():
                continue
            yield _document(
                file_path.read_text(encoding="utf-8"),
                {
                    "source": "template_repo",
                    "priority": PRIORITY["template_repo"],
                    "title": record["path"],
                    "source_id": record["path"],
                    "file": record["path"],
                    "file_type": record.get("file_type", ""),
                    "language": record.get("language", ""),
                    "repo_url": TEMPLATE_REPO_URL,
                    "repo_commit": repo_commit,
                },
            )

    overview = template_dir / "_repo_overview.md"
    if overview.exists():
        yield _document(
            overview.read_text(encoding="utf-8"),
            {
                "source": "template_repo",
                "priority": PRIORITY["template_repo"],
                "title": "Full Stack FastAPI Template — Repository Overview",
                "source_id": "_repo_overview.md",
                "file": "_repo_overview.md",
                "file_type": ".md",
                "language": "markdown",
                "repo_url": TEMPLATE_REPO_URL,
                "repo_commit": repo_commit,
            },
        )


def _load_github(github_dir: Path) -> Iterator[Document]:
    """Cleaned per-thread GitHub issue and discussion documents."""
    manifest_path = github_dir / "manifest.jsonl"
    if not manifest_path.exists():
        return
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        md_path = github_dir / record["path"]
        if not md_path.exists():
            continue
        source = record["source"]
        number = record["number"]
        meta = {
            "source": source,
            "priority": PRIORITY[source],
            "title": record.get("title") or f"#{number}",
            "source_id": number,
            "url": record.get("url", ""),
        }
        if source == "github_issue":
            meta["issue_number"] = number
            meta["labels"] = record.get("labels", [])
            meta["state"] = record.get("state", "")
        else:  # github_discussion
            meta["discussion_number"] = number
            meta["answered"] = record.get("answered", False)
            meta["category"] = record.get("category", "")
        yield _document(md_path.read_text(encoding="utf-8"), meta)


SUBFOLDERS = ("fastapi-docs", "fastapi-template", "github")


def load_documents(processed_dir: Path, *, require_all_sources: bool = False) -> list[Document]:
    """All documents under ``processed_dir``: docs, then template files, then GitHub threads.

    By default a missing subfolder gives no documents for that source. With
    ``require_all_sources=True`` (for anything that replaces a collection or writes hashes), a missing
    subfolder raises ``FileNotFoundError`` and a folder with no documents raises ``ValueError``, so a
    mistyped path can never produce an empty corpus.
    """
    if require_all_sources:
        missing = [name for name in SUBFOLDERS if not (processed_dir / name).is_dir()]
        if missing:
            raise FileNotFoundError(
                f"{processed_dir} is not a processed corpus folder: missing {', '.join(f'{n}/' for n in missing)} "
                f"(it needs {', '.join(f'{n}/' for n in SUBFOLDERS)})"
            )
    documents = [
        *_load_official_docs(processed_dir / "fastapi-docs"),
        *_load_template_repo(processed_dir / "fastapi-template"),
        *_load_github(processed_dir / "github"),
    ]
    if require_all_sources and not documents:
        raise ValueError(f"{processed_dir} holds no documents")
    return documents


def check_common_fields(documents: list[Document]) -> list[tuple]:
    """Return (source_id, field) pairs for any document missing a common field."""
    missing = []
    for doc in documents:
        for field in COMMON_FIELDS:
            if doc.meta.get(field) in (None, ""):
                missing.append((doc.meta.get("source_id"), field))
    return missing


def write_documents_jsonl(documents: list[Document], path: Path) -> None:
    """Cache the documents as one JSON line each (``id``, ``content``, ``meta``)."""
    with path.open("w", encoding="utf-8") as fh:
        for doc in documents:
            fh.write(json.dumps({"id": doc.id, "content": doc.content, "meta": doc.meta}) + "\n")
