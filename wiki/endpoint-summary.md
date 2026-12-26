# Endpoint Summary

> The backend's HTTP surface, request/response shapes, and data flow. The authoritative,
> machine-readable contract is `raw/openapi.json` (do not edit — see [[raw/README]]). The
> services behind these routes are in [[component-architecture]].

Backend: **FastAPI**, built via `create_app()` (app-factory so tests get isolated
instances). Base URL defaults to `http://localhost:8000`; the frontend reaches it via
`API_BASE_URL`.

## Routes

| Method | Path | Tag | Purpose |
|---|---|---|---|
| `POST` | `/query` | RAG | One-shot question → cited answer (JSON). |
| `POST` | `/query/stream` | RAG | Same pipeline, streamed as **SSE**. |
| `POST` | `/agent/stream` | Agent | Run the code-runner agent; streams the timeline as SSE. `404` when `AGENT_ENABLED=false`. |
| `POST` | `/execute` | Playground | Run user code in the sandbox → `ExecuteResult`. |
| `POST` | `/fix` | Playground | LLM-fix broken code from its traceback → `FixResponse`. |
| `POST` | `/feedback` | Feedback | Store 👍/👎 + comment; logs an Opik feedback score. |
| `GET` | `/conversation/{session_id}` | Conversation | Fetch a session's message history. |
| `GET` | `/health` | Monitoring | Component health (`healthy` / `degraded`), plus `executor` (`runner` / `local`), the index settings fingerprint and the installed corpus (see below). |
| `GET` | `/metrics` | Monitoring | Request count, avg latency, cost, cache stats. |
| `GET` | `/` | General | Service banner + endpoint list. |

## Core schemas (`app/models.py`)

```
QueryRequest   { query: str(1..2000), session_id?: str, use_cache: bool = true }
QueryResponse  { answer, contexts: ContextItem[], metadata, session_id, msg_id }
ContextItem    { rank, score, content, metadata }
               metadata { file_path, title, url, category, file_type }  # title/url are human-friendly provenance (see app/formatting.py)
QueryResponse.metadata  also carries `fallback_used` (bool: true when the fallback model wrote the answer; false for a cache hit) and `collection` (the Qdrant collection that answered). The corpus evaluation reads both.
AgentRequest   { task: str(1..2000), session_id? }
ExecuteRequest { code: str(1..100000), session_id }
ExecuteResult  { ok, exit_code, stdout, stderr, duration_ms, guard? }
FixRequest     { code, stderr, session_id }   FixResponse { fixed_code, guard? }
FeedbackRequest{ session_id, msg_id, rating, query, answer, comment, metadata }
HealthResponse { status, components, executor?, index_settings, query_compat, corpus }   MetricsResponse { total_requests, avg_latency_ms, total_cost_usd, cache_stats }
```

`/health` fields added by the corpus refresh (see [[corpus-refresh]]):

- `index_settings`: the fingerprint of the index this backend queries (`collection`, `voyage_embed_model`, `voyage_dimension`, `sparse_model`, `fastembed_version`, `dense`, `sparse`, `chunker_version`, `qdrant_version`).
- `query_compat`: the subset of `index_settings` that must match a corpus version for the backend to query it correctly. The server updater and the evaluation compare this subset only; the other fields are provenance.
- `corpus`: `{tag, points, checked_at}`. `tag` and `checked_at` come from the updater's status file and are `null` without it; `points` is the collection's point count (0 when the collection is missing).

`models.py` is the **single source of truth** shared by the backend and the frontend SSE
parser — there is a contract round-trip test guarding it (see [[testing-strategy]]).

## Data flow — `POST /query` (non-streaming)

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant API as /query
    participant IG as InputGuard
    participant CV as Conversation
    participant SC as Semantic cache
    participant QR as Query router
    participant RP as RAG pipeline
    FE->>API: QueryRequest
    API->>IG: check(query)
    alt unsafe
        IG-->>FE: refusal (not stored in memory)
    else safe
        API->>CV: rewrite_if_needed → standalone query
        API->>SC: get(standalone)
        alt cache hit
            SC-->>API: cached answer + contexts
        else miss
            par overlap
                API->>QR: classify(standalone)
            and
                API->>RP: retrieve(standalone, reuse dense vec)
            end
            API->>QR: build_prompt(contexts, category)
            API->>RP: generate(prompt) → answer
            API->>SC: set(answer, contexts)
        end
        API->>CV: persist user + assistant turn
        API-->>FE: QueryResponse (+ metadata: latency, cost, trace_id, low_confidence)
    end
```

Notes:
- Blocking calls (cache, memory, prompt build) are run via `asyncio.to_thread`; retrieval +
  classification are overlapped with `asyncio.gather`.
- Response `metadata` includes `cache_hit`, `latency_ms`, `cost_usd`, `query_type`,
  `is_follow_up`, `standalone_query`, `trace_id`, and a **retrieval-confidence guard**
  (`top_retrieval_score`, `low_confidence`) — a latency-free slice of CRAG that warns when
  the best reranked chunk scores below `retrieval_confidence_min` (0.3).
- Failures raise `503` (the global handler returns `500` for anything unhandled); internals
  are hidden unless `debug`.

## SSE contract — `/query/stream`

Event order (consumed by `frontend/api_client.py`):

```
session → (rewrite?) → cache_status → classification → context × k → token × N → done
refusal path:  token × N → done{refused}
over the limit: session → token → done{rate_limited}   (15 questions a day per visitor address)
failure path:  error → done{error}   (an empty model reply is a failure too)
```

The `error` text is fixed ("Stream failed") unless `debug` is on; the reason is in the backend's log. The page ignores
it and shows its own message (`styles.ANSWER_FAILED`) without feedback buttons. It does the same when a stream ends with
no text or no `done`. A failed turn is stored in neither the conversation memory nor the cache.

Each event is `event: <name>\ndata: <json>\n\n`. Cache hits are **simulated-streamed**
word-by-word so the UX matches a live generation. If the client disconnects mid-stream the
background generator task is cancelled (no orphaned Gemini calls).

## SSE contract — `/agent/stream`
Streams the agent timeline events: `session → plan → retrieve → write → run → (fix → run)* →
token × N → done{success}`. Each `run` emits an `exec_result{attempt, ok, exit_code, stdout,
stderr, duration_ms, blocked}` (the `ok` flag mirrors `ExecuteResult.ok` so the UI doesn't have
to re-derive success from `exit_code`). On error it always closes with a terminal
`done{success:false}` so the UI spinner fails cleanly instead of hanging. If the code ran but the model could not
finish the explanation, `done` keeps `success:true` and adds `explanation_failed:true`; the page then says so. Over the Agent limit
(2/min, 5/day per visitor address) it sends `session → token → done{success:false, rate_limited:true}`
and runs nothing. `/query` (JSON) over the Chat limit returns the message as `answer` with
`metadata.rate_limited`. See [[component-architecture]] for how the visitor's address is worked out.

## Playground endpoints
- `/execute` — guards in order: `playground_enabled` (else `404`) → oversize (>10 KB soft
  cap) → rate limit per visitor address (3/min + 30/day, shared with `/fix`) → sandbox scan (import allowlist; guard value stays `denylist`); `unavailable` when the sandbox itself can't start. Returns a `guard` reason rather
  than a 5xx for expected rejections.
- `/fix` — requires a healthy pipeline (`503` otherwise, checked first so it uses up no run) → the
  same Playground rate limit as `/execute` (over it: `guard: "rate_limit"` with a friendly `message`,
  code echoed back) → prompts the LLM with the code + traceback and returns extracted code.

## Monitoring
- `/health` → `{status, components{rag_pipeline, semantic_cache, conversation[, code_runner]}, executor}`. `code_runner` appears only when `EXECUTOR_MODE=runner`.
- `/metrics` → counters tracked on `app.state` (requests, latency sum, cost sum) + live
  cache stats. Validated to reconcile under concurrent load (see [[feature-coverage]]).

## Runner sidecar routes (internal)
Served by `runner/server.py` on a Unix socket (`/run/fastpilot/runner.sock`), never on a network.
Only the backend's `RunnerClient` calls them.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/run` | Run `{"code": str}` in a free slot → the `ExecutionResult` fields as JSON. |
| `GET` | `/health` | `{"status": "ok", "runs": n, "slots_free": n}`; used by the container healthcheck and the backend's `/health`. |
