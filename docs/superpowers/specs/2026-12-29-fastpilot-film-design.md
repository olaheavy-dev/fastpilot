# FastPilot film: a 3D animated story (design)

**Date:** 29 Dec 2026. **Size:** a project. **Issues:** personal-website#161 (stage 2), #135. **Storyboard:** [eight scenes, drawn](https://claude.ai/artifact/4spAHm78pwyj1WX4hgS4m2) (private to the founder).

**As built (29 Dec):** 58 seconds, not 70. The scenes are in personal-website's `tools/explainers/src/film/`, not `src/flight/`. The music is "Easy Lemon". How to make it again: [`docs/demo-video.md`](../../demo-video.md). The README shows it in a player since 30 Dec, before the website's page.

## Why

The website's FastPilot page needs a video. The one planned was a 23 second cut of the 28 Nov demo, which is now out of date: it names Gemini and an old chunk count. The founder sent two animated 3D films and asked, "Can we do videos of this quality". A 10 second test showed that we can, and the founder accepted its look and its character, the pilot.

The film tells one idea: **knowledge about FastAPI is scattered, and FastPilot joins it into one answer you can check, run and change.**

## Goals

- A film of about 70 seconds for the website's FastPilot page and this repository's README, understood with the sound off.
- Every claim is true of the live site, and every source and result shown is real.
- It stays true when a model changes: no AI model is named or shown.

## Non-goals

- It does not replace the 2 min 16 s narrated demo, which shows the real app at length.
- No tall (9:16) version now. Keep the action near the centre so that one is possible later.
- No 3D code on the website. Visitors get a video file.
- Building the FastPilot page itself (personal-website#161 stage 1) is separate work.

## Anti-goals

- A story that says something is hard when it is not. (JWT login was dropped as the example for this reason.)
- A film that looks good but shows a feature working in a way it does not.

## The founder's decisions

| Decision | Answer |
|---|---|
| Approach | "10-second 3D test (Recommended)", then "Plan the full film (Recommended)" |
| Shape | "Wide first (Recommended)" (16:9) |
| Opening | No failing test: "it should something tied to looking into a documentation" |
| Premise | "knowledge is scattered in different places", following `video-transcript.md` |
| Example question | JWT login questioned ("Is adding jwt token authentication truly scattered ?"), then the large file upload story: "Approve the story (Recommended)" |
| Voice | "Same AI voice as the demo" (Chatterbox, built-in voice) |
| Sound | "Effects and music" |
| AI label | "it is my website no need to put any label of Ai generated". For this film only, it replaces the 28 Nov choice "Show only at start and end"; the older demo keeps its label |
| Packages | `three`, `@react-three/fiber`, `@remotion/three` (all MIT), in personal-website's `tools/explainers` only |

## The approved story

Times are a plan. The recorded voice sets the real ones.

| # | Time | Voice line | On screen |
|---|---|---|---|
| 1 | 0 to 7 s | Your app needs to accept large file uploads. Simple question. Scattered answer. | The pilot asks; browser tabs pile up around it |
| 2 | 7 to 18 s | One docs page shows how to receive the file. Another shows how to limit its size. And saving it piece by piece? That's in a GitHub discussion. | Three far-apart islands; the pilot collects a torn piece from each |
| 3 | 18 to 28 s | FastPilot puts the docs, example code and GitHub threads into one library, and searches it two ways: by meaning and by keyword. | The islands slide together; two beams sweep the library |
| 4 | 28 to 38 s | Ask once, and one answer brings the pieces together. The sources sit underneath, so you can check it. | Three pieces click into one page, marked [1], [2] and [5] |
| 5 | 38 to 48 s | Agent mode writes an example and runs it. If something breaks, it reads the error and tries again. | Plan, retrieve, write, run, fix; `exit 1`, then `exit 0` |
| 6 | 48 to 56 s | That code runs sealed in: no network, no keys, and a clean-up after every run. | A glass box; signals bounce off it; it is swept clean |
| 7 | 56 to 63 s | One click sends it to the Playground. Change it, run it, and see what happens. | The real Playground, recorded, on a 3D screen |
| 8 | 63 to 69 s | FastPilot. Learn FastAPI, fast. | The tabs stack into one library beside the name and address |

## Evidence for each claim

Checked on 29 Dec 2026.

| Claim | Evidence |
|---|---|
| The answer is in three places | [Request Files](https://fastapi.tiangolo.com/tutorial/request-files/) covers `UploadFile`; [Request Body Limits](https://fastapi.tiangolo.com/advanced/request-body-limits/) covers `max_body_size`; the accepted answer in [discussion 8209](https://github.com/fastapi/fastapi/discussions/8209), by FastAPI's author, covers `shutil.copyfileobj` |
| Saving in pieces is not in the docs | FastAPI's source at 86ea601: no English docs page or example has `copyfileobj`, `aiofiles`, a sized `read()` or `request.stream()` (release notes aside) |
| One answer joins them | The live site, asked "How do I handle large file uploads in FastAPI without running out of memory?": ten passages (two docs, eight GitHub); the answer cites [1], [2] and [5] for the three parts. Saved in `tools/demo/film/live-answer.md`. Asked again the same day with the cache off: new wording, same three parts, same numbers |
| Two ways to search | Dense vectors (meaning) and BM25 (keyword), `app/services/rag_pipeline.py`. Say "keyword", never "exact words": BM25 also matches word stems |
| Agent steps | Plan, retrieve, write, run, fix (at most two fixes), `app/augmentations/agent_orchestrator.py`. Success is `exit 0`. There is no pytest and no "1 passed" |
| The example runs | `tools/demo/film/upload_example.py`, the Agent's own code from the live site: an upload at the 64 byte limit returns 200, one byte more returns 413, `exit 0`. In the Playground, a limit of 10 bytes gives the same with 10 |
| The error is real | The Agent's first try worked, so one line (`nonlocal received_bytes`) was removed and the copy run: `UnboundLocalError`, `exit 1` |
| Sealed in | `network_mode: none`, read-only, no keys (`deploy/docker-compose.prod.yml`); processes killed and files removed after each run (`runner/`) |

**Limits the film must respect**

- The library holds example code (the project template), but this answer does not use it. Do not show it as one of the three pieces.
- The Agent example reads the raw request stream, not `UploadFile`, because the sandbox has no `python-multipart`. Do not label it as the answer's code.
- Scene 5 is drawn, not recorded, but its code and results come from real runs (see "Capture order").
- The live answer's save example uses the visitor's own file name in the path, which is unsafe in a real app. Show only the `shutil.copyfileobj` line.

## Capture order

The builder check asked how scenes 5 to 7 stay true. Claude's calls, for the founder to check:

1. **Ask the live site again before the voice is recorded.** The saved, dated answer is enough evidence. The corpus refresh on 2 Jan may change the sources, so check once more before the final render. If the three parts no longer come from two docs pages and GitHub, stop and bring the script back to the founder: scene 2's line depends on it too.
2. **Record one real Agent run** on the live site, asking for an example that stops an upload over a limit. Its code appears in scenes 5, 6 and 7, so "that code" and "sends it" are true.
3. **The error in scene 5 is a real one.** If the Agent's first try fails, use that. If not, break one line of its code, run it, and show the error it really gives. The voice says "if something breaks", so no label is needed.
4. **Scene 7 is one recording:** Send to Playground, change the limit, press Run, and see the new result.

## Approaches

| | What it means | Trade-off |
|---|---|---|
| **A. 3D story in Remotion (picked)** | Scenes in code with Three.js, in the video tool the website already has | Most work, but free, repeatable, and any scene can be changed later |
| B. Re-make the 23 s cut from new footage | Record the live site again with the present tools | Quickest, but plain screen footage, not the quality asked for |
| C. Blender or a paid animation service | Hand-animated 3D | Best possible motion, but a new tool to learn or a monthly cost, and hard to update when the app changes |

## Where things live

```text
fastpilot                                     personal-website (tools/explainers/, never shipped)
  tools/demo/film.md     the approved lines     src/flight/      pilot, scenes, timing
  tools/demo/narrate.py  --script film.md  -->  public/film/     voice, music (git-ignore it first)
  tools/demo/...         Playground take   -->  out/             the rendered film (git-ignored)
```

- `narrate.py` already takes `--script` and `--out`. Render into a new folder so the demo's audio is not overwritten.
- `public/film/` is not git-ignored in personal-website today. Add the rule before copying any audio there.
- The recorder (`tools/demo/walkthrough.py`) accepts only the old demo's scenes and its old Agent task. The film needs its own small recorder for the Agent run and the Playground take.
- `film.md` headings need `(footage)` or `(explainer)`, or `narrate.py` refuses them.
- The finished film goes on the website as MP4 and WebM with a poster image, as planned for the old cut, served from the website itself. `out/` stays git-ignored; the FastPilot page's pull request adds the finished files.
- The test's code is a spike: unformatted, with 11 lint errors, and it opens with the dropped "Your test fails". Keep the pilot, the palette and the library; bring them up to the repository's standard.
- Animation comes only from the frame number (`useCurrentFrame()`), so every render is the same.

## Constraints

- **Voice first.** Record it, measure it, then set each scene's length from it.
- **Captions** appear word by word in the picture, looking as they do in the test, but in step with the voice (the test uses fixed 0.2 second steps). Provide a `.vtt` file too.
- **Music** must be free, with a licence that allows use on a public website and in this repository. The founder picks from a short list that states each licence. Effects are made in code.
- **Dashes:** personal-website allows no dashes between words in public text, captions included.
- **Reduced motion and data:** the website plays the film only when the visitor presses play.
- **File size:** the 10 second test is 10 MB at 1080p and 60 frames a second, so 70 seconds at that setting would be about 70 MB. That is too heavy. Target 15 MB or less, starting with 30 frames a second and stronger compression; judge the picture before settling.
- **Merging:** new packages make the personal-website pull request founder-merge. Open security alerts there block feature merges, and three are open.

## Checks before it is done

1. Every scene checked as frames, then the whole film watched with sound and again without.
2. Captions match the voice, and text stays on screen long enough to read.
3. The live site is asked the question again just before the final render (see "Capture order").
4. `make check` passes in personal-website, and a fresh reviewer who did not build it checks the film against the evidence table.
5. The founder approves the film before it goes on the website or in the README.

## Left to the builder

- Compositions: the storyboard is a guide; the table above is the approved content.
- Camera moves, transitions, and the exact motion in each scene.
- How the voice's word times are found for the captions.
- `three` stays untyped, with the small type file from the test: a partial declaration breaks React Three Fiber's types.
- How the README shows it (likely a still that links to the film).
