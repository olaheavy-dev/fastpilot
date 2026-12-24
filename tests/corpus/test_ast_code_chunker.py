"""The code-aware chunker (``corpus/chunkers/ast_code_chunker.py``).

Written against the behaviour spec for the corpus refresh, with the fixes it lists: exact source text
(byte offsets on UTF-8), recursive splitting until every chunk fits, per-chunk overlap, headings kept
with their text, ``markdown_chunk_size`` honoured, original spacing kept, an empty ``language`` falling
back to the file extension, ``.tsx`` parsed with the TSX grammar, and grammars loaded one by one.
"""

from __future__ import annotations

import logging
import re
import textwrap
from pathlib import Path

import pytest
from haystack import Document

import corpus.chunkers.ast_code_chunker as mod
from corpus.chunkers import ASTCodeChunker, ASTCodeChunkerComponent, create_ast_chunker

MAY_TEMPLATE = Path(__file__).parent / "fixtures" / "may" / "processed" / "fastapi-template"


def nonws(text: str) -> str:
    return re.sub(r"[ \t\n\r\f\v]", "", text)


def size(text: str) -> int:
    return len(nonws(text))


def md_size(text: str) -> int:
    """Markdown size: characters from the first to the last that is not whitespace (the module's rule)."""
    return len(text.strip())


def chunk(content: str, **meta) -> list[Document]:
    sizes = {k: meta.pop(k) for k in ("code_chunk_size", "markdown_chunk_size", "overlap_percentage") if k in meta}
    return ASTCodeChunker(**sizes).chunk_document(Document(content=content, meta=meta))


def texts(chunks: list[Document]) -> list[str]:
    """Chunk texts without the whitespace at their end (blank lines between chunks end the earlier one)."""
    return [c.content.rstrip() for c in chunks]


def assert_exact_cover(source: str, chunks: list[Document]) -> None:
    """Every chunk is a span of the source, in order, and together they hold all its non-whitespace text."""
    pos = 0
    for c in chunks:
        found = source.find(c.content, pos)
        assert found != -1, f"chunk is not an in-order substring of the source: {c.content[:60]!r}"
        pos = found + 1
    assert nonws("".join(texts(chunks))) == nonws(source)


# --- 1. Interface and metadata ------------------------------------------------------------------


def test_component_takes_and_returns_documents_and_keeps_metadata():
    comp = ASTCodeChunkerComponent(code_chunk_size=2048, markdown_chunk_size=3000)
    docs = [
        Document(content="# One\n\ntext", meta={"file_path": "official_docs::one", "source": "official_docs"}),
        Document(content="x = 1\n", meta={"file_path": "backend/x.py", "language": "python", "priority": 0.85}),
    ]
    out = comp.run(documents=docs)
    assert list(out) == ["documents"]
    md, code = out["documents"]
    assert md.content == "# One\n\ntext"
    assert md.meta["file_path"] == "official_docs::one" and md.meta["source"] == "official_docs"
    assert md.meta["chunk_method"] == "ast_md_logical"
    assert md.meta["detected_language"] == "markdown"
    assert md.meta["chunk_index"] == 0 and md.meta["original_doc_id"] == docs[0].id
    assert "target_size" not in md.meta and "overlap_pct" not in md.meta
    assert code.content == "x = 1\n"
    assert code.meta["file_path"] == "backend/x.py" and code.meta["priority"] == 0.85
    assert code.meta["chunk_method"] == "ast_code"
    assert code.meta["detected_language"] == "python"
    assert code.meta["target_size"] == 2048 and code.meta["overlap_pct"] == 0.1
    assert code.meta["original_doc_id"] == docs[1].id


def test_input_metadata_is_not_changed():
    doc = Document(content="a\nb", meta={"language": "shell"})
    ASTCodeChunker().chunk_document(doc)
    assert doc.meta == {"language": "shell"}


def test_factory_returns_the_component_and_keeps_input_order():
    comp = create_ast_chunker(code_chunk_size=500)
    assert isinstance(comp, ASTCodeChunkerComponent)
    out = comp.run(
        documents=[Document(content="# Title\n\nwords"), Document(content="echo hi", meta={"language": "shell"})]
    )
    assert [d.meta["chunk_method"] for d in out["documents"]] == ["ast_md_logical", "ast_code"]


@pytest.mark.parametrize(
    "kwargs",
    [{"code_chunk_size": 0}, {"markdown_chunk_size": 0}, {"overlap_percentage": 1.0}, {"overlap_percentage": -0.1}],
)
def test_bad_settings_are_refused(kwargs):
    with pytest.raises(ValueError):
        ASTCodeChunker(**kwargs)


# --- 2. Language detection -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({"language": "yaml"}, "yaml"),
        ({"language": "Python"}, "python"),
        ({"content_type": "code"}, "python"),
        ({"file_path": "x/app.TSX"}, "typescript"),
        ({"file_path": "x/app.ts"}, "typescript"),
        ({"file_path": "x/app.js"}, "javascript"),
        ({"file_path": "x/app.jsx"}, "javascript"),
        ({"file_path": "x/app.py"}, "python"),
        ({"file_path": "x/README.md"}, "markdown"),
        ({"file_path": "x/notes.txt"}, "text"),
        ({"file_path": "x/data.bin"}, None),
        ({"file_path": "official_docs::tutorial/first-steps"}, None),
        ({}, None),
        # Fixed: an empty language falls back to the file extension instead of counting as a code language.
        ({"language": "", "file_path": "backend/app/main.py"}, "python"),
        ({"language": "  ", "file_path": "frontend/README.md"}, "markdown"),
        ({"language": ""}, None),
    ],
)
def test_language_detection(meta, expected):
    assert mod.detect_language(meta) == expected


def test_no_language_goes_to_the_markdown_splitter():
    [only] = chunk("plain words")
    assert only.content == "plain words"
    assert only.meta["detected_language"] == "markdown"
    assert only.meta["chunk_method"] == "ast_md_logical"


def test_text_files_use_the_markdown_splitter_and_keep_their_language():
    [only] = chunk("some notes", file_path="x/notes.txt")
    assert only.meta["chunk_method"] == "ast_md_logical"
    assert only.meta["detected_language"] == "text"


def test_empty_language_with_a_python_path_is_split_by_the_syntax_tree():
    source = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
    chunks = chunk(source, language="", file_path="backend/x.py", code_chunk_size=15)
    assert texts(chunks) == ["def a():\n    return 1", "def b():\n    return 2"]
    assert chunks[0].meta["detected_language"] == "python"


# --- 3. Line splitter (no grammar) ---------------------------------------------------------------


def test_line_splitter_packs_lines_with_overlap():
    source = "\n".join(f"line_number_{i} = {i}" for i in range(200))
    chunks = chunk(source, language="shell", code_chunk_size=300)
    assert len(chunks) > 3
    assert all(c.meta["chunk_method"] == "ast_code" and c.meta["target_size"] == 300 for c in chunks)
    assert all(size(c.content) <= 300 for c in chunks)
    last_line_of_first = chunks[0].content.splitlines()[-1]
    assert chunks[1].content.splitlines()[0] == last_line_of_first
    assert [c.meta["chunk_index"] for c in chunks] == list(range(len(chunks)))
    assert chunks[-1].content.endswith("line_number_199 = 199")


def test_line_splitter_overlap_never_fills_a_chunk():
    # Was: 100 lines of 300 characters gave 95 near-identical chunks (overlap taken from the whole file).
    source = "\n".join(f"{i:03d}" + "x" * 297 for i in range(100))
    chunks = chunk(source, language="yaml", code_chunk_size=2048)
    assert all(size(c.content) <= 2048 for c in chunks)
    # 6 lines fit per chunk; each chunk adds at least 5 new lines.
    assert len(chunks) <= 20
    firsts = [c.content.splitlines()[0][:3] for c in chunks]
    assert len(set(firsts)) == len(firsts)
    assert chunks[-1].content.splitlines()[-1].startswith("099")


def test_line_splitter_with_no_overlap_covers_the_text_exactly():
    source = "\n".join(f"key_{i}: value_{i}" for i in range(50))
    chunks = chunk(source, language="yaml", code_chunk_size=60, overlap_percentage=0.0)
    assert_exact_cover(source, chunks)


def test_line_splitter_keeps_unknown_language_text_unchanged():
    assert texts(chunk("a\nb", language="cobol")) == ["a\nb"]
    assert texts(chunk("  indented:\n    - x\n", language="yaml")) == ["  indented:\n    - x"]


def test_whitespace_only_input_gives_no_chunks():
    assert chunk("   \n\t\n", language="shell") == []
    assert chunk("", language="python") == []
    assert chunk("\n\n", file_path="x/README.md") == []


def test_a_line_over_the_limit_is_cut_on_character_boundaries():
    source = "é" * 250 + "\nshort"
    chunks = chunk(source, language="shell", code_chunk_size=100, overlap_percentage=0.0)
    assert all(size(c.content) <= 100 for c in chunks)
    assert_exact_cover(source, chunks)


# --- 4. Syntax-tree splitting --------------------------------------------------------------------


JS = (
    "function alpha() { return 1; }\n"
    "function beta() { return 2; }\n"
    "function gamma() {\n" + "".join(f"  const v{i} = {i};\n" for i in range(60)) + "  return 3;\n}\n"
)


def test_javascript_is_split_by_function_and_every_chunk_fits():
    chunks = chunk(JS, language="javascript", code_chunk_size=300)
    assert chunks[0].content.startswith("function alpha()")
    assert "function beta()" in chunks[0].content
    assert "function gamma()" in chunks[1].content
    assert "return 3;" in chunks[-1].content
    assert all(c.meta["detected_language"] == "javascript" for c in chunks)
    assert all(size(c.content) <= 300 for c in chunks)
    assert_exact_cover(JS, chunks)


def test_a_split_definition_keeps_its_header_with_the_first_part_of_its_body():
    chunks = chunk(JS, language="javascript", code_chunk_size=120)
    gamma = next(c for c in chunks if "function gamma()" in c.content)
    assert "const v0 = 0;" in gamma.content  # not a tiny "function / gamma / ()" chunk
    assert all(size(c.content) <= 120 for c in chunks)
    # The tail of gamma does not share a chunk with anything after it, and alpha/beta are not mixed into gamma.
    assert "function beta()" not in gamma.content
    assert_exact_cover(JS, chunks)


def test_typescript_single_statement():
    assert texts(chunk("const x: number = 1;", language="typescript")) == ["const x: number = 1;"]


def test_tsx_files_use_the_tsx_grammar():
    source = (
        'export function A() {\n  return <div className="a">alpha</div>;\n}\n\n'
        "export function B() {\n  return <span>beta</span>;\n}\n"
    )
    chunker = ASTCodeChunker(code_chunk_size=70)
    assert chunker.grammar_for("typescript", "web/App.tsx") == "tsx"
    assert chunker.grammar_for("typescript", "web/app.ts") == "typescript"
    tree = chunker._parsers["tsx"].parse(source.encode())
    assert not tree.root_node.has_error
    chunks = chunker.chunk_document(Document(content=source, meta={"file_path": "web/App.tsx"}))
    assert texts(chunks) == [
        'export function A() {\n  return <div className="a">alpha</div>;\n}',
        "export function B() {\n  return <span>beta</span>;\n}",
    ]


def test_blank_lines_between_small_units_are_kept():
    source = "import os\n\n\nX = 1\n\n# a comment\nY = 2\n"
    assert texts(chunk(source, language="python")) == [source.rstrip("\n")]


def test_imports_only_file_is_one_chunk():
    source = "import os\nimport sys\nfrom pathlib import Path\n"
    assert texts(chunk(source, language="python")) == ["import os\nimport sys\nfrom pathlib import Path"]


def test_decorators_stay_with_their_definition():
    source = textwrap.dedent(
        """\
        @app.get("/a")
        def a():
            return 1


        @app.get("/b")
        def b():
            return 2
        """
    )
    together = chunk(source, language="python")
    assert texts(together) == [source.rstrip("\n")]
    apart = chunk(source, language="python", code_chunk_size=30)
    assert [c.content.splitlines()[0] for c in apart] == ['@app.get("/a")', '@app.get("/b")']


def test_nested_classes_are_split_inside_the_outer_class_with_indentation_kept():
    methods = "".join(f"        def m{i}(self):\n            return {i}\n\n" for i in range(20))
    source = f"class Outer:\n    x = 1\n\n    class Inner:\n{methods}    def after(self):\n        return 0\n"
    chunks = chunk(source, language="python", code_chunk_size=200)
    assert len(chunks) > 2
    assert chunks[0].content.startswith("class Outer:\n    x = 1")
    assert all(size(c.content) <= 200 for c in chunks)
    # A chunk that starts inside the body keeps the first line's indentation.
    assert any(c.content.startswith("        def m") for c in chunks[1:])
    assert_exact_cover(source, chunks)


def test_a_very_large_function_is_split_until_every_chunk_fits():
    body = "".join(f"    value_{i} = compute({i}, 'some argument text')\n" for i in range(400))
    source = f"def big():\n{body}    return value_0\n"
    chunks = chunk(source, language="python", code_chunk_size=2048)
    assert len(chunks) > 2
    assert all(size(c.content) <= 2048 for c in chunks)
    assert chunks[0].content.startswith("def big():\n    value_0 = ")
    assert_exact_cover(source, chunks)


def test_a_long_leaf_is_line_split():
    source = 'const s = "' + "x" * 400 + '";'
    chunks = chunk(source, language="javascript", code_chunk_size=100)
    assert len(chunks) >= 2
    assert all(size(c.content) <= 100 for c in chunks)
    assert_exact_cover(source, chunks)


def test_a_multiline_leaf_is_cut_at_line_ends():
    doc = "\n".join(f"line {i} of a long docstring" for i in range(40))
    source = f'def f():\n    """{doc}"""\n    return 1\n'
    chunks = chunk(source, language="python", code_chunk_size=120)
    assert all(size(c.content) <= 120 for c in chunks)
    assert sum(1 for c in chunks if c.content.lstrip().startswith("line ")) >= 2
    assert_exact_cover(source, chunks)


def test_syntax_error_is_still_chunked_from_the_tree():
    source = "def f(:\n    x = 2\n"
    assert texts(chunk(source, language="python")) == ["def f(:\n    x = 2"]


def test_non_ascii_text_is_cut_exactly():
    # Was: byte offsets used as character offsets, so 'héllo' shifted every later chunk.
    source = textwrap.dedent(
        """\
        GREETING = 'héllo wörld ✓'


        def first():
            return "日本語のテキスト"


        def second():
            return "ça va — très bien"
        """
    )
    chunks = chunk(source, language="python", code_chunk_size=40)
    assert texts(chunks) == [
        "GREETING = 'héllo wörld ✓'",
        'def first():\n    return "日本語のテキスト"',
        'def second():\n    return "ça va — très bien"',
    ]
    assert_exact_cover(source, chunks)


def test_size_counts_non_whitespace_and_the_limit_is_inclusive():
    source = "a = 1\nb = 2\n"  # 3 + 3 non-whitespace characters
    assert texts(chunk(source, language="python", code_chunk_size=6)) == ["a = 1\nb = 2"]
    assert texts(chunk(source, language="python", code_chunk_size=5)) == ["a = 1", "b = 2"]


# --- 5. Parser fallbacks -------------------------------------------------------------------------


class _RaisingParser:
    def parse(self, data: bytes):
        raise RuntimeError("MARKER-LEAK")


def test_a_parser_that_raises_falls_back_to_lines(caplog):
    source = "\n".join(f"v{i} = {i}" for i in range(30))
    chunker = ASTCodeChunker(code_chunk_size=40)
    expected = texts(
        ASTCodeChunker(code_chunk_size=40).chunk_document(Document(content=source, meta={"language": "toml"}))
    )
    chunker._parsers["python"] = _RaisingParser()
    with caplog.at_level(logging.WARNING, logger=mod.__name__):
        got = chunker.chunk_document(Document(content=source, meta={"language": "python"}))
    assert texts(got) == expected
    assert "AST parsing failed" in caplog.text
    assert "MARKER-LEAK" not in caplog.text  # the type only: the refresh logs in public


def test_a_missing_grammar_switches_off_only_that_language_and_is_logged_once(monkeypatch, caplog):
    real_import = mod._import_module

    def fake_import(name: str):
        if name == "tree_sitter_python":
            raise ImportError("MARKER-LEAK")
        return real_import(name)

    monkeypatch.setattr(mod, "_import_module", fake_import)
    mod._load_language.cache_clear()
    try:
        with caplog.at_level(logging.WARNING, logger=mod.__name__):
            first = ASTCodeChunker(code_chunk_size=120)
            ASTCodeChunker(code_chunk_size=120)
        assert "python" not in first._parsers
        assert {"javascript", "typescript", "tsx"} <= set(first._parsers)
        warnings = [r.getMessage() for r in caplog.records if "tree_sitter_python" in r.getMessage()]
        assert len(warnings) == 1 and "MARKER-LEAK" not in warnings[0]
        # JavaScript is still split by the syntax tree; Python falls back to the line splitter.
        js = first.chunk_document(Document(content=JS, meta={"language": "javascript"}))
        assert "const v0 = 0;" in next(c.content for c in js if "function gamma()" in c.content)
        py = first.chunk_document(Document(content="x = 1\ny = 2\n", meta={"language": "python"}))
        assert texts(py) == ["x = 1\ny = 2"]
    finally:
        mod._load_language.cache_clear()


def test_without_tree_sitter_every_language_is_line_split(monkeypatch, caplog):
    monkeypatch.setattr(mod, "Parser", None)
    mod._load_language.cache_clear()
    try:
        with caplog.at_level(logging.WARNING, logger=mod.__name__):
            chunker = ASTCodeChunker()
        assert chunker._parsers == {}
        assert "tree-sitter" in caplog.text
        assert texts(chunker.chunk_document(Document(content="x = 1\n", meta={"language": "python"}))) == ["x = 1"]
    finally:
        mod._load_language.cache_clear()


def test_a_grammar_that_fails_to_build_is_logged_and_skipped(monkeypatch, caplog):
    class BrokenLanguage:
        def __init__(self, capsule):
            raise ValueError("incompatible language version")

    monkeypatch.setattr(mod, "Language", BrokenLanguage)
    mod._load_language.cache_clear()
    try:
        with caplog.at_level(logging.WARNING, logger=mod.__name__):
            chunker = ASTCodeChunker()
        assert chunker._parsers == {}
        assert "ValueError" in caplog.text and "incompatible language version" not in caplog.text  # the type only
    finally:
        mod._load_language.cache_clear()


# --- 6. Markdown splitter ------------------------------------------------------------------------


def _sections(n: int, words: int) -> str:
    body = " ".join(f"word{j}" for j in range(words))
    return "# Title\n\nIntro line.\n" + "".join(f"\n## Section {i}\n\n{body}\n" for i in range(n))


def test_markdown_is_split_with_metadata_and_size_limit():
    source = _sections(6, 250)
    doc = Document(content=source, meta={"file_path": "official_docs::page"})
    chunks = ASTCodeChunker().chunk_document(doc)
    assert len(chunks) > 1
    for i, c in enumerate(chunks):
        assert c.meta["chunk_method"] == "ast_md_logical"
        assert c.meta["file_path"] == "official_docs::page"
        assert c.meta["original_doc_id"] == doc.id
        assert c.meta["chunk_index"] == i
        assert md_size(c.content) <= 3000


def test_markdown_headings_stay_with_their_text():
    chunks = chunk(_sections(6, 250))
    for c in chunks:
        assert not c.content.rstrip().endswith("#")
        for line in c.content.splitlines():
            if line.startswith("##"):
                assert re.fullmatch(r"## Section \d", line)
    assert all(c.content.startswith(("# Title", "## Section")) for c in chunks)


def test_markdown_chunk_size_is_honoured():
    source = _sections(6, 250)
    small = chunk(source, markdown_chunk_size=800)
    assert len(small) > len(chunk(source))
    assert all(md_size(c.content) <= 800 for c in small)


def test_markdown_overlap_repeats_the_end_of_the_previous_chunk():
    paragraphs = [f"Paragraph {i} has a few words." for i in range(40)]
    chunks = chunk("\n\n".join(paragraphs), markdown_chunk_size=400)
    assert len(chunks) > 2
    assert all(md_size(c.content) <= 400 for c in chunks)
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        assert nxt.content.splitlines()[0] in prev.content  # overlap of 10% (40 characters) or less
        assert nxt.content != prev.content


def test_markdown_keeps_spacing_inside_chunks():
    source = "## Code\n\n```python\ndef f():\n    return 1\n```\n\nAfter the block."
    assert texts(chunk(source)) == [source]


def test_markdown_heading_only_piece_moves_to_the_next_chunk():
    long_para = " ".join(["filler"] * 25)  # 174 characters
    paras = [f"p{i} " + "z" * 76 for i in range(3)]
    source = f"{long_para}\n\n## Next heading\n\n" + "\n\n".join(paras)
    chunks = chunk(source, markdown_chunk_size=200, overlap_percentage=0.0)
    # The heading would fit at the end of the first chunk, but it moves to start the chunk with its text.
    assert [c.content.splitlines()[0] for c in chunks] == [long_para, "## Next heading", paras[2]]
    assert chunks[0].content == long_para + "\n\n"


def test_markdown_text_with_no_separator_is_cut_to_the_limit():
    source = "x" * 450
    chunks = chunk(source, markdown_chunk_size=200)
    assert all(md_size(c.content) <= 200 for c in chunks)
    assert len(chunks) >= 3


def test_markdown_prefers_whitespace_when_cutting_a_long_line():
    source = " ".join(["abcdefghi"] * 60)  # one line, 599 characters
    chunks = chunk(source, markdown_chunk_size=100, overlap_percentage=0.0)
    assert all(md_size(c.content) <= 100 for c in chunks)
    assert all(set(c.content.split()) == {"abcdefghi"} for c in chunks)


# --- 7. May's template files ---------------------------------------------------------------------


def _may_template_documents() -> list[Document]:
    import json

    docs = []
    for line in (MAY_TEMPLATE / "manifest.jsonl").read_text().splitlines():
        entry = json.loads(line)
        content = (MAY_TEMPLATE / entry["path"]).read_text(encoding="utf-8")
        meta = {"source": "template_repo", "file_path": entry["path"], "language": entry["language"]}
        docs.append(Document(content=content, meta=meta))
    return docs


def test_may_template_files_are_chunked_exactly_and_within_the_limit():
    docs = _may_template_documents()
    assert {d.meta["language"] for d in docs} == {"python", "shell"}
    chunker = ASTCodeChunker(code_chunk_size=2048, markdown_chunk_size=3000)
    for doc in docs:
        chunks = chunker.chunk_document(doc)
        assert len(chunks) == 1  # both files are well under 2048 non-whitespace characters
        assert chunks[0].content == doc.content
        assert all(size(c.content) <= 2048 for c in chunks)


def test_whitespace_only_pieces_fold_into_their_neighbours():
    text = "\n\nab\n\n  \ncd\n"
    source = mod._TextSource(text)
    # Tiles: blank, "ab", blank, "cd" (no overlap).
    records = [[0, 0, 2], [2, 2, 5], [5, 5, 9], [9, 9, len(text)]]
    finished = mod._finish(records, source)
    assert [text[s:e] for s, _, e in finished] == ["\n\nab\n\n  \n", "cd\n"]
    assert mod._finish([[0, 0, 2]], mod._TextSource("  ")) == []


def test_size_rule_whitespace_at_the_ends_is_kept_but_not_counted():
    md = chunk("abcdefghij\n\n\n\nklmnopqrst", markdown_chunk_size=10, overlap_percentage=0.0)
    assert [c.content for c in md] == ["abcdefghij\n\n\n\n", "klmnopqrst"]
    assert len(md[0].content) > 10 and md_size(md[0].content) == 10
    code = chunk("a = 1\n\n\n\nb = 2\n", language="python", code_chunk_size=3)
    assert [c.content for c in code] == ["a = 1\n\n\n\n", "b = 2\n"]
    assert all(size(c.content) == 3 for c in code)  # spaces and newlines are never counted in code
