"""Write the public golden set (ids, questions, sources) from the private full file.

The full file holds the reference answers and context text of real GitHub threads; it is never committed.
Point at it with ``--full`` or ``FASTPILOT_GOLDEN_FULL``. Each source's ``content_sha256`` is the corpus's
document hash, read from the documents the golden set was written against (``--corpus-dir`` or
``FASTPILOT_MAY_CORPUS_DIR``: the processed folder that ``corpus.build.load_documents`` reads).

    uv run python scripts/strip_golden.py          # write
    uv run python scripts/strip_golden.py --check  # compare the committed file with a fresh strip
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from corpus.build import load_documents  # noqa: E402
from evaluations import golden  # noqa: E402


def document_hashes(corpus_dir: Path) -> dict[str, str]:
    """``file_path`` -> document ``content_sha256`` for every document under ``corpus_dir``."""
    documents = load_documents(corpus_dir, require_all_sources=True)
    return {d.meta["file_path"]: d.meta["content_sha256"] for d in documents}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Strip the full golden set to its public form.")
    ap.add_argument("--full", default=os.environ.get(golden.FULL_ENV), help="the private full golden file")
    ap.add_argument("--corpus-dir", default=os.environ.get("FASTPILOT_MAY_CORPUS_DIR"), help="the processed corpus")
    ap.add_argument("--out", default=str(golden.PUBLIC_PATH), help="the public file to write or check")
    ap.add_argument("--check", action="store_true", help="fail if the public file differs from the stripped full file")
    args = ap.parse_args(argv)
    if not args.full or not args.corpus_dir:
        ap.error(f"pass --full and --corpus-dir, or set {golden.FULL_ENV} and FASTPILOT_MAY_CORPUS_DIR")

    full = json.loads(Path(args.full).expanduser().read_text())
    hashes = document_hashes(Path(args.corpus_dir).expanduser())
    expected = json.dumps(golden.strip(full, hashes), indent=2) + "\n"
    out = Path(args.out)
    if args.check:
        if not out.exists() or out.read_text() != expected:
            print(f"{out} is out of date; run scripts/strip_golden.py and commit it")
            return 1
        print(f"{out} matches the full golden file")
        return 0
    out.write_text(expected)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
