"""GitHub threads: fetch issues (REST) and discussions (GraphQL), then render each to Markdown.

The caller passes the folders.

Fetching goes through ``Client`` and needs ``GITHUB_TOKEN`` (GraphQL needs a token even for public
repositories); which threads to keep is decided by ``corpus.selection``. Rendering is offline:
``render_issue`` and ``render_discussion`` turn one raw record into Markdown plus a manifest record,
dropping bot comments, reaction-only comments, HTML comments and the issue-template scaffolding.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from corpus._network import configure_system_trust_store
from corpus.selection import MAINTAINER_ASSOCIATIONS

REPO_OWNER = "fastapi"
REPO_NAME = "fastapi"
REST_API = "https://api.github.com"
GRAPHQL_API = "https://api.github.com/graphql"

# The repository's own .env (the same place the backend reads its keys from).
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

# --- Fetching -----------------------------------------------------------------------------------

PAGE_SIZE = 50  # discussions per GraphQL page
REST_PAGE_SIZE = 100
TIMEOUT_SECONDS = 30

# One discussion, with its answer and comment tree (what the renderer needs).
DISCUSSION_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    discussion(number: $number) {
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
        authorAssociation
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
"""

# The ranking fields only (no bodies), for scanning many answered discussions cheaply.
DISCUSSIONS_LIGHT_QUERY = """
query($owner: String!, $repo: String!, $cursor: String, $pageSize: Int!) {
  repository(owner: $owner, name: $repo) {
    discussions(first: $pageSize, after: $cursor, answered: true, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        url
        createdAt
        upvoteCount
        isAnswered
        answer { createdAt upvoteCount authorAssociation }
        comments { totalCount }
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
            "User-Agent": "FastPilot-corpus-refresh",
        }
    )
    return session


class GitHubError(RuntimeError):
    """GitHub answered with an error, or with a body that is not the data asked for (rate-limit JSON, an error).

    The message holds a status or an error kind only, never a response body (it may quote thread text).
    """

    def __init__(self, message: str, *, status: int = 0, kinds: tuple[str, ...] = ()):
        super().__init__(message)
        self.status = status
        self.kinds = kinds


def _headers(response: Any) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (getattr(response, "headers", None) or {}).items()}


class Client:
    """A GitHub REST and GraphQL client that obeys the rate limit and counts every call.

    It waits out ``retry-after`` and an exhausted ``x-ratelimit-remaining`` (until ``x-ratelimit-reset``),
    backs off on 5xx, and turns a rate-limit message sent with status 200, or any GraphQL error, into a
    ``GitHubError`` so a source that answers but is wrong never looks like an empty result. ``calls`` is the
    number of HTTP requests sent, retries included; the fetch manifest records it as ``github_calls``.
    """

    def __init__(
        self,
        session: Any,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        max_retries: int = 5,
    ):
        self.session = session
        self.calls = 0
        self._sleep = sleep
        self._clock = clock
        self._max_retries = max_retries

    def _send(self, method: str, url: str, *, allow_404: bool = False, **kwargs: Any) -> Any:
        for attempt in range(1, self._max_retries + 1):
            response = self.session.request(method, url, timeout=TIMEOUT_SECONDS, **kwargs)
            self.calls += 1
            status = response.status_code
            headers = _headers(response)
            if status in (403, 429):
                retry_after = headers.get("retry-after", "")
                if retry_after.isdigit():
                    self._sleep(int(retry_after) + 1)
                    continue
                if headers.get("x-ratelimit-remaining") == "0":
                    self._sleep_until_reset(headers)
                    continue
            if status >= 500:
                self._sleep(2**attempt)
                continue
            if status == 404 and allow_404:
                return response
            if status >= 400:
                raise GitHubError(f"GitHub answered HTTP {status}", status=status)
            self._pause_if_spent(headers)
            return response
        raise GitHubError("GitHub kept failing after retries")

    def _sleep_until_reset(self, headers: dict[str, str]) -> None:
        reset = headers.get("x-ratelimit-reset", "")
        wait = max(0, int(reset) - int(self._clock())) + 1 if reset.isdigit() else 60
        self._sleep(wait)

    def _pause_if_spent(self, headers: dict[str, str]) -> None:
        if headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset", "").isdigit():
            self._sleep_until_reset(headers)

    @staticmethod
    def _checked(payload: Any, expect: type) -> Any:
        if isinstance(payload, dict) and "rate limit" in str(payload.get("message", "")).lower():
            raise GitHubError("GitHub sent a rate-limit message instead of data", status=429)
        if not isinstance(payload, expect):
            raise GitHubError("GitHub sent an unexpected response shape")
        return payload

    def get(self, url: str, *, params: dict[str, Any] | None = None, expect: type = list) -> Any:
        """GET ``url`` and return its JSON, which must be an ``expect`` (a list or a dict)."""
        return self._checked(self._send("GET", url, params=params or {}).json(), expect)

    def get_response(self, url: str, *, headers: dict[str, str] | None = None) -> Any:
        """GET ``url`` and return the response untouched except for retries; a 404 is returned, not raised."""
        return self._send("GET", url, allow_404=True, headers=headers or {})

    def download(self, url: str, max_bytes: int) -> bytes:
        """GET ``url`` as bytes (an archive); raises ``GitHubError`` when it is larger than ``max_bytes``."""
        content = self._send("GET", url).content
        if len(content) > max_bytes:
            raise GitHubError("a download is larger than its cap")
        return bytes(content)

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        response = self._send("POST", GRAPHQL_API, json={"query": query, "variables": variables})
        payload = self._checked(response.json(), dict)
        if payload.get("errors"):
            kinds = tuple(str(e.get("type", "ERROR")) for e in payload["errors"] if isinstance(e, dict))
            raise GitHubError("GitHub returned GraphQL errors: " + ", ".join(kinds), kinds=kinds)
        if not isinstance(payload.get("data"), dict):
            raise GitHubError("GitHub returned no GraphQL data")
        return payload["data"]

    # --- the calls the fetch stage uses ---

    def closed_issues(self, page: int, *, since: str | None = None) -> list[dict[str, Any]]:
        """One page of closed issues (pull requests included), most commented first."""
        params: dict[str, Any] = {
            "state": "closed",
            "sort": "comments",
            "direction": "desc",
            "per_page": REST_PAGE_SIZE,
            "page": page,
        }
        if since:
            params["since"] = since
        return self.get(f"{REST_API}/repos/{REPO_OWNER}/{REPO_NAME}/issues", params=params)

    def issue(self, number: int) -> dict[str, Any] | None:
        """One issue, or ``None`` when it does not exist."""
        response = self._send("GET", f"{REST_API}/repos/{REPO_OWNER}/{REPO_NAME}/issues/{number}", allow_404=True)
        if response.status_code == 404:
            return None
        return self._checked(response.json(), dict)

    def issue_comments(self, number: int) -> list[dict[str, Any]]:
        url = f"{REST_API}/repos/{REPO_OWNER}/{REPO_NAME}/issues/{number}/comments"
        comments: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self.get(url, params={"per_page": REST_PAGE_SIZE, "page": page})
            comments.extend(batch)
            if len(batch) < REST_PAGE_SIZE:
                return comments
            page += 1

    def answered_discussions(self, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        """One page of answered discussions (ranking fields only) and the cursor of the next page."""
        variables = {"owner": REPO_OWNER, "repo": REPO_NAME, "cursor": cursor, "pageSize": PAGE_SIZE}
        page = self.graphql(DISCUSSIONS_LIGHT_QUERY, variables)["repository"]["discussions"]
        info = page["pageInfo"]
        return page["nodes"], (info["endCursor"] if info["hasNextPage"] else None)

    def discussion(self, number: int) -> dict[str, Any] | None:
        """One discussion with its answer and comments, or ``None`` when it does not exist."""
        variables = {"owner": REPO_OWNER, "repo": REPO_NAME, "number": number}
        try:
            return self.graphql(DISCUSSION_QUERY, variables)["repository"]["discussion"]
        except GitHubError as error:
            if "NOT_FOUND" in error.kinds:
                return None
            raise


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
