"""Identify the List item that owns a report."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import cast

from scripts.production import staff


class InvestigationError(ValueError):
    """An investigation cannot accept the requested operation."""


@dataclass(frozen=True)
class ListDestination:
    """The List row that owns the report workflow."""

    keeper: staff.StaffId
    number: int

    def encode(self) -> str:
        return json.dumps((self.keeper, self.number))

    @staticmethod
    def decode(raw: str) -> ListDestination:
        match cast(object, json.loads(raw)):
            case [str(keeper), int(number)] if (keeper and Path(keeper).name == keeper
                                                and keeper not in (".", "..")
                                                and type(number) is int and number > 0):
                return ListDestination(staff.StaffId(keeper), number)
            case _:
                raise InvestigationError("invalid List destination")
