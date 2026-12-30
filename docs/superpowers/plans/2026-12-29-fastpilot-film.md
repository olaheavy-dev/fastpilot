# FastPilot Film Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A narrated 3D film of about 70 seconds that shows FastPilot joining scattered FastAPI knowledge into one answer.

**Architecture:** FastPilot makes the inputs: the voice with sentence times, one real Agent run, and one Playground recording. A `film.json` file hands them to personal-website's video tool. There, Remotion and Three.js draw eight scenes whose lengths come from the voice.

**Tech Stack:** Python 3.11, Chatterbox, Playwright; Remotion 4.0.547, React 19, Three.js 0.187.0, `@react-three/fiber` 9.8.2, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-29-fastpilot-film-design.md`

**Where:** Part A (tasks 1 to 3) is in fastpilot, branch `docs/fastpilot-film-design`. Part B (tasks 4 to 11) is in `../personal-website-3d-test`, branch `feat/fastpilot-3d-test`. Paths in Part B start at `tools/explainers/`. Use Node 24 there.

## Global Constraints

- Voice lines are the spec's story table, word for word.
- No AI model is named or shown. No AI label on this film.
- No dash between words in captions or any public text in personal-website.
- "Keyword", never "exact words". "Passages", never "pages", for search results. No pytest, no "1 passed".
- The project template is in the library but is never shown as a piece of this answer.
- Animation comes only from `useCurrentFrame()`. Never `useFrame()`, `Date` or `Math.random()`.
- No new package. `@types/three` is not approved: extend `src/flight/three.d.ts`.
- Audio, footage and renders are never committed.
- 1920x1080, 16:9. The main action stays in the middle 60% of the width.
- The finished MP4 is 15 MB or less.
- No attribution lines in commits. Never push to `main`, never force-push.

## Review Focus

1. The Agent's code has long lines: text on the 3D slab must be cut at the edge, not run off it. (Task 8)
2. The Agent's first try works, so there is no real error: the broken copy supplies one, or the build stops. (Task 2)
3. A voice line changes after it was recorded: the old audio must be refused, not used. (Task 4)
4. The live site's sources change after the refresh: the check must say which part is missing. (Task 2)
5. The Playground recording is shorter than its scene: hold its last frame, never show black. (Task 9)

---

## Part A: the inputs (fastpilot)

### Task 1: The script, and a time for every sentence

**Files:** Create `tools/demo/film.md`. Modify `tools/demo/narrate.py`. Test `tests/test_demo_tools.py`.

**Interfaces:**
- Produces: `sentence_times(lengths: list[float], texts: list[str], pause: float = PAUSE_SECONDS) -> list[dict[str, Any]]`. Each entry in `durations.json` gains `"sentences": [{"text", "from", "to"}]`.

- [ ] **Step 1: Write the failing tests**

```python
def test_sentence_times_leave_the_pause_between():
    got = sentence_times([2.0, 1.5], ["One.", "Two."], pause=0.45)
    assert got == [{"text": "One.", "from": 0.0, "to": 2.0}, {"text": "Two.", "from": 2.45, "to": 3.95}]

def test_film_script_has_eight_scenes_and_names_no_model():
    film = scenes(Path("tools/demo/film.md"))
    assert list(film) == ["01-question", "02-places", "03-library", "04-answer",
                          "05-agent", "06-sealed", "07-playground", "08-close"]
    words = " ".join(s.text for s in film.values()).lower()
    assert not re.search(r"gemini|claude|gpt|openai|exact words|1 passed", words)
```

- [ ] **Step 2:** Run `uv run pytest tests/test_demo_tools.py -q --no-cov`. Expected: import error for `sentence_times`.
- [ ] **Step 3:** Write `film.md`: one paragraph per sentence, because `narrate.py` pauses between paragraphs. `07-playground` is `(footage)`, the others `(explainer)`. Each claim keeps a `<!-- source: … -->` comment from the spec's evidence table.
- [ ] **Step 4:** Add `sentence_times`, and make `render` return `tuple[float, list[float]]` (total, paragraph lengths). `main` writes the `sentences` key. The old demo's readers ignore it.
- [ ] **Step 5:** Run the tests. Expected: all pass. Commit "Add the film's script and sentence times".

### Task 2: The film's recorder

**Files:** Create `tools/demo/film_take.py`. Test `tests/test_film_take.py`.

**Interfaces:**
- Consumes: `scenes`, `load_durations`, `Marker`, `context_options`, `grey_padded_times`, `_pick_mode`, `LAUNCH_ARGS`, `SIZE`, `LIVE_URL` from the demo tools.
- Produces: `missing_parts(answer: str) -> list[str]`; `real_error(first_try: Attempt | None, code: str, line: str, broken: str) -> Attempt`; `Attempt(code: str, exit_code: int, stderr: str)`; and `out/film/film.json`:

```json
{"version": 1, "recorded": "<ISO time>",
 "scenes": [{"name": "01-question", "audio": "01-question.wav", "seconds": 0.0, "text_sha": "", "sentences": []}],
 "agent": {"code": "", "failed": {"code": "", "exit_code": 1, "stderr": ""}, "stdout": "", "exit_code": 0},
 "take": {"video": "playground.webm", "sent": 0.0, "edited": 0.0, "ran": 0.0, "end": 0.0}}
```

- [ ] **Step 1: Write the failing tests**

```python
ANSWER = Path("tools/demo/film/live-answer.md").read_text()

def test_saved_answer_has_all_three_parts():
    assert missing_parts(ANSWER) == []

def test_a_lost_source_is_named():
    assert missing_parts(ANSWER.replace("Request Body Limits", "Middleware")) == ["Request Body Limits"]

def test_a_failed_first_try_is_used_as_it_is():
    first = Attempt("x", 1, "NameError")
    assert real_error(first, "good", "a", "b") is first

def test_a_good_first_try_gets_a_real_error_from_a_broken_copy():
    got = real_error(None, "limit = 1\nprint(limit)\n", "limit = 1", "limt = 1")
    assert got.exit_code == 1 and "NameError" in got.stderr

def test_breaking_a_line_that_is_not_there_stops():
    with pytest.raises(SystemExit, match="not in the code"):
        real_error(None, "a = 1", "b = 2", "c")
```

- [ ] **Step 2:** Run `uv run pytest tests/test_film_take.py -q --no-cov`. Expected: module not found.
- [ ] **Step 3:** Implement the functions. `missing_parts` looks for `Request Files`, `Request Body Limits`, `Discussion #8209`, `UploadFile`, `max_body_size` and `copyfileobj`, and returns the missing names in that order. `real_error` runs the broken copy through `SubprocessExecutor`.
- [ ] **Step 4:** Implement three commands: `check` (asks the live question, saves the text, exits 1 with the missing parts), `agent` and `playground` in one browser session (`record`), and `write` (joins everything into `film.json`). The Agent task is "Demo: an upload endpoint that counts the bytes as they arrive and returns 413 over a limit, with a test that calls it". In the Playground, change the limit in the editor, press Run, and wait for the exit line. Record headless.
- [ ] **Step 5:** Run the tests, then `ruff check .`. Expected: pass. Commit "Add the film's recorder".

### Task 3: Make the real inputs

**Files:** none committed, except a refreshed `tools/demo/film/live-answer.md` and the Agent's code in `tools/demo/film/upload_example.py`.

- [ ] **Step 1:** Run `check`. Expected: exit 0. If a part is missing, stop and ask the founder about the script.
- [ ] **Step 2:** Render the voice into `tools/demo/out/film/audio` with `--script tools/demo/film.md --out …`. Expected: eight WAV files.
- [ ] **Step 3: Founder gate.** Send the joined voice track. Re-render any line that sounds wrong with `--only`. Go on after a yes.
- [ ] **Step 4:** Run `record`, then `write`. Look at the frames at `sent`, `edited`, `ran` and `end`. Expected: the Agent's own code in the editor, and a new result after the edit.
- [ ] **Step 5:** Copy the Agent's code over the stand-in, run `make check`, and commit "Save the film's real Agent run".

## Part B: the film (personal-website)

### Task 4: Clean the test code and load the inputs

**Files:** Modify `.gitignore`, `package.json`, `src/Root.tsx`, `src/flight/*`. Create `src/film/film.ts`, `src/film/film.test.ts`, `scripts/prepare-film.ts`. Delete the test-only `Editor`, `paintEditor`, `paintError` and `FlightTest`.

**Interfaces:**
- Produces: type `Film` (the JSON above); `loadFilm(json: unknown, files: Set<string>, hash: (text: string) => string): Film`; `filmTimeline(film: Film, fps: number, gap?: number): { name: string; from: number; frames: number }[]` with `gap = 0.4` seconds after each line; `World` pieces in their own files: `Library.tsx`, `Rig.tsx`, `FoundPages.tsx`.

- [ ] **Step 1:** Add `/tools/explainers/public/film/` to `.gitignore`. Check with `git check-ignore tools/explainers/public/film/a.wav`.
- [ ] **Step 2: Write the failing tests**

```ts
it("starts each scene where the last one ends", () => {
  const t = filmTimeline(film([2, 3]), 30, 0.4);
  expect(t.map((s) => [s.from, s.frames])).toEqual([[0, 72], [72, 102]]);
});
it("refuses a voice line whose words changed", () => {
  expect(() => loadFilm(staleFilm, files, hash)).toThrow(/02-places.*changed/);
});
it("names a missing audio file", () => {
  expect(() => loadFilm(raw, new Set(), hash)).toThrow(/01-question\.wav/);
});
```

- [ ] **Step 3:** Run `pnpm --filter explainers test`. Expected: fail. Then implement. The hash is the first 16 characters of SHA-256 over the scene's sentences joined by a blank line, as in `narrate.py`.
- [ ] **Step 4:** Write `prepare-film.ts` in the style of `prepare-footage.ts`, copying to `public/film/`, with a `prepare-film` package script.
- [ ] **Step 5:** Fix every Prettier and ESLint error in `src/flight`. Give `three.d.ts` the types used instead of `any`. Run `pnpm lint`, `pnpm format:check` and `make explainers`. Expected: all pass. Commit "Load the film's inputs and clean the 3D code".

### Task 5: Captions in step with the voice

**Files:** Create `src/film/words.ts`, `src/film/words.test.ts`, `src/film/Captions.tsx`. Modify `scripts/write-vtt.ts`.

**Interfaces:**
- Produces: `wordTimes(sentence: Sentence): { word: string; from: number; to: number }[]`; `captionLines(sentences: Sentence[], maxChars?: number): Line[]` (default 38); `<Captions sentences tokens />`.

- [ ] **Step 1: Write the failing tests:** words cover the sentence from `from` to `to` with no gap; a longer word gets more time; no line passes 38 characters; a line never joins two sentences; no line stays under 0.8 seconds unless its sentence is shorter; a dash in the text never reaches a caption.
- [ ] **Step 2:** Run the tests. Expected: fail. Implement, sharing time by `word.length + 2`.
- [ ] **Step 3:** Move the test's caption style into `Captions.tsx`, lit from `wordTimes`. Extend `write-vtt.ts` to write `out/fastpilot-film.vtt`.
- [ ] **Step 4:** Run the tests. Commit "Light the captions with the voice".

### Tasks 6 to 9: the scenes

Each scene is `src/film/scenes/<Name>.tsx`, exporting `function <Name>({ t, length, film }: SceneProps)`, where `t` is seconds in the scene and `length` its seconds. `SceneProps` is in `src/film/scenes/types.ts`, made in Task 6. Each task follows the same steps:

- [ ] Write a test for the scene's pure timing or text helper named below. See it fail, then pass.
- [ ] Build the scene from the spec's "On screen" column.
- [ ] Render five stills (0, 25, 50, 75 and 100% of the scene) and look at each: nothing cropped, no caption over the pilot, text readable at 960 pixels wide.
- [ ] Render the scene as a short clip and check frame strips for jumps. Run lint, types and tests. Commit.

| Task | Scenes | Test to write | Must be true on screen |
|---|---|---|---|
| **6** | `Question`, `Places` | `cueAt(sentences, i)` returns the start of sentence `i`: each island lights when its sentence starts | Tabs: Request Files, Request Body Limits, Issue 362, Discussion 8209. Islands: two docs, one GitHub |
| **7** | `LibraryScene`, `Answer` | `ANSWER_PARTS` has numbers 1, 2 and 5 with `UploadFile`, `max_body_size`, `copyfileobj` | Three kinds of page in the library; two beams, marked meaning and keyword; ten passages lift, three pieces join |
| **8** | `AgentRun`, `Sealed` | `fitCode(code, cols, rows)` cuts long lines with "…" and keeps the lines around the changed one | Steps in order: plan, retrieve, write, run, fix. Code, error and `exit 0` come from `film.agent`. Red appears only here |
| **9** | `Playground`, `Close` | `takeTime(t, take, length)` never passes `take.end - 1 / 30` | The recording on a 3D screen, uncropped; then "FastPilot", "Learn FastAPI, fast." and `fastpilot.olaheavy.dev` |

### Task 10: Join it, with sound

**Files:** Create `src/film/FastPilotFilm.tsx`, `src/film/sound.ts`, `src/film/sound.test.ts`, `scripts/make-effects.ts`. Modify `src/Root.tsx`.

**Interfaces:** `musicVolume(t: number, speech: Sentence[]): number`; effects as WAV files in `public/film/effects/`.

- [ ] **Step 1:** Join the eight scenes in `FastPilotFilm`, 30 frames a second, length from `filmTimeline`. Cross from light to dark in the gaps between scenes, not over speech.
- [ ] **Step 2: Founder gate.** Bring three free music tracks, each with its licence, its source link and whether it needs a credit. Go on after a choice. Record it in `docs/production-decisions.md`.
- [ ] **Step 3:** Test and write `musicVolume`: 0.08 during speech, 0.22 otherwise, moving between them over 0.3 seconds, and 0 at the end.
- [ ] **Step 4:** Make the effects in code (tab pop, whoosh, click, error, success), all quieter than the voice.
- [ ] **Step 5:** Render a draft. Measure loudness with ffmpeg `ebur128`. Expected: -16 LUFS, give or take 1, and no peak over -1 dBTP. Commit "Join the film and add sound".

### Task 11: Final render and hand-over

- [ ] **Step 1:** Run Part A's `check` again. Expected: exit 0.
- [ ] **Step 2:** Render three files: MP4 (H.264), WebM (VP9) and a poster JPEG. Start at CRF 23 and raise it until the MP4 is 15 MB or less. Compare dark frames for banding.
- [ ] **Step 3:** Check frames every two seconds, then the timing of captions against the audio. Say plainly what was only checked by frames.
- [ ] **Step 4:** Ask a fresh reviewer to check the film against the spec's evidence table and both branches' code. Fix the findings.
- [ ] **Step 5: Founder gate.** Send the film. Go on after a yes.
- [ ] **Step 6:** Run `make check` in both repositories. Update both status files, `wiki/log.md` and `docs/demo-video.md`. Open the two pull requests. The founder merges personal-website's, because it adds packages, and its three open security alerts must be fixed first.
- [ ] **Step 7:** The FastPilot page's pull request (separate work) adds the finished files. The README's still and link follow once the film has an address. *(As built, 30 Dec 2026: the README came first, with a player instead of a still; `docs/demo-video.md`, "Where the film is shown".)*
