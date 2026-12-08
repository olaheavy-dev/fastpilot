"""``/query`` metadata the evaluation reads: ``fallback_used`` (which model answered) and ``collection``."""

from __future__ import annotations

import pytest

from app.config import get_settings
from app.services.rag_pipeline import ProductionRAGPipeline
from tests.conftest import build_client
from tests.test_pipeline import ScriptedGenerator, _FakeHaystackPipeline


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _instant(_seconds):
        return None

    monkeypatch.setattr("app.services.rag_pipeline.asyncio.sleep", _instant)


def _real_pipeline(primary):
    return ProductionRAGPipeline(
        pipeline=_FakeHaystackPipeline(), generator=primary, fallback_generator=ScriptedGenerator(["lite answer [1]"])
    )


async def test_query_metadata_reports_fallback_used():
    primary = ScriptedGenerator([RuntimeError("429 rate limit exceeded")])
    async with build_client(rag=_real_pipeline(primary)) as client:
        body = (await client.post("/query", json={"query": "How do I add auth?", "use_cache": False})).json()
    assert body["answer"] == "lite answer [1]"
    assert body["metadata"]["fallback_used"] is True


async def test_query_metadata_says_the_primary_model_answered():
    async with build_client(rag=_real_pipeline(ScriptedGenerator(["primary answer [1]"]))) as client:
        body = (await client.post("/query", json={"query": "How do I add auth?", "use_cache": False})).json()
    assert body["metadata"]["fallback_used"] is False


async def test_a_later_query_does_not_inherit_the_fallback_flag():
    primary = ScriptedGenerator([RuntimeError("429 rate limit exceeded"), "primary answer [1]"])
    async with build_client(rag=_real_pipeline(primary)) as client:
        first = (await client.post("/query", json={"query": "How do I add auth?", "use_cache": False})).json()
        second = (await client.post("/query", json={"query": "How do I add auth again?", "use_cache": False})).json()
    assert first["metadata"]["fallback_used"] is True and second["metadata"]["fallback_used"] is False


async def test_query_metadata_names_the_collection_it_answered_from(api_client):
    body = (await api_client.post("/query", json={"query": "How do I add JWT auth?", "use_cache": False})).json()
    assert body["metadata"]["collection"] == get_settings().qdrant_collection
    assert body["metadata"]["fallback_used"] is False  # a fake pipeline never falls back


async def test_a_cache_hit_never_reports_a_fallback(api_client):
    q = {"query": "What does response_model do?"}
    await api_client.post("/query", json=q)
    hit = (await api_client.post("/query", json=q)).json()
    assert hit["metadata"]["cache_hit"] is True and hit["metadata"]["fallback_used"] is False
    assert hit["metadata"]["collection"] == get_settings().qdrant_collection
