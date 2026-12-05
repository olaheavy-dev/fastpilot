"""Invariants of the code-aware chunker over many generated files, plus a size benchmark.

The files are generated with ``random`` and fixed seeds (no extra packages), so every run checks the same
cases. They mix non-ASCII text, CRLF line endings, tabs, blank lines, very long lines, deeply nested
functions and classes, and syntax errors. For every file and chunk:

- the chunk is within the size limit (no exceptions: long lines are cut between characters);
- the overlap prefix is within ``overlap_percentage`` of the limit (counted like the size), is not only
  whitespace and is never the whole chunk;
- the chunks, each without its overlap prefix (``overlap_chars``), join back into the exact source text;
- no chunk is empty or only whitespace;
- ``chunk_index`` counts up from 0, ``start_line``/``end_line`` never go backwards and point at the
  lines that hold the chunk's text;
- every input metadata field is carried over unchanged;
- chunking the same document again, with a new chunker, gives the same chunks.
"""

from __future__ import annotations

import logging
import random
import re
import time

import pytest
from haystack import Document

import corpus.chunkers.ast_code_chunker as mod
from corpus.chunkers import ASTCodeChunker

SEEDS = range(50)
WORDS = ["alpha", "beta", "gamma", "héllo", "wörld", "naïve", "日本語", "données", "ünïcode", "✓", "ok", "value"]


def _word(rng: random.Random) -> str:
    return rng.choice(WORDS)


def _sentence(rng: random.Random, n: int) -> str:
    return " ".join(_word(rng) for _ in range(n))


def _python(rng: random.Random) -> str:
    indent_unit = rng.choice(["    ", "\t", "  "])
    lines: list[str] = []

    def block(indent: int, depth: int) -> None:
        pad = indent_unit * indent
        for _ in range(rng.randint(1, 4)):
            roll = rng.random()
            if depth > 0 and roll < 0.3:
                lines.append(f"{pad}@decorator_{rng.randint(0, 9)}" if rng.random() < 0.3 else "")
                lines.append(f"{pad}def fn_{rng.randint(0, 999)}(a, b='{_word(rng)}'):")
                block(indent + 1, depth - 1)
            elif depth > 0 and roll < 0.45:
                lines.append(f"{pad}class C{rng.randint(0, 999)}:")
                block(indent + 1, depth - 1)
            elif roll < 0.55:
                lines.append(f"{pad}# {_sentence(rng, rng.randint(1, 8))}")
            elif roll < 0.62:
                lines.append(f"{pad}long = '{_sentence(rng, rng.randint(40, 120))}'")
            else:
                lines.append(f"{pad}v{rng.randint(0, 99)} = '{_word(rng)}' + str({rng.randint(0, 9999)})")
            if rng.random() < 0.3:
                lines.extend([""] * rng.randint(1, 3))

    if rng.random() < 0.15:  # deeply nested chain
        for level in range(rng.randint(20, 60)):
            lines.append(f"{indent_unit * level}def nested_{level}():")
        lines.append(f"{indent_unit * (level + 1)}return '{_word(rng)}'")
    block(0, rng.randint(1, 4))
    return "\n".join(lines) + "\n"


def _javascript(rng: random.Random, typed: bool) -> str:
    lines: list[str] = []
    ann = ": string" if typed else ""

    def block(indent: int, depth: int) -> None:
        pad = "  " * indent
        for _ in range(rng.randint(1, 4)):
            roll = rng.random()
            if depth > 0 and roll < 0.3:
                lines.append(f"{pad}function f{rng.randint(0, 999)}(a{ann}, b{ann}) {{")
                block(indent + 1, depth - 1)
                lines.append(f"{pad}}}")
            elif depth > 0 and roll < 0.45:
                lines.append(f"{pad}class K{rng.randint(0, 999)} {{")
                lines.append(f"{pad}  m() {{")
                block(indent + 2, depth - 1)
                lines.append(f"{pad}  }}")
                lines.append(f"{pad}}}")
            elif roll < 0.55:
                lines.append(f"{pad}// {_sentence(rng, rng.randint(1, 8))}")
            elif roll < 0.62:
                lines.append(f"{pad}const long{ann} = `{_sentence(rng, rng.randint(40, 120))}`;")
            else:
                lines.append(f"{pad}let x{rng.randint(0, 99)}{ann} = '{_word(rng)}';")
            if rng.random() < 0.3:
                lines.extend([""] * rng.randint(1, 3))

    if rng.random() < 0.15:
        depth = rng.randint(20, 60)
        for level in range(depth):
            lines.append("  " * level + f"function n{level}() {{")
        for level in reversed(range(depth)):
            lines.append("  " * level + "}")
    block(0, rng.randint(1, 4))
    return "\n".join(lines) + "\n"


def _markdown(rng: random.Random) -> str:
    parts: list[str] = [f"# {_sentence(rng, 3)}", ""]
    for _ in range(rng.randint(1, 12)):
        roll = rng.random()
        if roll < 0.25:
            parts += [f"{'#' * rng.randint(2, 4)} {_sentence(rng, rng.randint(1, 5))}", ""]
        elif roll < 0.4:
            parts += ["```python", "def f():", "\treturn '日本語'", "```", ""]
        elif roll < 0.5:
            parts += [f"- {_sentence(rng, 4)}", f"- {_sentence(rng, 6)}", ""]
        elif roll < 0.55:
            parts += ["---", ""]
        elif roll < 0.65:
            parts += ["x" * rng.randint(100, 900), ""]  # a very long word
        else:
            sentences = [_sentence(rng, rng.randint(3, 15)) + rng.choice([".", "?", "!"]) for _ in range(8)]
            parts += [" ".join(sentences[: rng.randint(1, 8)]), ""]
        if rng.random() < 0.2:
            parts += [""] * rng.randint(1, 3)
    return "\n".join(parts)


def _plain(rng: random.Random) -> str:
    return "\n".join(_sentence(rng, rng.randint(0, 40)) for _ in range(rng.randint(1, 60)))


def _shell(rng: random.Random) -> str:
    return "\n".join(f"echo '{_sentence(rng, rng.randint(0, 60))}'" for _ in range(rng.randint(1, 80)))


def _damage(rng: random.Random, text: str) -> str:
    """Make a syntax error by deleting a character or inserting a broken header."""
    if not text or rng.random() < 0.5:
        return text + "def broken(:\n"
    i = rng.randrange(len(text))
    return text[:i] + text[i + 1 :]


KINDS = {
    "python": lambda rng: (_python(rng), {"language": "python", "file_path": "pkg/mod.py"}),
    "javascript": lambda rng: (_javascript(rng, typed=False), {"file_path": "web/app.js"}),
    "typescript": lambda rng: (_javascript(rng, typed=True), {"language": "typescript", "file_path": "web/app.ts"}),
    "markdown": lambda rng: (_markdown(rng), {"file_path": "official_docs::page"}),
    "text": lambda rng: (_plain(rng), {"file_path": "notes/readme.txt"}),
    "shell": lambda rng: (_shell(rng), {"language": "shell", "file_path": "scripts/run.sh"}),
}


def _case(kind: str, seed: int) -> tuple[Document, dict]:
    rng = random.Random(f"{kind}-{seed}")
    text, meta = KINDS[kind](rng)
    if kind in {"python", "javascript", "typescript"} and rng.random() < 0.25:
        text = _damage(rng, text)
    if rng.random() < 0.25:
        text = text.replace("\n", "\r\n")
    meta = {**meta, "source": "generated", "priority": 0.5, "seed": seed}
    sizes = {
        "code_chunk_size": rng.choice([15, 40, 120, 400, 2048]),
        "markdown_chunk_size": rng.choice([30, 100, 300, 3000]),
        "overlap_percentage": rng.choice([0.0, 0.1, 0.25]),
    }
    return Document(content=text, meta=meta), sizes


def _nonws(text: str) -> str:
    return re.sub(r"[ \t\n\r\f\v]", "", text)


def _check(doc: Document, sizes: dict, chunks: list[Document]) -> None:
    text = doc.content
    is_code = bool(chunks) and chunks[0].meta["chunk_method"] == "ast_code"
    if not text.strip():
        assert chunks == []
        return
    # Exact reconstruction, character for character.
    assert "".join(c.content[c.meta["overlap_chars"] :] for c in chunks) == text
    lines = text.split("\n")
    previous_start = previous_end = 0
    for i, c in enumerate(chunks):
        body = c.content.strip()
        assert body, "empty or whitespace-only chunk"
        if is_code:
            assert len(_nonws(c.content)) <= sizes["code_chunk_size"]
        else:
            assert len(body) <= sizes["markdown_chunk_size"]
        overlap = c.meta["overlap_chars"]
        if i == 0:
            assert overlap == 0
        elif overlap:
            assert chunks[i - 1].content.endswith(c.content[:overlap])
            assert c.content[overlap:].strip(), "a chunk made only of overlap"
            prefix = c.content[:overlap]
            if is_code:
                assert len(_nonws(prefix)) <= int(sizes["code_chunk_size"] * sizes["overlap_percentage"])
            else:
                assert len(prefix.strip()) <= int(sizes["markdown_chunk_size"] * sizes["overlap_percentage"])
            assert prefix.strip(), "overlap made only of whitespace"
        assert c.meta["chunk_index"] == i
        start, end = c.meta["start_line"], c.meta["end_line"]
        assert previous_start <= start <= end and end >= previous_end
        body_lines = body.split("\n")
        assert body_lines[0].rstrip("\r") in lines[start - 1]
        assert body_lines[-1].rstrip("\r") in lines[end - 1]
        assert body in "\n".join(lines[start - 1 : end])
        previous_start, previous_end = start, end
        for key, value in doc.meta.items():
            assert c.meta[key] == value


def test_all_four_grammars_load():
    """A grammar that fails to load only logs a warning in production; here it fails the test."""
    assert set(ASTCodeChunker()._parsers) == {"python", "javascript", "typescript", "tsx"}


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_invariants_hold_on_generated_files(kind, caplog):
    assert set(ASTCodeChunker()._parsers) == {"python", "javascript", "typescript", "tsx"}
    checked = 0
    with caplog.at_level(logging.WARNING, logger=mod.__name__):
        for seed in SEEDS:
            doc, sizes = _case(kind, seed)
            first = ASTCodeChunker(**sizes).chunk_document(doc)
            try:
                _check(doc, sizes, first)
            except AssertionError as exc:
                raise AssertionError(f"{kind} seed {seed} {sizes}: {exc}") from exc
            again = ASTCodeChunker(**sizes).chunk_document(Document(content=doc.content, meta=dict(doc.meta)))
            assert [(c.content, c.meta) for c in again] == [(c.content, c.meta) for c in first], f"{kind} seed {seed}"
            checked += 1
    assert checked == len(SEEDS)
    # With every grammar loaded (checked above) and no parse failure, code went through the syntax tree.
    assert "AST parsing failed" not in caplog.text


def test_generated_cases_cover_the_hard_inputs():
    docs = [_case(kind, seed)[0].content for kind in KINDS for seed in SEEDS]
    assert len(docs) >= 200
    assert sum("\r\n" in d for d in docs) >= 20
    assert sum("\t" in d for d in docs) >= 10
    assert sum("def broken(:" in d for d in docs) >= 5
    assert sum(any(len(line) > 500 for line in d.split("\n")) for d in docs) >= 20
    assert sum("nested_30" in d or "n30()" in d for d in docs) >= 3
    assert sum(any(ord(ch) > 127 for ch in d) for d in docs) >= 0.8 * len(docs)


def test_benchmark_large_python_and_markdown(capsys):
    """Not a timing assertion: it must finish and keep every chunk within the limits. Times are printed."""
    funcs = []
    for i in range(1000):  # 5,000 lines
        funcs.append(f"def handler_{i}(request, ünïcode='✓'):\n    value = compute({i})\n    return value * 2\n\n")
    python = "".join(funcs)
    assert python.count("\n") == 4000
    python += "".join(f"CONSTANT_{i} = {i}\n" for i in range(1000))
    markdown_parts, total = [], 0
    rng = random.Random(7)
    while total < 2_000_000:
        part = f"## Section {len(markdown_parts)}\n\n{_sentence(rng, 60)}. {_sentence(rng, 40)}.\n\n"
        markdown_parts.append(part)
        total += len(part)
    markdown = "".join(markdown_parts)
    chunker = ASTCodeChunker()

    t0 = time.perf_counter()
    code_chunks = chunker.chunk_document(Document(content=python, meta={"language": "python"}))
    t1 = time.perf_counter()
    md_chunks = chunker.chunk_document(Document(content=markdown))
    t2 = time.perf_counter()

    assert all(len(_nonws(c.content)) <= 2048 for c in code_chunks)
    assert all(len(c.content.strip()) <= 3000 for c in md_chunks)
    assert "".join(c.content[c.meta["overlap_chars"] :] for c in code_chunks) == python
    assert "".join(c.content[c.meta["overlap_chars"] :] for c in md_chunks) == markdown
    with capsys.disabled():
        print(
            f"\nbenchmark: python {python.count(chr(10))} lines -> {len(code_chunks)} chunks in {t1 - t0:.3f}s; "
            f"markdown {len(markdown):,} chars -> {len(md_chunks)} chunks in {t2 - t1:.3f}s"
        )
