"""Spend limits for one refresh run: Gemini calls and dollars, Voyage embedding tokens.

Each stage charges what it spent through one ``Budget``; crossing any limit raises ``BudgetExceeded`` and the
runner writes a failed manifest with reason ``budget``. Model calls are charged before they are sent, so a
charge that crosses a limit may count calls that were never sent: the total errs high. Reaching a limit exactly is
allowed. The totals are locked, so several threads can charge one budget at once (parallel RAG scoring, #118).
``BudgetExceeded`` is the one exception for budget failures; ``corpus.categorise`` raises it too, with the
number of model calls its batch made in ``calls``.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from corpus.config import RefreshConfig


class BudgetExceeded(RuntimeError):
    """A spend limit was crossed. ``calls`` is how many model calls had been made (0 when not counted)."""

    reason = "budget"

    def __init__(self, message: str, calls: int = 0):
        super().__init__(message)
        self.calls = calls


class Budget:
    def __init__(self, cfg: RefreshConfig):
        self._limits = {
            "model_calls": cfg.max_model_calls,
            "usd": cfg.max_spend_usd,
            "embed_tokens": cfg.max_embed_tokens,
        }
        self._spent: dict[str, float] = {"model_calls": 0, "usd": 0.0, "embed_tokens": 0}
        self._lock = threading.Lock()

    def charge(self, model_calls: int = 0, usd: float = 0, embed_tokens: int = 0) -> None:
        """Add what was spent; raise ``BudgetExceeded`` if any total is now over its limit."""
        charges = {"model_calls": model_calls, "usd": usd, "embed_tokens": embed_tokens}
        if any(value < 0 for value in charges.values()):
            raise ValueError("a charge cannot be negative")
        with self._lock:
            for name, value in charges.items():
                self._spent[name] += value
            over = [name for name, limit in self._limits.items() if self._spent[name] > limit]
            calls = int(self._spent["model_calls"])
        if over:
            raise BudgetExceeded(f"spend limit crossed: {', '.join(over)}", calls)

    def seed(self, spent: dict) -> None:
        """Start from the totals an earlier process recorded (a ``--stage`` run carries the spend forward).

        Unknown or non-numeric entries are ignored; the totals are not checked against the limits here, the
        next ``charge`` does that.
        """
        with self._lock:
            for name in self._spent:
                value = spent.get(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                    self._spent[name] = value

    def spent(self) -> dict[str, float]:
        """The totals so far, for the manifest."""
        with self._lock:
            return dict(self._spent)
