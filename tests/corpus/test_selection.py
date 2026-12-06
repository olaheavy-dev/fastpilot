"""Which threads are kept: eligibility, scores and the all-time / recent / fill picks (synthetic threads only)."""

from __future__ import annotations

from datetime import timedelta

from github_fakes import NOW, comment, discussion, issue

from corpus import selection
from corpus.selection import (
    eligible_discussion,
    eligible_issue,
    score_discussion,
    score_issue,
    select,
    thread_id,
)


def pick(candidates, *, all_time=100, recent=100, pinned=frozenset(), score=score_issue):
    return select(
        candidates,
        score=score,
        all_time=all_time,
        recent=recent,
        recent_days=365,
        now=NOW,
        pinned=set(pinned),
    )


def reasons(chosen):
    out: dict[str, int] = {}
    for item in chosen:
        out[item["reason"]] = out.get(item["reason"], 0) + 1
    return out


def test_select_fills_shortfall_from_all_time():
    old = [issue(n, comments=500 - n, closed_days_ago=800) for n in range(170)]  # strong, but outside the window
    fresh = [issue(1000 + n, comments=1, closed_days_ago=20) for n in range(30)]  # only 30 recent
    chosen = pick(old + fresh)
    assert len(chosen) == 200
    assert reasons(chosen) == {"all-time": 100, "recent": 30, "fill": 70}
    assert len({thread_id(c) for c in chosen}) == 200  # nobody twice


def test_select_never_raises_when_there_are_too_few():
    assert pick([]) == []
    few = [issue(n) for n in range(5)]
    assert len(pick(few)) == 5


def test_select_takes_the_best_recent_ones_not_already_chosen():
    strong_recent = [issue(n, comments=300 - n, closed_days_ago=30) for n in range(3)]
    weak_recent = [issue(100 + n, comments=1 + n, closed_days_ago=30) for n in range(5)]
    chosen = pick(strong_recent + weak_recent, all_time=3, recent=2)
    by_reason = {r: {thread_id(c) for c in chosen if c["reason"] == r} for r in reasons(chosen)}
    assert by_reason["all-time"] == {thread_id(i) for i in strong_recent}
    assert by_reason["recent"] == {thread_id(weak_recent[4]), thread_id(weak_recent[3])}


def test_the_window_is_365_days():
    inside = issue(1, closed_days_ago=364)
    outside = issue(2, closed_days_ago=366)
    chosen = pick([inside, outside], all_time=0, recent=5)
    assert {thread_id(c): c["reason"] for c in chosen} == {thread_id(inside): "recent", thread_id(outside): "fill"}


def test_pinned_threads_always_selected():
    weak = issue(1, comments=0, closed_days_ago=900)
    others = [issue(10 + n, comments=50 + n) for n in range(10)]
    chosen = pick(others + [weak], all_time=3, recent=2, pinned={thread_id(weak)})
    pinned = [c for c in chosen if c["reason"] == "pinned"]
    assert [thread_id(c) for c in pinned] == [thread_id(weak)]
    assert len(chosen) == 3 + 2  # pinned are counted within the totals (spec: "counted within the totals")
    assert reasons(chosen) == {"pinned": 1, "all-time": 2, "recent": 2}
    assert "reason" not in weak  # the caller's dict is not changed


def test_totals_equal_the_targets_with_pinned_present():
    old = [issue(n, comments=500 - n, closed_days_ago=800) for n in range(150)]
    fresh = [issue(1000 + n, comments=1, closed_days_ago=20) for n in range(150)]
    pinned = {thread_id(old[-1]), thread_id(old[-2]), thread_id(fresh[-1])}  # weak ones, all pinned
    chosen = pick(old + fresh, pinned=pinned)
    assert len(chosen) == 200 and len({thread_id(c) for c in chosen}) == 200
    assert reasons(chosen) == {"pinned": 3, "all-time": 97, "recent": 100}


def test_more_pinned_than_the_all_time_target_leaves_no_all_time_slot():
    old = [issue(n, comments=500 - n, closed_days_ago=800) for n in range(10)]
    chosen = pick(old, all_time=2, recent=0, pinned={thread_id(c) for c in old[:3]})
    assert reasons(chosen) == {"pinned": 3}


def test_pinned_that_is_not_among_the_candidates_is_simply_absent():
    assert pick([issue(1)], pinned={"123"}) == [{**issue(1), "reason": "all-time"}]


def test_issue_needs_closed_label_and_maintainer_reply():
    base = issue(1, labels=("question",))
    assert eligible_issue(base, [comment("MEMBER")])
    assert eligible_issue(base, [comment("OWNER")]) and eligible_issue(base, [comment("COLLABORATOR")])
    assert not eligible_issue(base, [comment("CONTRIBUTOR")])  # a contributor's reply does not count
    assert not eligible_issue(base, [comment("NONE", "Me too")])
    assert not eligible_issue(base, [])
    assert not eligible_issue({**base, "state": "open"}, [comment("MEMBER")])
    assert not eligible_issue(issue(2, labels=("enhancement",)), [comment("MEMBER")])
    assert not eligible_issue(issue(3, pr=True), [comment("MEMBER")])
    assert not eligible_issue(issue(4, body="short"), [comment("MEMBER")])


def test_a_linked_fix_counts_instead_of_a_maintainer_reply():
    fixed = [comment("CONTRIBUTOR", "Fixed in #12345, released today.")]
    assert eligible_issue(issue(1), fixed)
    assert eligible_issue(issue(1), [comment("NONE", "fixed by https://github.com/fastapi/fastapi/pull/99")])
    assert not eligible_issue(issue(1), [comment("CONTRIBUTOR", "I fixed it in my fork")])


def test_discussion_answer_must_be_from_maintainer():
    _, self_answered = discussion(1, votes=50, answer_votes=50, association="NONE")
    assert not eligible_discussion(self_answered)
    _, contributor = discussion(2, association="CONTRIBUTOR")
    assert not eligible_discussion(contributor)
    for association in ("MEMBER", "OWNER", "COLLABORATOR"):
        assert eligible_discussion(discussion(3, association=association)[1])


def test_unanswered_discussion_never_selected():
    _, unanswered = discussion(1, votes=500, association=None)
    assert not eligible_discussion(unanswered)
    assert not eligible_discussion({"number": 2})


def test_long_argument_thread_ranks_below_well_received_answer():
    argument = issue(1, comments=60, reactions=0, labels=("question",))  # a long argument, nobody liked it
    well_received = issue(2, comments=6, reactions=30, labels=("question", "answered"))
    assert score_issue(well_received) > score_issue(argument)
    long_talk = discussion(3, votes=3, answer_votes=0, comments=100)[1]
    good_answer = discussion(4, votes=30, answer_votes=25, comments=6)[1]
    assert score_discussion(good_answer) > score_discussion(long_talk)


def test_score_formulas():
    i = issue(1, comments=10, reactions=7, labels=("answered", "confirmed", "bug"))
    i["reactions"].update({"heart": 2, "hooray": 1, "rocket": 3, "-1": 99, "confused": 99})
    assert score_issue(i) == 7 + 2 + 1 + 3 + 5 * 2 + 0.5 * 10
    d = discussion(1, votes=4, answer_votes=6, comments=8)[1]
    assert score_discussion(d) == 4 + 6 + 0.5 * 8
    assert score_issue({}) == 0 and score_discussion({}) == 0


def test_thread_time_prefers_when_it_was_resolved():
    assert selection.thread_time({"closed_at": "2026-01-02T03:04:05Z"}).year == 2026
    answered = {"answer": {"createdAt": "2026-02-01T00:00:00Z"}, "createdAt": "2020-01-01T00:00:00Z"}
    assert selection.thread_time(answered).year == 2026
    assert selection.thread_time({"created_at": "bad"}) is None
    assert selection.thread_time({}) is None
    cutoff_item = {"closed_at": (NOW - timedelta(days=1)).isoformat()}
    assert selection.thread_time(cutoff_item) is not None
