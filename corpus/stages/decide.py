"""Stage 8, ``decide``: the gate. ``ok`` only when every floor holds and the new corpus is no real drop.

The rules (Global Constraints):

* Floors, always: RAG faithfulness at least 0.80 (first 0.90, lowered 7 Dec 2026, #109), answer coverage at least 0.90,
  Agent success at least 0.80.
* Dip rule: when the new corpus scores below the baseline on any of the three, both corpora were scored once
  more side by side (the ``evaluate`` stage did it and recorded it). The run is blocked when faithfulness or
  coverage, **averaged over the two runs**, is lower by more than 0.03 (founder, 8 Dec 2026, #109: "C: average,
  0.03"; the averages are steadier than either run), or when Agent success is lower by 2 or more tasks on
  **both** runs (the ten Agent tasks move in steps of 0.10, so one chance failure never blocks).
* Means are always taken over the same ``valid_ids`` on both sides, from the per-question scores. The Agent
  tasks are the ``agent:<id>`` entries of ``per_question``.
* No baseline fails closed, unless the one-off ``--bootstrap-baseline`` run asks for floors only.

A ``Decision`` holds reason codes only (never question or answer text), so it is safe in an issue body.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from corpus import manifest as manifests
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import pinned_baseline
from corpus.refresh import StageContext, register_stage
from corpus.schema import MissingScore, Scores

STAGE = "decide"
AGENT_PREFIX = "agent:"
_EPS = 1e-9


@dataclass(frozen=True)
class Decision:
    status: Literal["ok", "failed"]
    reasons: list[str] = field(default_factory=list)


def agent_ids(scores: Scores) -> list[str]:
    return [qid for qid in scores.per_question if qid.startswith(AGENT_PREFIX)]


@dataclass(frozen=True)
class _Figures:
    faithfulness: float
    coverage: float
    agent_ok: int  # tasks that succeeded
    agent_n: int

    @property
    def agent_rate(self) -> float:
        return self.agent_ok / self.agent_n


def _figures(scores: Scores, valid_ids: list[str], tasks: list[str]) -> _Figures:
    if not tasks:
        raise MissingScore("no Agent task scores")
    rag = scores.mean(valid_ids)
    agent = scores.mean(tasks)
    return _Figures(
        faithfulness=rag["faithfulness"],
        coverage=rag["coverage"],
        agent_ok=round(agent["success"] * len(tasks)),
        agent_n=len(tasks),
    )


def figures(scores: Scores, valid_ids: list[str], tasks: list[str]) -> dict[str, float]:
    """The three compared figures as a plain dict (the manifest records them); raises ``MissingScore``."""
    f = _figures(scores, valid_ids, tasks)
    return {"faithfulness": f.faithfulness, "coverage": f.coverage, "agent_success": f.agent_rate}


def is_dip(new: Scores, current: Scores, valid_ids: list[str]) -> bool:
    """True when the new corpus is below the baseline on any of the three compared figures, however slightly."""
    tasks = agent_ids(new)
    a, b = _figures(new, valid_ids, tasks), _figures(current, valid_ids, tasks)
    return a.faithfulness < b.faithfulness - _EPS or a.coverage < b.coverage - _EPS or a.agent_ok < b.agent_ok


def _blocked(
    first: tuple[Scores, Scores], second: tuple[Scores, Scores], valid_ids: list[str], cfg: RefreshConfig
) -> bool:
    """A real drop (rule C): faithfulness or coverage lower on the average of the two side-by-side runs by more
    than the margin, or the Agent lower by enough tasks on both runs. Each pair is ``(new, current)``."""
    tasks = agent_ids(first[0])
    (n1, c1), (n2, c2) = (
        (_figures(new, valid_ids, tasks), _figures(cur, valid_ids, tasks)) for new, cur in (first, second)
    )
    margin = cfg.dip_rag_max + _EPS
    faith_drop = (c1.faithfulness + c2.faithfulness - n1.faithfulness - n2.faithfulness) / 2
    cov_drop = (c1.coverage + c2.coverage - n1.coverage - n2.coverage) / 2
    agent_twice = c1.agent_ok - n1.agent_ok >= cfg.dip_agent_tasks and c2.agent_ok - n2.agent_ok >= cfg.dip_agent_tasks
    return faith_drop > margin or cov_drop > margin or agent_twice


def _floors(f: _Figures, cfg: RefreshConfig) -> list[str]:
    reasons = []
    if f.faithfulness < cfg.min_faithfulness - _EPS:
        reasons.append("floor-faithfulness")
    if f.coverage < cfg.min_coverage - _EPS:
        reasons.append("floor-coverage")
    if f.agent_rate < cfg.min_agent_success - _EPS:
        reasons.append("floor-agent")
    return reasons


def _config() -> RefreshConfig:
    return RefreshConfig(work_dir=Path("."), run_id="")  # only the gate numbers are read


def decide(
    new: Scores,
    current: Scores | None,
    rerun: Callable[[], tuple[Scores, Scores] | None],
    *,
    valid_ids: list[str],
    cfg: RefreshConfig | None = None,
    allow_no_baseline: bool = False,
) -> Decision:
    """Apply the gate. ``rerun()`` returns the second side-by-side ``(new, current)`` and is called at most once."""
    cfg = cfg or _config()
    try:
        figs = _figures(new, valid_ids, agent_ids(new))
        reasons = _floors(figs, cfg)
        if reasons:
            return Decision("failed", reasons)
        if current is None:
            return Decision("ok") if allow_no_baseline else Decision("failed", ["no-baseline"])
        if not is_dip(new, current, valid_ids):
            return Decision("ok")
        second = rerun()  # any dip is scored side by side once more, even one that is small on this run
        if second is None:
            return Decision("failed", ["rerun-missing"])
        blocked = _blocked((new, current), second, valid_ids, cfg)
        return Decision("failed", ["regression"]) if blocked else Decision("ok")
    except MissingScore:
        return Decision("failed", ["missing-score"])


# --- the adapter ---


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: read what ``evaluate`` recorded and decide; pass the report's inputs on to publish."""
    cfg = ctx.cfg
    evaluated = manifests.require_ok(STAGE, cfg.work_dir, cfg.run_id)
    if evaluated is None or evaluated.stage != "evaluate":
        raise RuntimeError("decide needs the ok evaluate manifest of this run")
    d: dict[str, Any] = evaluated.details
    new = Scores.from_dict(d["scores"])
    current = Scores.from_dict(d["baseline_scores"]) if d.get("baseline_scores") else None
    recorded = d.get("rerun")

    def rerun() -> tuple[Scores, Scores] | None:
        if not recorded:
            return None
        return Scores.from_dict(recorded["new"]), Scores.from_dict(recorded["current"])

    valid_ids = list(d["valid_ids"])
    # Floors only when the local --bootstrap-baseline run has no published version to compare with (the pinned
    # baseline is None); otherwise no baseline fails closed.
    floors_only = ctx.bootstrap_baseline and pinned_baseline(cfg.work_dir, cfg.run_id) is None
    decision = decide(new, current, rerun, valid_ids=valid_ids, cfg=cfg, allow_no_baseline=floors_only)
    details: dict[str, Any] = {
        "reasons": decision.reasons,
        "scores": d["scores"],
        "baseline_scores": d.get("baseline_scores"),
        "valid_ids": valid_ids,
        "stale": d.get("stale", []),
        "golden_sha256": d["golden_sha256"],
        "rerun": recorded,
        "bootstrap_baseline": floors_only,
    }
    try:
        details["means"] = figures(new, valid_ids, agent_ids(new))
        if current is not None:
            details["baseline_means"] = figures(current, valid_ids, agent_ids(new))
    except MissingScore:
        pass  # the decision already failed closed on it
    if decision.status == "failed":
        details["reason"] = "gate"
    return Manifest(stage=STAGE, run_id=cfg.run_id, status=decision.status, details=details)


register_stage(STAGE, stage)
