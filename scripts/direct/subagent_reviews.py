"""Count the findings of subagent reviews that the findings ledger does not hold."""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum, auto
from typing import NamedTuple

from scripts.direct import pass_record


class NoReadableCount(NamedTuple):
    """A review result that does not state how many findings the review raised."""


class Statement(Enum):
    """The meaning of a clause that gives no count of new findings."""

    NO_FINDING = auto()
    OLD_FINDINGS_CLOSED = auto()
    FINDINGS_RAISED = auto()


NUMBERS = {word: value for value, word in enumerate(
    ("no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"))}
_NUMBER = rf"(?:\d+|{'|'.join(NUMBERS)})"
_NOUN = "(?:finding|point|fault|defect|issue)s?"
_SEVERITY = "(?:blocker|blocking|critical|serious|high|major|medium|moderate|minor|low|small|nit|style|form|info|p[0-4])s?"
_SETTLED = "(?:closed|fixed|repaired|accepted)"
# A comment that holds a number can name more findings, so it makes the clause unreadable.
_COMMENT = rf"\((?![^()]*\b{_NUMBER}\b)[^()]*\)"
_SEPARATOR = re.compile(r"(?:[,;:]|\.(?= |$)|\band\b)(?![^()]*\))")
# Only a severity count can name its outcome: "2 nits accepted" counts 2, and "2 accepted" names old findings.
_COUNT = re.compile(rf"(?P<number>{_NUMBER})(?= [a-z])(?: new)?(?: (?P<severity>{_SEVERITY}))?(?: {_NOUN})?(?: new)?"
                    + rf"(?(severity)(?: (?:{_SETTLED}|open|stays?))?)(?: {_COMMENT})?")
_STATEMENTS = (
    (re.compile(rf"clean|pass|approved?|accepted|ready|closed|fixed|(?:0|no) open(?: {_NOUN})?"
                + rf"|all(?: {_NUMBER})?(?: {_NOUN})? (?:closed|fixed)|(?P<settled>{_NUMBER}) of (?P=settled)(?: {_NOUN})? {_SETTLED}"),
     Statement.NO_FINDING),
    (re.compile(rf"both(?: {_NOUN})? (?:closed|fixed)|{_NUMBER}(?: {_NOUN})? {_SETTLED}"), Statement.OLD_FINDINGS_CLOSED),
    (re.compile("approved? with fixes|request changes|(?:all|both) (?:repaired|accepted)"), Statement.FINDINGS_RAISED),
)


def named_findings(result: str) -> int | NoReadableCount:
    """Count the new findings that a review result names. Each clause must have a known form."""
    totals: set[int] = set()
    severities: list[int] = []
    statements: set[Statement] = set()
    for part in _SEPARATOR.split(" ".join(result.casefold().split())):
        clause = part.strip()
        if not clause:
            continue
        if count := _COUNT.fullmatch(clause):
            word = count["number"]
            number = NUMBERS[word] if word in NUMBERS else int(word)
            if count["severity"]:
                severities.append(number)
            else:
                totals.add(number)
            continue
        meanings = [meaning for form, meaning in _STATEMENTS if form.fullmatch(clause)]
        if not meanings:
            return NoReadableCount()
        statements.update(meanings)
    # A total and its breakdown name the same findings.
    if severities:
        totals.add(sum(severities))
    if len(totals) > 1:
        return NoReadableCount()
    named = sum(totals)
    if named:
        return named
    # "No blocker" alone does not exclude a minor finding.
    says_none = Statement.NO_FINDING in statements or (bool(totals) and not severities)
    return 0 if says_none and Statement.FINDINGS_RAISED not in statements else NoReadableCount()


@dataclass(frozen=True)
class SubagentReview:
    """One completed subagent review of a phase."""

    instance_id: str
    activity: str
    result: str
    started_at: float
    finished_at: float

    @property
    def reference(self) -> str:
        """The words in a finding's detail that assign the finding to this review."""
        return f"subagent review {self.instance_id[:8]}"


_REFERENCE = re.compile(r"subagent review [0-9a-f]{8}\b")


def finished_review(event: Mapping[str, object]) -> SubagentReview:
    """Read a review from its activity_finished event."""
    return SubagentReview(
        pass_record.string(event.get("activity_instance_id")),
        " ".join(pass_record.string(event.get("activity_text")).split()),
        " ".join(pass_record.string(event.get("activity_result")).split()),
        pass_record.number(event.get("activity_started_at")),
        pass_record.number(event.get("timestamp_epoch")),
    )


def outside_ledger(reviews: Collection[SubagentReview], findings: Iterable[Mapping[str, object]]) -> list[SubagentReview]:
    """Return the reviews that have no code finding in the ledger.

    A finding whose detail holds a review reference belongs only to that review.
    Another worker finding belongs to each review that started before it opened,
    until the next review starts after that review's end.
    """
    assigned: set[str] = set()
    opened: list[float] = []
    for finding in findings:
        if reference := _REFERENCE.search(pass_record.string(finding.get("detail"))):
            assigned.add(reference[0])
        elif finding.get("caught_by") in ("worker", "both"):
            opened.append(pass_record.number(finding.get("opened_at")))

    def recorded(review: SubagentReview) -> bool:
        next_start = min((other.started_at for other in reviews
                          if other is not review and other.started_at >= review.finished_at), default=float("inf"))
        return review.reference in assigned or any(review.started_at <= at < next_start for at in opened)

    return [review for review in reviews if not recorded(review)]
