"""The docs mirror: English pages only, never off the host, normalised paths, size caps."""

from __future__ import annotations

from pathlib import Path

import pytest

from corpus.sources import docs_mirror
from corpus.sources.docs_mirror import MirrorError, mirror, normalise

BASE = "https://fastapi.tiangolo.com/"
MB = 1024 * 1024


class Page:
    def __init__(self, body: bytes, status: int = 200, headers: dict | None = None, url: str | None = None):
        self.content, self.status_code, self.headers, self.url = body, status, headers or {}, url
        self.closed = False

    def iter_content(self, size: int):
        for start in range(0, len(self.content), size):
            yield self.content[start : start + size]

    def close(self) -> None:
        self.closed = True


class Site:
    def __init__(self, pages: dict[str, bytes | Page]):
        self.pages, self.calls, self.headers, self.kwargs = pages, [], {}, []

    def get(self, url: str, **kwargs):
        self.calls.append(url)
        self.kwargs.append(kwargs)
        page = self.pages.get(url)
        if page is None:
            return Page(b"", 404, url=url)
        if isinstance(page, Page):
            page.url = page.url or url
            return page
        return Page(page, url=url)


def html(*links: str) -> bytes:
    return ("<html lang='en'><body>" + "".join(f'<a href="{link}">x</a>' for link in links) + "</body></html>").encode()


def run(site: Site, dest: Path, **kwargs):
    kwargs.setdefault("max_page_bytes", 2 * MB)
    kwargs.setdefault("max_total_bytes", 200 * MB)
    return mirror(BASE, dest, session=site, sleep=lambda _: None, **kwargs)


def test_mirror_follows_english_pages_and_skips_the_rest(tmp_path: Path):
    site = Site(
        {
            BASE: html(
                "tutorial/first-steps/",
                "/es/",
                "es/tutorial/first-steps/",
                "zh-hant/",
                "tutorial/first-steps.1.html",
                "404.html",
                "assets/style.css",
                "img/logo.png",
                "sitemap.xml",
                "advanced/websockets",
                "mailto:someone@example.com",
                "#top",
            ),
            BASE + "tutorial/first-steps/": html("../advanced/websockets/", "https://fastapi.tiangolo.com/about/#team"),
            BASE + "advanced/websockets/": html(),
            BASE + "about/": html(),
        }
    )
    files = run(site, tmp_path / "docs")
    names = sorted(p.relative_to(tmp_path / "docs").as_posix() for p in files)
    assert names == [
        "about/index.html",
        "advanced/websockets/index.html",
        "index.html",
        "tutorial/first-steps/index.html",
    ]
    assert not any("/es/" in c or "zh-hant" in c or ".1.html" in c or "404" in c or "assets" in c for c in site.calls)
    assert len(site.calls) == len(set(site.calls))  # each page once


def test_mirror_stays_on_host_and_caps_size(tmp_path: Path):
    site = Site(
        {
            BASE: html(
                "https://example.com/leak/", "//evil.example/x/", "https://fastapi.tiangolo.com.evil.example/", "big/"
            ),
            "https://example.com/leak/": html(),
            BASE + "big/": b"x" * (3 * MB),  # a 3 MB page is refused
        }
    )
    with pytest.raises(MirrorError, match="page cap"):
        run(site, tmp_path / "docs")
    assert not any("example.com" in c or "evil" in c for c in site.calls)


def test_the_page_cap_is_checked_on_the_declared_length_too(tmp_path: Path):
    big = Page(b"<html></html>", headers={"Content-Length": str(3 * MB)})
    with pytest.raises(MirrorError, match="page cap"):
        run(Site({BASE: big}), tmp_path / "docs")
    assert big.closed


def test_the_site_cap_stops_the_mirror(tmp_path: Path):
    site = Site({BASE: html("a/", "b/"), BASE + "a/": html(), BASE + "b/": html()})
    one = len(html("a/", "b/"))
    with pytest.raises(MirrorError, match="site cap"):
        run(site, tmp_path / "docs", max_total_bytes=one + 5)


class Redirect(Page):
    def __init__(self, location: str, status: int = 301):
        super().__init__(b"", status, {"Location": location})


def test_an_off_host_redirect_is_never_requested(tmp_path: Path):
    site = Site(
        {
            BASE: html("moved/", "loop/", "same/", "chain/"),
            BASE + "moved/": Redirect("https://example.com/landing"),
            BASE + "loop/": Redirect("/loop/"),
            BASE + "same/": Redirect("/target/"),
            BASE + "target/": html(),
            BASE + "chain/": Redirect("https://evil.example/x"),
        }
    )
    files = run(site, tmp_path / "docs")
    assert sorted(p.parent.name for p in files) == ["docs", "same"]  # saved under the linked path
    assert not any("example" in c for c in site.calls)  # never requested, not merely never saved
    assert all(kw.get("allow_redirects") is False for kw in site.kwargs)
    assert site.calls.count(BASE + "loop/") <= docs_mirror.MAX_REDIRECTS + 1


def test_paths_are_normalised_and_cannot_escape(tmp_path: Path):
    assert normalise("a/../b//c/?q=1#frag", BASE) == (BASE + "b/c/", Path("b/c/index.html"))
    assert normalise("x.html", BASE) == (BASE + "x.html", Path("x.html"))
    assert normalise("../../etc/passwd", BASE) == (BASE + "etc/passwd/", Path("etc/passwd/index.html"))
    assert normalise("%2e%2e/%2e%2e/secret/", BASE) == (BASE + "secret/", Path("secret/index.html"))
    assert normalise("a\\b/", BASE) is None
    assert normalise("es/", BASE) is None and normalise("pt-br/", BASE) is None
    assert normalise("a/b.1.html", BASE) is None and normalise("a/404.html", BASE) is None
    assert normalise("a/b.css", BASE) is None
    assert normalise("http://fastapi.tiangolo.com/a/", BASE) is None  # another scheme is another origin
    assert normalise("https://fastapi.tiangolo.com:444/a/", BASE) is None


def test_a_missing_base_page_is_an_error_and_other_misses_are_skipped(tmp_path: Path):
    with pytest.raises(MirrorError, match="base page"):
        run(Site({}), tmp_path / "docs")
    site = Site({BASE: html("gone/", "text/"), BASE + "text/": Page(b"plain", headers={"Content-Type": "text/plain"})})
    assert [p.name for p in run(site, tmp_path / "docs")] == ["index.html"]


def test_the_mirror_waits_between_requests_and_names_fastpilot_only(tmp_path: Path):
    slept: list[float] = []
    site = Site({BASE: html("a/"), BASE + "a/": html()})
    mirror(BASE, tmp_path / "docs", session=site, max_page_bytes=MB, max_total_bytes=MB, delay=0.25, sleep=slept.append)
    assert slept == [0.25]
    assert docs_mirror.make_session().headers["User-Agent"] == "FastPilot-corpus-refresh/1.0"
    assert "@" not in docs_mirror.USER_AGENT
