# Testing Strategy

> How the suite is structured, what's expected of new tests, and the patterns to copy.
> Conventions in [[coding-conventions]]; the code under test in [[component-architecture]].

## Framework + layout
- **pytest** (+ `pytest-asyncio` in `auto` mode, `pytest-cov`).
- Config in `pyproject.toml`: `testpaths = ["tests"]`, `pythonpath = [".", "frontend"]`
  (so `import app` and `import api_client` both resolve).
- The default run covers `tests/`: `test_api`, `test_pipeline`, `test_services`,
  `test_agent`, `test_agent_endpoints`, `test_executor`, `test_security`, `test_components`,
  `test_observability`, `test_registry`, `test_prompts`, `test_sse_parser`, `test_frontend`, `test_units`,
  `test_golden` and `test_instruments` (for `evaluations/`), `tests/corpus/` (for `corpus/`, on synthetic fixtures),
  `test_integration`, `test_visual`, `test_smoke`, `test_ssl_unpatched`, `test_workflows` (the shape of the corpus and answer-check workflows, and which step holds which secret), `test_answer_check` (what the daily question does with its answer), `test_compose` (the public status folder's mounts), plus `test_runner`, `test_runner_client` and
  `test_runner_integration` for the runner sidecar.

## Test tiers (markers)
The **default run is hermetic and fast** — no network, no keys, about 35 s (32 s measured on 5 Dec 2026). Heavier tiers are
opt-in via markers (`addopts = -m 'not integration and not live and not visual'`):

| Marker | Needs | Run with |
|---|---|---|
| _(default)_ | nothing | `uv run pytest` |
| `integration` | a local Redis with search (redis-stack, or Redis 8: all three pass on both, 23 Nov 2026); `test_runner_integration.py` needs Docker and starts its stack with `tests/fixtures/compose.no-rate-limit.yml`, because the per-address limit (#12) would block its many runs (builds and runs the runner image: no network, no keys, read-only FS, slot isolation, leftovers killed, stopped runner gives `unavailable`) | `docker compose --profile test up -d redis-test` then `-m integration` |
| `live` | real Qdrant/Voyage/OpenAI/Anthropic/Opik keys | `-m live` |
| `visual` | Playwright + chromium | `playwright install chromium` then `-m visual` |
| `slow` | nothing (just long, e.g. executor timeouts) | included by default |

`--strict-markers` is on — an unregistered marker is an error.

**CI does not run `visual`.** Run `uv run pytest -m visual` by hand on any Streamlit upgrade (a Dependabot pull request or otherwise) and on any change to `frontend/styles.py` or `frontend/playground_view.py`. Some of these tests lean on Streamlit's internal page structure, for example `test_toggle_off_track_is_visible` (#46) and `test_playground_edit_reaches_run`, so an upgrade can break them without any default test failing.

## Hermeticity (autouse fixtures in `tests/conftest.py`)
Three autouse fixtures make every test safe and offline by default:
- **`_no_network`** — monkeypatches `socket.connect`/`connect_ex` to raise, so no test can
  accidentally hit the network.
- **`_no_opik`** — forces `OPIK_AVAILABLE = False` and stubs `configure_opik` (live tests
  re-enable it themselves).
- **`_no_dogfood`** — stubs the dogfood append so unit tests never touch the real
  repo-root `dogfood/sessions.jsonl`.

## Fakes + the client builder
`conftest.py` provides lightweight fakes — `FakePipeline`, `FakeCache`, `FakeRouter`, and a
real `ConversationService` on **`fakeredis`** — plus a `build_client(...)` helper and an
`api_client` fixture that wires them into the app via `app.state`. This means:
- **Inject fakes, don't mock internals.** Construct the unit with fake collaborators (the
  agent/executor/pipeline all take their dependencies as args) rather than patching deep.
- Memory + query-rewrite are exercised *for real* against `fakeredis`, not stubbed.

## Key invariants under test
- **SSE contract round-trip** (`test_sse_parser`) — the frontend parser must consume exactly
  what the backend emits; `app/models.py` is the shared source of truth (see [[endpoint-summary]]).
- **Requirements drift tripwire** (`test_smoke`) — every package in the three images'
  `requirements.txt` must be a `pyproject.toml` dependency **and** be pinned in `constraints.txt`, so
  the images, dev and CI can't silently diverge. Versions
  are pinned too: the images install with `-c constraints.txt` generated from `uv.lock`, and CI
  fails if those files drift (`scripts/export_constraints.sh --check`). CI installs with
  `uv sync --locked --all-extras` (`make install`), so it tests the locked versions the images ship (issue #25).
- **Sandbox scan** (`test_executor`, `test_security`) — import allowlist, a regression test per known escape (reflection, shell, string-eval,
  `getattr`/`open`), network, and resource overruns are all asserted blocked.
- **Resilience** — degraded paths (no Redis, no keys) return `degraded`/structured guards,
  never 5xx.

## Coverage expectations
- **90% line coverage gate** on `app/`, `runner/`, `corpus/` and `evaluations/`, enforced in CI (`--cov=app --cov=runner --cov=corpus --cov=evaluations --cov-fail-under=90`).
  Branch coverage is on (`tool.coverage.run`).
- The deliberately-uncovered remainder is live-only code (real Redis/Qdrant/Opik build paths,
  the executor's forked-child `preexec_fn`), reached under `integration`/`live`.
- **New code should ship with tests that keep the gate green.** If a path is only reachable
  live, mark it `integration`/`live` and note why.

## Running
```bash
uv run pytest                 # hermetic (default)
make check                    # everything CI runs: install, lint, image constraints, tests with the coverage gate
docker compose --profile test up -d redis-test
REDIS_HOST=localhost REDIS_PORT=6380 REDIS_SSL=false uv run pytest -m integration
```

CI (`.github/workflows/ci.yml`) installs exactly what `uv.lock` pins (`uv sync --locked`), runs ruff,
checks the image constraints against the lock, then the hermetic suite with the coverage gate, on
every push/PR (see [[overview]] → badges).
