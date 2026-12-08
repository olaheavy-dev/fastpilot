"""Mirror the English FastAPI docs as raw HTML, politely and safely.

``mirror`` crawls from the base page and follows only links that stay on the base URL's host. It:

* normalises every path (no query, no fragment, no ``..``; ``a/b/`` and ``a/b`` both become ``a/b/index.html``),
* skips translated copies (``es/``, ``pt/``, ``zh-hant/`` ...), ``.1.html`` duplicates, ``404.html`` and
  anything that is not an HTML page,
* refuses a page over ``max_page_bytes`` and stops when the site passes ``max_total_bytes`` (both raise
  ``MirrorError``), reading each body in chunks so a huge page is never held whole,
* waits ``delay`` seconds between requests and sends a fixed user agent that names FastPilot only,
* tells a failure from a missing page. Only 404 and 410 mean the page is gone; it is left out. A page that
  answers a server error (5xx), a rate limit (429) or cannot be reached is asked again (``MAX_ATTEMPTS`` in all,
  waiting ``RETRY_WAITS`` or the server's ``Retry-After``, at most ``MAX_RETRY_WAIT``); a connection dropped
  while the body is read is an outage too. A page whose outage lasts through every try stops the crawl at once
  with ``DocsUnavailable`` (a ``MirrorError``, "at least N" pages), so a hanging site is not asked about every
  queued page. Any other answer that is not 200 (403 and other 4xx, 204) is not retried; such pages are
  counted, and the mirror raises ``DocsUnavailable`` with the number once the crawl ends. A redirect that
  leaves the host, loops or has too many hops is not a docs page and is left out. Without this, a failure
  would read as removed pages to ``check-changes`` and the docs count check, and an incomplete corpus could
  be published.

The page text is never printed or put in an error message.
"""

from __future__ import annotations

import posixpath
import re
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

DOCS_BASE_URL = "https://fastapi.tiangolo.com/"
USER_AGENT = "FastPilot-corpus-refresh/1.0"
LANGUAGE_DIR = re.compile(r"^[a-z]{2}(-[a-z]+)?$")  # translated copies of the docs (es/, pt/, zh-hant/)
SKIP_FILES = frozenset({"404.html"})
_ASSET_DIRS = frozenset({"assets", "css", "js", "img", "search"})
_HREF = re.compile(r"""href\s*=\s*["']([^"'#?][^"']*)["']""", re.IGNORECASE)
_TIMEOUT_SECONDS = 30
_CHUNK = 64 * 1024
MAX_REDIRECTS = 5
RETRY_WAITS = (2.0, 5.0)  # seconds before the second and the third try of a page that had an outage
MAX_ATTEMPTS = len(RETRY_WAITS) + 1
MAX_RETRY_WAIT = 60.0  # a longer Retry-After is cut to this
GONE_STATUSES = frozenset({404, 410})  # the only answers that mean "this page is gone"


class MirrorError(RuntimeError):
    """The docs mirror failed or hit a safety cap. The message never holds page text."""


class DocsUnavailable(MirrorError):
    """Docs pages failed (not 404 or 410, after the retries); ``pages`` is how many (never which, never their text).

    ``stopped`` means the crawl ended at a lasting outage, so more pages may have failed: the count is a minimum.
    """

    def __init__(self, pages: int, *, stopped: bool = False) -> None:
        self.pages = pages
        self.stopped = stopped
        noun = "page" if pages == 1 else "pages"
        count = f"at least {pages}" if stopped else str(pages)
        super().__init__(
            f"{count} docs {noun} failed (an error other than 404 or 410, outages tried {MAX_ATTEMPTS} times); "
            "a partial mirror would read as removed pages"
        )


class _Unavailable(Exception):
    """A page still had a server error, a rate limit or a network error after ``MAX_ATTEMPTS`` tries."""


def make_session() -> Any:
    """A ``requests`` session with the FastPilot user agent (no personal details)."""
    import requests

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


def is_language_path(first_segment: str) -> bool:
    return bool(LANGUAGE_DIR.match(first_segment))


def normalise(url: str, base_url: str) -> tuple[str, Path] | None:
    """``(page URL, relative file path)`` for an English docs page on the base host, else ``None``.

    The file path is relative to the mirror folder and always ends in ``.html``.
    """
    base = urlsplit(base_url)
    parts = urlsplit(urljoin(base_url, url))
    if parts.scheme != base.scheme or parts.netloc != base.netloc or not parts.path.startswith(base.path):
        return None
    relative = unquote(parts.path[len(base.path) :])
    if "\\" in relative or "\x00" in relative:
        return None
    segments = [s for s in posixpath.normpath("/" + relative).split("/") if s]
    if ".." in segments or (segments and (is_language_path(segments[0]) or segments[0] in _ASSET_DIRS)):
        return None
    if segments and "." in segments[-1]:
        name = segments[-1]
        if not name.endswith(".html") or name.endswith(".1.html") or name in SKIP_FILES:
            return None
        file_path = Path(*segments)
    else:
        file_path = Path(*segments, "index.html")
    page_url = urljoin(base_url, "/".join(segments) + ("/" if segments and "." not in segments[-1] else ""))
    return page_url, file_path


def _read_capped(response: Any, cap: int) -> bytes:
    """The response body, refused as soon as it passes ``cap`` bytes."""
    declared = (getattr(response, "headers", None) or {}).get("Content-Length", "")
    if str(declared).isdigit() and int(declared) > cap:
        raise MirrorError("a page is larger than the page cap")
    body = bytearray()
    for chunk in response.iter_content(_CHUNK):
        body.extend(chunk)
        if len(body) > cap:
            raise MirrorError("a page is larger than the page cap")
    return bytes(body)


def _get(session: Any, url: str, base_url: str) -> Any:
    """GET ``url``, following redirects by hand: a hop that leaves the host is never requested.

    Returns the final response, or ``None`` when a redirect goes off the host, loops or has too many hops.
    """
    for _ in range(MAX_REDIRECTS + 1):
        response = session.get(url, timeout=_TIMEOUT_SECONDS, stream=True, allow_redirects=False)
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        location = (getattr(response, "headers", None) or {}).get("Location", "")
        response.close()
        target = normalise(urljoin(url, location), base_url) if location else None
        if target is None:
            return None
        url = target[0]
    return None


def _is_outage(status: int) -> bool:
    return status == 429 or 500 <= status < 600


def _retry_after(response: Any) -> float:
    """The server's ``Retry-After`` in seconds (0 when absent or a date), at most ``MAX_RETRY_WAIT``."""
    value = str((getattr(response, "headers", None) or {}).get("Retry-After", "")).strip()
    return min(float(value), MAX_RETRY_WAIT) if value.isdigit() else 0.0


def _fetch_page(
    session: Any, url: str, base_url: str, max_page_bytes: int, sleep: Callable[[float], None]
) -> tuple[int, bytes | None] | None:
    """``(status, body)`` for ``url``, asked again after an outage. ``None`` when a redirect is refused.

    The body is ``None`` unless the status is 200 and the page is HTML. An outage is a 5xx, a 429 or a network
    error (an ``OSError``; ``requests``' errors are ``OSError`` too), including one while the body is read, such
    as a connection dropped mid-body. Raises ``_Unavailable`` when every try had one. A page over the page cap
    raises ``MirrorError`` at once.
    """
    for wait in (*RETRY_WAITS, None):
        pause = 0.0
        response = None
        try:
            response = _get(session, url, base_url)
            if response is None:
                return None
            status = response.status_code
            if not _is_outage(status):
                if status != 200:
                    return status, None
                content_type = str((getattr(response, "headers", None) or {}).get("Content-Type", "html"))
                if "html" not in content_type.lower():
                    return status, None
                return status, _read_capped(response, max_page_bytes)
            pause = _retry_after(response)
        except OSError:
            pass
        finally:
            if response is not None:
                response.close()
        if wait is None:
            raise _Unavailable
        sleep(max(wait, pause))
    raise AssertionError("unreachable")  # pragma: no cover


def mirror(
    base_url: str,
    dest: Path,
    *,
    session: Any,
    max_page_bytes: int,
    max_total_bytes: int,
    delay: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Path]:
    """Download the English pages reachable from ``base_url`` into ``dest``; return the files written."""
    start = normalise(base_url, base_url)
    if start is None:
        raise MirrorError("the base URL is not a docs page")
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    queue: deque[tuple[str, Path]] = deque([start])
    seen = {start[0]}
    written: list[Path] = []
    total = 0
    unavailable = 0  # pages that failed (not 404 or 410): counted, then the mirror fails
    while queue:
        url, rel = queue.popleft()
        is_base = not written and url == start[0]
        if written:
            sleep(delay)
        try:
            fetched = _fetch_page(session, url, base_url, max_page_bytes, sleep)
        except _Unavailable:
            if is_base:
                raise MirrorError("the base page did not load") from None
            # A lasting outage: stop here rather than try every queued page three times against a struggling site.
            raise DocsUnavailable(unavailable + 1, stopped=True) from None
        status, body = fetched if fetched is not None else (None, None)
        if status != 200 and is_base:
            raise MirrorError("the base page did not load")
        if status is not None and status != 200 and status not in GONE_STATUSES:
            unavailable += 1  # a 403 or another error is not a removed page
        if body is None:
            continue
        total += len(body)
        if total > max_total_bytes:
            raise MirrorError("the docs site is larger than the site cap")
        target = (dest / rel).resolve()
        if root not in target.parents:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        written.append(target)
        for href in _HREF.findall(body.decode("utf-8", errors="replace")):
            found = normalise(urljoin(url, href), base_url)
            if found is not None and found[0] not in seen:
                seen.add(found[0])
                queue.append(found)
    if unavailable:
        raise DocsUnavailable(unavailable)
    return sorted(written)
