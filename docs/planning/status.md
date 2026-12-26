# FastPilot status

The current state, the planned work and the open to-dos. Keep this file current: any pull request that changes what is done, open or next updates it. The history lives in [`wiki/log.md`](../../wiki/log.md).

**Updated:** 26 Dec 2026. **The December corpus is live** (`corpus-2026-12-24`, 3,121 points) on `sha-e5559b9`; the server looks for a new version every day, and a daily GitHub check opens an issue if that goes wrong. A refresh now runs by itself on the 2nd of each month. Dated: check the `fastpilot-refresh` Gemini credit before 2 Jan, 04:17 UTC (first scheduled refresh), and check that evening that it ran; the Gemini price doubles on 1 Jan; read the backend's memory for #133 on 30 Dec.

## Start of the next session

0. **Next: the first scheduled refresh, 2 Jan 2027, 04:17 UTC** (`corpus-refresh.yml`; off the hour, your choice 26 Dec: "04:17 on the 2nd (Recommended)", because GitHub may drop runs at busy times). It may start late or be dropped with no message (#157): if there is no run by that evening, start it by hand. Before it: check the `fastpilot-refresh` prepaid credit (about $6.40 for a normal run, and a run stops at $16 by its own count, which can differ from Google's bill; the $25 monthly cap is set). After it: read the run and its notice with the monthly checklist in `wiki/corpus-refresh.md`. If little has changed since 24 Dec, it ends as `no-change` and spends no Gemini or Voyage money. If it publishes, the server installs the new version by itself within a day, with no approval step; "Corpus rollback" undoes it. Done 26 Dec: the updater's first scheduled run (04:53 UTC, `ok: up to date`); the daily status check merged (#154), its first run by hand said `corpus status: ok`, and it runs daily at 08:40 UTC (#155). After the first scheduled run (27 Dec, may start late), check that it ran, from your account: `gh api 'repos/olaheavy-dev/fastpilot/actions/workflows/corpus-status.yml/runs?event=schedule&per_page=1' --jq '.workflow_runs[0] | [.actor.login, .created_at, .conclusion]'`.
   - **Part 5, Task 5.1 is live (25 Dec):** infra #229 and #233 and FastPilot #152 merged; `sha-e5559b9` deployed 16:45 UTC; `corpus-2026-12-24` installed 17:31 UTC (three search checks passed, a second run said `ok: up to date`, two live answers cited the new pages); the daily timer is on. A published version now goes live by itself within a day if its checks pass. To stop that, or to go back: infra's `wiki/fastpilot-production.md`, "The index updater".
   - **The first run was refused and rolled back (16:46 UTC):** Qdrant replaces a live collection only by one with the same dense vector settings, and May's has `on_disk: false` written out. infra #233 fixes both directions. No visitor saw the wrong index.
   - **After Part 5, to propose:** restore into a second collection and switch an alias, instead of replacing the live one in place (it fits in memory).
   - **Part 4 is done (24 Dec):** version 1 (`corpus-2026-05-14`, May's corpus) and version 2 (`corpus-2026-12-24`, the third refresh, #146) are published in the private bucket, and version 1 is locked for good (infra#223). Version 2 is no worse than May on all three scores. Figures: `wiki/corpus-refresh.md`, "First published refresh"; what went wrong on the way: `wiki/log.md`, 24 Dec.
   - **Live since 25 Dec:** the safety filter allows "you are now making…" (#145).
   - **Golden set:** the private file in the bucket is the corrected one of 24 Dec (Q4, Q5); the copy on the Mac is `~/.config/fastpilot/upload/golden_full.json`. Keep the 5 Dec file too: version 1's recorded scores were made with it. Suggestion, not decided: check the other template answers (Q3, Q8, Q10, Q12) against their sources, because Q4 had been wrong since it was written.
   - **Before any refresh:** check the Gemini credit and the monthly cap (the item after next). #143 would check the keys before any spend.
   - **Gemini price, 1 Jan 2027: checked 26 Dec.** The old per-call figures were guesses, most of them too low. Measured ($0.23): from January a normal refresh costs about $6.40, the planned worst case about $15.30. Your choices: limit per refresh "$16 (Recommended)", `fastpilot-refresh` monthly cap "$25 (Recommended)", live site "Keep $10 (Recommended)" (about 450 answers a month from January; read its usage page in January). The code charges the measured prices (#156). Figures: `wiki/corpus-refresh.md`, "What a refresh costs".
   - **Gemini money for `fastpilot-refresh`:** two limits stop it. The prepaid credit ran out on 8 Dec (402; topped up), and the AI Studio **monthly spend cap** was hit on 9 Dec (429 "temporarily rate-limited to prevent exceeding its monthly spending cap"; you raised it). Before each refresh, check that both leave room for the worst case, about $15.30 from January.
   - **Local measuring:** the local `.env` now sets `LLM_MODEL=gemini-3.8-flash` (it said `gemini-2.5-flash`, which gives 404 for new projects; changed 9 Dec at your request). A measuring script should still pass the code-default models, never read them from `.env`. Agent tasks cannot run locally under Rosetta (`mmap_anonymous_rw mmap failed`); build the images on the Mac (`deploy/docker-compose.local.yml`) for a local Agent check. The local stack needs Qdrant's gRPC port 6334 as well as 6333.
   - **Production** runs `sha-e5559b9` since 25 Dec, 16:45 UTC. Rollback: the same helper with `6581f81` (its public status file would stop working).
1. **#133, backend memory:** the backend was killed at its 384 MB cap on 15 Dec after a week of slow growth (about 24 MB a day). Likely contributor, not proven: `/health` built a new Qdrant client every 30 seconds. The next container ran the same check, answered no questions and grew only about 2.6 MB a day. Your choice, 23 Dec: "Fix, deploy, watch (Recommended)". Fix merged (#135) and deployed 23 Dec, 23:23 UTC. The first watch started at 220 MB on 23 Dec (222 MB on 24 Dec, 00:42 UTC) and ended with the 25 Dec deploy, which started a new container at 16:45 UTC. **Watch it:** compare the next readings with **222 MB (227,484 kB) at 17:32 UTC on 25 Dec**, after a few questions. **26 Dec, 14:19 UTC: 228 MB (233,112 kB)**, up 5.5 MB in 21 hours (about 6 MB a day), no restart. Take the next on 30 Dec, over the `operator-laptop` tunnel: `ssh root@10.0.0.1 'P=$(docker top fastpilot-prod-backend -eo pid,comm | awk "/uvicorn/{print \$1}"); grep RssAnon /proc/$P/status'`. Before the fix, about 24 MB a day was the bad case. If it still grows about 24 MB a day, look at Opik's background work next.
2. **Website video, personal-website #161 stage 2:** your choice "Cut inline + demo link (Recommended)". First re-render the cut in personal-website on `main` (`pnpm --filter explainers prepare-footage ~/source/code/portfolio/fastpilot/tools/demo/out`, then `pnpm --filter explainers render:fastpilot-cut`): the rendered cut files were lost when the merge removed the worktree (agent-workflows#69). The demo itself is in `docs/assets/demo/`.
3. Infra Phase 22 is finished: 22e step 5 (App Registry and docs) was done on 25 Nov, and infra#102 closed on 26 Nov.
4. Corpus refresh (#29, **finished and closed 26 Dec**): **Part 1 merged 6 Dec** (#99, squash 9760cc9). Deployed to production on 6 Dec with the new prompt line. Part 0: infra #182 merged 5 Dec; applied 5 Dec (founder confirmed 6 Dec): the private bucket `fastpilot-corpus` exists. All three R2 tokens are created (planned expiry 5 Dec 2027, but Cloudflare's token list shows none: infra#238; recorded in infra's `wiki/github-secrets.md`), and the `corpus-refresh` environment holds its seven secrets, including a key from the `fastpilot-refresh` Gemini project. **Part 2 built on #105 (7 Dec)**. Open follow-ups: #96, #97, #98, #110 to #114, #122, #141, #143 and #157 (#113 matters most: there is no way yet to publish a change to a setting that old and new searches must share), #100 (closed 8 Dec: already fixed by Part 2). **Live checks on 5 Dec (all passed, `OPIK_API_KEY=` empty, local Qdrant v1.18.3 with the 4,241-point snapshot):** smoke reindex 72 chunks → 72 points; categoriser agreement with May's map 301 of 514 (re-baselines); RAG faithfulness **0.900** (on the 0.90 gate) and coverage 0.935; Agent 9/10. Run evaluations with a paid-project key from `~/.config/fastpilot/eval.env` (the `.env` key is free tier, 20 requests a day) and always with `OPIK_API_KEY=` empty (`docs/evaluation-strategy.md`). Do not rebuild production with `07`: restore the snapshot (`DEPLOY.md`). The video can now gain a refresh scene (not planned).

## Open pull requests

Dependabot unless stated. None of the Dependabot ones is a security fix, and none reaches production until a deploy (`wiki/dependency-updates.md`). Each branch must be brought up to date with `main` before it merges (the repository's ruleset). Use an update merge, `gh pr update-branch <n>` without `--rebase`: a rebase rewrites the branch, which is a force-push (your choice, 28 Nov: "Update merge (Recommended)"). The update makes a new head commit, so ask `@codex review` again before merging (agent-workflows#66 asks whether that is needed).

None besides this file's own (26 Dec 2026).

Merged on 25 Dec: #150 (Part 5 decided and measured), #152 (the two status mounts), #153 (the go-live recorded; merged 26 Dec, UTC). Merged on 26 Dec: #154 (the daily status check), #155 (its daily schedule), #156 (measured Gemini prices, $16 limit per refresh), #158 (the monthly refresh schedule).

Merged on 24 Dec: #148 (first published refresh and the lock recorded); #140 (`--bootstrap`), #144 (first refresh failure) and #145 (golden-question check); #137 (corpus refresh Part 3; squash `be2d487`; Codex clean); #138 (status); #129 (Dependabot, `ruff` 0.17.6 to 0.17.7; squash `a1a4a23`; Codex clean). Dependabot ignored two rebase requests on #129, so it got an update merge, which worked because no other `uv` pull request was open.

Merged on 9 Dec: #126 (#118: several RAG asks at once, Part 3 timeout 240 minutes; squash `5d70816`; Codex clean).
- **New kind, from #77:** one grouped weekly PR moves the `python:3.12-slim` digest in the backend, frontend and runner Dockerfiles together. Merge on green checks. Check that the first one really is a single PR (Dependabot run logs).

Merged on 8 Dec: #123 (#121 Voyage retry in the evaluation judge, squash `83717ff`; Codex clean); #120 (handover); #119 (Agent runner retry; #114 items into the plan; Codex clean); #117 (#109: 3 asks, gate rule C, rescore on a dip; you approved the merge; Codex clean); #116 (status: Part 2 deployed); #107 (`python:3.12-slim` digest in all three Dockerfiles, one grouped PR as hoped); #108 (fakeredis 2.40.0 to 2.41.0). Both Dependabot PRs needed a second update merge and review, because merging one left the other behind `main` (agent-workflows#66). #105 (corpus refresh Part 2, squash `ae644cc`; Codex: three rounds, six findings fixed, clean on `daa98a0`). Deployed 8 Dec, about 10:12 UTC.

Merged on 6 Dec: #104 (Python floor 3.11.5; cleared `soupsieve` alerts #139–#141, closed 01:25 UTC; Codex clean); #99 (corpus refresh Part 1, squash 9760cc9; three Codex rounds, five P2s fixed, one deferred to #100). Infra #182 (Part 0) merged 5 Dec.

Merged on 5 Dec: #94 (ruff 0.17.5 to 0.17.6); #52 (qdrant/qdrant v1.18.0 to v1.18.3, squash 468cf76) after a local snapshot check (4,241 points, identical hybrid search top 5 on both versions) and a clean Codex review. Deployed 6 Dec (with Part 1); `qdrant-client` stays on 1.18.

Merged on 28 Nov: #53, #54, #55, #56, #80 (image-publishing actions; each publish on `main` passed, and the GHCR login worked on v4); #87 (status), #88 (built-in voice), #89 (dark take, new scenes), #91 (final demo, captions, viewer notes). personal-website: #164 (Remotion approved, owner exception while alert #15 was open), #165 (minimatch alert #15 fixed), #168 (the Remotion video tool, owner approved).

Merged on 26 Nov: #51, #57, #58, #59, #60 (Dependabot); #73, #74, #75, #77, #78, #81, #82, #83, #84.

Infra: #182 merged 5 Dec (Part 0), applied 5 Dec; #223 (lock on version 1) merged and applied 24 Dec; #229 (index updater) and #233 (restore over other vector settings) merged and applied 25 Dec.

## Where we are

- **Security alerts (25 Nov):** Dependabot alerts are now on (they were off). They found 138 open alerts (8 critical, 83 high, 44 moderate, 3 low) in indirect packages in `uv.lock`, each shipping in the backend image, the frontend image or both. #47 (merged) clears all 138 by upgrading the lock; an OSV scan of the new lock finds none. Your choices: "Do everything in one go", including Pillow 13, which needs Streamlit 1.67 and fastembed 0.9.1; and "Upgrade, approve boto3 (Recommended)" for litellm 1.111, which puts `boto3` in the backend image. Deployed 26 Nov, 22:42 UTC, after the 48-hour watch, and the public checks passed. Weekly update PRs start when the config merges (your choice: "Yes, after the alert fix (Recommended)"). Each `uv` PR needs `scripts/export_constraints.sh` run on its branch before CI passes (`wiki/dependency-updates.md`).
- **Live since 24 Nov 2026, 21:22 UTC** at [fastpilot.olaheavy.dev](https://fastpilot.olaheavy.dev), with Chat, Agent and Playground on. **Now on `sha-e5559b9`** (deployed 25 Dec 2026, 16:45 UTC; checks passed). Before that on `sha-6581f81` (deployed 23 Dec 2026, about 23:23 UTC). Before that on `sha-176147e` (deployed the same day, about 22:38 UTC). Before that on `sha-ae644cc` (deployed 8 Dec 2026, about 10:12 UTC: corpus refresh Part 2; checks passed). Before that on `sha-11f3052` (deployed 6 Dec 2026, about 01:10 UTC, with infra's `deploy-fastpilot.sh`: Qdrant v1.18.3 and corpus refresh Part 1; checks passed: all five containers healthy, `/health` healthy with `executor: runner`, Qdrant 4,241 points, site 200, WebSocket 101, runner sandbox unchanged, memory within caps, one live answer with 10 contexts). Before that on `sha-e97ff28` (deployed 26 Nov, 22:42 UTC; carries #47, #49, #63, #66, #73, #75, #77, #78). The 48-hour watch (22d) ended healthy: no errors, no OOM, memory peaks under caps, runner restarts only by its 6-hour rule; your choice: Agent and Playground stay on ("Keep them on (Recommended)"). After the deploy: `/health` healthy, `Qdrant/bm25` loaded, Opik pings once a minute per client, and a browser check in both themes found no request to any other site. Details: infra#128.
- **Themes fixed and deployed (24 Nov, about 23:55 UTC):** the app follows the visitor's system theme (the toggle is removed; your choice: "Follow the system only (Recommended)"), with code, link and border colours set for both themes and a readable Playground editor in dark mode (#40). Production runs `sha-7517b7a`; live checks in both themes passed. You chose "Stay on Streamlit (Recommended)": no React rewrite.
- **Privacy (25 Nov):** Streamlit usage statistics off (#63); Haystack, Opik's own Sentry crash reports and Hugging Face telemetry forced off (#66); decisions in `docs/production-decisions.md`. Google Fonts and jsDelivr removed by #73 (fonts and Monaco 0.36.1 served from our own site; upgrade weighed in #69, no known vulnerabilities). Opik's connection pings every 60 s, not every 6 s (#78; your choice: "Every 60 seconds (Recommended)").
- **Build hygiene (26 Nov):** base images pinned by digest with grouped Dependabot updates (#77; your choice: "Pin all three + Dependabot (Recommended)"); frontend `.dockerignore` (#75); README and wiki links to `olaheavy-dev/fastpilot` (#74).
- **Showcase video (26 Nov):** one route for #20 and personal-website#135 (#81; your choices: "Remotion for everything", Remotion in personal-website, "Cloned voice, labelled", replaced on 28 Nov by the built-in voice). Part A built (#82): `tools/demo/` narration, live-site recorder and manifest; script approved with four ports from the Loom demo and Foresight (#83, #84). **Finished 28 Nov:** a 2 min 16 s narrated demo in `docs/assets/demo/` (dark mode, four explainers, long waits sped up and labelled, `.vtt` captions, AI label in the first and last 5 seconds) and a 20.5 s silent cut for the website, made with Remotion in personal-website (#168). README links the demo instead of Loom.
- **Model:** `gemini-3.8-flash` with `gemini-3.5-flash-lite` as fallback (#32), running in production.
- **Qdrant (6 Dec):** v1.18.3 deployed; the collection kept its 4,241 points.
- **Corpus (5 Dec):** Part 1 moved the corpus code and the evaluation instruments into FastPilot (`corpus/`, `evaluations/`). The new chunker gives 3,296 chunks on May's documents against 4,241 in May's index, so the first refresh re-baselined. Categories now come from eight reliable rules plus Gemini. The golden set's public file holds ids, questions and sources only; the reference answers are private. Merged as #99 and deployed 6 Dec (`sha-11f3052`).
- **Corpus:** `corpus-2026-12-24` (3,121 points), live since 25 Dec 2026, 17:31 UTC. The May 2026 corpus is version 1 in the private R2 bucket, locked. Its index snapshot (4,241 chunks, SHA-256 `762a6402…`) is also in `~/source/code/portfolio/fastpilot-index-snapshots/` on the founder's Mac.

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
| 4 | Phase 22d watch, 22e uptime (infra #102) | done: 22d on 26 Nov (infra#128), 22e on 25 Nov, infra#102 closed 26 Nov | founder (infra) |
| 5 | Corpus refresh build (#29), seven PRs: [plan](../superpowers/plans/2026-11-24-corpus-refresh.md), [diagrams](https://claude.ai/artifact/Wjm2iHjE9zDAYvH1taet5R); plan reworked on 24 Nov after two fresh reviews | **Done 26 Dec.** Part 0 (infra #182) merged and applied 5 Dec; Part 1 (#99) merged and deployed 6 Dec; Part 2 (#105) merged and deployed 8 Dec; #118 (timeout 240 min) merged 9 Dec as #126; Part 3 (#137, [diagrams](https://claude.ai/artifact/QoCeFs7htHZCv4iQhViB1s)) merged 24 Dec; Part 4 (#140, #144, #145, infra #223) done 24 Dec: versions 1 and 2 published, version 1 locked; Part 5: the updater (Task 5.1) live 25 Dec; Task 5.2 (daily status check) merged 26 Dec (#154); daily (#155) and monthly (#158) schedules added 26 Dec | founder for Parts 0, 1, 2, 3, 5 and the bootstrap lock; agent for Part 4 |
| 6 | MCP server (#30), with the "About & connect" page in the app (it also shows the corpus date and the last check: decided 24 Nov, not built), `docs/mcp.md`, and the search-engine work (README, repository topics, a project page on the personal website, the MCP Registry listing) | next; design first | founder for the hosted part |
| 7 | Model follow-ups (#31): cost per call, router fallback | backlog | agent |
| 8 | Showcase video (#20, personal-website#135, #161): one route, [design](../superpowers/specs/2026-11-26-showcase-video-design.md), [diagram](https://claude.ai/artifact/KyL1sNL3rB2qdM96xTNd8F). FastPilot: walkthrough, script, narration; personal-website: Remotion scenes and edit | done 28 Nov: demo in `docs/assets/demo/` (#91), the Remotion tool in personal-website (#168); next, the website cut on the FastPilot page (#161 stage 2) | agent for #161 stage 2 (personal-website); founder merge if it adds a dependency |

## Founder to-dos

- [x] AI Studio, Spend page: set the `fastpilot-refresh` monthly cap to $25 (26 Dec 2026).
- [ ] Before 2 Jan 2027, 04:17 UTC: check that the `fastpilot-refresh` prepaid Gemini credit is at least $20 (a run stops at $16 by its own count, and the bill can differ), and top it up if not.
- [ ] On the evening of 2 Jan 2027: check on the Actions page that "Corpus refresh" ran; if not, start it by hand.
- [x] (25 Dec) After the updater's installer has run, before its first run: put the server's read-only R2 token, from your password manager, in `/home/apps/fastpilot-prod/r2-read.env` on the server (mode 600; the command is in infra's `wiki/fastpilot-production.md`, "The index updater", step 2).
- [x] Merge the `orjson` fix and approve a deploy (both 23 Dec).
- [ ] By 31 May 2027: check that `langsmith` no longer needs `meteorjson` (its maintenance ends then).
- [ ] Agent: take the next `meteorjson` release once it is 7 days old (3.13.0 has three medium advisories, not loaded by the backend at start).
- [ ] Agent: take the next Pillow release (newer than 13.0.0) once it is 7 days old; alert #145 was dismissed on 25 Dec because `ImageMath` is not used.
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
- [x] Before the refresh build create the three R2 tokens for `fastpilot-corpus` (read-write for the workflow's publish and rollback, read-only for its other steps, read-only for the server; Part 0 of the plan), and note each one's expiry. Done 6 Dec: all three created, planned expiry 5 Dec 2027 (Cloudflare's list shows none: infra#238).
- [x] Before Part 3: create a separate Gemini project `fastpilot-refresh` with its own key and its own AI Studio monthly spend cap (your choice, 24 Nov: "Separate project and key"), and the GitHub Environment `corpus-refresh` limited to `main`. Done by 5 Dec (infra's `wiki/github-secrets.md`); the GitHub Environment `corpus-refresh` exists, limited to `main`.
- [x] When the refresh PRs ask: approve the new packages (`beautifulsoup4`, `markdownify`, `lxml`, `tree-sitter` and grammars, `gitingest`: approved 5 Dec for Part 1; on the server the AWS CLI image and `jq`: approved 25 Dec for Part 5). `boto3` is already approved (25 Nov, with litellm).

## Decisions waiting for the founder

None (25 Dec 2026).

## Blockers

None (25 Dec 2026).

## Open issues worth knowing

#23 (compose ports; handled by the production file), #141 (bootstrap upload during a clean-up), #143 (check the model keys before any spend), #157 (notice a missing monthly refresh), #30 (MCP), #31 (model follow-ups), #69 (Monaco 0.36.1 and the unmaintained streamlit-monaco; no known vulnerabilities), #71 (frontend image runs as root), #76 (backend image has no `.dockerignore`), #79 (two Opik clients), infra #118 (registry links use the old repository name), infra #122 (infra CI action pins, sops in CI), #90 (README tests badge says 213).
