"""The daily question to the live site: ``python -m tools.answer_check`` (``.github/workflows/answer-check.yml``).

``uptime.yml`` only sees that the page opens, and the page opens while every answer fails (#160: the Gemini credit ran
out and nothing noticed). This asks one question in a real browser, as a visitor would, with the answer cache off, and
keeps one GitHub issue: opened when two tries fail, closed when an answer comes. The issue is the alarm, so a problem
ends the command with 0; only a check that could not be made (no browser, GitHub down) ends with 1, and GitHub then
sends its email. Each question costs what a visitor's costs and is recorded in Opik like one.

The log and the issue are public: they hold only the fixed texts below, never anything read from the page.
"""

from __future__ import annotations

import re
import sys
import time
from collections.abc import Callable

from corpus.issues import GitHubIssues

SITE = "https://fastpilot.olaheavy.dev"
QUESTION = "How do I declare a path parameter in FastAPI?"
LABEL = "live-site"
ISSUE = ("answers", "live")
RETRY_SECONDS = 300
_OPEN_MS, _ANSWER_MS = 45_000, 120_000

# What the page shows at the end of a turn. tests/test_answer_check.py keeps these equal to the frontend's texts.
FAILED = "FastPilot can't answer right now"
LIMITED = "You've used today's"
_FINISHED = re.compile(r"^\d+\.\ds( · \d+ sources)?$")

_TEXT = {
    "failed": (
        "answers fail",
        'The page opened, and the answer was "FastPilot can\'t answer right now".',
        "The main model and its backup both failed. Check first that OpenAI and the backup's company still have credit "
        "and that neither monthly limit is reached. The backup is Claude (Anthropic); in images up to sha-399510e it "
        "is Gemini (Google). Then read the backend's log on the server.",
    ),
    "no-answer": (
        "no answer comes",
        "The page opened and took the question, but no answer was finished within two minutes.",
        "Read the backend's log on the server.",
    ),
    "no-sources": (
        "answers come without sources",
        "An answer came, but without sources, so the search may be empty or broken.",
        "Look at the search index on the server, and at any open corpus issue.",
    ),
    "page": (
        "the page cannot be used",
        "The page did not open, or its question box or the cache switch was not found.",
        "Open the site. If it works for you, the page has changed, or GitHub's machines are being blocked: correct "
        "`tools/answer_check.py` or read Cloudflare's security events.",
    ),
}


def ask(site: str = SITE, question: str = QUESTION) -> str:
    """Ask once in a new browser: ``ok``, ``limited`` or a key of ``_TEXT``."""
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()  # no browser is a check that could not be made: let it raise
        try:
            page = browser.new_page()
            try:
                page.goto(site, timeout=_OPEN_MS)
                box = page.get_by_test_id("stChatInputTextArea")
                box.wait_for(timeout=_OPEN_MS)
                cache = page.get_by_test_id("stCheckbox").filter(has_text="Semantic Cache")
                cache.locator("label").first.click(timeout=_OPEN_MS)
                # A cached answer would say nothing about the model, so the switch must really be off.
                cache.locator('input[aria-checked="false"], input:not(:checked)').first.wait_for(
                    state="attached", timeout=_OPEN_MS
                )
                box.fill(question)
                box.press("Enter")
            except Error:
                return "page"
            failed, limited = page.get_by_text(FAILED), page.get_by_text(LIMITED)
            finished = page.get_by_text(_FINISHED)
            try:
                failed.or_(limited).or_(finished).first.wait_for(timeout=_ANSWER_MS)
            except Error:
                return "no-answer"
            if failed.count():
                return "failed"
            if limited.count():
                return "limited"
            return "ok" if "sources" in finished.first.inner_text() else "no-sources"
        finally:
            browser.close()


def run(*, gh: GitHubIssues, ask: Callable[[], str] = ask, sleep: Callable[[float], None] = time.sleep) -> str:
    """Ask, once more after five minutes if that fails, then keep the one issue."""
    state = ask()
    if state in _TEXT:
        sleep(RETRY_SECONDS)
        state = ask()
    if state == "ok":
        gh.close(*ISSUE)
    elif state in _TEXT:  # "limited" says nothing about the answers: leave the issue as it is
        title, meaning, action = _TEXT[state]
        body = [
            meaning + " Two tries five minutes apart ended badly; this is the second.",
            "",
            action,
            "",
            "Runbook: `wiki/uptime-check.md`. The daily question closes this issue when an answer comes.",
        ]
        gh.upsert(*ISSUE, f"Live site: {title}", "\n".join(body))
    return state


def main() -> int:
    try:
        state = run(gh=GitHubIssues.from_env(label=LABEL))
    except Exception as error:  # noqa: BLE001 (the log is public: only the type)
        print(f"answer check failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print(f"live answer: {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
