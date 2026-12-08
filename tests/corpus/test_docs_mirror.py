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


# --- an outage is not a removal (Codex review, PR #105) ---


class Flaky(Site):
    """A site whose pages answer a list of statuses in turn (the last one repeats); an exception is raised."""

    def __init__(self, pages: dict[str, bytes | Page], answers: dict[str, list]):
        super().__init__(pages)
        self.answers = answers

    def get(self, url: str, **kwargs):
        queue = self.answers.get(url)
        if queue:
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, BaseException):
                self.calls.append(url)
                raise answer
            if answer != 200:
                self.calls.append(url)
                return Page(b"Service down: secret page text", answer, url=url)
        return super().get(url, **kwargs)


@pytest.mark.parametrize("status", [500, 502, 503, 429])
def test_a_page_that_keeps_failing_with_a_server_or_rate_limit_error_fails_the_mirror(tmp_path: Path, status):
    site = Flaky({BASE: html("a/", "b/"), BASE + "a/": html(), BASE + "b/": html()}, {BASE + "b/": [status]})
    with pytest.raises(MirrorError, match="1 docs page") as raised:
        run(site, tmp_path / "docs")
    assert site.calls.count(BASE + "b/") == docs_mirror.MAX_ATTEMPTS  # retried before failing
    assert "secret" not in str(raised.value) and "b/" not in str(raised.value)  # a count, never a page or its text


@pytest.mark.parametrize("error", [ConnectionError("reset"), TimeoutError("slow")])
def test_a_page_that_keeps_failing_to_connect_fails_the_mirror(tmp_path: Path, error):
    import requests

    site = Flaky({BASE: html("a/"), BASE + "a/": html()}, {BASE + "a/": [error]})
    with pytest.raises(MirrorError, match="1 docs page"):
        run(site, tmp_path / "docs")
    flaky = Flaky({BASE: html("a/"), BASE + "a/": html()}, {BASE + "a/": [requests.ConnectionError("dns")]})
    with pytest.raises(MirrorError, match="1 docs page"):
        run(flaky, tmp_path / "docs2")


def test_every_failed_page_is_counted(tmp_path: Path):
    """Errors that are not outages (no retry, quick) do not stop the crawl: each is counted, the total is exact."""
    pages = {BASE: html("a/", "b/", "c/"), BASE + "a/": Page(b"", 403), BASE + "b/": html()}
    pages[BASE + "c/"] = Page(b"", 401)
    with pytest.raises(MirrorError, match="^2 docs pages") as raised:
        run(Site(pages), tmp_path / "docs")
    assert raised.value.stopped is False


def test_a_passing_outage_is_retried_and_the_page_is_kept(tmp_path: Path):
    slept: list[float] = []
    site = Flaky({BASE: html("a/"), BASE + "a/": html()}, {BASE + "a/": [503, 429, 200]})
    files = mirror(BASE, tmp_path / "docs", session=site, max_page_bytes=MB, max_total_bytes=MB, sleep=slept.append)
    assert sorted(p.relative_to(tmp_path / "docs").as_posix() for p in files) == ["a/index.html", "index.html"]
    assert slept == [0.1, *docs_mirror.RETRY_WAITS]  # the polite delay, then one wait before each retry


def test_a_retry_after_header_is_honoured_up_to_a_cap(tmp_path: Path):
    slept: list[float] = []
    first = Page(b"", 429, {"Retry-After": "7"})
    second = Page(b"", 429, {"Retry-After": "100000"})
    site = Site({BASE: html("a/"), BASE + "a/": html()})
    answers = [first, second]

    def get(url, **kwargs):
        site.calls.append(url)
        if url == BASE + "a/" and answers:
            return answers.pop(0)
        return Site.get(site, url, **kwargs)

    site.get = get
    mirror(BASE, tmp_path / "docs", session=site, max_page_bytes=MB, max_total_bytes=MB, sleep=slept.append)
    assert slept[1:] == [max(7.0, docs_mirror.RETRY_WAITS[0]), docs_mirror.MAX_RETRY_WAIT]
    assert first.closed and second.closed


@pytest.mark.parametrize("status", [404, 410])
def test_a_page_that_is_gone_is_left_out_and_the_mirror_continues(tmp_path: Path, status):
    site = Site({BASE: html("gone/", "a/"), BASE + "gone/": Page(b"", status), BASE + "a/": html()})
    files = run(site, tmp_path / "docs")
    assert sorted(p.relative_to(tmp_path / "docs").as_posix() for p in files) == ["a/index.html", "index.html"]
    assert site.calls.count(BASE + "gone/") == 1  # a missing page is not retried


def test_a_base_page_outage_is_retried_then_fails(tmp_path: Path):
    site = Flaky({BASE: html()}, {BASE: [503]})
    with pytest.raises(MirrorError, match="base page"):
        run(site, tmp_path / "docs")
    assert site.calls.count(BASE) == docs_mirror.MAX_ATTEMPTS


@pytest.mark.parametrize("status", [403, 400, 401, 451, 204])
def test_any_other_non_success_status_fails_the_mirror_without_a_retry(tmp_path: Path, status):
    """Only 404 and 410 mean "gone". A 403 (a blocked crawler) on every page must not read as removed pages."""
    site = Site({BASE: html("a/", "b/"), BASE + "a/": html(), BASE + "b/": Page(b"blocked: secret text", status)})
    with pytest.raises(MirrorError, match="1 docs page") as raised:
        run(site, tmp_path / "docs")
    assert site.calls.count(BASE + "b/") == 1  # not an outage: asking again would not help
    assert "secret" not in str(raised.value)


def test_a_blocked_base_page_fails_as_the_base_page(tmp_path: Path):
    with pytest.raises(MirrorError, match="base page"):
        run(Site({BASE: Page(b"", 403)}), tmp_path / "docs")


# --- fresh review: stop at the first outage; a dropped body is an outage too ---


def test_the_crawl_stops_at_the_first_page_that_keeps_having_an_outage(tmp_path: Path):
    """A hanging site must not cost three tries per queued page: the first lasting outage ends the mirror."""
    pages = {BASE: html("a/", "b/"), BASE + "a/": html(), BASE + "b/": html()}
    site = Flaky(pages, {BASE + "a/": [503], BASE + "b/": [503]})
    with pytest.raises(MirrorError, match="at least 1 docs page"):
        run(site, tmp_path / "docs")
    assert site.calls.count(BASE + "a/") == docs_mirror.MAX_ATTEMPTS
    assert site.calls.count(BASE + "b/") == 0  # never tried, let alone three times


def test_blocked_pages_before_the_outage_are_counted_too(tmp_path: Path):
    pages = {BASE: html("a/", "b/"), BASE + "a/": Page(b"", 403), BASE + "b/": html()}
    site = Flaky(pages, {BASE + "b/": [503]})
    with pytest.raises(MirrorError, match="at least 2 docs pages"):
        run(site, tmp_path / "docs")


class DroppingPage(Page):
    """A 200 whose body breaks off: the connection drops while reading."""

    def iter_content(self, size: int):
        import requests

        yield b"<html>"
        raise requests.exceptions.ChunkedEncodingError("connection dropped")


def test_a_body_that_breaks_off_is_retried_like_an_outage(tmp_path: Path):
    answers = [DroppingPage(b""), Page(html())]
    site = Site({BASE: html("a/")})

    def get(url, **kwargs):
        site.calls.append(url)
        return answers.pop(0) if url == BASE + "a/" else Site.get(site, url, **kwargs)

    site.get = get
    files = run(site, tmp_path / "docs")
    assert sorted(p.relative_to(tmp_path / "docs").as_posix() for p in files) == ["a/index.html", "index.html"]
    assert site.calls.count(BASE + "a/") == 2


def test_a_body_that_keeps_breaking_off_fails_the_mirror_as_unavailable(tmp_path: Path):
    site = Site({BASE: html("a/")})

    def get(url, **kwargs):
        site.calls.append(url)
        return DroppingPage(b"") if url == BASE + "a/" else Site.get(site, url, **kwargs)

    site.get = get
    with pytest.raises(docs_mirror.DocsUnavailable, match="at least 1 docs page"):
        run(site, tmp_path / "docs")
    assert site.calls.count(BASE + "a/") == docs_mirror.MAX_ATTEMPTS
