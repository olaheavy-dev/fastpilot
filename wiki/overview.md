# Overview

> High-level map of FastPilot: what it is, why it exists, the tech stack, and how the
> pieces fit. For the deep dives, follow the cross-links to [[component-architecture]],
> [[endpoint-summary]], and [[feature-coverage]].

## What it is

**FastPilot** is a production **RAG (Retrieval-Augmented Generation)** system that doubles
as a learning companion for [FastAPI](https://fastapi.tiangolo.com/). Its tagline —
*"Learn FastAPI, fast."* — describes a loop that closes the gap between reading and running:

| Mode | Verb | What it does |
|---|---|---|
| 💬 **Chat** | *understand* | Cited answers grounded in the FastAPI corpus; every claim carries a `[n]` source. |
| ▶️ **Agent** | *watch* | Writes, runs, and **self-corrects** real code in a sandbox; the user watches it debug. |
| 🧪 **Playground** | *practice* | The user edits the agent's code and re-runs it in the same sandbox. |

## Why it exists (the problem)

FastAPI knowledge is **fragmented and unverified**: it lives across the official docs,
example repos (the full-stack template), and GitHub issues/discussions — and *reading*
docs doesn't prove understanding. The only way to verify understanding is to run code,
which means leaving the docs. FastPilot pulls retrieval + generation + a code sandbox into
one loop so a learner can ask, watch working code get produced, and then tinker. Full
framing — the problem, the user, and the corpus (4 sources; production since 25 Dec 2026: 524 docs → 3,121 chunks; the original May corpus: 514 docs → 4,232 chunks, 4,241 in the 23 Nov 2026 rebuild) — is in
the [scoping essay](https://github.com/olaheavy-dev/fastpilot/blob/main/docs/scoping.md).

## Tech stack

| Layer | Choice | Notes |
|---|---|---|
| Frontend | **Streamlit** | Three views (Chat / Agent / Playground); pure-Python SSE client. |
| Backend | **FastAPI** | App-factory pattern; SSE streaming; graceful degradation. |
| Vector DB | **Qdrant** (self-hosted on the VPS since Nov 2026; Qdrant Cloud before) | Hybrid (dense + sparse/BM25) retrieval with native prefetch. |
| Embeddings + rerank | **Voyage AI** | `voyage-4-lite` (2048-d dense) + `rerank-2.5`. |
| Generation | **OpenAI**, with **Anthropic Claude** as backup | `gpt-6-luna` answers (live since 28 Dec 2026, #161); the backup is `claude-haiku-5-5`, which is also the evaluation judge. The monthly refresh uses the same models. Gemini was removed from `main` on 29 Dec 2026 (#183); the live site keeps it as the backup until the next deploy. |
| Memory + cache | **Redis 8** (self-hosted on the VPS since Nov 2026; Redis Cloud before) | Conversation sliding window + HNSW semantic cache (RediSearch). |
| Observability | **Opik / Comet** | Tracing, prompt versioning, feedback scores, online-eval rule. |
| Packaging / deploy | **uv · Docker** | Three services (backend, frontend, runner); the original Railway deploy is offline; production runs on the VPS at fastpilot.olaheavy.dev (since 24 Nov 2026). See `DEPLOY.md`. |

## System architecture

```mermaid
flowchart LR
    U([User]) --> FE[Streamlit frontend<br/>Chat · Agent · Playground]
    FE -- HTTP / SSE --> BE[FastAPI backend<br/>app factory]

    subgraph Backend services
      BE --> RP[RAG pipeline<br/>T1b hybrid + rerank]
      BE --> SC[Semantic cache]
      BE --> CV[Conversation memory<br/>+ query rewrite]
      BE --> QR[Query router<br/>classify + prompt]
      BE --> AG[Agent orchestrator<br/>+ RunnerClient]
    end

    AG -- Unix socket --> RN[Runner sidecar<br/>no network · no keys<br/>read-only FS]

    RP --> QD[(Qdrant<br/>hybrid retrieval)]
    RP --> VO[Voyage<br/>embed + rerank-2.5]
    RP --> GM[main LLM, LLM_MODEL<br/>generate; Claude as backup]
    SC --> RD[(Redis 8)]
    CV --> RD
    BE --> OP[[Opik / Comet<br/>tracing · prompts · feedback]]
```

State lives in **Qdrant and Redis**, which run as two more containers on the same server, on an internal network
(managed cloud services until Nov 2026). The backend, frontend and runner hold no lasting state, so they can be replaced
at any deploy. Each backend service
**degrades internally** — missing credentials or a downed Redis don't crash startup;
`/health` reports the truth instead (see [[component-architecture]] → *Resilience*).

## Request flow at a glance

`POST /query`:
`InputGuard → rewrite-if-follow-up → semantic-cache lookup → (on miss) classify ∥ retrieve
→ build prompt → generate → cache → persist turn → dogfood-log → respond`.
The streaming variant (`/query/stream`) emits the same pipeline as Server-Sent Events.
Detailed sequence in [[endpoint-summary]].

## Repository layout

```
app/            FastAPI backend (services/, components/, augmentations/, prompts/)
corpus/         Corpus build and the monthly refresh (see corpus-refresh): sources, chunker, categoriser, indexing, stages
frontend/       Streamlit app (chat + agent_view + playground_view + api_client)
scripts/        Operational + eval scripts (verify env, reindex, run evals, soak tests)
tests/          The test suite (hermetic by default; integration/live/visual markers)
docs/           Design decision docs (chunking, retrieval, production, augmentation, eval)
evaluations/    Eval instruments (judge, metrics, golden set), HTTP runners (run_rag, run_agent), results (evidence), dogfood log
wiki/           This developer wiki
```

The monthly corpus refresh (`corpus/`, `evaluations/`) is described in [[corpus-refresh]].

## Where to go next
- New here? Read [[onboarding]].
- Building a feature? [[component-architecture]] + [[coding-conventions]].
- Touching the API? [[endpoint-summary]] (+ the contract in `raw/openapi.json`).
- Adding/changing tests? [[testing-strategy]].
- What's done vs deferred? [[feature-coverage]].
