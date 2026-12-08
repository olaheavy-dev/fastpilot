"""Stage 2, ``fetch``: download the three public sources into ``<work_dir>/fetched/``.

* ``fastapi-docs/``: the English docs as raw HTML (``corpus.sources.docs_mirror``);
* ``fastapi-template/``: the template at its latest release tag, or ``main`` when it has no release;
* ``github/issues/<n>.json`` and ``github/discussions/<n>.json``: the selected threads of ``fastapi/fastapi``,
  each with the ``reason`` it was kept (``pinned``, ``all-time``, ``recent`` or ``fill``).

Which threads are kept is decided by ``corpus.selection``: only maintainer-answered ones, scored, with targets
for all-time and recent (see ``RefreshConfig``). Comments are fetched lazily, best candidate first, and at most
``3 x target`` candidates are examined. Every kept thread passes the app's ``InputGuard``; a thread that does
not is dropped and listed by id. Threads the golden set cites are always kept (``pinned``); one that no
cannot be kept is listed in ``details["pinned_problems"]``: ``{"id": "github_issue::<n>", "reason": ...}`` with
reason ``source removed``, ``dropped by input guard`` or ``missing required fields`` (ids and reasons only).

A docs page that fails (any answer but 200, 404 or 410, or a network error; outages after the mirror's retries)
fails the stage with reason ``docs-unavailable`` and ``counts["docs_pages_unavailable"]``: a failure is never
read as a removed page (validate allows a 15% drop in docs pages, so a partial mirror could otherwise be
published).

The manifest holds counts, ids and the number of GitHub calls: never a title, a body or a user name.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.augmentations.security import InputGuard
from corpus import selection
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.refresh import StageContext, register_stage
from corpus.sources import docs_mirror, template
from corpus.sources.github import Client, make_session

STAGE = "fetch"
DOCS_DIR, TEMPLATE_DIR, GITHUB_DIR = "fastapi-docs", "fastapi-template", "github"
ISSUE_SOURCE, DISCUSSION_SOURCE = "github_issue", "github_discussion"
EXAMINE_FACTOR = 3  # comments are fetched for at most this many candidates per target
ISSUE_POOL_PAGES = 15  # list pages (100 issues each) read for the all-time ranking
RECENT_POOL_PAGES = 20  # list pages read for the recent ranking (most of a year's updates are pull requests)
DISCUSSION_SCAN_PAGES = 80  # light pages (50 answered discussions each)
REASON_REMOVED, REASON_GUARD, REASON_FIELDS = "source removed", "dropped by input guard", "missing required fields"
_MB = 1024 * 1024


def fetched_dir(cfg: RefreshConfig) -> Path:
    return cfg.work_dir / "fetched"


def pinned_from_golden() -> dict[str, set[str]]:
    """The thread numbers the golden questions cite, by source (``github_issue`` / ``github_discussion``)."""
    from evaluations import golden

    pinned: dict[str, set[str]] = {ISSUE_SOURCE: set(), DISCUSSION_SOURCE: set()}
    for paths in golden.sources_by_question(golden.load()).values():
        for file_path in paths:
            source, _, source_id = file_path.partition("::")
            if source in pinned:
                pinned[source].add(source_id)
    return pinned


# --- reading a thread as text, for the injection scan ---


def _issue_text(issue: dict[str, Any], comments: list[dict[str, Any]]) -> str:
    parts = [issue.get("title") or "", issue.get("body") or ""]
    return "\n".join(parts + [c.get("body") or "" for c in comments])


def _discussion_text(d: dict[str, Any]) -> str:
    parts = [d.get("title") or "", d.get("body") or "", (d.get("answer") or {}).get("body") or ""]
    for comment in (d.get("comments") or {}).get("nodes", []):
        parts.append(comment.get("body") or "")
        parts += [r.get("body") or "" for r in (comment.get("replies") or {}).get("nodes", [])]
    return "\n".join(parts)


@dataclass
class Gathered:
    """The threads of one source: ``records`` by id, ids dropped by the guard, pinned threads left out with a reason."""

    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)
    problems: list[dict[str, str]] = field(default_factory=list)  # pinned threads left out: {"id", "reason"}
    recent: list[str] = field(default_factory=list)  # the recent selection: the best eligible of the window


class _Examiner:
    """Loads a candidate's details once, checks eligibility and the injection scan, and remembers the answer."""

    def __init__(
        self,
        source: str,
        load: Callable[[dict[str, Any]], Any],
        eligible: Callable[[dict[str, Any], Any], bool],
        text: Callable[[dict[str, Any], Any], str],
        guard: InputGuard,
    ):
        self.source, self._load, self._eligible, self._text, self._guard = source, load, eligible, text, guard
        self.details: dict[str, Any] = {}
        self.verdict: dict[str, bool] = {}
        self.dropped: list[str] = []

    def known(self, item: dict[str, Any]) -> bool:
        return selection.thread_id(item) in self.verdict

    def check(self, item: dict[str, Any]) -> bool:
        key = selection.thread_id(item)
        if key not in self.verdict:
            detail = self._load(item)
            self.details[key] = detail
            ok = self._eligible(item, detail)
            if ok and not self._guard.check(self._text(item, detail))[0]:
                self.dropped.append(f"{self.source}::{key}")
                ok = False
            self.verdict[key] = ok
        return self.verdict[key]

    def walk(
        self, ranked: list[dict[str, Any]], want: int, skip: set[str], cap: int
    ) -> list[dict[str, Any]]:
        """The first ``want`` eligible items of ``ranked`` not in ``skip``; loads at most ``cap`` new ones."""
        found: list[dict[str, Any]] = []
        loaded = 0
        for item in ranked:
            if len(found) >= want:
                break
            if selection.thread_id(item) in skip:
                continue
            if not self.known(item):
                if loaded >= cap:
                    break
                loaded += 1
            if self.check(item):
                found.append(item)
        return found


def _rank(items: list[dict[str, Any]], score: Callable[[dict[str, Any]], float]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda c: (-score(c), selection.thread_id(c)))


def _in_window(items: list[dict[str, Any]], now: datetime, days: int) -> list[dict[str, Any]]:
    cutoff = now - timedelta(days=days)
    return [i for i in items if (selection.thread_time(i) or cutoff) > cutoff]


def _choose(
    examiner: _Examiner,
    pool: list[dict[str, Any]],
    score: Callable[[dict[str, Any]], float],
    *,
    all_time: int,
    recent: int,
    now: datetime,
    window_days: int,
    recent_only: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """``(candidates for selection.select, recent ids)``, examining as few threads as the targets allow.

    The **recent selection** is the best ``recent`` eligible threads resolved inside the window, whether or not
    they are also among the all-time picks; check-changes compares it with the last corpus's ``recent_ids``.
    ``recent_only`` examines nothing else (what the probe needs). For the corpus, a recent pick that is also an
    all-time pick is replaced by the next eligible thread of the window; older threads fill only what is left.
    """
    ranked = _rank(pool, score)
    window = _in_window(ranked, now, window_days)
    top = [] if recent_only else examiner.walk(ranked, all_time, set(), EXAMINE_FACTOR * all_time)
    fresh = examiner.walk(window, recent, set(), EXAMINE_FACTOR * recent)
    recent_ids = [selection.thread_id(i) for i in fresh]
    if recent_only:
        return [], recent_ids
    top_ids = {selection.thread_id(t) for t in top}
    taken = top_ids | set(recent_ids)
    shortfall = recent - sum(1 for key in recent_ids if key not in top_ids)
    # Recent picks that are also all-time picks leave a gap: fill it with the next threads of the window first
    # (the spec's recent list is "not already in the all-time list"), and only then with older threads.
    more = examiner.walk(window, shortfall, taken, EXAMINE_FACTOR * shortfall) if shortfall > 0 else []
    taken |= {selection.thread_id(i) for i in more}
    shortfall -= len(more)
    spare = examiner.walk(ranked, shortfall, taken, EXAMINE_FACTOR * shortfall) if shortfall > 0 else []
    return top + fresh + more + spare, recent_ids


def _finish(
    examiner: _Examiner,
    candidates: list[dict[str, Any]],
    pinned_items: dict[str, dict[str, Any]],
    *,
    score: Callable[[dict[str, Any]], float],
    all_time: int,
    recent: int,
    now: datetime,
    window_days: int,
    problems: list[dict[str, str]],
    pinned: set[str],
    recent_ids: list[str],
) -> Gathered:
    by_id = {selection.thread_id(c): c for c in candidates} | pinned_items
    chosen = selection.select(
        list(by_id.values()),
        score=score,
        all_time=all_time,
        recent=recent,
        recent_days=window_days,
        now=now,
        pinned=pinned & set(pinned_items),
    )
    result = Gathered(dropped=list(examiner.dropped), problems=problems, recent=recent_ids)
    for item in chosen:
        key = selection.thread_id(item)
        result.records[key] = {"item": item, "detail": examiner.details.get(key), "reason": item["reason"]}
    return result


# --- issues ---


def _issue_pool(client: Client, now: datetime, window_days: int) -> list[dict[str, Any]]:
    pool: dict[str, dict[str, Any]] = {}
    for page in range(1, ISSUE_POOL_PAGES + 1):
        batch = client.closed_issues(page)
        pool.update({selection.thread_id(i): i for i in batch})
        if len(batch) < 100:
            break
    since = (now - timedelta(days=window_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for page in range(1, RECENT_POOL_PAGES + 1):
        batch = client.closed_issues(page, since=since)
        pool.update({selection.thread_id(i): i for i in batch})
        if len(batch) < 100:
            break
    return [i for i in pool.values() if selection.plausible_issue(i)]


def gather_issues(
    client: Client,
    cfg: RefreshConfig,
    now: datetime,
    pinned: set[str],
    guard: InputGuard,
    *,
    recent_only: bool = False,
) -> Gathered:
    examiner = _Examiner(
        ISSUE_SOURCE,
        load=lambda i: client.issue_comments(int(i["number"])),
        eligible=selection.eligible_issue,
        text=lambda i, comments: _issue_text(i, comments),
        guard=guard,
    )
    pool = _issue_pool(client, now, cfg.recent_window_days)
    candidates, recent_ids = _choose(
        examiner,
        pool,
        selection.score_issue,
        all_time=cfg.issues_all_time,
        recent=cfg.issues_recent,
        now=now,
        window_days=cfg.recent_window_days,
        recent_only=recent_only,
    )
    if recent_only:
        return Gathered(recent=recent_ids)
    pinned_items: dict[str, dict[str, Any]] = {}
    problems: list[dict[str, str]] = []
    for number in sorted(pinned, key=int):
        if number in examiner.details:
            issue = next((c for c in pool if selection.thread_id(c) == number), None)
        else:
            issue = client.issue(int(number))
            if issue is not None:
                examiner.details[number] = client.issue_comments(int(number))
        key = f"{ISSUE_SOURCE}::{number}"
        if issue is None or "pull_request" in issue:
            problems.append({"id": key, "reason": REASON_REMOVED})
        elif not guard.check(_issue_text(issue, examiner.details[number]))[0]:
            examiner.dropped.append(key)
            problems.append({"id": key, "reason": REASON_GUARD})
        elif selection.thread_problem({"issue": issue, "comments": examiner.details[number]}, "issues"):
            problems.append({"id": key, "reason": REASON_FIELDS})
        else:
            pinned_items[number] = issue
    return _finish(
        examiner,
        candidates,
        pinned_items,
        score=selection.score_issue,
        all_time=cfg.issues_all_time,
        recent=cfg.issues_recent,
        now=now,
        window_days=cfg.recent_window_days,
        problems=problems,
        pinned=pinned,
        recent_ids=recent_ids,
    )


# --- discussions ---


def _discussion_pool(client: Client) -> list[dict[str, Any]]:
    pool: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(DISCUSSION_SCAN_PAGES):
        nodes, cursor = client.answered_discussions(cursor)
        pool += [n for n in nodes if selection.eligible_discussion(n)]
        if cursor is None:
            break
    return pool


def gather_discussions(
    client: Client,
    cfg: RefreshConfig,
    now: datetime,
    pinned: set[str],
    guard: InputGuard,
    *,
    recent_only: bool = False,
) -> Gathered:
    """Discussions are always loaded in full and scanned, so check-changes and fetch apply one rule set."""

    def load(item: dict[str, Any]) -> Any:
        return client.discussion(int(item["number"]))

    def text(item: dict[str, Any], detail: Any) -> str:
        return _discussion_text(detail) if detail else ""

    def _discussion_ok(item: dict[str, Any], detail: Any) -> bool:
        return bool(detail) and selection.thread_problem(detail, "discussions") is None

    examiner = _Examiner(DISCUSSION_SOURCE, load, _discussion_ok, text, guard)
    pool = _discussion_pool(client)
    candidates, recent_ids = _choose(
        examiner,
        pool,
        selection.score_discussion,
        all_time=cfg.discussions_all_time,
        recent=cfg.discussions_recent,
        now=now,
        window_days=cfg.recent_window_days,
        recent_only=recent_only,
    )
    if recent_only:
        return Gathered(recent=recent_ids)
    pinned_items: dict[str, dict[str, Any]] = {}
    problems: list[dict[str, str]] = []
    for number in sorted(pinned, key=int):
        detail = examiner.details.get(number) or client.discussion(int(number))
        known = next((c for c in pool if selection.thread_id(c) == number), None)
        key = f"{DISCUSSION_SOURCE}::{number}"
        if detail is None:
            problems.append({"id": key, "reason": REASON_REMOVED})
        elif not guard.check(_discussion_text(detail))[0]:
            examiner.dropped.append(key)
            problems.append({"id": key, "reason": REASON_GUARD})
        elif selection.thread_problem(detail, "discussions"):
            problems.append({"id": key, "reason": REASON_FIELDS})
        else:
            examiner.details[number] = detail
            pinned_items[number] = known or detail
    return _finish(
        examiner,
        candidates,
        pinned_items,
        score=selection.score_discussion,
        all_time=cfg.discussions_all_time,
        recent=cfg.discussions_recent,
        now=now,
        window_days=cfg.recent_window_days,
        problems=problems,
        pinned=pinned,
        recent_ids=recent_ids,
    )


def recent_ids(client: Client, cfg: RefreshConfig, now: datetime | None = None) -> frozenset[str]:
    """The recent selection today: what check-changes compares with the last corpus's ``recent_ids``.

    It examines only the window's candidates (no all-time walk), with the same eligibility, body-length and
    injection rules as the fetch, so it costs a fraction of a fetch.
    """
    now = now or datetime.now(timezone.utc)
    guard = InputGuard()
    issues = gather_issues(client, cfg, now, set(), guard, recent_only=True)
    discussions = gather_discussions(client, cfg, now, set(), guard, recent_only=True)
    return frozenset(issues.recent + discussions.recent)


# --- the stage ---


def _write_threads(out: Path, issues: Gathered, discussions: Gathered) -> None:
    for folder, gathered in (("issues", issues), ("discussions", discussions)):
        target = out / GITHUB_DIR / folder
        target.mkdir(parents=True, exist_ok=True)
        for key, record in gathered.records.items():
            if folder == "issues":
                body = {"issue": record["item"], "comments": record["detail"], "reason": record["reason"]}
            else:
                body = {**(record["detail"] or record["item"]), "reason": record["reason"]}
            (target / f"{key}.json").write_text(json.dumps(body, indent=2), encoding="utf-8")


def _count(gathered: Gathered, reason: str) -> int:
    return sum(1 for r in gathered.records.values() if r["reason"] == reason)


def run(
    cfg: RefreshConfig,
    *,
    client: Client,
    docs_session: Any,
    pinned: dict[str, set[str]],
    now: datetime | None = None,
    delay: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
) -> Manifest:
    """Fetch every source into ``fetched_dir(cfg)``; the clients are passed in so tests use fakes."""
    now = now or datetime.now(timezone.utc)
    out = fetched_dir(cfg)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    try:
        docs = docs_mirror.mirror(
            docs_mirror.DOCS_BASE_URL,
            out / DOCS_DIR,
            session=docs_session,
            max_page_bytes=cfg.max_page_mb * _MB,
            max_total_bytes=cfg.max_site_mb * _MB,
            delay=delay,
            sleep=sleep,
        )
    except docs_mirror.DocsUnavailable as error:
        counts = {"docs_pages_unavailable": error.pages}
        details = {"reason": "docs-unavailable"}
        return Manifest(stage=STAGE, run_id=cfg.run_id, status="failed", counts=counts, details=details)

    ref = template.latest_ref(lambda url: client.get_response(url))
    archive = client.download(template.TARBALL_URL + template.tarball_ref(ref), cfg.max_site_mb * _MB)
    template_files = template.extract_tarball(archive, out / TEMPLATE_DIR)

    guard = InputGuard()
    issues = gather_issues(client, cfg, now, pinned.get(ISSUE_SOURCE, set()), guard)
    discussions = gather_discussions(client, cfg, now, pinned.get(DISCUSSION_SOURCE, set()), guard)
    _write_threads(out, issues, discussions)

    recent = issues.recent + discussions.recent
    counts = {
        "docs_pages": len(docs),
        "template_files": template_files,
        "issues": len(issues.records),
        "discussions": len(discussions.records),
    }
    for label, gathered in (("issues", issues), ("discussions", discussions)):
        for reason in selection.REASONS:
            counts[f"{label}_{reason.replace('-', '_')}"] = _count(gathered, reason)
    details = {
        "github_calls": client.calls,
        "template_ref": ref,
        "pinned_problems": sorted(issues.problems + discussions.problems, key=lambda p: p["id"]),
        "dropped_injection": sorted(set(issues.dropped + discussions.dropped)),
        "recent_ids": sorted(set(recent), key=int),
    }
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts, details=details)


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: a real session from ``GITHUB_TOKEN`` and the golden set's pinned threads."""
    from corpus.sources.github import load_github_token

    client = Client(make_session(load_github_token()))
    return run(ctx.cfg, client=client, docs_session=docs_mirror.make_session(), pinned=pinned_from_golden())


register_stage(STAGE, stage)
