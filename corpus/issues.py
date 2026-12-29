"""GitHub issues for the corpus refresh: a small REST client and the fixed templates behind every body.

``GitHubIssues`` finds its own issues by their label (``corpus-refresh`` unless told otherwise) and a hidden marker
``<!-- corpus-refresh:<kind>:<key> -->`` at the end of the body, so a repeated report updates one issue instead
of opening a second (Global Constraints). A corpus issue body is only ever built by a template in this module from
ids, counts, scores, reason codes and links. Nothing free-form goes in: a reason that is not in ``KNOWN_REASONS``
is shown as ``unknown``, a stale reason not in ``STALE_REASONS`` as ``other``, and a name that does not look
like an id is dropped. Thread text, titles and raw exception text therefore cannot reach GitHub even when a
stage records them by mistake (the Task 2.6 marker test).

The notice's new threads are links only (``https://github.com/fastapi/fastapi/issues/<number>``).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

import requests

from corpus.schema import TAG_RE

LABEL = "corpus-refresh"
API = "https://api.github.com"
ROLLBACK_WORKFLOW = "corpus-rollback.yml"
UPSTREAM_ISSUES = "https://github.com/fastapi/fastapi/issues"
_KIND_RE = re.compile(r"^[a-z][a-z-]{0,30}\Z")
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\Z")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,120}\Z")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}\Z")
_RUN_RE = re.compile(r"^(\d+)-\d+\Z")
_PAGE = 100
_PROBE_SKIPS = frozenset({"no-retriever", "error", "no-changed-pages"})
_TIMEOUT = 30

# Every reason code a stage records. Anything else is shown as "unknown".
KNOWN_REASONS = frozenset(
    {
        "budget", "error", "not-ready", "bad-manifest", "not-finished", "gate", "invalid-source", "invalid-build",
        "invalid-index", "probe-error", "golden-floor", "source-missing-from-previous", "no-previous-corpus",
        "settings-migration", "backend-fingerprint-mismatch", "backend-not-ready", "collection-mismatch",
        "evaluation-contaminated", "previous-snapshot-mismatch", "unsafe qdrant target", "floor-faithfulness",
        "floor-coverage", "floor-agent", "no-baseline", "missing-score", "rerun-missing", "regression",
        "version exists", "upload-mismatch", "index-conflict", "snapshot-changed", "store-error", "missing-input",
        "bad-tag", "unknown-tag", "not-published", "only-published-version", "baseline-gone", "baseline-moved",
        "already-published", "qdrant-key-missing", "docs-unavailable", "bootstrap-decision",
        "prepare-failed", "golden-file-failed", "preflight", "model-name-unknown",
        "openai-key-bad", "openai-credit-or-limit", "openai-check-failed",
        "claude-key-bad", "claude-credit-or-limit", "claude-check-failed",
        "voyage-key-bad", "voyage-limit", "voyage-check-failed", "bm25-files-failed",
    }
)  # fmt: skip
STALE_REASONS = frozenset(
    {
        "source removed", "source dropped by input guard", "source missing required fields",
        "answer no longer supported", "previously stale", "previously stale, sources unchanged",
    }
)  # fmt: skip
WARNING_CODES = frozenset(
    {"notice-failed", "stale-issues-failed", "retention-failed", "failure-issue-close-failed", "manifests-not-uploaded"}
)


class GitHubIssues:
    """Open, update and close the issues of one label. ``session`` is a ``requests.Session`` (a fake in tests)."""

    def __init__(self, repo: str, token: str, *, session: Any = None, label: str = LABEL):
        self.repo = repo
        self.label = label  # the daily question (tools/answer_check.py) keeps its issue under its own label
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._session = session or requests.Session()

    @classmethod
    def from_env(cls, *, label: str = LABEL) -> GitHubIssues:
        token, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
        missing = [name for name, value in (("GITHUB_TOKEN", token), ("GITHUB_REPOSITORY", repo)) if not value]
        if missing:
            raise RuntimeError(f"missing environment: {', '.join(missing)}")
        return cls(repo, token, label=label)

    # --- the REST calls ---------------------------------------------------------------------------------------

    @staticmethod
    def marker(kind: str, key: str) -> str:
        if not _KIND_RE.match(kind) or not _KEY_RE.match(key):
            raise ValueError("an issue kind is lowercase letters and '-', a key is letters, digits, '.', '_' or '-'")
        return f"<!-- {LABEL}:{kind}:{key} -->"

    def _find(self, marker: str) -> dict[str, Any] | None:
        page = 1
        while True:
            response = self._session.get(
                f"{API}/repos/{self.repo}/issues",
                params={"labels": self.label, "state": "open", "per_page": _PAGE, "page": page},
                headers=self._headers,
                timeout=_TIMEOUT,
            )
            response.raise_for_status()
            found = response.json()
            for issue in found:
                if marker in (issue.get("body") or ""):
                    return issue
            if len(found) < _PAGE:
                return None
            page += 1

    def upsert(self, kind: str, key: str, title: str, body: str) -> int:
        """Update the open issue with this marker, or open one (with this object's label); its number.

        GitHub sends no notice for an edit, so a changed title is also posted as a comment."""
        marker = self.marker(kind, key)
        full = f"{body.rstrip()}\n\n{marker}\n"
        found = self._find(marker)
        base = f"{API}/repos/{self.repo}/issues"
        if found is None:
            created = self._session.post(
                base,
                json={"title": title, "body": full, "labels": [self.label]},
                headers=self._headers,
                timeout=_TIMEOUT,
            )
            created.raise_for_status()
            return int(created.json()["number"])
        number = int(found["number"])
        if found.get("title") != title:
            told = self._session.post(
                f"{base}/{number}/comments", json={"body": f"Now: {title}"}, headers=self._headers, timeout=_TIMEOUT
            )
            told.raise_for_status()
        updated = self._session.patch(
            f"{base}/{number}", json={"title": title, "body": full}, headers=self._headers, timeout=_TIMEOUT
        )
        updated.raise_for_status()
        return number

    def close(self, kind: str, key: str) -> bool:
        """Close the open issue with this marker; ``False`` when there is none."""
        found = self._find(self.marker(kind, key))
        if found is None:
            return False
        done = self._session.patch(
            f"{API}/repos/{self.repo}/issues/{found['number']}",
            json={"state": "closed"},
            headers=self._headers,
            timeout=_TIMEOUT,
        )
        done.raise_for_status()
        return True

    def run_started_since(self, workflow: str, since: datetime) -> bool:
        """Whether ``workflow`` has a run on ``main`` created at or after ``since`` (needs ``actions: read``)."""
        response = self._session.get(
            f"{API}/repos/{self.repo}/actions/workflows/{workflow}/runs",
            params={"branch": "main", "created": f">={since:%Y-%m-%dT%H:%M:%SZ}", "per_page": 1},
            headers=self._headers,
            timeout=_TIMEOUT,
        )
        response.raise_for_status()
        return int(response.json()["total_count"]) > 0


# --- fixed templates ---------------------------------------------------------------------------------------------


def _id(value: Any) -> str | None:
    text = str(value)
    return text if _ID_RE.match(text) else None


def _reason(value: Any) -> str:
    return value if isinstance(value, str) and value in KNOWN_REASONS else "unknown"


def _stale_reason(value: Any) -> str:
    return value if isinstance(value, str) and value in STALE_REASONS else "other"


def _num(value: Any, places: int = 3) -> str:
    return f"{value:.{places}f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "n/a"


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
        return "unknown"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    unit = "hour" if hours == 1 else "hours"
    return f"{hours} {unit} {rest} min" if rest else f"{hours} {unit}"


def _run_link(repo: str, run_id: str) -> str:
    found = _RUN_RE.match(run_id or "")
    return f"https://github.com/{repo}/actions/runs/{found.group(1)}" if found else ""


def _warning_lines(warnings: Iterable[str]) -> list[str]:
    return [f"- {w}" for w in warnings if w in WARNING_CODES]


def stale_title(question_id: str) -> str:
    return f"Golden question {_id(question_id) or 'unknown'} is stale"


def stale_body(item: Mapping[str, Any]) -> str:
    lines = [
        f"Golden question `{_id(item.get('question_id')) or 'unknown'}` has no source it can be answered from.",
        "",
        f"Reason: {_stale_reason(item.get('reason'))}",
    ]
    sources = [s for s in (_id(x) for x in item.get("sources") or []) if s]
    if sources:
        lines += ["", "Sources:", *[f"- `{s}`" for s in sources]]
    lines += ["", "It stays out of the scores until its sources change or the founder replaces it in the golden set."]
    return "\n".join(lines)


def failure_title() -> str:
    return "Corpus refresh failed"


def failure_body(
    *,
    stage: str | None,
    reasons: Iterable[Any],
    error_type: str | None,
    run_id: str,
    repo: str,
    stages: Iterable[str],
    publish_unfinished: bool = False,
) -> str:
    """``stage=None`` means a workflow step before the first stage failed. ``publish_unfinished``: ``index.json``
    may have been written, so the text must not say that nothing was published."""
    shown_stage = stage if stage in set(stages) else "unknown"
    where = "before the first stage" if stage is None else f"at the `{shown_stage}` stage"
    outcome = (
        "Publish did not finish, so the version may already be listed. "
        "Check `corpus/index.json` before you run it again."
        if publish_unfinished
        else "Nothing was published."
    )
    codes = list(dict.fromkeys(_reason(r) for r in reasons)) or ["unknown"]
    lines = [f"The monthly corpus refresh stopped {where}.", "", "Reason codes:"]
    lines += [f"- {code}" for code in codes]
    if isinstance(error_type, str) and _NAME_RE.match(error_type):
        lines += ["", f"Error type: `{error_type}`"]
    link = _run_link(repo, run_id)
    if link:
        lines += ["", f"Run: {link}"]
    lines += [
        "",
        f"{outcome} The stage manifests are in the private bucket under `runs/<run id>/`.",
        "This issue is closed by the next published refresh.",
    ]
    return "\n".join(lines)


def rollback_title(tag: str) -> str:
    return f"Corpus rollback: {tag} marked rolled-back"


def rollback_body(tag: str, *, warnings: Iterable[str] = ()) -> str:
    lines = [
        f"Version `{tag}` is marked `rolled-back` in `index.json`.",
        "The server never installs a rolled-back version, and picks the newest published one within a day.",
        "Its files stay in the bucket until retention removes them.",
    ]
    extra = _warning_lines(warnings)
    return "\n".join(lines + (["", "Warnings:", *extra] if extra else []))


def notice_title(tag: str) -> str:
    return f"Corpus refresh: {tag} published"


def notice_body(
    *,
    tag: str,
    report: Mapping[str, Any],
    means: Mapping[str, Any],
    baseline_means: Mapping[str, Any] | None,
    stale: Iterable[Mapping[str, Any]],
    probes: Mapping[str, Any] | None,
    new_threads: Iterable[Any],
    spent: Mapping[str, Any],
    duration_seconds: float | None,
    warnings: Iterable[str] = (),
    category_rebaseline: bool = False,
) -> str:
    base = baseline_means or {}
    lines = [
        f"Version `{tag}` is published. The server installs it within a day, after it checks the snapshot.",
        f"If something looks wrong, run the `{ROLLBACK_WORKFLOW}` workflow with this tag.",
        "",
        "Scores (new / baseline)",
    ]
    for name in ("faithfulness", "coverage", "agent_success"):
        lines.append(f"- {name}: {_num(means.get(name))} / {_num(base.get(name))}")
    lines += ["", f"Chunks: {_int(report.get('chunks'))}; documents: {_int(report.get('documents'))}", "", "Per source"]
    counts = report.get("counts") or {}
    lines += [f"- {name}: {_int(n)}" for name, n in sorted(counts.items()) if _NAME_RE.match(str(name))] or ["- none"]
    if category_rebaseline is True:
        lines += [
            "",
            "Category shares re-baselined: this is the first refresh after the bootstrap or a settings migration,",
            "so the share-shift check was skipped once (the `general` cap still applied).",
        ]
    lines += ["", "Stale golden questions"]
    lines += [
        f"- {_id(item.get('question_id')) or 'unknown'}: {_stale_reason(item.get('reason'))}" for item in stale
    ] or ["- none"]
    lines += ["", "Freshness probes"]
    if probes and _int(probes.get("asked")):
        lines.append(f"- found {_int(probes.get('found'))} of {_int(probes.get('asked'))} changed pages in the top 10")
        for result in probes.get("results") or []:
            path = _id(result.get("file_path"))
            if path:
                rank = result.get("rank")
                lines.append(f"  - `{path}`: {'rank ' + str(rank) if isinstance(rank, int) else 'not found'}")
    else:
        why = (probes or {}).get("skipped")
        lines.append(f"- not run ({why.replace('-', ' ')})" if why in _PROBE_SKIPS else "- not run")
    links = [f"- {UPSTREAM_ISSUES}/{n}" for n in (str(x) for x in new_threads) if n.isdigit()]
    lines += ["", "New threads"] + (links or ["- none"])
    lines += [
        "",
        f"Cost: ${_num(spent.get('usd'), 2)}, {_int(spent.get('model_calls'))} model calls, "
        f"{_int(spent.get('embed_tokens'))} embedding tokens",
        f"Duration: {_duration(duration_seconds)}",
    ]
    extra = _warning_lines(warnings)
    if extra:
        lines += ["", "Warnings (the version is published all the same):", *extra]
    return "\n".join(lines)


# What the daily status check found (corpus/status_check.py): the title, what it means, what to do.
_STATUS_TEXT = {
    "unreachable": (
        "status file cannot be read",
        "The live site's public status file could not be read twice in a row, or did not hold what the updater writes.",
        "Check that the site is up, then the `corpus-status` folder on the server. After a restore by hand the file is "
        "missing until the updater runs again.",
    ),
    "failed": (
        "the last index update failed",
        "The server's last update run failed.",
        "Look up the result on the page named below. After `failed: rolled back` the older index is still live.",
    ),
    "blocked": (
        "the backend does not match the newest version",
        "The backend's settings differ from the newest published version's. If that version is already live, search is "
        "wrong now; if not, the server cannot install it.",
        "Deploy the backend that matches the version.",
    ),
    "skipped": (
        "the last update run was skipped",
        "The server skipped its last run, so it did not check everything. The live index is as it was before.",
        "One skip can pass by itself: this issue closes after the next good run. If it is open for two days, read the "
        "updater's journal on the server.",
    ),
    "cut-off": (
        "an index install was cut off",
        "An install started and did not finish, so the live index may be half replaced.",
        "Start `fastpilot-index-updater.service` on the server: it puts the saved copy back first.",
    ),
    "stale": (
        "the server has stopped checking",
        "The server has not looked for a new version for more than two days.",
        "Check that the timer `fastpilot-index-updater.timer` is on, then read its journal.",
    ),
    "wrong-count": (
        "the live index has the wrong size",
        "The live index has the newest version's name, but not its number of points.",
        "The next daily run installs it again. If this issue is still open tomorrow, read the journal.",
    ),
    "lagging": (
        "the server is behind",
        "The newest published version has been out for more than two days, and the server still runs another one.",
        "Read the result below, then the updater's journal on the server.",
    ),
}
_STATUS_RESULT_RE = re.compile(r"^[a-z][a-z: -]{0,80}\Z")
_STATUS_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")


def status_title(state: str) -> str:
    return f"Live corpus: {_STATUS_TEXT[state][0]}"


def status_body(state: str, *, live: Mapping[str, Any] | None, newest: Any) -> str:
    """``live`` is the public status file (or ``None``), ``newest`` the newest published version (or ``None``)."""
    _, meaning, action = _STATUS_TEXT[state]
    lines = [meaning, "", action]
    if live is not None:
        tag, result, checked = (str(live.get(k)) for k in ("tag", "result", "checked_at"))
        shown = f"`{tag}`" if TAG_RE.match(tag) else "none recorded"
        lines += [
            "",
            f"- Live version: {shown}, {_int(live.get('points'))} points",
            f"- Last result: {f'`{result}`' if _STATUS_RESULT_RE.match(result) else 'unknown'}",
            f"- Last checked: {checked if _STATUS_TIME_RE.match(checked) else 'unknown'}",
        ]
    if newest is not None:
        lines += ["" if live is None else None, f"- Newest published: `{newest.tag}`, {_int(newest.chunks)} points"]
    lines += [
        "",
        'What each result means: `wiki/fastpilot-production.md` in the infra repository, "The index updater".',
        "The daily check closes this issue when the live index is right again.",
    ]
    return "\n".join(line for line in lines if line is not None)


def missing_refresh_body(due: datetime) -> str:
    return "\n".join(
        [
            f'"Corpus refresh" was due on {due:%d %B %Y at %H:%M} UTC, and no run has started since. GitHub can drop a '
            "scheduled run without telling anyone.",
            "",
            "Check the OpenAI and Claude credit, then start it by hand: Actions, Corpus refresh, Run workflow. If it "
            "shows as disabled there, switch it on first: GitHub turns schedules off after 60 days without activity.",
            "",
            "Runbook: `wiki/corpus-refresh.md`. The daily check closes this issue when a run has started.",
        ]
    )
