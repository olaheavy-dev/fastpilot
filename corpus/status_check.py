"""The daily look at the live server's corpus status: ``python -m corpus.status_check`` (``corpus-status.yml``).

The server's index updater writes a small public file after every run (infra, ``wiki/fastpilot-production.md``, "The
index updater"). This reads that file from the live site, compares it with the bucket's ``index.json`` and keeps one
GitHub issue: opened or updated on a problem, closed when all is well. The issue is the alarm, so a problem ends the
command with 0; only a check that could not be made (bucket or GitHub) ends with 1, and GitHub then sends its email.

It also looks whether the monthly "Corpus refresh" started, in a second issue: GitHub can drop a scheduled run, and then
nothing fails (#157).

The file comes from the internet, so it is read strictly: anything outside its four fields counts as unreachable.
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from corpus.issues import GitHubIssues, missing_refresh_body, status_body, status_title
from corpus.schema import TAG_RE, Index, latest_published
from corpus.stages.check_changes import open_store
from corpus.store import INDEX_KEY

STATUS_URL = "https://fastpilot.olaheavy.dev/app/static/corpus/status.json"
ISSUE = ("status", "live")
# The server checks once a day. Two days lets one night fail without an alarm.
LAG_AFTER = timedelta(hours=48)
# The same two days, and room for the server's random start (up to 30 minutes).
STALE_AFTER = timedelta(hours=50)
# systemd gives a run at most an hour; an older "installing" was cut off and the index may be half replaced.
INSTALL_LIMIT = timedelta(minutes=90)
CLOCK_SLACK = timedelta(hours=1)
# The monthly refresh: its workflow and its cron line, "17 4 2 * *" (tests/test_workflows.py keeps them equal).
REFRESH_WORKFLOW = "corpus-refresh.yml"
REFRESH_DAY, REFRESH_HOUR, REFRESH_MINUTE = 2, 4, 17
REFRESH_ISSUE = ("missing-refresh", "monthly")
# GitHub may start a scheduled run late; a day is more than any delay worth waiting for.
REFRESH_GRACE = timedelta(hours=24)
RETRY_SECONDS = 60
_TIMEOUT = 20
_MAX_BYTES = 10_000
_RESULT_RE = re.compile(r"^(ok|skipped|blocked|failed): [a-z -]{1,60}\Z|^installing\Z")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _time(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _parse(body: bytes) -> dict[str, Any]:
    """The status file, or ``ValueError`` when it is not exactly what the updater writes."""
    status = json.loads(body)
    if not isinstance(status, dict) or set(status) != {"tag", "points", "result", "checked_at"}:
        raise ValueError("fields")
    tag, points, result, checked_at = (status[k] for k in ("tag", "points", "result", "checked_at"))
    if tag is not None and not (isinstance(tag, str) and TAG_RE.match(tag)):
        raise ValueError("tag")
    if not isinstance(points, int) or isinstance(points, bool) or points < 0:
        raise ValueError("points")
    if not isinstance(result, str) or not _RESULT_RE.match(result):
        raise ValueError("result")
    if not isinstance(checked_at, str):
        raise ValueError("checked_at")
    _time(checked_at)
    return status


def read_status(*, session: Any = None, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any] | None:
    """The live site's status file; ``None`` when two tries a minute apart both fail."""
    session = session or requests.Session()
    for attempt in range(2):
        if attempt:
            sleep(RETRY_SECONDS)
        try:
            with session.get(
                STATUS_URL,
                headers={"Cache-Control": "no-cache"},
                timeout=_TIMEOUT,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code != 200:
                    continue
                body = b""
                for chunk in response.iter_content(4096):  # one answer can arrive in several pieces
                    body += chunk
                    if len(body) > _MAX_BYTES:
                        break
            if len(body) <= _MAX_BYTES:
                return _parse(body)
        except (requests.RequestException, ValueError, RecursionError):
            continue
    return None


def judge(live: dict[str, Any] | None, idx: Index, index_changed: datetime, now: datetime) -> str:
    """One word for the state of the server, the most serious first."""
    if live is None or _time(live["checked_at"]) > now + CLOCK_SLACK:
        return "unreachable"
    age, result = now - _time(live["checked_at"]), live["result"]
    for problem in ("failed", "blocked"):
        if result.startswith(f"{problem}:"):
            return problem
    if age > STALE_AFTER:
        return "stale"
    if result == "installing":
        return "cut-off" if age > INSTALL_LIMIT else "waiting"
    # Only an "ok:" result may count as well. The file holds one run, so a skip is reported on the first night; after
    # some skips its points are 0 because nobody counted them, so they are not compared.
    if not result.startswith("ok:"):
        return "skipped"
    newest = latest_published(idx)
    if newest is None:
        return "ok"
    if live["tag"] == newest.tag:
        return "ok" if live["points"] == newest.chunks else "wrong-count"
    # index.json changes on a publish and on a rollback, so its age is how long the server has had to follow.
    return "lagging" if now - index_changed > LAG_AFTER else "waiting"


def run(*, live: dict[str, Any] | None, idx: Index, index_changed: datetime, now: datetime, gh: GitHubIssues) -> str:
    """Judge, then keep the one issue: ``ok`` closes it, ``waiting`` leaves it alone, the rest open or update it."""
    state = judge(live, idx, index_changed, now)
    if state == "ok":
        gh.close(*ISSUE)
    elif state != "waiting":
        gh.upsert(*ISSUE, status_title(state), status_body(state, live=live, newest=latest_published(idx)))
    return state


def last_due(now: datetime) -> datetime:
    """When the monthly refresh was last due, leaving out one still inside its day of grace."""
    latest = now - REFRESH_GRACE
    due = latest.replace(day=REFRESH_DAY, hour=REFRESH_HOUR, minute=REFRESH_MINUTE, second=0, microsecond=0)
    if due > latest:  # not due yet this month: the month before
        due = (due.replace(day=1) - timedelta(days=1)).replace(day=REFRESH_DAY)
    return due


def check_refresh(*, now: datetime, gh: GitHubIssues) -> str:
    """Whether a refresh started since it was last due, by itself or by hand. How it ended is its own report's work."""
    due = last_due(now)
    if gh.run_started_since(REFRESH_WORKFLOW, due):
        gh.close(*REFRESH_ISSUE)
        return "ok"
    gh.upsert(*REFRESH_ISSUE, "The monthly corpus refresh did not start", missing_refresh_body(due))
    return "missing"


def main() -> int:
    try:
        store = open_store()
        idx, etag = store.read_index()
        if etag is None:
            raise FileNotFoundError(INDEX_KEY)
        index_changed = store.list_objects(INDEX_KEY)[INDEX_KEY]
        gh = GitHubIssues.from_env()
        state = run(live=read_status(), idx=idx, index_changed=index_changed, now=_now(), gh=gh)
        print(f"corpus status: {state}")
        print(f"monthly refresh: {check_refresh(now=_now(), gh=gh)}")
    except Exception as error:  # noqa: BLE001 (the log is public: only the type, the text may name a host)
        print(f"corpus status check failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
