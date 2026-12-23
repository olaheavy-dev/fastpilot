"""Our code must never swap Python's ``ssl.SSLContext`` class.

``truststore`` is in the lock because ``langsmith`` needs it. Its ``inject_into_ssl()`` replaces the class for the
whole process; a client library loaded before the swap keeps the old class, and creating a boto3 client then fails
with ``RecursionError`` (23 Dec 2026). Making the swap earlier only hides this, because it then depends on import
order. The cases run in a fresh Python process, because the swap is global.
"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

CASES = {
    "script bootstrap": "sys.path.insert(0, 'scripts'); import _bootstrap",
    "github session": "from corpus.sources.github import make_session; make_session('token')",
    "evaluation environment": "from evaluations.instruments.eval_common import load_environment; load_environment()",
}


@pytest.mark.parametrize("load", CASES.values(), ids=CASES.keys())
def test_ssl_context_is_never_replaced(load: str) -> None:
    code = f"import ssl, sys; before = ssl.SSLContext; {load}; assert ssl.SSLContext is before, 'class replaced'"
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]


def test_no_source_file_swaps_the_ssl_class() -> None:
    folders = ("app", "corpus", "evaluations", "frontend", "runner", "scripts")
    files = [path for folder in folders for path in (ROOT / folder).rglob("*.py")]
    assert files
    assert [str(path.relative_to(ROOT)) for path in files if "inject_into_ssl" in path.read_text("utf-8")] == []
