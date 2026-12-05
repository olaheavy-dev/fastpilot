"""GitHub threads: fetch issues (REST) and discussions (GraphQL), then render each to Markdown.

The caller passes the folders.

Fetching needs ``GITHUB_TOKEN`` (GraphQL needs a token even for public repositories). Rendering is
offline: ``render_issue`` and ``render_discussion`` turn one raw record into Markdown plus a manifest
record, dropping bot comments, reaction-only comments, HTML comments and the issue-template scaffolding.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from corpus._network import configure_system_trust_store

REPO_OWNER = "fastapi"
REPO_NAME = "fastapi"
REST_API = "https://api.github.com"
GRAPHQL_API = "https://api.github.com/graphql"

# The repository's own .env (the same place the backend reads its keys from).
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

# --- Fetching -----------------------------------------------------------------------------------

ISSUE_LIMIT = 200
MIN_COMMENTS = 1
# Cap how deep we page so the fetch stays bounded even if matches are sparse.
MAX_PAGES = 60
# FastAPI issue labels that signal a useful, answerable thread.
USEFUL_LABELS = {"bug", "question", "docs", "documentation", "answered", "confirmed"}

DISCUSSION_LIMIT = 100
# Stop paging once this many discussions have been scanned — keeps the fetch bounded even though
# the repo has thousands of discussions.
SCAN_CAP = 800
PAGE_SIZE = 50

DISCUSSIONS_QUERY = """
query($owner: String!, $repo: String!, $cursor: String, $pageSize: Int!) {
  repository(owner: $owner, name: $repo) {
    discussions(first: $pageSize, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        title
        body
        url
        createdAt
        updatedAt
        upvoteCount
        isAnswered
        category { name }
        author { login }
        answer {
          body
          createdAt
          upvoteCount
          author { login }
        }
        comments(first: 30) {
          totalCount
          nodes {
            body
            createdAt
            upvoteCount
            isAnswer
            authorAssociation
            author { login }
            replies(first: 15) {
              nodes { body createdAt authorAssociation author { login } }
            }
          }
        }
      }
    }
  }
}
"""


def load_github_token(env_file: Path = ENV_FILE) -> str:
    """Return ``GITHUB_TOKEN`` from the environment or ``env_file``; raise with guidance if missing."""
    load_dotenv(env_file)
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token or token == "your_github_token_here":
        raise RuntimeError(
            "GITHUB_TOKEN is not set. Create a token at https://github.com/settings/tokens "
            "(a fine-grained or classic token with public-repo read access) and set "
            "GITHUB_TOKEN=<token> in .env or the environment."
        )
    return token


def make_session(token: str) -> requests.Session:
    """An authenticated session; HTTPS uses the operating system's trust store when available."""
    configure_system_trust_store()
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "fastpilot-corpus",
        }
    )
    return session


def _sleep_until_reset(response: requests.Response) -> None:
    """Pause until the rate-limit window resets, if it is exhausted."""
    remaining = response.headers.get("X-RateLimit-Remaining", "")
    reset = response.headers.get("X-RateLimit-Reset", "")
    if remaining == "0" and reset.isdigit():
        wait = max(0, int(reset) - int(time.time())) + 1
        print(f"  [rate-limit] window exhausted; sleeping {wait}s ...", file=sys.stderr)
        time.sleep(wait)


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    max_retries: int = 5,
    **kwargs: Any,
) -> requests.Response:
    """Issue a request, handling rate limits (403/429) and transient 5xx errors."""
    for attempt in range(1, max_retries + 1):
        response = session.request(method, url, timeout=30, **kwargs)

        if response.status_code in (403, 429):
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                wait = int(retry_after) + 1
                print(f"  [retry] {response.status_code}; sleeping {wait}s ...", file=sys.stderr)
                time.sleep(wait)
                continue
            if response.headers.get("X-RateLimit-Remaining") == "0":
                _sleep_until_reset(response)
                continue

        if response.status_code >= 500:
            wait = 2**attempt
            print(f"  [retry] {response.status_code}; sleeping {wait}s ...", file=sys.stderr)
            time.sleep(wait)
            continue

        response.raise_for_status()
        _sleep_until_reset(response)  # proactively pause if this call hit the limit
        return response

    raise RuntimeError(f"{method} {url} failed after {max_retries} retries")


def fetch_issue_page(session: requests.Session, page: int) -> list[dict]:
    url = f"{REST_API}/repos/{REPO_OWNER}/{REPO_NAME}/issues"
    params = {
        "state": "closed",
        "sort": "comments",
        "direction": "desc",
        "per_page": 100,
        "page": page,
    }
    return request_with_retry(session, "GET", url, params=params).json()


def fetch_comments(session: requests.Session, number: int) -> list[dict]:
    url = f"{REST_API}/repos/{REPO_OWNER}/{REPO_NAME}/issues/{number}/comments"
    comments: list[dict] = []
    page = 1
    while True:
        batch = request_with_retry(session, "GET", url, params={"per_page": 100, "page": page}).json()
        comments.extend(batch)
        if len(batch) < 100:
            return comments
        page += 1


def is_useful(issue: dict) -> bool:
    if "pull_request" in issue:  # the issues endpoint also returns PRs
        return False
    if issue.get("comments", 0) < MIN_COMMENTS:
        return False
    if not (issue.get("body") or "").strip():
        return False
    labels = {lbl["name"].lower() for lbl in issue.get("labels", [])}
    return bool(labels & USEFUL_LABELS)


def fetch_issues(session: requests.Session, output_dir: Path, limit: int = ISSUE_LIMIT) -> int:
    """Write up to ``limit`` useful closed issues (with their comments) as ``<number>.json``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"Fetching up to {limit} closed+labelled issues from {REPO_OWNER}/{REPO_NAME} ...")
    collected = 0
    for page in range(1, MAX_PAGES + 1):
        if collected >= limit:
            break
        issues = fetch_issue_page(session, page)
        if not issues:
            print("Reached the end of the issues list.")
            break

        for issue in issues:
            if collected >= limit:
                break
            if not is_useful(issue):
                continue
            number = issue["number"]
            record = {"issue": issue, "comments": fetch_comments(session, number)}
            (output_dir / f"{number}.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
            collected += 1
            if collected % 25 == 0:
                print(f"  collected {collected} ...")

    print(f"Wrote {collected} issue files to {output_dir}")
    if collected < limit:
        print(f"(Below the {limit} target — matching issues exhausted or page cap hit.)")
    return collected


def run_query(session: requests.Session, cursor: str | None) -> dict:
    variables = {
        "owner": REPO_OWNER,
        "repo": REPO_NAME,
        "cursor": cursor,
        "pageSize": PAGE_SIZE,
    }
    response = request_with_retry(
        session,
        "POST",
        GRAPHQL_API,
        json={"query": DISCUSSIONS_QUERY, "variables": variables},
    )
    payload = response.json()
    if "errors" in payload:
        raise RuntimeError(f"GraphQL errors:\n{json.dumps(payload['errors'], indent=2)}")
    return payload["data"]["repository"]["discussions"]


def engagement_score(discussion: dict) -> int:
    comments = discussion.get("comments", {}).get("totalCount", 0)
    return discussion.get("upvoteCount", 0) + comments


def fetch_discussions(session: requests.Session, output_dir: Path, limit: int = DISCUSSION_LIMIT) -> int:
    """Write the ``limit`` most engaged answered discussions as ``<number>.json``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"Scanning up to {SCAN_CAP} discussions from {REPO_OWNER}/{REPO_NAME} ...")
    scanned: list[dict] = []
    cursor: str | None = None
    while len(scanned) < SCAN_CAP:
        page = run_query(session, cursor)
        scanned.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    print(f"Scanned {len(scanned)} discussions.")

    # Prefer answered threads; fall back to all if answered ones are too few.
    answered = [d for d in scanned if d.get("isAnswered")]
    pool = answered if len(answered) >= limit else scanned
    pool = sorted(pool, key=engagement_score, reverse=True)[:limit]

    for discussion in pool:
        (output_dir / f"{discussion['number']}.json").write_text(json.dumps(discussion, indent=2), encoding="utf-8")

    print(f"Wrote {len(pool)} discussion files to {output_dir}")
    print(f"  ({len(answered)} of {len(scanned)} scanned were answered)")
    return len(pool)


# --- Rendering ----------------------------------------------------------------------------------

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
ALNUM_RE = re.compile(r"[A-Za-z0-9]")

# FastAPI issue/discussion template scaffolding — fixed checkbox sections that repeat verbatim
# across every thread and carry no retrieval signal.
BOILERPLATE_SECTIONS = {"first check", "commit to help", "privileged issue"}
# Known FastAPI template section headers. Recognised as section boundaries even when fence
# tracking is thrown off by malformed code blocks in the source (e.g. a closing ``` appended to
# the end of a text line rather than its own).
KNOWN_TEMPLATE_HEADERS = BOILERPLATE_SECTIONS | {
    "issue content", "example code", "example", "description",
    "operating system", "operating system details", "fastapi version",
    "pydantic version", "python version", "additional context",
}
SECTION_HEADER_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
# Empty template field marker, tolerant of stray trailing HTML tags (</div> etc.).
NO_RESPONSE_RE = re.compile(r"^_no\s*response_\s*(?:</?\w+\s*/?>)*\s*$", re.IGNORECASE)
FENCE_RE = re.compile(r"^(```|~~~)")

BOT_LOGINS = {
    "github-actions", "codecov", "dependabot", "pre-commit-ci",
    "sourcery-ai", "fastapi-actions", "github-actions-bot",
}
MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def is_bot(login: str | None) -> bool:
    if not login:
        return False
    login = login.lower()
    return login.endswith("[bot]") or login in BOT_LOGINS


def clean_body(text: str | None) -> str:
    """Strip HTML comment noise and normalise whitespace; markdown is preserved."""
    if not text:
        return ""
    text = HTML_COMMENT_RE.sub("", text)
    text = "\n".join(line.rstrip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def is_low_signal(body: str) -> bool:
    """True for empty or reaction-only (no alphanumeric content) comment bodies."""
    return not body.strip() or not ALNUM_RE.search(body)


def strip_template_boilerplate(text: str) -> str:
    """Drop FastAPI issue/discussion template scaffolding from a thread body.

    Removes the fixed checkbox sections (First Check, Commit to Help, Privileged issue) and any
    template field left blank ("_No response_"). Real content sections (Example Code, Description,
    ...) pass through untouched. Header lines inside fenced code blocks are ignored so code
    comments are never mistaken for section headers.
    """
    if not text:
        return ""

    preamble: list[str] = []
    sections: list[tuple[str, str, list[str]]] = []  # (hashes, header, body lines)
    current: tuple[str, str, list[str]] | None = None
    in_fence = False
    for line in text.splitlines():
        if FENCE_RE.match(line.strip()):
            in_fence = not in_fence
        match = SECTION_HEADER_RE.match(line)
        is_header = match is not None and (
            not in_fence or match.group(2).strip().lower() in KNOWN_TEMPLATE_HEADERS
        )
        if match is not None and is_header:
            current = (match.group(1), match.group(2), [])
            sections.append(current)
        elif current is None:
            preamble.append(line)
        else:
            current[2].append(line)

    kept: list[str] = list(preamble)
    for hashes, header, body_lines in sections:
        if header.strip().lower() in BOILERPLATE_SECTIONS:
            continue
        body_text = "\n".join(body_lines).strip()
        if not body_text or NO_RESPONSE_RE.match(body_text):
            continue
        kept += [f"{hashes} {header}", "", body_text, ""]

    return "\n".join(kept).strip()


def _maintainer_tag(association: str) -> str:
    return " — maintainer" if association in MAINTAINER_ASSOCIATIONS else ""


def render_issue(record: dict) -> tuple[str, dict]:
    """Render one raw issue record (``{"issue": ..., "comments": [...]}``) to ``(markdown, manifest)``."""
    issue = record["issue"]
    number = issue["number"]
    title = (issue.get("title") or "").strip() or f"Issue #{number}"
    labels = [lbl["name"] for lbl in issue.get("labels", [])]
    state = issue.get("state", "")
    url = issue.get("html_url", "")
    body = strip_template_boilerplate(clean_body(issue.get("body")))

    meta = f"**Issue #{number}** · state: {state}"
    if labels:
        meta += f" · labels: {', '.join(labels)}"
    meta += f" · [{url}]({url})"
    lines = [f"# {title}", "", meta, "", "## Problem", "", body or "_(no description)_", ""]

    kept: list[tuple[str, str]] = []  # (heading, body)
    for comment in record.get("comments", []):
        login = (comment.get("user") or {}).get("login")
        if is_bot(login):
            continue
        cbody = clean_body(comment.get("body"))
        if is_low_signal(cbody):
            continue
        association = comment.get("author_association", "")
        created = (comment.get("created_at") or "")[:10]
        heading = f"### {login or 'unknown'}{_maintainer_tag(association)} ({created})"
        kept.append((heading, cbody))

    if kept:
        lines += ["## Discussion", ""]
        for heading, cbody in kept:
            lines += [heading, "", cbody, ""]

    md = "\n".join(lines).strip() + "\n"
    manifest = {
        "path": f"issue-{number}.md",
        "source": "github_issue",
        "number": number,
        "title": title,
        "url": url,
        "labels": labels,
        "state": state,
        "comment_count": len(kept),
    }
    return md, manifest


def _reply_lines(comment: dict) -> list[str]:
    """The replies to one discussion comment, as quoted lines; bots and reaction-only replies are left out."""
    lines: list[str] = []
    for reply in (comment.get("replies") or {}).get("nodes", []):
        r_login = (reply.get("author") or {}).get("login")
        if is_bot(r_login):
            continue
        r_body = clean_body(reply.get("body"))
        if is_low_signal(r_body):
            continue
        r_tag = _maintainer_tag(reply.get("authorAssociation", ""))
        lines += [f"> **{r_login or 'unknown'}{r_tag}:** {r_body}", ""]
    return lines


def render_discussion(discussion: dict) -> tuple[str, dict]:
    """Render one raw discussion (a GraphQL node) to ``(markdown, manifest)``."""
    number = discussion["number"]
    title = (discussion.get("title") or "").strip() or f"Discussion #{number}"
    url = discussion.get("url", "")
    category = (discussion.get("category") or {}).get("name", "")
    answered = bool(discussion.get("isAnswered"))
    body = strip_template_boilerplate(clean_body(discussion.get("body")))

    meta = (
        f"**Discussion #{number}** · category: {category} · "
        f"answered: {'yes' if answered else 'no'} · [{url}]({url})"
    )
    lines = [f"# {title}", "", meta, "", "## Question", "", body or "_(no body)_", ""]

    answer = discussion.get("answer")
    if answer:
        a_author = (answer.get("author") or {}).get("login", "unknown")
        a_date = (answer.get("createdAt") or "")[:10]
        a_body = clean_body(answer.get("body"))
        lines += ["## Accepted Answer", "", f"_by {a_author} on {a_date}_", "", a_body, ""]
        for comment in (discussion.get("comments") or {}).get("nodes", []):
            if comment.get("isAnswer"):
                lines += _reply_lines(comment)  # the answer's body is above; its replies follow it

    kept = 0
    other_lines: list[str] = []
    for comment in (discussion.get("comments") or {}).get("nodes", []):
        if answer and comment.get("isAnswer"):
            continue  # already rendered as the accepted answer, with its replies
        login = (comment.get("author") or {}).get("login")
        if is_bot(login):
            continue
        cbody = clean_body(comment.get("body"))
        if is_low_signal(cbody):
            continue
        association = comment.get("authorAssociation", "")
        created = (comment.get("createdAt") or "")[:10]
        other_lines += [
            f"### {login or 'unknown'}{_maintainer_tag(association)} ({created})",
            "",
            cbody,
            "",
        ]
        kept += 1
        other_lines += _reply_lines(comment)

    if other_lines:
        lines += ["## Discussion", ""] + other_lines

    md = "\n".join(lines).strip() + "\n"
    manifest = {
        "path": f"discussion-{number}.md",
        "source": "github_discussion",
        "number": number,
        "title": title,
        "url": url,
        "answered": answered,
        "category": category,
        "comment_count": kept + (1 if answer else 0),
        "upvote_count": discussion.get("upvoteCount", 0),
    }
    return md, manifest


def preprocess(issues_raw: Path, discussions_raw: Path, out_dir: Path) -> list[Path]:
    """Render every raw thread to ``out_dir`` and write ``manifest.jsonl``. Returns the files written."""
    out_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    written: list[Path] = []

    for json_file in sorted(issues_raw.glob("*.json")):
        md, manifest = render_issue(json.loads(json_file.read_text(encoding="utf-8")))
        (out_dir / manifest["path"]).write_text(md, encoding="utf-8")
        records.append(manifest)
        written.append(out_dir / manifest["path"])

    for json_file in sorted(discussions_raw.glob("*.json")):
        md, manifest = render_discussion(json.loads(json_file.read_text(encoding="utf-8")))
        (out_dir / manifest["path"]).write_text(md, encoding="utf-8")
        records.append(manifest)
        written.append(out_dir / manifest["path"])

    manifest_path = out_dir / "manifest.jsonl"
    with manifest_path.open("w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")

    print(f"Processed {len(records)} threads -> {out_dir}")
    if not records:
        print("WARNING: no raw JSON found. Fetch the issues and discussions first.")
    return written
