"""The gate (Task 2.6a): floors, the dip rule, and the same-``valid_ids`` comparison. All scores are synthetic."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corpus import manifest as manifests
from corpus import refresh
from corpus.budget import Budget
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.refresh import StageContext
from corpus.schema import Scores
from corpus.stages import decide

IDS = [f"q{n}" for n in range(1, 13)]
TASKS = [f"agent:t{n}" for n in range(1, 11)]


def scores(faith=0.95, cov=0.95, agent_ok=10, ids=IDS, *, overrides=None) -> Scores:
    per = {qid: {"faithfulness": faith, "coverage": cov, "completeness": 0.5} for qid in ids}
    for n, task in enumerate(TASKS):
        per[task] = {"success": 1.0 if n < agent_ok else 0.0, "first_attempt": 0.0}
    per.update(overrides or {})
    return Scores("m", "f", "j", "v", "r", "img", "g" * 64, per)


def run(new, current, rerun=None, ids=IDS, **kw):
    calls = []

    def fake_rerun():
        calls.append(1)
        return rerun

    return decide.decide(new, current, fake_rerun, valid_ids=ids, **kw), calls


def test_floor_blocks():
    decision, calls = run(scores(faith=0.79), scores(faith=0.79))
    assert decision.status == "failed" and "floor-faithfulness" in decision.reasons  # the floor is 0.80 (7 Dec 2026)
    assert calls == []  # a floor needs no rerun
    assert run(scores(cov=0.89), scores())[0].reasons == ["floor-coverage"]
    assert run(scores(agent_ok=7), scores(agent_ok=7))[0].reasons == ["floor-agent"]


def test_at_the_floor_passes():
    decision, _ = run(scores(faith=0.80, cov=0.90, agent_ok=8), scores(faith=0.80, cov=0.90, agent_ok=8))
    assert decision.status == "ok"


def test_the_floors_are_080_090_080():
    cfg = RefreshConfig(work_dir=Path("."), run_id="r")
    assert (cfg.min_faithfulness, cfg.min_coverage, cfg.min_agent_success) == (0.80, 0.90, 0.80)


def test_dip_reruns_once_and_blocks_on_the_average():
    low, high = scores(faith=0.91), scores(faith=0.96)  # lower by 0.05 (> 0.03)
    # worse on the first run, equal on the second: the average drop is 0.025, so it passes; rerun asked once
    decision, calls = run(low, high, rerun=(scores(faith=0.96), scores(faith=0.96)))
    assert decision.status == "ok" and calls == [1]
    # worse on both: blocked
    decision, calls = run(low, high, rerun=(low, high))
    assert decision.status == "failed" and decision.reasons == ["regression"] and calls == [1]
    # a dip within 0.03 on both runs never blocks
    small = scores(faith=0.94)
    decision, calls = run(small, high, rerun=(small, high))
    assert decision.status == "ok" and calls == [1]
    # no dip at all: no rerun
    decision, calls = run(high, high)
    assert decision.status == "ok" and calls == []


def _drop(first: float, second: float, metric: str = "faithfulness"):
    """``run`` arguments where the new corpus is lower than the live one by ``first``, then by ``second``."""
    key = "faith" if metric == "faithfulness" else "cov"
    live = scores()
    one, two = scores(**{key: 0.95 - first}), scores(**{key: 0.95 - second})
    return one, live, (two, live)


def test_average_rule_blocks_0031():
    new, live, rerun = _drop(0.031, 0.031)
    decision, _ = run(new, live, rerun=rerun)
    assert decision.status == "failed" and decision.reasons == ["regression"]


def test_average_rule_passes_0029():
    new, live, rerun = _drop(0.029, 0.029)
    assert run(new, live, rerun=rerun)[0].status == "ok"


def test_average_rule_one_big_dip_blocks():
    new, live, rerun = _drop(0.07, 0.0)  # the average drop is 0.035
    assert run(new, live, rerun=rerun)[0].reasons == ["regression"]


def test_average_rule_one_moderate_dip_passes():
    new, live, rerun = _drop(0.05, 0.0)  # the average drop is 0.025
    assert run(new, live, rerun=rerun)[0].status == "ok"


def test_average_rule_applies_to_coverage():
    new, live, rerun = _drop(0.04, 0.03, metric="coverage")  # the average drop is 0.035
    assert run(new, live, rerun=rerun)[0].reasons == ["regression"]


def test_average_rule_missing_score_fails_closed():
    new, live = scores(faith=0.91), scores(faith=0.96)
    decision, _ = run(new, live, rerun=(scores(faith=0.91, ids=IDS[:11]), live))
    assert decision.reasons == ["missing-score"]


def test_coverage_dip_counts_too():
    low, high = scores(cov=0.91), scores(cov=0.96)
    assert run(low, high, rerun=(low, high))[0].status == "failed"


def test_agent_one_task_dip_never_blocks():
    nine, ten = scores(agent_ok=9), scores(agent_ok=10)
    decision, calls = run(nine, ten, rerun=(nine, ten))
    assert decision.status == "ok" and calls == [1]


def test_agent_two_task_dip_twice_blocks():
    eight, ten = scores(agent_ok=8), scores(agent_ok=10)
    decision, _ = run(eight, ten, rerun=(eight, ten))
    assert decision.status == "failed" and decision.reasons == ["regression"]
    assert run(eight, ten, rerun=(eight, scores(agent_ok=9)))[0].status == "ok"  # better than 2 fewer once


def test_baseline_mean_uses_same_valid_ids():
    """The previous release scored 12 questions; q12 is stale now. A bad q12 must not count against either side."""
    valid = IDS[:11]
    previous = scores(overrides={"q12": {"faithfulness": 0.0, "coverage": 0.0, "completeness": 0.0}})
    new = scores(ids=valid)  # no q12 at all
    decision, calls = run(new, previous, ids=valid)
    assert decision.status == "ok" and calls == []
    assert previous.mean(IDS)["faithfulness"] < 0.9  # over all 12 the baseline would look much worse


def test_a_valid_id_without_a_score_fails_closed():
    decision, _ = run(scores(ids=IDS[:11]), scores(), ids=IDS)
    assert decision.status == "failed" and decision.reasons == ["missing-score"]
    decision, _ = run(scores(), scores(ids=IDS[:11]), ids=IDS)
    assert decision.reasons == ["missing-score"]


def test_new_without_agent_scores_fails_closed():
    new = Scores("m", "f", "j", "v", "r", "img", "g", {q: {"faithfulness": 1.0, "coverage": 1.0} for q in IDS})
    assert run(new, new)[0].reasons == ["missing-score"]


def test_decide_without_previous_scores_fails_closed():
    decision, calls = run(scores(), None)
    assert decision.status == "failed" and decision.reasons == ["no-baseline"] and calls == []
    # the one-off bootstrap baseline run applies the floors only
    decision, _ = run(scores(), None, allow_no_baseline=True)
    assert decision.status == "ok"
    assert run(scores(faith=0.5), None, allow_no_baseline=True)[0].reasons == ["floor-faithfulness"]


def test_dip_without_a_rerun_fails_closed():
    decision, _ = run(scores(faith=0.91), scores(faith=0.96), rerun=None)
    assert decision.status == "failed" and decision.reasons == ["rerun-missing"]


# --- the adapter -------------------------------------------------------------------------------------------


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1")


def write_evaluate(cfg, new, baseline, rerun=None):
    details = {
        "scores": new.to_dict(),
        "baseline_scores": baseline.to_dict() if baseline else None,
        "rerun": rerun,
        "valid_ids": IDS,
        "stale": [{"question_id": "q13", "reason": "source removed", "sources": ["x"]}],
        "golden_sha256": "g" * 64,
    }
    manifests.write(Manifest(stage="evaluate", run_id=cfg.run_id, status="ok", details=details), cfg.work_dir)
    for stage in manifests.STAGES[: manifests.STAGES.index("evaluate")]:
        manifests.write(Manifest(stage=stage, run_id=cfg.run_id, status="ok"), cfg.work_dir)


def test_stage_is_registered_by_name():
    assert refresh._STAGE_FUNCS["decide"] is decide.stage


def test_adapter_passes_the_report_inputs_through(cfg):
    write_evaluate(cfg, scores(), scores())
    m = decide.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert m.status == "ok" and m.stage == "decide"
    assert m.details["scores"]["golden_sha256"] == "g" * 64
    assert set(m.details) >= {"scores", "stale", "golden_sha256", "reasons", "means", "valid_ids"}
    assert m.details["stale"][0]["question_id"] == "q13"
    assert m.details["means"]["faithfulness"] == pytest.approx(0.95)
    json.dumps(m.details)


def test_adapter_uses_the_rerun_the_evaluate_stage_recorded(cfg):
    low, high = scores(faith=0.91), scores(faith=0.96)
    write_evaluate(cfg, low, high, rerun={"new": low.to_dict(), "current": high.to_dict()})
    m = decide.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert m.status == "failed" and m.details["reasons"] == ["regression"] and m.details["reason"] == "gate"


def test_adapter_fails_closed_without_a_baseline(cfg):
    write_evaluate(cfg, scores(), None)
    m = decide.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert m.status == "failed" and m.details["reasons"] == ["no-baseline"]


def test_adapter_reads_a_manifest_without_rag_asks(cfg):
    """An evaluate manifest written before #109 has no ``rag_asks``: decide still reads it."""
    low, high = scores(faith=0.91), scores(faith=0.96)  # a dip, so decide reads the recorded rerun
    write_evaluate(cfg, low, high, rerun={"new": high.to_dict(), "current": high.to_dict()})
    details = manifests.read("evaluate", cfg.work_dir).details
    assert "rag_asks" not in details and details["rerun"] is not None
    assert decide.stage(StageContext(cfg=cfg, budget=Budget(cfg))).status == "ok"  # average drop 0.025


def test_rag_asks_defaults_to_3():
    assert RefreshConfig(work_dir=Path("."), run_id="r").rag_asks == 3
