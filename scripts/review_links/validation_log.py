"""Identify where a List item's validation results start in the Review log."""

from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class ValidationLogStart:
    first_result_index: int


class LegacyValidationLog(StrEnum):
    MOVE_MARKER = 'use the List move entry'
