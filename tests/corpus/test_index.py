"""The indexing pipeline (``corpus/index.py``), offline.

Voyage and FastEmbed are always fakes. Qdrant is either a fake or the client's in-memory mode
(``QdrantClient(":memory:")``), so nothing leaves the machine.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest
from haystack import Document, component
from haystack.dataclasses import SparseEmbedding
from haystack.utils import Secret
from haystack_integrations.document_stores.qdrant import QdrantDocumentStore
from haystack_integrations.document_stores.qdrant import document_store as store_module
from haystack_integrations.document_stores.qdrant.converters import DENSE_VECTORS_NAME, SPARSE_VECTORS_NAME
from qdrant_client import QdrantClient, models

import corpus.index as index

DIM = 8


@component
class FakeEmbedder:
    built: list[FakeEmbedder] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls = 0
        FakeEmbedder.built.append(self)

    @component.output_types(documents=list[Document])
    def run(self, documents: list[Document]):
        self.calls += 1
        return {"documents": documents}


@component
class FakeWriter:
    received: list[Document] = []

    def __init__(self, document_store):
        self.document_store = document_store

    @component.output_types(documents_written=int)
    def run(self, documents: list[Document]):
        FakeWriter.received = documents
        return {"documents_written": len(documents)}


class FakeStore:
    built: list[FakeStore] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        FakeStore.built.append(self)


class FakeClient:
    """Records what happens to the collection; reports a point count set by the test."""

    points_count: int | None = None
    events: list[tuple] = []
    built: list[dict] = []

    def __init__(self, url, api_key, **kwargs):
        FakeClient.built.append({"url": url, "api_key": api_key, **kwargs})

    def collection_exists(self, name):
        return True

    def delete_collection(self, name):
        FakeClient.events.append(("delete", name))

    def create_collection(self, **kwargs):
        FakeClient.events.append(("create", kwargs))

    def get_collection(self, name):
        count = len(FakeWriter.received) if FakeClient.points_count is None else FakeClient.points_count
        return SimpleNamespace(points_count=count)


def _settings(**overrides):
    values = {"voyage_embed_model": "voyage-test", "voyage_dimension": DIM, "sparse_model": "bm25-test"}
    values["voyage_api_key"] = "test-key"
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def offline(monkeypatch):
    FakeEmbedder.built, FakeStore.built, FakeWriter.received = [], [], []
    FakeClient.points_count, FakeClient.events, FakeClient.built = None, [], []
    monkeypatch.setattr(index, "get_settings", _settings)
    monkeypatch.setattr(index, "configure_system_trust_store", lambda: None)
    monkeypatch.setattr(index, "VoyageDocumentEmbedder", FakeEmbedder)
    monkeypatch.setattr(index, "FastembedSparseDocumentEmbedder", FakeEmbedder)
    monkeypatch.setattr(index, "QdrantDocumentStore", FakeStore)
    monkeypatch.setattr(index, "DocumentWriter", FakeWriter)
    monkeypatch.setattr(index, "QdrantClient", FakeClient)


def _two_docs():
    return [
        Document(content="# One\n\ntext", meta={"file_path": "official_docs::one"}),
        Document(content="x = 1\n", meta={"file_path": "backend/x.py", "language": "python"}),
    ]


def test_pipeline_starts_with_the_chunker_and_keeps_file_paths(offline):
    pipeline, config = index.create_hybrid_pipeline(qdrant_url="http://q", api_key="", collection="c")
    assert config == {
        "qdrant_url": "http://q",
        "voyage_model": "voyage-test",
        "embedding_dimension": DIM,
        "sparse_model": "bm25-test",
        "collection_name": "c",
    }
    chunker = pipeline.get_component("chunker")
    assert chunker.code_chunk_size == 2048 and chunker.markdown_chunk_size == 3000
    result = pipeline.run(data={"chunker": {"documents": _two_docs()}})
    assert result["writer"]["documents_written"] == 2
    assert [d.meta["file_path"] for d in FakeWriter.received] == ["official_docs::one", "backend/x.py"]
    assert [d.meta["chunk_method"] for d in FakeWriter.received] == ["ast_md_logical", "ast_code"]


def test_components_run_in_a_straight_line(offline):
    pipeline, _ = index.create_hybrid_pipeline(qdrant_url="http://q", api_key="", collection="c")
    assert sorted(pipeline.graph.nodes) == ["chunker", "dense_embedder", "sparse_embedder", "writer"]
    assert sorted((a, b) for a, b, _ in pipeline.graph.edges) == [
        ("chunker", "dense_embedder"),
        ("dense_embedder", "sparse_embedder"),
        ("sparse_embedder", "writer"),
    ]


def test_building_the_pipeline_touches_no_collection(offline):
    index.create_hybrid_pipeline(qdrant_url="http://q", api_key="k", collection="c")
    assert FakeClient.built == [] and FakeClient.events == []


def test_the_collection_is_replaced_only_when_writing_starts(offline):
    pipeline, _ = index.create_hybrid_pipeline(qdrant_url="http://q", api_key="k", collection="c")
    dense = FakeEmbedder.built[0]

    def failing_embed(documents):
        raise RuntimeError("voyage down")

    dense.run = failing_embed
    with pytest.raises(Exception, match="voyage down"):
        pipeline.run(data={"chunker": {"documents": _two_docs()}})
    assert FakeClient.events == []  # the old collection was not touched


def test_the_collection_layout_is_explicit(offline):
    pipeline, _ = index.create_hybrid_pipeline(qdrant_url="http://q", api_key="k", collection="c")
    pipeline.run(data={"chunker": {"documents": _two_docs()}})
    (delete, create) = FakeClient.events
    assert delete == ("delete", "c")
    kwargs = create[1]
    assert kwargs["collection_name"] == "c"
    dense = kwargs["vectors_config"]["text-dense"]
    assert dense.size == DIM and dense.distance.value == "Cosine"
    assert set(kwargs["sparse_vectors_config"]) == {"text-sparse"}
    assert kwargs["sparse_vectors_config"]["text-sparse"].modifier == models.Modifier.IDF  # Qdrant/bm25 needs it


def test_our_vector_names_match_the_haystack_integration():
    assert (index.DENSE_VECTOR_NAME, index.SPARSE_VECTOR_NAME) == (DENSE_VECTORS_NAME, SPARSE_VECTORS_NAME)


def test_the_store_and_embedders_get_settings_values(offline):
    index.create_hybrid_pipeline(qdrant_url="http://q", api_key="k", collection="c")
    (store,) = FakeStore.built
    kw = store.kwargs
    assert kw["url"] == "http://q" and kw["index"] == "c" and kw["embedding_dim"] == DIM
    assert kw["similarity"] == "cosine" and kw["use_sparse_embeddings"] is True
    assert kw["recreate_index"] is False  # the writer replaces the collection instead
    assert kw["wait_result_from_api"] is True and kw["return_embedding"] is True and kw["timeout"] == 120
    assert isinstance(kw["api_key"], Secret) and kw["api_key"].resolve_value() == "k"
    dense, sparse = FakeEmbedder.built
    assert dense.kwargs["model"] == "voyage-test" and dense.kwargs["output_dimension"] == DIM
    assert dense.kwargs["api_key"].resolve_value() == "test-key"  # read through settings
    assert sparse.kwargs == {"model": "bm25-test", "progress_bar": True}


def test_an_empty_qdrant_key_means_no_key(offline):
    index.build_index(_two_docs(), qdrant_url="http://q", api_key="", collection="c")
    assert FakeStore.built[0].kwargs["api_key"] is None
    assert all(c["api_key"] is None for c in FakeClient.built)


def test_build_index_returns_the_point_count_and_logs_a_summary(offline, caplog):
    docs = [Document(content="a = 1\n", meta={"language": "python"}), Document(content="Some prose.")]
    with caplog.at_level(logging.INFO, logger="corpus.index"):
        assert index.build_index(docs, qdrant_url="http://q", api_key="k", collection="c") == 2
    assert "Indexed 2 chunks into 'c' (2 points); dense=voyage-test (8d), sparse=bm25-test" in caplog.text


def test_build_index_returns_qdrants_count_not_the_writers(offline, caplog):
    FakeClient.points_count = 5
    with caplog.at_level(logging.WARNING, logger="corpus.index"):
        assert index.build_index(_two_docs(), qdrant_url="http://q", api_key="k", collection="c") == 5
    assert "Qdrant reports 5 points but the writer wrote 2 chunks" in caplog.text


@pytest.mark.parametrize("reported", [None, "not a number"])
def test_a_missing_point_count_reads_as_zero(offline, monkeypatch, reported):
    monkeypatch.setattr(FakeClient, "get_collection", lambda self, name: SimpleNamespace(points_count=reported))
    assert index.build_index(_two_docs(), qdrant_url="http://q", api_key="k", collection="c") == 0


def test_a_missing_voyage_key_stops_before_anything_is_built(offline, monkeypatch):
    monkeypatch.setattr(index, "get_settings", lambda: _settings(voyage_api_key=""))
    with pytest.raises(RuntimeError, match="VOYAGE_API_KEY"):
        index.create_hybrid_pipeline(qdrant_url="http://q", api_key="", collection="c")
    assert FakeStore.built == [] and FakeEmbedder.built == []


def test_an_empty_document_list_is_refused_before_anything_is_touched(offline, monkeypatch):
    def no_settings():
        raise AssertionError("settings read")

    monkeypatch.setattr(index, "get_settings", no_settings)
    with pytest.raises(ValueError, match="no documents"):
        index.build_index([], qdrant_url="http://q", api_key="k", collection="c")
    assert FakeStore.built == [] and FakeEmbedder.built == [] and FakeClient.built == []


def test_documents_with_no_text_never_empty_the_collection(offline):
    blank = [Document(content="   \n", meta={"file_path": "a.md"})]
    with pytest.raises(Exception, match="no chunks"):
        index.build_index(blank, qdrant_url="http://q", api_key="k", collection="c")
    assert FakeClient.events == []


# --- end to end against Qdrant's in-memory mode (real store, real writer, fake embedders) ---


@component
class VectorEmbedder:
    """Gives each chunk a fixed dense vector, or a fixed sparse vector, so Qdrant can store it."""

    def __init__(self, **kwargs):
        self.sparse = "progress_bar" in kwargs

    @component.output_types(documents=list[Document])
    def run(self, documents: list[Document]):
        if self.sparse:
            sparse = SparseEmbedding(indices=[1, 4], values=[0.5, 0.25])
            return {"documents": [replace(d, sparse_embedding=sparse) for d in documents]}
        return {"documents": [replace(d, embedding=[0.1] * DIM) for d in documents]}


@pytest.fixture
def in_memory_qdrant(monkeypatch):
    """One shared in-memory Qdrant for the module's client and the Haystack store's client."""
    shared = QdrantClient(":memory:")
    monkeypatch.setattr(index, "get_settings", _settings)
    monkeypatch.setattr(index, "configure_system_trust_store", lambda: None)
    monkeypatch.setattr(index, "VoyageDocumentEmbedder", VectorEmbedder)
    monkeypatch.setattr(index, "FastembedSparseDocumentEmbedder", VectorEmbedder)
    monkeypatch.setattr(index, "QdrantClient", lambda **kwargs: shared)
    monkeypatch.setattr(store_module, "qdrant_client", SimpleNamespace(QdrantClient=lambda **kwargs: shared))
    yield shared
    shared.close()


def test_end_to_end_replaces_the_collection_with_named_vectors(in_memory_qdrant):
    in_memory_qdrant.create_collection(
        collection_name="c", vectors_config={"old": index.models.VectorParams(size=3, distance="Dot")}
    )
    points = index.build_index(_two_docs(), qdrant_url="http://q", api_key="", collection="c")
    assert points == 2
    info = in_memory_qdrant.get_collection("c")
    assert set(info.config.params.vectors) == {"text-dense"}
    assert info.config.params.vectors["text-dense"].size == DIM
    assert info.config.params.vectors["text-dense"].distance.value == "Cosine"
    assert set(info.config.params.sparse_vectors) == {"text-sparse"}
    assert info.config.params.sparse_vectors["text-sparse"].modifier == models.Modifier.IDF
    stored, _ = in_memory_qdrant.scroll("c", with_payload=True, with_vectors=True)
    assert {p.payload["meta"]["file_path"] for p in stored} == {"official_docs::one", "backend/x.py"}
    assert all(set(p.vector) == {"text-dense", "text-sparse"} for p in stored)


def test_the_real_store_class_is_the_one_used():
    assert index.QdrantDocumentStore is QdrantDocumentStore


# --- Voyage usage is kept when a later component fails (Codex review, PR #105) ---


@pytest.mark.parametrize("failing", ["sparse", "writer"])
def test_voyage_tokens_are_recorded_even_when_a_later_component_fails(offline, monkeypatch, failing):
    """Voyage has been paid once the dense embedder returns: a later failure must not lose the tokens."""

    @component
    class PaidEmbedder:
        def __init__(self, **kwargs):
            self.sparse = "progress_bar" in kwargs

        @component.output_types(documents=list[Document], meta=dict)
        def run(self, documents: list[Document]):
            if self.sparse:
                if failing == "sparse":
                    raise RuntimeError("fastembed down")
                return {"documents": documents}
            return {"documents": documents, "meta": {"total_tokens": 777}}

    @component
    class BrokenWriter:
        def __init__(self, document_store):
            pass

        @component.output_types(documents_written=int)
        def run(self, documents: list[Document]):
            raise RuntimeError("qdrant down")

    monkeypatch.setattr(index, "VoyageDocumentEmbedder", PaidEmbedder)
    monkeypatch.setattr(index, "FastembedSparseDocumentEmbedder", PaidEmbedder)
    if failing == "writer":
        monkeypatch.setattr(index, "DocumentWriter", BrokenWriter)
    usage: dict[str, int] = {}
    with pytest.raises(Exception, match="down"):
        index.build_index(_two_docs(), qdrant_url="http://q", api_key="k", collection="c", usage=usage)
    assert usage == {"embed_tokens": 777}


def test_a_successful_run_records_the_voyage_tokens_once(offline, monkeypatch):
    @component
    class PaidEmbedder:
        def __init__(self, **kwargs):
            pass

        @component.output_types(documents=list[Document], meta=dict)
        def run(self, documents: list[Document]):
            return {"documents": documents, "meta": {"total_tokens": 55}}

    monkeypatch.setattr(index, "VoyageDocumentEmbedder", PaidEmbedder)
    usage: dict[str, int] = {}
    index.build_index(_two_docs(), qdrant_url="http://q", api_key="k", collection="c", usage=usage)
    assert usage == {"embed_tokens": 55}


# --- a Voyage failure partway still charges the batches already billed (coordinator, PR #105) ---


class _BatchClient:
    """Stands in for ``voyageai.Client``: answers ``ok`` batches with 100 tokens each, then raises."""

    def __init__(self, ok: int):
        self.ok, self.calls = ok, 0

    def embed(self, texts, **kwargs):
        self.calls += 1
        if self.calls > self.ok:
            raise RuntimeError("voyage down")
        return SimpleNamespace(embeddings=[[0.1] * DIM for _ in texts], total_tokens=100)


def _real_voyage(batch_size: int, client: _BatchClient):
    from haystack_integrations.components.embedders.voyage_embedders import VoyageDocumentEmbedder

    embedder = VoyageDocumentEmbedder(
        model="voyage-test", api_key=Secret.from_token("test-key"), batch_size=batch_size, progress_bar=False
    )
    embedder.client = client
    return embedder


def test_a_voyage_failure_partway_charges_every_batch_already_returned():
    """Two batches; the second raises. The first batch was billed, so its tokens are recorded."""
    usage: dict[str, int] = {}
    client = _BatchClient(ok=1)
    recorder = index._UsageRecorder(_real_voyage(1, client), usage)
    with pytest.raises(RuntimeError, match="voyage down"):
        recorder.run(documents=_two_docs())
    assert usage == {"embed_tokens": 100}
    assert recorder.embedder.client is client  # the counting wrapper is removed again


def test_every_batch_is_counted_once_on_success():
    usage: dict[str, int] = {}
    recorder = index._UsageRecorder(_real_voyage(1, _BatchClient(ok=5)), usage)
    out = recorder.run(documents=_two_docs())
    assert usage == {"embed_tokens": 200} and out["meta"]["total_tokens"] == 200
    again = index._UsageRecorder(_real_voyage(1, _BatchClient(ok=5)), usage)
    again.run(documents=_two_docs()[:1])
    assert usage == {"embed_tokens": 100}  # each run reports its own spend; the stage charges it once


def test_a_real_voyage_embedder_without_a_client_is_refused_before_anything_is_sent(offline, monkeypatch):
    """If the integration renamed ``client``, per-batch counting would silently stop: refuse to build instead."""
    from haystack_integrations.components.embedders.voyage_embedders import VoyageDocumentEmbedder

    class Renamed(VoyageDocumentEmbedder):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.voyage_client = self.__dict__.pop("client")

    monkeypatch.setattr(index, "VoyageDocumentEmbedder", Renamed)
    with pytest.raises(RuntimeError, match="client"):
        index.create_hybrid_pipeline(qdrant_url="http://q", api_key="k", collection="c")
    assert FakeClient.built == [] and FakeClient.events == []


def test_the_real_voyage_embedder_is_counted_per_batch(offline, monkeypatch):
    from haystack_integrations.components.embedders.voyage_embedders import VoyageDocumentEmbedder

    monkeypatch.setattr(index, "VoyageDocumentEmbedder", VoyageDocumentEmbedder)
    pipeline, _ = index.create_hybrid_pipeline(qdrant_url="http://q", api_key="k", collection="c")
    assert hasattr(pipeline.get_component("dense_embedder").embedder.client, "embed")
