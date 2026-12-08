"""Stage manifests: what each refresh stage did, written as JSON under ``<work_dir>/manifests/``.

A stage starts only if **every** earlier stage in ``STAGES`` has a manifest from **this** run with status
``ok`` (``require_ok``). So a rerun cannot build on a failed stage, on a ``no-change`` decision, or on
manifests another run left in the same folder (Review Focus 2). All manifests go into the published
version (``manifests.tar.gz``) or, for a failed run, the private bucket (``runs/<run_id>/``).
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

STAGES: tuple[str, ...] = (
    "check-changes",
    "fetch",
    "validate",
    "build",
    "index",
    "golden-health",
    "evaluate",
    "decide",
    "publish",
)
STATUSES = ("ok", "failed", "no-change")


class StageNotReady(RuntimeError):
    """An earlier stage's manifest is missing, unreadable, from another run, or not ``ok``."""


@dataclass(frozen=True)
class Manifest:
    stage: str
    run_id: str
    status: Literal["ok", "failed", "no-change"]
    counts: dict[str, int] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    started: str = ""  # ISO 8601, UTC; the runner fills both timings
    finished: str = ""


def manifest_path(stage: str, work_dir: Path) -> Path:
    return Path(work_dir) / "manifests" / f"{stage}.json"


def write(m: Manifest, work_dir: Path) -> Path:
    """Write the manifest atomically (a temporary file, then a rename), so a crash never leaves half a file."""
    if m.status not in STATUSES:
        raise ValueError(f"unknown status {m.status!r}")
    path = manifest_path(m.stage, work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(m), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def read(stage: str, work_dir: Path) -> Manifest | None:
    """The stage's manifest, or ``None`` if there is none. A file that does not parse raises ``ValueError``."""
    path = manifest_path(stage, work_dir)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        manifest = Manifest(**raw)
    except (ValueError, TypeError) as error:
        raise ValueError(f"manifest for {stage} does not parse") from error
    if manifest.status not in STATUSES:
        raise ValueError(f"manifest for {stage} has an unknown status")
    return manifest


def clear_from(stage: str, work_dir: Path) -> None:
    """Delete the manifests of ``stage`` and every stage after it (run before a stage starts)."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    for later in STAGES[STAGES.index(stage) :]:
        manifest_path(later, work_dir).unlink(missing_ok=True)


def require_ok(stage: str, work_dir: Path, run_id: str) -> Manifest | None:
    """Check every stage before ``stage``; return the one straight before it (``None`` for the first stage)."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    previous: Manifest | None = None
    for earlier in STAGES[: STAGES.index(stage)]:
        try:
            m = read(earlier, work_dir)
        except ValueError:
            raise StageNotReady(f"{stage}: the {earlier} manifest does not parse") from None
        if m is None:
            raise StageNotReady(f"{stage}: no {earlier} manifest")
        if m.run_id != run_id:
            raise StageNotReady(f"{stage}: the {earlier} manifest is from another run ({m.run_id})")
        if m.status != "ok":
            raise StageNotReady(f"{stage}: {earlier} ended {m.status}")
        previous = m
    return previous
