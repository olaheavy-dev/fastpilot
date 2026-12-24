"""Code-aware chunker: syntax-tree splitting for code, heading-aware splitting for Markdown and prose.

The indexing pipeline's entry point (``corpus.index``). Each input document gives zero or more chunks
(Haystack ``Document`` objects), in source order. Every chunk keeps its document's metadata and adds
``chunk_method``, ``detected_language``, ``chunk_index``, ``original_doc_id``, ``start_line`` and
``end_line`` (1-based lines of the source that the chunk's text covers, whitespace at its ends not
counted) and ``overlap_chars`` (how many characters at the start of the chunk repeat the end of the
previous one). Code chunks also get ``target_size`` and ``overlap_pct``.

The chunks tile the source: for any document with text that is not only whitespace,
``"".join(c.content[c.meta["overlap_chars"]:] for c in chunks)`` is the document's text, character for
character. A document that is empty or only whitespace gives no chunks. Blank lines between two chunks
end the earlier chunk, so a chunk starts at the beginning of a line (with its indentation) wherever
the split falls between lines.

How a document is routed (``detect_language``): the ``language`` metadata if it is not empty, else
``content_type == "code"`` (Python), else the ``file_path`` extension. Markdown, plain text and
documents with no language go to the Markdown splitter; every other language goes to the code path.

How size is measured (``code_chunk_size`` and ``markdown_chunk_size``):

- code: the number of characters that are not ASCII whitespace (space, tab, newline, carriage return,
  form feed, vertical tab), wherever they are in the chunk;
- Markdown and text: the number of characters from the first to the last character that is not
  whitespace (Python's ``str.isspace``), so whitespace inside the chunk counts but not at its ends.

Chunks keep the whitespace at their ends (for exact reconstruction, above) and it is never counted,
so ``len(chunk.content)`` can be over the limit by that whitespace; the counted size never is.

Code path
    Python, JavaScript, TypeScript and TSX are parsed once per document with tree-sitter
    (https://tree-sitter.github.io/py-tree-sitter/). The top-level syntax nodes are packed in order
    into chunks of at most ``code_chunk_size``. A node too large on its own gets chunks of its own: it
    is opened up, level by level, and its pieces are packed, so a definition's header stays with the
    first part of its body. A node with no children that is still too large (a long string, say) is
    cut at line ends, and a line that is still too large is cut between characters. So no code chunk
    is over the limit, and none needs a flag for it. Chunks are cut on the UTF-8 bytes with
    tree-sitter's byte offsets, so their text (spacing, indentation, non-ASCII characters) is exactly
    the source text. There is no overlap between these chunks.
    Other code languages (YAML, shell, TOML, Dockerfile, ...) are packed line by line, with an
    overlap of whole lines from the end of the previous chunk: at most ``overlap_percentage`` of the
    limit, and only what leaves room for the next line, so overlap can never fill a chunk on its own.

Markdown path
    The text is split on the first separator in ``MARKDOWN_SEPARATORS`` that it contains (headings
    first, then code-fence ends, rules, paragraphs, sentences, lines), recursively, until every piece
    fits ``markdown_chunk_size``; a piece with no separator is cut after a space or, failing that, at
    the limit. A heading starts the piece after it, so it stays with its text. The pieces are packed
    in order, with an overlap of whole pieces of at most ``overlap_percentage`` of the limit.

Grammars are loaded one by one: a missing or broken grammar switches off only its own language (its
files are then line-split), and the problem is logged once per process. Each chunker builds one
parser per grammar, once.
"""

from __future__ import annotations

import importlib
import logging
import re
from array import array
from bisect import bisect_right
from collections.abc import Callable, Sequence
from functools import cache
from itertools import accumulate
from typing import Any

from haystack import Document, component

try:
    from tree_sitter import Language, Parser
except ImportError:  # pragma: no cover - tree-sitter is a declared dependency
    Language = None  # type: ignore[assignment,misc]
    Parser = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

DEFAULT_CODE_CHUNK_SIZE = 2048
DEFAULT_MARKDOWN_CHUNK_SIZE = 3000
DEFAULT_OVERLAP_PERCENTAGE = 0.1

METHOD_CODE = "ast_code"
METHOD_MARKDOWN = "ast_md_logical"

EXTENSION_LANGUAGES = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".md": "markdown",
    ".txt": "text",
}
MARKDOWN_LANGUAGES = {"markdown", "text"}

# Grammar key -> (module, function returning the language). ``tsx`` is the TypeScript package's JSX grammar.
GRAMMARS = {
    "python": ("tree_sitter_python", "language"),
    "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"),
}

# (separator, cut): the text is cut ``cut`` characters into each match. A heading or rule begins the
# next piece (cut after the newline before it); punctuation, braces and the end of a code fence stay
# with the piece before them.
MARKDOWN_SEPARATORS: tuple[tuple[str, int], ...] = (
    ("\n## ", 1),
    ("\n### ", 1),
    ("\n#### ", 1),
    ("\n```\n\n", 5),
    ("\n```\n", 5),
    ("}\n\n", 3),
    ("}\n", 2),
    ("\n---\n", 1),
    ("\n\n", 2),
    (".\n", 2),
    (". ", 2),
    ("?\n", 2),
    ("? ", 2),
    ("!\n", 2),
    ("! ", 2),
    ("\n", 1),
)
_HEADING_ONLY = re.compile(r"\s*#{1,6} [^\n]*\s*")
_NON_SPACE = re.compile(r"\S")
_SPACE_RUN = re.compile(r"\s*")
_ASCII_WHITESPACE = frozenset(b" \t\n\r\f\v")
_BYTES_SPACE_RUN = re.compile(rb"[ \t\n\r\f\v]*")

_import_module: Callable[[str], Any] = importlib.import_module  # patched in tests

Span = tuple[int, int]  # [start, end): bytes on the code path, characters on the Markdown path
Record = list[int]  # [start, new_start, end]: [start, new_start) repeats the previous chunk


def detect_language(meta: dict[str, Any]) -> str | None:
    """Return the document's language, or ``None`` when it has none (it is then treated as Markdown).

    Order: a non-empty ``language`` value (lower-cased), then ``content_type == "code"`` (Python), then
    the ``file_path`` extension (``EXTENSION_LANGUAGES``, case-insensitive).
    """
    language = str(meta.get("language") or "").strip().lower()
    if language:
        return language
    if meta.get("content_type") == "code":
        return "python"
    name = str(meta.get("file_path") or "").rsplit("/", 1)[-1]
    if "." in name:
        return EXTENSION_LANGUAGES.get("." + name.rsplit(".", 1)[-1].lower())
    return None


@cache
def _load_language(grammar: str) -> Any | None:
    """The tree-sitter ``Language`` for ``grammar``, or ``None`` (logged once) when it cannot be loaded."""
    if Language is None or Parser is None:
        logger.warning("tree-sitter is not installed: %s code is split by lines", grammar)
        return None
    module_name, function_name = GRAMMARS[grammar]
    try:
        module = _import_module(module_name)
        return Language(getattr(module, function_name)())
    except Exception as exc:
        logger.warning(
            "Grammar %s (%s) is not available, %s code is split by lines: %s",
            grammar, module_name, grammar, type(exc).__name__,
        )
        return None


class _CodeSource:
    """A document's UTF-8 bytes. Size = non-whitespace characters, from a running count (O(1) per span)."""

    def __init__(self, text: str) -> None:
        self.data = text.encode("utf-8")
        # A character counts once, at its first byte (UTF-8 continuation bytes are 0b10xxxxxx).
        counts = (0 if b in _ASCII_WHITESPACE or (b & 0xC0) == 0x80 else 1 for b in self.data)
        self.prefix = array("q", [0])
        self.prefix.extend(accumulate(counts))

    def __len__(self) -> int:
        return len(self.data)

    def size(self, start: int, end: int) -> int:
        return self.prefix[end] - self.prefix[start]

    def text(self, start: int, end: int) -> str:
        return self.data[start:end].decode("utf-8")

    def newlines(self, start: int, end: int) -> int:
        return self.data.count(b"\n", start, end)

    def line_start_after_spaces(self, index: int) -> int:
        """The start of the last line that begins inside the whitespace run at ``index`` (else ``index``)."""
        run_end = _BYTES_SPACE_RUN.match(self.data, index).end()
        newline = self.data.rfind(b"\n", index, run_end)
        return index if newline == -1 else newline + 1

    def find_newline(self, start: int, end: int) -> int:
        return self.data.find(b"\n", start, end)

    def cut_within(self, start: int, end: int, limit: int) -> int:
        """The furthest cut in ``(start, end)`` that keeps ``[start, cut)`` within ``limit``.

        The byte after the cut adds to the count, so it starts a character: a multi-byte character is
        never split.
        """
        return bisect_right(self.prefix, self.prefix[start] + limit, start, end + 1) - 1


class _TextSource:
    """A Markdown document. Size = characters from the first to the last that is not whitespace."""

    def __init__(self, text: str) -> None:
        self.data = text

    def size(self, start: int, end: int) -> int:
        first = _NON_SPACE.search(self.data, start, end)
        if first is None:
            return 0
        last = end
        while self.data[last - 1].isspace():
            last -= 1
        return last - first.start()

    def text(self, start: int, end: int) -> str:
        return self.data[start:end]

    def newlines(self, start: int, end: int) -> int:
        return self.data.count("\n", start, end)

    def line_start_after_spaces(self, index: int) -> int:
        run_end = _SPACE_RUN.match(self.data, index).end()
        newline = self.data.rfind("\n", index, run_end)
        return index if newline == -1 else newline + 1


def _pack(spans: Sequence[Span], limit: int, size: Callable[[int, int], int]) -> list[Span]:
    """Pack contiguous spans in order into larger spans within ``limit`` (each input span must fit)."""
    chunks: list[Span] = []
    start = end = None
    for s, e in spans:
        if start is not None and size(start, e) > limit:
            chunks.append((start, end))
            start = None
        if start is None:
            start = s
        end = e
    if start is not None:
        chunks.append((start, end))
    return chunks


def _pack_with_overlap(
    spans: Sequence[Span],
    limit: int,
    overlap: int,
    size: Callable[[int, int], int],
    keep_with_next: Callable[[Span], bool] = lambda span: False,
) -> list[Record]:
    """Pack contiguous spans in order, each chunk within ``limit``, repeating up to ``overlap`` of the previous one.

    The repeated spans are whole spans from the end of the chunk just closed (never ones it repeated
    itself), at most ``overlap`` in total, and only as many as leave room for the next span. A span for
    which ``keep_with_next`` is true (a heading) moves from the end of a full chunk to the start of the
    next one, when it fits there.
    """
    records: list[Record] = []
    current: list[Span] = []
    carried = 0  # how many spans at the start of ``current`` repeat the previous chunk
    for span in spans:
        if current and size(current[0][0], span[1]) > limit:
            moved: list[Span] = []
            if len(current) - carried > 1 and keep_with_next(current[-1]) and size(current[-1][0], span[1]) <= limit:
                moved = [current.pop()]
            records.append([current[0][0], current[carried][0], current[-1][1]])
            tail: list[Span] = []
            for prev in reversed(current[carried:]):
                if size(prev[0], current[-1][1]) > overlap or size(prev[0], span[1]) > limit:
                    break
                tail.append(prev)
            tail.reverse()
            while tail and size(*tail[0]) == 0:  # never repeat whitespace on its own (nor with no overlap)
                tail.pop(0)
            current, carried = [*tail, *moved], len(tail)
        current.append(span)
    if len(current) > carried:
        records.append([current[0][0], current[carried][0], current[-1][1]])
    return records


def _finish(records: list[Record], source: _CodeSource | _TextSource) -> list[Record]:
    """Fold chunks whose new text is only whitespace into a neighbour, then move each boundary to a line start.

    Whitespace adds nothing to either size, so neither step can push a chunk over its limit.
    """
    kept: list[Record] = []
    lead: int | None = None  # start of whitespace before the first real chunk
    for start, new_start, end in records:
        if source.size(new_start, end) == 0:
            if kept:
                kept[-1][2] = end
            elif lead is None:
                lead = start
            continue
        if lead is not None and not kept:
            start = new_start = lead
        kept.append([start, new_start, end])
    for previous, record in zip(kept, kept[1:], strict=False):
        boundary = source.line_start_after_spaces(record[1])
        if record[0] == record[1]:
            record[0] = boundary
        previous[2] = record[1] = boundary
    return kept


class ASTCodeChunker:
    """Split one document into chunks (see the module docstring). No network calls."""

    def __init__(
        self,
        code_chunk_size: int = DEFAULT_CODE_CHUNK_SIZE,
        markdown_chunk_size: int = DEFAULT_MARKDOWN_CHUNK_SIZE,
        overlap_percentage: float = DEFAULT_OVERLAP_PERCENTAGE,
    ) -> None:
        if code_chunk_size < 1 or markdown_chunk_size < 1:
            raise ValueError("chunk sizes must be at least 1")
        if not 0 <= overlap_percentage < 1:
            raise ValueError("overlap_percentage must be at least 0 and below 1")
        self.code_chunk_size = code_chunk_size
        self.markdown_chunk_size = markdown_chunk_size
        self.overlap_percentage = overlap_percentage
        self._parsers: dict[str, Any] = {}
        for grammar in GRAMMARS:
            language = _load_language(grammar)
            if language is not None:
                self._parsers[grammar] = Parser(language)

    # --- routing -------------------------------------------------------------------------------

    @staticmethod
    def grammar_for(language: str | None, file_path: str) -> str | None:
        """The grammar key for a code language: ``.tsx`` files use the TSX grammar."""
        if language == "typescript" and file_path.lower().endswith(".tsx"):
            return "tsx"
        return language if language in GRAMMARS else None

    def chunk_document(self, doc: Document) -> list[Document]:
        """Chunk one document. Empty and whitespace-only documents give no chunks."""
        text = doc.content or ""
        meta = doc.meta or {}
        language = detect_language(meta)
        extra: dict[str, Any] = {"original_doc_id": doc.id}
        source: _CodeSource | _TextSource
        if language is None or language in MARKDOWN_LANGUAGES:
            source = _TextSource(text)
            records = self._markdown_records(source)
            extra.update(chunk_method=METHOD_MARKDOWN, detected_language=language or "markdown")
        else:
            source = _CodeSource(text)
            records = self._code_records(source, self.grammar_for(language, str(meta.get("file_path") or "")))
            extra.update(
                chunk_method=METHOD_CODE,
                detected_language=language,
                target_size=self.code_chunk_size,
                overlap_pct=self.overlap_percentage,
            )
        chunks: list[Document] = []
        line = 1  # 1-based line of ``position``; chunk starts never go backwards, so counting is linear
        position = 0
        for index, (start, new_start, end) in enumerate(_finish(records, source)):
            line += source.newlines(position, start)
            position = start
            content = source.text(start, end)
            body = content.strip()
            first_line = line + content.count("\n", 0, len(content) - len(content.lstrip()))
            chunk_meta = {
                **meta,
                **extra,
                "chunk_index": index,
                "start_line": first_line,
                "end_line": first_line + body.count("\n"),
                "overlap_chars": len(source.text(start, new_start)),
            }
            chunks.append(Document(content=content, meta=chunk_meta))
        return chunks

    # --- code ----------------------------------------------------------------------------------

    def _code_records(self, source: _CodeSource, grammar: str | None) -> list[Record]:
        parser = self._parsers.get(grammar) if grammar else None
        if parser is not None:
            try:
                root = parser.parse(source.data).root_node
                return [[s, s, e] for s, e in self._tree_spans(root, source)]
            except Exception as exc:
                logger.warning("AST parsing failed (%s), splitting by lines instead: %s", grammar, type(exc).__name__)
        lines = self._line_spans(source, 0, len(source))
        overlap = int(self.code_chunk_size * self.overlap_percentage)
        return _pack_with_overlap(lines, self.code_chunk_size, overlap, source.size)

    def _tree_spans(self, root: Any, source: _CodeSource) -> list[Span]:
        """Pack the top-level nodes; a node too large on its own becomes chunks of its own pieces."""
        limit = self.code_chunk_size
        chunks: list[Span] = []
        run: list[Span] = []  # consecutive top-level nodes that fit, packed together
        for span, node in self._child_spans(root, 0, len(source)):
            if source.size(*span) <= limit:
                run.append(span)
                continue
            chunks += _pack(run, limit, source.size)
            run = []
            chunks += _pack(self._pieces(node, span, source), limit, source.size)
        return chunks + _pack(run, limit, source.size)

    def _pieces(self, node: Any, span: Span, source: _CodeSource) -> list[Span]:
        """Contiguous spans covering ``span``, each within the limit: open up nodes until they fit.

        Iterative (an explicit stack, last in first out), so deeply nested code cannot hit Python's
        recursion limit.
        """
        pieces: list[Span] = []
        stack: list[tuple[Any, Span]] = [(node, span)]
        while stack:
            node, span = stack.pop()
            if source.size(*span) <= self.code_chunk_size:
                pieces.append(span)
            elif node.child_count == 0:
                pieces += self._line_spans(source, *span)
            else:
                stack += [(child, child_span) for child_span, child in reversed(self._child_spans(node, *span))]
        return pieces

    @staticmethod
    def _child_spans(node: Any, start: int, end: int) -> list[tuple[Span, Any]]:
        """Each child's span, widened so the spans tile ``[start, end)``: a child also owns the gap before it."""
        children = node.children
        spans: list[tuple[Span, Any]] = []
        previous = start
        last = len(children) - 1
        for i, child in enumerate(children):
            child_end = end if i == last else min(max(child.end_byte, previous), end)
            if child_end > previous:
                spans.append(((previous, child_end), child))
                previous = child_end
        return spans

    def _line_spans(self, source: _CodeSource, start: int, end: int) -> list[Span]:
        """Lines of ``[start, end)``, each ending after its newline; a line over the limit is cut between characters."""
        limit = self.code_chunk_size
        spans: list[Span] = []
        line_start = start
        while line_start < end:
            newline = source.find_newline(line_start, end)
            line_end = end if newline == -1 else newline + 1
            while source.size(line_start, line_end) > limit:
                cut = source.cut_within(line_start, line_end, limit)
                spans.append((line_start, cut))
                line_start = cut
            spans.append((line_start, line_end))
            line_start = line_end
        return spans

    # --- markdown ------------------------------------------------------------------------------

    def _markdown_records(self, source: _TextSource) -> list[Record]:
        text = source.data
        pieces = self._markdown_pieces(source, 0, len(text), MARKDOWN_SEPARATORS)
        overlap = int(self.markdown_chunk_size * self.overlap_percentage)

        def heading_only(span: Span) -> bool:
            return _HEADING_ONLY.fullmatch(text, *span) is not None

        return _pack_with_overlap(pieces, self.markdown_chunk_size, overlap, source.size, keep_with_next=heading_only)

    def _markdown_pieces(
        self, source: _TextSource, start: int, end: int, separators: Sequence[tuple[str, int]]
    ) -> list[Span]:
        """Contiguous spans tiling ``[start, end)``, each within ``markdown_chunk_size``."""
        limit = self.markdown_chunk_size
        text = source.data
        if source.size(start, end) <= limit:
            return [(start, end)]
        for i, (separator, offset) in enumerate(separators):
            cuts: list[int] = []
            found = text.find(separator, start, end)
            while found != -1:
                cut = found + offset
                if start < cut < end and (not cuts or cut > cuts[-1]):
                    cuts.append(cut)
                found = text.find(separator, found + 1, end)
            if cuts:
                pieces: list[Span] = []
                for s, e in zip([start, *cuts], [*cuts, end], strict=True):
                    pieces += self._markdown_pieces(source, s, e, separators[i + 1 :])
                return pieces
        # No separator left: cut after the last space within the limit, or at the limit.
        pieces = []
        while source.size(start, end) > limit:
            space = text.rfind(" ", start + 1, start + limit)
            cut = space + 1 if space != -1 else start + limit
            pieces.append((start, cut))
            start = cut
        return [*pieces, (start, end)]


@component
class ASTCodeChunkerComponent:
    """Haystack component around ``ASTCodeChunker``: ``documents`` in, ``documents`` (chunks) out."""

    def __init__(
        self,
        code_chunk_size: int = DEFAULT_CODE_CHUNK_SIZE,
        markdown_chunk_size: int = DEFAULT_MARKDOWN_CHUNK_SIZE,
        overlap_percentage: float = DEFAULT_OVERLAP_PERCENTAGE,
    ) -> None:
        self.code_chunk_size = code_chunk_size
        self.markdown_chunk_size = markdown_chunk_size
        self.overlap_percentage = overlap_percentage
        self.chunker = ASTCodeChunker(
            code_chunk_size=code_chunk_size,
            markdown_chunk_size=markdown_chunk_size,
            overlap_percentage=overlap_percentage,
        )

    @component.output_types(documents=list[Document])
    def run(self, documents: list[Document]) -> dict[str, list[Document]]:
        chunks: list[Document] = []
        for doc in documents:
            chunks += self.chunker.chunk_document(doc)
        return {"documents": chunks}


def create_ast_chunker(
    code_chunk_size: int = DEFAULT_CODE_CHUNK_SIZE,
    markdown_chunk_size: int = DEFAULT_MARKDOWN_CHUNK_SIZE,
    overlap_percentage: float = DEFAULT_OVERLAP_PERCENTAGE,
) -> ASTCodeChunkerComponent:
    """Build the pipeline component."""
    return ASTCodeChunkerComponent(
        code_chunk_size=code_chunk_size,
        markdown_chunk_size=markdown_chunk_size,
        overlap_percentage=overlap_percentage,
    )
