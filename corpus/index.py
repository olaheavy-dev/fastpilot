"""Write built documents to Qdrant as chunks with a dense and a sparse vector each.

The pipeline is four components in a line::

    chunker -> dense_embedder -> sparse_embedder -> writer

``chunker`` is the syntax-tree chunker (``corpus.chunkers``). ``dense_embedder`` is Voyage,
``sparse_embedder`` is FastEmbed (BM25), and ``writer`` replaces the target collection and stores
the chunks. There is no document cleaner: it would collapse whitespace and break Python indentation.

Safety rules:

- An empty document list is refused before Qdrant or Voyage is touched.
- The collection is dropped and created again only when the writer starts, after every chunk has
  both vectors. If Voyage or FastEmbed fails, the old collection is still there.
- The Voyage tokens are recorded batch by batch as Voyage answers (``_UsageRecorder``), so a failure on a
  later Voyage batch, in FastEmbed or in Qdrant still charges every batch Voyage was paid for.
- The collection layout is set here, not left to library defaults: named vectors ``text-dense``
  (cosine, dimension from settings) and ``text-sparse``. The app's retriever queries these names.

Models, dimension and the Voyage key come from ``app.config`` settings. The Qdrant address, key and
collection are arguments, because the caller chooses the target.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from haystack import Document, Pipeline, component
from haystack.components.writers import DocumentWriter
from haystack.utils import Secret
from haystack_integrations.components.embedders.fastembed import FastembedSparseDocumentEmbedder
from haystack_integrations.components.embedders.voyage_embedders import VoyageDocumentEmbedder
from haystack_integrations.document_stores.qdrant import QdrantDocumentStore
from qdrant_client import QdrantClient, models

from app.components.vector_names import DENSE, SPARSE
from app.config import get_settings
from corpus._network import configure_system_trust_store
from corpus.chunkers import ASTCodeChunkerComponent

logger = logging.getLogger(__name__)

DENSE_VECTOR_NAME = DENSE  # the names live in app/components/vector_names.py (one source)
SPARSE_VECTOR_NAME = SPARSE
SIMILARITY = "cosine"
QDRANT_TIMEOUT_SECONDS = 120  # the Voyage calls are slow; the store waits on the same connection
VOYAGE_KEY_VARIABLE = "VOYAGE_API_KEY"
_REAL_VOYAGE = VoyageDocumentEmbedder  # kept at import: tests replace the module name with fakes


def _qdrant_client(qdrant_url: str, api_key: str) -> Any:
    """A fresh Qdrant client; an empty key means "no key". Looked up at call time so tests can replace it."""
    return QdrantClient(url=qdrant_url, api_key=api_key or None, timeout=QDRANT_TIMEOUT_SECONDS)


def _replace_collection(client: Any, collection: str, dimension: int) -> None:
    """Drop ``collection`` if it exists and create it empty with the named vectors the app queries."""
    if client.collection_exists(collection):
        client.delete_collection(collection)
    client.create_collection(
        collection_name=collection,
        vectors_config={DENSE_VECTOR_NAME: models.VectorParams(size=dimension, distance=models.Distance.COSINE)},
        # FastEmbed's Qdrant/bm25 leaves the IDF part of BM25 to Qdrant; without the modifier every term
        # counts as if it were equally rare.
        sparse_vectors_config={SPARSE_VECTOR_NAME: models.SparseVectorParams(modifier=models.Modifier.IDF)},
    )


@component
class _ReplacingWriter:
    """Replaces the collection, then hands the chunks to a Haystack ``DocumentWriter``.

    Replacing here, not when the store is built, means the old collection survives a failure in
    the chunker or the embedders. An empty chunk list is refused, so a run never leaves the
    collection empty.
    """

    def __init__(self, writer: Any, replace_collection: Callable[[], None]) -> None:
        self.writer = writer
        self.replace_collection = replace_collection

    @component.output_types(documents_written=int)
    def run(self, documents: list[Document]) -> dict[str, int]:
        if not documents:
            raise ValueError("the chunker produced no chunks; refusing to replace the collection with nothing")
        self.replace_collection()
        return {"documents_written": self.writer.run(documents=documents)["documents_written"]}


class _CountingClient:
    """Wraps the Voyage client: each ``embed`` call that returns adds its ``total_tokens`` to ``usage``.

    Voyage bills each batch when it answers, so the count must grow batch by batch: a failure on a later batch
    must not lose the batches already billed.
    """

    def __init__(self, client: Any, usage: dict[str, int]) -> None:
        self._client = client
        self._usage = usage

    def embed(self, *args: Any, **kwargs: Any) -> Any:
        response = self._client.embed(*args, **kwargs)
        self._usage["embed_tokens"] = self._usage.get("embed_tokens", 0) + int(
            getattr(response, "total_tokens", 0) or 0
        )
        return response


@component
class _UsageRecorder:
    """Runs the dense embedder and keeps ``usage["embed_tokens"]`` current while it runs.

    Voyage is paid batch by batch. The pipeline's result exists only when every component succeeds, so reading
    the count from it would lose the tokens when a later Voyage batch, the sparse embedder or the writer fails.
    The count is kept per ``embed`` call on the embedder's client (``_CountingClient``). The real Voyage
    embedder must have one (``_require_counting_client`` refuses it otherwise); only a test fake without a client
    reports through its ``meta`` when it returns.
    """

    def __init__(self, embedder: Any, usage: dict[str, int] | None) -> None:
        self.embedder = embedder
        self.usage = usage

    @component.output_types(documents=list[Document], meta=dict)
    def run(self, documents: list[Document]) -> dict[str, Any]:
        spent: dict[str, int] = self.usage if self.usage is not None else {}
        spent["embed_tokens"] = 0  # this run's spend: the stage charges it once
        client = getattr(self.embedder, "client", None)
        counting = client is not None and hasattr(client, "embed")
        if counting:
            self.embedder.client = _CountingClient(client, spent)
        try:
            result = self.embedder.run(documents=documents)
        finally:
            if counting:
                self.embedder.client = client
        meta = result.get("meta") or {}
        if not counting:
            spent["embed_tokens"] = int(meta.get("total_tokens", 0) or 0)
        return {"documents": result["documents"], "meta": meta}


def _require_counting_client(embedder: Any) -> None:
    """Refuse a real Voyage embedder whose client cannot be counted per batch (say, after an integration rename).

    Without the client, a failure partway would charge 0 tokens again; this fails before anything is sent.
    """
    if isinstance(embedder, _REAL_VOYAGE) and not callable(getattr(getattr(embedder, "client", None), "embed", None)):
        raise RuntimeError("the Voyage embedder has no client.embed to count tokens per batch; check the integration")


def _voyage_key(settings: Any) -> str:
    key = getattr(settings, "voyage_api_key", "") or ""
    if not key.strip():
        raise RuntimeError(f"{VOYAGE_KEY_VARIABLE} is not set; it is needed to embed the chunks with Voyage")
    return key


def create_hybrid_pipeline(
    *,
    qdrant_url: str,
    api_key: str,
    collection: str,
    code_chunk_size: int = 2048,
    markdown_chunk_size: int = 3000,
    usage: dict[str, int] | None = None,
) -> tuple[Pipeline, dict[str, Any]]:
    """Build the indexing pipeline for ``collection``. Nothing is sent to Qdrant or Voyage here.

    When ``usage`` is given, the dense embedder keeps the Voyage tokens spent in ``usage["embed_tokens"]``,
    batch by batch, so the count is right even if a later batch or a later component fails.

    Raises ``RuntimeError`` when the Voyage key is missing, before any store or client is made.
    Returns the pipeline and a summary of its settings.
    """
    settings = get_settings()
    voyage_key = _voyage_key(settings)
    configure_system_trust_store()

    dimension = int(settings.voyage_dimension)
    store = QdrantDocumentStore(
        url=qdrant_url,
        api_key=Secret.from_token(api_key) if api_key else None,
        index=collection,
        embedding_dim=dimension,
        similarity=SIMILARITY,
        use_sparse_embeddings=True,
        recreate_index=False,  # _ReplacingWriter replaces the collection when writing starts
        return_embedding=True,
        wait_result_from_api=True,
        timeout=QDRANT_TIMEOUT_SECONDS,
    )

    def replace() -> None:
        _replace_collection(_qdrant_client(qdrant_url, api_key), collection, dimension)

    pipeline = Pipeline()
    pipeline.add_component(
        "chunker",
        ASTCodeChunkerComponent(code_chunk_size=code_chunk_size, markdown_chunk_size=markdown_chunk_size),
    )
    dense = VoyageDocumentEmbedder(
        model=settings.voyage_embed_model,
        output_dimension=dimension,
        api_key=Secret.from_token(voyage_key),
    )
    _require_counting_client(dense)
    pipeline.add_component("dense_embedder", _UsageRecorder(dense, usage))
    pipeline.add_component(
        "sparse_embedder",
        FastembedSparseDocumentEmbedder(model=settings.sparse_model, progress_bar=True),
    )
    pipeline.add_component("writer", _ReplacingWriter(DocumentWriter(document_store=store), replace))
    pipeline.connect("chunker.documents", "dense_embedder.documents")
    pipeline.connect("dense_embedder.documents", "sparse_embedder.documents")
    pipeline.connect("sparse_embedder.documents", "writer.documents")

    config = {
        "qdrant_url": qdrant_url,
        "voyage_model": settings.voyage_embed_model,
        "embedding_dimension": dimension,
        "sparse_model": settings.sparse_model,
        "collection_name": collection,
    }
    return pipeline, config


def _points_count(client: Any, collection: str) -> int:
    """The collection's point count as Qdrant reports it; 0 when Qdrant gives no number."""
    info = client.get_collection(collection)
    count = getattr(info, "points_count", None)
    try:
        return int(count) if count is not None else 0
    except (TypeError, ValueError):
        return 0


def build_index(
    documents: list[Document],
    *,
    qdrant_url: str,
    api_key: str,
    collection: str,
    usage: dict[str, int] | None = None,
) -> int:
    """Chunk, embed and write ``documents`` into ``collection``, replacing what it held.

    Refuses an empty list before Qdrant or Voyage is touched. Spends Voyage credit. Returns the
    collection's point count read back from Qdrant after writing. When ``usage`` is given, the Voyage tokens
    spent are stored in it as ``usage["embed_tokens"]`` (the refresh charges them to its budget), also when a
    later Voyage batch, the sparse embedder or the writer fails.
    """
    if not documents:
        raise ValueError(f"no documents to index; refusing to replace collection '{collection}' with nothing")

    pipeline, config = create_hybrid_pipeline(
        qdrant_url=qdrant_url, api_key=api_key, collection=collection, usage=usage
    )
    result = pipeline.run(data={"chunker": {"documents": documents}}, include_outputs_from={"dense_embedder"})
    reported = result.get("dense_embedder", {}).get("meta", {}).get("total_tokens")
    if usage is not None and reported is not None:  # the recorder has set it already; this keeps the two in step
        usage["embed_tokens"] = int(reported or 0)
    written = int(result.get("writer", {}).get("documents_written", 0))
    points = _points_count(_qdrant_client(qdrant_url, api_key), collection)

    logger.info(
        "Indexed %d chunks into '%s' (%d points); dense=%s (%dd), sparse=%s",
        written,
        collection,
        points,
        config["voyage_model"],
        config["embedding_dimension"],
        config["sparse_model"],
    )
    if written != points:
        logger.warning("Qdrant reports %d points but the writer wrote %d chunks", points, written)
    return points
