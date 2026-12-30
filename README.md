<div align="center">

# ⚡ FastPilot

### *Learn FastAPI, fast.*

A production **RAG** system that closes the loop from reading to running:
**Understand → Watch → Practice.**

[![CI](https://github.com/olaheavy-dev/fastpilot/actions/workflows/ci.yml/badge.svg)](https://github.com/olaheavy-dev/fastpilot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11.5–3.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Coverage gate](https://img.shields.io/badge/coverage-≥90%25-brightgreen)

**[Film (58 seconds)](docs/assets/film/README.md)** · **[Video walkthrough](docs/assets/demo/README.md)** · **[Docs & architecture](https://github.com/olaheavy-dev/fastpilot/wiki)**

https://github.com/user-attachments/assets/340415ec-937e-4b5e-8876-82984bde6555

<sub>Music: "Easy Lemon" by Kevin MacLeod (<a href="https://incompetech.com/music/royalty-free/">incompetech.com</a>), <a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>, shortened and mixed with speech.</sub>

<a href="docs/assets/demo/README.md"><img src="docs/assets/demo/fastpilot-demo.gif" alt="FastPilot demo: an answer streaming in Chat, with sources" width="780"></a>

<img src="docs/screenshots/01-welcome.png" alt="FastPilot welcome screen" width="780">

</div>

> **Live demo:** [fastpilot.olaheavy.dev](https://fastpilot.olaheavy.dev) (Chat, Agent and Playground; daily limits per visitor).
> The [video walkthrough](docs/assets/demo/README.md) shows it running. The
> screenshots were taken on the live site on 28 December 2026.

---

## The problem

Learning FastAPI is **fragmented and unverified**. The knowledge lives in three disconnected places —
the [official docs](https://fastapi.tiangolo.com/), example repos like the full-stack template, and
GitHub issues/discussions — and **reading doesn't prove you understood it**: you can read the
path-parameter docs and still ship an endpoint that 500s. The only way to *verify* understanding is to
run code, which means leaving the docs and debugging alone.

**FastPilot closes that loop** with three modes that form a learning cycle:

| Mode | Verb | What it does |
|---|---|---|
| 💬 **Chat** | *understand* | Cited answers grounded in the FastAPI corpus — every claim carries a `[n]` source. |
| ▶️ **Agent** | *watch* | Writes, runs, and **self-corrects** real code in a sandbox — you watch it debug. |
| 🧪 **Playground** | *practice* | Edit the agent's code and re-run it yourself in the same sandbox. |

<table>
<tr>
<td width="33%"><img src="docs/screenshots/02-chat.png" alt="Chat mode — cited answer"><br><sub><b>Chat</b> — an answer with numbered citations and ten sources</sub></td>
<td width="33%"><img src="docs/screenshots/03-agent.png" alt="Agent mode — generated code, its test output and the explanation"><br><sub><b>Agent</b> — writes the code, runs its own test, <code>exit 0</code></sub></td>
<td width="33%"><img src="docs/screenshots/04-playground.png" alt="Playground mode — sandboxed run"><br><sub><b>Playground</b> — edit & run in the isolated sandbox</sub></td>
</tr>
</table>

---

## Architecture

```
Streamlit frontend ──HTTP/SSE──> FastAPI backend ──> Qdrant (hybrid retrieval)
                                          │            Voyage (embed + rerank-2.5)
                                          │            main LLM + backup (generate)
                                          ├──> Redis 8 (conversation memory + semantic cache)
                                          ├──> Opik (tracing, prompt versioning, feedback)
                                          └──Unix socket──> runner (runs generated code:
                                                             no network, no keys, read-only)
```

The backend ships SSE token streaming, a semantic cache, conversation memory with conditional
query-rewrite, a query router, deterministic security guards, and graceful degradation when Redis or
Qdrant is unavailable. The agent runs generated code in a separate **runner** container with no network, no API keys, a
read-only filesystem and dropped Linux capabilities. The backend reaches it over a Unix socket, and
each run gets its own unprivileged user, CPU/memory/process/time limits and a clean-up. That runner is
the security boundary. The import allowlist in front of it is a filter, not a boundary. Escaped code
can still use the runner's CPU and memory, within its limits. Chat, Agent and Playground have
rate limits per visitor address (see [`DEPLOY.md`](DEPLOY.md)). Every production service is an explicit **add / skip decision**,
documented in [`docs/production-decisions.md`](docs/production-decisions.md).

**Tech:** FastAPI · Streamlit · Qdrant · Voyage AI (voyage-4-lite + rerank-2.5) · OpenAI
for answers, Claude as backup and judge · Redis 8 (search) · Opik/Comet · Docker (self-hosted VPS) · `uv`.

---

## How it stays current and online

```mermaid
flowchart LR
  subgraph M["Monthly, on GitHub Actions"]
    C{"Enough<br/>changed?"} -- no --> X["Stop; keep the<br/>current version"]
    C -- yes --> F["Fetch docs, template,<br/>issues, discussions"] --> B["Chunk, embed,<br/>build an index"] --> T{"As good as the<br/>last version?"}
    T -- yes --> R2[("Versioned<br/>storage")]
    T -- no --> I["Not published;<br/>an issue opens"]
  end
  R2 -- "daily: install, check search,<br/>roll back if it fails" --> P["Live site"]
  U["Scheduled every 15 min:<br/>is the site up?"] --> P
  A["Daily: ask it a real question"] --> P
  S["Daily: is the corpus healthy?"] --> P
```

- **A corpus that refreshes itself.** Each month a workflow looks for changes. If enough changed, it rebuilds the
  corpus and compares it with the last version on the same questions. Only a version that passes is published, and the server installs it within a day. The
  first refreshed corpus went live on 25 December 2026; the first scheduled run is on 2 January 2027.
  → [`wiki/corpus-refresh.md`](wiki/corpus-refresh.md)
- **A backup model from another company.** OpenAI answers. If it fails before the first word, Claude answers
  instead. This came from a real failure: on 26 December 2026 the main and the backup model shared one
  account, its credit ran out, and both stopped.
- **Checks that ask, not only ping.** On that day the site was up while every new answer failed. A browser now
  asks the live site a real question every day and opens an issue when the answer fails.
  → [`wiki/uptime-check.md`](wiki/uptime-check.md)

---

## What makes it more than a chatbot

Each decision is **evidence-backed**, not a default — full reasoning in the linked docs:

- **Chunking** — hybrid chunker: **AST (tree-sitter)** for code, markdown-aware recursive for prose,
  routed by language. Code is split at syntax boundaries (a definition over the size limit is split
  inside, its header kept with the first part), and every chunk keeps the exact source text. The new chunker
  and the move from **BGE to Voyage-4-lite (2048-d)** took **silent chunk truncation from 27.9% to
  none**; on the new chunks BGE would still have cut 9.3%.
  → [`docs/chunking-strategy.md`](docs/chunking-strategy.md)
- **Retrieval (T1b)** — hybrid **dense + BM25 → RRF → Voyage rerank-2.5 → top 10**. T1b won
  **30/36 pairwise** comparisons; reranking alone was worth **+21 points**. A two-stage LLM-routing
  variant was *measured and skipped* (competitive, but ~34 s latency). → [`docs/retrieval-strategy.md`](docs/retrieval-strategy.md)
- **The augmentation** — a grounded **code-runner agent** + Playground, designed from a real gap and
  measured ON vs OFF. → [`docs/augmentation-decisions.md`](docs/augmentation-decisions.md)
- **Evaluation** — triangulated judges (LLM faithfulness + deterministic coverage + a human probe).
  → [`docs/evaluation-strategy.md`](docs/evaluation-strategy.md)

---

## Results

All measured **live through the production pipeline** (`POST /query`); evidence in
[`evaluations/eval_results/`](evaluations/eval_results/):

| Metric | Result |
|---|---|
| Production faithfulness (LLM judge) | **0.900** (5 Dec 2026, judge Gemini 3.8 Flash; 0.992 in June, judge Gemini 2.5 Flash) |
| Production answer-coverage (deterministic) | **0.935** (5 Dec 2026; 0.941 in June) |
| Agent success: first-attempt → with self-correction | **7/10 → 9/10** (+20 pts; 5 Dec 2026, Gemini 3.8 Flash; 5/10 → 10/10 in June, Gemini 2.5 Flash) |
| Agent grounding (cited chunks mention the API) | **93%** (25/27) |
| Fix-with-AI on broken snippets | **3/3** |
| Soak (20-call mixed session) | **0 × 5xx** |
| Concurrent load (8 simulated sessions at once, 3 questions each, + 2 agents) | **0 × 5xx** |

The faithfulness, coverage and Agent rows are from 5 December 2026; the other rows are from June. Gemini wrote
all of those answers. **The live site has answered with OpenAI `gpt-6-luna` since 28 December 2026**, chosen
from a side-by-side test (12 questions, asked 3 times each, on the current corpus; judge: Gemini 3.8 Flash):

| Model | Faithfulness | Completeness | Median time | Cost per 1,000 answers |
|---|---|---|---|---|
| Gemini 3.8 Flash (before) | 0.885 | 0.616 | 15.8 s | $23.50 |
| **`gpt-6-luna`, with a note asking for fuller answers (live)** | 0.900 | 0.615 | **6.4 s** | **$1.30** |

Twelve questions are too few to call either one better on quality. The gain is speed and cost (at January 2027
prices). → [`model_comparison.json`](evaluations/eval_results/model_comparison.json),
[`docs/production-decisions.md`](docs/production-decisions.md)

**Honest findings** (named, not buried): the semantic cache is tuned for **zero wrong-answer serving
over hit-rate**; a human-in-the-loop probe found a robustness gap the agent's self-tests missed
(negative pagination); the Opik online-eval rule flagged a live answer at hallucination 0.85 — the
guardrail does real work. The full limitations list lives in [`wiki/feature-coverage.md`](wiki/feature-coverage.md).

---

## Quickstart

**Prerequisites:** Python 3.11.5–3.13, [`uv`](https://github.com/astral-sh/uv), and accounts for the
services below (free tiers suffice).

```bash
# 1. Install deps
uv sync --extra dev

# 2. Configure secrets
cp .env.example .env        # then fill in your keys

# 3. Verify environment, Qdrant collection, and Redis (creates the cache index)
uv run python scripts/01_verify_environment.py
uv run python scripts/02_verify_collections.py
uv run python scripts/03_setup_redis.py

# 4a. Run with Docker (backend, frontend and the runner that executes generated code)
docker compose up backend frontend --build   # starts the runner too

# 4b. …or no Docker, two terminals:
#   Terminal 1 — backend (FastAPI → http://localhost:8000, docs at /docs)
uv run uvicorn app.main:app --port 8000 --reload
#   Terminal 2 — frontend (Streamlit → http://localhost:8501); run from frontend/ so the theme loads
cd frontend && uv run streamlit run app.py
```

| Service | Vars | Where |
|---|---|---|
| Qdrant | `QDRANT_URL`, `QDRANT_API_KEY` | self-hosted (production: `deploy/`), or https://cloud.qdrant.io |
| Voyage AI | `VOYAGE_API_KEY` | https://dash.voyageai.com |
| OpenAI (writes the answers) | `OPENAI_API_KEY` | https://platform.openai.com/api-keys |
| Anthropic Claude (backup model and judge) | `ANTHROPIC_API_KEY` | https://platform.claude.com/settings/keys |
| Redis (with search) | `REDIS_HOST/PORT/PASSWORD/SSL` | Redis 8 self-hosted (production: `deploy/`), or https://redis.io/cloud with "Search & Query" |
| Opik | `OPIK_API_KEY`, `OPIK_WORKSPACE` | https://www.comet.com → Opik |

Deploying your own copy? See [`DEPLOY.md`](DEPLOY.md) (production: five services from `deploy/docker-compose.prod.yml`, backend, frontend, runner, Qdrant and Redis; the Railway steps there are historical).

---

## Tests

```bash
# Hermetic unit tests (default — no network, no keys; about 90 s on a laptop)
uv run pytest

# Integration tests — need a local RediSearch container (stand-in for Redis Cloud)
docker compose --profile test up -d redis-test
REDIS_HOST=localhost REDIS_PORT=6380 REDIS_SSL=false uv run pytest -m integration
```

Ruff-clean, with a **90% coverage gate** enforced in [CI](.github/workflows/ci.yml). `make check` runs what CI runs.

---

## Documentation

| Doc | Covers |
|---|---|
| [Developer wiki](https://github.com/olaheavy-dev/fastpilot/wiki) ([`wiki/`](wiki/)) | architecture, endpoints, conventions, testing, feature coverage (start here) |
| [`docs/scoping.md`](docs/scoping.md) | the problem, the user, the corpus |
| [`docs/chunking-strategy.md`](docs/chunking-strategy.md) · [`docs/retrieval-strategy.md`](docs/retrieval-strategy.md) | chunking + the T1b retrieval pipeline |
| [`docs/production-decisions.md`](docs/production-decisions.md) | every production service as an add/skip decision |
| [`docs/augmentation-decisions.md`](docs/augmentation-decisions.md) · [`docs/evaluation-strategy.md`](docs/evaluation-strategy.md) | the agent augmentation + triangulated eval |
| [`docs/iteration-log.md`](docs/iteration-log.md) · [`evaluations/dogfood_log.md`](evaluations/dogfood_log.md) | build history (real failure→fix stories) + real-usage log |

---

<div align="center">
<sub>Built by <b>Sunkanmi Olawuwo</b> · MIT licensed · originally the capstone for a RAG accelerator program.</sub>
</div>
