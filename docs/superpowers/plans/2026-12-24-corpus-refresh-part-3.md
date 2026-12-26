# Corpus Refresh Part 3 (the workflows) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Two GitHub Actions workflows: one runs the corpus refresh and publishes only when every gate passes, one marks a bad version `rolled-back`.

**Architecture:** One job on a GitHub-hosted runner starts its own Qdrant container, runs `python -m corpus.refresh --until decide` against the published backend and runner images of the same commit, and calls publish in a second step only when the first one says `decision=publish`. A third step reports a failure. Each step gets only the secrets it needs.

**Tech Stack:** GitHub Actions, Python 3.12, uv 0.13.7, Docker, Qdrant 1.18, Cloudflare R2, PyYAML (tests; already in the lock).

**Spec:** `docs/superpowers/specs/2026-11-23-corpus-refresh-design.md` ("Schedule and workflow", "Rollback"). Main plan: `docs/superpowers/plans/2026-11-24-corpus-refresh.md`. This file replaces that plan's Part 3 section.

## What changed from the first sketch, and why

The sketch was written before Part 2's code existed. Checked against the code, a measurement and GitHub's documentation on 24 Dec 2026:

| Sketch | This plan | Why |
|---|---|---|
| Qdrant under `services:` | A `docker run` step | `services` is started before any step, so it cannot read the image from the Compose file or use a key made by a step. A job output cannot carry the key either: GitHub [drops outputs that contain a masked value](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax). |
| Qdrant capped at 256 MB | 1 GB (founder, 24 Dec 2026: "1 GB (Recommended)"; the design said 256 MB) | Measured 24 Dec with synthetic vectors, 3,300 + 4,241 points: at 256 MB no kill, but the peak was at the cap and 400 queries took 5.0 s against 0.7 s at 1 GB. The 7 Dec run used 1 GB. The runner has 16 GB. |
| "The step writes `decision`" | Task 1 builds it | Nothing in the code writes `$GITHUB_OUTPUT`. |
| "Downloads `eval/golden_full.json`" | Task 2 builds it | No code downloads it. |
| `astral-sh/setup-uv` | `pip install uv==0.13.7`, as in `ci.yml` | One third-party action fewer in a job that holds secrets. |
| `timeout-minutes` on the job only | Limits on each long step too, inside the job's 240 | GitHub's documentation does not say whether later steps run after a **job** timeout. With step limits, the failure report has its own time. |
| Task 3.2 `corpus-status.yml` in this part | After Part 5, as Task 5.2 (founder, 24 Dec 2026: "After Part 5 (Recommended)") | It reads a public status file that the server updater (Part 5) creates. Until then it could only report "unreachable". |

## Global Constraints

The main plan's Global Constraints apply. Those that bind this part:

- `permissions` exactly `contents: read`, `issues: write` (refresh and rollback). The images are public, so no `packages` permission.
- `environment: corpus-refresh` on both jobs (its secrets are released to `main` only).
- Secrets at step level only, never in job or workflow `env`:

| Step | Secrets |
|---|---|
| Prepare Qdrant and images | none |
| Fetch the golden file | `R2_ENDPOINT`, `R2_READ_ACCESS_KEY_ID`, `R2_READ_SECRET_ACCESS_KEY` |
| Build and evaluate | the three above, `GOOGLE_API_KEY`, `VOYAGE_API_KEY`, `GITHUB_TOKEN` |
| Publish; report a failure; roll back | `R2_ENDPOINT`, `R2_WRITE_ACCESS_KEY_ID`, `R2_WRITE_SECRET_ACCESS_KEY`, `GITHUB_TOKEN` |

- Every action pinned by full commit SHA with its version in a comment; checkout with `persist-credentials: false`; no `upload-artifact`; no cache action.
- `OPIK_API_KEY: ""` in build-and-evaluate. `--bootstrap` and `--bootstrap-baseline` appear in no workflow.
- No `schedule` in this pull request. The founder adds `cron: "0 4 2 * *"` after Part 5 **and** the daily status check (Task 5.2), so no version is published on a schedule while nothing reports a server that failed to install it. The test allows either none or exactly that one.
- No `${{ inputs.* }}` inside any `run:`; inputs reach a script through `env`.
- `timeout-minutes`: refresh job 240 (founder-approved, #118); steps: install 10, prepare 10, golden file 5, build and evaluate 190 (estimated worst case about 118), publish 15, failure report 5. Rollback job 10.
- Nothing printed holds corpus text, a key, or raw exception text.
- The workflow token is written `${{ github.token }}` everywhere (one form, so the tests can find it).
- No dispatch before Part 4: a run needs the bootstrap baseline.
- Founder merge (CI permissions and secrets). No agent attribution.

## Review Focus

1. **A quiet month:** `no-change` must end green, with no publish step and no failure issue. → Task 1 `test_no_change_writes_decision`, Task 3 `test_publish_only_on_publish_decision`.
2. **The run is cut off while publishing, after `index.json` was written:** today's failure issue says "Nothing was published", which could be false. → Task 1 `test_unfinished_publish_does_not_claim_nothing_was_published`.
3. **The workflow starts straight after a merge, before that commit's images exist:** it must stop before spending any model money. → Task 3 `test_images_pulled_before_any_paid_step`.
4. **Qdrant unreachable from the backend containers on Linux:** `host.docker.internal` is the Docker bridge address there, so a port published on `127.0.0.1` works on a Mac and fails on the runner. → Task 3 `test_qdrant_ports_reachable_from_containers`.
5. **An error message in a public log:** a failed rollback prints a full traceback today, with the R2 host name in it, and the judge prints 80 characters of a provider's error. → Task 1 `test_mode_error_prints_the_type_only`, `test_judge_retry_prints_the_type_only`.
6. **A hostile or mistyped rollback tag** (`$(…)`, a leading `--`): it must be refused and never run as shell or read as a flag. → Task 4 `test_rollback_tag_is_data`.

---

### Task 1: The refresh reports its decision and its failures safely

**Files:**
- Modify: `corpus/refresh.py`, `corpus/issues.py` (`failure_body`, `KNOWN_REASONS`), `corpus/stages/publish.py` (`report_failure`), `evaluations/instruments/eval_common.py` (the Gemini retry message)
- Test: `tests/corpus/test_refresh_cli.py`, `tests/corpus/test_publish.py`, `tests/corpus/test_no_text_leaks.py`

**Interfaces:**
- Produces: `corpus.refresh.write_decision(cfg: RefreshConfig, exit_code: int) -> None`, called by `main` after a stage run. It appends one line, `decision=<value>`, to the file named by `$GITHUB_OUTPUT` and does nothing when that is unset:

| Value | When |
|---|---|
| `no-change` | exit code 0 and this run's check-changes manifest is `no-change` |
| `publish` | exit code 0 and this run's decide manifest is `ok` |
| `fail` | anything else |

- Produces: `failure_body(..., publish_unfinished: bool = False)`. `report_failure` passes `True` when the stage is `publish` and the reason is `not-finished`, `store-error` or `error` (a lost response can hide an index write that worked).
- Produces: two reason codes, `prepare-failed` and `golden-file-failed`. `report_failure` reads the step outcomes from `PREPARE_OUTCOME` and `GOLDEN_OUTCOME`; when one is `failure`, the issue says "stopped before the first stage" with that code, not "stopped at the `check-changes` stage".
- Produces: `main` catches an exception from a mode, prints `mode=<name> failed: <exception type>` to stderr and returns 1. The judge's retry line prints the exception type in place of its message.

- [ ] **Step 1: Write the failing tests**
  - `test_no_change_writes_decision`: check-changes returns `no-change` → exit 0 and the file ends with `decision=no-change\n`.
  - `test_passed_decide_writes_publish`: `--until decide`, all `ok` → `decision=publish\n`.
  - `test_failed_stage_writes_fail`: index fails → exit 1, `decision=fail\n`.
  - `test_stale_manifest_is_not_a_decision`: call `write_decision(cfg, 0)` directly, once with an `ok` decide manifest and once with a `no-change` check-changes manifest, each from another `run_id` → `decision=fail\n` both times. (A full run clears old manifests first, so it could not catch this.)
  - `test_no_output_file_outside_actions`: `$GITHUB_OUTPUT` unset → no file, no error.
  - `test_unfinished_publish_does_not_claim_nothing_was_published`: decide `ok`, no publish manifest → the body does not contain `Nothing was published` and contains `` Publish did not finish, so the version may already be listed. Check `corpus/index.json` before you run it again. ``; the same for `store-error` and `error` in publish; a failed `build` keeps `Nothing was published.`
  - `test_failure_before_the_first_stage_names_the_step`: each outcome variable set to `failure`, no manifests → its reason code, and no `check-changes` in the body.
  - `test_mode_error_prints_the_type_only`: `--rollback` with a store whose `read_index` raises an error holding a marker → exit 1, the marker in neither stdout nor stderr.
  - `test_judge_retry_prints_the_type_only`: a generator that raises a marker string once, then answers → the marker is not printed.
  - `test_failure_text_names_the_next_published_refresh`: the body says `closed by the next published refresh` (a `no-change` month does not close it).
- [ ] **Step 2: Run** `uv run --frozen pytest tests/corpus/test_refresh_cli.py tests/corpus/test_publish.py tests/corpus/test_no_text_leaks.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** the interfaces.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `Refresh: write the decision for the workflow; report failures without raw error text`.

### Task 2: Fetch the private golden file

**Files:** Create `corpus/golden_file.py`. Test: `tests/corpus/test_golden_file.py`.

**Interfaces:**
- Consumes: `corpus.stages.check_changes.open_store()`, `store.download(key, dest)`, `evaluations.golden.load(full=...)`.
- Produces: `GOLDEN_KEY = "eval/golden_full.json"`; `fetch(store, dest: Path) -> None`, which downloads the file and loads it with the public one, so a mismatch stops the run before any paid call; `python -m corpus.golden_file --out <path>`: exit 0 and `golden file ready`, or exit 1 and `golden file failed: <exception type>`, with nothing left at `<path>`.

- [ ] **Step 1: Write the failing tests** with `FakeStore`: `test_fetch_writes_a_file_the_loader_accepts`; `test_missing_object_exits_1`; `test_mismatched_questions_exit_1_and_leave_no_file`; `test_errors_print_the_type_only` (a marker string in the file appears in neither stdout nor stderr).
- [ ] **Step 2: Run** `uv run --frozen pytest tests/corpus/test_golden_file.py -q`. Expected: FAIL (no module).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** again. Expected: PASS.
- [ ] **Step 5: Commit** `Refresh: fetch the private golden file`.

### Task 3: `corpus-refresh.yml`

**Files:** Create `.github/workflows/corpus-refresh.yml`, `tests/test_workflows.py`.

**Interfaces:**
- Consumes: `decision` (Task 1), `python -m corpus.golden_file` (Task 2).
- Produces: `tests/test_workflows.py` helpers `load(name: str) -> dict` (YAML 1.1 reads the key `on` as `True`, so `load` renames it to `"on"`) and `steps(workflow: dict) -> list[dict]`, used by Task 4.

The job's steps, in order:

| # | `id` | What it runs |
|---|---|---|
| 1 | – | `actions/checkout` |
| 2 | – | `actions/setup-python`, 3.12 |
| 3 | `install` | `pip install uv==0.13.7`, then `uv sync --locked --all-extras --python 3.12` |
| 4 | `prepare` | pull the backend and runner images `sha-${GITHUB_SHA::7}`; read the Qdrant image with this exact line: `QDRANT_IMAGE="$(awk '$1 == "image:" && $2 ~ /^qdrant\/qdrant:/ {print $2}' deploy/docker-compose.prod.yml)"`, and stop if it is empty; make a key with `openssl rand -hex 32`, mask it with `::add-mask::`, then write `CORPUS_QDRANT_API_KEY` and `CORPUS_QDRANT_URL=http://localhost:6333` to `$GITHUB_ENV`; `docker run` Qdrant (`--memory 1g`, `-p 6333:6333 -p 6334:6334`, telemetry off, the key passed as `-e QDRANT__SERVICE__API_KEY` by name); wait up to 60 s for `/readyz` |
| 5 | `golden` | `uv run --frozen python -m corpus.golden_file --out "$RUNNER_TEMP/golden_full.json"` |
| 6 | `evaluate` | `uv run --frozen python -m corpus.refresh --until decide`, plus `--force` when `$FORCE` is `true` (`FORCE: ${{ inputs.force }}` in `env`); `FASTPILOT_GOLDEN_FULL` set to step 5's file |
| 7 | `publish` | `if: steps.evaluate.outputs.decision == 'publish'`: `uv run --frozen python -m corpus.refresh --stage publish --publish` |
| 8 | `report` | `if: failure() \|\| cancelled()`: `uv run --frozen python -m corpus.refresh --report-failure`, with `PREPARE_OUTCOME: ${{ steps.prepare.outcome }}` and `GOLDEN_OUTCOME: ${{ steps.golden.outcome }}` |

If `install` itself fails, the report cannot run either; GitHub's own failure email is the only notice.

The ports are published on every interface on purpose (Review Focus 4). The runner is a private, throwaway machine, and Qdrant needs the key.

- [ ] **Step 1: Write the failing tests** (each reads the YAML):
  - `test_refresh_triggers`: `workflow_dispatch` with boolean `force`, default `false`; `schedule` absent or exactly `[{"cron": "0 4 2 * *"}]`; no other trigger.
  - `test_refresh_job_settings`: permissions, environment, concurrency (`group: corpus-refresh`, `cancel-in-progress: false`) and every `timeout-minutes` from Global Constraints; every step from `install` on has a limit, and they add up to at most 235.
  - `test_step_commands`: the exact command of steps 5 to 8 (so a publish step without `--publish`, a dry run that ends green, fails here); `FASTPILOT_GOLDEN_FULL` equals step 5's `--out` path; `OPIK_API_KEY` is `""`; `--force` only when `$FORCE` is `true`; the report step's two outcome variables.
  - `test_secrets_are_step_scoped`: the secrets (and `github.token`) named in each step equal the table in Global Constraints exactly; none at workflow or job level.
  - `test_actions_pinned_by_sha`: every `uses` in both corpus workflows matches `@[0-9a-f]{40}$`; checkout has `persist-credentials: false`; no `upload-artifact` or `actions/cache`.
  - `test_qdrant_image_read_from_compose`: `prepare` names `deploy/docker-compose.prod.yml`, and the text `qdrant/qdrant:` followed by a version appears nowhere in the workflow. The test finds the line that starts `QDRANT_IMAGE=`, runs it with bash on the real file and expects the image in that file.
  - `test_qdrant_ports_reachable_from_containers`: `-p 6333:6333` and `-p 6334:6334`; no `127.0.0.1:` before either.
  - `test_images_pulled_before_any_paid_step`: `prepare` holds both `docker pull` commands and comes before `golden` and `evaluate`.
  - `test_publish_only_on_publish_decision`: the exact `if` of steps 7 and 8.
  - `test_no_inputs_inside_run`: no `${{ inputs` or `${{ github.event.inputs` in any `run`.
  - `test_bootstrap_flags_never_in_workflows`: `--bootstrap` in no file under `.github/workflows/`.
- [ ] **Step 2: Run** `uv run --frozen pytest tests/test_workflows.py -q`. Expected: FAIL (no workflow file).
- [ ] **Step 3: Write the workflow.** Start every multi-line script with `set -euo pipefail`. Take the action SHAs from `gh api repos/<action>/commits/v7 --jq .sha` on the day.
- [ ] **Step 4: Run** the tests and `actionlint .github/workflows/corpus-refresh.yml`. Expected: PASS and no output.
- [ ] **Step 5: Prove the `prepare` script** in a Linux container or on the Mac with a commit whose images exist (`GITHUB_SHA` set by hand, temporary files for `$GITHUB_ENV`): `/collections` answers 200 with the key and 401 without it (`/readyz` and `/` answer without a key), and a container started with `--add-host host.docker.internal:host-gateway` reaches ports 6333 and 6334. Remove the containers afterwards.
- [ ] **Step 6: Commit** `Add the corpus refresh workflow (not scheduled)`.

### Task 4: `corpus-rollback.yml`

**Files:** Create `.github/workflows/corpus-rollback.yml`. Modify `tests/test_workflows.py`.

**Interfaces:** Consumes `--rollback=<tag>` (built in Part 2; it checks the tag pattern itself) and Task 3's test helpers. The file name must stay `corpus-rollback.yml`: `corpus/issues.py` `ROLLBACK_WORKFLOW` prints it in every notice.

One job: checkout, setup-python, install as in Task 3, then `uv run --frozen python -m corpus.refresh --rollback="$ROLLBACK_TAG"` with `ROLLBACK_TAG: ${{ inputs.tag }}` in the step's `env`. The `=` form stops a value that begins with `--` being read as a flag.

- [ ] **Step 1: Write the failing tests:**
  - `test_rollback_workflow_shape`: only `workflow_dispatch`, with a required string `tag`; `concurrency.group == "corpus-rollback"`, not cancelled; `timeout-minutes: 10`; permissions, environment and secrets from Global Constraints; the file name equals `corpus.issues.ROLLBACK_WORKFLOW`.
  - `test_rollback_tag_is_data`: the `run` holds `--rollback="$ROLLBACK_TAG"` and no `${{`; and `parse_args(["--rollback=" + bad])` exits 2 for `$(id)`, `--publish`, `corpus-2026-12-02;x` and an empty string.
- [ ] **Step 2: Run** `uv run --frozen pytest tests/test_workflows.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Write the workflow.**
- [ ] **Step 4: Run** the tests and `actionlint` on it. Expected: PASS and no output.
- [ ] **Step 5: Commit** `Add the corpus rollback workflow`.

### Task 5: Documents, full check and the pull request

**Files:** Modify `docs/superpowers/plans/2026-11-24-corpus-refresh.md` (its Part 3 section becomes a link to this file; the table says two workflows here and one after Part 5; Task 3.2 moves under Part 5 as Task 5.2; the first live run gains the checks under "After this part"), `wiki/corpus-refresh.md` (how to start a refresh and a rollback from the Actions page; what each step holds; checklist item 5 no longer says "comes with Part 3"; a new item: GitHub turns off schedules in a public repository after 60 days with no activity) (a note on GitHub's rate limit was dropped: the runner showed 5,000 requests an hour, and a run uses about 690), `wiki/testing-strategy.md` (test count, `tests/test_workflows.py`), `wiki/log.md`, `wiki/index.md` if a summary changes, `docs/planning/status.md`, `docs/production-decisions.md` (the founder's answers), and the design's "Schedule and workflow" paragraph (Qdrant is started by a step, not as a service container, and its memory).

- [ ] **Step 1: Pre-flight search** for `256 MB`, `setup-uv`, `corpus-status`, `Task 3.` and `comes with Part 3`; change each match or name it in the pull request.
- [ ] **Step 2: Run the full check:** `uv run --frozen ruff check .`, `scripts/export_constraints.sh --check`, `uv run --frozen pytest --cov=app --cov=runner --cov=corpus --cov=evaluations --cov-fail-under=90`. Expected: all green.
- [ ] **Step 3: Fresh Opus review** of the branch, fix the findings, push, then `@codex review`.
- [ ] **Step 4: Open the pull request** for the founder's merge. It says: the `corpus-refresh` environment and its seven secrets already exist (checked 24 Dec 2026, `main` only); build-and-evaluate holds a `GITHUB_TOKEN` that can write issues (risk accepted in the design); do not start the workflow before Part 4.

## After this part

Part 4 publishes May's corpus as the first version and then makes the first real dispatch. On that run, record the wall time, model calls, Gemini cost and free disk space (87 GB were free after `prepare` on 24 Dec), and compare them with the limits. Before it:

1. **Nothing left to prove about the token or the network** (done 24 Dec 2026 on a GitHub runner, from a throwaway branch with no repository secrets): the workflow's own token read `fastapi/fastapi` issues and discussions; its limit showed as 5,000 requests an hour, and a run uses about 640 to 690. The `prepare` script started Qdrant, a container reached it over HTTP and gRPC, the key was masked in the log, and a later step ran after a step timeout.
2. **Create the `corpus-refresh` label** (done 24 Dec 2026, before the first run). Issues are found by that label, so without it a repeated failure could open a new issue each time.
3. Check that about $3.90 (from January 2027: about $15.30) is free in the `fastpilot-refresh` credit and monthly cap.
