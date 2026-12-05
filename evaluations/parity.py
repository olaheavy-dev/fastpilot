"""Compare a production-parity score with the recorded baseline, only when the same judge scored both."""

from __future__ import annotations

from typing import Any

NOT_COMPARABLE = "not comparable (different judge)"


def baseline_delta(
    aggregate: dict[str, float], baseline: dict[str, float], baseline_judge_model: str, judge_model: str
) -> dict[str, Any]:
    """Per-metric ``aggregate - baseline``, or ``NOT_COMPARABLE`` for each metric when the judges differ.

    A judge change must never pass for a quality change: two judges score the same answer differently.
    """
    if baseline_judge_model != judge_model:
        return {k: NOT_COMPARABLE for k in baseline}
    return {k: round(aggregate[k] - baseline[k], 4) for k in baseline}
