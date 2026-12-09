"""The refresh's spend counter when several threads charge it at once (parallel RAG scoring, #118)."""

from __future__ import annotations

import dataclasses
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from corpus.budget import Budget, BudgetExceeded
from corpus.config import RefreshConfig


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1")


class _SlowReads(dict):
    """Totals whose reads yield to other threads: a read-then-write without a lock loses counts every time."""

    def __getitem__(self, key):
        value = super().__getitem__(key)
        time.sleep(0)
        return value


def test_charges_from_many_threads_are_all_counted(cfg):
    budget = Budget(dataclasses.replace(cfg, max_model_calls=10**9))
    budget._spent = _SlowReads(budget._spent)

    def charge_many(_: int) -> None:
        for _ in range(500):
            budget.charge(model_calls=1)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(charge_many, range(8)))
    assert budget.spent()["model_calls"] == 4_000


def test_a_charge_that_crosses_the_limit_releases_the_lock(cfg):
    budget = Budget(dataclasses.replace(cfg, max_model_calls=1))
    with pytest.raises(BudgetExceeded):
        budget.charge(model_calls=2)
    raised: list[BaseException] = []

    def charge_again() -> None:
        try:
            budget.charge(model_calls=1)
        except BudgetExceeded as error:
            raised.append(error)

    thread = threading.Thread(target=charge_again)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()  # a lock left held would hang this charge
    assert len(raised) == 1


def test_spent_returns_a_copy(cfg):
    budget = Budget(cfg)
    budget.spent()["model_calls"] = 99
    assert budget.spent()["model_calls"] == 0
