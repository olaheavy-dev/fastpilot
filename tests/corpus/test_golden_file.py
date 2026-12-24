"""``corpus.golden_file``: the private golden file is downloaded and checked before any paid call."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corpus import golden_file
from corpus.store import FakeStore
from evaluations import golden

MARKER = "MARKER-LEAK reference answer"


def full_file(*, change_first_question: bool = False, change_first_source: bool = False) -> bytes:
    """A synthetic full file for the real public questions."""
    questions = [
        {
            "question_id": q["id"],
            "question": q["question"],
            "reference_answer": MARKER,
            "reference_contexts": [
                {"content": MARKER, "metadata": {"file_path": s["file_path"]}} for s in q["sources"]
            ],
        }
        for q in golden.load().questions
    ]
    if change_first_question:
        questions[0]["question"] = MARKER
    if change_first_source:
        questions[0]["reference_contexts"][0]["metadata"]["file_path"] = MARKER
    return json.dumps({"questions": questions}).encode()


def run(store: FakeStore, dest: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(golden_file, "open_store", lambda: store)
    return golden_file.main(["--out", str(dest)])


def test_fetch_writes_a_file_the_loader_accepts(tmp_path: Path, monkeypatch, capsys):
    store, dest = FakeStore(), tmp_path / "new-folder" / "golden.json"
    store.put("eval/golden_full.json", full_file())
    assert run(store, dest, monkeypatch) == 0
    loaded = golden.load(full=dest)
    assert loaded.answers is not None and len(loaded.answers) == len(loaded.questions)
    out = capsys.readouterr()
    assert out.out == "golden file ready\n" and MARKER not in out.err


def test_missing_object_exits_1(tmp_path: Path, monkeypatch, capsys):
    dest = tmp_path / "golden.json"
    assert run(FakeStore(), dest, monkeypatch) == 1
    assert not dest.exists()
    assert "golden file failed: " in capsys.readouterr().err


@pytest.mark.parametrize("change", ["change_first_question", "change_first_source"])
def test_a_mismatched_file_exits_1_and_leaves_no_file(tmp_path: Path, monkeypatch, capsys, change):
    store, dest = FakeStore(), tmp_path / "golden.json"
    store.put("eval/golden_full.json", full_file(**{change: True}))
    assert run(store, dest, monkeypatch) == 1
    assert not dest.exists()
    assert "golden file failed: ValueError" in capsys.readouterr().err


def test_errors_print_the_type_only(tmp_path: Path, monkeypatch, capsys):
    store, dest = FakeStore(), tmp_path / "golden.json"
    store.put("eval/golden_full.json", MARKER.encode())  # not JSON
    assert run(store, dest, monkeypatch) == 1
    out = capsys.readouterr()
    assert "golden file failed: JSONDecodeError" in out.err
    assert "MARKER-LEAK" not in out.out + out.err
    assert not dest.exists()


def test_missing_keys_exit_1_without_a_traceback(tmp_path: Path, monkeypatch, capsys):
    for name in ("R2_ENDPOINT", "R2_READ_ACCESS_KEY_ID", "R2_READ_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert golden_file.main(["--out", str(tmp_path / "golden.json")]) == 1
    assert "golden file failed: RuntimeError" in capsys.readouterr().err
