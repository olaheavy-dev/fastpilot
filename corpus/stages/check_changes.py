"""Stage 1, ``check-changes``: decide whether this month's refresh has anything to build.

The month builds when any one trigger fires (thresholds are ``RefreshConfig`` fields):

* ``min_docs_changed`` (5) docs pages added, removed or changed, compared by the hash of the **converted
  Markdown** (the same ``content_sha256`` the build writes), never of the HTML, so a new asset hash or build
  date in a page's markup is not a change;
* a new template release;
* ``min_threads_entered`` (20) thread ids in today's would-be recent selection that were not in the last one;
* ``max_days_since_last`` (90) days since the last corpus.

A probe that errors fails the run (``probe-error``); it never reads as ``no-change``. A docs page that fails
(any answer but 200, 404 or 410, or a network error; outages after the mirror's retries) is such an error,
never a removed page; the manifest then counts those pages in ``counts["docs_pages_unavailable"]``. ``--force``
and a missing previous corpus build without asking the probes. The manifest holds counts, trigger names, an
error type and the pinned baseline (tag, seq, snapshot hash): no page paths, thread ids or text.

``run`` is pure over a ``ChangeProbe`` (tests pass ``FixtureProbe``); ``stage`` is the thin adapter the runner
calls: it opens the store read-only, loads the latest published version and builds the ``LiveProbe``.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from corpus.build import parse_frontmatter
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import BASELINE_KEY, PreviousCorpus, baseline_ref, load
from corpus.refresh import StageContext, register_stage
from corpus.schema import latest_published
from corpus.sources import docs_mirror, template
from corpus.sources.docs_html import collect_html_files, process_html_file
from corpus.sources.docs_mirror import DOCS_BASE_URL
from corpus.sources.github import Client, make_session
from corpus.stages import fetch
from corpus.store import CorpusStore, FakeStore

STAGE = "check-changes"
DOCS_PREFIX = "official_docs::"
__all__ = ["DOCS_BASE_URL", "ChangeProbe", "FixtureProbe", "LiveProbe", "markdown_hashes", "run", "stage"]
_TIMEOUT_SECONDS = 30
_MB = 1024 * 1024


class ChangeProbe(Protocol):
    """What the world looks like today. Each call may raise; ``run`` turns that into a failed stage."""

    def docs_markdown_hashes(self) -> dict[str, str]:
        """``file_path`` (``official_docs::<page>.md``) to the SHA-256 of the page's converted Markdown."""
        ...

    def template_latest(self) -> str:
        """The template's latest release (its tag)."""
        ...

    def recent_selection(self) -> frozenset[str]:
        """The thread ids the recent list would select today."""
        ...


@dataclass
class FixtureProbe:
    """A probe with fixed answers, or fixed errors, for tests."""

    docs: dict[str, str] = field(default_factory=dict)
    template: str = ""
    recent: frozenset[str] = frozenset()
    docs_error: Exception | None = None
    template_error: Exception | None = None
    recent_error: Exception | None = None

    def docs_markdown_hashes(self) -> dict[str, str]:
        if self.docs_error:
            raise self.docs_error
        return self.docs

    def template_latest(self) -> str:
        if self.template_error:
            raise self.template_error
        return self.template

    def recent_selection(self) -> frozenset[str]:
        if self.recent_error:
            raise self.recent_error
        return self.recent


def markdown_hashes(raw_dir: Path) -> dict[str, str]:
    """Convert every docs page under ``raw_dir`` and hash the Markdown body, as the build does.

    The hash covers the converted body only (frontmatter holds the title and the HTML path), so markup
    noise outside the page's content (asset hashes, generator version, build date) cannot change it.
    """
    hashes: dict[str, str] = {}
    for html_file in collect_html_files(raw_dir):
        converted, _reason = process_html_file(html_file, raw_dir)
        if converted is None:
            continue  # a page the converter skips is not a docs page of the corpus either
        _meta, body = parse_frontmatter(converted)
        key = DOCS_PREFIX + html_file.relative_to(raw_dir).with_suffix(".md").as_posix()
        hashes[key] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return hashes


class LiveProbe:
    """The network side, kept thin: the docs site, GitHub's release API and the recent thread selection.

    The docs pages are listed and downloaded by the fetch stage's own mirror (``corpus.sources.docs_mirror``),
    into a temporary folder: the same host-only crawl, path normalisation, hand-followed redirects and page and
    site caps, so check-changes and fetch can never disagree on the page set or on the safety rules.
    """

    def __init__(
        self,
        cfg: RefreshConfig,
        *,
        session: Any = None,
        token: str | None = None,
        github: Client | None = None,
        now: datetime | None = None,
        delay: float = 0.1,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cfg = cfg
        self.github = github
        self.now = now  # the recent window ends here (default: the real time)
        self.session = session if session is not None else docs_mirror.make_session()
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        self.delay, self.sleep = delay, sleep

    def docs_markdown_hashes(self) -> dict[str, str]:
        with tempfile.TemporaryDirectory(prefix="check-changes-") as scratch:
            raw = Path(scratch)
            docs_mirror.mirror(
                DOCS_BASE_URL,
                raw,
                session=self.session,
                max_page_bytes=self.cfg.max_page_mb * _MB,
                max_total_bytes=self.cfg.max_site_mb * _MB,
                delay=self.delay,
                sleep=self.sleep,
            )
            return markdown_hashes(raw)

    def template_latest(self) -> str:
        """The template's latest release tag, or ``main:<tree sha>`` when it has no release."""
        headers = {"Accept": "application/vnd.github+json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return template.latest_ref(lambda url: self.session.get(url, timeout=_TIMEOUT_SECONDS, headers=headers))

    def recent_selection(self) -> frozenset[str]:
        """The thread ids ``corpus.selection`` would pick as recent today (the same rules the fetch uses)."""
        if self.github is None:
            self.github = Client(make_session(self.token))
        return fetch.recent_ids(self.github, self.cfg, self.now)


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _built(cfg: RefreshConfig, triggers: list[str], counts: dict[str, int] | None = None, **details: Any) -> Manifest:
    return Manifest(
        stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts or {}, details={"triggers": triggers, **details}
    )


def _failed(cfg: RefreshConfig, probe: str, error: Exception) -> Manifest:
    # Only the type: the message may quote a page or a thread.
    details = {"reason": "probe-error", "probe": probe, "error_type": type(error).__name__}
    counts = {"docs_pages_unavailable": error.pages} if isinstance(error, docs_mirror.DocsUnavailable) else {}
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="failed", counts=counts, details=details)


def run(
    cfg: RefreshConfig,
    previous: PreviousCorpus | None,
    probe: ChangeProbe,
    *,
    force: bool = False,
    today: date | None = None,
) -> Manifest:
    """``ok`` when a trigger fired (``details["triggers"]`` names them), ``no-change`` when none did.

    Every manifest pins the run's baseline (``details["baseline"]``: ``previous``'s tag, seq and snapshot hash, or
    ``None``); every later stage loads exactly that version (``corpus.previous.load_baseline``).
    """
    found = _decide(cfg, previous, probe, force=force, today=today)
    return replace(found, details={**found.details, BASELINE_KEY: baseline_ref(previous.version if previous else None)})


def _decide(
    cfg: RefreshConfig, previous: PreviousCorpus | None, probe: ChangeProbe, *, force: bool, today: date | None
) -> Manifest:
    if force:
        return _built(cfg, ["forced"])
    if previous is None:
        return _built(cfg, ["no-previous-corpus"])

    results: dict[str, Any] = {}
    for name, call in (
        ("docs", probe.docs_markdown_hashes),
        ("template", probe.template_latest),
        ("recent", probe.recent_selection),
    ):
        try:
            results[name] = call()
        except Exception as error:  # noqa: BLE001 (any probe failure fails the run, never reads as no-change)
            return _failed(cfg, name, error)

    old = {k: v for k, v in previous.doc_hashes.items() if k.startswith(DOCS_PREFIX)}
    new: dict[str, str] = results["docs"]
    added, removed = len(new.keys() - old.keys()), len(old.keys() - new.keys())
    changed = sum(1 for key in new.keys() & old.keys() if new[key] != old[key])
    entered = len(results["recent"] - previous.recent_ids)
    days = ((today or _today()) - date.fromisoformat(previous.version.date)).days

    triggers = []
    if added + removed + changed >= cfg.min_docs_changed:
        triggers.append("docs")
    if results["template"] != previous.template_ref:
        triggers.append("template")
    if entered >= cfg.min_threads_entered:
        triggers.append("threads")
    if days >= cfg.max_days_since_last:
        triggers.append("age")

    counts = {"docs_added": added, "docs_removed": removed, "docs_changed": changed, "threads_entered": entered}
    details = {"template_changed": "template" in triggers, "days_since_last": days}
    if not triggers:
        return Manifest(stage=STAGE, run_id=cfg.run_id, status="no-change", counts=counts, details=details)
    return _built(cfg, triggers, counts, **details)


def open_store() -> CorpusStore:
    """The bucket, with the read-only keys the workflow gives this step."""
    names = ("R2_ENDPOINT", "R2_READ_ACCESS_KEY_ID", "R2_READ_SECRET_ACCESS_KEY")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f"missing environment: {', '.join(missing)}")
    endpoint, key_id, secret = (os.environ[name] for name in names)
    return CorpusStore(endpoint, key_id, secret)


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: the latest published version (``None`` if there is none) and the live probe."""
    store: CorpusStore | FakeStore = open_store()
    version = latest_published(store.read_index()[0])
    previous = load(store, version) if version is not None else None
    return run(ctx.cfg, previous, LiveProbe(ctx.cfg), force=ctx.force)


register_stage(STAGE, stage)
