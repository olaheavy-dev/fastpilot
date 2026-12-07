"""Stage 5, ``index``: embed the built documents into the collection and take a snapshot of it.

The documents come from ``<work_dir>/processed/`` (what ``build`` wrote, categories from its
``documents.jsonl``). The indexing settings come from ``app.config.Settings`` and ``app.components.vector_names``
(one source), and the manifest records the settings fingerprint in ``details["index_settings"]``.

Checks, in this order; each failure ends the run with the check named and the numbers:

* the embedding estimate must fit what is left of ``max_embed_tokens`` (checked before any Voyage call);
* the point count Qdrant reports (``counts["chunks"]``, not what the writer says it wrote) must be at most
  ``max_chunks`` and within ``chunk_tolerance`` of the previous corpus. When the previous index settings differ
  only in provenance (``chunker_version``, ``qdrant_version`` or ``fastembed_version``: the settings-migration
  path), the previous count is not a baseline, so that one run skips the tolerance and keeps the ``max_chunks``
  cap;
* the snapshot must be at most ``max_snapshot_mb``. The download stops at the cap, so a runaway never fills the disk.

The Voyage tokens spent are charged to the run's ``Budget``. The manifest holds counts and settings only.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from app.components.vector_names import UNKNOWN, index_settings, provenance_only_difference
from app.config import get_settings
from corpus import manifest as manifests
from corpus.budget import Budget, BudgetExceeded
from corpus.build import load_documents
from corpus.config import RefreshConfig
from corpus.index import build_index
from corpus.manifest import Manifest
from corpus.previous import PreviousCorpus
from corpus.refresh import StageContext, register_stage
from corpus.stages.build import documents_path, processed_dir
from corpus.store import file_digest

STAGE = "index"
TARGET_URL_VARIABLE = "CORPUS_QDRANT_URL"  # the index stage's own target: there is no fallback to Settings.qdrant_url
TARGET_KEY_VARIABLE = "CORPUS_QDRANT_API_KEY"
ALLOW_REMOTE_VARIABLE = "CORPUS_ALLOW_REMOTE_QDRANT"  # set to 1 to index into a Qdrant that is not local
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
REASON_TARGET = "unsafe qdrant target"
REASON_KEY = "qdrant-key-missing"
_MB = 1024 * 1024
CHARS_PER_TOKEN = 4  # a low estimate of Voyage tokens per character, used only to refuse an obvious overspend
SNAPSHOT_TIMEOUT_SECONDS = 600


class SnapshotTooLarge(RuntimeError):
    """The snapshot passed ``max_snapshot_mb`` while downloading."""


class QdrantHttp:
    """The few REST calls the stage makes: the server version, and a collection snapshot downloaded to a file."""

    def __init__(self, url: str, api_key: str, session: Any = None):
        self.url = url.rstrip("/")
        self.headers = {"api-key": api_key} if api_key else {}
        self.session = session or requests.Session()

    def version(self) -> str:
        response = self.session.get(f"{self.url}/", headers=self.headers, timeout=30)
        response.raise_for_status()
        return str(response.json().get("version") or UNKNOWN)

    def snapshot(self, collection: str, dest: Path, max_bytes: int) -> int:
        """Create a snapshot, download it to ``dest`` (at most ``max_bytes``), delete it on the server; its size."""
        base = f"{self.url}/collections/{collection}/snapshots"
        created = self.session.post(
            base, params={"wait": "true"}, headers=self.headers, timeout=SNAPSHOT_TIMEOUT_SECONDS
        )
        created.raise_for_status()
        name = created.json()["result"]["name"]
        size = 0
        try:
            with self.session.get(
                f"{base}/{name}", headers=self.headers, stream=True, timeout=SNAPSHOT_TIMEOUT_SECONDS
            ) as response:
                response.raise_for_status()
                with dest.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=_MB):
                        size += len(chunk)
                        if size > max_bytes:
                            raise SnapshotTooLarge
                        handle.write(chunk)
        finally:
            self.session.delete(f"{base}/{name}", headers=self.headers, timeout=60)  # keep Qdrant's disk clear
        return size

    def restore(self, collection: str, snapshot: Path) -> None:
        """Restore a snapshot file as ``collection`` (created if absent); the snapshot wins (``priority=snapshot``)."""
        with snapshot.open("rb") as handle:
            response = self.session.post(
                f"{self.url}/collections/{collection}/snapshots/upload",
                params={"priority": "snapshot", "wait": "true"},
                headers=self.headers,
                files={"snapshot": (snapshot.name, handle)},
                timeout=SNAPSHOT_TIMEOUT_SECONDS,
            )
        response.raise_for_status()

    def delete_collection(self, collection: str) -> None:
        response = self.session.delete(f"{self.url}/collections/{collection}", headers=self.headers, timeout=60)
        response.raise_for_status()


def index_dir(cfg: RefreshConfig) -> Path:
    return cfg.work_dir / "index"


def snapshot_name(collection: str) -> str:
    return f"{collection}.snapshot"


def settings_migration(previous: PreviousCorpus | None, current: dict[str, Any]) -> bool:
    """True when the previous settings differ from ``current`` in provenance only (founder, 6 Dec 2026: "Split the
    list"): the query-compatibility fields match and a chunker, Qdrant or FastEmbed version differs."""
    return previous is not None and provenance_only_difference(previous.index_settings, current)


def target_problem(url: str, *, allow_remote: bool = False) -> str | None:
    """Why ``url`` may not be replaced by the refresh, or ``None``. The host is never echoed (it may hold a key).

    The stage drops and rebuilds the collection it is pointed at, so by default only a local Qdrant is allowed:
    ``localhost``, ``127.0.0.1``, ``::1`` or a plain Docker service name (no dot).
    """
    if not url:
        return f"no target: set {TARGET_URL_VARIABLE}"
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "unreadable target"
    if not host:
        return "unreadable target"
    if allow_remote or host in LOCAL_HOSTS or ("." not in host and ":" not in host):
        return None
    return f"remote host refused: set {ALLOW_REMOTE_VARIABLE}=1 to allow it"


def key_problem(api_key: str) -> str | None:
    """Why the target cannot be evaluated, or ``None``: the backend refuses to start its RAG pipeline without a
    Qdrant key (``/query`` gives 503), so a keyless target fails here, before any Voyage tokens are spent."""
    return None if api_key else f"no key: set {TARGET_KEY_VARIABLE} (the backend needs one to query Qdrant)"


def _load_documents(cfg: RefreshConfig) -> list:
    """The processed documents with the category ``build`` gave each, keyed by ``file_path``."""
    categories: dict[str, str] = {}
    for line in documents_path(cfg).read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            categories[record["file_path"]] = record["category"]
    docs = load_documents(processed_dir(cfg), require_all_sources=True)
    for doc in docs:
        doc.meta["category"] = categories[doc.meta["file_path"]]
    return docs


def _failed(cfg: RefreshConfig, counts: dict[str, int], **details: Any) -> Manifest:
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="failed", counts=counts, details=details)


def run(
    cfg: RefreshConfig,
    previous: PreviousCorpus | None,
    *,
    qdrant_url: str,
    api_key: str,
    budget: Budget,
    qdrant: Any = None,
    build: Callable[..., int] = build_index,
    allow_remote: bool = False,
) -> Manifest:
    """Index, check and snapshot. ``qdrant`` and ``build`` are injected so tests use fakes."""
    problem = target_problem(qdrant_url, allow_remote=allow_remote)
    if problem:
        return _failed(cfg, {}, reason=REASON_TARGET, problem=problem)
    problem = key_problem(api_key)
    if problem:
        return _failed(cfg, {}, reason=REASON_KEY, problem=problem)
    built = manifests.read("build", cfg.work_dir)
    if built is None or built.run_id != cfg.run_id or built.status != "ok":
        raise RuntimeError("index needs the ok build manifest of this run")
    settings = get_settings()
    qdrant = qdrant or QdrantHttp(qdrant_url, api_key)
    fingerprint = index_settings(settings, qdrant.version())
    docs = _load_documents(cfg)
    counts = {"documents": len(docs)}

    estimate = sum(len(d.content or "") for d in docs) // CHARS_PER_TOKEN
    left = cfg.max_embed_tokens - int(budget.spent()["embed_tokens"])
    if estimate > left:
        raise BudgetExceeded(f"embedding about {estimate} tokens would pass max_embed_tokens")

    usage: dict[str, int] = {}
    try:
        points = build(docs, qdrant_url=qdrant_url, api_key=api_key, collection=settings.qdrant_collection, usage=usage)
    finally:
        budget.charge(embed_tokens=usage.get("embed_tokens", 0))
    counts |= {"chunks": points, "embed_tokens": usage.get("embed_tokens", 0)}
    details: dict[str, Any] = {"index_settings": fingerprint}

    failures: list[dict[str, Any]] = []
    if points > cfg.max_chunks:
        failures.append({"check": "max-chunks", "chunks": points, "max": cfg.max_chunks})
    migration = settings_migration(previous, fingerprint)
    details["settings_migration"] = migration
    if previous is not None and not migration:
        expected = previous.version.chunks
        low, high = expected * (1 - cfg.chunk_tolerance), expected * (1 + cfg.chunk_tolerance)
        if not low - 1e-9 <= points <= high + 1e-9:
            failure = {"check": "chunk-count", "chunks": points, "previous": expected, "tolerance": cfg.chunk_tolerance}
            failures.append(failure)
    if failures:
        return _failed(cfg, counts, **details, reason="invalid-index", failures=failures)

    out = index_dir(cfg)
    out.mkdir(parents=True, exist_ok=True)
    snapshot = out / snapshot_name(settings.qdrant_collection)
    cap = cfg.max_snapshot_mb * _MB
    try:
        size = qdrant.snapshot(settings.qdrant_collection, snapshot, cap)
    except SnapshotTooLarge:
        snapshot.unlink(missing_ok=True)
        failure = {"check": "snapshot-size", "max_mb": cfg.max_snapshot_mb}
        return _failed(cfg, counts, **details, reason="invalid-index", failures=[failure])
    digest = file_digest(snapshot)[1] if size else hashlib.sha256(b"").hexdigest()  # read in chunks, never whole
    (out / f"{snapshot.name}.sha256").write_text(f"{digest}  {snapshot.name}\n", encoding="utf-8")
    counts["snapshot_bytes"] = size
    details |= {"snapshot": snapshot.name, "snapshot_sha256": digest}
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts, details=details)


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: the target is ``CORPUS_QDRANT_URL`` only (never ``Settings.qdrant_url``)."""
    from corpus.previous import load_baseline
    from corpus.stages.check_changes import open_store

    previous = load_baseline(open_store(), ctx.cfg.work_dir, ctx.cfg.run_id)  # the version check-changes pinned
    return run(
        ctx.cfg,
        previous,
        qdrant_url=os.environ.get(TARGET_URL_VARIABLE, ""),
        api_key=os.environ.get(TARGET_KEY_VARIABLE, ""),
        budget=ctx.budget,
        allow_remote=os.environ.get(ALLOW_REMOTE_VARIABLE) == "1",
    )


register_stage(STAGE, stage)
