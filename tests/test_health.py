"""``/health`` reports the index settings and the corpus it holds, and stays 200 whatever Qdrant says (#36)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.components import qdrant_hybrid_retriever, vector_names
from app.config import get_settings
from app.services import corpus_health
from tests.conftest import build_client

QDRANT_VERSION = "1.18.3"


def qdrant(monkeypatch, *, points: int | None = 3296, collection_missing: bool = False, down: bool = False):
    """Replace the HTTP client ``/health`` uses with a Qdrant that answers ``GET /`` and the collection."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if down:
            raise httpx.ConnectError("refused")
        if request.url.path == "/":
            return httpx.Response(200, json={"title": "qdrant - vector search engine", "version": QDRANT_VERSION})
        if collection_missing:
            return httpx.Response(404, json={"status": {"error": "Not found: Collection `x` doesn't exist!"}})
        return httpx.Response(200, json={"result": {"points_count": points}, "status": "ok"})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(corpus_health, "_client", lambda s: httpx.Client(base_url="http://qdrant", transport=transport))
    monkeypatch.setattr(get_settings(), "qdrant_url", "http://qdrant")
    return seen


@pytest.fixture
def status_file(tmp_path, monkeypatch):
    path = tmp_path / "status.json"
    monkeypatch.setattr(get_settings(), "corpus_status_path", str(path))
    return path


async def test_health_reports_index_settings(monkeypatch, status_file):
    qdrant(monkeypatch)
    async with build_client() as client:
        body = (await client.get("/health")).json()
    assert body["index_settings"] == vector_names.index_settings(get_settings(), QDRANT_VERSION)
    assert set(body["index_settings"]) == {
        "collection",
        "voyage_embed_model",
        "voyage_dimension",
        "sparse_model",
        "fastembed_version",
        "dense",
        "sparse",
        "chunker_version",
        "qdrant_version",
    }


async def test_health_reports_corpus_tag_and_points(monkeypatch, status_file):
    qdrant(monkeypatch, points=3296)
    async with build_client() as client:
        missing_file = (await client.get("/health")).json()["corpus"]
        status_file.write_text(
            json.dumps({"tag": "corpus-2026-12-06", "points": 1, "result": "ok", "checked_at": "2026-12-06T04:00:00Z"})
        )
        with_file = (await client.get("/health")).json()["corpus"]
    assert missing_file == {"tag": None, "points": 3296, "checked_at": None}
    # the tag and time come from the file; the points are Qdrant's own count, not the file's
    assert with_file == {"tag": "corpus-2026-12-06", "points": 3296, "checked_at": "2026-12-06T04:00:00Z"}


async def test_health_reports_zero_points_when_collection_missing(monkeypatch, status_file):
    """#36: a missing collection is what the updater repairs; the backend stays healthy and answers."""
    qdrant(monkeypatch, collection_missing=True)
    async with build_client() as client:
        response = await client.get("/health")
    body = response.json()
    assert response.status_code == 200 and body["status"] == "healthy"
    assert body["corpus"]["points"] == 0
    assert body["index_settings"]["qdrant_version"] == QDRANT_VERSION


async def test_health_stays_200_when_qdrant_is_down(monkeypatch, status_file):
    qdrant(monkeypatch, down=True)
    async with build_client() as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["corpus"]["points"] == 0
    assert response.json()["index_settings"]["qdrant_version"] == "unknown"


async def test_health_exposes_no_secrets(monkeypatch, status_file):
    qdrant(monkeypatch)
    monkeypatch.setattr(get_settings(), "qdrant_api_key", "secret-qdrant-key")
    monkeypatch.setattr(get_settings(), "voyage_api_key", "secret-voyage-key")
    async with build_client() as client:
        text = (await client.get("/health")).text
    assert "secret-" not in text and "http://qdrant" not in text


@pytest.mark.parametrize("content", ["not json", "[]", '{"tag": 5, "checked_at": null}'])
def test_unusable_status_file_means_no_tag(status_file, content):
    status_file.write_text(content)
    assert corpus_health.read_status(str(status_file)) == {"tag": None, "checked_at": None}


def test_no_qdrant_url_makes_no_request():
    settings = get_settings().model_copy(update={"qdrant_url": ""})
    assert corpus_health.qdrant_facts(settings) == ("unknown", 0)


@pytest.fixture
def fresh_shared_client():
    corpus_health._shared_client.cache_clear()
    yield
    corpus_health._shared_client.cache_clear()


def test_health_checks_reuse_one_qdrant_client(monkeypatch, fresh_shared_client):
    """A client per check is a likely contributor, not proven, to the backend's memory growth (#133)."""
    made = []
    connection_headers = []
    real_client = httpx.Client

    def answer(request: httpx.Request) -> httpx.Response:
        connection_headers.append(request.headers["connection"])
        body = {"version": "1.18.3"} if request.url.path == "/" else {"result": {"points_count": 4241}}
        return httpx.Response(200, json=body)

    def counting_client(**kwargs):
        made.append(kwargs["base_url"])
        return real_client(**kwargs, transport=httpx.MockTransport(answer))

    monkeypatch.setattr(corpus_health.httpx, "Client", counting_client)
    settings = get_settings().model_copy(update={"qdrant_url": "http://qdrant-reuse-test:6333"})

    assert [corpus_health.qdrant_facts(settings) for _ in range(3)] == [("1.18.3", 4241)] * 3
    assert made == ["http://qdrant-reuse-test:6333"]
    assert set(connection_headers) == {"close"}  # one client, but never a stale connection


def test_retriever_and_indexer_share_vector_names():
    from corpus import index

    assert (vector_names.DENSE, vector_names.SPARSE) == ("text-dense", "text-sparse")
    assert (index.DENSE_VECTOR_NAME, index.SPARSE_VECTOR_NAME) == (vector_names.DENSE, vector_names.SPARSE)
    # the retriever imports the names rather than spelling them
    assert qdrant_hybrid_retriever.DENSE is vector_names.DENSE
    assert qdrant_hybrid_retriever.SPARSE is vector_names.SPARSE
    source = open(qdrant_hybrid_retriever.__file__, encoding="utf-8").read()
    assert 'using="text-' not in source


async def test_health_reports_the_query_compatibility_subset(monkeypatch, status_file):
    """I3 (founder, 6 Dec 2026, "Split the list"): the updater compares ``query_compat`` only."""
    qdrant(monkeypatch)
    async with build_client() as client:
        body = (await client.get("/health")).json()
    assert body["query_compat"] == vector_names.query_compat(body["index_settings"])
    assert set(body["query_compat"]) == {
        "collection", "voyage_embed_model", "voyage_dimension", "sparse_model", "dense", "sparse"
    }


def test_the_fingerprint_splits_into_query_compat_and_provenance():
    from corpus.schema import INDEX_SETTINGS_FIELDS

    compat, provenance = set(vector_names.QUERY_COMPAT_FIELDS), set(vector_names.PROVENANCE_FIELDS)
    assert provenance == {"chunker_version", "qdrant_version", "fastembed_version"}
    assert not compat & provenance and compat | provenance == set(INDEX_SETTINGS_FIELDS)
    full = vector_names.index_settings(get_settings(), QDRANT_VERSION)
    assert vector_names.query_compat(full) == {name: full[name] for name in vector_names.QUERY_COMPAT_FIELDS}
    # a missing field never matches a present one
    assert vector_names.query_compat({}) != vector_names.query_compat(full)


def test_chunker_version_is_two():
    assert vector_names.CHUNKER_VERSION == "2"
