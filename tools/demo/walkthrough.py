"""Record FastPilot's demo walkthrough, held to the narration (#20; docs/demo-video.md).

Drives the live site (or `--url` for a local build) in Chromium and records video. Each footage
scene runs its page actions, waits until the page shows the scene is done (an answer finished
streaming, a run printed its exit line), then holds for the scene's narration line from
`out/audio/durations.json`. So the voice and the screen stay in step, beat by beat. Explainer
scenes are drawn in Remotion (part B), so here they get only a mark in the log.

    python -m tools.demo.walkthrough                       # the live site
    python -m tools.demo.walkthrough --url http://localhost:8501 --headed
    python -m tools.demo.walkthrough --light               # the light theme (default: dark)

Writes `out/video/walkthrough-<date>-<time>.webm` and `.log`: the URL, then one line per event,
seconds since the recording started, then `scene <name>` (the scene starts) or `done <name>` (the
page shows it is done). Every live take makes real Gemini and Voyage calls (a few
cents) and Opik traces; the question starts with "Demo:" so the traces are easy to spot.
Run it in the demo environment (tools/demo/requirements.txt).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from tools.demo.narrate import Scene, scenes, text_hash

HERE = Path(__file__).resolve().parent
LIVE_URL = "https://fastpilot.olaheavy.dev"
QUESTION = "Demo: how do I add JWT authentication to a FastAPI app?"
AGENT_TASK = "Demo: a GET /greet/{name} endpoint that returns a greeting, with a test that calls it"
# The answer is finished when the Sources expander appears: citations render while it streams.
ANSWER_DONE = "text=/^Sources \\(\\d+\\)$/"
# A rewritten follow-up shows "↻ searched as: …" above the sources once its answer is complete.
FOLLOWUP = "Demo: can I make it expire?"
FOLLOWUP_DONE = ".fp-rewrite-note"
DONE_TIMEOUT_MS = 120_000  # a streamed answer or an agent run can take a while
EXPLAINER_GAP_S = 0.5  # a short still on the page where Remotion inserts the explainer
# The first scene starts only once the page has painted, so the take does not open on a blank frame.
PAINTED = "text=Learn FastAPI by building."
PAINT_SETTLE_S = 0.8
SIZE = {"width": 1600, "height": 1000}
# A guard only: pin the browser's scale to 1. Playwright pads (grey) or crops screencast frames that differ
# from the video size and never rescales them. The real cause of the 28 Nov grey band was `--headed`: the
# window was clamped to the screen (docs/demo-video.md), so record headless.
LAUNCH_ARGS = ["--force-device-scale-factor=1"]
PAD_GREY = 128  # Playwright pads a smaller frame with gray (ffmpeg `pad=...:gray`, 808080)

Action = Callable[[Any], "str | None"]  # runs a scene's page actions, returns its done-selector


def load_durations(path: Path, script: Path) -> dict[str, float]:
    """Each scene's line length. Refuses missing narration, and any scene whose words changed since
    it was rendered (checked by a hash of the words, not by file times)."""
    if not path.exists():
        raise SystemExit(f"{path} not found: render the narration first (narrate.py), then record")
    rendered = json.loads(path.read_text())
    current = scenes(script)
    missing = [name for name in current if name not in rendered]
    if missing:
        raise SystemExit(f"{path} has no narration for: {', '.join(missing)}")
    stale = [name for name, scene in current.items() if rendered[name].get("text_sha") != text_hash(scene.text)]
    if stale:
        raise SystemExit(f"words changed since the narration was rendered: {', '.join(stale)} (narrate.py --only)")
    return {name: float(rendered[name]["seconds"]) for name in current}


def hold_for(page: Any, done_selector: str | None, seconds: float, started: float, clock: Any = time) -> None:
    """Wait until the page shows the scene is done, then hold for what is left of its line.

    The voice starts with the scene, so the wait counts towards the line; a wait longer than the
    line is not held any further (part B can speed it up, using the `done` mark)."""
    if done_selector:
        page.locator(done_selector).first.wait_for(state="visible", timeout=DONE_TIMEOUT_MS)
    clock.sleep(max(0.0, seconds - (clock.monotonic() - started)))


class Marker:
    """Writes `<seconds> scene|done <name>` lines, timed from when recording started."""

    def __init__(self, log: Path, clock: Any = time, url: str | None = None) -> None:
        self.log, self.clock, self.start = log, clock, clock.monotonic()
        log.write_text(f"# url {url}\n" if url else "")

    def mark(self, name: str, event: str = "scene") -> float:
        now = self.clock.monotonic()
        with self.log.open("a") as f:
            f.write(f"{now - self.start:.2f} {event} {name}\n")
        return now


def run_scene(
    page: Any, name: str, scene: Scene, seconds: float, marker: Marker, actions: dict[str, Action], clock: Any = time
) -> None:
    started = marker.mark(name)
    if scene.kind == "explainer":
        clock.sleep(EXPLAINER_GAP_S)
        return
    done = actions[name](page)
    if done:
        page.locator(done).first.wait_for(state="visible", timeout=DONE_TIMEOUT_MS)
    marker.mark(name, event="done")
    hold_for(page, None, seconds, started=started, clock=clock)


def check_actions(script: dict[str, Scene], actions: dict[str, Any]) -> None:
    """Every footage scene has page actions, and every page action has its footage scene."""
    footage = {name for name, scene in script.items() if scene.kind == "footage"}
    problems = [f"no page actions for footage scene {n}" for n in sorted(footage - set(actions))]
    problems += [f"page actions for {n}, which is not a footage scene" for n in sorted(set(actions) - footage)]
    if problems:
        raise SystemExit("; ".join(problems))


def context_options(size: dict[str, int], raw: Path, light: bool = False) -> dict[str, Any]:
    """Browser-context settings. Dark by default (the app follows the system theme); `light` goes back.

    The video is the viewport's size at scale 1, so no frame needs scaling. See
    https://playwright.dev/python/docs/api/class-browser#browser-new-context (`color_scheme`,
    `record_video_size`, `device_scale_factor`)."""
    return {
        "viewport": size,
        "record_video_dir": raw,
        "record_video_size": size,
        "device_scale_factor": 1,
        "color_scheme": "light" if light else "dark",
    }


def _strip_pixels(video: Path, at: float, edge: str) -> list[tuple[int, int, int]]:  # pragma: no cover - ffmpeg
    """16 pixels sampled along the frame's `right` or `bottom` edge at `at` seconds (none if no frame)."""
    w, h = SIZE["width"], SIZE["height"]
    crop = f"crop=4:{h}:{w - 4}:0,scale=1:16" if edge == "right" else f"crop={w}:4:0:{h - 4},scale=16:1"
    out = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1", "-vf", crop]
        + ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=False,  # no frame at that time gives [], not grey
    )
    data = out.stdout
    return [(data[i], data[i + 1], data[i + 2]) for i in range(0, len(data) - 2, 3)]


def is_grey_strip(pixels: list[tuple[int, int, int]]) -> bool:
    """True when at least half the pixels are Playwright's padding grey (128, within video-codec rounding)."""
    grey = [p for p in pixels if all(abs(c - PAD_GREY) <= 4 for c in p)]
    return bool(pixels) and len(grey) * 2 >= len(pixels)


def grey_padded_times(video: Path, times: list[float]) -> list[float]:
    """The times at which the right edge or the bottom edge of the frame is grey padding (a short frame)."""
    return [t for t in times if any(is_grey_strip(_strip_pixels(video, t, e)) for e in ("right", "bottom"))]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=LIVE_URL)
    parser.add_argument("--script", type=Path, default=HERE / "script.md")
    parser.add_argument("--durations", type=Path, default=HERE / "out" / "audio" / "durations.json")
    parser.add_argument("--out", type=Path, default=HERE / "out" / "video")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--light", action="store_true", help="record in the light theme (default: dark)")
    return parser.parse_args(argv)


def open_painted(page: Any, url: str) -> None:
    """Load the page and wait until it has painted, so the first scene does not start on a blank frame."""
    page.goto(url)
    page.locator(PAINTED).first.wait_for(state="visible", timeout=DONE_TIMEOUT_MS)
    page.wait_for_timeout(int(PAINT_SETTLE_S * 1000))


def take_stem(now: dt.datetime) -> str:
    """One name per take, so a second take never overwrites the first one's files."""
    return f"walkthrough-{now:%Y-%m-%d-%H%M%S}"


# --- Page actions, one per footage scene (selectors as in tests/test_visual.py) ----------------


def _pick_mode(page: Any, label: str) -> None:
    option = page.locator("label").filter(has_text=label).first
    option.wait_for(state="visible", timeout=10_000)
    option.click()


def _open(page: Any) -> str:
    return "text=Learn FastAPI by building."


def _ask(page: Any) -> str:
    # Switch the semantic cache off for the take: a cached answer appears at once, and the
    # narration says it streams in as it is written. Costs one more model call (a few cents).
    toggle = page.locator("label").filter(has_text="Semantic Cache")  # a Streamlit toggle (stCheckbox)
    if toggle.locator("input").first.is_checked():
        toggle.first.click()
        page.wait_for_timeout(500)
    box = page.get_by_placeholder(re.compile("Ask about FastAPI"))
    box.fill(QUESTION)
    box.press("Enter")
    return ANSWER_DONE


def _sources(page: Any) -> str:
    toggle = page.get_by_text(re.compile(r"^Sources \(\d+\)$")).last  # the expander under the answer
    toggle.scroll_into_view_if_needed()
    toggle.click()
    return ".fp-src-path"


def _followup(page: Any) -> str:
    box = page.get_by_placeholder(re.compile("Ask a follow-up"))
    box.fill(FOLLOWUP)
    box.press("Enter")
    return FOLLOWUP_DONE


def _agent(page: Any) -> str:
    _pick_mode(page, "Agent")
    box = page.get_by_placeholder(re.compile("Describe an endpoint"))
    box.fill(AGENT_TASK)
    box.press("Enter")
    return 'button:has-text("Send to Playground")'  # appears only once the run has finished


def _playground(page: Any) -> str:
    page.get_by_role("button", name="Send to Playground").click()
    # Wait until Monaco shows the Agent's code; clicking Run earlier raced the editor (live check,
    # 26 Nov 2026) and the run's exit line never came.
    editor = page.frame_locator('iframe[title*="monaco"]').locator(".view-line").first
    editor.wait_for(state="visible", timeout=30_000)
    page.wait_for_timeout(700)
    page.get_by_role("button", name="▶ Run").click()
    return "text=/exit 0 · \\d+ ms/"


def _close(page: Any) -> None:
    page.mouse.wheel(0, -5000)
    return None


ACTIONS: dict[str, Action] = {
    "01-open": _open,
    "02-ask": _ask,
    "03-sources": _sources,
    "04-followup": _followup,
    "06-agent": _agent,
    "07-playground": _playground,
    "09-close": _close,
}


def main() -> None:  # pragma: no cover - drives a real browser
    args = parse_args()
    if args.headed:
        print(
            "warning: --headed is for watching only. A headed window cannot be bigger than the screen, so on a "
            f"screen smaller than {SIZE['width']}x{SIZE['height']} (a MacBook) macOS shrinks it and Playwright pads "
            "the video with grey. Record headless.",
            file=sys.stderr,
        )

    script = scenes(args.script)
    lengths = load_durations(args.durations, args.script)
    check_actions(script, ACTIONS)

    from playwright.sync_api import sync_playwright

    args.out.mkdir(parents=True, exist_ok=True)
    stem = take_stem(dt.datetime.now())
    raw = args.out / "raw"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headed, args=LAUNCH_ARGS)
        context = browser.new_context(**context_options(SIZE, raw, light=args.light))
        page = context.new_page()
        marker = Marker(args.out / f"{stem}.log", url=args.url)  # the log's clock is the video's clock
        open_painted(page, args.url)  # before any scene mark: 01-open starts on a painted page
        for name, scene in script.items():
            try:
                run_scene(page, name, scene, lengths[name], marker, ACTIONS)
            except Exception:
                shot = args.out / f"{stem}-failed-{name}.png"
                page.screenshot(path=str(shot), full_page=True)
                print(f"scene {name} failed; screenshot: {shot}", file=sys.stderr)
                raise
        marker.mark("end")  # closes the last footage scene's window (manifest.py needs it)
        video = page.video
        context.close()
        browser.close()
        shutil.move(video.path(), args.out / f"{stem}.webm")
    shutil.rmtree(raw, ignore_errors=True)
    print(f"wrote {args.out / stem}.webm and .log")
    ends = [float(line.split()[0]) for line in marker.log.read_text().splitlines() if line.endswith(" scene end")]
    padded = grey_padded_times(args.out / f"{stem}.webm", [float(t) for t in range(0, int(ends[-1]) + 1, 2)])
    if padded:
        raise SystemExit(f"grey padding in the frame at {padded[:5]} s: do not use this take (docs/demo-video.md)")


if __name__ == "__main__":
    main()
