"""The docs converter on pages recorded from today's site (``fixtures/docs_now``, 6 Dec 2026, MIT-licensed)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from corpus.sources import docs_html
from corpus.stages.validate import MAX_NAVIGATION_PAGE, code_blocks, navigation_ratio

NOW = Path(__file__).parent / "fixtures" / "docs_now"
PAGES = {
    "tutorial/first-steps": 22,
    "tutorial/security/oauth2-jwt": 14,
    "advanced/websockets": 11,
    "reference/fastapi": 20,
    "deployment/docker": 10,
}


def _convert(page: str) -> str:
    out, reason = docs_html.process_html_file(NOW / page / "index.html", NOW)
    assert out is not None, reason
    return out


@pytest.mark.parametrize(("page", "fewest_blocks"), PAGES.items())
def test_now_pages_convert_with_headings_and_code(page, fewest_blocks):
    body = _convert(page).split("\n---\n", 1)[1]
    assert re.search(r"(?m)^# \S", body)
    assert len(re.findall(r"(?m)^#{2,4} \S", body)) >= 2
    assert code_blocks(body) >= fewest_blocks
    assert navigation_ratio(body) < MAX_NAVIGATION_PAGE


def test_site_banners_are_content_not_chrome(tmp_path):
    """The sponsor banner is page chrome; a collapsible notice or a banner-named block in the article is content."""
    first_steps = _convert("tutorial/first-steps")
    assert "AI coding agents" in first_steps and "uvx library-skills" in first_steps
    for page in PAGES:
        text = _convert(page)
        assert "coderabbit" not in text.lower() and "Greptile: The AI Code Reviewer" not in text

    raw = tmp_path / "raw" / "a" / "index.html"
    raw.parent.mkdir(parents=True)
    raw.write_text(
        "<html><body><aside class='md-banner'>Sponsor message</aside><article class='md-content__inner'>"
        "<h1>Title</h1><div class='banner-note'><p>Keep this banner text, it explains the feature.</p></div>"
        "<p>More real content so the page is long enough to keep.</p></article></body></html>"
    )
    out, _ = docs_html.process_html_file(raw, tmp_path / "raw")
    assert out is not None
    assert "Keep this banner text" in out
    assert "Sponsor message" not in out
