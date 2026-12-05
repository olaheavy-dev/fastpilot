"""scripts/07_reindex_production.py: reads a processed folder and calls ``corpus.index.build_index``.

``build_index`` is replaced by a recorder, so nothing calls Voyage or Qdrant.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROCESSED = Path(__file__).parent / "fixtures" / "may" / "processed"


@pytest.fixture
def script(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))  # the script does `import _bootstrap`
    spec = importlib.util.spec_from_file_location("reindex_script", ROOT / "scripts" / "07_reindex_production.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls: list[dict] = []

    def fake_build_index(documents, **kwargs):
        calls.append({"documents": documents, **kwargs})
        return 42

    monkeypatch.setattr(module, "build_index", fake_build_index)
    return module, calls


def test_full_indexes_every_document_and_attaches_the_category(script, tmp_path, capsys):
    module, calls = script
    category_map = tmp_path / "category_map.json"
    category_map.write_text(json.dumps({"files": {"backend/scripts/lint.sh": {"category": "ops"}}}))
    assert module.main(["--processed-dir", str(PROCESSED), "--category-map", str(category_map), "--full"]) == 0
    (call,) = calls
    assert call["collection"] == "rag_accelerator_capstone_final"
    docs = {d.meta["file_path"]: d for d in call["documents"]}
    assert len(docs) == 10 and docs["backend/scripts/lint.sh"].meta["category"] == "ops"
    assert "category" not in docs["backend/app/initial_data.py"].meta
    out = capsys.readouterr().out
    assert "Documents: 10" in out and "category matched: 1" in out and "42 points" in out


def test_test_mode_takes_a_few_documents_per_source(script):
    module, calls = script
    assert module.main(["--processed-dir", str(PROCESSED), "--test", "--collection", "fp_smoke"]) == 0
    (call,) = calls
    assert call["collection"] == "fp_smoke"
    per_source = {s: sum(d.meta["source"] == s for d in call["documents"]) for s in {"official_docs", "template_repo"}}
    assert per_source == {"official_docs": 4, "template_repo": 2}  # fewer than 5 of each in the fixtures


def test_one_of_full_or_test_is_required(script):
    module, _ = script
    with pytest.raises(SystemExit):
        module.main(["--processed-dir", str(PROCESSED)])


def test_test_mode_needs_an_explicit_collection(script):
    module, calls = script
    with pytest.raises(SystemExit):
        module.main(["--processed-dir", str(PROCESSED), "--test"])
    with pytest.raises(SystemExit):
        module.main(["--processed-dir", str(PROCESSED), "--test", "--collection", "rag_accelerator_capstone_final"])
    assert calls == []


def test_a_folder_without_every_source_is_refused(script, tmp_path, capsys):
    module, calls = script
    (tmp_path / "fastapi-docs").mkdir()  # e.g. the parent of processed/ passed by mistake
    assert module.main(["--processed-dir", str(tmp_path), "--full"]) == 2
    assert calls == [] and "missing fastapi-template/, github/" in capsys.readouterr().err


def test_a_folder_with_no_documents_is_refused(script, tmp_path, capsys):
    module, calls = script
    for name in ("fastapi-docs", "fastapi-template", "github"):
        (tmp_path / name).mkdir()
    assert module.main(["--processed-dir", str(tmp_path), "--full"]) == 2
    assert calls == [] and "holds no documents" in capsys.readouterr().err
