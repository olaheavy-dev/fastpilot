"""The evaluation instruments (decomposed judge, semantic metrics, shared helpers), with fake model calls."""

from __future__ import annotations

import json
import sys
import types
from types import SimpleNamespace

import pytest

from app.config import get_settings
from evaluations.instruments import decomposed_judge as dj
from evaluations.instruments import eval_common as ec
from evaluations.instruments import semantic_metrics as sm


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dj, "PAUSE", 0.0)
    monkeypatch.setattr(ec.time, "sleep", lambda *_: None)


def _scripted_call(responses: list):
    prompts: list[str] = []
    queue = list(responses)

    def call(prompt: str):
        prompts.append(prompt)
        return queue.pop(0)

    call.prompts = prompts  # type: ignore[attr-defined]
    return call


V3_RESPONSES = [
    {"claims": ["a", "b", "c", "d"]},
    {
        "verifications": [
            {"verdict": "supported"},
            {"verdict": "Supported"},
            {"verdict": "supported"},
            {"verdict": "unsupported"},
        ]
    },
    {"criteria": ["x", "y"]},
    {"checks": [{"satisfied": True}, {"satisfied": False}]},
]


# --- the judge model is a setting -------------------------------------------
def test_judge_model_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert get_settings().judge_model == "gemini-3.8-flash"
    monkeypatch.setattr(get_settings(), "judge_model", "gemini-test-judge")
    out = dj.judge_answer("v3", "q", "ans", "ref", ["ctx"], call=_scripted_call(list(V3_RESPONSES)))
    assert out["judge_model"] == "gemini-test-judge"


def test_explicit_judge_model_wins_and_is_recorded_everywhere() -> None:
    v1 = dj.judge_answer("v1", "q", "a", "r", ["c"], call=_scripted_call([{"faithfulness": 5}]), judge_model="m1")
    assert v1["judge_model"] == "m1"
    call = _scripted_call([{"contexts": []}, {"criteria": []}])
    assert dj.judge_retrieval("q", "r", ["c"], call=call, judge_model="m2")["judge_model"] == "m2"


def test_default_call_uses_the_judge_model(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_gemini(prompt: str, model: str, **_):
        seen.append(model)
        return {"faithfulness": 4, "completeness": 4}

    monkeypatch.setattr(ec, "call_gemini_json", fake_gemini)
    dj.judge_answer("v1", "q", "a", "r", ["c"], judge_model="gemini-x")
    assert seen == ["gemini-x"]


# --- decomposed judge --------------------------------------------------------
def test_judge_v1_holistic_is_normalised() -> None:
    out = dj.judge_answer(
        "v1", "q", "a", "r", ["c"], call=_scripted_call([{"faithfulness": 4, "completeness": 5}]), judge_model="m"
    )
    assert (out["faithfulness"], out["completeness"]) == (0.8, 1.0)


def test_judge_v3_scores_claims_and_criteria() -> None:
    call = _scripted_call(list(V3_RESPONSES))
    out = dj.judge_answer("v3", "q", "ans", "ref", ["c1", "c2"], call=call, judge_model="m")
    assert out["faithfulness"] == 0.75
    assert out["completeness"] == 0.5
    assert out["detail"]["n_claims"] == 4 and out["detail"]["n_supported"] == 3
    assert "15-30 atomic claims" in call.prompts[0]  # v3 adds the calibration guidance


def test_judge_v2_uses_the_strict_verbatim_rule() -> None:
    call = _scripted_call(list(V3_RESPONSES))
    dj.judge_answer("v2", "q", "ans", "ref", ["c"], call=call, judge_model="m")
    assert "verbatim quote" in call.prompts[1]


def test_judge_with_no_claims_or_criteria_scores_zero() -> None:
    call = _scripted_call(
        [
            [],
            [],
        ]
    )
    out = dj.judge_answer("v3", "q", "a", "r", ["c"], call=call, judge_model="m")
    assert (out["faithfulness"], out["completeness"]) == (0.0, 0.0)


def test_as_list_tolerates_bare_arrays_and_junk() -> None:
    assert dj._as_list({"k": [1]}, "k") == [1]
    assert dj._as_list({"k": "no"}, "k") == []
    assert dj._as_list([1, 2], "k") == [1, 2]
    assert dj._as_list(None, "k") == []


def test_judge_retrieval_average_precision_and_recall() -> None:
    call = _scripted_call(
        [
            {
                "contexts": [
                    {"rank": 1, "relevant": True},
                    {"rank": 2, "relevant": False},
                    {"rank": 3, "relevant": True},
                ]
            },
            {"criteria": ["p", "q"]},
            {"attributions": [{"attributed": True}, {"attributed": False}]},
        ]
    )
    out = dj.judge_retrieval("q", "r", ["a", "b", "c"], call=call, judge_model="m")
    assert out["contextual_precision_ap"] == round((1 / 1 + 2 / 3) / 2, 3)
    assert out["contextual_recall"] == 0.5
    assert out["detail"]["precision_flags"] == [1, 0, 1]


def test_judge_retrieval_without_reference_claims() -> None:
    out = dj.judge_retrieval(
        "q", "r", ["a"], call=_scripted_call([{"contexts": []}, {"criteria": []}]), judge_model="m"
    )
    assert out["contextual_precision_ap"] == 0.0 and out["contextual_recall"] == 0.0


def test_prompts_contain_their_inputs() -> None:
    assert "QUESTION" in dj.prompt_holistic("q", "a", "r", ["c"])
    assert "1. one" in dj.prompt_check_criteria(["one"], "ans")
    assert "[CONTEXT 1]" in dj.prompt_retrieval_precision("q", "r", ["c"])
    assert "REFERENCE CLAIMS" in dj.prompt_retrieval_recall(["x"], ["c"])


# --- semantic metrics --------------------------------------------------------
class FakeVoyage:
    """Scores 0.9 when the query's first word appears in the document, else 0.1."""

    def rerank(self, query: str, documents: list[str], model: str, top_k):
        word = query.split()[0]
        scored = [SimpleNamespace(index=i, relevance_score=0.9 if word in d else 0.1) for i, d in enumerate(documents)]
        scored.sort(key=lambda r: -r.relevance_score)
        return SimpleNamespace(results=scored if top_k is None else scored[:top_k])


def test_metric_helpers() -> None:
    assert sm.weighted_precision([]) == 0.0
    assert sm.weighted_precision([1.0, 0.0]) == pytest.approx(1 / 1.5)
    assert sm.dcg([]) == 0.0
    assert sm.ndcg([0.0, 0.0]) == 0.0
    assert sm.ndcg([0.0, 2.0]) < 1.0 and sm.ndcg([2.0, 0.0]) == 1.0
    assert sm.mrr([0.0, 1.0]) == 0.5 and sm.mrr([0.0]) == 0.0


def test_greedy_match_fraction() -> None:
    client = FakeVoyage()
    frac, hit = sm.greedy_match_fraction(client, ["alpha one", "beta two"], ["alpha doc"], 0.5)
    assert (frac, hit) == (0.5, 1)
    assert sm.greedy_match_fraction(client, [], ["x"], 0.5) == (0.0, 0)
    assert sm.greedy_match_fraction(client, ["x"], [], 0.5) == (0.0, 0)


def test_evaluate_question_and_aggregate() -> None:
    metrics = sm.evaluate_question(
        FakeVoyage(),
        question="alpha question",
        reference_answer="Alpha is the first letter of the alphabet. Beta is the second letter.",
        reference_contexts=["alpha reference"],
        retrieved_contexts=["alpha context", "gamma context"],
        test_meta={"expected_file": "docs/alpha.md", "expected_sources": ["docs"]},
        retrieved_metadata=[{"file_path": "docs/alpha.md", "source": "docs"}, {}],
        threshold=0.5,
        k=10,
    )
    assert metrics["contextual_recall"] == 1.0
    assert metrics["expected_file_hit"] is True and metrics["expected_source_recall"] == 1.0
    assert metrics["n_answer_sentences"] == 2
    no_meta = sm.evaluate_question(FakeVoyage(), "alpha q", "", [], ["alpha c"], {}, [{}], 0.5, 10)
    assert no_meta["expected_file_hit"] is None and no_meta["graded_relevance"] == [0.0]

    per_q = [{"metrics": {"answer_coverage": 0.5}}, {"metrics": {"answer_coverage": 1.0}}, {"metrics": {}}]
    assert sm.aggregate(per_q, "answer_coverage")["mean"] == 0.75
    assert sm.aggregate([], "answer_coverage") == {"mean": 0.0, "std": 0.0}


def test_expected_file_without_a_path_is_unknown() -> None:
    m = sm.evaluate_question(FakeVoyage(), "alpha", "", [], ["alpha"], {"expected_file": "none"}, [{}], 0.5, 10)
    assert m["expected_file_hit"] is None


@pytest.mark.parametrize(
    ("expected", "retrieved", "hit"),
    [
        ("backend/app/core/config.py", "backend/app/core/config.py", True),
        ("backend/app/core/config.py", "full-stack-fastapi-template/backend/app/core/config.py", True),
        ("tutorial/security/simple-oauth2/index.md", "official_docs::tutorial/security/simple-oauth2/index.md", True),
        ("Backend/App/Core/Config.py", "backend/app/core/config.py", True),
        ("backend/app/core/config.py", "backend/app/tests/config.py", False),
        ("backend/app/core/config.py", "backend/app/core/myconfig.py", False),
        ("tutorial/security/index.md", "tutorial/index.md", False),
    ],
)
def test_expected_file_hit_matches_whole_paths(expected: str, retrieved: str, hit: bool) -> None:
    m = sm.evaluate_question(
        FakeVoyage(), "alpha", "", [], ["alpha"], {"expected_file": expected}, [{"file_path": retrieved}], 0.5, 10
    )
    assert m["expected_file_hit"] is hit


# --- shared helpers ----------------------------------------------------------
def test_split_sentences_keeps_code_blocks_whole() -> None:
    text = "First sentence is long enough. Second one is also long.\n\n```py\nx = 1\n```\n\nok"
    parts = ec.split_sentences(text)
    assert parts[0] == "First sentence is long enough."
    assert any(p.startswith("```py") for p in parts)
    assert "ok" not in parts
    assert ec.split_sentences("") == []


def test_reader_helpers() -> None:
    assert ec.question_text({"user_input": "u", "question": "q"}) == "u"
    assert ec.question_text({"question": "q"}) == "q"
    assert ec.context_strings([]) == []
    assert ec.context_strings([{"content": "a"}, {}]) == ["a", ""]
    assert ec.context_strings(["a"]) == ["a"]


def test_rerank_helpers() -> None:
    client = FakeVoyage()
    assert ec.rerank_scores(client, "alpha", []) == []
    assert ec.rerank_scores(client, "alpha", ["alpha", "beta"]) == [0.9, 0.1]
    assert ec.best_match_score(client, "alpha", ["beta", "alpha"]) == (0.9, 1)
    assert ec.best_match_score(client, "alpha", []) == (0.0, -1)
    empty = SimpleNamespace(rerank=lambda **_: SimpleNamespace(results=[]))
    assert ec.best_match_score(empty, "a", ["x"]) == (0.0, -1)


def test_repair_json_fixes_trailing_commas_quotes_and_wrapping() -> None:
    assert json.loads(ec.repair_json('noise {"a": [1, 2,],} trailing')) == {"a": [1, 2]}
    assert json.loads(ec.repair_json("{“a”: 1}")) == {"a": 1}
    assert ec._parse_json('{"a": 1}') == {"a": 1}
    assert ec._parse_json('x {"a": 1,}') == {"a": 1}


def test_load_environment_reports_missing_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOME_MISSING_KEY", raising=False)
    with pytest.raises(SystemExit, match="SOME_MISSING_KEY"):
        ec.load_environment(require=["SOME_MISSING_KEY"])
    monkeypatch.setenv("SOME_PRESENT_KEY", "x")
    ec.load_environment(require=["SOME_PRESENT_KEY"])


def test_write_json(tmp_path) -> None:
    ec.write_json(tmp_path / "sub" / "out.json", {"a": 1})
    assert json.loads((tmp_path / "sub" / "out.json").read_text()) == {"a": 1}


def test_voyage_client_uses_the_environment_key(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict] = []
    fake = types.ModuleType("voyageai")
    fake.Client = lambda **kwargs: created.append(kwargs) or "client"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "voyageai", fake)
    monkeypatch.setenv("VOYAGE_API_KEY", "k")
    assert ec.voyage_client() == "client" and created[0]["api_key"] == "k"
    assert ec.voyage_client("given") == "client" and created[1]["api_key"] == "given"


def test_voyage_client_sets_a_short_request_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # A timeout is retried: with the library's 600 s default, one hung rerank could hold the stage about an hour.
    import voyageai

    monkeypatch.setenv("VOYAGE_API_KEY", "k")
    client = ec.voyage_client()
    assert isinstance(client, voyageai.Client)
    assert client._params["request_timeout"] == ec.VOYAGE_TIMEOUT_S == 30


def _flaky_rerank(monkeypatch: pytest.MonkeyPatch, failures: int) -> list[int]:
    """Make the real voyageai client's rerank request fail with a 503 ``failures`` times, then answer (no network)."""
    import voyageai
    from voyageai.error import ServiceUnavailableError

    calls: list[int] = []

    def create(**_kwargs):
        calls.append(1)
        if len(calls) <= failures:
            raise ServiceUnavailableError("The server is overloaded or not ready yet.")
        # the shape RerankingObject reads from a real reply
        hit = SimpleNamespace(index=0, relevance_score=0.9)
        return SimpleNamespace(data=[hit], usage=SimpleNamespace(total_tokens=3))

    monkeypatch.setattr(voyageai.Reranking, "create", create)
    monkeypatch.setattr("time.sleep", lambda _s: None)  # tenacity's backoff waits
    monkeypatch.setenv("VOYAGE_API_KEY", "k")
    return calls


def test_voyage_client_retries_a_brief_overload(monkeypatch: pytest.MonkeyPatch) -> None:
    # #121: a 503 from Voyage during coverage scoring failed the whole evaluate stage.
    calls = _flaky_rerank(monkeypatch, failures=5)
    assert ec.best_match_score(ec.voyage_client(), "q", ["d"]) == (0.9, 0)
    assert len(calls) == ec.VOYAGE_ATTEMPTS == 6


def test_voyage_client_gives_up_after_its_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    from voyageai.error import ServiceUnavailableError

    calls = _flaky_rerank(monkeypatch, failures=99)
    with pytest.raises(ServiceUnavailableError):
        ec.best_match_score(ec.voyage_client(), "q", ["d"])
    assert len(calls) == ec.VOYAGE_ATTEMPTS


# --- Gemini call: retry, backoff, repair (fake generator, no network) --------
def _install_fake_generator(monkeypatch: pytest.MonkeyPatch, outcomes: list) -> list:
    made: list[dict] = []

    class FakeGenerator:
        def __init__(self, model: str, generation_kwargs: dict, **extra):
            made.append({"model": model, "kwargs": generation_kwargs, "extra": extra})

        def run(self, messages):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return {"replies": [SimpleNamespace(text=outcome)]}

    mod = types.ModuleType("haystack_integrations.components.generators.google_genai")
    mod.GoogleGenAIChatGenerator = FakeGenerator  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "haystack_integrations.components.generators.google_genai", mod)
    return made


def test_call_gemini_json_returns_parsed_json_and_passes_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    made = _install_fake_generator(monkeypatch, ['{"ok": true}'])
    assert ec.call_gemini_json("p", "gemini-z") == {"ok": True}
    assert made[0]["model"] == "gemini-z" and made[0]["kwargs"]["temperature"] == 0.1


def test_call_gemini_json_thinking_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    made = _install_fake_generator(monkeypatch, ['{"ok": 1}'])
    ec.call_gemini_json("p", "m", use_thinking=True)
    assert made[0]["kwargs"]["thinking_config"] == {"thinking_budget": 10000}


def test_call_gemini_json_retries_bad_json_then_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_generator(monkeypatch, ["not json", '{"ok": 1}'])
    assert ec.call_gemini_json("p", "m") == {"ok": 1}
    _install_fake_generator(monkeypatch, ["not json", "still not"])
    with pytest.raises(json.JSONDecodeError):
        ec.call_gemini_json("p", "m", max_retries=2)


def test_call_gemini_json_backs_off_on_rate_limit_and_retries_other_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(ec.time, "sleep", waits.append)
    _install_fake_generator(monkeypatch, [RuntimeError("429 retry in 3.0s"), RuntimeError("boom"), '{"ok": 1}'])
    assert ec.call_gemini_json("p", "m") == {"ok": 1}
    assert waits == [5.0, 5]
    _install_fake_generator(monkeypatch, [RuntimeError("RESOURCE_EXHAUSTED"), '{"ok": 1}'])
    waits.clear()
    ec.call_gemini_json("p", "m")
    assert waits == [30]
    _install_fake_generator(monkeypatch, [RuntimeError("down"), RuntimeError("down")])
    with pytest.raises(RuntimeError, match="down"):
        ec.call_gemini_json("p", "m", max_retries=2)


@pytest.mark.live
def test_live_judge_answers_with_the_configured_model() -> None:
    ec.load_environment(require=["GOOGLE_API_KEY"])
    out = dj.judge_answer("v1", "What is FastAPI?", "A web framework.", "A Python framework.", ["FastAPI is one."])
    assert out["judge_model"] == get_settings().judge_model


def test_call_gemini_json_reports_every_attempt_before_it_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex round 3, PR #105: a retry is a request too; ``on_attempt`` runs before each one."""
    monkeypatch.setattr(ec.time, "sleep", lambda s: None)
    _install_fake_generator(monkeypatch, ["not json", RuntimeError("boom"), '{"ok": 1}'])
    attempts: list[int] = []
    assert ec.call_gemini_json("p", "m", on_attempt=lambda: attempts.append(1)) == {"ok": 1}
    assert len(attempts) == 3


def test_an_on_attempt_error_stops_before_the_request_and_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A budget stop raised by ``on_attempt`` passes straight through: no request, no retry."""
    monkeypatch.setattr(ec.time, "sleep", lambda s: None)
    outcomes = ["not json", '{"ok": 1}']
    _install_fake_generator(monkeypatch, outcomes)
    calls: list[int] = []

    class Stop(Exception):
        pass

    def on_attempt() -> None:
        calls.append(1)
        if len(calls) == 2:
            raise Stop

    with pytest.raises(Stop):
        ec.call_gemini_json("p", "m", on_attempt=on_attempt)
    assert outcomes == ['{"ok": 1}']  # the second request was never sent


def test_call_gemini_json_turns_sdk_retries_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each attempt here must be exactly one request (the budget is charged per attempt), whatever the SDK's default."""
    made = _install_fake_generator(monkeypatch, ['{"ok": 1}'])
    ec.call_gemini_json("p", "m")
    assert made[0]["extra"] == {"max_retries": 1, "timeout": 180.0}  # seconds; a stalled request is asked again


def test_judge_retry_prints_the_type_only(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """The refresh runs in a public log: a provider's message may quote what was sent to it."""
    monkeypatch.setattr(ec.time, "sleep", lambda seconds: None)
    _install_fake_generator(monkeypatch, [ConnectionError("MARKER-LEAK text"), '{"ok": 1}'])
    assert ec.call_gemini_json("p", "m") == {"ok": 1}
    out = capsys.readouterr()
    assert "error (ConnectionError), retry 1/4" in out.out
    assert "MARKER-LEAK" not in out.out + out.err
