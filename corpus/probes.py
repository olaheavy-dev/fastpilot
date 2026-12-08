"""Freshness probes (report only, never a gate): does retrieval return a page that just changed?

``make_probes`` turns the pages that changed since the last version (new or changed documentation pages, new
release notes) into a handful of questions, one per page, from the page's title. ``score`` asks each question
through ``retrieve`` (any function that returns the ``file_path`` of the top results for a question) and
records whether the page came back and at which rank. The result holds ``file_path`` and numbers only, never
the question or any page text, so it is safe in the notice and ``report.json``. A probe that keeps proving
useful is suggested as a golden-question candidate by the notice (founder's golden-set rule).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

DEFAULT_PROBES = 5
TOP_N = 10


def make_probes(changed_pages: list[dict[str, Any]], n: int = DEFAULT_PROBES) -> list[dict[str, str]]:
    """Up to ``n`` probes, ``{"file_path", "question"}``, from pages that have a ``file_path`` and a ``title``.

    Pages come in the caller's order (so a run is repeatable), one probe per ``file_path``.
    """
    probes: list[dict[str, str]] = []
    seen: set[str] = set()
    for page in changed_pages:
        path, title = page.get("file_path"), str(page.get("title") or "").strip()
        if not path or not title or path in seen:
            continue
        seen.add(path)
        probes.append({"file_path": str(path), "question": f"What does the FastAPI documentation say about {title}?"})
        if len(probes) >= n:
            break
    return probes


def score(probes: list[dict[str, str]], retrieve: Callable[[str], list[str]], top_n: int = TOP_N) -> dict[str, Any]:
    """``{"asked", "found", "results": [{"file_path", "found", "rank"}]}``; ``rank`` is 1-based or ``None``."""
    results = []
    for probe in probes:
        top = list(retrieve(probe["question"]))[:top_n]
        rank = top.index(probe["file_path"]) + 1 if probe["file_path"] in top else None
        results.append({"file_path": probe["file_path"], "found": rank is not None, "rank": rank})
    return {"asked": len(results), "found": sum(r["found"] for r in results), "results": results}
