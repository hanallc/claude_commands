"""Keep work until its thread holds no lock of an open scope.

Work that waits for a lock can cause a deadlock while its thread holds a lock that comes later in the lock order.
"""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from threading import local


class _Scope(local):
    def __init__(self) -> None:
        self.kept: list[Callable[[], object]] | None = None


_scope = _Scope()


@contextmanager
def lock_scope() -> Generator[None]:
    """Open this scope before a lock. The end of the outermost scope runs the kept work, also after an error."""
    if _scope.kept is not None:
        yield
        return
    kept = _scope.kept = []
    try:
        yield
    finally:
        _scope.kept = None
        for action in kept:
            _ = action()


def run_after_locks(action: Callable[[], object]) -> None:
    """Run the action now, or after the last lock of the open scope ends."""
    if _scope.kept is None:
        _ = action()
    else:
        _scope.kept.append(action)
