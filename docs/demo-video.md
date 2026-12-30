# Demo video: narration, recording and hand-over

FastPilot's showcase video (#20) is made in two parts, by one route ([design](superpowers/specs/2026-11-26-showcase-video-design.md)):

- **Part A, here in FastPilot (`tools/demo/`):** the narration in Chatterbox's built-in AI voice, a Playwright recording of the live site held to that narration, and `manifest.json`, which ties the two together.
- **Part B, in personal-website (`tools/explainers/`, Remotion):** the four explainer scenes (the corpus, the retrieval pipeline, the quality tests, and how the runner contains a visitor's code) and the edit. It renders the full narrated demo (3 to 4 minutes) and a 15 to 30 second silent cut, first meant for the website and replaced there by the 3D film (below) ([plan](superpowers/plans/2026-11-26-showcase-video-remotion.md)).

The method comes from Foresight's demo (its `docs/demo-video.md`), which made a 4:37 video this way on 25 Oct 2026.

## The rules

- **Never commit a voice recording (if you made one for `--voice`) or the narration's WAV files.** A short sample is enough for anyone to clone the voice. `tools/demo/voice/`, `tools/demo/out/` and every `.wav` under `tools/demo/` are git-ignored. Only the finished, labelled demo is committed (step 5). **One exception, outside Git's history:** the 3D film's narration is in a public GitHub Release ("Back up the film", below), because it uses Chatterbox's built-in voice, not a person's. Never upload a recording or a clone of a real voice.
- **The final video says the narration is AI-generated, on screen in its first and last 5 seconds** (the founder's choice, 28 Nov 2026, "Show only at start and end": a label on every frame covered the text area). The video's viewer notes (`docs/assets/demo/README.md`) and any description of it say so too. `manifest.json` carries `"narration": "ai-generated"`, and part B draws the label.
- **Every number in the narration has a source.** `script.md` cites it in a `<!-- source: … -->` comment, which is never read aloud.
- **Agent runs are limited to 5 per visitor a day** (reset at midnight UTC), and each take uses one. If the Agent scene stops with "You've used today's 5 Agent runs" in its failure screenshot, record after midnight UTC.
- **Each live take costs a few cents** (two Chat questions with the semantic cache switched off, one Agent run, one Playground run) and leaves Opik traces. The question and the Agent task start with "Demo:", so the traces are easy to spot.
- If Agent or Playground are switched off on the live site, record against a local build (`--url`), and say so in the viewer notes.

## One-time setup (macOS, Apple Silicon)

```bash
brew install ffmpeg
uv venv -p 3.11 tools/demo/.venv
uv pip install -p tools/demo/.venv -r tools/demo/requirements.txt
tools/demo/.venv/bin/python -m playwright install chromium
```

The demo environment is separate from the app's `.venv`. The first narration run downloads the Chatterbox model (1 to 2 GB) from Hugging Face. Chatterbox (Resemble AI, MIT licence) runs on the Mac: the text (and any voice recording) stays on the Mac, and every output carries Resemble's inaudible watermark.

## 1. Record your voice (optional)

Skip this step for the built-in voice, the default since 28 Nov 2026 (the founder's choice, after the cloned voice came out with the wrong accent). Record only to try a cloned voice with `--voice`.

Find your microphone's number, then record 20 seconds (here `:2`, the MacBook Pro microphone). The terminal needs microphone access (System Settings → Privacy & Security → Microphone).

```bash
ffmpeg -hide_banner -f avfoundation -list_devices true -i "" 2>&1 | sed -n '/audio devices/,$p'
mkdir -p tools/demo/voice
ffmpeg -y -hide_banner -loglevel error -f avfoundation -i ":2" -t 20 -ac 1 -ar 24000 tools/demo/voice/raw.wav
```

Read any natural paragraph, in the tone you want the narration to have, in a quiet room with the microphone 20 to 30 cm away. Then check the level (a `mean_volume` near −30 dB is good; −91 dB means silence) and clean it up:

```bash
ffmpeg -hide_banner -i tools/demo/voice/raw.wav -af volumedetect -f null - 2>&1 | grep -E 'mean_volume|max_volume'
ffmpeg -y -hide_banner -loglevel error -i tools/demo/voice/raw.wav \
  -af "silenceremove=start_periods=1:start_threshold=-45dB,areverse,silenceremove=start_periods=1:start_threshold=-45dB,areverse,highpass=f=80,loudnorm=I=-18:TP=-2" \
  -ar 24000 -ac 1 tools/demo/voice/reference.wav
```

## 2. Render the narration (before recording)

Edit `tools/demo/script.md` first (the founder approves its wording). Each `## <scene> (footage)` or `(explainer)` section is one beat.

```bash
tools/demo/.venv/bin/python -m tools.demo.narrate                   # every scene, built-in voice
tools/demo/.venv/bin/python -m tools.demo.narrate --only 02-ask      # one scene again
afplay tools/demo/out/audio/01-open.wav
```

It writes one WAV per scene and `tools/demo/out/audio/durations.json`: each line's length and a hash of its words. If you change a line later, the walkthrough and the manifest name that scene until you render it again with `--only`.

The defaults are Chatterbox's own (`exaggeration` 0.5, `cfg_weight` 0.5). **For a cloned voice**, add `--voice tools/demo/voice/reference.wav` and try settings on one scene first, for example `--only 01-open --cfg 0.1`. A lower `--cfg` follows the recording more closely. `0` crashes in chatterbox-tts 0.1.7. On 28 Nov 2026 the founder's clone had the wrong accent at both 0.3 and 0.1 (`docs/production-decisions.md`). Chatterbox is [retired research since August 2026](https://github.com/resemble-ai/chatterbox): still MIT-licensed, but no more updates.

## 3. Record the walkthrough

```bash
tools/demo/.venv/bin/python -m tools.demo.walkthrough            # the live site, dark theme
tools/demo/.venv/bin/python -m tools.demo.walkthrough --light    # the light theme instead
tools/demo/.venv/bin/python -m tools.demo.walkthrough --headed   # watch it
```

**Dark is the default** (28 Nov 2026, "Dark footage, light diagrams"): the app follows the system theme, so the recorder asks Chromium for `color_scheme="dark"`. `--light` goes back to the light theme ([Playwright `new_context` options](https://playwright.dev/python/docs/api/class-browser#browser-new-context)).

**The frame must stay full: record headless.** Playwright pads a frame that is smaller than the video with grey and crops a larger one; it never rescales. The cause of the 28 Nov grey band was `--headed`: a headed Chromium window cannot be bigger than the screen, so on the MacBook (1512 points wide) macOS shrank it, and the page was drawn at 1512x860 inside the 1600x1000 frame, with grey 88 px wide on the right and 140 px high at the bottom. A headless take is clean (checked at 5, 30, 60, 90 and 115 s). So `--headed` is for watching only, and the recorder prints a warning when you use it. (Corrected 28 Nov: the first guess was that Chromium's frame scale drifted; that was wrong.) The recorder also sets the viewport, `record_video_size` and `device_scale_factor` to the same values (1600 by 1000 at scale 1), and starts the first scene only after the page has painted (no blank opening). After the take it checks a strip along the right edge and one along the bottom edge every 2 seconds, and stops with an error if either is grey: do not use that take.

It refuses to record if `durations.json` is missing a scene or any line changed since it was rendered, and if the script's footage scenes and the recorder's page actions don't match. The voice starts with each scene. Each footage scene waits until the page shows it is done (the answer's "Sources" section, the Agent's "Send to Playground" button, the run's `exit 0` line) and logs that time as `done`, then holds for whatever is left of its line. A wait longer than the line is not held further; part B can speed it up from the `done` time, labelled on screen. Explainer scenes get only a mark: part B draws them (the script has four: `04b-corpus`, `05-retrieval`, `05b-quality` and `08-runner`; the `b` names, added on 28 Nov 2026, keep the older names unchanged because they are keys in the recorder and in part B's cut file). If a scene fails, a full-page screenshot is saved next to the recording. Each take gets its own file names (date and time), so a failed second take never overwrites a good first one.

## 4. Build the manifest

```bash
tools/demo/.venv/bin/python -m tools.demo.manifest \
  --log tools/demo/out/video/walkthrough-<date>-<time>.log --video tools/demo/out/video/walkthrough-<date>-<time>.webm
```

It stops with the scene named if the log and the script disagree, or a line changed since it was rendered. The URL the take recorded (live site or a local build) comes from the log, so a local build is named in the manifest. Hand `tools/demo/out/manifest.json`, the `.webm` and `tools/demo/out/audio/*.wav` to part B (copied into personal-website's git-ignored `tools/explainers/public/footage/fastpilot/`).

## 5. After part B: the files in this repository

Part B's full render goes to `docs/assets/demo/fastpilot-demo.mp4` (about 15 MB, no burned-in captions), with its captions beside it as `docs/assets/demo/fastpilot-demo.vtt` (WebVTT; the founder's choice, 28 Nov 2026: "Demo: caption file"). Viewer notes go in `docs/assets/demo/README.md` (how to watch, scene guide with times, what's real, what's AI-generated, sources). The README's GIF is cut from the MP4, 8 seconds, kept under 5 MB. The one committed on 28 Nov 2026 starts at 24 s (the answer streaming in Chat) and is 2.6 MB:

```bash
ffmpeg -ss 24 -t 8 -i docs/assets/demo/fastpilot-demo.mp4 \
  -vf "fps=12,scale=960:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=32:stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle" \
  docs/assets/demo/fastpilot-demo.gif
```

The simpler filter (`fps=12,scale=960:-1:flags=lanczos`) also works, but makes a larger GIF. The README shows the GIF and links the viewer notes (it replaced the old Loom links on 28 Nov 2026). The scene times in the notes come from part B's `sceneTimeline` and match the `.vtt`.

## The 3D film (29 Dec 2026)

A second, shorter video: a 58 second 3D film for the website and the README ([design](superpowers/specs/2026-12-29-fastpilot-film-design.md)). It is made in the same two parts. Its words are in `tools/demo/film.md`.

`narrate` runs in the demo environment above. `film_take` runs in the **app's** environment, because it runs the Agent's FastAPI code: `uv sync --extra dev --extra visual`, then `.venv/bin/python -m playwright install chromium` once.

```bash
tools/demo/.venv/bin/python -m tools.demo.narrate --script tools/demo/film.md --out tools/demo/out/film/audio
.venv/bin/python -m tools.demo.film_take check     # the live answer still joins the same three sources
.venv/bin/python -m tools.demo.film_take record    # the Agent's run and the Playground recording
# film.json, for part B. It also runs the Agent's code without one line, for the film's failed run:
.venv/bin/python -m tools.demo.film_take write --line "nonlocal received_bytes"
```

Part B is in personal-website's `tools/explainers/README.md` ("The FastPilot film"). Three things differ from the demo:

- **No AI label.** The founder chose this for the film only. The demo keeps its label.
- **A music credit is required** wherever the film is shown: Music: "Easy Lemon" by Kevin MacLeod (incompetech.com), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), shortened and mixed with speech. Keep the link: the licence asks for it.
- **The Agent's failed run is made for the film.** The error is real: it comes from running the Agent's own code with one line taken out, on the Mac, through the app's development code runner (`SubprocessExecutor`), not the live site's sealed one. The Agent's real run passed the first time.

### Where the film is shown

The README and the viewer notes (`docs/assets/film/README.md`) show the film in a player, with the music credit. The website's FastPilot page comes later (personal-website#161).

**GitHub does not play a video file stored in a repository** (checked signed out, 30 Dec 2026: "we can't show files that are this big"), and a release link only downloads it. It plays one uploaded through its own editor ([limits and formats](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/attaching-files)): drop the file into a comment box, copy the `github.com/user-attachments/assets/…` address, and put it on its own line in the Markdown.

The uploaded copy is 1080p and 9.6 MB, because the upload tool the agent used takes at most 10 MB. It was made from the finished film in two passes:

```bash
I=tools/demo/out/film/final/fastpilot-film.mp4; mkdir -p tools/demo/out/readme
ffmpeg -y -i $I -c:v libx264 -preset medium -b:v 1140k -pass 1 -passlogfile /tmp/film -an -f null /dev/null
ffmpeg -y -i $I -c:v libx264 -preset slow -b:v 1140k -pass 2 -passlogfile /tmp/film -pix_fmt yuv420p -c:a copy \
  -movflags +faststart tools/demo/out/readme/fastpilot-film.mp4
```

### Back up the film

Git ignores `tools/demo/out/`, so a finished film is on one computer until you back it up. Do it on the day the film is approved, and before you remove a worktree or record again: `narrate`, `film_take check`, `film_take record` and `film_take write` replace files in `tools/demo/out/film/`.

**The backup is the release [`film-v1`](https://github.com/olaheavy-dev/fastpilot/releases/tag/film-v1)** (public, 39.6 MB, 29 Dec 2026): the MP4, WebM, captions and poster, a zip of the source files with the music, and `SHA256SUMS.txt`.

| Files | Can they be made again? |
|---|---|
| The narration, the Playground recording, the live answer, the Agent's run, the screenshots | No. The voice has no fixed seed, and the others come from one live session |
| `film.json` | Mostly: `film_take write` builds it from the files above |
| The finished film | Nearly the same picture, not the same file. It needs `film.json`, `audio/`, `playground.webm` and the music |

To restore it. The commands stop if the folder already exists, so they cannot replace a newer recording:

```bash
( set -e
  test ! -e tools/demo/out/film || { echo "tools/demo/out/film exists: move it away first"; exit 1; }
  mkdir -p tools/demo/out/film/final && cd tools/demo/out/film/final
  gh release download film-v1 -R olaheavy-dev/fastpilot
  shasum -a 256 -c SHA256SUMS.txt && unzip -q fastpilot-film-sources.zip
  mv fastpilot-film-sources/* .. && rm -r fastpilot-film-sources fastpilot-film-sources.zip SHA256SUMS.txt
  cd .. && shasum -a 256 -c SHA256SUMS.txt )
```

A restored folder has two files more than the original: `music-easy-lemon.mp3` and `SHA256SUMS.txt`, the fingerprints of the source files. Its `film.json` differs from the one on the Mac in one way: the folder paths in the failed run's error trace are shortened. The film shows only the last line of that trace, so the picture is the same.

**The music:** personal-website's `prepare-film` always downloads the track from incompetech.com. If that address stops working, use the copy in the backup: `ffmpeg -i music-easy-lemon.mp3 -t 75 -af "loudnorm=I=-14:TP=-1.5" -ar 48000 -b:a 192k <explainers>/public/film/music.mp3`.

For a new version of the film, make a new release (`film-v2`) and upload a new copy for the README. Do not replace the files in an old one. (Done once, on 30 Dec 2026, a few hours after the first upload, to remove those paths.) Before an upload, search the files for `/Users/`.
