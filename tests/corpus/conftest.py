"""Shared paths for the corpus tests.

``fixtures/may/`` holds a handful of pages and files from May's corpus (the FastAPI docs and the
Full Stack FastAPI Template, both MIT-licensed upstream), raw and processed, plus four synthetic
GitHub threads written for the tests (invented users ``test-user-N``). No real thread text is
committed anywhere (``test_no_real_thread_text_in_fixtures``). Upstream licences: ``fixtures/NOTICE``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
MAY = FIXTURES / "may"


@pytest.fixture
def may() -> Path:
    return MAY


@pytest.fixture
def processed(may: Path) -> Path:
    return may / "processed"
