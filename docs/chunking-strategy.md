# Chunking Strategy (FastPilot)

## Strategy

FastPilot uses a **hybrid chunker** that routes each document to a sub-strategy by language, rather than applying one splitter to a heterogeneous corpus:

- **Code (tree-sitter AST).** Python, JavaScript and TypeScript (including TSX) files are parsed with tree-sitter, and chunks are cut only at syntax boundaries: whole top-level units (imports, functions, classes, decorated definitions) are packed together up to the size limit. A unit over the limit is split further, level by level inside it, with its header kept with the first part of its body; only a single node or line that is still too large is cut at line ends or between characters. A definition that fits the limit therefore stays whole — the symbol-to-implementation linkage (e.g. `verify_password`, `create_access_token` in `backend/app/core/security.py`) stays intact — and every chunk is the exact source text, indentation and non-ASCII characters included.
- **Prose (markdown-aware recursive).** Markdown and text documents use a recursive splitter with a markdown-aware separator priority (`##`/`###`/`####` headers → fenced ```` ``` ```` code-block ends → rules → paragraph → sentence → line), keeping doc sections and per-comment thread boundaries coherent. A heading starts the chunk after it, so it stays with its text; a run of text with no separator is cut after a space.
- **Other code formats (line-based fallback).** YAML, shell, TOML, and Dockerfile content falls back to a line-based splitter — line boundaries are meaningful for these formats, which word-splitting would destroy. Its overlap is whole lines from the end of the previous chunk, at most 10% of the size limit, so overlap never fills a chunk. A code file whose grammar is not installed takes this route too.
- **How size is measured.** Code: characters that are not whitespace (spaces, tabs, newlines and other ASCII whitespace are not counted). Markdown and text: characters from the first to the last character that is not whitespace. Chunks keep the whitespace at their ends, so that joining them (without their overlap) gives back the document exactly; that whitespace is not counted, so a chunk's full length can be a few characters over the limit.

Routing is data-driven: each `Document` carries `language` from the ingestion manifest, so the route is metadata-based, not heuristic. This matches the framework guidance for **MIXED** corpora — no single source dominates (official_docs 30%, GitHub issues 39%, template 11%, discussions 19% of the 514 documents), so a "dominant type" splitter would force one type to be chunked badly. A pure recursive splitter respects prose but cuts mid-function in code; a pure semantic splitter is expensive (double-embedding) and fails on code, where syntax similarity is not semantic similarity.

## Configuration

The configuration that produced the production collection `rag_accelerator_capstone_final`:

| Setting | Value | Notes |
|---|---|---|
| Code chunk target size | 2048 non-whitespace chars | AST sub-strategy budget; holds a typical FastAPI `core/security.py` (~1.5K chars) as a single chunk. |
| Overlap | 0.10 (10%) | Keeps ~10% context bleed-over across chunks (line-based and markdown routes; AST code chunks do not overlap). |
| Embedding model | Voyage-4-lite | 2048-dimensional embeddings, 32K-token input window. |
| Vector store | Qdrant (self-hosted on the VPS since Nov 2026; Qdrant Cloud before) | Collection `rag_accelerator_capstone_final`. |

**Corpus and indexing.** The corpus is **514 documents across 4 sources** — `official_docs` (156, the FastAPI documentation site), `template_repo` (58, the Full Stack FastAPI Template), `github_issue` (200), and `github_discussion` (100). The hybrid chunker writes **4,232 chunks** (avg 8.23 chunks/document, ~222 words/chunk), routed as 81 code chunks and 4,151 markdown chunks (no documents in this corpus routed to the line-based fallback — the route exists for YAML/shell/TOML but none appeared).

**Rewritten chunker (5 Dec 2026).** The figures above describe May's index, built by the earlier chunker and live until 25 Dec 2026. Production has run `corpus-2026-12-24` since then: 524 documents, 3,121 chunks, built with version 2. The corpus refresh uses the rewritten chunker in `corpus/chunkers/` (chunker version 2), which behaves as described under Strategy. On the same 514 documents it writes **3,296 chunks** (about 22% fewer, mostly on the markdown route); the 34 Python files give 56 chunks.

## Key decision

**The BGE → Voyage-4-lite embedder migration is the headline.** Under the initial naive word-splitter, BGE-large (512-token window) silently truncated **27.9% of chunks (963 of 3,455)** — more than a quarter of the index lost content before it was ever embedded. (The naive splitter's 3,455 chunks and the hybrid chunker's 4,232 are different chunk universes, hence the different denominators here and below.) The corpus drives this: GitHub issues have a median of 1,688 words and p90 of 4,030 words (~10× BGE's 512-token limit), and 80.5% of documents exceed that limit if not chunked.

Switching the new strategy to **Voyage-4-lite eliminates truncation entirely** — its 32K-token window is >60× BGE's, dropping truncation to **0** across all 4,232 hybrid chunks (a BGE re-run on the hybrid chunks would still have truncated 9.3%, so the embedder swap, not just the chunker, is what closes the gap).

The AST routing carries the complementary win: code chunks preserve `def`/`class` boundaries, so target template files like `security.py` are indexed as whole, parseable units rather than half-functions; only a definition over the size limit is split, inside, at syntax boundaries. Together — AST boundaries plus Voyage's wide window — the hybrid strategy indexes the full 514-document corpus with no silent content loss.
