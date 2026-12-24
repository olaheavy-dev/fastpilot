"""The golden set: public form (ids, questions, sources), the loader, the strip script and the parity delta.

Tests use a synthetic ``golden_full`` fixture; no real thread text is committed. When the founder's private
files are present locally (``FASTPILOT_GOLDEN_FULL``, ``FASTPILOT_MAY_CORPUS_DIR``), extra tests check the
committed file against them, and skip otherwise.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

from evaluations import golden
from evaluations.parity import NOT_COMPARABLE, baseline_delta

REPO = Path(__file__).resolve().parents[1]
PUBLIC = REPO / "evaluations" / "golden_dataset.json"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
# A GitHub handle (`@name`), a byline ("by Name", "Accepted Answer by") or an attributed date ("name (2021-06-15)").
USERNAME_PATTERNS = [
    re.compile(r"@[A-Za-z0-9][A-Za-z0-9-]*"),
    re.compile(r"\bAccepted Answer by\b", re.IGNORECASE),
    re.compile(r"\bby\s+[A-Z][\w-]+"),
    re.compile(r"\bSource:", re.IGNORECASE),
    re.compile(r"[\w-]+\s*\(\d{4}-\d{2}-\d{2}\)"),
]

DOC_HASHES = {
    "github_issue::101": "a" * 64,
    "official_docs::tutorial/widgets/index.md": "b" * 64,
    "compose.yml": "c" * 64,
}


def _full_doc() -> dict:
    """Two synthetic questions in the full (private) shape: reference contexts carry the text."""
    return {
        "metadata": {"methodology": "synthetic"},
        "questions": [
            {
                "question_id": "Q1",
                "user_input": "How do I declare a widget?",
                "reference_answer": "Declare it with the widget decorator.",
                "reference_contexts": [
                    {"content": "synthetic thread body one", "metadata": {"file_path": "github_issue::101"}},
                    {
                        "content": "synthetic doc body",
                        "metadata": {"file_path": "official_docs::tutorial/widgets/index.md"},
                    },
                    {"content": "synthetic thread body two", "metadata": {"file_path": "github_issue::101"}},
                ],
            },
            {
                "question_id": "Q2",
                "user_input": "Where is the template config?",
                "reference_answer": "In the compose file.",
                "reference_contexts": [{"content": "services: {}", "metadata": {"file_path": "compose.yml"}}],
            },
        ],
    }


@pytest.fixture
def golden_full(tmp_path: Path) -> Path:
    path = tmp_path / "golden_full.json"
    path.write_text(json.dumps(_full_doc()))
    return path


@pytest.fixture
def golden_public(tmp_path: Path, golden_full: Path) -> Path:
    path = tmp_path / "golden_public.json"
    path.write_text(json.dumps(golden.strip(json.loads(golden_full.read_text()), DOC_HASHES), indent=2))
    return path


# --- the committed public file -------------------------------------------------
def test_public_golden_has_12_questions_and_no_context_text() -> None:
    questions = json.loads(PUBLIC.read_text())["questions"]
    assert len(questions) == 12
    assert len({q["id"] for q in questions}) == 12
    for q in questions:
        assert set(q) == {"id", "question", "sources"}
        assert q["question"].strip()
        assert q["sources"]
        for s in q["sources"]:
            assert set(s) == {"file_path", "source_id", "content_sha256"}
            assert s["file_path"] and s["source_id"]
            assert HEX64.match(s["content_sha256"])
    text = PUBLIC.read_text()
    assert "reference_contexts" not in text and '"content"' not in text


def test_public_golden_has_no_reference_answers_or_usernames() -> None:
    text = PUBLIC.read_text()
    assert "reference_answer" not in text
    for pattern in USERNAME_PATTERNS:
        assert not pattern.search(text), f"public golden file matches {pattern.pattern}"


def test_username_patterns_catch_what_they_should() -> None:
    for sample in ("by @alice", "Accepted Answer by Alice", "Source: x", "bob (2021-06-15)", "answered by Alice"):
        assert any(p.search(sample) for p in USERNAME_PATTERNS), sample


def test_full_and_public_agree(golden_full: Path, golden_public: Path) -> None:
    full = golden.load(golden_public, golden_full)
    public = golden.load(golden_public, None)
    assert [q["id"] for q in full.questions] == [q["id"] for q in public.questions] == ["Q1", "Q2"]
    assert [q["question"] for q in full.questions] == [q["question"] for q in public.questions]
    assert golden.sources_by_question(full) == golden.sources_by_question(public)
    assert golden.reference_answers(full)["Q2"] == "In the compose file."


def test_reference_answers_need_the_full_file(golden_public: Path) -> None:
    with pytest.raises(RuntimeError, match="FASTPILOT_GOLDEN_FULL"):
        golden.reference_answers(golden.load(golden_public))


def test_the_full_file_gives_each_sources_passages_in_order(golden_full: Path, golden_public: Path) -> None:
    passages = golden.reference_passages(golden.load(golden_public, golden_full))
    assert passages["Q1"] == {
        "github_issue::101": ["synthetic thread body one", "synthetic thread body two"],
        "official_docs::tutorial/widgets/index.md": ["synthetic doc body"],
    }
    assert passages["Q2"] == {"compose.yml": ["services: {}"]}


def test_reference_passages_need_the_full_file(golden_public: Path) -> None:
    with pytest.raises(RuntimeError, match="FASTPILOT_GOLDEN_FULL"):
        golden.reference_passages(golden.load(golden_public))


def test_public_and_full_with_different_questions_are_refused(tmp_path: Path, golden_full: Path, golden_public: Path):
    doc = _full_doc()
    doc["questions"].pop()
    other = tmp_path / "other.json"
    other.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="different questions"):
        golden.load(golden_public, other)


def test_public_and_full_with_different_sources_are_refused(tmp_path: Path, golden_full: Path, golden_public: Path):
    """The private file is uploaded by hand, so a run can meet a public file that cites other sources."""
    doc = _full_doc()
    doc["questions"][1]["reference_contexts"][0]["metadata"]["file_path"] = "other.yml"
    other = tmp_path / "other.json"
    other.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="different sources.*Q2") as error:
        golden.load(golden_public, other)
    assert "Q1" not in str(error.value) and "services" not in str(error.value)


def test_edited_public_question_is_refused(tmp_path: Path, golden_full: Path, golden_public: Path):
    public = json.loads(golden_public.read_text())
    public["questions"][0]["question"] += " (edited)"
    edited = tmp_path / "edited_public.json"
    edited.write_text(json.dumps(public))
    with pytest.raises(ValueError, match="different questions"):
        golden.load(edited, golden_full)


def test_load_with_env_full(monkeypatch: pytest.MonkeyPatch, golden_full: Path, golden_public: Path) -> None:
    monkeypatch.setenv("FASTPILOT_GOLDEN_FULL", str(golden_full))
    assert golden.load_with_env_full(golden_public).answers is not None
    monkeypatch.delenv("FASTPILOT_GOLDEN_FULL")
    assert golden.load_with_env_full(golden_public).answers is None


def test_golden_sha_changes_with_any_reference_answer_edit(
    tmp_path: Path, golden_full: Path, golden_public: Path
) -> None:
    before_full = golden.load(golden_public, golden_full).sha256
    before_public = golden.load(golden_public).sha256
    assert before_full == hashlib.sha256(golden_full.read_bytes()).hexdigest()  # full file wins when given
    assert before_public == hashlib.sha256(golden_public.read_bytes()).hexdigest()
    assert before_full != before_public

    doc = _full_doc()
    doc["questions"][1]["reference_answer"] += " "
    edited_full = tmp_path / "edited_full.json"
    edited_full.write_text(json.dumps(doc))
    assert golden.load(golden_public, edited_full).sha256 != before_full

    public_doc = json.loads(golden_public.read_text())
    public_doc["questions"][0]["question"] += "?"
    edited_public = tmp_path / "edited_public.json"
    edited_public.write_text(json.dumps(public_doc))
    assert golden.load(edited_public).sha256 != before_public


# --- the stripped form ----------------------------------------------------------
def test_strip_keeps_ids_questions_and_document_hashes_only(golden_full: Path) -> None:
    stripped = golden.strip(json.loads(golden_full.read_text()), DOC_HASHES)
    q1, q2 = stripped["questions"]
    assert q1["id"] == "Q1" and q1["question"] == "How do I declare a widget?"
    assert [s["file_path"] for s in q1["sources"]] == ["github_issue::101", "official_docs::tutorial/widgets/index.md"]
    assert [s["source_id"] for s in q1["sources"]] == ["101", "tutorial/widgets/index.md"]
    assert q1["sources"][0]["content_sha256"] == "a" * 64
    assert q2["sources"][0]["source_id"] == "compose.yml"
    text = json.dumps(stripped)
    assert "synthetic" not in text and "reference_answer" not in text and "widget decorator" not in text


def test_strip_refuses_a_source_with_no_corpus_document(golden_full: Path) -> None:
    with pytest.raises(KeyError, match="compose.yml"):
        golden.strip(
            json.loads(golden_full.read_text()),
            {"github_issue::101": "a" * 64, "official_docs::tutorial/widgets/index.md": "b" * 64},
        )


def test_sources_by_question(golden_public: Path) -> None:
    g = golden.load(golden_public)
    assert golden.sources_by_question(g) == {
        "Q1": ["github_issue::101", "official_docs::tutorial/widgets/index.md"],
        "Q2": ["compose.yml"],
    }
    assert set(golden.by_id(g)) == {"Q1", "Q2"}


# --- the strip script -------------------------------------------------------------
def _strip_script():
    spec = importlib.util.spec_from_file_location("strip_golden", REPO / "scripts" / "strip_golden.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def synthetic_corpus(tmp_path: Path) -> Path:
    """A tiny processed folder: one official doc; the template and GitHub folders are present but empty."""
    root = tmp_path / "processed"
    (root / "fastapi-template").mkdir(parents=True)
    (root / "github").mkdir()
    (root / "fastapi-docs" / "tutorial" / "widgets").mkdir(parents=True)
    (root / "fastapi-docs" / "tutorial" / "widgets" / "index.md").write_text(
        "---\ntitle: Widgets\n---\nWidgets body.\n"
    )
    return root


def test_document_hashes_use_the_corpus_document_hash(synthetic_corpus: Path) -> None:
    hashes = _strip_script().document_hashes(synthetic_corpus)
    assert list(hashes) == ["official_docs::tutorial/widgets/index.md"]
    assert HEX64.match(next(iter(hashes.values())))


def test_strip_script_writes_then_checks(
    golden_full: Path, synthetic_corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    script = _strip_script()
    monkeypatch.setattr(script, "document_hashes", lambda _dir: DOC_HASHES)
    out = tmp_path / "out.json"
    base = ["--full", str(golden_full), "--corpus-dir", str(synthetic_corpus), "--out", str(out)]
    assert script.main(base) == 0
    assert script.main([*base, "--check"]) == 0
    out.write_text(out.read_text().replace("widget", "gadget"))
    assert script.main([*base, "--check"]) == 1
    assert "out of date" in capsys.readouterr().out
    out.unlink()
    assert script.main([*base, "--check"]) == 1


def test_strip_script_needs_both_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _strip_script()
    monkeypatch.delenv("FASTPILOT_GOLDEN_FULL", raising=False)
    monkeypatch.delenv("FASTPILOT_MAY_CORPUS_DIR", raising=False)
    with pytest.raises(SystemExit):
        script.main(["--out", str(tmp_path / "x.json")])


def _private_inputs() -> tuple[str, str]:
    full, corpus = os.environ.get("FASTPILOT_GOLDEN_FULL"), os.environ.get("FASTPILOT_MAY_CORPUS_DIR")
    if not full or not corpus or not Path(full).expanduser().exists() or not Path(corpus).expanduser().exists():
        pytest.skip("FASTPILOT_GOLDEN_FULL and FASTPILOT_MAY_CORPUS_DIR are not set; they are private")
    return full, corpus


def test_committed_public_file_matches_the_full_file_when_present() -> None:
    full, corpus = _private_inputs()
    assert _strip_script().main(["--full", full, "--corpus-dir", corpus, "--out", str(PUBLIC), "--check"]) == 0


def test_every_golden_source_hash_is_the_corpus_document_hash_when_present() -> None:
    _, corpus = _private_inputs()
    hashes = _strip_script().document_hashes(Path(corpus).expanduser())
    for q in json.loads(PUBLIC.read_text())["questions"]:
        for s in q["sources"]:
            assert hashes[s["file_path"]] == s["content_sha256"], (q["id"], s["file_path"])


# --- the parity baseline ---------------------------------------------------------
def test_baseline_delta_is_computed_for_the_same_judge() -> None:
    agg = {"faithfulness": 0.9, "answer_coverage": 0.95}
    base = {"faithfulness": 0.952, "answer_coverage": 0.941}
    assert baseline_delta(agg, base, "gemini-2.5-flash", "gemini-2.5-flash") == {
        "faithfulness": -0.052,
        "answer_coverage": 0.009,
    }


def test_baseline_delta_is_not_comparable_across_judges() -> None:
    agg = {"faithfulness": 0.9, "answer_coverage": 0.95}
    base = {"faithfulness": 0.952, "answer_coverage": 0.941}
    assert baseline_delta(agg, base, "gemini-2.5-flash", "gemini-3.8-flash") == {
        "faithfulness": NOT_COMPARABLE,
        "answer_coverage": NOT_COMPARABLE,
    }
    assert NOT_COMPARABLE == "not comparable (different judge)"


def test_document_hashes_refuse_a_folder_that_is_not_a_processed_corpus(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="not a processed corpus folder"):
        _strip_script().document_hashes(tmp_path)
