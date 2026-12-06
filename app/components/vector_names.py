"""The one place the index layout is named: vector names, chunker version and the settings fingerprint.

The indexer (``corpus.index``), the retriever and ``/health`` all read from here, so a name or a version is
never written twice. The backend image copies only ``app/``, which is why this lives here and not in
``corpus/``.

``index_settings`` is the fingerprint the corpus refresh records for every version (``report.json`` and
``index.json``) and the backend reports on ``/health``. It splits in two (founder, 6 Dec 2026: "Split the
list"):

* ``QUERY_COMPAT_FIELDS`` must match for the backend to query an index correctly (collection, dense model and
  dimension, sparse model, vector names). The server's updater, the evaluation's backends and the refresh's
  settings check compare these only, through ``query_compat``; a difference fails closed.
* ``PROVENANCE_FIELDS`` (chunker, Qdrant and FastEmbed versions) are recorded and never block. A refresh whose
  previous version differs only here takes the settings-migration path (the baseline is rescored).
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from app.config import Settings

DENSE = "text-dense"
SPARSE = "text-sparse"
# "2": the syntax-tree chunker of the corpus refresh (Task 1.1). The bootstrap corpus was built with "1".
CHUNKER_VERSION = "2"
UNKNOWN = "unknown"
QUERY_COMPAT_FIELDS: tuple[str, ...] = (
    "collection",
    "voyage_embed_model",
    "voyage_dimension",
    "sparse_model",
    "dense",
    "sparse",
)
PROVENANCE_FIELDS: tuple[str, ...] = ("chunker_version", "qdrant_version", "fastembed_version")


def fastembed_version() -> str:
    """The installed FastEmbed version (it computes the sparse vectors), or ``"unknown"``."""
    try:
        return version("fastembed")
    except PackageNotFoundError:
        return UNKNOWN


def index_settings(s: Settings, qdrant_version: str) -> dict[str, Any]:
    """The settings fingerprint of an index built (or served) with ``s`` on Qdrant ``qdrant_version``."""
    return {
        "collection": s.qdrant_collection,
        "voyage_embed_model": s.voyage_embed_model,
        "voyage_dimension": int(s.voyage_dimension),
        "sparse_model": s.sparse_model,
        "fastembed_version": fastembed_version(),
        "dense": DENSE,
        "sparse": SPARSE,
        "chunker_version": CHUNKER_VERSION,
        "qdrant_version": qdrant_version,
    }


def query_compat(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The query-compatibility subset of an ``index_settings`` dict; a missing field is ``None`` (never a match)."""
    return {name: settings.get(name) for name in QUERY_COMPAT_FIELDS}


def provenance_only_difference(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """True when ``old`` and ``new`` match in every query-compatibility field and differ in provenance only."""
    return query_compat(old) == query_compat(new) and dict(old) != dict(new)
