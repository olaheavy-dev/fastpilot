# FastPilot status

The current state, the planned work and the open to-dos. Keep this file current: any pull request that changes what is done, open or next updates it. The history lives in [`wiki/log.md`](../../wiki/log.md).

**Updated:** 24 Dec 2026, late evening (corpus refresh Part 4 is done: the third refresh published version 2, `corpus-2026-12-24`, and version 1 has its permanent lock; production still runs `sha-6581f81` with May's corpus. Next: Part 5, the server updater; read the backend's memory for #133 on 26 and 30 Dec)

## Start of the next session

- **Done 23 Dec:** the `orjson` security fix (#132, squash `176147e`) merged and deployed, about 22:38 UTC (your choices: "Merge it (Recommended)", "Deploy after merge (Recommended)"). Alerts #142 to #144 are fixed. Alert #145 (`pillow` 13.0.0, medium) stays open: no fixed release yet, and nothing in our code uses `ImageMath` or takes image uploads.
- **#133, backend memory:** the backend was killed at its 384 MB cap on 15 Dec after a week of slow growth (about 24 MB a day). Likely contributor, not proven: `/health` built a new Qdrant client every 30 seconds. The next container ran the same check, answered no questions and grew only about 2.6 MB a day. Your choice, 23 Dec: "Fix, deploy, watch (Recommended)". Fix merged (#135) and deployed 23 Dec, 23:23 UTC. **Watch it:** compare the backend's program memory with the start, **220 MB at 23:23 UTC on 23 Dec**, after one question (the same start as the container that was killed). **24 Dec, 00:42 UTC: 222 MB**, too early to show a trend. Take the next readings on 26 and 30 Dec, over the `operator-laptop` tunnel: `ssh root@10.0.0.1 'P=$(docker top fastpilot-prod-backend -eo pid,comm | awk "/uvicorn/{print \$1}"); grep RssAnon /proc/$P/status'`. Before the fix, about 24 MB a day was the bad case. If it still grows about 24 MB a day, look at Opik's background work next.
0. **Next: Part 5 of the corpus refresh**, the server updater (Task 5.1 in `docs/superpowers/plans/2026-11-24-corpus-refresh.md`; an infra pull request, founder merge). Until it is on the server, a published version does not reach the live site, although the refresh's notice issue says "The server installs it within a day". Part 4 is done (below).
   - **Version 2 published 24 Dec** ([run](https://github.com/olaheavy-dev/fastpilot/actions/runs/51657876899), notice #146): `corpus-2026-12-24`, 524 documents, 3,121 chunks. Scores, new against May: faithfulness 0.904 and 0.881, coverage 0.944 and 0.935, Agent 0.900 and 0.900: no worse than May; the differences are within the judge's usual variation. No golden question was stale. 47 minutes, 1,027 model calls, $2.05 of Gemini (the job's own estimate), 1,915,251 Voyage tokens; all well inside the limits. #142 is closed. You read and approved the corrected golden file, and it was uploaded first.
   - **Version 1 is locked** (24 Dec, infra#223, merged at your request): plan "1 to add", apply, second plan "No changes"; Cloudflare lists the rule. Nothing under `corpus/corpus-2026-05-14/` can be deleted or overwritten.
   - **Version 1 published 24 Dec** (code #140, squash `22cb388`; you typed the storage key): `corpus-2026-05-14`, 4,241 chunks, snapshot `762a6402`, all seven files read back.
   - **First refresh failed 24 Dec** ([run](https://github.com/olaheavy-dev/fastpilot/actions/runs/51571317533), #142) after 8 minutes in `build`, before any model call; nothing was published. Cause: `gitingest` rejects GitHub's new, longer Actions token, though it needs none for a local folder. Fixed: it now runs in a process of its own without the token or any key. The review of the fix found two more problems on the path after it, also fixed: one short Gemini error would have ended a paid run (now asked again up to 3 times, every request counted), and `gitingest` would have sent other libraries' error text to the public log. Follow-up: #143 (check the model keys and load the BM25 files before any spend).
   - **Second refresh stopped 24 Dec** ([run](https://github.com/olaheavy-dev/fastpilot/actions/runs/51575860447), 14m35s) at `golden-health`: 2 of 12 questions valid, 10 needed; nothing was published. The check itself was wrong: it also rejected 9 of 12 against May's unchanged text. Your choices: "Compare old and new (Recommended)", "Correct both answers (Recommended)" (Q4, Q5), "Allow 'you are now making' (Recommended)" in the safety filter, "Run it (Recommended)" for the trials (about $0.91 in all). All 12 pass on that day's pages.
   - **Gemini price, 1 Jan 2027:** Google's [price page](https://ai.google.dev/gemini-api/docs/pricing) doubles `gemini-3.8-flash` to $1.50 (input) and $7.50 (output) per million tokens. The $5.00 limit per refresh and the $10 monthly cap were set at the old price: check both before the first refresh in January, with the per-call estimates the $5.00 is counted in (`USD_PER_JUDGE_CALL`, `USD_PER_AGENT_TASK`); left as they are, they count about half the real cost.
   - **Scores settled 24 Dec, no money spent:** the first version records the 5 Dec scores (the golden file as it was on 5 Dec, before the 24 Dec corrections; keep that file; current judge and models; `evaluations/bootstrap_scores.json`). The third refresh scored May's corpus again itself, because the chunker and the golden set changed.
   - **Part 3 merged 24 Dec** as #137 (squash `be2d487`; your answer: "Merge it (Recommended)"; Codex clean): `corpus-refresh.yml` and `corpus-rollback.yml`, started by hand only. [Plan](../superpowers/plans/2026-12-24-corpus-refresh-part-3.md), [diagrams](https://claude.ai/artifact/QoCeFs7htHZCv4iQhViB1s). Your choices: "1 GB (Recommended)" for the job's Qdrant, "After Part 5 (Recommended)" for the daily status check (now Task 5.2), "Approve, native (Recommended)". Proven on a GitHub machine without repository secrets: Qdrant starts, a container reaches it over HTTP and gRPC, the workflow's own token reads FastAPI's issues and discussions, and the failure step runs after a step timeout.
   - **Before the next run:** check the Gemini credit (below).
   - **Done 9 Dec:** #118 decided, built and merged as #126 (squash `5d70816`; Codex clean on the last commit). Your choices: "(c) Parallel judge calls", because "Faster scoring generally"; then "B: several asks at once (Recommended)"; design approved; "Native" execution. `run_rag.run(workers=)` scores 4 asks at once in the refresh (`RefreshConfig.rag_workers`; 1 by hand, `scripts/05_run_rag_eval.py --workers`), the spend counter is locked, and a stop starts no queued ask. Measured (8 Dec images and snapshot, `fastpilot-refresh` key): RAG part **12.6 min** (50.3 one at a time), 216 calls, no 429 retries, faithfulness 0.893 and coverage 0.933 (0.883 and 0.934 before). Fresh review: 1 × P1 and 2 × P2 fixed. Noticed: #125 (retry messages from parallel asks can mix on screen), agent-workflows#95 (process).
   - **Gemini money for `fastpilot-refresh`:** two limits stop it. The prepaid credit ran out on 8 Dec (402; topped up), and the AI Studio **monthly spend cap** was hit on 9 Dec (429 "temporarily rate-limited to prevent exceeding its monthly spending cap"; you raised it). Before each Part 3 run, check both leave room for a worst-case refresh (about $3.90 of Gemini).
   - **Local measuring:** the local `.env` now sets `LLM_MODEL=gemini-3.8-flash` (it said `gemini-2.5-flash`, which gives 404 for new projects; changed 9 Dec at your request). A measuring script should still pass the code-default models, never read them from `.env`. Agent tasks cannot run locally under Rosetta (`mmap_anonymous_rw mmap failed`); build the images on the Mac (`deploy/docker-compose.local.yml`) for a local Agent check. The local stack needs Qdrant's gRPC port 6334 as well as 6333.
   - **Production** runs `sha-6581f81` since 23 Dec, about 23:23 UTC (#132 and #135; checks passed). Rollback: the same helper with `176147e`.
1. **Website video, personal-website #161 stage 2:** your choice "Cut inline + demo link (Recommended)". First re-render the cut in personal-website on `main` (`pnpm --filter explainers prepare-footage ~/source/code/portfolio/fastpilot/tools/demo/out`, then `pnpm --filter explainers render:fastpilot-cut`): the rendered cut files were lost when the merge removed the worktree (agent-workflows#69). The demo itself is in `docs/assets/demo/`.
2. **Closed 8 Dec:** the old-prompt answer cache window (after the 6 Dec deploy) ended about 01:10 UTC on 7 Dec. The 8 Dec deploy replaced the backend container, so its old log is gone; the site and a live answer were checked after the 8 Dec deploy instead.
3. Infra 22e step 5 (App Registry and docs). The 22d record (infra#128) merged.
4. Corpus refresh (#29): **Part 1 merged 6 Dec** (#99, squash 9760cc9). Deployed to production on 6 Dec with the new prompt line. Part 0: infra #182 merged 5 Dec; applied 5 Dec (founder confirmed 6 Dec): the private bucket `fastpilot-corpus` exists. All three R2 tokens are created (expiry 5 Dec 2027, recorded in infra's `wiki/github-secrets.md`), and the `corpus-refresh` environment holds its seven secrets, including a key from the `fastpilot-refresh` Gemini project. **Part 2 built on #105 (7 Dec)**, see item 0. Open follow-ups: #96, #97, #98, #122 (noticed), #100 (closed 8 Dec: already fixed by Part 2). **Live checks on 5 Dec (all passed, `OPIK_API_KEY=` empty, local Qdrant v1.18.3 with the 4,241-point snapshot):** smoke reindex 72 chunks → 72 points; categoriser agreement with May's map 301 of 514 (re-baselines); RAG faithfulness **0.900** (on the 0.90 gate) and coverage 0.935; Agent 9/10. Run evaluations with a paid-project key from `~/.config/fastpilot/eval.env` (the `.env` key is free tier, 20 requests a day) and always with `OPIK_API_KEY=` empty (`docs/evaluation-strategy.md`). Do not rebuild production with `07` before Part 4 (`DEPLOY.md`). When the refresh ships, the video can gain a refresh scene.

## Open pull requests

Dependabot unless stated. None of the Dependabot ones is a security fix, and none reaches production until a deploy (`wiki/dependency-updates.md`). Each branch must be brought up to date with `main` before it merges (the repository's ruleset). Use an update merge, `gh pr update-branch <n>` without `--rebase`: a rebase rewrites the branch, which is a force-push (your choice, 28 Nov: "Update merge (Recommended)"). The update makes a new head commit, so ask `@codex review` again before merging (agent-workflows#66 asks whether that is needed).

None (24 Dec 2026).

Merged on 24 Dec: #140 (`--bootstrap`), #144 (first refresh failure) and #145 (golden-question check), all Codex clean; #137 (corpus refresh Part 3; squash `be2d487`; Codex clean); #138 (status); #129 (Dependabot, `ruff` 0.17.6 to 0.17.7; squash `a1a4a23`; Codex clean). Dependabot ignored two rebase requests on #129, so it got an update merge, which worked because no other `uv` pull request was open.

Merged on 9 Dec: #126 (#118: several RAG asks at once, Part 3 timeout 240 minutes; squash `5d70816`; Codex clean).
- **New kind, from #77:** one grouped weekly PR moves the `python:3.12-slim` digest in the backend, frontend and runner Dockerfiles together. Merge on green checks. Check that the first one really is a single PR (Dependabot run logs).

Merged on 8 Dec: #123 (#121 Voyage retry in the evaluation judge, squash `83717ff`; Codex clean); #120 (handover); #119 (Agent runner retry; #114 items into the plan; Codex clean); #117 (#109: 3 asks, gate rule C, rescore on a dip; you approved the merge; Codex clean); #116 (status: Part 2 deployed); #107 (`python:3.12-slim` digest in all three Dockerfiles, one grouped PR as hoped); #108 (fakeredis 2.40.0 to 2.41.0). Both Dependabot PRs needed a second update merge and review, because merging one left the other behind `main` (agent-workflows#66). #105 (corpus refresh Part 2, squash `ae644cc`; Codex: three rounds, six findings fixed, clean on `daa98a0`). Deployed 8 Dec, about 10:12 UTC.

Merged on 6 Dec: #104 (Python floor 3.11.5; cleared `soupsieve` alerts #139–#141, closed 01:25 UTC; Codex clean); #99 (corpus refresh Part 1, squash 9760cc9; three Codex rounds, five P2s fixed, one deferred to #100). Infra #182 (Part 0) merged 5 Dec.

Merged on 5 Dec: #94 (ruff 0.17.5 to 0.17.6); #52 (qdrant/qdrant v1.18.0 to v1.18.3, squash 468cf76) after a local snapshot check (4,241 points, identical hybrid search top 5 on both versions) and a clean Codex review. Deployed 6 Dec (with Part 1); `qdrant-client` stays on 1.18.

Merged on 28 Nov: #53, #54, #55, #56, #80 (image-publishing actions; each publish on `main` passed, and the GHCR login worked on v4); #87 (status), #88 (built-in voice), #89 (dark take, new scenes), #91 (final demo, captions, viewer notes). personal-website: #164 (Remotion approved, owner exception while alert #15 was open), #165 (minimatch alert #15 fixed), #168 (the Remotion video tool, owner approved).

Merged on 26 Nov: #51, #57, #58, #59, #60 (Dependabot); #73, #74, #75, #77, #78, #81, #82, #83, #84.

Infra: #182 merged 5 Dec (Part 0), applied 5 Dec.

## Where we are

- **Security alerts (25 Nov):** Dependabot alerts are now on (they were off). They found 138 open alerts (8 critical, 83 high, 44 moderate, 3 low) in indirect packages in `uv.lock`, each shipping in the backend image, the frontend image or both. #47 (merged) clears all 138 by upgrading the lock; an OSV scan of the new lock finds none. Your choices: "Do everything in one go", including Pillow 13, which needs Streamlit 1.67 and fastembed 0.9.1; and "Upgrade, approve boto3 (Recommended)" for litellm 1.111, which puts `boto3` in the backend image. Deployed 26 Nov, 22:42 UTC, after the 48-hour watch, and the public checks passed. Weekly update PRs start when the config merges (your choice: "Yes, after the alert fix (Recommended)"). Each `uv` PR needs `scripts/export_constraints.sh` run on its branch before CI passes (`wiki/dependency-updates.md`).
- **Live since 24 Nov 2026, 21:22 UTC** at [fastpilot.olaheavy.dev](https://fastpilot.olaheavy.dev), with Chat, Agent and Playground on. **Now on `sha-6581f81`** (deployed 23 Dec 2026, about 23:23 UTC; checks passed). Before that on `sha-176147e` (deployed the same day, about 22:38 UTC). Before that on `sha-ae644cc` (deployed 8 Dec 2026, about 10:12 UTC: corpus refresh Part 2; checks passed, see "Start of the next session" item 0). Before that on `sha-11f3052` (deployed 6 Dec 2026, about 01:10 UTC, with infra's `deploy-fastpilot.sh`: Qdrant v1.18.3 and corpus refresh Part 1; checks passed: all five containers healthy, `/health` healthy with `executor: runner`, Qdrant 4,241 points, site 200, WebSocket 101, runner sandbox unchanged, memory within caps, one live answer with 10 contexts). Before that on `sha-e97ff28` (deployed 26 Nov, 22:42 UTC; carries #47, #49, #63, #66, #73, #75, #77, #78). The 48-hour watch (22d) ended healthy: no errors, no OOM, memory peaks under caps, runner restarts only by its 6-hour rule; your choice: Agent and Playground stay on ("Keep them on (Recommended)"). After the deploy: `/health` healthy, `Qdrant/bm25` loaded, Opik pings once a minute per client, and a browser check in both themes found no request to any other site. Details: infra#128.
- **Themes fixed and deployed (24 Nov, about 23:55 UTC):** the app follows the visitor's system theme (the toggle is removed; your choice: "Follow the system only (Recommended)"), with code, link and border colours set for both themes and a readable Playground editor in dark mode (#40). Production runs `sha-7517b7a`; live checks in both themes passed. You chose "Stay on Streamlit (Recommended)": no React rewrite.
- **Privacy (25 Nov):** Streamlit usage statistics off (#63); Haystack, Opik's own Sentry crash reports and Hugging Face telemetry forced off (#66); decisions in `docs/production-decisions.md`. Google Fonts and jsDelivr removed by #73 (fonts and Monaco 0.36.1 served from our own site; upgrade weighed in #69, no known vulnerabilities). Opik's connection pings every 60 s, not every 6 s (#78; your choice: "Every 60 seconds (Recommended)").
- **Build hygiene (26 Nov):** base images pinned by digest with grouped Dependabot updates (#77; your choice: "Pin all three + Dependabot (Recommended)"); frontend `.dockerignore` (#75); README and wiki links to `olaheavy-dev/fastpilot` (#74).
- **Showcase video (26 Nov):** one route for #20 and personal-website#135 (#81; your choices: "Remotion for everything", Remotion in personal-website, "Cloned voice, labelled", replaced on 28 Nov by the built-in voice). Part A built (#82): `tools/demo/` narration, live-site recorder and manifest; script approved with four ports from the Loom demo and Foresight (#83, #84). **Finished 28 Nov:** a 2 min 16 s narrated demo in `docs/assets/demo/` (dark mode, four explainers, long waits sped up and labelled, `.vtt` captions, AI label in the first and last 5 seconds) and a 20.5 s silent cut for the website, made with Remotion in personal-website (#168). README links the demo instead of Loom.
- **Model:** `gemini-3.8-flash` with `gemini-3.5-flash-lite` as fallback (#32), running in production.
- **Qdrant (6 Dec):** v1.18.3 deployed; the collection kept its 4,241 points.
- **Corpus (5 Dec):** Part 1 moved the corpus code and the evaluation instruments into FastPilot (`corpus/`, `evaluations/`). The new chunker gives 3,296 chunks on May's documents against 4,241 in production, so the first refresh re-baselines. Categories now come from eight reliable rules plus Gemini. The golden set's public file holds ids, questions and sources only; the reference answers are private. Merged as #99 and deployed 6 Dec (`sha-11f3052`).
- **Corpus:** the May 2026 corpus. Still the live one until Part 5 installs a newer version. It is also version 1 in the private R2 bucket (24 Dec). The index snapshot (4,241 chunks, SHA-256 `762a6402…`) is also in `~/source/code/portfolio/fastpilot-index-snapshots/` on the founder's Mac.

## Planned work

```mermaid
flowchart LR
  A["#32 model change<br/>(merged)"] --> C
  B["#33 refresh design + plan<br/>(merged)"] --> E
  C["Phase 22c go live<br/>(done 24 Nov)"] --> D["22d 48 h watch<br/>22e uptime URL (infra #102)"]
  D --> E["Corpus refresh build (#29)<br/>Part 0 R2 bucket → 1 → 2 → 3 → 4 (+ lock) → 5 updater → cron"]
  E --> F["MCP server (#30)<br/>local, then hosted"]
  T["Founder: three R2 tokens,<br/>fastpilot-refresh Gemini key"] -.-> E
  K["Gemini cap $10<br/>(set 24 Nov)"] -.-> C
```

| # | Work | State | Who merges |
|---|---|---|---|
| 1 | #32 production model | merged 24 Nov | done |
| 2 | #33 corpus refresh design, plan and this file | merged 24 Nov after five Codex rounds; the three plan follow-ups (#34, #35, #36) folded into the plan and design on 25 Nov | done |
| 3 | Phase 22c go live (infra plan) | done 24 Nov: steps 1 to 7 passed; live at fastpilot.olaheavy.dev | done |
| 4 | Phase 22d watch, 22e uptime (infra #102) | 22d done 26 Nov (infra#128); 22e step 5 next | founder (infra) |
| 5 | Corpus refresh build (#29), seven PRs: [plan](../superpowers/plans/2026-11-24-corpus-refresh.md), [diagrams](https://claude.ai/artifact/Wjm2iHjE9zDAYvH1taet5R); plan reworked on 24 Nov after two fresh reviews | Part 0 (infra #182) merged and applied 5 Dec; Part 1 (#99) merged and deployed 6 Dec; Part 2 (#105) merged and deployed 8 Dec; #118 (timeout 240 min) merged 9 Dec as #126; Part 3 (#137) merged 24 Dec; Part 4 (#140, #144, #145, infra #223) done 24 Dec: versions 1 and 2 published, version 1 locked; Part 5 next | founder for Parts 0, 1, 2, 3, 5 and the bootstrap lock; agent for Part 4 |
| 6 | MCP server (#30), with the "About & connect" page in the app, `docs/mcp.md`, and the search-engine work (README, repository topics, a project page on the personal website, the MCP Registry listing) | after the refresh; design first | founder for the hosted part |
| 7 | Model follow-ups (#31): cost per call, router fallback | backlog | agent |
| 8 | Showcase video (#20, personal-website#135, #161): one route, [design](../superpowers/specs/2026-11-26-showcase-video-design.md), [diagram](https://claude.ai/artifact/KyL1sNL3rB2qdM96xTNd8F). FastPilot: walkthrough, script, narration; personal-website: Remotion scenes and edit | done 28 Nov: demo in `docs/assets/demo/` (#91), the Remotion tool in personal-website (#168); next, the website cut on the FastPilot page (#161 stage 2) | agent for #161 stage 2 (personal-website); founder merge if it adds a dependency |

## Founder to-dos

- [x] Merge the `orjson` fix and approve a deploy (both 23 Dec).
- [ ] By 31 May 2027: check that `langsmith` no longer needs `meteorjson` (its maintenance ends then).
- [ ] Agent: take the next `meteorjson` release once it is 7 days old (3.13.0 has three medium advisories, not loaded by the backend at start).
- [ ] Decide whether to turn on GitHub secret scanning (off on 23 Dec 2026).
- [x] The 48-hour check and decision (26 Nov: Agent and Playground stay on).
- [ ] Read the Gemini usage page (against its $10 cap) and Voyage's (against the $7.50 alert): not read in the 48-hour check.
- [x] Record a 20-second voice sample for the demo (28 Nov; kept on the Mac only, never committed; not used: the built-in voice replaced the clone).
- [x] Merge the Remotion approval PR in personal-website (#164, 28 Nov).
- [ ] Keep the Mac awake during long agent work (`caffeinate -dimsu`): a sleep stopped a reviewer on 26 Nov.
- [x] Gemini: AI Studio monthly spend cap on `fastpilot-prod` set to $10 (24 Nov; stops requests when reached; no daily quota, your choice: "No, monthly is enough (Recommended)").
- [x] Voyage: no cap exists (your choice, 24 Nov: "Accept no cap, watch the bill"); the dashboard's monthly budget alert is set to $7.50 (24 Nov).
- [x] Merge infra #114 (merged 25 Nov, with #115).
- [ ] Recheck the Sources title on the live site in Chrome (reload with ⌘⇧R), with the Mac in Dark and then Light.
- [ ] Voyage: check the monthly bill, charged around the 2nd; first check was due 2 Dec 2026 and is overdue. The measured run on 7 Dec used about 3.85M tokens (two index passes).
- [ ] Gemini: check the real cost of the 7 Dec measured run on the `fastpilot-refresh` AI Studio usage page (about 1,590 calls in all: 1,335 flash-lite categoriser calls over three attempts (400 + 452 + 483), about 130 for scoring the new corpus, and about 122 for scoring May's corpus for comparison).
- [x] Before Part 3: upload the full golden file (with reference answers) to `eval/golden_full.json` in the `fastpilot-corpus` bucket. Done 8 Dec (create-only, byte-for-byte check passed). **Superseded 24 Dec** by the corrected file (see "Start of the next session", item 0). The 5 Dec file on the Mac is `~/source/code/rag/rag-accelerator-capstone/week-4/evaluations/golden_dataset.json` (it loads with FastPilot's golden loader; used for the 8 Dec measurement).
- [x] Old worktree `../fastpilot-refresh-design` removed (7 Dec, your answer: "yes remove the old worktree"); its branch stays on GitHub.
- [x] Local `.env`: `LLM_MODEL` changed from `gemini-2.5-flash` (404 for new projects) to `gemini-3.8-flash` (9 Dec, at your request: "change the env").
- [ ] Opik: read the `fastpilot` project's trace retention and tell the agent, to record it.
- [ ] Delete the old Qdrant Cloud cluster in its dashboard, and the `QDRANT_URL` line in FastPilot's `.env`.
- [x] Deploy the Qdrant v1.18.3 image (6 Dec, with Part 1; 4,241 points).
- [x] Apply infra #182 (Part 0): applied with R2 Backups Terraform on 5 Dec (founder confirmed 6 Dec).
- [x] Before the refresh build create the three R2 tokens for `fastpilot-corpus` (read-write for the workflow's publish and rollback, read-only for its other steps, read-only for the server; Part 0 of the plan), and note each one's expiry. Done 6 Dec: all three created, expiry 5 Dec 2027.
- [x] Before Part 3: create a separate Gemini project `fastpilot-refresh` with its own key and its own AI Studio monthly spend cap (your choice, 24 Nov: "Separate project and key"), and the GitHub Environment `corpus-refresh` limited to `main`. Done by 5 Dec (infra's `wiki/github-secrets.md`); the GitHub Environment `corpus-refresh` exists, limited to `main`.
- [ ] When the refresh PRs ask: approve the new packages (`beautifulsoup4`, `markdownify`, `lxml`, `tree-sitter` and grammars, `gitingest`: approved 5 Dec for Part 1; on the server an S3 client and `jq` still to come). `boto3` is already approved (25 Nov, with litellm).

## Decisions waiting for the founder

- **How the server's corpus status becomes public for the daily GitHub check** (needed by Part 5). The 24 Nov choice "Tag in /health + GitHub check" assumed the backend's `/health` is public; it isn't (only the frontend goes through Caddy), so that option text was wrong. Options: (a) Caddy serves the updater's `status.json` at `/corpus-status.json` (tag, point count, result, time; a Caddy change, founder merge) (recommended); (b) a Healthchecks.io ping (a new outside service); (c) expose one backend path through Caddy (widens what is public). The plan writes (a) as a proposal.

## Blockers

None.

## Open issues worth knowing

#23 (compose ports; handled by the production file), #29 (refresh), #30 (MCP), #31 (model follow-ups), #69 (Monaco 0.36.1 and the unmaintained streamlit-monaco; no known vulnerabilities), #71 (frontend image runs as root), #76 (backend image has no `.dockerignore`), #79 (two Opik clients), infra #118 (registry links use the old repository name), infra #122 (infra CI action pins, sops in CI), infra #111 (the index-restore helper fails on a brief `yellow` status), #90 (README tests badge says 213).
