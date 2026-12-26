"""``python -m corpus.status_check``: the daily look at the server's public status file (plan Task 5.2).

The bucket is ``FakeStore``; GitHub is the REST stand-in from ``test_publish`` behind the real ``GitHubIssues``,
so "one issue, updated, not a second one" is tested through the code that runs.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from test_publish import FakeSession, github

from corpus import status_check
from corpus.issues import status_body
from corpus.schema import Index, parse_index
from corpus.store import INDEX_KEY, FakeStore

NOW = datetime(2026, 12, 28, 8, 40, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "index_v1.json"
MAY, DECEMBER = "corpus-2026-05-14", "corpus-2026-12-24"


def index() -> Index:
    """Two published versions, May's (4,241) and December's (3,121)."""
    one = parse_index(FIXTURE.read_bytes()).versions[0]
    may = replace(one, seq=1, tag=MAY, date="2026-05-14", status="published", chunks=4241)
    return Index(1, [may, replace(may, seq=2, tag=DECEMBER, date="2026-12-24", chunks=3121)])


def live(**changes) -> dict:
    checked = (NOW - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"tag": DECEMBER, "points": 3121, "result": "ok: up to date", "checked_at": checked, **changes}


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def check(session: FakeSession, status: dict | None, *, changed_hours_ago: float = 100, idx: Index | None = None):
    changed = NOW - timedelta(hours=changed_hours_ago)
    return status_check.run(live=status, idx=idx or index(), index_changed=changed, now=NOW, gh=github(session))


def open_issues(session: FakeSession) -> list[dict]:
    return [i for i in session.issues if i["state"] == "open"]


def test_ok_opens_nothing():
    session = FakeSession()
    assert check(session, live()) == "ok"
    assert session.issues == []


def test_status_check_opens_issue_after_two_days():
    session = FakeSession()
    old = live(tag=MAY, points=4241)
    assert check(session, old, changed_hours_ago=47) == "waiting"
    assert session.issues == []
    assert check(session, old, changed_hours_ago=49) == "lagging"
    assert check(session, old, changed_hours_ago=73) == "lagging"
    (issue,) = session.issues  # updated, not a second one
    assert MAY in issue["body"] and DECEMBER in issue["body"]


def test_rolled_back_version_still_live_is_lagging():
    idx = index()
    idx.versions[1] = replace(idx.versions[1], status="rolled-back")
    assert check(FakeSession(), live(), idx=idx, changed_hours_ago=49) == "lagging"
    assert check(FakeSession(), live(tag=MAY, points=4241), idx=idx, changed_hours_ago=49) == "ok"


def test_wrong_point_count_opens_issue():
    session = FakeSession()
    assert check(session, live(points=17)) == "wrong-count"
    (issue,) = session.issues
    assert "17" in issue["body"] and "3121" in issue["body"]


# Every result the updater can write (infra, fastpilot-index-updater.sh, write_status), and what it means here.
RESULTS = {
    "ok": ["ok: up to date", "ok: installed", "ok: installed without a live copy"],
    "skipped": [
        "skipped: busy", "skipped: containers not healthy", "skipped: setup incomplete", "skipped: health not readable",
        "skipped: bucket not readable", "skipped: nothing published", "skipped: search index not readable",
        "skipped: low disk space", "skipped: low memory", "skipped: search check could not run",
        "skipped: could not copy the live index", "skipped: install undone", "skipped: interrupted",
    ],
    "blocked": ["blocked: backend too old", "blocked: settings"],
    "failed": [
        "failed: index not valid", "failed: version refused", "failed: rolled back", "failed: no live index",
        "failed: rollback failed", "failed: repair waiting", "failed: waiting for a newer version", "failed: unknown",
    ],
}  # fmt: skip


@pytest.mark.parametrize("tag", [DECEMBER, MAY, None])
@pytest.mark.parametrize(("state", "result"), [(s, r) for s, rs in RESULTS.items() if s != "ok" for r in rs])
def test_every_other_result_opens_issue_at_once(state: str, result: str, tag: str | None):
    """Whatever version is live. Points can be 0 here because nobody counted them, so they are not judged."""
    session = FakeSession()
    status = live(tag=tag, points=0, result=result)
    assert read((200, json.dumps(status).encode()))[0] == status  # the reader accepts it
    assert check(session, status, changed_hours_ago=5) == state
    assert result in session.issues[0]["body"]


@pytest.mark.parametrize("result", RESULTS["ok"])
def test_ok_results(result: str):
    assert check(FakeSession(), live(result=result)) == "ok"


def test_install_under_way_waits_and_a_cut_off_one_opens_issue():
    young, old = (live(tag=MAY, points=4241, result="installing", checked_at=ago(h)) for h in (1.4, 1.6))
    assert check(FakeSession(), young) == "waiting"
    session = FakeSession()
    assert check(session, old, changed_hours_ago=5) == "cut-off"
    assert len(session.issues) == 1


def test_failed_is_named_before_stale():
    assert check(FakeSession(), live(result="failed: rolled back", checked_at=ago(90))) == "failed"


def test_a_time_in_the_future_is_not_believed():
    """It would keep "stale" from ever being found."""
    assert check(FakeSession(), live(checked_at=ago(-0.5))) == "ok"
    assert check(FakeSession(), live(checked_at=ago(-2))) == "unreachable"


def test_a_different_problem_adds_a_comment():
    """GitHub sends no notice for an edited issue, so a change of problem is also a comment; a repeat is not."""
    session = FakeSession()
    check(session, live(tag=MAY, points=4241))
    check(session, live(tag=MAY, points=4241))
    assert session.comments == []
    check(session, live(tag=MAY, points=4241, result="failed: rollback failed"))
    ((number, text),) = session.comments
    assert number == session.issues[0]["number"] and "failed" in text
    assert len(session.issues) == 1 and "failed" in session.issues[0]["title"]


def test_server_that_stopped_checking_opens_issue():
    """Timer off or server broken: the file stays on "ok" for ever, so its age is what gives it away."""
    assert check(FakeSession(), live(checked_at=ago(49))) == "ok"  # one missed night is not a problem yet
    session = FakeSession()
    assert check(FakeSession(), live(checked_at=ago(49.9))) == "ok"
    assert check(FakeSession(), live(tag=None, checked_at=ago(51)), idx=Index(1, [])) == "stale"
    assert check(session, live(checked_at=ago(50.1))) == "stale"
    assert len(session.issues) == 1


def test_unreachable_opens_issue():
    session = FakeSession()
    assert check(session, None) == "unreachable"
    assert len(session.issues) == 1


def test_ok_closes_open_issue():
    session = FakeSession()
    check(session, None)
    assert check(session, live()) == "ok"
    assert open_issues(session) == []


def test_waiting_leaves_an_open_issue_open():
    """A new publish restarts the two days. That alone must not close an issue about a server that is behind."""
    session = FakeSession()
    old = live(tag=MAY, points=4241)
    check(session, old, changed_hours_ago=60)
    assert check(session, old, changed_hours_ago=2) == "waiting"
    assert len(open_issues(session)) == 1


def test_nothing_published_is_ok():
    assert check(FakeSession(), live(tag=None, points=0), idx=Index(1, [])) == "ok"


# --- the public file is read strictly: it comes from the internet ---


class Pieces(io.BytesIO):
    """A body that arrives in small pieces, as a chunked answer does."""

    def read(self, size: int = -1) -> bytes:
        return super().read(min(size, 40) if size > 0 else size)


class Site:
    """The live site: one answer per attempt (bytes and a status, or an exception)."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        code, body = answer
        response = requests.Response()
        response.status_code = code
        response.raw = Pieces(body)
        return response


def good() -> tuple[int, bytes]:
    return 200, json.dumps(live()).encode()


def read(*answers) -> tuple[dict | None, list[float], Site]:
    waits: list[float] = []
    site = Site(*answers)
    return status_check.read_status(session=site, sleep=waits.append), waits, site


def test_status_is_read_from_the_live_site():
    status, waits, site = read(good())
    assert status == live() and waits == []
    url, options = site.calls[0]
    assert url == "https://fastpilot.olaheavy.dev/app/static/corpus/status.json"
    assert options["allow_redirects"] is False and options["timeout"]


def test_one_bad_answer_is_tried_again():
    status, waits, _ = read(requests.ConnectionError("x"), good())
    assert status == live() and waits == [60]


@pytest.mark.parametrize(
    "bad",
    [
        (404, b"{}"),
        (302, b""),
        (200, b"<html>the app's own page</html>"),
        (200, b"[]"),
        (200, json.dumps(live()).encode() + b" " * 20_000),
        (200, b"[" * 9_999),
        (200, json.dumps(live(extra=1)).encode()),
        (200, json.dumps(live(tag="corpus-2026-12-24 @someone")).encode()),
        (200, json.dumps(live(points=True)).encode()),
        (200, json.dumps(live(points=-1)).encode()),
        (200, json.dumps(live(result="failed: see https://example.invalid")).encode()),
        (200, json.dumps(live(result="FAILED")).encode()),
        (200, json.dumps(live(checked_at="yesterday")).encode()),
        requests.Timeout("x"),
    ],
)
def test_unreachable_twice_is_unreachable(bad):
    assert read(bad, bad)[0] is None


def test_missing_live_version_is_readable():
    status, _, _ = read((200, json.dumps(live(tag=None, points=0, result="failed: no live index")).encode()))
    assert status["tag"] is None


def test_issue_body_shows_only_checked_values():
    bad = {"tag": "@someone", "points": "x", "result": "<b>", "checked_at": "?"}
    body = status_body("lagging", live=bad, newest=None)
    assert "@someone" not in body and "<b>" not in body and "?" not in body


# --- the command ---


@pytest.fixture
def wired(monkeypatch):
    store, session = FakeStore(), FakeSession()
    session.runs = ["2026-12-24T20:02:30Z"]
    store.put(INDEX_KEY, index().to_json(), modified=NOW - timedelta(hours=49))
    monkeypatch.setattr(status_check, "open_store", lambda: store)
    monkeypatch.setattr(status_check.GitHubIssues, "from_env", classmethod(lambda cls: github(session)))
    monkeypatch.setattr(status_check, "_now", lambda: NOW)
    monkeypatch.setattr(status_check, "read_status", lambda: live(tag=MAY, points=4241))
    return store, session


def test_command_uses_the_time_the_index_last_changed(wired, capsys):
    assert status_check.main() == 0  # the issue is the alarm; a red run as well would be a second one
    assert capsys.readouterr().out == "corpus status: lagging\nmonthly refresh: ok\n"
    assert len(wired[1].issues) == 1


def test_command_reports_a_live_problem_before_it_looks_at_the_refresh(wired, monkeypatch, capsys):
    def broken(self, workflow, since):
        raise requests.HTTPError("403 for https://api.github.com/secret")

    monkeypatch.setattr(status_check.GitHubIssues, "run_started_since", broken)
    assert status_check.main() == 1  # the check could not be made, so GitHub sends its email
    out = capsys.readouterr()
    assert out.out == "corpus status: lagging\n" and "secret" not in out.err
    assert len(wired[1].issues) == 1


def test_command_fails_when_the_bucket_cannot_be_read(wired, monkeypatch, capsys):
    def broken():
        raise RuntimeError("https://secret-account.example")

    monkeypatch.setattr(status_check, "open_store", broken)
    assert status_check.main() == 1
    out = capsys.readouterr()
    assert "RuntimeError" in out.err and "secret-account" not in out.err + out.out


def test_command_fails_when_the_index_is_missing(wired, capsys):
    wired[0].objects.clear()
    wired[0]._modified.clear()
    assert status_check.main() == 1
    assert wired[1].issues == []


# --- the monthly refresh started (#157) ---


def at(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("now", "due"),
    [
        ("2027-01-02 08:40", "2026-12-02 04:17"),  # due this morning: still inside its day of grace
        ("2027-01-03 04:16", "2026-12-02 04:17"),
        ("2027-01-03 04:17", "2027-01-02 04:17"),
        ("2027-01-03 08:40", "2027-01-02 04:17"),
        ("2027-02-01 08:40", "2027-01-02 04:17"),
        ("2027-03-01 08:40", "2027-02-02 04:17"),  # the day before is 28 February
        ("2027-03-31 08:40", "2027-03-02 04:17"),
    ],
)
def test_when_the_refresh_was_last_due(now: str, due: str):
    assert status_check.last_due(at(now)) == at(due)


def test_a_dropped_refresh_is_reported_the_next_day_and_closed_once_one_runs():
    session = FakeSession()
    session.runs = ["2026-12-24T20:02:30Z"]
    assert status_check.check_refresh(now=at("2027-01-02 08:40"), gh=github(session)) == "ok"
    assert session.issues == []
    for day in ("2027-01-03 08:40", "2027-01-04 08:40"):
        assert status_check.check_refresh(now=at(day), gh=github(session)) == "missing"
    (issue,) = open_issues(session)  # one issue, not one a day
    assert "02 January 2027 at 04:17 UTC" in issue["body"]
    session.runs.append("2027-01-04T10:00:00Z")  # started by hand
    assert status_check.check_refresh(now=at("2027-01-05 08:40"), gh=github(session)) == "ok"
    assert open_issues(session) == []


def test_the_two_issues_do_not_touch_each_other():
    session = FakeSession()
    check(session, live(points=17))
    status_check.check_refresh(now=at("2027-01-03 08:40"), gh=github(session))
    assert len(open_issues(session)) == 2
    assert check(session, live()) == "ok"
    (left,) = open_issues(session)
    assert "did not start" in left["title"]
