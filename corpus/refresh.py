"""The monthly corpus refresh: ``python -m corpus.refresh``.

Runs the nine ``STAGES`` in order. Before each stage, ``require_ok`` checks that every earlier stage has an
``ok`` manifest from this run; the stage then returns its own ``Manifest``, which the runner stamps with the
timings and writes. Exit codes: 0 when every stage ran ``ok`` or one ended ``no-change`` (a quiet month ends
green and runs nothing after it), 1 when a stage failed, 2 for a usage error or a stage that is not built,
130 when interrupted.

Stage functions are registered by name (``register_stage``), so each later task adds its own; until then a
run that needs an unregistered stage fails clearly before running anything. The special modes
(``--rollback``, ``--report-failure``, ``--bootstrap``) are registered the same way (``register_mode``) by the
tasks that build them. ``--bootstrap-baseline`` is a flag on a stage run (local only), passed to every stage
in ``StageContext``.

Nothing printed here contains corpus text: stdout gets ``stage=<name> status=<status>`` lines, and a stage
error is reported by its exception type only (the private manifest keeps the type too, never the message). An
error in a special mode prints its type only too. In the workflow, a stage run also writes its decision to
``$GITHUB_OUTPUT`` (``write_decision``).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from corpus.budget import Budget, BudgetExceeded
from corpus.config import RefreshConfig
from corpus.manifest import STAGES, Manifest, StageNotReady, clear_from, read, require_ok, write
from corpus.previous import BaselineGone
from corpus.schema import TAG_RE
from corpus.store import RUN_ID_RE

__all__ = ["STAGES", "StageContext", "main", "parse_args", "register_mode", "register_stage"]

DEFAULT_WORK_DIR = Path(".corpus-work")
MODES = ("rollback", "report-failure", "bootstrap")
EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 130


@dataclass(frozen=True)
class StageContext:
    """What a stage gets: the settings, the run's budget and the run-wide flags."""

    cfg: RefreshConfig
    budget: Budget
    force: bool = False
    publish: bool = False
    # local only (Part 3 keeps it out of every workflow): with no published version, golden-health takes every
    # golden question as valid without a judge call and decide applies the floors only
    bootstrap_baseline: bool = False


StageFn = Callable[[StageContext], Manifest]
ModeFn = Callable[[StageContext, argparse.Namespace], int]

_STAGE_FUNCS: dict[str, StageFn] = {}
_MODE_FUNCS: dict[str, ModeFn] = {}


def register_stage(name: str, fn: StageFn) -> None:
    if name not in STAGES:
        raise ValueError(f"unknown stage {name!r}")
    _STAGE_FUNCS[name] = fn


def register_mode(name: str, fn: ModeFn) -> None:
    if name not in MODES:
        raise ValueError(f"unknown mode {name!r}")
    _MODE_FUNCS[name] = fn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_run_id() -> str:
    """``$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT`` in the workflow, else ``local-<UTC timestamp>``."""
    run_id, attempt = os.environ.get("GITHUB_RUN_ID"), os.environ.get("GITHUB_RUN_ATTEMPT")
    if run_id and attempt:
        return f"{run_id}-{attempt}"
    return "local-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _tag(value: str) -> str:
    if not TAG_RE.match(value):
        raise argparse.ArgumentTypeError(f"not a corpus tag: {value!r}")
    return value


def _run_id(value: str) -> str:
    if not RUN_ID_RE.match(value):
        raise argparse.ArgumentTypeError("a run id is letters, digits, '.', '_' or '-'")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m corpus.refresh",
        description="FastPilot monthly corpus refresh",
        allow_abbrev=False,
    )
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--stage", choices=STAGES, help="run this one stage")
    which.add_argument("--until", choices=STAGES, help="run the stages up to and including this one")
    which.add_argument("--rollback", type=_tag, metavar="TAG", help="mark a version rolled-back")
    which.add_argument("--report-failure", action="store_true", help="report a failed run (issue + manifests)")
    which.add_argument("--bootstrap", action="store_true", help="publish the bootstrap version (Task 4.1)")
    parser.add_argument("--force", action="store_true", help="refresh even when check-changes finds no change")
    parser.add_argument("--publish", action="store_true", help="really publish (else publish only reports)")
    parser.add_argument(
        "--bootstrap-baseline",
        action="store_true",
        help="local only: with nothing published yet, take every golden question as valid and gate on the floors",
    )
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--run-id", type=_run_id, default=None)
    bootstrap = parser.add_argument_group("bootstrap (with --bootstrap only)")
    bootstrap.add_argument("--snapshot", type=Path)
    bootstrap.add_argument("--documents", type=Path)
    bootstrap.add_argument("--sources", type=Path)
    bootstrap.add_argument("--scores", type=Path)
    bootstrap.add_argument("--clean-partial", action="store_true")
    return parser


_BOOTSTRAP_INPUTS = ("snapshot", "documents", "sources", "scores")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.bootstrap:
        missing = [f"--{name}" for name in _BOOTSTRAP_INPUTS if getattr(args, name) is None]
        if missing:
            parser.error(f"--bootstrap needs {' '.join(missing)}")
    elif args.clean_partial or any(getattr(args, name) is not None for name in _BOOTSTRAP_INPUTS):
        parser.error("--snapshot, --documents, --sources, --scores and --clean-partial go with --bootstrap")
    if args.bootstrap_baseline and (args.rollback or args.report_failure or args.bootstrap):
        parser.error("--bootstrap-baseline goes with a stage run, not with a mode")
    if args.bootstrap_baseline and os.environ.get("GITHUB_ACTIONS") == "true":
        parser.error("--bootstrap-baseline is local only")
    if args.bootstrap_baseline and args.publish:
        parser.error("--bootstrap-baseline cannot be used with --publish")
    if args.run_id is None:
        args.run_id = default_run_id()
    return args


def _mode(args: argparse.Namespace) -> str | None:
    if args.rollback:
        return "rollback"
    for name in ("report_failure", "bootstrap"):
        if getattr(args, name):
            return name.replace("_", "-")
    return None


def _selected(args: argparse.Namespace) -> tuple[str, ...]:
    if args.stage:
        return (args.stage,)
    if args.until:
        return STAGES[: STAGES.index(args.until) + 1]
    return STAGES


def _failed(stage: str, cfg: RefreshConfig, started: str, **details: object) -> Manifest:
    return Manifest(
        stage=stage, run_id=cfg.run_id, status="failed", details=dict(details), started=started, finished=_now()
    )


def _run_stage(stage: str, ctx: StageContext) -> Manifest:
    cfg = ctx.cfg
    started = _now()
    try:
        require_ok(stage, cfg.work_dir, cfg.run_id)
    except StageNotReady as error:
        print(f"stage={stage} not ready: {error}", file=sys.stderr)
        return _failed(stage, cfg, started, reason="not-ready")
    try:
        result = _STAGE_FUNCS[stage](ctx)
    except BudgetExceeded as error:
        print(f"stage={stage} failed: {error.reason}", file=sys.stderr)
        return _failed(stage, cfg, started, reason=error.reason, spent=ctx.budget.spent())
    except BaselineGone:
        # the baseline check-changes pinned is gone: never fall back to "the latest" (one baseline per run)
        print(f"stage={stage} failed: baseline-gone", file=sys.stderr)
        return _failed(stage, cfg, started, reason="baseline-gone")
    except Exception as error:  # noqa: BLE001 (a stage failure ends the run with a failed manifest)
        # Only the type: an exception's text may quote a page or thread (no corpus text in public places).
        print(f"stage={stage} failed: {type(error).__name__}", file=sys.stderr)
        return _failed(stage, cfg, started, reason="error", error_type=type(error).__name__)
    if not isinstance(result, Manifest) or result.stage != stage or result.run_id != cfg.run_id:
        print(f"stage={stage} failed: it returned a manifest for another stage or run", file=sys.stderr)
        return _failed(stage, cfg, started, reason="bad-manifest")
    # Every manifest records the spend so far, so a later ``--stage`` run (another process) carries it forward (R8).
    return replace(result, details={**result.details, "spent": ctx.budget.spent()}, started=started, finished=_now())


def _carry_spend_forward(first: str, ctx: StageContext) -> None:
    """Seed the budget from the ``ok`` manifest of the stage before ``first``, when this run has one (R8)."""
    position = STAGES.index(first)
    # The stage before, and this stage and every later one when this run id already has manifests for them (a
    # retry, which would otherwise start again from a lower total and could pass a limit in pieces). The
    # largest total wins, because each manifest records the cumulative spend.
    names = (*STAGES[max(position - 1, 0) : position], *STAGES[position:])
    totals: dict[str, float] = {}
    for name in names:
        try:
            found = read(name, ctx.cfg.work_dir)
        except ValueError:
            continue  # the stage's own ``require_ok`` reports an unreadable manifest
        if found is None or found.run_id != ctx.cfg.run_id or not isinstance(found.details.get("spent"), dict):
            continue
        for key, value in found.details["spent"].items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[key] = max(totals.get(key, 0), value)
    ctx.budget.seed(totals)


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:  # no traceback: it would also print the error that was being handled
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


def _main(argv: list[str] | None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    cfg = RefreshConfig(work_dir=args.work_dir, run_id=args.run_id)
    ctx = StageContext(
        cfg=cfg, budget=Budget(cfg), force=args.force, publish=args.publish, bootstrap_baseline=args.bootstrap_baseline
    )

    mode = _mode(args)
    if mode is not None:
        handler = _MODE_FUNCS.get(mode)
        if handler is None:
            print(f"--{mode} is not built yet", file=sys.stderr)
            return EXIT_USAGE
        try:
            return handler(ctx, args)
        except Exception as error:  # noqa: BLE001 (only the type: the text may name a host, a page or a thread)
            print(f"mode={mode} failed: {type(error).__name__}", file=sys.stderr)
            return EXIT_FAILED

    stages = _selected(args)
    missing = [stage for stage in stages if stage not in _STAGE_FUNCS]
    if missing:
        print(f"stages not built yet: {', '.join(missing)}", file=sys.stderr)
        return EXIT_USAGE
    _carry_spend_forward(stages[0], ctx)
    try:
        exit_code = _run_stages(stages, ctx)
    finally:
        _summarise(cfg)
    write_decision(cfg, exit_code)
    return exit_code


def write_decision(cfg: RefreshConfig, exit_code: int) -> None:
    """Append ``decision=no-change|publish|fail`` to ``$GITHUB_OUTPUT``; the workflow publishes only on ``publish``.

    Only manifests of this run count, and anything unclear is ``fail``. Outside GitHub Actions nothing is written.
    """
    target = os.environ.get("GITHUB_OUTPUT")
    if not target:
        return

    def ended(stage: str, status: str) -> bool:
        found = read(stage, cfg.work_dir)
        return found is not None and found.run_id == cfg.run_id and found.status == status

    decision = "fail"
    if exit_code == EXIT_OK:
        if ended("check-changes", "no-change"):
            decision = "no-change"
        elif ended("decide", "ok"):
            decision = "publish"
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(f"decision={decision}\n")


def _run_stages(stages: tuple[str, ...], ctx: StageContext) -> int:
    cfg = ctx.cfg
    for stage in stages:
        # An interrupted earlier attempt may have left an ``ok`` for this stage or a later one; a later stage
        # must never read it as this attempt's work.
        clear_from(stage, cfg.work_dir)
        manifest = _run_stage(stage, ctx)
        if "spent" not in manifest.details:  # a failed manifest records the spend too, so a retry carries it on
            manifest = replace(manifest, details={**manifest.details, "spent": ctx.budget.spent()})
        write(manifest, cfg.work_dir)
        print(f"stage={stage} status={manifest.status}")
        if manifest.status == "failed":
            return EXIT_FAILED
        if manifest.status == "no-change":
            return EXIT_OK
    return EXIT_OK


def _summarise(cfg: RefreshConfig) -> None:
    """The run summary (``corpus.summary``); a summary that cannot be written never changes the exit code."""
    from corpus import summary

    try:
        summary.write(cfg.work_dir)
    except Exception:  # noqa: BLE001 (a summary never changes the exit code, and its error text stays out)
        print("the run summary could not be written", file=sys.stderr)


import corpus.stages  # noqa: E402,F401  (registers every built stage; last, as the stages import this module)

if __name__ == "__main__":  # pragma: no cover
    # Run the importable module, not this ``__main__`` copy: the stages register into ``corpus.refresh``.
    from corpus.refresh import main as run

    sys.exit(run())
