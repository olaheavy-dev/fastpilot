"""Shared script bootstrap: sys.path + telemetry off.

Importing this module (a) puts the repository root on sys.path so scripts can
``import app.config``, and (b) loads ``app`` first, which turns library telemetry off.
"""

import sys
from pathlib import Path

_SUBMISSION_DIR = Path(__file__).resolve().parent.parent
if str(_SUBMISSION_DIR) not in sys.path:
    sys.path.insert(0, str(_SUBMISSION_DIR))

import app  # noqa: E402,F401  (telemetry off before any haystack import, #64)
