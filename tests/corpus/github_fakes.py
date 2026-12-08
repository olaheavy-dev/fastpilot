"""Synthetic GitHub for the corpus tests: invented threads, a fake REST/GraphQL session and a tarball builder.

Nothing here is real: users are ``test-user-N``, text is invented, numbers are in the 9,000,000 range.
Imported by the test modules as ``from github_fakes import ...`` (``tests/corpus`` is on ``sys.path``).
"""

from __future__ import annotations

import io
import json
import re
import tarfile
from datetime import datetime, timedelta, timezone
from typing import Any

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
BASE = 9_000_000


def iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue(
    n: int,
    *,
    comments: int = 4,
    labels: tuple[str, ...] = ("question",),
    closed_days_ago: float = 10,
    reactions: int = 0,
    body: str = "Invented description of a widget that returns the wrong number.",
    pr: bool = False,
    title: str | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "number": BASE + n,
        "title": title or f"Synthetic issue {n}",
        "state": "closed",
        "html_url": f"https://github.com/fastapi/fastapi/issues/{BASE + n}",
        "comments": comments,
        "labels": [{"name": name} for name in labels],
        "body": body,
        "closed_at": iso(closed_days_ago),
        "updated_at": iso(closed_days_ago),
        "user": {"login": "test-user-1"},
        "reactions": {"+1": reactions, "heart": 0, "hooray": 0, "rocket": 0},
    }
    if pr:
        data["pull_request"] = {}
    return data


def comment(association: str = "MEMBER", body: str = "Invented reply: return two.") -> dict[str, Any]:
    return {"user": {"login": "test-user-2"}, "author_association": association, "created_at": iso(5), "body": body}


def discussion(
    n: int,
    *,
    votes: int = 3,
    answer_votes: int = 2,
    comments: int = 2,
    association: str | None = "MEMBER",
    answered_days_ago: float = 10,
    body: str = "Invented question about configuring a gizmo in a route.",
    answer_body: str = "Invented accepted answer: set the option to true.",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(light node, full node)`` as GraphQL would return them."""
    answer = (
        None
        if association is None
        else {
            "createdAt": iso(answered_days_ago),
            "upvoteCount": answer_votes,
            "authorAssociation": association,
        }
    )
    light = {
        "number": BASE + n,
        "url": f"https://github.com/fastapi/fastapi/discussions/{BASE + n}",
        "createdAt": iso(answered_days_ago + 1),
        "upvoteCount": votes,
        "isAnswered": answer is not None,
        "answer": answer,
        "comments": {"totalCount": comments},
    }
    full = {
        **light,
        "title": f"Synthetic discussion {n}",
        "body": body,
        "updatedAt": iso(answered_days_ago),
        "category": {"name": "Questions"},
        "author": {"login": "test-user-1"},
        "answer": None if answer is None else {**answer, "body": answer_body, "author": {"login": "test-user-2"}},
        "comments": {"totalCount": comments, "nodes": []},
    }
    return light, full


def make_tarball(files: dict[str, str], top: str = "fastapi-full-stack-fastapi-template-abc1234") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Response:
    def __init__(self, status: int = 200, payload: Any = None, headers: dict[str, str] | None = None, content=b""):
        self.status_code, self._payload, self.headers, self.content = status, payload, headers or {}, content

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeGitHub:
    """A ``requests``-like session (``request``/``get``) over invented issues, discussions and a template."""

    def __init__(
        self,
        issues: list[dict[str, Any]] | None = None,
        comments: dict[int, list[dict[str, Any]]] | None = None,
        discussions: list[tuple[dict[str, Any], dict[str, Any]]] | None = None,
        release: str | None = "v1.2.3",
        tarball: bytes = b"",
    ):
        self.issues = issues or []
        self.comments = comments or {}
        self.discussions = discussions or []
        self.release, self.tarball = release, tarball
        self.requests: list[tuple[str, str]] = []

    def get(self, url: str, **kwargs: Any) -> Response:
        return self.request("GET", url, **kwargs)

    def request(self, method: str, url: str, **kwargs: Any) -> Response:
        self.requests.append((method, url))
        params = kwargs.get("params") or {}
        if method == "POST":
            return self._graphql(kwargs["json"])
        if url.endswith("/releases/latest"):
            return Response(200, {"tag_name": self.release}) if self.release else Response(404, {})
        if url.endswith("/git/trees/main"):
            return Response(200, {"sha": "treesha1"})
        if "/tarball/" in url:
            return Response(200, content=self.tarball)
        match = re.search(r"/issues/(\d+)/comments$", url)
        if match:
            return self._paged(self.comments.get(int(match.group(1)), []), params)
        match = re.search(r"/issues/(\d+)$", url)
        if match:
            found = [i for i in self.issues if i["number"] == int(match.group(1))]
            return Response(200, found[0]) if found else Response(404, {"message": "Not Found"})
        if url.endswith("/issues"):
            items = [i for i in self.issues if i["updated_at"] >= params.get("since", "")]
            items.sort(key=lambda i: -i["comments"])
            return self._paged(items, params)
        return Response(404, {})

    @staticmethod
    def _paged(items: list[Any], params: dict[str, Any]) -> Response:
        size, page = params.get("per_page", 100), params.get("page", 1)
        return Response(200, items[(page - 1) * size : page * size])

    def _graphql(self, body: dict[str, Any]) -> Response:
        variables = body["variables"]
        if "answered: true" in body["query"]:
            start = int(variables["cursor"] or 0)
            size = variables["pageSize"]
            nodes = [light for light, _ in self.discussions if light["isAnswered"]][start : start + size]
            more = start + size < len([1 for light, _ in self.discussions if light["isAnswered"]])
            info = {"hasNextPage": more, "endCursor": str(start + size)}
            return Response(200, {"data": {"repository": {"discussions": {"pageInfo": info, "nodes": nodes}}}})
        found = [full for _, full in self.discussions if full["number"] == variables["number"]]
        if not found:
            return Response(200, {"data": {"repository": {"discussion": None}}, "errors": [{"type": "NOT_FOUND"}]})
        return Response(200, {"data": {"repository": {"discussion": found[0]}}})


def dump(value: Any) -> str:
    return json.dumps(value)


# --- a whole fetched/ folder, for the validate tests ---

PAGE = (
    "<html lang='{lang}'><head><title>Page</title></head><body><article class='md-content__inner'>"
    "{content}</article></body></html>"
)


def docs_page(content: str, lang: str = "en") -> str:
    return PAGE.format(lang=lang, content=content)


def plain_page(n: int) -> str:
    return docs_page(f"<h1>Page {n}</h1><p>Invented body text for synthetic page number {n}, long enough to keep.</p>")


def must_exist_page(headings: tuple[str, ...], blocks: int) -> str:
    parts = []
    for heading in headings:
        level = len(heading) - len(heading.lstrip("#"))
        parts.append(f"<h{level}>{heading.lstrip('# ')}</h{level}><p>Invented text under that heading, to keep.</p>")
    parts += [f"<pre><code>print({n})</code></pre>" for n in range(blocks)]
    return docs_page("".join(parts))


def write_fetched(
    root,
    *,
    docs: int = 100,
    template_files: int = 40,
    issues: int = 200,
    discussions: int = 100,
):
    """A good ``fetched/`` folder: ``docs`` English pages (the three must-exist pages among them), and so on."""
    from corpus.stages.validate import MUST_EXIST

    site = root / "fastapi-docs"
    for page, (headings, blocks) in MUST_EXIST.items():
        (site / page).mkdir(parents=True, exist_ok=True)
        (site / page / "index.html").write_text(must_exist_page(headings, blocks), encoding="utf-8")
    for n in range(docs - len(MUST_EXIST)):
        (site / "section" / f"p{n}").mkdir(parents=True, exist_ok=True)
        (site / "section" / f"p{n}" / "index.html").write_text(plain_page(n), encoding="utf-8")
    base = root / "fastapi-template"
    for n in range(template_files):
        (base / "backend" / "app").mkdir(parents=True, exist_ok=True)
        (base / "backend" / "app" / f"module_{n}.py").write_text(f"VALUE = {n}\n", encoding="utf-8")
    for folder, count in (("issues", issues), ("discussions", discussions)):
        (root / "github" / folder).mkdir(parents=True, exist_ok=True)
        for n in range(count):
            if folder == "issues":
                record = {"issue": issue(n), "comments": [], "reason": "all-time"}
            else:
                record = {**discussion(n)[1], "reason": "all-time"}
            (root / "github" / folder / f"{BASE + n}.json").write_text(json.dumps(record), encoding="utf-8")
    return root
