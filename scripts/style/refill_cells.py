"""Maintain coverage cells without changing judgment decisions."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from scripts.style.refill_facts import RefillFacts

CellState = Literal["current", "stale", "open", "awaiting merge"]


JUDGMENT_READER_VERSION = 2


@dataclass
class JudgmentCells:
    """Track the coverage domain for one catalog observation."""

    facts: RefillFacts
    view: str
    crate: str | None = None
    used: set[tuple[str, str]] = field(default_factory=set, init=False)

    def finish(self, rules: Iterable[str], crate: str | None, *, all_rules: bool = False) -> None:
        """Remove vanished membership only within the requested coverage domain."""
        observed = tuple(rules)
        def publish() -> None:
            _ = self.facts.rust("save-domain", {
                "catalog": self.facts.catalog, "view": self.view, "rules": observed,
                "owner": crate, "used": sorted(self.used), "all_rules": all_rules})
        self.facts.publish(publish)
