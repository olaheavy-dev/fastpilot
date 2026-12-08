"""Whole-site test against today's public FastAPI docs. Run with ``-m live``; never part of CI."""

from __future__ import annotations

import pytest

from corpus.config import RefreshConfig
from corpus.sources import docs_mirror
from corpus.stages import validate

pytestmark = pytest.mark.live


def test_whole_site_converts(tmp_path, capsys):
    cfg = RefreshConfig(work_dir=tmp_path, run_id="live")
    pages = docs_mirror.mirror(
        docs_mirror.DOCS_BASE_URL,
        tmp_path / "docs",
        session=docs_mirror.make_session(),
        max_page_bytes=cfg.max_page_mb * 1024 * 1024,
        max_total_bytes=cfg.max_site_mb * 1024 * 1024,
    )
    failures = validate._Failures()
    counts = validate._check_docs(cfg, tmp_path / "docs", None, failures)
    with capsys.disabled():
        print(f"live docs: mirrored={len(pages)} counts={counts} failures={failures.items}")
    assert counts["docs_pages"] >= 140
    assert not [f for f in failures.items if f["check"].startswith("must-exist")]  # every must-exist page present
    assert failures.items == []
