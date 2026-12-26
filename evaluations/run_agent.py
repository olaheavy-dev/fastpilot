"""Run the golden Agent tasks through a running backend's ``POST /agent/stream`` and read the verdicts.

Per task: ``success`` is the agent's final verdict (with self-correction) and ``first_attempt_ok`` whether the
first execution already exited 0 (the success rate without self-correction). A task that comes back rate limited,
or whose request fails (a 5xx or a dropped connection, #114), is asked once more; twice raises
``EvaluationContaminated`` (the backends of an evaluation run with the Agent rate limits off, so this means
something is wrong). Errors carry task ids only.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import requests

from evaluations.run_rag import EvaluationContaminated

AGENT_CALLS = 5  # an estimate per task: plan, write, up to two fixes, explain
# Measured 26 Dec 2026 at the price from 1 Jan 2027: $0.0132 a call. Three calls ($0.039) when the first try works;
# charged for all five.
USD_PER_AGENT_TASK = 0.066
STREAM_TIMEOUT_SECONDS = 300

PostStream = Callable[[str, dict], Iterable[str]]


@dataclass(frozen=True)
class TaskResult:
    success: bool
    first_attempt_ok: bool
    attempts: int


@dataclass(frozen=True)
class AgentResult:
    per_task: dict[str, TaskResult]


def http_stream(url: str, payload: dict) -> Iterable[str]:
    with requests.post(url, json=payload, stream=True, timeout=STREAM_TIMEOUT_SECONDS) as response:
        response.raise_for_status()
        yield from response.iter_lines(decode_unicode=True)


def _read(lines: Iterable[str]) -> tuple[TaskResult, bool]:
    """The task's result and whether it does not count (rate limited, errored, refused, no verdict)."""
    first_exit: int | None = None
    done: dict[str, Any] | None = None
    event = ""
    for line in lines:
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            try:
                data = json.loads(line.split(":", 1)[1].strip())
            except ValueError:
                continue
            if event == "exec_result" and first_exit is None:
                first_exit = data.get("exit_code")
            elif event == "done":
                done = data
    if done is None:  # the stream ended without a verdict
        return TaskResult(False, False, 0), True
    result = TaskResult(
        success=bool(done.get("success")), first_attempt_ok=first_exit == 0, attempts=int(done.get("attempts", 0))
    )
    return result, bool(done.get("rate_limited") or done.get("error") or done.get("refused"))


def run(tasks: list[dict], *, base_url: str, budget: Any, post_stream: PostStream | None = None) -> AgentResult:
    """Run each ``{"id", "task"}`` once (twice if rate limited). ``BudgetExceeded`` is not caught."""
    post_stream = post_stream or http_stream
    results: dict[str, TaskResult] = {}
    for task in tasks:
        for attempt in (1, 2):
            budget.charge(model_calls=AGENT_CALLS, usd=USD_PER_AGENT_TASK)
            try:  # the stream is read lazily, so a 5xx or a connection dropped part-way surfaces here
                result, limited = _read(post_stream(f"{base_url}/agent/stream", {"task": task["task"]}))
            except requests.RequestException:  # not a verdict: ask once more, as run_rag does (#114)
                result, limited = TaskResult(False, False, 0), True
            if not limited:
                break
            if attempt == 2:
                raise EvaluationContaminated(f"evaluation contaminated at agent task {task['id']}")
        results[task["id"]] = result
    return AgentResult(per_task=results)


def success_rates(result: AgentResult) -> dict[str, float]:
    """Success with self-correction, first-attempt-only success, and their difference (the augmentation result)."""
    n = len(result.per_task)
    on = sum(t.success for t in result.per_task.values()) / n
    off = sum(t.first_attempt_ok for t in result.per_task.values()) / n
    return {"success_with_correction": round(on, 3), "success_first_attempt_only": round(off, 3),
            "self_correction_delta": round(on - off, 3)}
