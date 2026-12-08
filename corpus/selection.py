"""Which GitHub threads go into the corpus: eligibility, a score, and the all-time / recent / fill picks.

Pure functions over the dicts GitHub returns (REST issues, GraphQL discussions); nothing here touches the
network. The fetch stage and the check-changes probe both call ``select``, so they always agree.

* **Eligible**: a discussion counts only if its accepted answer's author is a maintainer (author association
  ``MEMBER``, ``OWNER`` or ``COLLABORATOR``), so a self-accepted answer never ranks. An issue must be closed,
  carry a useful label and have a comment from such a maintainer or a linked fix.
* **Score**: reactions and answers lift a thread; a long argument (many comments, little approval) does not.
* **Select**: pinned threads first (the golden set cites them), then the best ``all_time``, then the best
  ``recent`` ones inside the window, then a fill from the all-time ranking when the window has too few.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# FastAPI issue labels that signal a useful, answerable thread.
USEFUL_LABELS = frozenset({"bug", "question", "docs", "documentation", "answered", "confirmed"})
_ANSWER_LABELS = frozenset({"answered", "confirmed"})
_POSITIVE_REACTIONS = ("+1", "heart", "hooray", "rocket")
# "fixed by #123", "Fixed in https://github.com/fastapi/fastapi/pull/123": a comment that names the fixing change.
_LINKED_FIX = re.compile(
    r"\b(?:fix(?:ed|es)?|resolved?|closed)\s+(?:by|in|with)\s+(?:#\d+|https://github\.com/fastapi/fastapi/pull/\d+)",
    re.IGNORECASE,
)
THREAD_URL_PREFIX = "https://github.com/fastapi/fastapi/"
MIN_BODY_CHARS = 20  # a thread whose opening post is shorter carries nothing to retrieve
REASONS = ("pinned", "all-time", "recent", "fill")


def thread_id(item: dict[str, Any]) -> str:
    return str(item["number"])


def _label_names(issue: dict[str, Any]) -> set[str]:
    return {str(label.get("name", "")).lower() for label in issue.get("labels") or [] if isinstance(label, dict)}


def score_issue(i: dict[str, Any]) -> float:
    """Positive reactions, plus 5 for each ``answered`` or ``confirmed`` label, plus half the comment count."""
    reactions = i.get("reactions") or {}
    positive = sum(int(reactions.get(name, 0) or 0) for name in _POSITIVE_REACTIONS)
    labelled = len(_label_names(i) & _ANSWER_LABELS)
    return positive + 5 * labelled + 0.5 * int(i.get("comments", 0) or 0)


def score_discussion(d: dict[str, Any]) -> float:
    """Upvotes, plus the accepted answer's upvotes, plus half the comment count."""
    answer = d.get("answer") or {}
    comments = (d.get("comments") or {}).get("totalCount", 0)
    return int(d.get("upvoteCount", 0) or 0) + int(answer.get("upvoteCount", 0) or 0) + 0.5 * int(comments or 0)


def plausible_issue(i: dict[str, Any]) -> bool:
    """What the list endpoint alone shows: closed, not a pull request, a real body and a useful label."""
    if "pull_request" in i or i.get("state") != "closed" or len((i.get("body") or "").strip()) < MIN_BODY_CHARS:
        return False
    return bool(_label_names(i) & USEFUL_LABELS)


def eligible_issue(i: dict[str, Any], comments: list[dict[str, Any]]) -> bool:
    """Plausible (see ``plausible_issue``) and a maintainer comment or a linked fix."""
    if not plausible_issue(i):
        return False
    for comment in comments:
        if comment.get("author_association") in MAINTAINER_ASSOCIATIONS:
            return True
        if _LINKED_FIX.search(comment.get("body") or ""):
            return True
    return False


def eligible_discussion(d: dict[str, Any]) -> bool:
    """Answered, and the accepted answer came from a maintainer (never the asker's own answer)."""
    answer = d.get("answer")
    return bool(answer) and answer.get("authorAssociation") in MAINTAINER_ASSOCIATIONS


def thread_time(item: dict[str, Any]) -> datetime | None:
    """When the thread was resolved: an issue's ``closed_at``, a discussion's answer date, else its creation."""
    candidates = (item.get("closed_at"), (item.get("answer") or {}).get("createdAt"))
    candidates += (item.get("created_at"), item.get("createdAt"))
    for value in candidates:
        if isinstance(value, str) and value:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
            except ValueError:
                continue
    return None


def select(
    candidates: list[dict[str, Any]],
    *,
    score: Callable[[dict[str, Any]], float],
    all_time: int,
    recent: int,
    recent_days: int,
    now: datetime,
    pinned: set[str],
) -> list[dict[str, Any]]:
    """Pick the threads to keep; each result is a copy of its candidate with ``reason`` set.

    Pinned threads present among ``candidates`` come first and are counted within the all-time target (spec:
    "counted within the totals"), so the all-time picks fill only ``all_time - len(pinned)`` slots (none when
    more threads are pinned than the target). Then the best ``recent`` of those resolved within
    ``recent_days``. When the window holds fewer than ``recent``, the shortfall is filled with the next best
    all-time candidates (``fill``), so the total stays ``all_time + recent`` whenever there are enough
    candidates and no more threads are pinned than ``all_time``. Never raises on a shortfall.
    """
    ranked = sorted(candidates, key=lambda c: (-score(c), thread_id(c)))
    chosen: dict[str, dict[str, Any]] = {}

    def take(item: dict[str, Any], reason: str) -> None:
        chosen[thread_id(item)] = {**item, "reason": reason}

    for item in ranked:
        if thread_id(item) in pinned:
            take(item, "pinned")
    for item in [c for c in ranked if thread_id(c) not in chosen][: max(0, all_time - len(chosen))]:
        take(item, "all-time")

    cutoff = now - timedelta(days=recent_days)
    in_window = [c for c in ranked if thread_id(c) not in chosen and (thread_time(c) or cutoff) > cutoff]
    for item in in_window[:recent]:
        take(item, "recent")
    shortfall = recent - min(recent, len(in_window))
    for item in [c for c in ranked if thread_id(c) not in chosen][:shortfall]:
        take(item, "fill")
    return list(chosen.values())


def thread_problem(record: Any, source: str) -> str | None:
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
