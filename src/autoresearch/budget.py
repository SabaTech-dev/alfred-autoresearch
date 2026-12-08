"""Per-experiment budget guard (QW3).

A Budget caps wall-clock time, iterations and API calls for one experiment
segment, karpathy-style: a fixed budget is both a cost control and a
comparability guarantee. When the budget runs out the loop stops with an
explicit circuit breaker (BudgetExhaustedError / ``budget_exhausted`` state),
never a raw crash.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Budget:
    """Resource caps for one experiment segment. ``None`` means unlimited."""

    max_iterations: int | None = None
    max_wall_clock_seconds: float | None = None
    max_api_calls: int | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.max_iterations is not None:
            data["max_iterations"] = self.max_iterations
        if self.max_wall_clock_seconds is not None:
            data["max_wall_clock_seconds"] = self.max_wall_clock_seconds
        if self.max_api_calls is not None:
            data["max_api_calls"] = self.max_api_calls
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Budget | None:
        if not data:
            return None
        return cls(
            max_iterations=data.get("max_iterations"),
            max_wall_clock_seconds=data.get("max_wall_clock_seconds"),
            max_api_calls=data.get("max_api_calls"),
        )


class BudgetExhaustedError(RuntimeError):
    """Raised when a guarded action would exceed the experiment budget.

    This is the explicit circuit breaker, not a crash: the loop is expected
    to catch it, record ``budget_exhausted`` state and stop cleanly.
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
