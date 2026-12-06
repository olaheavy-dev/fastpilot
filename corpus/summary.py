"""The run summary: one short Markdown page of what each stage did, written at the end of every refresh run.

It goes to ``$GITHUB_STEP_SUMMARY`` in the workflow, else to ``<work_dir>/summary.md``. It holds stage names,
statuses, counts, reason codes, warning codes, the tag and the spend only (never corpus text; the Task 2.6
marker test checks it), so a quiet month (``no-change``) leaves a readable record and nothing else.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from corpus import manifest as manifests
from corpus.issues import KNOWN_REASONS, WARNING_CODES

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}\Z")
_TAG_RE = re.compile(r"^corpus-\d{4}-\d{2}-\d{2}(\.\d+)?\Z")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def render(work_dir: Path) -> str:
    lines = ["## Corpus refresh run", ""]
    spent: dict | None = None
    for stage in manifests.STAGES:
        try:
            found = manifests.read(stage, work_dir)
        except ValueError:
            lines.append(f"- {stage}: unreadable manifest")
            continue
        if found is None:
            continue
        parts = [f"- {stage}: {found.status}"]
        counts = ", ".join(f"{k}={v}" for k, v in sorted(found.counts.items()) if _NAME_RE.match(k) and _is_int(v))
        if counts:
            parts.append(f"({counts})")
        reason = found.details.get("reason")
        if found.status == "failed" and isinstance(reason, str):
            parts.append(f"reason: {reason if reason in KNOWN_REASONS else 'unknown'}")
        tag = found.details.get("tag")
        if isinstance(tag, str) and _TAG_RE.match(tag):
            parts.append(f"tag: {tag}")
        lines.append(" ".join(parts))
        warnings = [w for w in found.details.get("warnings", []) if w in WARNING_CODES]
        lines += [f"  - warning: {w}" for w in warnings]
        if isinstance(found.details.get("spent"), dict):
            spent = found.details["spent"]
    if spent:
        usd = spent.get("usd")
        lines += [
            "",
            f"Spend: ${usd:.2f}, {int(spent.get('model_calls') or 0)} model calls, "
            f"{int(spent.get('embed_tokens') or 0)} embedding tokens"
            if isinstance(usd, (int, float))
            else "Spend: not recorded",
        ]
    return "\n".join(lines) + "\n"


def write(work_dir: Path) -> Path:
    """Append the summary to ``$GITHUB_STEP_SUMMARY`` (a file the workflow provides) or write ``summary.md``."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    text = render(work_dir)
    if target:
        path = Path(target)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)
        return path
    path = Path(work_dir) / "summary.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
