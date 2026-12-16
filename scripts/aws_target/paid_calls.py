"""Count each paid Cost Explorer request."""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar


class CostExplorerAttempts:
    """Reserve each CLI attempt against the ledger for this Cost Explorer read."""

    def __init__(self, reserve: Callable[[bool], None], retries: int) -> None:
        self._reserve: Callable[[bool], None] = reserve
        self.retries: int = retries
        self.count: int = 0

    def start(self) -> None:
        self._reserve(self.count == 0)
        self.count += 1


cost_explorer_attempts: ContextVar[CostExplorerAttempts | None] = ContextVar('cost_explorer_attempts', default=None)


@contextmanager
def count_cost_explorer_attempts(reserve: Callable[[bool], None], retries: int) -> Generator[CostExplorerAttempts]:
    attempts = CostExplorerAttempts(reserve, retries)
    token = cost_explorer_attempts.set(attempts)
    try:
        yield attempts
    finally:
        cost_explorer_attempts.reset(token)
