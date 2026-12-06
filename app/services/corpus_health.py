"""What ``/health`` reports about the index: its settings fingerprint and the corpus version it holds.

* ``index_settings``: built from the running settings and Qdrant's own version (``GET /``), the same object the
  corpus refresh records. ``/health`` also reports its ``query_compat`` subset, the fields the server compares
  with a version's before installing it (founder, 6 Dec 2026: "Split the list"; provenance never blocks).
* ``corpus``: ``tag`` and ``checked_at`` come from ``status.json``, which the server's index updater writes
  (a read-only bind mount added with the updater in Part 5); ``points`` is the collection's point count from
  Qdrant, ``0`` when the collection is missing.

Degrade, don't crash (#36): Qdrant being unreachable, the collection missing or ``status.json`` absent never
makes ``/health`` fail. A missing collection is exactly the state the updater repairs, so the backend must
stay healthy and answer. Nothing here returns a key or a URL.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx

from app.components.vector_names import UNKNOWN, index_settings
from app.config import Settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 2.0


def _client(s: Settings) -> httpx.Client:
    """A short-lived client for the configured Qdrant. Looked up at call time so tests can replace it."""
    headers = {"api-key": s.qdrant_api_key} if s.qdrant_api_key else {}
    return httpx.Client(base_url=s.qdrant_url.rstrip("/"), headers=headers, timeout=TIMEOUT_SECONDS)


def qdrant_facts(s: Settings) -> tuple[str, int]:
    """``(Qdrant version, points in the collection)``; ``("unknown", 0)`` for whatever cannot be read."""
    if not s.qdrant_url:
        return UNKNOWN, 0
    qdrant_version, points = UNKNOWN, 0
    try:
        with _client(s) as client:
            try:
                qdrant_version = str(client.get("/").json().get("version") or UNKNOWN)
            except (httpx.HTTPError, ValueError, AttributeError):
                logger.warning("health: Qdrant version not readable")
            try:
                response = client.get(f"/collections/{s.qdrant_collection}")
                if response.status_code == 200:
                    points = int(response.json().get("result", {}).get("points_count") or 0)
            except (httpx.HTTPError, ValueError, AttributeError, TypeError):
                logger.warning("health: point count not readable")
    except Exception:  # noqa: BLE001 (a probe must never break /health, whatever the client raises)
        logger.warning("health: Qdrant not reachable")
    return qdrant_version, points


def read_status(path: str) -> dict[str, str | None]:
    """``{"tag", "checked_at"}`` from the updater's ``status.json``; both ``None`` when it is absent or unusable."""
    empty: dict[str, str | None] = {"tag": None, "checked_at": None}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty
    return {name: raw[name] if isinstance(raw.get(name), str) else None for name in empty}


def corpus_health(s: Settings) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(index_settings, corpus)`` for ``/health``."""
    qdrant_version, points = qdrant_facts(s)
    corpus = {**read_status(s.corpus_status_path), "points": points}
    return index_settings(s, qdrant_version), corpus
