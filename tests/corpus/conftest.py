"""Shared paths for the corpus tests.

``fixtures/may/`` holds a handful of pages and files from May's corpus (the FastAPI docs and the
Full Stack FastAPI Template, both MIT-licensed upstream), raw and processed, plus four synthetic
GitHub threads written for the tests (invented users ``test-user-N``). No real thread text is
committed anywhere (``test_no_real_thread_text_in_fixtures``). Upstream licences: ``fixtures/NOTICE``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from corpus.schema import Version, parse_index
from corpus.store import FakeStore

FIXTURES = Path(__file__).parent / "fixtures"
MAY = FIXTURES / "may"


@pytest.fixture
def may() -> Path:
    return MAY


@pytest.fixture
def processed(may: Path) -> Path:
    return may / "processed"


@pytest.fixture
def bootstrap_version() -> Version:
    """The bootstrap entry of the shared ``index_v1.json`` fixture (``corpus-2026-05-14``)."""
    return parse_index((FIXTURES / "index_v1.json").read_bytes()).versions[0]


@pytest.fixture
def seed_store(bootstrap_version: Version) -> Callable[..., FakeStore]:
    """A ``FakeStore`` holding the bootstrap-shaped ``report.json`` and ``documents.jsonl`` fixtures.

    Pass ``report`` (a dict) or ``documents`` (bytes) to replace either file.
    """

    def make(report: dict | None = None, documents: bytes | None = None) -> FakeStore:
        store = FakeStore()
        body = json.dumps(report).encode() if report is not None else (FIXTURES / "bootstrap_report.json").read_bytes()
        store.put(f"corpus/{bootstrap_version.tag}/report.json", body)
        store.put(
            f"corpus/{bootstrap_version.tag}/documents.jsonl",
            documents if documents is not None else (FIXTURES / "bootstrap_documents.jsonl").read_bytes(),
        )
        return store

    return make
