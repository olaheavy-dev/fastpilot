"""Fetch the private golden file (with the reference answers): ``python -m corpus.golden_file --out <path>``.

The workflow runs it before the refresh with the read-only bucket keys. The file is loaded together with the
public one, so a missing or mismatched file stops the run before any paid call. Only fixed text and an exception
type are printed: the reference answers are private.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from corpus.stages.check_changes import open_store
from corpus.store import CorpusStore, FakeStore
from evaluations import golden

GOLDEN_KEY = "eval/golden_full.json"


def fetch(store: CorpusStore | FakeStore, dest: Path) -> None:
    """Download the full golden file to ``dest`` and check it; on any failure nothing is left at ``dest``."""
    try:
        store.download(GOLDEN_KEY, dest)
        golden.load(full=dest)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m corpus.golden_file", allow_abbrev=False)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        fetch(open_store(), args.out)
    except Exception as error:  # noqa: BLE001 (only the type: the text may quote a reference answer or a host)
        print(f"golden file failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print("golden file ready")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
