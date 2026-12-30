# Feature Coverage

> Inventory of what's built vs deferred, plus the measured results and honest limitations.
> The "why" behind each design choice lives in `docs/` and [[component-architecture]].

## Implemented ✅

### Product modes
- **Chat** — cited, grounded answers (`[n]` sources); streaming + non-streaming.
- **Agent** — grounded code-runner: plan → retrieve → write → run → self-correct (≤2 fixes)
  → explain, streamed as a live timeline.
- **Playground** — edit + run the agent's code in the same sandbox; LLM "fix from traceback".

### Retrieval + generation
- **Hybrid chunking** — AST (tree-sitter) for code, markdown-aware recursive for prose (chunker version 2 from 5 Dec 2026: 3,296 chunks on the May corpus, against 4,241 with the old one; production has 3,121 since 25 Dec 2026);
  the new chunker and the BGE→Voyage-4-lite move took silent truncation from 27.9% to none (BGE would still have cut 9.3% of the new chunks).
  ([full essay](https://github.com/olaheavy-dev/fastpilot/blob/main/docs/chunking-strategy.md))
- **T1b pipeline** — dense + BM25 → RRF → Voyage rerank-2.5 → top 10; won 30/36 pairwise, rerank +21.
  ([full essay](https://github.com/olaheavy-dev/fastpilot/blob/main/docs/retrieval-strategy.md))
- **Retrieval-confidence guard** — latency-free `low_confidence` flag (CRAG slice).
- **Query router** — classification + type-specific prompts.

### Production system
- **SSE token streaming** (chat + agent), with mid-stream disconnect cancellation.
- **Semantic cache** — Redis HNSW, safety-tuned threshold.
- **Conversation memory** — sliding window + conditional follow-up rewrite.
- **Security** — prompt-injection InputGuard + PII OutputValidator.
- **Sandboxed executor** — subprocess with an AST import allowlist (a filter, not a boundary),
  scrubbed env, privilege drop when root, CPU/memory/process limits and a bounded timeout.
- **Runner sidecar** — the boundary: a separate container (no network, no keys, read-only FS,
  dropped capabilities, two uid slots) that runs the code; the backend fails closed if it is down.
  ([[component-architecture]])
- **Kill switches** — `AGENT_ENABLED` and `PLAYGROUND_ENABLED` (backend 404 + frontend hides the mode).
- **Rate limiting** — per visitor address (issue #12): Chat 15/day, Agent 2/min + 5/day, Playground
  3/min + 30/day. ([[component-architecture]])
- **Graceful degradation** — every service degrades; `/health` reports truth.
- **Observability** — Opik tracing, prompt versioning/registry, feedback scores, online-eval rule.
- **Live site** — [fastpilot.olaheavy.dev](https://fastpilot.olaheavy.dev) on the founder's VPS since 24 Nov 2026,
  with Chat, Agent and Playground public and self-hosted Qdrant and Redis (infra Phase 22c).
- **Two model companies** — OpenAI `gpt-6-luna` answers, Claude (`claude-haiku-5-5`) is the backup for any failure before the first
  token (28 Dec 2026, #161; the backup was Gemini at first). ([[component-architecture]])
- **Clear failure messages** — a failed answer says so, in Chat, Agent and Playground (#160, #162, #164).

### Corpus refresh and live checks
- **Monthly corpus refresh** — fetch, stop if too little changed, build, evaluate, compare, publish or stop, on GitHub Actions; the server
  installs a published version within a day and rolls back if its search check fails. Live corpus:
  `corpus-2026-12-24`. First scheduled run: 2 Jan 2027. ([[corpus-refresh]])
- **Live checks** — site up (scheduled every 15 minutes), corpus healthy (daily), a real question answered (daily); a
  failure opens an issue or fails the run. ([[uptime-check]], [[corpus-refresh]])

### Engineering
- **Test suite**, hermetic by default; **90% coverage gate** in CI; ruff-clean. ([[testing-strategy]])
- **Dockerized** three-service topology (backend, frontend, runner), with images published for every merge and pinned
  by commit in production; Railway deploy config kept as history (`DEPLOY.md`).
- **Demo video** — 2 min 16 s, narrated, with captions (28 Nov 2026, #20): `docs/assets/demo/`.
- **3D film** — 58 seconds, animated, with captions (29 Dec 2026): `docs/assets/film/`.
- **Eval harness + evidence**: instruments and golden set in `evaluations/`, scripts in `scripts/05`–`12`; reference answers are private.
- **Dogfood logging** + harvested log (`evaluations/dogfood_log.md`).

## Measured results
All measured **live through the production pipeline** (`POST /query`); evidence in
`evaluations/eval_results/`. The instrument — a triangulated eval (LLM faithfulness +
deterministic coverage + a human probe) — is described in the
[evaluation-strategy essay](https://github.com/olaheavy-dev/fastpilot/blob/main/docs/evaluation-strategy.md):

| Metric | Result | Evidence |
|---|---|---|
| Production faithfulness (LLM judge) | **0.900** (5 Dec 2026, judge Gemini 3.8 Flash; 0.992 in June, judge Gemini 2.5 Flash) | `production_parity.json` |
| Production answer-coverage (deterministic) | **0.935** (5 Dec 2026; 0.941 in June) | `production_parity.json` |
| Agent success: first-attempt → with self-correction | **7/10 → 9/10** (+20 pts; 5 Dec 2026, Gemini 3.8 Flash; 5/10 → 10/10 in June, Gemini 2.5 Flash) | `agent_eval.json` |
| Agent grounding (cited chunks mention the API) | **93%** (25/27) | `agent_quality.json` |
| Fix-with-AI on broken snippets | **3/3** | `agent_quality.json` |
| Soak (20-call mixed session) | **0 × 5xx** | `soak_session.json` |
| Concurrent load (8 simulated sessions at once, 3 questions each, + 2 agents) | **0 × 5xx**, metrics reconcile | `concurrent_soak.json` |

Gemini wrote the answers in this table. The live site has used `gpt-6-luna` since 28 Dec 2026: in a side-by-side test it
scored 0.900 on faithfulness against Gemini's 0.885, too close to call on 12 questions, at 6.4 s against 15.8 s.
Figures: `docs/production-decisions.md`.

## Deferred / planned 🔜
Tracked here (and as plans in [[plans/README]] when picked up):

| Item | Why deferred |
|---|---|
| **MCP server** (#30) | Lets other AI tools search this corpus. Design first, then a local version, then a hosted one. |
| **Playground keystroke autocomplete** | Streamlit rerun + iframe latency; UX nicety. |
| **Broader multi-user dogfooding** | Current evidence is single-user (the builder); logging path is proven. |

## Honest limitations (named, not hidden)
- **The sandbox scan is not a security boundary** — confirmed escapes reach a shell, files and the
  network; one (run-time strings evaluated as annotations) cannot be closed by any static scan.
  The boundary is the runner sidecar. Escaped code can still use the runner's CPU and memory, within
  its limits.
  ([[component-architecture]])
- **Cache is conservative by design** — threshold 0.16 favours zero wrong-answer serving over
  hit-rate; the paraphrase/near-miss embedding bands overlap.
- **Agent self-verification only tests what it thought to test** — a human probe found a
  negative-pagination gap the agent's own tests missed (`human_verification.json`).
- **Small golden set** — 12 questions show large differences, not small ones; repeated asks vary by about 0.03 on
  faithfulness, half of it from the judge (#109).
- **Single-user dogfooding** — genuine usage evidence, but one user.

> When any of these changes, update this page **and** note the change in [[log]] (per
> [[CLAUDE.md]] rule 8).
