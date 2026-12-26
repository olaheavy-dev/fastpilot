"""``python -m tools.answer_check``: the daily question to the live site (#160).

``ask`` drives a browser, so it is tested in ``test_visual.py`` (marker ``visual``) against the stub backend. Here: what
is done with its answer, through the real ``GitHubIssues`` over the REST stand-in from ``tests/corpus/test_publish.py``.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "corpus"))
from test_publish import FakeSession  # noqa: E402

from corpus.issues import GitHubIssues  # noqa: E402
from tools import answer_check  # noqa: E402


def check(session: FakeSession, *states: str) -> tuple[str, list[float]]:
    left, waits = list(states), []
    gh = GitHubIssues("olaheavy-dev/fastpilot", "token", session=session, label=answer_check.LABEL)
    state = answer_check.run(gh=gh, ask=lambda: left.pop(0), sleep=waits.append)
    assert left == []  # every state given was asked for, and no more
    return state, waits


def test_a_good_answer_asks_once_and_opens_nothing():
    session = FakeSession()
    assert check(session, "ok") == ("ok", [])
    assert session.issues == []


def test_one_bad_try_is_not_an_alarm():
    session = FakeSession()
    assert check(session, "failed", "ok") == ("ok", [300])
    assert session.issues == []


@pytest.mark.parametrize("state", ["failed", "no-answer", "no-sources", "page"])
def test_two_bad_tries_open_one_issue_that_a_good_answer_closes(state: str):
    session = FakeSession()
    for _ in range(2):
        assert check(session, "page", state) == (state, [300])
    (issue,) = session.issues  # updated, not a second one
    assert issue["labels"] == ["live-site"] and issue["title"].startswith("Live site: ")
    check(session, "ok")
    assert issue["state"] == "closed"


def test_a_used_up_question_limit_changes_nothing():
    session = FakeSession()
    check(session, "failed", "failed")
    assert check(session, "limited") == ("limited", [])
    assert session.issues[0]["state"] == "open"


def test_it_leaves_the_corpus_issues_alone():
    session = FakeSession()
    GitHubIssues("olaheavy-dev/fastpilot", "token", session=session).upsert("status", "live", "Live corpus: x", "x")
    check(session, "ok")
    assert session.issues[0]["state"] == "open"


def test_the_texts_it_looks_for_are_the_ones_the_site_shows():
    import styles

    from app.main import _limit_message

    assert styles.ANSWER_FAILED.startswith(answer_check.FAILED)
    assert answer_check.LIMITED in inspect.getsource(_limit_message)
    page = (Path(__file__).parents[1] / "frontend" / "app.py").read_text(encoding="utf-8")
    for shown in ('"Semantic Cache"', '/ 1000:.1f}s"', '} sources"', '" · ".join(cap)'):
        assert shown in page
    assert answer_check._FINISHED.match("12.5s · 10 sources") and answer_check._FINISHED.match("0.9s")
    assert not answer_check._FINISHED.match("10 sources")  # what a failed answer shows


def test_command(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(answer_check, "run", lambda gh: "failed" if gh.label == "live-site" else "wrong label")
    assert answer_check.main() == 0  # the issue is the alarm
    assert capsys.readouterr().out == "live answer: failed\n"


def test_command_fails_without_naming_the_error(monkeypatch, capsys):
    def broken(gh):
        raise RuntimeError("https://secret.example")

    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(answer_check, "run", broken)
    assert answer_check.main() == 1
    assert capsys.readouterr().err == "answer check failed: RuntimeError\n"
