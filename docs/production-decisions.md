# Production Decisions

> One entry per production service: **added or skipped**, with rationale and evidence.

Every production service below is an explicit **add** or **skip** with a reason and evidence — not
a template default. Components live in `app/services/` and `app/augmentations/`.

### SSE streaming — **added**
**Why:** answers run 1.7k–10k chars; streaming token-by-token makes the wait legible instead of a
30-second blank. **How:** `text/event-stream` with the standard SSE event protocol
(`session / rewrite / cache_status / classification / context / token / done / error`), consumed in
Streamlit via `requests.post(..., stream=True)` + `iter_lines()`. **Hardening:** a mid-stream
disconnect cancels the producer task; once tokens have emitted we surface the error rather than retry
(no garbled double-answer). **Evidence:** SSE event-order + post-emit-failure tests in
`tests/test_pipeline.py` / `test_api.py`.

### Semantic cache — **added, threshold calibrated**
**Why:** repeated/paraphrased questions are common for a learning tool; a cache answers them instantly
at ~$0. **How:** Redis HNSW/KNN over voyage-4-lite query embeddings (`FT.CREATE`/`FT.SEARCH`); a miss
embeds the query **once** and reuses that vector for retrieval + cache-set (verified byte-identical,
cosine 1.000000) — saving the 2 redundant re-embeds per miss (retrieval + cache-set). **Calibration:** the paraphrase/near-miss
distance bands *overlap* (a true paraphrase at 0.31 sits beyond the closest near-miss at 0.23), so the
strict "100% paraphrase / 0 near-miss" target is unachievable with this embedder. We chose **safety**
(zero wrong-answer serving) and set the threshold to **0.16** (4/6 paraphrases hit, 0/6 near-misses,
0.068 margin) — 4× the hit-rate of the original 0.06 with no wrong-answer risk. **Evidence:**
`evaluations/eval_results/cache_threshold.json`; a live paraphrase hit observed during the soak.

### Conversation memory + conditional rewrite — **added**
**Why:** follow-ups ("can it be an integer?") are meaningless without history. **How:** Redis-backed
windowed memory per `session_id` (TTL 24h); a follow-up turn is rewritten to a standalone query before
retrieval, a first turn is not (no phantom rewrite). **Honest detail:** refusals don't pollute memory —
a refused first turn stays a true first turn. **Evidence:** the dogfood log shows live rewrites
resolving referents ("can it be an integer?" → "Can a query parameter with a default value be an
integer?").

### Query router — **added**
**Why:** a FACTUAL question and a CODE_GENERATION request deserve different prompts/temperature. **How:**
a lightweight classifier tags each query (FACTUAL / HOW_TO / TROUBLESHOOTING / CODE_GENERATION) and
selects the matching versioned prompt; defaults safely to FACTUAL on a parse failure. **Evidence:**
router parse-edge tests; classification spans visible in Opik.

### Redis graceful degradation — **design choice**
**Why:** a downed Redis must not 5xx a learning session. **How:** missing creds or a *runtime* Redis
failure demote the cache and conversation memory to in-memory/no-op symmetrically — `/health` reports
`degraded` honestly rather than crashing. **Evidence:** degradation tests assert no 5xx;
runtime-demote tests in `tests/test_services.py`.

### Security guards — **added**
**Why:** a public RAG endpoint invites prompt injection. **How:** the `InputGuard` (prompt-injection
regex, tightened to avoid false refusals on real FastAPI questions like "I always forget…"; since 24 Dec 2026
"you are now making…" is allowed, because it dropped a maintainer's comment from the corpus; any text with those words now passes this pattern,
in live questions too, founder: "Allow 'you
are now making' (Recommended)") on both
`/query` and `/query/stream`, polite structured refusals (200, not 500); `OutputValidator` PII pass on
agent output. **Evidence:** 12-injection / 11-benign suite; a soak injection refused as `200 + refused`,
never a 5xx.

### Sandboxed code executor (D6) — **added** (the augmentation)
**Why:** the gap was that `CODE_GENERATION` answers were *unverified* — users still had to run the code.
**How:** AST denylist (denied imports/calls/builtins **plus** dunder-attribute and reflection-builtin
blocking, so `().__class__…__subclasses__()`, `getattr`, and `open` are rejected at scan) → `python -I`
subprocess isolation (scrubbed env, temp-dir cwd, own process group) → `RLIMIT` CPU/AS/FSIZE →
wall-timeout `killpg` → socket-guard prelude. Generated code self-verifies in-process with `TestClient`
(D7) so "running" never binds a port. **Honest limit:** a pure in-process Python sandbox is
defense-in-depth, **not a hard boundary** — the common reflection escapes are closed and the blast
radius is capped (no secrets in env, no network), but only OS isolation guarantees it; the documented
production-grade path is a Docker backend (`--network none --memory 256m`), deferred only because
Railway has no docker-in-docker. **Evidence:** safety suite (loop killed, network
blocked, denylist + reflection escapes + `open` all rejected pre-exec, temp-dir isolation); full
write-up in [`augmentation-decisions.md`](augmentation-decisions.md).
**Update 2026-11-22:** a review found shell escapes the denylist missed (`posix.system`, `os.spawn*`,
`os.posix_spawnp`, `__builtins__.eval`, an aliased `eval`, `typing.sys`, `asyncio.subprocess`). The scan
is now an import **allowlist** plus a reflection / dangerous-attribute / code-in-string denylist, and the
child drops to `nobody` when the server is root. A second, fresh-context review then confirmed more
escapes, including one no static scan can close (a string built at run time and used as a type
annotation, which FastAPI evaluates as code), and that the drop protects the keys only when the
server is root. **Conclusion: the scan is a filter, not a boundary.** The boundary will be a runner
sidecar container; until then `AGENT_ENABLED` and `PLAYGROUND_ENABLED` stay off on public hosts.
Regression tests for each finding are in `tests/test_executor.py`.
**Update 2026-11-22 (runner sidecar built):** the boundary now exists. Code runs in a separate `runner`
container (no network, no keys, read-only filesystem, `cap_drop: ALL` plus four needed capabilities,
`no-new-privileges`, 768 MB memory, 128 processes). The backend reaches it over a Unix socket and fails
closed when it is down. Each of two slots has its own uid (61001, 61002), so one visitor cannot read
another's files or process memory; after every run leftover processes are killed and the slot's files are
deleted, and a failed clean-up holds the slot back and restarts the runner. A startup gate turns Agent
and Playground off if code would run inside the backend and that is not explicitly allowed
(`ALLOW_LOCAL_EXECUTOR`). Proof tests (`tests/test_runner_integration.py`, `-m integration`, need
Docker) check no network, no keys, a read-only filesystem and the slot isolation. **What it does not
guarantee:** escaped code can still use the runner's CPU and memory, within its limits, and the scan in
front of it is still only a filter. The built design is in
`docs/superpowers/specs/2026-11-22-runner-sidecar-design.md`. Agent and Playground should not go public
until the VPS move (after infra PR #85) is done. Issue #12 (the rate limit) is fixed; see the D11 update
below. The demo is not live.
*(Update, 24 Nov 2026: the VPS move is done; FastPilot is live at fastpilot.olaheavy.dev with Agent and Playground on, after the runner proofs passed. See infra Phase 22c.)*

### Playground (D11) — **added, with a threat model**
**Why:** turns the agent's sandbox into a user-facing "now *you* tweak it" surface — the strongest demo
beat. **Threat model for user-submitted code:** identical AST-scan + sandbox path as the agent, plus
caps (10 KB, 15 s wall, 3 runs/min/session), no secrets in the subprocess env, and a `PLAYGROUND_ENABLED`
kill switch that 404s the endpoint without a redeploy. The only added dependency (`streamlit-monaco`),
contained to one view with a `st.text_area` fallback. **Evidence:** oversize / rate-limit / denylist /
disabled-404 guard tests.

**Update 2026-11-23 (issue #12, rate limits per visitor address).** The limit used to count per
`session_id`, a value the browser sends, so a client could send a new id each time and skip it. The
browser never talks to the backend (Streamlit's server does), so the frontend now forwards the visitor's
address and the backend counts per address. Founder's choices, 23 Nov 2026, each the recommended option:
- **Trust:** "Shared secret (Recommended)". The backend believes the forwarded address only with a
  matching `FRONTEND_PROXY_KEY`; otherwise it uses the connection's own address. Safe even if the backend
  port opens by mistake.
- **Agent limit:** "Own limit, 2 a minute (Recommended)". The Agent had no limit; an Agent run is far
  heavier than a Playground run.
- **Redis down:** "Fall back to memory (Recommended)". The limiter used to allow everything on a Redis
  error; now it counts in-process, so an outage cannot switch the limit off.
- **IPv6:** "Group by /64 block (Recommended)". One connection usually gets a whole /64.
- **Daily caps:** asked "how many questions per day is an ip address allow - 10 or 15 is fine?", then
  chose "15 a day (Recommended)" for Chat and "Yes: Agent 5, Playground 30 (Recommended)".

What is stored: each counter's Redis key holds a keyed hash (HMAC-SHA256 with `FRONTEND_PROXY_KEY`) of
the address, not the address, and expires a few seconds after its window ends (a day counter by just
after midnight UTC). Blocked calls are taken back off, so they use up no quota. The check runs in a
worker thread with Redis timeouts (3 s connect, 5 s read), so a slow Redis cannot stall other requests.
Known limits: visitors behind a shared address (for example, many mobile users behind one carrier IPv4
address) share one budget; a host given a large IPv6 block (/48) gets many /64 budgets.

Limits now: Chat 15 a day; Agent 2 a minute and 5 a day; Playground 3 a minute and 30 a day (`/execute`
and `/fix` together). Days reset at midnight UTC. Any limit set to 0 is off. Code:
`app/augmentations/rate_limit.py`, `app/augmentations/client_identity.py`, `frontend/visitor.py`. The
"3 runs/min/session" above is the original design, kept for history.

### T3 two-stage LLM routing — **skipped** (honest cost/benefit)
**Why skipped:** T3 was competitive on retrieval but ran **~34 s/query** (vs T1b's ~11 s) from the extra
LLM routing hop — unacceptable for an interactive learning tool, and the evaluation showed T1b already
wins *answer quality* (T3's edge is exact-file retrieval, which the LLM judges can't even see). Production
runs **T1b**. See [`retrieval-strategy.md`](retrieval-strategy.md).

### Retrieval-confidence guard — **added** (the right-sized slice of CRAG)
**Why:** the one real retrieval failure mode left is *off-corpus* queries — ask something the FastAPI corpus
doesn't cover and retrieval returns weak chunks, risking a plausible-but-ungrounded answer. **How:** the
reranker already scores every chunk 0–1, so the guard is **deterministic and latency-free** — no extra LLM
call. If the best reranked chunk falls below `retrieval_confidence_min` (0.3; in-domain top scores run
~0.5–0.85), the response carries `low_confidence=true` and the UI shows a caution ("may be outside the FastAPI
docs — double-check"). **Evidence:** `_confidence_meta` unit-tested (low scores flag, in-domain don't); the
frontend caution is hermetically tested.

### CRAG corrective retrieval — **considered, declined**
**What it is:** grade retrieved docs with an evaluator and, on poor retrieval, take corrective action
(re-retrieval, query refinement, or **web search**). **Why declined here:** (1) retrieval isn't the weak link —
production `answer_coverage` is **0.941** and faithfulness **0.992**, so there's little bad retrieval to
rescue; (2) the corpus is **closed and curated** (514 FastAPI docs) — CRAG's signature web-search fallback
would **break the value prop** (grounded in the official docs, every claim `[n]`-cited) by injecting
un-citable web content; (3) it adds a **per-query LLM grader call** to a latency-sensitive path we already
trimmed (see T3). The genuinely useful slice — *knowing when retrieval is weak* — is captured by the
deterministic **retrieval-confidence guard** above, at zero latency and with no grounding risk. Full CRAG
(or a query-shape T1b/T3 router for the exact-file gap) is noted as future work in
[`retrieval-strategy.md`](retrieval-strategy.md).

## Observability — Opik (D8)

**Added.** A thin shim (`app/observability.py`) makes Opik fully optional: every helper
decides at *call* time whether to trace, so with the key unset or Opik down, every other
requirement still passes. It's wired four ways, each with dashboard evidence below (project
`fastpilot`, workspace `sunkanmi-daniel`; screenshots in [`opik/`](opik/)).

**1. Distributed tracing** — `@track` spans on the hot path (`rewrite_if_needed`,
`cache-lookup`, `classify`, `retrieve`, `generate`) nest under a parent `rag-query` /
`rag-query-stream` trace; `set_thread_id` groups a conversation's traces into one thread.
The Phase-4 evals alone produced **48 traces / 210 spans at a 0% error rate** (p50 7.5s).

![Project overview — 48 traces, 0 errors, latency + per-span volume](opik/01-dashboard-overview.png)
![Traces — rag-query + agent traces, 0% error rate](opik/02-traces-list.png)
![Spans — generate / retrieve / classify / cache-lookup / rewrite_if_needed with structured I/O](opik/03-spans-list.png)
![Span waterfall — one rag-query trace, nested spans](opik/04-span-waterfall.png)
![Threads — set_thread_id conversation grouping (the 6-message path-param follow-up chain)](opik/05-threads.png)

**2. Prompt versioning + hot-swap** — `register_prompts()` (now called explicitly in the app
lifespan) pushes each generation template to Opik's prompt library at startup (auto-versions on
change); `fetch_prompt()` pulls the latest at runtime (60s cache), so an edit in the Opik UI is
picked up on the next request with no redeploy. The flag is read through the module at call time,
so startup config is seen (a value-import would freeze it False).

Verified server-side via the Opik prompt API — all 4 templates registered and versioned
(commit hashes in [`opik/prompt-versions.json`](opik/prompt-versions.json)):
`rag-factual` `dd7b0a4e` · `rag-how-to` `747b4afd` · `rag-troubleshooting` `dd5a023e` ·
`rag-code-generation` `0fe056e6`. **Note:** Comet Cloud's *Prompt library UI* did not render
these SDK-registered prompts (a pre-existing prompt didn't show either — a platform rendering
quirk, not a registration failure); the API list endpoint returns all of them, and the runtime
`fetch_prompt → get_prompt` hot-swap path is confirmed live. The JSON above is the authoritative
evidence; `06-prompt-library.png` is optional if the UI later renders. The **Prompts tab on a
live trace** is the stronger proof that versioning is wired end-to-end — it shows the exact
prompt version attached to a `rag-query-stream` generation (verified: the trace context survives
the `asyncio.to_thread` hop where `build_prompt` runs, so the link lands on the right trace).

![Linked prompt on a live rag-query-stream trace (Prompts tab)](opik/06b-linked-prompt-trace.png)
![Prompt library — registered prompts + version history](opik/06-prompt-library.png)

**3. Feedback linking** — thumbs up/down → `/feedback` → `log_feedback_score` attaches a
`user_feedback` score to the answer's trace (joined by `trace_id`), closing the loop from a
user reaction back to the exact generation.

![Feedback score linked to its trace](opik/07-feedback-score.png)

**4. Online evaluation rule** — `fastpilot-hallucination`, an LLM-as-judge rule (the
`_trigger_eval` pattern), samples a fraction of live `rag-query` traces and scores each for
hallucination, so production traffic is continuously evaluated without a batch job. It's doing
real work: across sampled traces most score `Hallucination=0.0` (faithful to the retrieved
context) but at least one scored **`0.85`** — the rule flagged a likely hallucination on live
traffic, which is exactly the signal a production guardrail should surface.

![Online evaluation rule scoring live traces (one flagged at 0.85)](opik/08-online-eval-rule.png)

## Deployment

> **Update 2026-11-22:** the Railway deployment below is offline, and the free Qdrant Cloud and Redis
> Cloud databases lapsed. The project is moving to a self-hosted VPS (see *Decisions, 2026-11-22* at
> the end of this file). This section describes the original Railway setup. The stack now has a third
> service, the `runner` (see the D6 update above); it is not part of the Railway setup below.

**Railway, two services in one project**:
- **`frontend`** (Streamlit) — the **only** service with a public domain.
- **`backend`** (FastAPI) — **private**, reached by the frontend at `backend.railway.internal`; no
  public domain, so only the UI is internet-facing.
- Each service has its own `Dockerfile` and binds Railway's injected **`$PORT`** (`uvicorn … --port
  $PORT` / `streamlit … --server.port $PORT`) — hardcoding 8000/8501 is the #1 first-deploy failure,
  avoided here. Backend healthcheck on `/health`, restart-on-failure.

**State is managed, not deployed** (D4): conversation memory + semantic cache live in **Redis Cloud**,
the corpus in **Qdrant Cloud** — both reached over TLS, both the same instances dev uses. Nothing
stateful runs in a Railway container.

**Secrets** are set in the Railway dashboard, never in the repo: backend gets `QDRANT_URL/API_KEY`,
`GOOGLE_API_KEY` (until Gemini went, 28 Dec 2026; since then `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`), `VOYAGE_API_KEY`, `REDIS_*` (TLS), `OPIK_*`; frontend gets
`API_BASE_URL=http://backend.railway.internal:<PORT>`. `.env` and `.streamlit/secrets.toml` are git- and
gitingest-ignored.

**Local dev & CI parity:** `docker compose up backend frontend` mirrors the service topology (now three services: backend, frontend, runner)
against the same managed Redis/Qdrant; a profiled `redis-stack` container (port 6380) is a
RediSearch stand-in for `pytest -m integration` only — it is never used by the running app.

**Accepted tradeoff — cache-lookup RTT:** using managed Redis Cloud (vs an in-cluster Redis) adds a
network round-trip to every cache lookup. We accept it: the cache embeds the query *once* and reuses
that vector (no extra Voyage cost), the managed instance removes an ops burden, and the economics
still favour a hit (a cached answer is ~$0 + one RTT vs a full Voyage-rerank-Gemini generation).

> **Deployed verification:** deployed `/health` reports healthy and chat + agent mode stream end-to-end through
> Railway's proxy — verified on the public URL before recording the demo (SSE must arrive
> token-by-token, not as one buffered blob).

## Decisions, 2026-11-22 (relaunch after the free services lapsed)

Recorded from the founder's answers in the project review session.

| Decision | Founder's choice | Context |
|---|---|---|
| Where the live demo runs | "I have a VPS" | Railway returned 404; host on the founder's own VPS instead. |
| Sandbox before relaunch | "Fix it, then relaunch (Recommended)" | Shell escapes found in the denylist scan; fixed in the sandbox-allowlist PR. |
| Qdrant and Redis | "Self-host on the VPS (Recommended)" | The free cloud tiers went inactive (Qdrant refusing connections, Redis DNS gone). Self-hosted containers are never paused for being idle; needs backups. |
| VPS size | "4 GB+ RAM, Docker installed" | Room for backend, frontend, Qdrant and Redis Stack together. |
| Agent and Playground | "Keep both, add container isolation (Recommended)" | They are the core of the showcase. |
| How to isolate code runs | "Runner sidecar (Recommended)" | Per-run containers need the Docker socket, which the infra rules do not allow for apps. A separate runner container with no keys, an internal-only network and a read-only filesystem. |
| Staging vs production | "Replace staging with production (Recommended)" | One FastPilot stack at fastpilot.olaheavy.dev; fastpilot-staging.olaheavy.dev is retired. Saves RAM on the 4 GB server. |
| Qdrant/Redis backups | "Treat as rebuildable (Recommended)" | No backups: Qdrant is rebuilt with the reindex script, and Redis holds only cache and chat memory. |
| Timing of the VPS move | "After PR #85, behind Cloudflare (Recommended)" | Wait for infra Phase 21d-1, then move FastPilot as its own infra phase in Cloudflare edge mode. |
| Staging during the fix | "Stop the whole stack" | The staging stack ran the old sandbox as root with live keys; both containers were stopped on 2026-11-22 (`docker compose start` brings them back). |
| Rotate API keys | "Don't rotate" | No evidence of a leak; the founder chose to keep the current Gemini, Voyage and Opik keys. |
| Container images (23 Nov 2026) | "Public (Recommended)" | Publishing to `ghcr.io/sunkanmi-olawuwo/...` failed after the repository moved to `olaheavy-dev`. Images now publish to `ghcr.io/olaheavy-dev/fastpilot-{backend,frontend,runner}`, public: the repository is public and the images hold no secrets, so the server pulls them without a token. The packages came out public on the first publish (they took the public repository's visibility); a logged-out pull works (`DEPLOY.md`). The alternative (private, with a read-only token on the server) was turned down. |
| How to split the code work | "Two PRs: hardening now, runner next (Recommended)" | This PR hardens the executor and adds `AGENT_ENABLED`; the runner sidecar follows. |
| Runner memory budget | "256 MB per run, 2 at once, 768 MB cap (Recommended)" | Leaves about 2 GB for Qdrant, Redis, the backend and other apps on the 4 GB VPS. During the build the review showed the limit is per process, so each run is also capped at 48 processes. |
| Privacy between visitors | "Kill leftovers after every run (Recommended)" | Each slot has its own user; after every run its processes are killed and its files deleted. |
| Runner link | "Unix socket, runner has no network (Recommended)" | The runner has no network at all; the backend reaches it through a socket file. |
| Design approval | "Approve + visual page (Recommended)" | Runner design approved; a private visual page shows the before/after. |
| Build mode | "Subagent-driven (Recommended)" | A fresh builder and a fresh reviewer per task, then a whole-branch review. |
| When Codex reviews the runner work | "After the final review (Recommended)" | Codex reviews the PR once, after the whole-branch review's fixes. |
| Showcase plan | "Both, in stages"; video tool "Remotion"; website "Add GSAP scroll story" | Case-study page on the personal website first, demo and explainer video after the VPS move. Tracked in #20 and personal-website#161. Remotion and GSAP are new packages, so those PRs are founder-merge. |
| Showcase video route (26 Nov 2026) | "Remotion for everything" (over Foresight's HTML-card route, recommended, and captions only); Remotion's home "personal-website tools/explainers/ (Recommended)"; voice "Cloned voice, labelled (Recommended)" | #20 and personal-website#135 share one route: a Playwright walkthrough of the live site, recorded to a cloned-voice narration (Chatterbox, labelled AI-generated), edited in Remotion in the personal website with the explainer scenes. Outputs: a 3–4 min narrated demo for FastPilot and a 15–30 s silent captioned cut for the website (#161). OpenScreen dropped; no Remotion in FastPilot. Design: `docs/superpowers/specs/2026-11-26-showcase-video-design.md`. *(Voice replaced 28 Nov 2026: see "Narration voice".)* |
| API keys at launch (23 Nov 2026, infra Phase 22) | "Keep the current keys" (the recommended option was to rotate) | Reaffirms "Don't rotate". Spend and usage caps at Gemini and Voyage, set before launch, are the limit if a key ever leaked. *(Later: Voyage has no cap, only a budget alert; see "Voyage spend cap". Gemini: see "Gemini spend cap". Both 24 Nov 2026.)* |
| Opik on the public site (23 Nov 2026) | "On, with a privacy note" (recommended was off); wording "Short note" | Visitor questions and answers go to Opik. The Chat page says: "Questions and answers are recorded with Opik to improve FastPilot." (after the unchanged AI-generated line). The Agent and Playground pages add, after their sandbox line (founder: "Add to Agent + Playground lines (Recommended)"): "Tasks, code and answers are recorded with Opik to improve FastPilot." and "Code and error messages you send to Fix with AI are recorded with Opik to improve FastPilot." No retention period is stated on the site; the founder checks Opik's retention setting for the `fastpilot` project before go-live ("You check it before go-live (Recommended)") and it is recorded here. `DOGFOOD_ENABLED=false` in production, so no local copy of visitor text. |
| Lowest Python version (6 Dec 2026) | ">=3.11.5 (Recommended)" (over `>=3.12`, which matches CI and the images but means changing ruff, Pyright and the docs) | Dependabot alerts #139–#141 (`soupsieve`, two high, one medium) came from a fork in `uv.lock`: Python 3.11.0–3.11.4 resolved `soupsieve` 2.10, which has the flaws. Production (Python 3.12) already had 4.1.4. Raising `requires-python` from `>=3.11` to `>=3.11.5` drops the fork; 3.11 stays supported. |
| Backend telemetry (25 Nov 2026, #64) | Haystack: "Turn it off (Recommended)"; Opik's own Sentry crash reports: "Turn it off too (Recommended)"; "Force off (Recommended)" over defaulting | `app/__init__.py` forces `HAYSTACK_TELEMETRY_ENABLED=False`, `OPIK_SENTRY_ENABLE=false` and `HF_HUB_DISABLE_TELEMETRY=1`; an env file can't switch them on. Opik traces are unaffected. Found in the review of #61 (Streamlit usage statistics, also off). |
| Opik connection pings (26 Nov 2026, #62) | "Every 60 seconds (Recommended)" (over 5 minutes and 30 seconds) | `app/config.get_settings()` defaults `OPIK_CONNECTION_MONITOR_PING_INTERVAL` to 60 s (SDK default 10 s). The backend has two Opik clients (ours and `@track`'s), each pinging `is-alive/ping` on that timer whether or not there is traffic: about 15,850 pings a day before, about 2,880 after. After any failed send or ping, Opik holds every trace locally until the next successful ping and loses them if the backend stops first; 60 s caps that wait at a minute. An env file may set another value. |
| Fonts and the Monaco editor from our own site (26 Nov 2026, #65) | "Self-host both (Recommended)" (25 Nov); Monaco's files: "Download at build, checked (Recommended)"; version: "Keep 0.36.1, open follow-up (Recommended)" (#69) | Visitors' browsers no longer contact Google Fonts or jsDelivr. Source Sans 3 and JetBrains Mono (`.woff2`, OFL) are in `frontend/static/fonts/`, served at `/app/static/` (`enableStaticServing`). The frontend image downloads `monaco-editor` 0.36.1, checks its SHA-256, copies `min/vs` beside streamlit-monaco's page, and `frontend/monaco_patch.py` rewrites the jsDelivr address to `./monaco/vs` (the build fails if the address moved). The privacy note needs no change. |
| Base images pinned by digest (26 Nov 2026, #72) | "Pin all three + Dependabot (Recommended)" | Backend, frontend and runner use `python:3.12-slim@sha256:191083cd…` (Python 3.12.16, built 24 Nov 2026, already the base of the running `sha-7517b7a` image). Dependabot's weekly `docker` updates move all three pins in one pull request, with a 7-day cooldown, staying on 3.12. Before this, each build took whatever the tag pointed to that day. |
| Runner sizing on the shared server (23 Nov 2026) | "2 programs, 256 MB (today)" (recommended was 1 program, 192 MB) | No change to FastPilot's runner settings. Caps total 1,728 MB (backend 384, frontend 256, runner 768, Qdrant 256, Redis 64). Measured peaks: about 490 MB under normal traffic, 455 MB in the runner with two maximum-size programs at once. |
| Production updates (23 Nov 2026) | "Pinned tags via the helper (Recommended)" | No Watchtower: each update is a `sha-<commit>` tag deployed by the infra helper, which checks the compose file and env files first. |
| Redis in production (23 Nov 2026) | "Redis 8, pinned (Recommended)" | Redis Open Source 8 has search built in; licence RSALv2, SSPLv1 or AGPLv3 at our choice, and unmodified use inside our app fits all three. The semantic cache works on it (a repeat question answered from cache in 0.26 s). |
| Gemini key for production (23 Nov 2026) | "New key in my account (Recommended)" (changes "Keep the current keys" for Gemini only) | The old key (ends `…ev6w`, Google Cloud project `487771326818`) could not be found in any of the founder's accounts, so it could not be capped, watched or revoked; it also turned out to be on the **free tier** (20 requests a day on 2.5 Flash), and Gemini's terms allow only Paid Services for a public site serving the UK. Production uses a new key (ends `…WFEg`) in the founder's paid `fastpilot-prod` project. |
| Corpus refresh (23–24 Nov 2026) | Design and plan approved; build "Subagent driven but we start next session" | Monthly check, build only if changed; auto-publish when every gate passes, founder rolls back (a workflow button); storage "Private R2 for everything (Recommended)" (replacing GitHub Releases: full thread text written by others is not clearly licensed for bulk republishing); keep "3 + the bootstrap"; fixed corpus size (all-time best + recent); freshness probes report only; stale golden questions flagged and excluded (≥ 10 of 12); floors + re-run on a dip. Full text: `docs/superpowers/specs/2026-11-23-corpus-refresh-design.md`, plan: `docs/superpowers/plans/2026-11-24-corpus-refresh.md`, issue #29. |
| Landing page and MCP description (24 Nov 2026) | "Option 1 plus github docs and anything that will make it show on search engine" (option 1: "Chat first + About page (Recommended)") | Visitors land in Chat, which shows the value at once; a sidebar mode "About & connect" says what FastPilot is and gives the MCP setup for Claude Code, Codex and Copilot. `docs/mcp.md` on GitHub holds the exact setup, linked from the README. Streamlit pages are drawn in the browser, so search engines see little of them: findability comes from plain pages instead (the GitHub README, repository description and topics, a FastPilot project page on the personal website, and listing the hosted server in the MCP Registry). Built with the MCP server (#30). |
| Corpus updater check rate (24 Nov 2026) | "Daily (Recommended)" | The server only pulls (the firewall lock lets nothing in), so it must ask R2 for new versions; daily catches a new version or a rollback within about a day for one ~1 KB free read. Faster when needed: run the updater by hand over WireGuard. Hourly and every 15 minutes were the alternatives. |
| Which code the monthly evaluation runs (24 Nov 2026) | "Published image + warning (Recommended)" | The job runs the evaluation inside the backend image built from the same main commit (`ghcr.io/olaheavy-dev/fastpilot-backend:sha-<commit>`), so the scores describe what is deployed (the #27 bug came from images differing from the test install). The version records the image tag; the server's updater logs a warning when production runs a different backend tag but still installs. Alternatives: block until the tags match; a plain checkout. |
| Golden set and test fixtures (24 Nov 2026) | "Private, ids only in repo (Recommended)" | The golden set holds about 66,000 characters of other people's thread text with usernames. The repository keeps questions, reference answers, source ids and content hashes; the thread text lives in the private bucket; tests use synthetic threads. Keeps "Private R2 for everything". |
| How the founder hears about server failures (24 Nov 2026) | "Tag in /health + GitHub check (Recommended)" | *(Corrected 25 Dec 2026: `/health` is not public; see "How the corpus status becomes public", below.)* `/health` reports the installed corpus tag and point count (no secrets); the About page shows how fresh the corpus is; a scheduled GitHub workflow opens an issue when the live tag is not the newest published for 2 days or the count is wrong. Free, nothing new on the server. Alternatives: a Healthchecks.io ping; journal only. |
| Gemini key for the refresh (24 Nov 2026) | "Separate project and key (Recommended)" | A new paid project `fastpilot-refresh` with its own daily quota and budget alert *(later: Gemini offers a monthly spend cap, not a daily one; see "Gemini spend cap", 24 Nov 2026)*, so a refresh can never use the live site's quota. A per-run call and spend limit that stops the run applies as well. |
| Which discussions enter the corpus (24 Nov 2026) | "Maintainer-answered only (Recommended)" | Upvotes and self-accepted answers can be faked, so a crafted thread could teach FastPilot to recommend a malicious package. A discussion counts only if its accepted answer is from a maintainer or collaborator; an issue needs a maintainer reply. A prompt-injection scan runs over every thread as well. |
| Lock the bootstrap corpus in R2 (24 Nov 2026) | "Permanent lock on it (Recommended)" | Whoever holds the workflow's write token could otherwise delete every version, including the only copy of May's corpus outside the founder's Mac. One R2 lock rule with no end date on `corpus/corpus-2026-05-14/` only, applied after the bootstrap upload is verified (a lock forbids overwriting, so a half-finished upload could not be redone). Removing it needs a founder-merged PR. |
| Model for production (24 Nov 2026) | "Test both, pick by results (Recommended)", then "3.8 Flash, 3.5 Lite fallback (Recommended)" | `gemini-2.5-flash` is no longer available to new projects and is rerouted to `gemini-3.5-flash-lite` for everyone from 1 Dec 2026. Evaluations on 23–24 Nov (RAG judged by `gemini-3.8-flash`, gate 0.90): 3.8 Flash faithfulness 0.906, coverage 0.935; 3.5 Flash Lite 0.908, 0.935; Agent (10 tasks) both 10/10, first try 10/10 and 9/10 (2.5 Flash had 5/10). Chosen: `gemini-3.8-flash` main, `gemini-3.5-flash-lite` fallback, a different model so answer generation survives one model being overloaded. |
| Voyage spend cap (24 Nov 2026) | "Accept no cap, watch the bill" (recommended was to check the Voyage dashboard first) | Changes "API keys at launch" for Voyage only (Gemini: see "Gemini spend cap"): Voyage's docs ([pricing](https://docs.voyageai.com/docs/pricing), [rate limits](https://docs.voyageai.com/docs/rate-limits), [FAQ](https://docs.voyageai.com/docs/faq), read 24 Nov 2026) describe no spending cap, only throughput limits, and prepaid credits are not a cap ("any usage exceeding the purchased credits is billed separately"). Prices are small (`voyage-4-lite` $0.02 and `rerank-2.5` $0.05 per million tokens), and the per-address rate limits (#24) slow abuse. The founder checks the monthly bill (charged around the 2nd). The Voyage dashboard does have a monthly **budget alert** (an email to organisation admins and project owners when the calendar month's spend, in UTC, passes the amount; it never stops requests): founder set it to **$7.50 a month** on 24 Nov 2026 (offered: $5 recommended, $1 or $20). Not covered: a leaked key used outside the app, until the key is rotated. The Gemini cap stays required before go-live. |
| Gemini spend cap (24 Nov 2026) | AI Studio monthly spend cap, $10, on `fastpilot-prod`; daily quota: "No, monthly is enough (Recommended)" | The founder found that the AI Studio spend cap is set per month, not per day. AI Studio's cap stops requests when the month's spend reaches it ([AI Studio billing](https://aistudio.google.com/docs/billing), read 24 Nov 2026; marked experimental, with up to about 10 minutes of overage). A Cloud Billing budget alone would only alert ([budgets](https://docs.cloud.google.com/billing/docs/how-to/budgets)). Trade-off accepted: if the cap is reached, Chat and the Agent stop until the 1st of the next month, fallback model included (same project). A daily request quota was not added: the docs don't confirm Gemini's daily limit can be lowered, and too low a limit could block real visitors. |
| Light and dark theme (24 Nov 2026) | "Follow the system only (Recommended)" (other options: Streamlit's own Settings menu; keep our toggle and add more CSS overrides) | The in-app theme toggle is removed. It forced our CSS but could not switch Streamlit's widgets, so a toggle that disagreed with the system left code blocks, radios and captions in the other theme. The app follows the visitor's device or browser setting; `config.toml` themes Streamlit's widgets and `styles.py` themes our own elements with the same rule. Easy to reverse. |
| Frontend stack (24 Nov 2026) | "Stay on Streamlit (Recommended)" (other options: plan React for later; move to React now) | No rewrite: the theme bugs came from two theme systems, not from Streamlit. Revisit if the 48-hour watch shows memory per visitor is a problem (Streamlit keeps a live session per visitor), or if a design need appears that Streamlit cannot express. Search visibility is handled by plain pages (README, website project page, MCP Registry), as decided on 24 Nov. |
| Narration voice (28 Nov 2026, #20) | "Built-in voice (Recommended)" (over an Azure stock voice and keeping the video parked); replaces "Cloned voice, labelled" | The founder's cloned voice had the wrong accent ("sound indian"). Tried: Foresight's settings (`exaggeration` 0.4, `cfg_weight` 0.3); the multilingual model (`language_id` "en", 0.4/0.3); and the English model at 0.5/0.1, which the founder liked best ("B: English, cfg 0.1") but still found "not right overall". Offered and not taken: a 30-second sample, and Azure's stock Nigerian (`en-NG`) or Kenyan (`en-KE`) voices. The founder then asked for "a normal voice" and chose Chatterbox's built-in voice: free, local, no account. Still labelled AI-generated in every frame. *(Label changed 28 Nov 2026: first and last 5 seconds only; see "Showcase video final review".)* `tools/demo/narrate.py` uses it unless `--voice` is given. |
| Showcase video review (28 Nov 2026, #20) | Re-record to fix the grey band; speed up long waits, labelled; fill the frame; labels and captions approved; add the corpus and quality scenes (corpus wording approved as written; quality line reworded, "Fixed set, about 95% (Recommended)"); refresh: "Leave it out for now (Recommended)"; "Dark footage, light diagrams" | The first take had grey padding at the right (88 px) and bottom (140 px) of the frame (the page drawn at 1512x860 inside 1600x1000), because it was recorded `--headed` and the window was clamped to the MacBook screen; it is re-recorded headless (`docs/demo-video.md`). Long waits (a streamed answer, the Agent run) are sped up in part B, labelled on screen. The footage fills the frame (no grey, no blank start). Labels and captions were approved as drawn. Two explainer scenes are added: the corpus (514 documents, about 4,200 chunks; `docs/scoping.md`, `wiki/overview.md`) and quality. The quality line first read "Every change is tested against a set of real questions. On those, 95 percent of each answer's claims are backed by its sources." That overclaimed: CI runs no evaluation (the scripts are run by hand), the golden set is 12 questions with reference answers that were bootstrapped, and 0.952 is a mean. The owner chose "Fixed set, about 95% (Recommended)": "We test it on a fixed set of FastAPI questions. On those, about 95 percent of the claims in its answers are backed by its sources." (faithfulness 0.952 on the 12, `docs/evaluation-strategy.md`). The same overclaim in `docs/evaluation-strategy.md` ("run in CI", "fails the build") is corrected. The corpus refresh is left out of the video for now: #29 is not built, and the claims policy forbids showing it as done. Footage is recorded in dark mode (`--light` for the old look) and the Remotion diagrams stay light. |
| Showcase video final review (28 Nov 2026, #20, personal-website#135) | "Demo: caption file; cut: below footage (Recommended)"; "Show only at start and end" (AI label); the cut caption and the spoken scene 03 line "Answers cite their sources." (Recommended, both); scene 05 line "The Gemini model generates answers from the retrieved chunks." (the founder's own wording, replacing "Gemini answers only from those passages.", which claimed more than the prompt instruction enforces); "Replace Loom entirely" (README); "Cut inline + demo link (Recommended)" (website, personal-website#161) | Captions: burned-in captions blocked the interface, so the full demo ships a separate `.vtt` file and the website cut shows its captions below the footage. AI label: a label on every frame covered the text area, so it shows in the first and last 5 seconds, and the viewer notes and any description also say the narration is AI-generated (`docs/assets/demo/README.md`). Cut caption and scene 03 narration: "Answers cite their sources." replaces "Every claim carries a citation." (the narration line was re-rendered in the built-in voice from the same take) because citations are requested in the prompt, not enforced. README: both Loom links now point to the new demo's viewer notes, with a GIF at the top; the old Loom video is no longer linked (`video-transcript.md` stays as a record of it). Website: the cut plays inline on the project page, with a link to the full demo (the website part is personal-website#161 stage 2). |
| Claude GitHub App (29 Nov 2026) | Installed by the founder "so agents react faster to PR events" | It is Anthropic's shared app (https://github.com/apps/claude); GitHub grants its full permission set (including write to contents, pull requests, issues, workflows and actions, and read of administration), and it acts only when a Claude feature uses it (cloud sessions, auto-fix, Code Review, scheduled tasks). The agent sandbox keeps its own narrower token. Uninstall or limit it under the organisation's GitHub Apps settings (https://code.claude.com/docs/en/github-actions#uninstall). |
| New packages for the corpus code: `beautifulsoup4`, `markdownify`, `lxml` (5 Dec 2026, corpus refresh Part 1) | "Approve all three (Recommended)" | The docs converter (`corpus/sources/docs_html.py`, moved from the capstone repository) needs an HTML parser (`beautifulsoup4`, with `lxml` as its parser) and an HTML-to-Markdown converter (`markdownify`). Licences: `beautifulsoup4` MIT, `markdownify` MIT, `lxml` BSD-3-Clause; `beautifulsoup4` brings `soupsieve` (MIT) and `markdownify` brings `six` (MIT, already locked). They are used by the corpus build only: the Docker images do not install them. |
| New packages for the code chunker: `tree-sitter`, `tree-sitter-python`, `tree-sitter-javascript`, `tree-sitter-typescript` (5 Dec 2026, corpus refresh Part 1) | "Approve all four (Recommended)" | The new chunker (`corpus/chunkers/ast_code_chunker.py`) splits Python, JavaScript and TypeScript (including TSX) files along their syntax tree. Before, `tree-sitter-python` was not installed and the other three arrived only through `opik`, so all code was split by lines. Licences, checked on PyPI on 5 Dec 2026: `tree-sitter` MIT (0.25.2 locked, the version `opik` already brought; 0.27.0 is the latest), `tree-sitter-python` MIT (0.25.0), `tree-sitter-javascript` MIT (0.25.0), `tree-sitter-typescript` MIT (0.23.2); none brings other packages. They are used by the corpus refresh job only: the Docker images do not install them (`tree-sitter`, `tree-sitter-javascript` and `tree-sitter-typescript` stay in the images' `constraints.txt` only as before, as pins for `opik`). The Markdown splitting is written in FastPilot, so `langchain-text-splitters` is not used. |
| New package for the corpus code: `gitingest` (5 Dec 2026, corpus refresh Part 1) | "Approve gitingest" | The template source (`corpus/sources/template.py`, `write_overview`) uses it to write the one repository-overview document (`_repo_overview.md`: summary, file tree and the kept files). Licence MIT (Copyright 2024 Romain Courtois), checked on PyPI on 5 Dec 2026; version 0.3.1, pinned `>=0.3.1,<0.4` because it is a 0.x package, so a minor bump counts as major. It brings `pathspec` (MPL-2.0, new) and `tiktoken` (MIT, already locked through `litellm`). `tiktoken` downloads its encoding file from OpenAI's site on first use, to estimate tokens: an outside download in the refresh job (gitingest skips the estimate if the download fails); the tests replace the encoding, so they download nothing. It is used only by the refresh job: the Docker images do not install it (it appears in their `constraints.txt` as a pin only). |
| Categorising documents: rules first, Gemini for the rest (5 Dec 2026, corpus refresh Part 1) | "AI categorises threads", then "Rules + Gemini (Recommended)" | Rebuilding May's categoriser found two things. May's thread categories came from model-written summaries: issues with identical labels land in up to nine categories, and labels alone match only 93 of May's 300 threads. May's docs categories are mostly not rule-shaped either: the first version reproduced 214 of 214 only through 79 page-by-page entries, and without them the folder rules reproduce 137 of 214 (64%) (corrected from "210 of 214" in the first report). Chosen: rules stay only where they are reliable (a rule must agree with May for at least 95% of the pages it places; no page-by-page entries, no catch-all folders); on May's data they place 70 of 214 docs and template files, all 70 agreeing, and leave 144. Everything the rules leave, docs pages and threads, is filed by `gemini-3.5-flash-lite` (`categoriser_model`, temperature 0) from labels, title and the first 4,000 characters; the prompt marks the text as quoted material; an unknown answer is asked once more, then the refresh fails (never `general`). The category is cached by `content_sha256`, so an unchanged document costs no call. About 444 calls on a first run, fewer after, counted against `max_model_calls` (default 400, to be re-measured in Task 2.6). Trade-offs: categories are no longer reproducible from rules, so a model change can move them (the cache keeps old documents stable), and the first refresh re-baselines the category shares, as the chunker change does. Superseded 7 Dec 2026: measured 483 calls (453 + 30 re-asks); limit now 1,000 (see the limits row). |
| Golden set: reference answers stay private (5 Dec 2026, corpus refresh Part 1) | "Answers private (Recommended)", narrowing the 24 Nov "Private, ids only in repo" | The public `evaluations/golden_dataset.json` holds only `id`, `question` and `sources` (`file_path`, `source_id`, document-level `content_sha256`). The reference answers live only in the full file (`eval/golden_full.json` in the bucket; `FASTPILOT_GOLDEN_FULL` locally). On 5 Dec the answers were found to hold about 25 real GitHub usernames, attributed and dated quotes and commenters' code, which the project rule "no real thread text or username in the repository" forbids. Scoring that needs a reference answer (`scripts/05_run_rag_eval.py`) reads the full file and stops with a clear message without it. A test fails if the public file gains a `reference_answer` key or a handle or byline pattern. |
| Chunker version 2 and a one-off skip of the chunk-count check (5 Dec 2026, corpus refresh Part 1) | "Confirm (Recommended)" | Task 1.1 replaced the code chunker with a clean-room rewrite (`corpus/chunkers/ast_code_chunker.py`, chunker version "2"; the constant arrives in Part 2 in `app/components/vector_names.py`). On May's 514 documents it writes 3,296 chunks against 4,241 in the bootstrap index, about 22% fewer, mostly on the Markdown route. A version change makes the first refresh after the bootstrap take the settings-migration path. Rule: when `index_settings` differ only by `chunker_version`, that run rebases the baseline and skips the ±25% chunk-count bound once; `max_chunks` and the evaluation gates still apply. Trade-off: one run is checked against absolute limits only, not against the previous count; the evaluation gate is the guard on retrieval quality. |
| `corpus/index.py` rewritten clean (5 Dec 2026, corpus refresh Part 1) | "Clean rewrite (Recommended)" | The first version of the indexing pipeline was adapted from course class material (the capstone's week-3 indexing script), which sits beside code that carried the course's "All rights reserved" notice, and no decision covered publishing an adaptation of it. The module was deleted and written again without reading the earlier version, from a behaviour specification, the callers and tests, and the official Haystack, Qdrant and Voyage documentation. The rewrite also fixes gaps: it refuses an empty document list before touching Qdrant or Voyage; it replaces the collection only when writing starts, so a failed embedding run leaves the old collection in place; it sets the named vectors (`text-dense`, `text-sparse`), cosine and the dimension itself; it reads the Voyage key through `Settings`; and it logs its summary instead of printing it. |
| Evaluation Gemini key kept after partial exposure (5 Dec 2026, corpus refresh Part 1) | "Keep the key" (over "Rotate first (Recommended)" and "Run now, rotate after") | While checking the format of `~/.config/fastpilot/eval.env`, the agent printed the first 40 of the key's 53 characters into the Claude Code session transcript (stored on the Mac and sent to Anthropic's API). The key belongs to a paid Gemini project used only for local evaluations, not `fastpilot-prod`. Risk accepted: anyone who reads the transcript could more easily guess the rest and run up charges on that project; rotating it in AI Studio at any time removes the risk. Process issue: olaheavy-dev/agent-workflows#87. |
| Cap on the `general` category raised from 2% to 6% (7 Dec 2026, corpus refresh Part 2, measured run) | "Raise the cap to 6% (Recommended)" (over "Keep 2%, force a topic" and "Add a 'project' category") | The measured run filed 25 of 523 documents (4.8%) as `general` after asking Gemini a second time for a more specific category: 12 FastAPI project pages (newsletter, release notes, contributing, FastAPI People, translations and similar), 6 issues, 5 discussions and 2 template skill files. May's map had none in `general` only because it forced those pages into wrong topics (for example the newsletter and release notes under `database`). `general_max_share` is now 0.06 (`corpus/config.py`); a large jump in `general` still fails the build. Trade-off: up to 6% of documents carry no topic, so a category filter never surfaces them; a dedicated "project" category stays open as a later improvement. |
| Spending limits and timeout for the refresh (7 Dec 2026, corpus refresh Part 2, measured run) | "Worst case + one retry (Recommended)" (over "Tight: one clean run" and "Generous") | Basis: cold run 7 Dec about 32 minutes; 483 categoriser calls plus 122 per scoring; worst case 483 + 4 x 122 = 971, so `max_model_calls` is 1,000 (raised to 1,700 on 8 Dec 2026 for 3 asks per question, #109). One index pass is 1,926,351 Voyage tokens and a retry counts the earlier pass, so `max_embed_tokens` is 4,500,000. `max_spend_usd` stays 5.00 *(16.00 since 26 Dec 2026: see "Gemini spend limits from January 2027")* (worst case about $1.70 at $0.42 per scoring; about $3.50 from 8 Dec 2026 with 3 asks, #109). Workflow timeout 120 minutes (2x the measured time is under the 120-minute minimum; to be re-derived before Part 3, #109). Trade-off: a stuck loop can spend up to the limits before stopping. |
| Faithfulness floor of the refresh gate lowered from 0.90 to 0.80 (7 Dec 2026, corpus refresh Part 2, measured run) | "Floor 0.80, issue for noise (Recommended)" (over "Keep 0.90, fix noise first" and "Decide in Part 3") | May's corpus under the same judge (`gemini-3.8-flash`) scored faithfulness 0.906 (24 Nov), 0.900 (5 Dec) and 0.853 (7 Dec, same backend image `sha-24dd23e` and evaluator as the measured run); the new corpus scored 0.869 in the measured run; single questions swung by up to 0.22. The 0.90 floor sat inside May's own noise band. Only the refresh floor changes (`min_faithfulness`); coverage stays 0.90, Agent success 0.80, and the 0.90 gate of the manual evaluation scripts (05, 06) in `docs/evaluation-strategy.md` is a different gate and is unchanged. Follow-up: issue #109 (steady the judge scores before Part 3). Trade-off: a drop of up to 0.10 in absolute faithfulness passes the floor, so the side-by-side dip check must carry that. |
| Steadier refresh gate: 3 asks per question, gate on the average of two runs (8 Dec 2026, #109) | "Measure first (Recommended)" (over "Median of 3, no measuring" and "More golden questions"); then "Ask 3 + widen the margin" (over "Ask 3 times", "Judge 3 times" and "More golden questions"); then "C: average, 0.03 (Recommended)" (over "B: both runs, 0.02", "D: average, 0.025" and "A: keep today's rule") | Measured 8 Dec with the production image `sha-ae644cc`: the judge causes 49% of the faithfulness noise and the changing answers 51% (spreads 0.022 judge only, 0.033 together). The rule before rarely blocked an unchanged corpus (about 6%) but missed about half of real 0.05 drops. A false block only keeps the live corpus one more month, while a missed drop puts a worse corpus live. Each golden question is now asked 3 times and averaged (`rag_asks`), and faithfulness and coverage are compared on the average of the two side-by-side runs, margin still 0.03; the Agent rule is unchanged. Estimated: a real 0.05 drop caught about 87% of the time, about 1 false block in 20 refreshes. After the review: "Rescore on a dip (Recommended)" (over "Rescore 1-ask baselines only" and "Accept it as is"): a dip against last month's recorded scores first rescores the live corpus the same day, because rule C averages both pairs and the estimates assume both are side by side. `max_model_calls` 1,000 to 1,700. Design: `docs/superpowers/specs/2026-12-08-steady-judge-scores-design.md`. |
| Score several RAG asks at once; Part 3 timeout 240 minutes (9 Dec 2026, #118) | "(c) Parallel judge calls" (over "(a) Timeout 330 min (Recommended)" and "(b) Score both corpora at once"), reason "Faster scoring generally"; then "B: several asks at once (Recommended)" (over "A: two judge chains at once" and "C: both A and B") | One scoring at 3 asks per question took 57 to 64 minutes one ask at a time (8 Dec), so the worst case of 4 scorings was about 245 to 275 minutes against GitHub's 360-minute job limit, and the plan's "timeout = 2× the wall time" rule could not fit. `run_rag.run(workers=)` now scores several asks at the same time (the refresh's `rag_workers` = 4; by hand the default stays 1); each ask makes the same calls as alone, so the scores mean the same. Measured 9 Dec with the 8 Dec images and snapshot: the RAG part took 12.6 minutes (50.3 before), 216 model calls, no 429 retries, faithfulness 0.893 and coverage 0.933 (0.883 and 0.934 before). Worst case about 90 to 118 minutes, so `timeout-minutes` is 240. Option (c) as first written meant running the judge's calls in parallel; the founder's reason ("faster in general") made running whole asks at once the better form of it. Design: `docs/superpowers/specs/2026-12-09-parallel-rag-scoring-design.md`. |
| Remove `orjson` by upgrading `langsmith` (23 Dec 2026, alerts #142 to #144) | "Fix orjson alerts (Recommended)", then "Upgrade, approve all (Recommended)" (over "Remove it, add nothing" and "Wait for an orjson fix") | `orjson` had three open flaws (one critical) and no fixed release. It reached the backend image through `voyageai` → `langchain-text-splitters` → `langchain-core` → `langsmith`. `langsmith` 0.16.12 uses `meteorjson` instead. Four new indirect packages in the backend image, approved: `meteorjson` 3.13.0 (Trail of Bits' temporary fork of `orjson`, MPL-2.0 AND (Apache-2.0 OR MIT)), `httpx2` and `httpcore2` 2.18.1 (BSD-3-Clause), `truststore` 0.10.5 (MIT); `httpx2-jsfetch` is in the lock but installs only on Emscripten. `httpx2` and `httpcore2` were held at 2.18.1 because 2.18.2 came out the same day (7-day cooldown). Trade-offs: `meteorjson` is maintained only until 31 May 2027, so check by then what `langsmith` uses; and 3.13.0, its only release, has three medium advisories with no fixed release (two crashes and a memory leak: GHSA-qrww-563p-hxwh, GHSA-42ff-wvjr-wm4m and GHSA-qqhf-38q8-r27p). They were found in the review, after the approval. The backend does not load `langsmith` or `meteorjson` when it starts (checked in the image, 23 Dec). Our optional `truststore.inject_into_ssl()` calls were removed: the package had never been in the lock, so they had never run here, and once it was installed they broke boto3 clients (`RecursionError`). |
| Refresh workflows: Qdrant memory, and when the daily status check is built (24 Dec 2026, corpus refresh Part 3) | "1 GB (Recommended)" (over "Keep 256 MB"); "After Part 5 (Recommended)" (over "Keep it in Part 3"); plan: "Approve, native (Recommended)" | The refresh job's own Qdrant holds two corpora at once. Measured with synthetic vectors (3,300 + 4,241 points): at 256 MB nothing was killed, but it sat at the limit and 400 queries took 5.0 s against 0.7 s at 1 GB. GitHub's machine has 16 GB and is free; everything together needs about 5 GB. Production stays at 256 MB. The status check reads a file that only the Part 5 updater creates, so it is built after it, and the monthly schedule stays off until it exists. |
| How the corpus status becomes public (25 Dec 2026, corpus refresh Part 5) | "Through the frontend (Recommended)" (over Caddy, a Healthchecks.io ping, and opening a backend path through Caddy) | Corrects the 24 Nov choice "Tag in /health + GitHub check", which assumed `/health` was public. The frontend already serves its fonts from `static/`; it gets the updater's status folder read-only and serves `status.json` at `/app/static/corpus/status.json`. No Caddy change, so no other site is touched (Caddy would need a new mount, and so a recreated container). Tested locally on Streamlit 1.67: served as JSON, and a replaced file shows at once. If the frontend is down the status is unreachable too, which the daily check reports. |
| Download tool on the server (25 Dec 2026, corpus refresh Part 5) | "AWS CLI image + jq" (recommended was `boto3` in the backend image already on the server; also offered: rclone, s5cmd) | The updater downloads from the private R2 bucket with Amazon's official image, pinned by digest, and reads JSON with `jq`. Licences: AWS CLI Apache-2.0, `jq` MIT. Free. Cost: about 147 MB to download, and two tools to keep updated. Peak program memory for a 103 MB file: 59 MB (local test). |
| Alert #145, Pillow `ImageMath` (25 Dec 2026) | "Alert, then Part 5 (Recommended)"; the option read "I dismiss alert #145 on GitHub as 'vulnerable code is not actually used', with the evidence in the comment" (over "Part 5, leave alert open") | A crafted image can crash a program that divides with `ImageMath`. No fixed release (13.0.0 is the newest). A search of our code and of every locked package the images install finds `ImageMath` only in Pillow itself, and the code runner does not install Pillow. Take the next Pillow release. |
| Gemini spend limits from January 2027 (26 Dec 2026) | One refresh: "$16 (Recommended)" (over "$11" and "Keep $5, make scoring cheaper"); `fastpilot-refresh` monthly cap: "$25 (Recommended)" (over $16 and $35); live site's cap: "Keep $10 (Recommended)" (over $20) | Google doubles `gemini-3.8-flash` on 1 Jan 2027, and a measurement on 26 Dec 2026 (founder: "Measure a few calls (Recommended)") showed that most of the old per-call figures, which were guesses, were too low. From January a normal refresh costs about $6.40 and the planned worst case about $15.30, so $5 would have stopped a normal one once charged at real prices. $25 leaves room for one worst case and one normal rerun in a month. $10 on the live site pays for about 450 answers or 250 Agent tasks a month, half of before; read the usage page in January. Figures: `wiki/corpus-refresh.md`, "What a refresh costs". |
| An alarm for "the live site cannot answer" (26 Dec 2026, #160) | "A. Real question, daily (Recommended)" (over "B. Tiny Gemini test, daily", "C. Count visitors' failures" and "No alarm for now"); then "From GitHub, in a browser (Recommended)" (over "On the server, as first planned") | One question a day through the public page, about $0.70 a month from January out of the live site's $10 cap. Undo: delete `answer-check.yml`. Details: [uptime check](../wiki/uptime-check.md) |
| Which models the answer test compares (28 Dec 2026, #161) | "Claude and OpenAI (Recommended)" (over "OpenAI only", "Claude only" and "Switch now, no test"), after asking "can we switch to open ai or claude?"; when: "now" (recommended was after the 2 Jan refresh) | Compares `claude-haiku-5-5`, `claude-sonnet-5-6`, `gpt-6-luna` and `gpt-6.1-terra` with `gemini-3.8-flash`; Gemini stays the judge. Rough cost $8 at December prices, $13 from January. The chosen option includes approval of `anthropic-haystack` 5.17.0 (Apache-2.0, free): the newest release that accepts our Haystack 2.30.2 (6.0.0 and later need Haystack 3). OpenAI needs no new package (`openai` comes with Haystack). Also to settle after the test: a backup model from another company, because on 26 Dec the main and the backup model both stopped when the one Gemini credit ran out. Nothing changes on the live site before the founder has seen the scores. *(Later the same day: narrowed to Gemini and OpenAI; see the next row.)* |
| **The live site answers with OpenAI `gpt-6-luna`** (28 Dec 2026, #161) | Test narrowed: "let us compare between gemini and open ai models leave cluad eout"; winner: "I decide from the scores"; model: "Luna, with fuller answers" (over "gpt-6-luna (Recommended)", "Stay on Gemini 3.8 Flash" and "gpt-6.1-terra"); when: "Same day (Recommended)", after approving the deploy; OpenAI limit: "$10 a month" (over "$5 a month (Recommended)"); privacy line: "General wording" (over "Name both companies (Recommended)") | 12 golden questions, 3 asks each, December corpus, judge `gemini-3.8-flash`. Gemini 3.8 Flash: faithfulness 0.885, completeness 0.616, median 15.8 s, $23.50 per 1,000 answers at January prices. Luna: 0.889, 0.549, 5.1 s, $1.10. Terra: 0.893, 0.524, 7.0 s, $10.30. Luna with `OPENAI_ANSWER_NOTE`: **0.900, 0.615, 6.4 s, $1.30**. Agent tasks: 9, 10 and 9 of 10 (run before the note, which the Agent does not use). Twelve questions show no clear quality difference between Luna with the note and Gemini. The backup stays `gemini-3.5-flash-lite`, now another company, and now answers after any failure of the main model before the first token. The code default stays Gemini, so the refresh and its baseline do not change. New sentence on Chat: "Questions are sent to an AI model provider to write the answer."; the Agent and the Playground get the same in their own words. Live since 28 Dec 2026, 17:35 UTC (`sha-399510e`). Key: "use the same one" (over a separate project and key for the live site), so the test key and the live site share one OpenAI project, its limit and its bill. Undo: `LLM_MODEL=gemini-3.8-flash` in `backend.env`, then redeploy. |
| **Gemini goes; Claude is the backup and the judge** (28 Dec 2026) | "i think we should phase out gemini and move to open ai we still have four days befroe the first job runs"; live backup: "Claude as the backup"; judge: "use claude as judge"; the 2 Jan refresh: "Yes, if a rehearsal passes (Recommended)"; OpenAI key for the refresh: "Same key as the live site"; Claude key: "The one in my keys file (Recommended)" for the test, "Same key as in my keys file" for the live site and the refresh | `gpt-6-luna` answers and files documents, live and in the refresh, so the refresh now scores the model visitors get (#176). `claude-haiku-5-5` is the backup and the judge. **Judge test**, 36 saved Luna answers: mean faithfulness 0.914 (Gemini 0.900); planted errors flagged 22 of 24 (Gemini 24 of 24), the other 2 never extracted as claims, none passed as supported; the same answer judged twice differs by 0.028 on average (Gemini 0.062). It marks completeness lower (0.495 against 0.615) and less steadily; the gate does not use completeness. **Limits:** 12 questions, and the 0.80 floor was set on Gemini's scores. **Weaker than Gemini:** the golden-health check missed 8 of 19 renamed code names (Gemini 1 of 10, another trial) and called 3 of 24 unchanged answers stale. **Categories:** `gpt-6-luna` agrees with December on 365 of 454 documents, and would file 6.1% of the whole corpus as `general` against a 6% cap; unchanged documents keep their December category, so this matters only when many documents are filed again. **Backup test:** 12 of 12 answered, median 7.5 s. **Packages:** `anthropic-haystack` 5.17.0 (approved 28 Dec) with `anthropic` held below 2, because 5.17.0 fails on every request with 2.x. A normal refresh now costs about $0.50 and the planned worst case $1.25; the $16 limit is unchanged and is the founder's to lower. Figures: `evaluations/eval_results/judge_comparison.json`. Undo: revert the change; the Google key and prepaid credit are needed again. |
