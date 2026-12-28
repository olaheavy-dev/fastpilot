"""``corpus.manifest`` and ``corpus.budget``: each stage's record, the earlier-stage check, the spend limits."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from corpus.budget import Budget, BudgetExceeded
from corpus.config import RefreshConfig
from corpus.manifest import STAGES, Manifest, StageNotReady, clear_from, read, require_ok, write


def _ok(stage: str, run_id: str = "run-1", status: str = "ok") -> Manifest:
    return Manifest(stage=stage, run_id=run_id, status=status, counts={"docs": 1}, details={})


def test_write_then_read_round_trips(tmp_path: Path):
    m = _ok("fetch")
    path = write(m, tmp_path)
    assert path.parent.name == "manifests" and path.name == "fetch.json"
    assert read("fetch", tmp_path) == m
    assert read("validate", tmp_path) is None


def test_require_ok_passes_when_every_earlier_stage_is_ok(tmp_path: Path):
    for stage in STAGES[:3]:
        write(_ok(stage), tmp_path)
    assert require_ok("check-changes", tmp_path, "run-1") is None  # the first stage has nothing before it
    assert require_ok("validate", tmp_path, "run-1").stage == "fetch"
    assert require_ok("build", tmp_path, "run-1").stage == "validate"


def test_require_ok_rejects_failed_earlier_stage(tmp_path: Path):
    # Any earlier stage, not only the previous one.
    write(_ok("check-changes"), tmp_path)
    write(_ok("fetch", status="failed"), tmp_path)
    for stage in ("validate", "build", "index"):
        write(_ok(stage), tmp_path)
    with pytest.raises(StageNotReady, match="fetch"):
        require_ok("golden-health", tmp_path, "run-1")


def test_require_ok_rejects_missing_or_no_change_or_unreadable(tmp_path: Path):
    write(_ok("check-changes", status="no-change"), tmp_path)
    with pytest.raises(StageNotReady, match="check-changes"):
        require_ok("fetch", tmp_path, "run-1")
    write(_ok("check-changes"), tmp_path)
    with pytest.raises(StageNotReady, match="fetch"):
        require_ok("validate", tmp_path, "run-1")
    (tmp_path / "manifests" / "fetch.json").write_text("{not json")
    with pytest.raises(StageNotReady, match="fetch"):
        require_ok("validate", tmp_path, "run-1")
    with pytest.raises(ValueError):
        require_ok("deploy", tmp_path, "run-1")


def test_require_ok_rejects_manifest_from_another_run(tmp_path: Path):
    # Review Focus 2: a rerun must not build on manifests a different run left in the work dir.
    write(_ok("check-changes", run_id="run-1"), tmp_path)
    write(_ok("fetch", run_id="run-0"), tmp_path)
    with pytest.raises(StageNotReady, match="another run"):
        require_ok("validate", tmp_path, "run-1")


def _cfg(tmp_path: Path, **limits) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1", **limits)


def test_config_defaults_match_the_global_constraints(tmp_path: Path):
    cfg = _cfg(tmp_path)
    assert (cfg.max_model_calls, cfg.max_spend_usd, cfg.max_embed_tokens) == (1700, 16.00, 4_500_000)
    assert (cfg.max_chunks, cfg.max_snapshot_mb, cfg.category_shift_max) == (6000, 200, 0.20)
    assert (cfg.golden_valid_min, cfg.golden_total, cfg.keep_published) == (10, 12, 3)
    assert cfg.bootstrap_tag == "corpus-2026-05-14" and cfg.bucket == "fastpilot-corpus"
    assert [q.file_path for q in cfg.health_queries] == [
        "official_docs::tutorial/first-steps/index.md",
        "official_docs::tutorial/security/oauth2-jwt/index.md",
        "official_docs::advanced/websockets/index.md",
    ]
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.max_chunks = 1  # type: ignore[misc]


@pytest.mark.parametrize(
    "charge",
    [
        {"model_calls": 3},
        {"usd": 0.5},
        {"embed_tokens": 101},
    ],
)
def test_budget_aborts_when_any_limit_crossed(tmp_path: Path, charge: dict):
    budget = Budget(_cfg(tmp_path, max_model_calls=10, max_spend_usd=1.0, max_embed_tokens=1000))
    budget.charge(model_calls=8, usd=0.6, embed_tokens=900)  # under every limit
    budget.charge(model_calls=0)  # reaching a limit exactly is allowed
    with pytest.raises(BudgetExceeded) as raised:
        budget.charge(**charge)
    assert raised.value.reason == "budget"
    assert budget.spent()["model_calls"] >= 8


def test_budget_rejects_negative_charges(tmp_path: Path):
    with pytest.raises(ValueError):
        Budget(_cfg(tmp_path)).charge(usd=-1)


def test_categoriser_uses_the_same_budget_exception():
    from corpus import categorise

    assert categorise.BudgetExceeded is BudgetExceeded
    assert BudgetExceeded("x").calls == 0 and BudgetExceeded("x", 7).calls == 7


@pytest.mark.parametrize("limit", ["model_calls", "usd", "embed_tokens"])
def test_budget_allows_exactly_the_limit_and_refuses_one_unit_over(tmp_path: Path, limit: str):
    cfg = _cfg(tmp_path, max_model_calls=10, max_spend_usd=1.0, max_embed_tokens=1000)
    exact = {"model_calls": 10, "usd": 1.0, "embed_tokens": 1000}[limit]
    over = {"model_calls": 1, "usd": 0.01, "embed_tokens": 1}[limit]
    budget = Budget(cfg)
    budget.charge(**{limit: exact})  # exactly at the limit: no raise
    with pytest.raises(BudgetExceeded):
        budget.charge(**{limit: over})


def test_clear_from_deletes_this_and_later_manifests(tmp_path: Path):
    for stage in STAGES:
        write(_ok(stage), tmp_path)
    clear_from("build", tmp_path)
    assert [s for s in STAGES if read(s, tmp_path) is not None] == list(STAGES[:3])
    with pytest.raises(ValueError):
        clear_from("deploy", tmp_path)


def test_planned_worst_case_refresh_fits_the_spend_limit(tmp_path):
    """Four scorings, 150 judge retries, every categoriser call and a long golden-health, at the charged prices
    (measured 28 Dec 2026). A price change that breaks this needs a new decision."""
    from corpus.stages import build, evaluate, golden_health
    from evaluations import run_agent, run_rag

    cfg = _cfg(tmp_path)
    answers = cfg.golden_total * cfg.rag_asks
    scoring = answers * (run_rag.USD_PER_ANSWER + 4 * run_rag.USD_PER_JUDGE_CALL)
    scoring += len(evaluate.load_agent_tasks()) * run_agent.USD_PER_AGENT_TASK
    rest = 483 * build.USD_PER_CATEGORISER_CALL + 1_000_000 * golden_health.USD_PER_CHAR
    worst = 4 * scoring + 150 * run_rag.USD_PER_JUDGE_CALL + rest
    assert 1.2 < worst < 1.3  # corpus/config.py and wiki/corpus-refresh.md quote $1.25
    assert worst < cfg.max_spend_usd
