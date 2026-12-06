"""The one place the index layout is named: vector names, chunker version and the settings fingerprint.

The indexer (``corpus.index``), the retriever and ``/health`` all read from here, so a name or a version is
never written twice. The backend image copies only ``app/``, which is why this lives here and not in
``corpus/``.

``index_settings`` is the fingerprint the corpus refresh records for every version (``report.json`` and
``index.json``) and the backend reports on ``/health``. The server installs a version only when its
fingerprint equals the one the running backend reports.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Any

from app.config import Settings

DENSE = "text-dense"
SPARSE = "text-sparse"
# "2": the syntax-tree chunker of the corpus refresh (Task 1.1). The bootstrap corpus was built with "1".
CHUNKER_VERSION = "2"
UNKNOWN = "unknown"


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
