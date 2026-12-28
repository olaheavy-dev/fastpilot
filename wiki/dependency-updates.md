# Dependency updates

How FastPilot's packages stay current and safe. The config is `.github/dependabot.yml`. Pull requests merge under the founder's house rules for agents ("Shipping work": checks, review, and the small-dependency-update rule). Those rules are kept outside this repository; this page describes the steps but does not restate or change them.

## Two kinds of Dependabot work

| Kind | What it does | Turned on |
|---|---|---|
| **Alerts** | Reports a known vulnerability in any package in `uv.lock`, including indirect ones. Shown under the repository's Security tab. | 25 Nov 2026 (before then they were off) |
| **Version updates** | Opens pull requests each Monday at 06:00 (London time) for newer versions of the **direct** `uv` dependencies (the packages named in `pyproject.toml`), GitHub Actions, the pinned Qdrant and Redis images in `deploy/docker-compose.prod.yml`, and the `python:3.12-slim` base image of the backend, frontend and runner images (pinned by digest since 26 Nov 2026, #72). Adding or changing the config also starts a check straight away. | 25 Nov 2026 |
| **Security updates** | Opens a pull request for an alert, including in indirect packages. Each needs the constraints step below. | 25 Nov 2026 (founder: "Yes, turn them on (Recommended)") |

The first alert scan found 138 open alerts, all in **indirect** packages; PR #47 cleared all of them (see [[log]], 25 Nov 2026). Weekly version updates do not cover indirect packages. Security updates now open a pull request for such an alert; if one cannot (for example when a parent package caps the version), fix it by hand with `uv lock --upgrade-package <name>`, then follow the steps below.

**An alert that only an old Python version gets.** `uv.lock` can hold two versions of one package, each with an *environment marker* (a condition such as `python_full_version < '3.11.5'`) that says which Python gets which. If only the old version has the flaw, the alert stays open, but Dependabot's security job fails: it checks the newer version, finds it safe and gives up. Fix it by raising `requires-python` in `pyproject.toml` past the old range, then `uv lock` and the constraints step. This happened with `soupsieve` on 6 Dec 2026 (alerts #139–#141; the floor moved from 3.11 to 3.11.5).

**An alert with no fixed release.** Dependabot cannot open a pull request, so look at the package that brings the flawed one in (`uv tree --frozen --invert --package <name>`): a newer version of it may have dropped the flawed package. This happened with `orjson` on 23 Dec 2026 (alerts #142–#144): `langsmith` 0.16.12 uses `meteorjson` instead. Two things to check after such an upgrade:

- **New packages and their age.** `uv lock` takes the newest version of every package it adds, so the 7-day cooldown does not apply to them. Read the lock's diff and hold back a release that is too new, for example `uv lock --upgrade-package httpx2==2.18.1`.
- **Code that wakes up.** A package that was missing before can switch on an optional import. `truststore` did this: see `tests/test_ssl_unpatched.py`. Starlette's `TestClient` also uses `httpx2` when it is installed, so tests now use it in development and CI, while the runner image still uses `httpx`.
- **Advisories on the project's own GitHub page.** OSV and Dependabot can miss them: `gh api repos/<owner>/<repo>/security-advisories`.

If no upgrade helps and the flawed code is never used, the founder can choose to dismiss the alert with the evidence in its comment. This happened with Pillow's `ImageMath` on 25 Dec 2026 (alert #145, `docs/production-decisions.md`). Search every locked package, not only our code, and take the fixed release when it comes out.

`meteorjson` is a temporary fork, maintained until 31 May 2027. Before then, check what `langsmith` uses. Its only release, 3.13.0, has three medium advisories with no fixed release (GHSA-qrww-563p-hxwh, GHSA-42ff-wvjr-wm4m and GHSA-qqhf-38q8-r27p). The backend does not load it when it starts. Take the next release once it is 7 days old.

## What the config does

- **7-day cooldown:** a new release is proposed only 7 days after it comes out. This gives the maintainers time to withdraw a bad release.
- **Patch releases are grouped** into one pull request. Minor and major updates stay one pull request each, because for a package whose version starts with `0.`, a minor bump counts as major.
- **`qdrant-client` stays below 1.19 and the `qdrant/qdrant` image gets patch releases only (v1.18.x)**, so the client matches the production server. Move the client and the server together, in one planned change. Image updates in `deploy/docker-compose.prod.yml` keep their `@sha256` digest pin; a pull request always changes the digest, and changes the tag only for a new patch release (Redis `8.4` refreshes keep the tag).
- **`anthropic` stays below 2** (a bound in `pyproject.toml`; Dependabot changes only the lock, so it cannot pass it). `anthropic-haystack` 5.17.0 fails on every request with 2.x ("Cannot instantiate typing.Union", 28 Dec 2026). Lift the bound with the Haystack 3 migration, which brings `anthropic-haystack` 6 or later. `tests/test_llm.py` sends a real request as far as the network, so it catches this.
- **Haystack major versions are never proposed** (`*haystack*`, major updates ignored). Haystack 3 is a planned migration; a major Haystack change broke every Chat answer on 23 Nov 2026.
- **`lockfile-only`:** Dependabot changes only `uv.lock`, never `pyproject.toml` (every bound there is an open `>=`). Check the first pull request's diff to confirm.
- At most 5 open pull requests per ecosystem.

## Bringing a branch up to date

The repository's ruleset lets a pull request merge only when its branch is up to date with `main`. For a GitHub Actions, base-image or `docker-compose` pull request, use an **update merge**: `gh pr update-branch <number>` without `--rebase`. It adds one merge commit and rewrites nothing; the squash merge still leaves one commit on `main`. A rebase rewrites the branch, which is a force-push. Founder's choice, 28 Nov 2026: "Update merge (Recommended)". The update makes a new head commit, so ask `@codex review` again before merging (agent-workflows#66 asks whether an unchanged diff needs this). After an update merge, Dependabot no longer rebases that branch: resolve later conflicts with another update merge. `uv` pull requests are different: follow step 6 below.

## Handling a `uv` pull request

Dependabot changes only `uv.lock`. The images install from `app/constraints.txt` and `frontend/constraints.txt`, and CI checks that they match the lock. So **every `uv` pull request fails CI at first.** That is expected, not a broken update.

Work on **one pull request at a time**, the one you are about to merge:

1. `gh pr checkout <number>`.
2. Run `scripts/export_constraints.sh` with the uv version CI pins (`uv==0.13.7` in `.github/workflows/ci.yml`; check with `uv --version`). Another uv version can format the export differently, and the check would still fail.
3. `git add app/constraints.txt frontend/constraints.txt`, commit, and push to the same branch. Never force-push.
4. Run the check command (see [[testing-strategy]]). If the update touches `fastembed`, `voyageai`, `haystack-ai` or its integrations, also do the checks below.
5. Merge by the house rules (small dependency updates merge on green checks; a major bump, or a minor bump of a direct dependency whose version starts with `0.`, needs the full review).
6. Then let Dependabot rebase the next pull request **before** you touch it. Every uv pull request changes `uv.lock` and both constraints files, so merging one puts the others in conflict. Once someone else has pushed to a Dependabot branch, Dependabot stops rebasing it, and `@dependabot recreate` would drop the constraints commit.

On the first uv pull request, also check the `uv.lock` diff for header or format changes: Dependabot's own uv version may differ from CI's.

## Handling a base-image pull request

The backend, frontend and runner Dockerfiles start from `python:3.12-slim` pinned by digest (`@sha256:…`), all three the same (`tests/test_base_images.py` checks this). Dependabot moves all three pins in **one** grouped pull request (`group-by: dependency-name`), usually a newer Debian or Python 3.12.x build with security patches. It should never propose Python 3.13, and the 7-day cooldown may not delay digest-only refreshes: GitHub's docs don't say either way, so check the first real pull request (Insights → Dependency graph → Dependabot shows the run logs). CI builds all three images on the pull request. Merge on green checks like a small update; production changes at the next deploy, which then runs the public checks.

Founder's choice, 26 Nov 2026: "Pin all three + Dependabot (Recommended)": repeatable builds, with patches arriving as reviewable pull requests instead of silently on any build.

## Handling a `docker-compose` pull request

These update the pinned Qdrant and Redis images in `deploy/docker-compose.prod.yml`. Only patch releases arrive: Qdrant `v1.18.x`, and Redis digest refreshes of `8.4`. **CI never starts these images**, so a green check proves nothing about them.

**Rule (founder, 25 Nov 2026: "No, review first (Recommended)"):** image pull requests never merge on green checks alone, even though they are small updates. They merge only after steps 1 and 2 below pass and the result is written in the pull request.

1. Check the `@sha256` digest changed, and that it belongs to the tag shown. A Qdrant patch release changes the tag (`v1.18.0` → `v1.18.1`) and the digest; a Redis refresh keeps the tag `8.4` and changes only the digest. Both are expected.
2. **Redis:** start the new image by itself on the test port and point the integration tests at it. The local Compose stack keeps Redis on an internal network with no published port, so the tests would not reach it there. Run `docker run --rm -d --name redis-candidate -p 6380:6379 <image>@<digest>`, then `REDIS_TEST_URL=redis://localhost:6380 uv run --frozen pytest -m integration tests/test_integration.py`, then `docker stop redis-candidate`. These tests cover the semantic cache's search index (RediSearch, built into Redis 8). **Qdrant:** start the new image with the local stack (`deploy/docker-compose.local.yml`) and restore the production snapshot into it, then run a search.
3. Deploy with the infra helper at a quiet time. A Redis image change restarts Redis with no persistence: rate-limit counters, chat memory and the answer cache start empty (accepted by decision; they rebuild).
4. After deploy, check that `/health` shows the cache available and the index's point count unchanged.

### Extra checks for search packages

These packages change how documents are found. A version change can quietly make search worse without breaking any test.

- **`fastembed`** builds the BM25 sparse vectors. Compare its output on the old and new versions with the same texts: the sparse vectors must be identical, or the production index needs rebuilding. On 25 Nov 2026, 0.8.0 → 0.9.1 was checked this way: 111 chunks and 8 queries, all identical.
- **`voyageai` and `voyage-embedders-haystack`:** run a live smoke test (`embed` at 2,048 dimensions, `rerank`, and Haystack's `VoyageTextEmbedder` against a direct call).
- **`haystack-ai` and its integrations:** these are a planned migration, not a weekly update. Haystack 3 is a major release.

## Updating `streamlit-monaco` or Monaco

The frontend image serves Monaco itself (#65). `streamlit-monaco` 0.1.3 is built for `monaco-editor` 0.36.1, and its bundle names that version's jsDelivr address, which `frontend/monaco_patch.py` rewrites at build time.

- Change `MONACO_VERSION` and `MONACO_SHA256` in `frontend/Dockerfile` together, and only together with `streamlit-monaco` (see #69).
- If a new `streamlit-monaco` moves or changes the address, the image build fails with `monaco_patch: … not found`. Update `CDN_VS` in `monaco_patch.py`, then check Playground in a browser: the Monaco editor appears with syntax colours and you can type in it, and in DevTools every `monaco/vs/` request returns 200 from our own site. A failed load shows an empty or "Loading…" box, not the plain text box. If the Monaco files are missing from the image, the build fails with `monaco_patch: Monaco files missing`.

## Deploying

Merging builds new images (`publish-ghcr.yml`) but deploys nothing: production runs a fixed image tag set at deploy time. Deploy by following the infra runbook. After an update that touches `fastembed`, check that the first backend boot loads `Qdrant/bm25`. Since 0.9, fastembed downloads it only from Hugging Face.
