"""The corpus workflows (``.github/workflows/corpus-*.yml``): their shape, and which step holds which secret.

A workflow cannot run in a unit test, so these read the YAML and pin what would be costly to get wrong: a secret in
the wrong step, a publish that is a dry run, an input pasted into a shell command, or a schedule nobody approved.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from corpus.issues import ROLLBACK_WORKFLOW
from corpus.refresh import parse_args

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
COMPOSE = ROOT / "deploy" / "docker-compose.prod.yml"
REFRESH = "corpus-refresh.yml"
STATUS = "corpus-status.yml"

READ_KEYS = {"R2_ENDPOINT", "R2_READ_ACCESS_KEY_ID", "R2_READ_SECRET_ACCESS_KEY"}
WRITE_KEYS = {"R2_ENDPOINT", "R2_WRITE_ACCESS_KEY_ID", "R2_WRITE_SECRET_ACCESS_KEY"}
PERMISSIONS = {"contents": "read", "issues": "write"}
SECRET = re.compile(r"^\$\{\{ secrets\.([A-Z0-9_]+) \}\}$")


def load(name: str) -> dict:
    """The workflow; YAML 1.1 reads the key ``on`` as ``True``, so it is renamed back."""
    raw = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return {("on" if key is True else key): value for key, value in raw.items()}


def job(workflow: dict) -> dict:
    (only,) = workflow["jobs"].values()
    return only


def steps(workflow: dict) -> list[dict]:
    return job(workflow)["steps"]


def step(workflow: dict, step_id: str) -> dict:
    (found,) = [s for s in steps(workflow) if s.get("id") == step_id]
    return found


def commands(found: dict) -> list[str]:
    """The script's lines, without comments and blank lines."""
    lines = [line.strip() for line in found["run"].splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def held(found: dict) -> set[str]:
    """The secrets a step holds, each under its own name; the workflow token counts as ``GITHUB_TOKEN``."""
    names = set()
    for name, value in (found.get("env") or {}).items():
        match = SECRET.match(str(value))
        if match:
            assert match.group(1) == name
            names.add(name)
        elif "github.token" in str(value):
            assert (name, value) == ("GITHUB_TOKEN", "${{ github.token }}")
            names.add(name)
    return names


def check_secrets(name: str, expected: dict[str, set[str]]) -> None:
    """Each step holds exactly the expected secrets, and no other place in the file names one."""
    workflow = load(name)
    assert {s.get("id"): held(s) for s in steps(workflow) if held(s)} == expected
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert len(re.findall(r"secrets\s*[.\[]|toJSON\(\s*secrets", text)) == sum(
        len(names - {"GITHUB_TOKEN"}) for names in expected.values()
    )
    assert text.count("github.token") == sum("GITHUB_TOKEN" in names for names in expected.values())
    assert "secrets: inherit" not in text


def check_common(name: str) -> None:
    """What the corpus workflows share: permissions, the environment, pinned actions, no input in a script."""
    workflow = load(name)
    extra = {"actions": "read"} if name == STATUS else {}  # to see whether the monthly refresh started (#157)
    assert workflow["permissions"] == PERMISSIONS | extra and "permissions" not in job(workflow)
    assert job(workflow)["environment"] == "corpus-refresh"
    assert job(workflow)["runs-on"] == "ubuntu-latest"
    assert workflow["concurrency"] == {"group": name.removesuffix(".yml"), "cancel-in-progress": False}
    used = [s["uses"] for s in steps(workflow) if "uses" in s]
    assert [u.split("@")[0] for u in used] == ["actions/checkout", "actions/setup-python"]  # no upload, no cache
    assert all(re.search(r"@[0-9a-f]{40}$", u) for u in used)
    assert steps(workflow)[0]["with"]["persist-credentials"] is False
    for found in steps(workflow):
        assert "continue-on-error" not in found  # a failed step must fail the run
        if "run" in found:
            assert "${{" not in found["run"]  # a value reaches a script through env only
            assert commands(found)[0] == "set -euo pipefail"
    assert commands(step(workflow, "install"))[1:] == [
        "pip install uv==0.13.7",
        "uv sync --locked --all-extras --python 3.12",
    ]


# --- corpus-refresh.yml ----------------------------------------------------------------------------------------


def test_refresh_triggers():
    on = load(REFRESH)["on"]
    assert set(on) == {"workflow_dispatch", "schedule"}
    ((name, force),) = on["workflow_dispatch"]["inputs"].items()
    assert (name, force["type"], force["default"]) == ("force", "boolean", False)
    assert on["schedule"] == [{"cron": "17 4 2 * *"}]  # monthly (runs cost money), off the busy hour


def test_refresh_job_settings():
    check_common(REFRESH)
    workflow = load(REFRESH)
    assert job(workflow)["timeout-minutes"] == 240
    limits = {s["id"]: s["timeout-minutes"] for s in steps(workflow) if "id" in s}
    assert limits == {"install": 10, "prepare": 10, "golden": 5, "evaluate": 190, "publish": 15, "report": 5}
    assert [s.get("id") for s in steps(workflow)] == [None, None, *limits]


def test_secrets_are_step_scoped():
    check_secrets(
        REFRESH,
        {
            "golden": READ_KEYS,
            "evaluate": READ_KEYS | {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "VOYAGE_API_KEY", "GITHUB_TOKEN"},
            "publish": WRITE_KEYS | {"GITHUB_TOKEN"},
            "report": WRITE_KEYS | {"GITHUB_TOKEN"},
        },
    )


def test_step_commands():
    workflow = load(REFRESH)
    golden, evaluate = step(workflow, "golden"), step(workflow, "evaluate")
    refresh = "uv run --frozen python -m corpus.refresh"
    assert commands(golden)[1:] == ['uv run --frozen python -m corpus.golden_file --out "$FASTPILOT_GOLDEN_FULL"']
    assert golden["env"]["FASTPILOT_GOLDEN_FULL"] == evaluate["env"]["FASTPILOT_GOLDEN_FULL"]
    assert golden["env"]["FASTPILOT_GOLDEN_FULL"] == "${{ runner.temp }}/golden_full.json"
    assert commands(evaluate)[1:] == [
        "args=(--until decide)",
        'if [ "$FORCE" = "true" ]; then args+=(--force); fi',
        f'{refresh} "${{args[@]}}"',
    ]
    assert evaluate["env"]["FORCE"] == "${{ inputs.force }}"
    assert evaluate["env"]["OPIK_API_KEY"] == ""
    assert commands(step(workflow, "publish"))[1:] == [f"{refresh} --stage publish --publish"]  # not a dry run
    report = step(workflow, "report")
    assert commands(report)[1:] == [f"{refresh} --report-failure"]
    assert report["env"]["PREPARE_OUTCOME"] == "${{ steps.prepare.outcome }}"
    assert report["env"]["GOLDEN_OUTCOME"] == "${{ steps.golden.outcome }}"


def test_publish_only_on_publish_decision():
    workflow = load(REFRESH)
    assert step(workflow, "publish")["if"] == "steps.evaluate.outputs.decision == 'publish'"
    assert step(workflow, "report")["if"] == "failure() || cancelled()"
    for step_id in ("install", "prepare", "golden", "evaluate"):
        assert "if" not in step(workflow, step_id)


def test_qdrant_image_read_from_compose():
    prepare = step(load(REFRESH), "prepare")
    (line,) = [c for c in commands(prepare) if c.startswith("QDRANT_IMAGE=")]
    done = subprocess.run(
        ["bash", "-c", f'{line}; printf %s "$QDRANT_IMAGE"'], cwd=ROOT, capture_output=True, text=True, check=True
    )
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert done.stdout == compose["services"]["qdrant"]["image"]
    assert not re.search(r"qdrant/qdrant:v?\d", (WORKFLOWS / REFRESH).read_text(encoding="utf-8"))


def test_qdrant_ports_reachable_from_containers():
    """On Linux ``host.docker.internal`` is the Docker bridge: a port published on 127.0.0.1 is not reachable there."""
    script = step(load(REFRESH), "prepare")["run"]
    assert "-p 6333:6333" in script and "-p 6334:6334" in script  # HTTP, and gRPC for the retriever
    assert "127.0.0.1:" not in script
    assert "--memory 1g" in script


def test_prepare_starts_qdrant_with_the_key_and_fails_when_it_is_not_ready():
    lines = commands(step(load(REFRESH), "prepare"))
    assert 'export QDRANT__SERVICE__API_KEY="$key"' in lines
    assert any(line.startswith("-e QDRANT__SERVICE__API_KEY ") for line in lines)  # the docker run's own flag
    assert 'echo "CORPUS_QDRANT_URL=http://localhost:6333" >> "$GITHUB_ENV"' in lines
    assert lines[-1] == "exit 1"


def test_qdrant_key_is_masked_before_it_is_stored():
    lines = commands(step(load(REFRESH), "prepare"))
    mask = lines.index('echo "::add-mask::$key"')
    assert lines[mask - 1] == 'key="$(openssl rand -hex 32)"'
    assert all("$key" not in line for line in lines[:mask])
    assert any("CORPUS_QDRANT_API_KEY=$key" in line for line in lines[mask + 1 :])


def test_images_pulled_before_any_paid_step():
    workflow = load(REFRESH)
    lines = commands(step(workflow, "prepare"))
    assert lines[1] == 'tag="sha-${GITHUB_SHA::7}"'
    for service in ("backend", "runner"):
        assert f'docker pull --quiet "ghcr.io/olaheavy-dev/fastpilot-{service}:$tag"' in lines
    ids = [s.get("id") for s in steps(workflow)]
    assert ids.index("prepare") < ids.index("golden") < ids.index("evaluate")


def test_bootstrap_flags_never_in_workflows():
    for path in [*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]:
        assert "--bootstrap" not in path.read_text(encoding="utf-8"), path.name


# --- corpus-rollback.yml ---------------------------------------------------------------------------------------


def test_rollback_workflow_shape():
    check_common(ROLLBACK_WORKFLOW)  # the name every notice tells the founder to run
    workflow = load(ROLLBACK_WORKFLOW)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    ((name, tag),) = workflow["on"]["workflow_dispatch"]["inputs"].items()
    assert (name, tag["type"], tag["required"]) == ("tag", "string", True)
    assert job(workflow)["timeout-minutes"] == 10
    assert [s.get("id") for s in steps(workflow)] == [None, None, "install", "rollback"]
    check_secrets(ROLLBACK_WORKFLOW, {"rollback": WRITE_KEYS | {"GITHUB_TOKEN"}})


def test_rollback_tag_is_data():
    rollback = step(load(ROLLBACK_WORKFLOW), "rollback")
    assert "if" not in rollback
    assert rollback["env"]["ROLLBACK_TAG"] == "${{ inputs.tag }}"
    assert commands(rollback)[1:] == ['uv run --frozen python -m corpus.refresh --rollback="$ROLLBACK_TAG"']


@pytest.mark.parametrize("bad", ["$(id)", "--publish", "corpus-2026-12-02;x", "corpus-2026-12-02\n", ""])
def test_a_bad_rollback_tag_is_refused(bad: str):
    with pytest.raises(SystemExit) as stopped:
        parse_args([f"--rollback={bad}"])
    assert stopped.value.code == 2


# --- corpus-status.yml -----------------------------------------------------------------------------------------


def test_corpus_status_workflow_shape():
    check_common(STATUS)
    workflow = load(STATUS)
    on = workflow["on"]
    assert set(on) == {"workflow_dispatch", "schedule"} and not on["workflow_dispatch"]
    assert on["schedule"] == [{"cron": "40 8 * * *"}]  # after the server's own check (04:30 to 05:00 London time)
    assert job(workflow)["timeout-minutes"] == 10
    assert [s.get("id") for s in steps(workflow)] == [None, None, "install", "check"]
    check_secrets(STATUS, {"check": READ_KEYS | {"GITHUB_TOKEN"}})  # it never holds a write key
    assert commands(step(workflow, "check"))[1:] == ["uv run --frozen python -m corpus.status_check"]


def test_the_daily_check_knows_when_the_refresh_is_due():
    from corpus import status_check as check

    assert check.REFRESH_WORKFLOW == REFRESH
    due = f"{check.REFRESH_MINUTE} {check.REFRESH_HOUR} {check.REFRESH_DAY} * *"
    assert load(REFRESH)["on"]["schedule"] == [{"cron": due}]


# --- answer-check.yml ------------------------------------------------------------------------------------------


def test_answer_check_workflow_shape():
    name = "answer-check.yml"
    workflow = load(name)
    on = workflow["on"]
    assert set(on) == {"workflow_dispatch", "schedule"} and not on["workflow_dispatch"]
    assert on["schedule"] == [{"cron": "10 9 * * *"}]  # each run costs a real answer: once a day, no more
    assert workflow["permissions"] == PERMISSIONS
    assert "permissions" not in job(workflow) and "environment" not in job(workflow)  # no repository secret
    assert workflow["concurrency"] == {"group": "answer-check", "cancel-in-progress": False}
    used = [s["uses"] for s in steps(workflow) if "uses" in s]
    assert [u.split("@")[0] for u in used] == ["actions/checkout", "actions/setup-python"]
    assert all(re.search(r"@[0-9a-f]{40}$", u) for u in used)
    assert steps(workflow)[0]["with"]["persist-credentials"] is False
    check_secrets(name, {"ask": {"GITHUB_TOKEN"}})
    assert commands(step(workflow, "ask")) == ["set -euo pipefail", "uv run --frozen python -m tools.answer_check"]
    assert all("continue-on-error" not in s and "${{" not in s.get("run", "") for s in steps(workflow))
