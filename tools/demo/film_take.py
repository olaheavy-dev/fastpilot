"""Make the 3D film's real inputs from the live site (docs/superpowers/specs/2026-12-29-fastpilot-film-design.md).

    python -m tools.demo.film_take check                                  # is the film's answer still true?
    python -m tools.demo.film_take record                                 # one Agent run, then the Playground
    python -m tools.demo.film_take write --line "OLD" --broken "NEW"      # join everything into film.json

`record` uses one of the visitor's 5 Agent runs a day and costs a few cents. When the Agent's first try works,
`write` breaks one line of its code (`--line`, `--broken`) and runs that copy, so the error in the film is a real one.
Everything goes to the git-ignored `tools/demo/out/film/`. Run it in the app's environment (it uses the sandbox).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
from pathlib import Path
from typing import Any, NamedTuple

from app.augmentations.code_executor import SubprocessExecutor
from tools.demo.narrate import scenes
from tools.demo.walkthrough import (
    DONE_TIMEOUT_MS,
    LAUNCH_ARGS,
    LIVE_URL,
    SIZE,
    Marker,
    _pick_mode,
    context_options,
    grey_padded_times,
    load_durations,
    open_painted,
)

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "film"
SCRIPT = HERE / "film.md"
QUESTION = "How do I handle large file uploads in FastAPI without running out of memory?"
AGENT_TASK = (
    "Demo: an upload endpoint that counts the bytes as they arrive and returns 413 over a limit, "
    "with a test that calls it. Build the test's uploads and expected results from the limit, "
    "so the test still passes when I change the limit"
)
# The film's scenes 2 and 4 need every one of these in the live answer or its sources.
PARTS = ("Request Files", "Request Body Limits", "Discussion #8209", "UploadFile", "max_body_size", "copyfileobj")
# The film shows these three sources with these numbers.
CITED = {1: "Request Files", 2: "Request Body Limits", 5: "Discussion #8209"}
# The word in the answer's own text that marks each claim. Its paragraph must cite that number.
CLAIMS = {1: "UploadFile", 2: "limit", 5: "copyfileobj"}
_LIMIT = re.compile(r"^(\w*(?:LIMIT|MAX)\w*(?:\s*:\s*\w+)?\s*=\s*)([\d_]+(?:\s*\*\s*[\d_]+)*)(.*)$", re.M)


class Attempt(NamedTuple):
    code: str
    exit_code: int
    stderr: str


def missing_parts(answer: str) -> list[str]:
    """The parts of the film's answer that this live answer no longer has. A cached answer proves nothing new."""
    if "cache hit" in answer:
        return ["a fresh answer (this one came from the cache)"]
    lost = [part for part in PARTS if part not in answer]
    moved = [
        f"{title} as source [{n}]"
        for n, title in CITED.items()
        if title not in lost and not re.search(rf"^\[{n}\] .*{re.escape(title)}", answer, re.M)
    ]
    prose = answer.split("\nSources (")[0].splitlines()
    uncited = [
        f"{word} citing [{n}]"
        for n, word in CLAIMS.items()
        if word not in lost and not any(word in line and f"[{n}]" in line for line in prose)
    ]
    return lost + moved + uncited


def real_error(first_try: Attempt | None, code: str, line: str, broken: str) -> Attempt:
    """The Agent's own failed first try, or the error that a copy of its code with one broken line really gives."""
    if first_try:
        return first_try
    if line not in code:
        raise SystemExit(f"{line!r} is not in the code, so it cannot be broken")
    copy = code.replace(line, broken, 1)
    result = SubprocessExecutor().run(copy)
    if result.ok:
        raise SystemExit(f"the copy still runs with {broken!r}: choose another line to break")
    return Attempt(copy, result.exit_code, result.stderr)


def pick_edit(code: str) -> tuple[str, str]:
    """The limit line and its replacement for the Playground: one that still runs and prints something new."""
    found = _LIMIT.search(code)
    if not found:
        raise SystemExit("no limit line in the Agent's code: record again")
    before = SubprocessExecutor().run(code).stdout
    for value in ("10", "2_048", "2_000_000"):
        new = f"{found.group(1)}{value}{found.group(3)}"
        result = SubprocessExecutor().run(code.replace(found.group(0), new, 1))
        if result.ok and result.stdout != before:
            return found.group(0), new
    raise SystemExit("changing the limit does not change what the code prints: record again")


def build_film(
    script: Path, durations: Path, agent: dict[str, Any], failed: Attempt, take: dict[str, Any], now: str
) -> dict[str, Any]:
    """Everything the video tool needs, in one file. Refuses a voice line whose words changed."""
    load_durations(durations, script)
    voice = json.loads(durations.read_text())
    return {
        "version": 1,
        "recorded": now,
        "scenes": [{"name": name, "audio": f"{name}.wav", **voice[name]} for name in scenes(script)],
        "agent": {**agent, "failed": failed._asdict()},
        "take": take,
    }


def check(page: Any) -> str:  # pragma: no cover - the live site
    page.locator("label").filter(has_text="Semantic Cache").first.click()  # on by default: ask for a new answer
    page.wait_for_timeout(800)
    box = page.get_by_placeholder(re.compile("Ask about FastAPI"))
    box.fill(QUESTION)
    box.press("Enter")
    sources = page.get_by_text(re.compile(r"^Sources \(\d+\)$")).last
    sources.wait_for(timeout=DONE_TIMEOUT_MS)
    sources.click()
    page.locator(".fp-src-path").last.wait_for(timeout=DONE_TIMEOUT_MS)
    return page.locator("body").inner_text()


def run_agent(page: Any) -> list[str]:  # pragma: no cover - the live site
    """Runs the task and returns each attempt's code, first try first."""
    _pick_mode(page, "Agent")
    box = page.get_by_placeholder(re.compile("Describe an endpoint"))
    box.fill(AGENT_TASK)
    box.press("Enter")
    page.get_by_role("button", name="Send to Playground").wait_for(timeout=DONE_TIMEOUT_MS)
    for tab in page.get_by_text(re.compile(r"^Code · attempt \d+ ✗$")).all():
        tab.click()  # a collapsed attempt has no readable text
    page.wait_for_timeout(800)
    return [block.inner_text() for block in page.locator('[data-testid="stCode"] code').all()]


def use_playground(page: Any, marker: Marker, old: str, new: str) -> None:  # pragma: no cover - the live site
    exit_line = page.locator("text=/exit \\d+ · \\d+ ms/")
    marker.mark("send")
    page.get_by_role("button", name="Send to Playground").click()
    editor = page.frame_locator('iframe[title*="monaco"]')
    editor.locator(".view-line").first.wait_for(timeout=30_000)
    page.wait_for_timeout(1500)
    marker.mark("sent")
    # Monaco draws spaces as non-breaking ones.
    editor.locator(".view-line").filter(has_text=re.compile(r"\s".join(map(re.escape, old.split())))).first.click()
    page.keyboard.press("Home")
    page.keyboard.press("Shift+End")
    page.keyboard.type(new, delay=70)
    page.wait_for_timeout(1500)  # the editor sends its text back after a short pause
    marker.mark("edited")
    page.get_by_role("button", name="▶ Run").click()
    exit_line.last.wait_for(timeout=DONE_TIMEOUT_MS)
    exit_line.last.scroll_into_view_if_needed()
    marker.mark("ran")
    page.wait_for_timeout(3000)
    marker.mark("end")


def record(url: str) -> None:  # pragma: no cover - the live site
    from playwright.sync_api import sync_playwright

    OUT.mkdir(parents=True, exist_ok=True)
    raw = OUT / "raw"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        context = browser.new_context(**context_options(SIZE, raw))
        page = context.new_page()
        marker = Marker(OUT / "playground.log", url=url)
        try:
            open_painted(page, url)
            attempts = run_agent(page)
            (OUT / "attempts.json").write_text(json.dumps(attempts, indent=2))
            page.screenshot(path=str(OUT / "agent.png"), full_page=True)
            use_playground(page, marker, *pick_edit(attempts[-1]))
            page.screenshot(path=str(OUT / "playground.png"), full_page=True)
        except BaseException:
            page.screenshot(path=str(OUT / "failed.png"), full_page=True)
            raise
        finally:
            video = page.video
            context.close()
            browser.close()
            shutil.move(video.path(), OUT / "playground.webm")
            shutil.rmtree(raw, ignore_errors=True)


def read_take(log: Path) -> dict[str, Any]:  # pragma: no cover - read with the recording
    marks = {line.split()[2]: float(line.split()[0]) for line in log.read_text().splitlines() if line[0] != "#"}
    padded = grey_padded_times(log.with_suffix(".webm"), [marks[m] for m in ("sent", "edited", "ran")])
    if padded:
        raise SystemExit(f"grey padding in the frame at {padded} s: record again")
    return {"video": "playground.webm", **marks}


def write(line: str, broken: str) -> None:  # pragma: no cover - reads the recording
    attempts = json.loads((OUT / "attempts.json").read_text())
    final = SubprocessExecutor().run(attempts[-1])
    if not final.ok:
        raise SystemExit(f"the Agent's final code does not run here: {final.stderr}")
    first = None
    if len(attempts) > 1:
        result = SubprocessExecutor().run(attempts[0])
        first = None if result.ok else Attempt(attempts[0], result.exit_code, result.stderr)
    agent = {"code": attempts[-1], "stdout": final.stdout, "exit_code": final.exit_code}
    failed = real_error(first, attempts[-1], line, broken)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    film = build_film(SCRIPT, OUT / "audio" / "durations.json", agent, failed, read_take(OUT / "playground.log"), now)
    (OUT / "film.json").write_text(json.dumps(film, indent=2) + "\n")
    print(f"wrote {OUT / 'film.json'}; the error: {failed.stderr.strip().splitlines()[-1]}")


def main() -> None:  # pragma: no cover - drives a real browser
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["check", "record", "write"])
    parser.add_argument("--url", default=LIVE_URL)
    parser.add_argument("--line", default="", help="write: a line of the Agent's code to break")
    parser.add_argument("--broken", default="", help="write: what to put in its place")
    args = parser.parse_args()
    if args.command == "record":
        record(args.url)
    elif args.command == "write":
        write(args.line, args.broken)
    else:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport=SIZE)
            open_painted(page, args.url)
            answer = check(page)
            browser.close()
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "answer.txt").write_text(answer)
        missing = missing_parts(answer)
        raise SystemExit(f"missing from the live answer: {', '.join(missing)}" if missing else 0)


if __name__ == "__main__":
    main()
