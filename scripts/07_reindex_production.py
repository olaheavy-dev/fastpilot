"""Build the clean production Qdrant collection (file_path + category + hybrid vectors).

Why this exists: the original ``week3_hybrid`` collection's per-chunk ``meta`` was
flattened to ``{category}`` by the week-3 category step (``set_payload`` with a whole
``meta`` dict *replaced* the original, wiping ``file_path``). The dense/sparse vectors
were fine, but the sources panel, the exact-file dogfood probes, and the Week-4
``expected_file_hit`` story all need ``file_path``.

This runs the hybrid pipeline in ``corpus.index`` (chunker version 2, Voyage-4-lite dense, Qdrant/BM25
sparse, ``text-dense``/``text-sparse`` named vectors) into a collection that it replaces. It attaches
``file_path`` and, with ``--category-map``, ``category`` to each document's meta *before* chunking, so
both reach every chunk.

This is not how production is recovered. Production (4,241 points, the old chunker) is restored from
its 23 Nov 2026 snapshot (see DEPLOY.md). Chunker version 2 gives about 3,296 points on May's data, so do
not rebuild the production collection with this script before Part 4 of the corpus refresh.

Usage (from repo root, with live QDRANT/VOYAGE keys in .env). ``--processed-dir`` is the folder that
holds ``fastapi-docs/``, ``fastapi-template/`` and ``github/`` (see ``corpus.build``); the script refuses
a folder that lacks any of them or holds no documents.
    uv run python scripts/07_reindex_production.py --processed-dir <dir> --test --collection fp_smoke
    uv run python scripts/07_reindex_production.py --processed-dir <dir> --full \\
        --category-map <path to category_map.json>
``--test`` takes 5 documents per source and needs an explicit ``--collection``, so it can never replace
the production collection. ``--category-map`` is a local data file (May's ``category_map.json``, not
committed); without it, only discussions carry a ``category`` (GitHub's own).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter, defaultdict
from pathlib import Path

import _bootstrap  # noqa: F401  (repo root on sys.path, telemetry off, OS trust store)
from haystack import Document

from app.config import get_settings
from corpus.build import load_documents
from corpus.index import build_index

NEW_COLLECTION = "rag_accelerator_capstone_final"
TEST_PER_SOURCE = 5


def _stratified_subset(docs: list[Document], per_source: int) -> list[Document]:
    counters: dict[str, int] = defaultdict(int)
    out: list[Document] = []
    for doc in docs:
        src = doc.meta.get("source", "unknown")
        if counters[src] < per_source:
            out.append(doc)
            counters[src] += 1
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Re-index the clean production collection.")
    ap.add_argument("--processed-dir", type=Path, required=True, help="Has fastapi-docs/, fastapi-template/, github/.")
    ap.add_argument("--category-map", type=Path, help="category_map.json, keyed by file_path (sets meta.category).")
    ap.add_argument("--full", action="store_true", help="Index every harmonized document.")
    ap.add_argument("--test", action="store_true", help=f"Stratified subset ({TEST_PER_SOURCE}/source).")
    ap.add_argument("--collection", help=f"Target Qdrant collection (default {NEW_COLLECTION}; required with --test).")
    args = ap.parse_args(argv)
    if not (args.full or args.test):
        ap.error("choose --full or --test")
    if args.test and not args.collection:
        ap.error("--test needs an explicit --collection (for example fp_smoke), so it cannot replace production")
    if args.test and args.collection == NEW_COLLECTION:
        ap.error(f"--test cannot target the production collection '{NEW_COLLECTION}'")
    collection = args.collection or NEW_COLLECTION

    catmap: dict = {}
    if args.category_map:
        catmap = json.loads(args.category_map.read_text()).get("files", {})

    try:
        docs = load_documents(args.processed_dir, require_all_sources=True)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Refusing to index: {exc}", file=sys.stderr)
        return 2
    if args.test:
        docs = _stratified_subset(docs, TEST_PER_SOURCE)

    cat_hits = 0
    for doc in docs:
        entry = catmap.get(doc.meta["file_path"])
        if entry and entry.get("category"):
            doc.meta["category"] = entry["category"]
            cat_hits += 1

    print(f"Documents: {len(docs)}  |  file_path set: {len(docs)}  |  category matched: {cat_hits}")
    counts = Counter(d.meta.get("source", "?") for d in docs)
    print("By source:", dict(counts))

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = get_settings()
    points = build_index(
        docs,
        qdrant_url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
        collection=collection,
    )

    print("=" * 70)
    print(f"  Indexed '{collection}': {points} points")
    print(f"  meta on every chunk: file_path + source; category on {cat_hits} mapped documents")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
