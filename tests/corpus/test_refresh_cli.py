"""``corpus.refresh``: the stage runner and its command line. Stages are fakes registered by name."""

from __future__ import annotations

from pathlib import Path

import pytest

from corpus import refresh
from corpus.config import RefreshConfig
from corpus.manifest import STAGES, Manifest, read, write

LIMIT = RefreshConfig(work_dir=Path("."), run_id="").max_model_calls  # the default call limit


@pytest.fixture(autouse=True)
def empty_registry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {})
    monkeypatch.setattr(refresh, "_MODE_FUNCS", {})


def _register_all(calls: list[str], statuses: dict[str, str] | None = None, seen: list | None = None) -> None:
    statuses = statuses or {}

    def make(name: str):
        def stage(ctx: refresh.StageContext) -> Manifest:
            calls.append(name)
            if seen is not None:
                seen.append(ctx)
            return Manifest(stage=name, run_id=ctx.cfg.run_id, status=statuses.get(name, "ok"), counts={"n": 1})

        return stage

    for name in STAGES:
        refresh.register_stage(name, make(name))


def _argv(tmp_path: Path, *extra: str) -> list[str]:
    return ["--work-dir", str(tmp_path), "--run-id", "run-1", *extra]


def test_cli_runs_stages_in_order_and_stops_on_failure(tmp_path: Path):
    calls: list[str] = []
    _register_all(calls, {"validate": "failed"})
    assert refresh.main(_argv(tmp_path)) == 1
    assert calls == ["check-changes", "fetch", "validate"]
    assert read("validate", tmp_path).status == "failed"
    assert read("build", tmp_path) is None


def test_cli_runs_every_stage_when_all_pass(tmp_path: Path, capsys: pytest.CaptureFixture):
    calls: list[str] = []
    _register_all(calls)
    assert refresh.main(_argv(tmp_path)) == 0
    assert calls == list(STAGES)
    manifest = read("publish", tmp_path)
    assert manifest.started and manifest.finished  # the runner records the timings
    assert "stage=publish status=ok" in capsys.readouterr().out


def test_cli_until_stops_after_named_stage(tmp_path: Path):
    calls: list[str] = []
    _register_all(calls)
    assert refresh.main(_argv(tmp_path, "--until", "decide")) == 0
    assert calls == list(STAGES[:-1])
    # Then the workflow's second step runs publish alone, on the same run's manifests.
    assert refresh.main(_argv(tmp_path, "--stage", "publish", "--publish")) == 0
    assert calls[-1] == "publish"


def test_cli_stage_refuses_when_earlier_stages_are_not_ready(tmp_path: Path, capsys: pytest.CaptureFixture):
    calls: list[str] = []
    _register_all(calls)
    assert refresh.main(_argv(tmp_path, "--stage", "build")) == 1
    assert calls == []
    assert "check-changes" in capsys.readouterr().err
    assert read("build", tmp_path).details["reason"] == "not-ready"


def test_cli_no_change_ends_green_without_later_stages(tmp_path: Path, capsys: pytest.CaptureFixture):
    calls: list[str] = []
    _register_all(calls, {"check-changes": "no-change"})
    assert refresh.main(_argv(tmp_path)) == 0
    assert calls == ["check-changes"]
    assert "stage=check-changes status=no-change" in capsys.readouterr().out


def test_budget_exceeded_writes_a_failed_manifest_with_reason_budget(tmp_path: Path):
    def greedy(ctx: refresh.StageContext) -> Manifest:
        ctx.budget.charge(model_calls=ctx.cfg.max_model_calls + 1)
        raise AssertionError("not reached")

    refresh.register_stage("check-changes", greedy)
    assert refresh.main(_argv(tmp_path, "--stage", "check-changes")) == 1
    manifest = read("check-changes", tmp_path)
    assert manifest.status == "failed" and manifest.details["reason"] == "budget"
    assert manifest.details["spent"]["model_calls"] == LIMIT + 1


def test_stage_error_fails_without_printing_its_text(tmp_path: Path, capsys: pytest.CaptureFixture):
    def broken(ctx: refresh.StageContext) -> Manifest:
        raise RuntimeError("a thread title that must not reach the logs")

    refresh.register_stage("check-changes", broken)
    assert refresh.main(_argv(tmp_path, "--stage", "check-changes")) == 1
    manifest = read("check-changes", tmp_path)
    assert {k: v for k, v in manifest.details.items() if k != "spent"} == {
        "reason": "error", "error_type": "RuntimeError",
    }
    assert "spent" in manifest.details  # a failed manifest records the spend too (a retry carries it on)
    captured = capsys.readouterr()
    assert "thread title" not in captured.out + captured.err


def test_stage_returning_a_foreign_manifest_fails(tmp_path: Path):
    refresh.register_stage("check-changes", lambda ctx: Manifest(stage="fetch", run_id=ctx.cfg.run_id, status="ok"))
    assert refresh.main(_argv(tmp_path, "--stage", "check-changes")) == 1
    assert read("check-changes", tmp_path).details["reason"] == "bad-manifest"


def test_unregistered_stage_fails_clearly_before_running_anything(tmp_path: Path, capsys: pytest.CaptureFixture):
    calls: list[str] = []
    _register_all(calls)
    del refresh._STAGE_FUNCS["golden-health"]
    assert refresh.main(_argv(tmp_path)) == 2
    assert calls == []
    assert "golden-health" in capsys.readouterr().err


def test_register_refuses_unknown_names():
    with pytest.raises(ValueError):
        refresh.register_stage("deploy", lambda ctx: None)
    with pytest.raises(ValueError):
        refresh.register_mode("deploy", lambda ctx, args: 0)


def test_flags_reach_the_stage(tmp_path: Path):
    calls: list[str] = []
    seen: list[refresh.StageContext] = []
    _register_all(calls, seen=seen)
    assert refresh.main(_argv(tmp_path, "--stage", "check-changes", "--force", "--publish")) == 0
    assert seen[0].force is True and seen[0].publish is True
    assert seen[0].cfg.work_dir == tmp_path and seen[0].cfg.run_id == "run-1"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--stage", "fetch"],
        ["--until", "decide", "--force"],
        ["--stage", "publish", "--publish"],
        ["--rollback", "corpus-2026-12-02.2"],
        ["--report-failure"],
        ["--bootstrap", "--snapshot", "s", "--documents", "d", "--sources", "src", "--scores", "r.json"],
        [
            "--bootstrap",
            "--snapshot",
            "s",
            "--documents",
            "d",
            "--sources",
            "src",
            "--scores",
            "r.json",
            "--clean-partial",
        ],
        ["--bootstrap-baseline"],
        ["--work-dir", "/tmp/x", "--run-id", "123-1"],
    ],
)
def test_cli_accepts_every_flag_used_by_later_tasks(argv: list[str], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)  # CI sets it, and --bootstrap-baseline is local only
    refresh.parse_args(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["--stage", "deploy"],
        ["--stage", "fetch", "--until", "decide"],
        ["--rollback", "not-a-tag"],
        ["--bootstrap", "--snapshot", "s"],
        ["--clean-partial"],
        ["--snapshot", "s"],
        ["--run-id", "../escape"],
    ],
)
def test_cli_rejects_bad_flag_combinations(argv: list[str]):
    with pytest.raises(SystemExit) as raised:
        refresh.parse_args(argv)
    assert raised.value.code == 2


@pytest.mark.parametrize(
    "argv, mode",
    [
        (["--rollback", "corpus-2026-12-02"], "rollback"),
        (["--report-failure"], "report-failure"),
        (["--bootstrap", "--snapshot", "s", "--documents", "d", "--sources", "x", "--scores", "r"], "bootstrap"),
    ],
)
def test_modes_dispatch_to_their_registered_handler(tmp_path: Path, argv: list[str], mode: str, capsys):
    assert refresh.main(_argv(tmp_path, *argv)) == 2  # not built yet: a clear failure
    assert mode in capsys.readouterr().err
    refresh.register_mode(mode, lambda ctx, args: 0)
    assert refresh.main(_argv(tmp_path, *argv)) == 0


def test_run_id_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "987")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert refresh.parse_args([]).run_id == "987-2"
    monkeypatch.delenv("GITHUB_RUN_ID")
    assert refresh.parse_args([]).run_id.startswith("local-")


def test_a_rerun_clears_stale_manifests_from_this_stage_on(tmp_path: Path):
    # An interrupted attempt left "ok" manifests for later stages; a rerun that fails earlier must not leave
    # them for a later --stage run to build on.
    for stage in STAGES:
        refresh.write(Manifest(stage=stage, run_id="run-1", status="ok"), tmp_path)
    calls: list[str] = []
    _register_all(calls, {"fetch": "failed"})
    assert refresh.main(_argv(tmp_path)) == 1
    assert read("fetch", tmp_path).status == "failed"
    assert all(read(stage, tmp_path) is None for stage in STAGES[2:])
    assert refresh.main(_argv(tmp_path, "--stage", "publish")) == 1  # not ready: nothing stale to build on
    assert "publish" not in calls


# --- R8: spend carries forward in the manifests ------------------------------------------------------------


def test_each_manifest_records_the_spend_so_far(tmp_path: Path):
    def spender(name: str, calls: int):
        def stage(ctx: refresh.StageContext) -> Manifest:
            ctx.budget.charge(model_calls=calls)
            return Manifest(stage=name, run_id=ctx.cfg.run_id, status="ok")

        return stage

    for name in STAGES:
        refresh.register_stage(name, spender(name, 3))
    assert refresh.main(_argv(tmp_path, "--until", "fetch")) == 0
    assert read("check-changes", tmp_path).details["spent"]["model_calls"] == 3
    assert read("fetch", tmp_path).details["spent"]["model_calls"] == 6


def test_a_separate_stage_run_starts_from_the_spend_already_recorded(tmp_path: Path):
    seen: list[float] = []

    def stage_for(name: str):
        def stage(ctx: refresh.StageContext) -> Manifest:
            seen.append(ctx.budget.spent()["model_calls"])
            ctx.budget.charge(model_calls=LIMIT // 4)
            return Manifest(stage=name, run_id=ctx.cfg.run_id, status="ok")

        return stage

    for name in STAGES:
        refresh.register_stage(name, stage_for(name))
    q = LIMIT // 4
    assert refresh.main(_argv(tmp_path, "--until", "fetch")) == 0  # 2q calls spent
    assert refresh.main(_argv(tmp_path, "--stage", "validate")) == 0
    assert seen == [0, q, 2 * q]
    assert read("validate", tmp_path).details["spent"]["model_calls"] == 3 * q
    # 4q is within the limit; the next separate run crosses it although it spent only q itself
    assert refresh.main(_argv(tmp_path, "--stage", "build")) == 0
    assert refresh.main(_argv(tmp_path, "--stage", "index")) == 1
    assert read("index", tmp_path).details["reason"] == "budget"


def test_a_retry_starts_from_the_failed_attempts_spend(tmp_path: Path):
    attempts: list[float] = []

    def check(ctx):
        return Manifest(stage="check-changes", run_id=ctx.cfg.run_id, status="ok")

    def spender(ctx):
        attempts.append(ctx.budget.spent()["model_calls"])
        ctx.budget.charge(model_calls=LIMIT * 3 // 5)
        if len(attempts) == 1:
            raise RuntimeError("boom")  # an ordinary failure: no BudgetExceeded
        return Manifest(stage="fetch", run_id=ctx.cfg.run_id, status="ok")

    refresh.register_stage("check-changes", check)
    refresh.register_stage("fetch", spender)
    assert refresh.main(_argv(tmp_path, "--until", "fetch")) == 1
    spent = LIMIT * 3 // 5
    assert read("fetch", tmp_path).details["spent"]["model_calls"] == spent  # the failed manifest records it
    # the retry (fetch alone, same run id) starts from 3/5 of the limit, so as much again crosses it
    assert refresh.main(_argv(tmp_path, "--stage", "fetch")) == 1
    assert attempts == [0, spent]
    assert read("fetch", tmp_path).details["reason"] == "budget"


def test_an_abbreviated_flag_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(SystemExit) as raised:
        refresh.parse_args(["--bootstrap-b"])
    assert raised.value.code == 2


def test_bootstrap_baseline_is_refused_in_github_actions(monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(SystemExit) as raised:
        refresh.parse_args(["--bootstrap-baseline"])
    assert raised.value.code == 2
    assert "--bootstrap-baseline is local only" in capsys.readouterr().err
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert refresh.parse_args(["--bootstrap-baseline"]).bootstrap_baseline


def test_bootstrap_baseline_is_refused_with_publish(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(SystemExit) as raised:
        refresh.parse_args(["--bootstrap-baseline", "--publish"])
    assert raised.value.code == 2


# --- the decision for the workflow (``$GITHUB_OUTPUT``) ---------------------------------------------------------


@pytest.fixture
def output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "github-output"
    path.write_text("earlier=1\n", encoding="utf-8")  # the workflow's file is appended to, never replaced
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    return path


def test_no_change_writes_decision(tmp_path: Path, output: Path):
    _register_all([], {"check-changes": "no-change"})
    assert refresh.main(_argv(tmp_path, "--until", "decide")) == 0
    assert output.read_text(encoding="utf-8") == "earlier=1\ndecision=no-change\n"


def test_passed_decide_writes_publish(tmp_path: Path, output: Path):
    _register_all([])
    assert refresh.main(_argv(tmp_path, "--until", "decide")) == 0
    assert output.read_text(encoding="utf-8") == "earlier=1\ndecision=publish\n"


def test_failed_stage_writes_fail(tmp_path: Path, output: Path):
    _register_all([], {"index": "failed"})
    assert refresh.main(_argv(tmp_path, "--until", "decide")) == 1
    assert output.read_text(encoding="utf-8") == "earlier=1\ndecision=fail\n"


@pytest.mark.parametrize("stage, status", [("decide", "ok"), ("check-changes", "no-change")])
def test_stale_manifest_is_not_a_decision(tmp_path: Path, output: Path, stage: str, status: str):
    write(Manifest(stage, "another-run", status), tmp_path)
    refresh.write_decision(RefreshConfig(work_dir=tmp_path, run_id="run-1"), 0)
    assert output.read_text(encoding="utf-8") == "earlier=1\ndecision=fail\n"


def test_no_output_file_outside_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    _register_all([])
    assert refresh.main(_argv(tmp_path, "--until", "decide")) == 0


def test_mode_error_prints_the_type_only(tmp_path: Path, capsys: pytest.CaptureFixture):
    def broken(ctx, args):
        raise ConnectionError("MARKER-LEAK host name")

    refresh.register_mode("rollback", broken)
    assert refresh.main(_argv(tmp_path, "--rollback", "corpus-2026-12-02")) == 1
    out = capsys.readouterr()
    assert "mode=rollback failed: ConnectionError" in out.err
    assert "MARKER-LEAK" not in out.out + out.err


def test_an_interrupt_prints_no_traceback(tmp_path: Path, capsys: pytest.CaptureFixture):
    def interrupted(ctx):
        try:
            raise RuntimeError("MARKER-LEAK provider text")
        except RuntimeError:
            raise KeyboardInterrupt  # noqa: B904 (as when a cancel arrives while the judge waits to retry)

    _register_all([])
    refresh._STAGE_FUNCS["check-changes"] = interrupted
    assert refresh.main(_argv(tmp_path)) == 130
    out = capsys.readouterr()
    assert "interrupted" in out.err and "MARKER-LEAK" not in out.out + out.err
