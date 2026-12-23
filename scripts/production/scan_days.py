"""Count clean days and decide when to end the workflow scan."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum, auto


@dataclass(frozen=True)
class DayResult:
    day: date
    findings: int


class ScanEnd(Enum):
    CONTINUE = auto()
    REMOVE = auto()
    ASK = auto()


def with_result(days: tuple[DayResult, ...], result: DayResult) -> tuple[DayResult, ...]:
    """Add the findings from all scans on each date in nate's time zone."""
    totals: dict[date, int] = {}
    for scan in (*days, result):
        totals[scan.day] = totals.get(scan.day, 0) + scan.findings
    return tuple(DayResult(day, totals[day]) for day in sorted(totals))


def clean_days(days: tuple[DayResult, ...]) -> int:
    scanned = {scan.day for scan in days}
    with_findings = {scan.day for scan in days if scan.findings}
    if not with_findings:
        return len(scanned)
    last = max(with_findings)
    return sum(day > last for day in scanned)


def decide(days: tuple[DayResult, ...], *, started: date, today: date,
           clean_limit: int, ask_after: int, asked: bool) -> ScanEnd:
    if clean_days(days) >= clean_limit:
        return ScanEnd.REMOVE
    if not asked and (today - started).days >= ask_after:
        return ScanEnd.ASK
    return ScanEnd.CONTINUE
