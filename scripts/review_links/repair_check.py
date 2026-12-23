"""Decide when a background index repair must run."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from scripts.review_links import studio_cache


@dataclass
class RepairCheck:
    """Skip a repair while its folders are unchanged. Run it again while work is left."""

    read_stamps: Callable[[], object]
    _checked: object = field(default=None, init=False)
    _next_full_check: float = field(default=-math.inf, init=False)

    def due(self) -> bool:
        """The full check finds a file that changed in place, because its folder stamp stays the same."""
        if self._checked is None or time.monotonic() >= self._next_full_check:
            return True
        return self._stamps() != self._checked

    def run(self, repair: Callable[[], bool]) -> None:
        """Keep the stamps only when the repair reports no work left."""
        # A change during the repair differs from these stamps, so the next check runs again.
        before = self._stamps()
        self._checked = None
        if repair():
            self._next_full_check = time.monotonic() + studio_cache.idle_build_seconds()
            self._checked = before

    def _stamps(self) -> object:
        """An unreadable folder or setting gives no stamp, so its repair stays due and reports the error."""
        try:
            return self.read_stamps()
        except (OSError, ValueError):
            return None
