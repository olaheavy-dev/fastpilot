"""The GitHub client: rate limits, retries, call counting, and a source that answers but is wrong."""

from __future__ import annotations

import pytest
from github_fakes import FakeGitHub, Response, comment, discussion, issue

from corpus.sources.github import Client, GitHubError


class Script:
    """A session that answers from a list, one reply per request."""

    def __init__(self, *replies: Response):
        self.replies, self.requests = list(replies), []

    def request(self, method: str, url: str, **kwargs):
        self.requests.append((method, url, kwargs))
        return self.replies.pop(0)


def client(*replies: Response, clock=lambda: 1000.0):
    slept: list[float] = []
    return Client(Script(*replies), sleep=slept.append, clock=clock), slept


def test_github_client_waits_on_retry_after_and_counts_calls():
    c, slept = client(
        Response(403, {}, {"Retry-After": "4"}),
        Response(429, {}, {"retry-after": "2"}),
        Response(200, [{"id": 1}]),
    )
    assert c.get("https://api.github.com/x") == [{"id": 1}]
    assert slept == [5, 3]
    assert c.calls == 3  # retries count: they use the hourly limit too


def test_client_waits_until_the_window_resets():
    c, slept = client(
        Response(403, {}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1030"}),
        Response(200, [], {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1100"}),  # used the last call
    )
    assert c.get("u") == []
    assert slept == [31, 101]


def test_client_backs_off_on_server_errors_and_gives_up():
    c, slept = client(Response(502), Response(200, []))
    assert c.get("u") == [] and slept == [2]
    c, slept = client(*[Response(500) for _ in range(5)])
    with pytest.raises(GitHubError, match="retries"):
        c.get("u")
    assert c.calls == 5 and len(slept) == 5


def test_client_errors_hold_a_status_not_a_body():
    c, _ = client(Response(404, {"message": "Not Found: secret thread text"}))
    with pytest.raises(GitHubError) as caught:
        c.get("u")
    assert caught.value.status == 404 and "secret" not in str(caught.value)
    c, _ = client(Response(403, {"message": "forbidden"}))  # no retry hint: a real refusal, not a wait
    with pytest.raises(GitHubError, match="403"):
        c.get("u")


def test_github_rate_limit_body_is_an_error():
    """Review Focus 1: rate-limit JSON sent with status 200 must never read as an empty page."""
    c, _ = client(Response(200, {"message": "API rate limit exceeded for user ID 1.", "documentation_url": "x"}))
    with pytest.raises(GitHubError, match="rate-limit"):
        c.get("u")
    c, _ = client(Response(200, {"message": "You have exceeded a secondary rate limit."}))
    with pytest.raises(GitHubError, match="rate-limit"):
        c.get("u", expect=dict)
    c, _ = client(Response(200, {"unexpected": "shape"}))
    with pytest.raises(GitHubError, match="shape"):
        c.get("u")  # a dict where a list was asked for


def test_graphql_errors_and_missing_data_are_errors():
    c, _ = client(Response(200, {"errors": [{"type": "RATE_LIMITED", "message": "secret text"}]}))
    with pytest.raises(GitHubError) as caught:
        c.graphql("query", {})
    assert caught.value.kinds == ("RATE_LIMITED",) and "secret" not in str(caught.value)
    c, _ = client(Response(200, {"data": None}))
    with pytest.raises(GitHubError, match="no GraphQL data"):
        c.graphql("query", {})


def test_single_lookups_return_none_when_missing():
    c, _ = client(Response(404, {}))
    assert c.issue(5) is None
    c, _ = client(Response(200, {"errors": [{"type": "NOT_FOUND"}], "data": {"repository": {"discussion": None}}}))
    assert c.discussion(5) is None
    c, _ = client(Response(200, {"errors": [{"type": "FORBIDDEN"}]}))
    with pytest.raises(GitHubError):
        c.discussion(5)


def test_issue_comments_follow_the_pages():
    pages = [Response(200, [{"id": n} for n in range(100)]), Response(200, [{"id": 100}])]
    c, _ = client(*pages)
    assert len(c.issue_comments(7)) == 101 and c.calls == 2


def test_download_refuses_a_big_archive():
    c, _ = client(Response(200, content=b"x" * 10))
    assert c.download("u", 10) == b"x" * 10
    c, _ = client(Response(200, content=b"x" * 11))
    with pytest.raises(GitHubError, match="cap"):
        c.download("u", 10)


def test_list_calls_against_the_fake_github():
    fake = FakeGitHub(
        issues=[issue(1), issue(2, comments=50)],
        comments={9_000_001: [comment()]},
        discussions=[discussion(1), discussion(2, association=None)],
    )
    c = Client(fake)
    assert [i["number"] for i in c.closed_issues(1)] == [9_000_002, 9_000_001]
    assert c.closed_issues(1, since="2999-01-01T00:00:00Z") == []
    assert len(c.issue_comments(9_000_001)) == 1
    nodes, cursor = c.answered_discussions(None)
    assert [n["number"] for n in nodes] == [9_000_001] and cursor is None
    assert c.discussion(9_000_001)["number"] == 9_000_001
    assert c.calls == 5
