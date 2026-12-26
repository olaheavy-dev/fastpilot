# FastPilot Wiki — Index

The developer wiki for **FastPilot** — a production RAG learning companion for FastAPI.
New here? Start with [[onboarding]], then [[overview]]. This index lists every page; keep it
current when you add or rename one (see [[CLAUDE.md]] rule 3).

## Pages

| Page | What it covers |
|---|---|
| [[onboarding]] | Read-me-first article: mental model + how to get productive fast. |
| [[overview]] | High-level project map — purpose, tech stack, system architecture. |
| [[component-architecture]] | The building blocks under `app/` (services, components, augmentations, prompts) and how they collaborate. |
| [[corpus-refresh]] | The monthly corpus refresh: stages, local run, safety rules, settings-migration runbook, founder's monthly checklist. |
| [[endpoint-summary]] | HTTP API surface, request/response schemas, and data flow (SSE contracts). |
| [[coding-conventions]] | The house style — typing, lint rules, patterns, error handling. |
| [[dependency-updates]] | Dependabot alerts and weekly update PRs: the config, the constraints step every `uv` PR needs, merge rules, extra checks for search packages. |
| [[uptime-check]] | The 15-minute public check of fastpilot.olaheavy.dev (`uptime.yml`): why it runs here, what it proves, who gets the failure emails; and the daily question that tests a real answer (`answer-check.yml`). |
| [[testing-strategy]] | Test tiers/markers, hermetic fixtures, fakes, coverage gate. |
| [[feature-coverage]] | Inventory of implemented vs deferred features + measured results + honest limitations. |
| [[log]] | Chronological record of sessions and notable changes. |
| [Status](../docs/planning/status.md) | Current state, planned work (diagram) and founder to-dos; updated by every PR that changes them. |

## Folders

| Folder | Purpose |
|---|---|
| `raw/` | **Immutable** source documents / API contracts. Never edited — see [[raw/README]]. Holds `openapi.json` (the live OpenAPI 3.1 contract). |
| `plans/` | Forward-looking implementation plans, one per file. Starts empty — see [[plans/README]]. |
| `assets/` | Diagram/image assets referenced by wiki pages (most diagrams are inline Mermaid). |

## Related docs (outside the wiki)
- `README.md` — public-facing project landing page.
- `docs/` — original design-decision essays: `scoping`, `chunking-strategy`,
  `retrieval-strategy`, `production-decisions`, `augmentation-decisions`, `evaluation-strategy`,
  `iteration-log`.
- `DEPLOY.md` — three-service deploy notes (backend, frontend, runner), historical Railway steps and the demo-recording guide.
- `evaluations/` — eval instruments (judge, metrics, golden set), eval results (evidence) + dogfood log; `corpus/` — the corpus build code (see [[component-architecture]]).
