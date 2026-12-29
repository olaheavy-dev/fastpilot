# Corpus Refresh

> The monthly job that rebuilds FastPilot's knowledge base from the public FastAPI sources, scores
> it, and publishes it only if it is no worse than the version now live. Code: `corpus/`
> (`refresh.py`, `stages/`) and `evaluations/`. Design: `docs/superpowers/specs/2026-11-23-corpus-refresh-design.md`;
> build plan: `docs/superpowers/plans/2026-11-24-corpus-refresh.md`. Module map: [[component-architecture]].
> Endpoints it reads: [[endpoint-summary]].

## What it is

A **corpus** is the set of documents the chat answers from: the FastAPI docs, the full-stack
template and selected GitHub issues and discussions. A **version** is one built, scored and
snapshotted copy of it, stored in a private Cloudflare R2 bucket under `corpus/<tag>/`
(tag form: `corpus-YYYY-MM-DD`). `corpus/index.json` is the one list of versions. The server
reads it and installs the newest `published` one.

The refresh is a command, `python -m corpus.refresh`, made of nine **stages**. Each stage
reads the manifests of the earlier stages, does one job, and writes its own manifest. A
**manifest** is a small JSON file in `<work-dir>/manifests/` with the stage name, run id,
status (`ok`, `failed` or `no-change`), counts, details, and start and finish times. A stage
refuses to start unless every earlier manifest is `ok` and from the same run. Manifests hold
ids, counts and reason codes only, never corpus text.

## The stages, in order

| # | Stage | What it does | Manifest holds |
|---|---|---|---|
| 1 | `check-changes` | Asks whether anything changed enough to build: 5 or more docs pages (compared by the hash of the converted Markdown), a new template release, 20 or more new recent thread ids, or 90 days since the last corpus. Nothing changed means `no-change` and the run ends green. A docs page that fails (any answer but 200, 404 or 410) is an error (`probe-error`), never a removed page. It also pins the baseline (see below). | counts, trigger names, pinned baseline (tag, seq, snapshot hash) |
| 2 | `fetch` | Downloads the three public sources into `<work-dir>/fetched/`. Threads are chosen by `corpus.selection` (maintainer-answered only, scored; threads the golden set cites are always kept). When a recent thread is also an all-time pick, the next recent thread takes its place; older threads (`fill`) are used only when the window has no more. Only a docs page that answers 404 or 410 is left out as gone. A page that still answers 5xx or 429, or cannot be reached (a connection dropped mid-page included), after three tries stops the crawl at once; any other error (403 and other 4xx, not retried) is counted and the crawl goes on. Either fails the stage with `docs-unavailable` (a count of pages, no paths), so an outage or a blocked crawler never reads as removed pages. | counts, ids, GitHub call count, `pinned_problems` |
| 3 | `validate` | Refuses a fetch that answered but is wrong (a 404 page for every URL, an empty GitHub page): counts within tolerance, English pages only, must-exist pages present. | failed checks by name and numbers |
| 4 | `build` | First tries the keys and files that later stages need ([Preflight](#preflight-one-tiny-request-before-any-spend)). Then converts, redacts emails and key-like strings in threads, categorises every document (rules first, `gpt-6-luna` for the rest), checks the category bounds, writes `documents.jsonl`. Each valid model answer is saved at once in `<work_dir>/cache/categories.jsonl` (kept across failed or stopped builds, so a retry does not pay again). If the model says `general`, it is asked once more for the most specific category; if it says `general` again, the document stays `general` and the 6% gate decides. Saved answers carry a fingerprint of the categoriser model and prompt, so a change of either means they are not used. `reasked_general` and `stayed_general` count only documents asked in this attempt (answers from the cache or the previous corpus are not re-asked). A failed build keeps `build/documents.failed.jsonl` for diagnosis (index never reads it), and the `general-share` failure lists the `file_path`s filed as general. | counts, category counts, `category_rebaseline`, `reasked_general`, `stayed_general`, `template_ref`, `recent_ids` |
| 5 | `index` | Embeds the documents (Voyage dense, BM25 sparse) into a Qdrant collection and takes a snapshot with its SHA-256. Checks the chunk count (at most 6,000 and within 25% of the last corpus) and the snapshot size (at most 200 MB). The Voyage tokens are counted batch by batch as Voyage answers (the index refuses to start if the Voyage embedder has no client to count on), so a failure on a later Voyage batch, in FastEmbed or in Qdrant still records every billed batch in the failed manifest and a retry starts from them. Fails early with reason `qdrant-key-missing` when `CORPUS_QDRANT_API_KEY` is empty, before any Voyage tokens are spent (the backend refuses to query Qdrant without a key; Part 3 starts the job's Qdrant with a per-job random key). | counts, index settings fingerprint, `settings_migration` |
| 6 | `golden-health` | Decides which golden questions are still valid: a source removed makes a question stale; a changed source is compared with the passages the answer was written from (see [Golden questions](#golden-questions-when-is-an-answer-stale)). At least 10 of 12 must stay valid. | valid ids, stale ids with reason codes |
| 7 | `evaluate` | Starts the published backend and runner images, asks the valid questions and the Agent tasks through HTTP, and records per-question scores. Rescores the previous snapshot when needed, including on a dip against the previous report's scores (reason `dip`, from 8 Dec 2026, #109), and does a side-by-side rerun when the dip stays. Also runs the freshness probes (report only). Fails with reason `qdrant-key-missing` before any container starts when the key is empty. | scores, baseline scores, rescore reasons, rerun, probes |
| 8 | `decide` | The gate. Floors: faithfulness at least 0.80, answer coverage at least 0.90, Agent success at least 0.80 (faithfulness was 0.90 until 7 Dec 2026; see the note under the monthly checklist). Dip rule (changed 8 Dec 2026, #109): block if faithfulness or coverage, averaged over the two side-by-side runs, is lower by more than 0.03, or if the Agent is 2 or more tasks lower on both runs. Until 8 Dec the RAG part needed both runs to be worse. Each golden question is asked 3 times per scoring (`rag_asks`), 4 asks at a time (`rag_workers`, 9 Dec 2026, #118). | decision status and reason codes |
| 9 | `publish` | With `--publish`: uploads six files, then adds the version to `index.json`, then opens the notice issue and stale-question issues, then applies retention. Without it: writes what it would do. | tag, warnings, report path |

```mermaid
flowchart TD
    A[check-changes<br/>pin the baseline] -->|no change| Z[run ends green<br/>nothing published]
    A -->|something changed| B[fetch]
    B --> C[validate]
    C --> D[build<br/>redact, categorise]
    D --> E[index<br/>embed, snapshot]
    E --> F[golden-health<br/>which questions are valid]
    F --> G[evaluate<br/>score, rescore, probes]
    G --> H{decide<br/>floors and dip rule}
    H -->|blocked| X[run fails<br/>one failure issue]
    H -->|ok| I[publish<br/>six files, then index.json]
    I --> J[notice issue<br/>stale-question issues<br/>retention]
```

### Golden questions: when is an answer stale?

Each stored reference answer was written from passages, kept with it in the private golden file. When a cited
source changes, golden-health compares those passages with the source's new text:

1. Every passage still stands word for word (spacing aside): valid, no model call.
2. A passage changed: the judge model (`claude-haiku-5-5`) gets the answer, the changed passages and the whole new page. It says NO only if the
   update contradicts the answer or removes something it relies on. A renamed function, setting or file counts.
   A reply that is neither YES nor NO (declined, cut off or empty) says nothing about the answer: it is asked again,
   and after three such replies the stage fails with `error`.
3. A changed source with no text, or no stored passage: stale, no model call.

A question that was already stale is compared on all its sources, because the one that made it stale may not
have changed since.

Known limits: step 1 does not notice a warning added elsewhere on a page whose passage is unchanged, nor a
change of indentation alone, and the
model can miss a rename. In a trial on 28 Dec 2026 `claude-haiku-5-5` missed 8 of 19 (a script picked the names, and some
hardly matter to the answer), and called 3 of 24 answers stale although their page had not changed. Gemini, the judge until
then, missed 1 of 10 and called none of 12 stale in its own trial. So read each stale-question issue before you accept it.

Until 24 Dec 2026 the check asked "is the answer still correct and supported by these sources?" and sent only the
first 12,000 characters of each. That rejected 9 of 12 answers against May's **own unchanged** text, so it
measured the answers' style, not staleness. Founder, 24 Dec 2026: "Compare old and new (Recommended)". The trial
of the new check, with the real model: all 12 pass on that day's pages (two answers corrected first), all 12 fail
when every source is replaced by another page, and 9 of 10 fail when one code name is renamed.

**To change a golden answer:** edit a copy of the private file. When the sources change, update the answer's
`reference_contexts` and the public `evaluations/golden_dataset.json` in a pull request. **The order: merge, then
the founder uploads the private file to the bucket as `eval/golden_full.json`, then run.** While the two files cite
different sources, a run stops at "Fetch the private golden file", before any paid call. A change to an answer's
text alone is not caught that way, so do not run in between. The next refresh judges every question whose sources
changed or that was stale, and scores the previous corpus again, so both are measured with the same set. Keep the
file version 1 was scored with: `--bootstrap` refuses any other (`golden-mismatch`).

Every model request is charged to the budget before it is sent, retries included, so a request that fails is
counted too and a limit stops the run before the request that would pass it. The categoriser and the
golden-health judge send one request per call (SDK retries off; after a 408, 429, 5xx or a dropped connection
`with_retries` asks again after 5, 20 and 60 seconds, each ask charged; a request
may take 60 seconds, 180 for the evaluation judge and golden-health's, whose prompts hold whole pages); the evaluation judge charges each attempt of
its JSON retry loop (SDK retries off there too). The judge must give one verdict per numbered claim or criterion; a
reply that repeats or skips a number is asked for once more, and after that an item without a clear yes does not count. The backend's own model calls happen inside its container, so
they are estimates: 2 calls per ask and 5 per Agent task (dollars: "What a refresh costs", below). Every stage
records its spend so far in its manifest, a failed one too, so a later `--stage` run in another
process (or a retry) carries the total forward and the budget holds across pieces.

The evaluation's coverage score reranks with Voyage (`rerank-2.5`). Those rerank calls are not counted against
any limit: the Voyage token limit counts the preflight's and the index's embeddings and the freshness probes' query
embeddings (estimated), not reranking or the backend under evaluation. Their client (`eval_common.voyage_client`) makes up
to 6 attempts on a 429, a 502/503/504 or a timeout (not a 500 or a connection error), waiting 31 to 35 seconds
in all between attempts, with a 30-second limit per request (about 3.5 minutes at worst per call). So a brief
Voyage overload no longer fails the evaluate stage (#121, 8 Dec 2026: two timing runs for #118 stopped on one).

## The workflows (Part 3, 24 Dec 2026)

Three files under `.github/workflows/`. Two run by themselves: `corpus-status.yml` daily (`40 8 * * *`, UTC) and
`corpus-refresh.yml` monthly (`17 4 2 * *`: the 2nd at 04:17 UTC, first on 2 Jan 2027). `tests/test_workflows.py` requires
exactly these two lines. All three can be started by hand from the repository's **Actions** page (**Run workflow**).

**Around the 2nd:** beforehand, check that OpenAI and Anthropic both have credit for a refresh ("What a refresh costs", below) and for
the live site: the refresh uses the live site's keys, so it shares their credit, and any monthly limit set at Anthropic (OpenAI has none). GitHub can delay or drop a scheduled run without telling anyone
([docs](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)).
The daily check opens an issue the next day if no run has started (#157); then start one by hand. If it published a version, the server installs that by itself within a day, with no
approval step; "Corpus rollback" undoes it.

The refresh needs a published version to compare with; version 1, May's corpus, was published on 24 Dec 2026,
and its folder has a permanent lock in R2 (nothing in it can be deleted or overwritten; infra's Terraform).

**Corpus refresh** (`corpus-refresh.yml`; the `force` box is `--force`):

| Step | What it does | Secrets it holds |
|---|---|---|
| Prepare | Pulls this commit's backend and runner images, starts a throwaway Qdrant (1 GB, random key) | none |
| Golden file | `python -m corpus.golden_file`: downloads the private golden file and checks it against the public one | R2 read keys |
| Build and evaluate | `--until decide`, then writes `decision` | R2 read keys, OpenAI, Anthropic, Voyage, workflow token |
| Publish | Only when `decision` is `publish`: `--stage publish --publish` | R2 write keys, workflow token |
| Report a failure | Only after a failure or a cancel: `--report-failure` | R2 write keys, workflow token |

`decision` is `no-change` (ends green, nothing else runs), `publish` or `fail`. Reason codes for a run that stopped
before the first stage: `prepare-failed` (often this commit's images are not built yet: wait for "Publish GHCR images",
then run again) and `golden-file-failed`. If the install step fails, no issue opens; GitHub's email is the only notice.
If publish is cut off, or fails with `store-error` or `error`, the issue says the version **may already be listed**: check
`corpus/index.json` before another run.

### Preflight: one tiny request before any spend

A **preflight** is a check made before the real work, as pilots do before take-off. `build` is the first stage that pays
for anything, so it starts by asking each paid service for one tiny real answer and loading the BM25 files
(`corpus/preflight.py`, #143). It costs less than one cent. A quiet month never reaches it. If something fails, the run
stops there with reason `preflight` and names every problem in the failure issue:

| Reason code | What it means | What to do |
|---|---|---|
| `model-name-unknown` | A model name in the settings is not a `gpt-…` or `claude-…` name, or the judge is not a Claude model | Correct the model names (`app/config.py`, or `LLM_MODEL` in a local `.env`) |
| `openai-key-bad`, `claude-key-bad` | The key is missing, badly pasted (a space or a line break in it) or refused (401, 403) | Set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` again in the `corpus-refresh` environment |
| `openai-credit-or-limit`, `claude-credit-or-limit` | No credit, a spend limit reached, or a rate limit still refused after four tries (402, 429; for Claude also 400, its answer when a limit you set is reached) | Check the credit and the limits: OpenAI's Limits page, or Billing and Limits in the Claude Console |
| `openai-check-failed`, `claude-check-failed` | Any other failure, such as an outage or a model that no longer exists | Run again later; if it repeats, check the model names in `app/config.py` |
| `voyage-key-bad` | The key is missing, badly pasted or refused | Set `VOYAGE_API_KEY` again |
| `voyage-limit` | Voyage still answered 429 after six tries | Check the Voyage account's billing and limits |
| `voyage-check-failed` | Any other Voyage failure | Run again later; if it repeats, check the key, the account and the model names |
| `bm25-files-failed` | The BM25 word-search files could not be downloaded from Hugging Face | Run again later |

It cannot see **how much** credit is left: a small balance passes, and the run then stops when it is used up. So the
check of the prepaid credit before the 2nd stays.

**Corpus rollback** (`corpus-rollback.yml`): enter the bad version's tag. It marks the version `rolled-back` and deletes
nothing. The server's index updater (live since 25 Dec 2026) installs the newest version still
published on its next daily run (04:30 to 05:00 London time), so a rollback reaches production then.

**The status file.** The updater writes `status.json` (`tag`, `points`, `result`, `checked_at`) in
`/home/apps/fastpilot-prod/corpus-status`. `deploy/docker-compose.prod.yml` mounts that folder read-only twice: in the
backend (`/health` reports it) and in the frontend's `static/corpus`, so it is **public** at
`/app/static/corpus/status.json`. `tests/test_compose.py` pins both mounts. The deploy script creates
the folder. How the updater works, and what each `result` means: infra's `wiki/fastpilot-production.md`, "The index updater".

**Corpus status** (`corpus-status.yml`, plan Task 5.2, 26 Dec 2026): `python -m corpus.status_check` reads the public
status file and the bucket's `index.json` (read keys only) and keeps **one** issue (label `corpus-refresh`):

| Finding | When | Issue |
|---|---|---|
| `ok` | The newest published version is live with the right number of points | closed |
| `waiting` | The server runs another version, but `index.json` changed less than 48 hours ago; or an install started less than 90 minutes ago | left as it is |
| `lagging` | The same, after 48 hours (a publish or a rollback restarts the clock) | opened or updated |
| `failed` | The last result starts with `failed:` | opened or updated, at once |
| `blocked` | The last result starts with `blocked:`: the backend does not match the newest version | opened or updated, at once |
| `skipped` | The last result starts with `skipped:`. The file holds only one run, so the first skip counts; the next good run closes the issue | opened or updated, at once |
| `cut-off` | `installing` for more than 90 minutes | opened or updated, at once |
| `wrong-count` | The newest version's name with another number of points | opened or updated |
| `stale` | The server has not checked for 50 hours (timer off, server broken) | opened or updated |
| `unreachable` | Two reads a minute apart failed, or the file is not what the updater writes | opened or updated |

When the problem changes, the check also adds a comment, because GitHub sends no notice for an edited issue. A finding
leaves the run green, because the issue is the alarm. The run fails only when it could not check (bucket or
GitHub down); GitHub then emails the account that last changed the `cron` line.

**A refresh that never started** (#157): the same daily run asks GitHub whether "Corpus refresh" has a run on `main`
since it was last due (the 2nd, 04:17 UTC). If a day has passed without one, it opens a second issue, "The monthly corpus
refresh did not start", and closes it once a run has started, by itself or by hand. How that run ends is not its concern:
a failed refresh opens its own issue, or GitHub only sends its email if the run stopped by the install step or earlier. This needs `actions: read`. It cannot notice that GitHub has switched off the daily
check itself (step 7 of the monthly checklist).

The logs are public. Errors print only their type; the files' shape and secrets are pinned by `tests/test_workflows.py`.

## Running it locally

```
uv run --frozen python -m corpus.refresh [flags]
```

| Flag | Meaning |
|---|---|
| `--force` | Build even when check-changes finds no change (and when there is no previous corpus). |
| `--until <stage>` | Run the stages up to and including this one. |
| `--stage <stage>` | Run only this stage. Earlier manifests must already be `ok` for the same `--run-id`. |
| `--publish` | Really publish. Without it, publish only writes `<work-dir>/publish/report.json`. |
| `--bootstrap-baseline` | **Local only.** With nothing published yet, takes every golden question as valid (no judge call) and gates on the floors alone. It does nothing when a published baseline exists. Never use it in a workflow; a test guards that. The command line refuses it with `--publish`, when `GITHUB_ACTIONS=true`, and as an abbreviation (`--bootstrap-b`). Publish also refuses a run made with it (`bootstrap-decision`), so a later `--stage publish --publish` on the same run cannot publish it. |
| `--rollback <tag>` | Mark one version `rolled-back` in `index.json` (needs the write token). Touches no file. Refuses an unknown tag or the only `published` version. |
| `--bootstrap` | Publish May's corpus as the first version (see "The first version" below). A dry run unless `--publish` is given. Needs `--snapshot`, `--documents`, `--sources` and `--scores`. |
| `--clean-partial` | With `--bootstrap` only: first delete a half-uploaded `corpus/corpus-2026-05-14/`. Refused once `index.json` lists a version. It first writes an empty `index.json`, so an upload still under way can no longer finish. |
| `--report-failure` | Open or update the one failure issue and copy the manifests to `runs/<run-id>/`. |
| `--work-dir <path>` | Where manifests and build output go (default `.corpus-work`). |
| `--run-id <id>` | Default `$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT`, else `local-<UTC timestamp>`. |

Exit codes: 0 when every stage is `ok` or the run ends `no-change`; 1 when a stage fails;
2 for a usage error or a stage that is not built; 130 when interrupted. A stage failure prints only the stage name
and an error type or reason code to the console.

### The first version (`--bootstrap`, once)

`--bootstrap` published May's corpus, which production ran until 25 Dec 2026, as `corpus-2026-05-14`, `seq` 1. Later refreshes compare
against it. It checks every input and builds every file before it touches the bucket (so a dry run does too), and refuses with one reason code:

| Reason | Meaning |
|---|---|
| `snapshot-changed` | The snapshot's SHA-256 is not the recorded one (`762a6402…`). |
| `documents-mismatch` | The processed folders do not hold exactly the documents of May's `documents.jsonl`, each text under its own page. |
| `golden-mismatch` | The golden file is not the one the scores used (set `FASTPILOT_GOLDEN_FULL`), or cites a page May lacks. |
| `scores-incomplete`, `settings-mismatch` | The `--scores` file lacks a score or count, or today's backend could not query the index. |
| `already-published` | `index.json` lists a version already: the bootstrap is the first version or nothing. |
| `archive-incomplete` | The sources archive, extracted again, does not give back all of May's documents. |
| `version exists` | A crashed upload left the folder. Run again with `--clean-partial` (only when no other bootstrap is running; no longer possible for version 1, locked since 24 Dec 2026). |
| `upload-mismatch` | A file read back from the bucket differs from the local one. Run again with `--clean-partial`. |
| `index-conflict` | Another run wrote `index.json` or used `--clean-partial` meanwhile. This run listed nothing. Read `index.json` before doing anything else. |
| `store-error` | A bucket call failed. The version may be published all the same (a lost reply): read `corpus/index.json` first, and use `--clean-partial` only if the tag is not listed. |

The `--scores` file is `evaluations/bootstrap_scores.json`: the 5 Dec 2026 scores (faithfulness 0.900, coverage
0.935, Agent 9 of 10; one ask per question), the snapshot's hash, the counts and the index settings. They are a
record only. The chunker changed from version 1 to 2, so the first refresh scores May's snapshot again itself.
Two values were never recorded and say so: `backend_image` is `unrecorded` and `qdrant_version` is `unknown`.
Only pages that a rule places get a category; the others count as `uncategorised`, and the first refresh
re-baselines the shares.

### Environment (names only; never paste values into issues, logs or chat)

| Name | Used by |
|---|---|
| `OPENAI_API_KEY` | `gpt-6-luna`: the answers and the categories. The live site's key (founder, 28 Dec 2026: "Same key as the live site"). |
| `ANTHROPIC_API_KEY` | `claude-haiku-5-5`: the evaluation judge, golden-health and the backup model. Also the live site's key. |
| `VOYAGE_API_KEY` | Embedding, reranking and the freshness probes. |
| `GITHUB_TOKEN` | fetch (reading `fastapi/fastapi`), and the issues the refresh opens. |
| `R2_ENDPOINT`, `R2_READ_ACCESS_KEY_ID`, `R2_READ_SECRET_ACCESS_KEY` | Reading `index.json` and snapshots. |
| `R2_WRITE_ACCESS_KEY_ID`, `R2_WRITE_SECRET_ACCESS_KEY` | **Publish (`--bootstrap --publish` too), rollback and failure report only.** Leave unset for every other run. |
| `FASTPILOT_GOLDEN_FULL` | Path to the private golden file with the reference answers. |
| `CORPUS_QDRANT_URL`, `CORPUS_QDRANT_API_KEY`, `CORPUS_ALLOW_REMOTE_QDRANT` | The scratch Qdrant the index stage rebuilds (see the target guard below). |
| `CORPUS_BACKEND_IMAGE`, `CORPUS_RUNNER_IMAGE` | The published images to score. Default `sha-<first 7 of $GITHUB_SHA>`. For a local run, build both from the branch commit and tag them `sha-<7>`. |
| `OPIK_API_KEY` | Keep **empty**, so an evaluation run never registers prompts in Opik. The evaluation backends force it empty. |

## Safety rules

- **Fail closed.** A check that cannot run, or a stage that errors, fails the run. Nothing publishes on a doubt.
- **One pinned baseline per run.** check-changes records the newest `published` version (tag, seq, snapshot hash). Every later stage uses that one, never "the latest". Reason codes:
  - `baseline-gone`: the pinned version is no longer in `index.json`.
  - `baseline-moved`: publish found a newer `published` version than the pinned one.
  - `already-published`: the newest entry already has this run's snapshot hash (a rerun after the index write).
  - `settings-migration`: a query-compatibility field differs from the baseline (see below).
  - `budget`: a spend limit was crossed (model calls, model dollars or Voyage tokens; the limits are in `corpus/config.py`).
  - `bootstrap-decision`: publish found a golden-health or decide manifest made with `--bootstrap-baseline` (local only, never published).
  - `docs-unavailable`: fetch could not load some docs pages: an answer other than 200, 404 or 410 (server errors, rate limits and network errors after three tries). The manifest counts them in `docs_pages_unavailable`. Run again later.
  - `evaluation contaminated`: an answer or Agent task hit a rate limit, used the fallback model, had no contexts, came from the wrong collection, or its request failed (a 5xx or a dropped connection; the Agent from 8 Dec 2026, #114), and a second ask did the same.
  - `error` in build, golden-health or evaluate, or `evaluation-contaminated`: first check the credit at OpenAI and at Anthropic, and any monthly limit at Anthropic. When either runs out **during** a run, it stops with one of these and does not name the cause.
  - `preflight`: a key, the credit or a file failed before any real spend. The codes beside it name what: [Preflight](#preflight-one-tiny-request-before-any-spend).
- **Create-only version files, conditional index writes.** publish claims `corpus/<tag>/`, writes each file create-only, and reads each back to compare its SHA-256. A file that exists fails the run and nothing is deleted. `index.json` is written last, conditional on the ETag read before (`If-Match`); a conflict fails the run and nothing is retried. After the index write nothing can fail the run: errors become warning codes.
- **No corpus text in public places.** Issues, the console and the run summary get ids, counts and reason codes from fixed templates. An exception shows only its type. A test runs every stage on fixtures carrying a marker string and checks it never appears.
- **Secrets by allowlist.** The backend containers get an explicit list of variables (OpenAI, Anthropic, Voyage, Qdrant, fixed evaluation switches), never a copy of this process. The code runner container has no network and no secret. R2 write keys are read only by publish (`--bootstrap --publish` too), rollback and failure report.
- **Qdrant target guard.** The index stage drops and rebuilds its target collection, so it accepts only `localhost`, `127.0.0.1`, `::1` or a plain Docker service name. Any other host needs `CORPUS_ALLOW_REMOTE_QDRANT=1`. Never point it at production.

## The settings fingerprint split

`index_settings` is the fingerprint of how an index was built. Founder decision, 6 Dec 2026:
"Split the list (Recommended)". It has two parts (`app/components/vector_names.py`):

- **Query-compatibility fields** must match for the backend to query the index correctly:
  `collection`, `voyage_embed_model`, `voyage_dimension`, `sparse_model`, `dense`, `sparse` (the vector names). A difference fails closed.
- **Provenance fields** are recorded and never block: `chunker_version`, `qdrant_version`, `fastembed_version`.

`GET /health` reports both: `index_settings` (everything) and `query_compat` (the subset). See
[[endpoint-summary]]. The server updater (infra, Part 5) compares `query_compat` only.

## Runbook: a settings migration

**Provenance-only change** (for example a new chunker version, or a Qdrant or FastEmbed upgrade).
This is automatic. The run notes it as `settings_migration` and then:

1. **index** skips the 25% chunk-count tolerance for this one run. The 6,000-chunk cap still applies.
2. **build** skips the category-share check once and records `category_rebaseline` (the notice says so). The 6% cap on `general` always applies (2% until 7 Dec 2026; raised by the founder after the measured run).
3. **evaluate** rescores the previous snapshot side by side (restored as `<collection>_prev`, scored by its own backend) with the current judge and model, so a change in method never reads as a change in quality.
4. **decide** compares the new score against that rescored baseline.

The first refresh after the May bootstrap goes this way: the chunker changed from version 1 to 2.
What to do: nothing, then read the notice and check the scores as in the monthly checklist.

**Query-compatibility change** (a new embedding model or dimension, a new sparse model, a new collection name or new vector names).
The refresh **fails closed** in evaluate with `settings-migration`, because the old and new indexes cannot be compared
and the live backend could not query the new one. Steps that follow from the code and the design:

1. Make the change in a reviewed pull request that changes the settings and the backend together (`app/config.py`, `app/components/vector_names.py`). Do not start a run before the backend image exists.
2. Publish the backend image for that commit. The new index and the new backend must go live together: the server updater skips (status "blocked") while the backend's `query_compat` differs from the version's, and a new backend cannot query the old index.
3. Run the refresh locally to the end of `golden-health` to check that the corpus builds (`--until golden-health`), and read the manifests.
4. Score the new index by hand with the published backend image (`scripts/05_run_rag_eval.py` and `scripts/06_run_agent_eval.py` against a backend pointed at the new collection) and check the floors: faithfulness 0.80, coverage 0.90 and Agent 0.80 (the scripts print their own 0.90 gate; the refresh floor is 0.80).
5. Decide with the founder how the first new-settings version is published, and deploy the backend and install the version in one change window (the spec says the runbook "deploys the backend and publishes the new index together").

**Open gaps (not solved by the code today).**
- There is no supported command for step 5. `--bootstrap-baseline` does not help: it applies only when no version is published, and a published baseline is never waived. A founder decision and a small change (Part 4 or 5) are needed before the first query-compatibility change.
- `backend_image` is recorded but a change of it alone does not trigger a rescore.
- A first version is published with `--bootstrap` (Part 4), never with `--bootstrap-baseline` (refused with `--publish`).

## Monthly checklist (founder)

1. **Read the notice issue.** A published run opens "Corpus refresh: `<tag>` published" (label `corpus-refresh`). Check the scores, the stale question ids, the probe results, the per-source counts, the category re-baseline line (first run or migration only), the cost and any warning codes. A failed run opens or updates one "Corpus refresh failed" issue with the stage and reason codes. A quiet month shows `no-change` only in the run summary, with no issue.
2. **Check scores against the gate.** Faithfulness at least 0.80, answer coverage at least 0.90, Agent success at least 0.80. A score close to a floor is a warning even when it passed. The faithfulness floor was lowered from 0.90 on 7 Dec 2026 (founder: "Floor 0.80, issue for noise (Recommended)"): May's corpus under the same judge scored 0.906, 0.900 and 0.853, so 0.90 sat inside the judge's noise (issue #109). A drop of up to 0.10 now passes the floor, so the side-by-side dip check carries that. The manual evaluation scripts (05 and 06) keep their own 0.90 gate.
3. **Stale-question issues.** Each stale golden question has its own issue titled "Golden question `<id>` is stale", with a reason. Decide: fix the question in a reviewed golden-set pull request, or accept the exclusion. Nothing closes these issues automatically yet (follow-up).
4. **Check the server picked it up.** `/health` is internal (only the frontend is public), so read it on the server; the updater's status is also public at `/app/static/corpus/status.json`. `GET /health` shows `corpus.tag` (null if the updater's status file is missing), `corpus.points` and `corpus.checked_at`. The updater installs a published version within a day, if its checks pass; the "Corpus status" workflow opens an issue if it does not.
5. **Rollback if something looks wrong.** A bad published version: run the "Corpus rollback" workflow with its tag (Actions page). By hand: `uv run --frozen python -m corpus.refresh --rollback <tag>` with the R2 write keys set. It marks the version `rolled-back`; the server falls back to the previous `published` one on its next check, or at once if you run the updater by hand. Retention keeps the 3 newest `published` versions and the bootstrap, drops `rolled-back` versions after 90 days, unlisted folders after 7 days and failed-run manifests after 30 days.
6. **Check cost against the caps.** The limits are 1,700 model calls (1,000 until 8 Dec 2026, #109), 4,500,000 Voyage tokens and 3.00 USD of model calls (5.00 until 26 Dec 2026, then 16.00 until 29 Dec 2026; "What a refresh costs", below). Basis: the measured cold run made 483 categoriser calls (453 + 30 re-asks); a scoring takes about 266 with 3 asks per question (122 with one), so the worst case is 483 + 4 x 266 = 1,547; one index pass is 1,926,351 Voyage tokens, and a retry counts the earlier pass, so two passes are about 3.85M. Part 3 sets the workflow timeout to **240 minutes** (changed 9 Dec 2026, #118; it was 120 before 3 asks per question). One ask at a time, a scoring took 57 to 64 minutes (8 Dec), so the worst case of 4 scorings was about 245 to 275 against GitHub's 360-minute limit; the RAG part now scores 4 asks at once (`rag_workers`; founder, 9 Dec 2026: "(c) Parallel judge calls" because "Faster scoring generally", then "B: several asks at once (Recommended)") and took 12.6 minutes (50.3 before), so the worst case is about 90 to 118 minutes and the timeout is 2× that. Per run: model calls, their dollars and Voyage tokens are in the notice and `report.json`. Compare them with the limits in `corpus/config.py`. A run that nears a limit is a reason to raise it on purpose (a recorded decision), not to ignore it. Also watch the Voyage, OpenAI and Anthropic bills. The dollars in the notice are measured averages from a small sample times the number of calls, so the real bill can be higher or lower; the companies' usage pages have the real cost.
7. **Check that the schedules are still on** (`corpus-refresh.yml` and `corpus-status.yml`; `uptime.yml` and `answer-check.yml` too). GitHub turns off scheduled workflows in a public repository after 60 days with no repository activity.

## Measured run (Task 2.6 Step 5)

Run on 7 Dec 2026 on the founder's Mac: `python -m corpus.refresh --force --bootstrap-baseline --until decide`,
local Qdrant v1.18.3 (1 GiB memory limit, with an API key), images `sha-24dd23e`, `OPIK_API_KEY` empty. It took five
attempts; each stop found a real gap, now fixed:

| Attempt | Stopped at | Cause | Fix |
|---|---|---|---|
| 1 | build, `budget` | 400 calls too few for a cold categoriser | answers saved in `cache/categories.jsonl`; limit set from this run |
| 2–3 | build, `invalid-build` | `general` 6.5%, then 4.8% after a re-ask (cap 2%) | re-ask on `general`; cap 6% (founder) |
| 4 | evaluate, `evaluation-contaminated` | local Qdrant had no key, so the backend returned 503 | `qdrant-key-missing` stops index and evaluate early |
| 5 | index, `budget` | a retry counts the earlier pass's tokens | token limit allows one retry |
| 5 (again) | decide, `gate` (`floor-faithfulness`) | faithfulness 0.869 against 0.90 | floor 0.80 (founder), #109 |

**What a refresh costs (since 28 Dec 2026: `gpt-6-luna` and `claude-haiku-5-5`).** Measured from billed tokens, thinking
included and nothing cached. Both cost $0.10 input and $0.50 output per million tokens; OpenAI adds a quarter to input it
writes to its cache, and Claude charges five times as much for a prompt above 100,000 tokens
([OpenAI prices](https://developers.openai.com/api/docs/pricing), [Claude prices](https://platform.claude.com/docs/en/about-claude/pricing)).

| Item | Measured | Charged |
|---|---|---|
| One answer (2 calls, `gpt-6-luna`) | $0.0013 (36 answers) | $0.0013 |
| One judge request (`claude-haiku-5-5`) | $0.0008 (288 requests), $0.00095 (48) | $0.001 |
| One Agent task (`gpt-6-luna`) | $0.0023 (10 tasks, 3.2 calls each) | $0.0035 (5 calls) |
| One categoriser call (`gpt-6-luna`) | $0.00018 (494 calls) | $0.0002 |
| golden-health, per 1,000 characters | $0.00004; $0.00008 for the longest page | $0.0001 |
| **Normal refresh (2 scorings)** | | **about $0.50** |
| **Planned worst case** (4 scorings, 150 judge retries, 5-call Agent tasks) | | **$1.25** |

The limit is **$3** (`max_spend_usd`; founder, 29 Dec 2026: "$3 per refresh (Recommended)", over $5 and keeping $16). The
refresh shares the live site's OpenAI key, which has no monthly limit (founder, 28 Dec), so a bad run spends the live site's
credit, up to about $3. It was $16 at Gemini's prices. `tests/corpus/test_manifest.py` fails if the planned worst case stops
fitting. That case leaves out answers or Agent tasks asked twice, and golden-health or categoriser retries. When a price or a
model changes, measure again and change the constants (`USD_PER_ANSWER`, `USD_PER_JUDGE_CALL`, `USD_PER_AGENT_TASK`,
`USD_PER_CATEGORISER_CALL`, `USD_PER_CHAR`, and `_estimate_cost` in `app/main.py`).

**A new categoriser** (28 Dec 2026): `gpt-6-luna` filed December's 454 model-filed documents again. 365 got the same category.
`general` would be 6.1% of the corpus (4.0% in December, cap 6%), and `core_concepts` would shrink from 39 to 19. Unchanged
documents keep their old category, so a normal month moves only new and changed ones. A run that files everything again could
stop at the 6% cap or the category-shift check. `claude-haiku-5-5` agreed on 344 and filed 4.6% as `general`.

**The same with Gemini (until 28 Dec 2026; measured 26 Dec).** Google's billed tokens for real calls on this code and the
December index, the model's thinking included: 4 golden questions, 3 Agent tasks, 12 categoriser calls and 2 golden-health
checks ($0.23 in all). A small sample. `gemini-3.8-flash` doubles on 1 Jan 2027
([prices](https://aistudio.google.com/docs/pricing)); the code charged the 2027 price.

| Item | Charged before | Measured, 2026 price | Measured, 2027 price | Charged now |
|---|---|---|---|---|
| One answer (2 calls) | $0.0066 | $0.011 | $0.022 | $0.022 |
| One judge request | $0.003 | $0.006 | $0.012 | $0.012 |
| One Agent task | $0.02 | $0.020 | $0.039 (3 calls) | $0.066 (5 calls) |
| One categoriser call | $0 | $0.0004 | $0.0004 | $0.0004 |
| golden-health, per 1,000 characters | $0.0005 | $0.00027 | $0.00053 | $0.00055 |
| **Normal refresh (2 scorings)** | $2.05 | about $3.30 | **about $6.40** | about $7 |
| **Planned worst case** (4 scorings, 150 judge retries, 5-call Agent tasks) | about $4.40 | about $7.70 | about $15.30 | $15.26 |

**Measured (cold run):**

| What | Figure |
|---|---|
| Wall time | about 32 min: check-changes, fetch, validate and build 9.5 min; index 64–79 s; golden-health 2 s; evaluate 21.3 min |
| Sources | 153 docs pages, 69 template files, 200 issues, 100 discussions (523 documents, 3,127 chunks, snapshot 80 MB) |
| Gemini | 483 categoriser calls (453 first asks, 30 re-asks; 70 documents placed by rules) and 122 per scoring (12 questions, 10 agent tasks); $0.42 (estimated, not measured) per scoring |
| Voyage | 1,926,351 tokens per index pass |
| GitHub | about 486 calls to fetch, 150–200 for the change check |
| Peak memory | index process 1.1 GB, build 405 MB; Qdrant 751 MiB of its 1 GiB limit |
| Categories | `general` 25 of 523 (4.8%): 12 docs project pages (newsletter, release notes, contributing and similar), 6 issues, 5 discussions, 2 template skill files |

**Limits set from it** (founder, 7 Dec 2026: "Worst case + one retry (Recommended)"): `max_model_calls` 1,000
(worst case 483 + 4 × 122 = 971), `max_embed_tokens` 4,500,000 (two index passes = 3.85M), `max_spend_usd` 5.00 (16.00 from 26 Dec 2026, 3.00 since 29 Dec 2026),
workflow timeout 120 minutes for Part 3 (240 since 9 Dec 2026, #118: see "Scoring several asks at once" below).

**Changed 8 Dec 2026 (#109):** with 3 asks per question a scoring is about 3 × 72 RAG calls + 50 Agent calls = 266,
so the worst case is 483 + 4 × 266 = 1,547 and `max_model_calls` is now **1,700** (about 150 calls for judge retries
and golden-health's judge). `max_spend_usd` stayed 5.00 then (the estimates were too low: "What a refresh costs", above). Per-ask scores stay in memory (`RagResult.per_ask`); the report records each question's mean only. The
8 Dec "headroom note" (about 29 calls) no longer applies. Re-measured on 24 Dec 2026: see "First published refresh" below.

**Scores.** New corpus: faithfulness 0.869, coverage 0.942, Agent 9 of 10 (`form_data` failed, as on 5 Dec). May's
corpus scored the same night with the same backend image and judge (`gemini-3.8-flash`): faithfulness 0.853, coverage
0.932. So the new corpus is not worse. May under the same judge has scored 0.906 (24 Nov), 0.900 (5 Dec) and 0.853
(7 Dec): the judge varies by about 0.05 between runs, and one question by up to 0.22. The founder lowered the
faithfulness floor to 0.80 and opened #109 to make the scores steadier before Part 3.

### First published refresh (24 Dec 2026, on GitHub)

[Run 51657876899](https://github.com/olaheavy-dev/fastpilot/actions/runs/51657876899) published `corpus-2026-12-24`
(notice #146). It was the third try: the first two stopped before publishing (#142).

| What | Figure | Limit |
|---|---|---|
| Wall time | 47 min for the whole job; "Build and evaluate" 46 min | 240 min |
| Gemini | 1,027 calls, $2.05 (the job's own estimate; about $3.30 at the prices measured on 26 Dec) | 1,700 calls, $5.00 then |
| Voyage | 1,915,251 tokens | 4,500,000 |
| Corpus | 524 documents (154 docs pages, 70 template files, 200 issues, 100 discussions), 3,121 chunks | |
| Scores, new / May | faithfulness 0.904 / 0.881, coverage 0.944 / 0.935, Agent 0.900 / 0.900 | floors 0.80, 0.90, 0.80 |

It scored both corpora, because the chunker and the golden set had changed since version 1. The faithfulness
difference is within the measured noise; coverage rose by 0.009, a little more than the 0.003 range of 8 Dec. This is
one run, so read it as "no worse", not "better". The $2.05 was the job's own estimate, too low: see "What a refresh costs".
Free disk space was not recorded.

### Rehearsal without Gemini (28 Dec 2026, on the founder's Mac)

`--force --until decide` from the branch `feat/drop-gemini` (commit `e412593`), against the published `corpus-2026-12-24`.
It passed and published nothing. `gpt-6-luna` answered and filed documents; `claude-haiku-5-5` judged.

| What | Figure | Limit |
|---|---|---|
| Wall time | 23.8 min; scoring 16 min | 240 min on GitHub |
| Model calls | 573, $0.46 (the job's own estimate) | 1,700 calls, $16.00 then ($3.00 since 29 Dec) |
| Voyage | 1,951,870 tokens | 4,500,000 |
| Corpus | 525 documents, 3,169 chunks; 23 (4.4%) filed as `general` | `general` 6% |
| Scores, new / December's corpus | faithfulness 0.946 / 0.923, coverage 0.944 / 0.944, Agent 0.900 / 0.900 | floors 0.80, 0.90, 0.80 |

Both corpora were scored, because the judge and the answering model had changed. Read it as "no worse", not "better": it is
one run, and the scores cannot be compared with those Gemini gave. The one failed Agent task is `form_data`, as on 5 and
7 Dec. **Not tested by it:** golden-health asked the model nothing, because every passage still stood word for word (#182).

### Score noise measured (8 Dec 2026, #109)

The production backend image `sha-ae644cc` ran locally against the 4,241-point snapshot, with the v3 judge on
`gemini-3.8-flash`. It answered the 12 golden questions 5 times, scored one set of answers 5 times, and scored the
other sets once (about 120 answer calls and 460 judge calls).

| | Faithfulness | Spread (standard deviation) |
|---|---|---|
| Same answers, judged 5 times (judge noise only) | 0.874 – 0.927 | 0.022 |
| Fresh answers each time (answer and judge noise) | 0.859 – 0.927 | 0.033 |

The judge causes 49% of the noise and the changing answers 51%. Coverage was steady (0.932 – 0.935). The judge
sends about 4 requests per question. The fix (founder, 8 Dec 2026: "Ask 3 + widen the margin", "C: average, 0.03
(Recommended)", then "Rescore on a dip (Recommended)" after the review): each question is asked 3 times and its
score is the mean of the asks; a dip against last month's recorded scores first rescores the live corpus the same
day; and the gate compares the average of the two side-by-side runs. Estimated from the measurement: a real 0.05 drop is now caught about 87% of
the time (about 46% before), and an unchanged corpus is blocked about 1 refresh in 20. Judging each answer 3 times
was rejected: it removes only the judge's half of the noise for the same number of calls. Design:
`docs/superpowers/specs/2026-12-08-steady-judge-scores-design.md`.

### Scoring several asks at once (9 Dec 2026, #118)

The 3 asks per question made one scoring take 57 to 64 minutes, so a refresh with a dip and a rerun (4 scorings)
could take about 245 to 275 minutes, close to GitHub's 360-minute job limit. Since 9 Dec the RAG part scores
`rag_workers` = 4 asks at the same time (founder, 9 Dec 2026: "(c) Parallel judge calls" because "Faster scoring generally", then "B: several asks at once (Recommended)"). Each ask still makes exactly the calls it made alone, results keep
question and ask order, and the spend counter (`corpus.budget.Budget`) is locked. The first error stops the run:
queued asks never start, the asks already running finish, and that error is raised. Measured locally (images
`sha-97cc022`, May's 4,241-point snapshot, the `fastpilot-refresh` key): the RAG part took **12.6 minutes** (50.3
one at a time), 216 model calls, no 429 retries, faithfulness 0.893 and coverage 0.933 (0.883 and 0.934 one at a
time, inside the 0.03 noise). The workflow timeout is 240 minutes (2 × the worst case of about 118). The Agent part
still runs one task at a time. Design: `docs/superpowers/specs/2026-12-09-parallel-rag-scoring-design.md`.

## Related
- [[component-architecture]] — the `corpus/` and `evaluations/` modules.
- [[endpoint-summary]] — `/health` and `/query` fields the refresh reads.
- [[testing-strategy]] — the hermetic tests for every gate and refusal.
- Design essays: `docs/superpowers/specs/2026-11-23-corpus-refresh-design.md`, `docs/evaluation-strategy.md`.
