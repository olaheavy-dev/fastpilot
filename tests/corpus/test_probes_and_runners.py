"""Freshness probes and the small helpers of the by-hand evaluation scripts (all synthetic)."""

from __future__ import annotations

import json

import pytest

from corpus import probes
from evaluations import run_agent, run_rag
from evaluations.run_agent import AgentResult, TaskResult
from evaluations.run_rag import QScore, RagResult

PAGES = [{"file_path": f"official_docs::p{n}/index.md", "title": f"Topic {n}"} for n in range(1, 9)]


def test_make_probes_takes_n_pages_in_order_one_per_path():
    found = probes.make_probes([*PAGES, PAGES[0]], n=3)
    assert [p["file_path"] for p in found] == [p["file_path"] for p in PAGES[:3]]
    assert "Topic 1" in found[0]["question"]
    assert len(probes.make_probes(PAGES)) == probes.DEFAULT_PROBES


def test_make_probes_skips_pages_without_a_title_or_path():
    assert probes.make_probes([{"file_path": "a"}, {"title": "t"}, {"file_path": "", "title": "t"}]) == []


def test_score_records_found_and_rank_without_any_text():
    asked = probes.make_probes(PAGES, n=3)
    answers = {
        asked[0]["question"]: [PAGES[0]["file_path"]],
        asked[1]["question"]: ["x", PAGES[1]["file_path"]],
        asked[2]["question"]: ["x", "y"],
    }
    result = probes.score(asked, lambda q: answers[q])
    assert result["asked"] == 3 and result["found"] == 2
    assert [r["rank"] for r in result["results"]] == [1, 2, None]
    assert "Topic" not in json.dumps(result)


def test_a_probe_only_counts_inside_the_top_n():
    asked = probes.make_probes(PAGES, n=1)
    result = probes.score(asked, lambda q: ["x"] * 10 + [PAGES[0]["file_path"]])
    assert result["found"] == 0


def test_rag_aggregate_and_agent_rates():
    result = RagResult({"q1": QScore(1.0, 0.8, 0.5), "q2": QScore(0.5, 1.0, 0.5)}, "c")
    assert run_rag.aggregate(result) == {"faithfulness": 0.75, "answer_coverage": 0.9, "completeness": 0.5}
    agent = AgentResult(
        {"a": TaskResult(True, True, 1), "b": TaskResult(True, False, 2), "c": TaskResult(False, False, 3)}
    )
    assert run_agent.success_rates(agent) == {
        "success_with_correction": 0.667, "success_first_attempt_only": 0.333, "self_correction_delta": 0.333,
    }
    run_rag.NoBudget().charge(model_calls=10**6)  # never raises


class _Response:
    def __init__(self, payload=None, lines=()):
        self.payload, self.lines = payload, list(lines)

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload

    def iter_lines(self, decode_unicode=False):
        return iter(self.lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def test_the_http_helpers_post_json_and_read_the_stream(monkeypatch):
    seen = {}

    def fake_post(url, json=None, timeout=None, stream=False):
        seen[url] = (json, stream)
        return _Response({"answer": "a"}, ["event: done", 'data: {"success": true}'])

    monkeypatch.setattr("requests.post", fake_post)
    assert run_rag.http_post("http://x/query", {"query": "q"}) == {"answer": "a"}
    assert list(run_agent.http_stream("http://x/agent/stream", {"task": "t"}))[0] == "event: done"
    assert seen["http://x/query"] == ({"query": "q"}, False) and seen["http://x/agent/stream"][1] is True


def test_the_default_judge_and_coverage_wrap_the_instruments(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        "evaluations.instruments.decomposed_judge.judge_answer",
        lambda version, q, a, r, c, call=None, judge_model=None: calls.setdefault("judge", (version, judge_model, call))
        or {},
    )
    attempts: list[int] = []
    judge = run_rag._default_judge("model-x", lambda: attempts.append(1))
    judge("q", "a", "r", ["c"])
    version, model, call = calls["judge"]
    assert (version, model) == ("v3", "model-x")
    sent: list[tuple] = []

    def fake_judge(prompt, model, schema, on_attempt=None):
        on_attempt()
        sent.append((prompt, model, schema))
        return {}

    monkeypatch.setattr("evaluations.instruments.eval_common.call_judge_json", fake_judge)
    call("p", {"type": "object"})
    # the judge's requests go through the attempt hook
    assert sent == [("p", "model-x", {"type": "object"})] and attempts == [1]

    monkeypatch.setattr("evaluations.instruments.eval_common.voyage_client", lambda: "client")
    monkeypatch.setattr(
        "evaluations.instruments.semantic_metrics.greedy_match_fraction", lambda client, sents, ctx, t: (0.75, 1)
    )
    assert run_rag._default_coverage()("A reference sentence that is long enough.", ["c"]) == pytest.approx(0.75)
