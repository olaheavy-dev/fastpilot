"""`import corpus` turns third-party telemetry off before Haystack loads (#64).

Same check as tests/test_telemetry.py, for the corpus entry point: `python -m corpus.refresh` in CI
imports `corpus` first, so `corpus/__init__.py` must import `app` before anything else. Checked in a
fresh, non-pytest process, because the libraries decide at import time.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VARS = (
    "HAYSTACK_TELEMETRY_ENABLED",
    "OPIK_SENTRY_ENABLE",
    "HF_HUB_DISABLE_TELEMETRY",
    "OPIK_CONNECTION_MONITOR_PING_INTERVAL",
)


def _run(code: str, **extra_env: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in VARS and not k.startswith("PYTEST")}
    env.update(extra_env)
    done = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, text=True, check=True)
    return done.stdout.strip().splitlines()[-1]  # the result is the last line printed


# `corpus` first, then the telemetry modules: nothing may import Haystack or Opik before `app` has run.
CHECK = (
    "import corpus, corpus.index, corpus.refresh, corpus.store; "
    "import haystack.telemetry._telemetry as t, sentry_sdk, huggingface_hub.constants as hf; "
    "print(t.telemetry is None, sentry_sdk.get_client().is_active(), hf.HF_HUB_DISABLE_TELEMETRY)"
)


def test_telemetry_is_off_once_corpus_is_imported():
    assert _run(CHECK) == "True False True"


def test_an_env_file_cannot_switch_telemetry_back_on_for_corpus():
    on = {"HAYSTACK_TELEMETRY_ENABLED": "true", "OPIK_SENTRY_ENABLE": "true", "HF_HUB_DISABLE_TELEMETRY": "0"}
    assert _run(CHECK, **on) == "True False True"


def test_corpus_imports_app_before_anything_else():
    lines = (ROOT / "corpus" / "__init__.py").read_text().splitlines()
    first_import = next(line for line in lines if line.startswith(("import ", "from ")))
    assert first_import.startswith("import app")
