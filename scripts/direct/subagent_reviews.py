"""Count the findings of review activities that the findings ledger does not hold."""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum, auto
from typing import NamedTuple, cast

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
# A comment that holds a number can name more findings, so it makes the clause unreadable.
_COMMENT = rf"\((?![^()]*\b{_NUMBER}\b)[^()]*\)"
_SEPARATOR = re.compile(r"([,;:]|\.(?= |$)|\band\b)(?![^()]*\))")
# Only a severity count can name its outcome: "2 nits accepted" counts 2, and "2 accepted" names old findings.
_COUNT = re.compile(rf"(?P<number>{_NUMBER})(?= [a-z])(?: new)?(?: (?P<severity>{_SEVERITY}))?(?: {_NOUN})?(?: new)?"
                    + rf"(?(severity)(?: (?:accepted|repaired|open))?)(?: {_COMMENT})?")
_SETTLED = "(?:closed|fixed|repaired|accepted)"
_STATEMENTS = (
    (re.compile(rf"clean|(?:style )?pass|approved?|accepted|ready|closed|fixed|(?:0|no) open(?: {_NOUN})?"
                + rf"|all(?: {_NUMBER})?(?: {_NOUN})? (?:closed|fixed)|(?P<settled>{_NUMBER}) of (?P=settled)(?: {_NOUN})? {_SETTLED}"),
     Statement.NO_FINDING),
    (re.compile(rf"both(?: {_NOUN})? (?:closed|fixed)|{_NUMBER}(?: {_SEVERITY})?(?: {_NOUN})? (?:closed|fixed|stays?)"
                + rf"|{_NUMBER} (?:repaired|accepted)"),
     Statement.OLD_FINDINGS_CLOSED),
    # "2 findings repaired" can name new findings.
    (re.compile(rf"approved? with fixes|request changes|changes(?: requested)?|reject(?:ed)?|{_NUMBER} {_NOUN} (?:repaired|accepted)"
                + "|(?:all|both) (?:repaired|accepted)|(?:all )?(?:routed|moved)(?: to .+)?"),
     Statement.FINDINGS_RAISED),
)


def named_findings(result: str) -> int | NoReadableCount:
    """Count the new findings that a review result names. Each clause must have a known form."""
    totals: list[int] = []
    severities: dict[str, int] = {}
    statements: set[Statement] = set()
    total_has_breakdown = False
    parts = _SEPARATOR.split(" ".join(result.casefold().split()))
    for part, separator in zip(parts[::2], (*parts[1::2], ""), strict=True):
        clause = part.strip()
        if not clause:
            continue
        if count := _COUNT.fullmatch(clause):
            word = count["number"]
            number = NUMBERS[word] if word in NUMBERS else int(word)
            if count["severity"]:
                severity = count["severity"].removesuffix("s")
                if severity in severities:
                    # The second count can repeat findings of the first one.
                    return NoReadableCount()
                severities[severity] = number
            else:
                totals.append(number)
                total_has_breakdown = separator == ":" and not severities
            continue
        meanings = [meaning for form, meaning in _STATEMENTS if form.fullmatch(clause)]
        if not meanings:
            return NoReadableCount()
        statements.update(meanings)
    if len(totals) > 1:
        return NoReadableCount()
    if not any((*totals, *severities.values())):
        # "No blocker" alone does not exclude a minor finding.
        says_none = Statement.NO_FINDING in statements or bool(totals) or len(severities) > 1
        return 0 if says_none and Statement.FINDINGS_RAISED not in statements else NoReadableCount()
    if totals and severities and not (total_has_breakdown and totals[0] == sum(severities.values())):
        return NoReadableCount()
    return totals[0] if totals else sum(severities.values())


@dataclass(frozen=True)
class Review:
    """One review activity of a phase."""

    instance_id: str
    activity: str
    started_at: float

    @property
    def reference(self) -> str:
        """The words in a finding's detail that assign the finding to this review."""
        return f"subagent review {self.instance_id[:8]}"


@dataclass(frozen=True)
class CompletedReview(Review):
    """A review that gave a result."""

    result: str
    finished_at: float


@dataclass(frozen=True)
class ReviewWithoutResult(Review):
    """A review that is not closed, was interrupted, or ended with an error. Its findings are not known."""


_REFERENCE = re.compile(r"subagent review [0-9a-f]{8}\b")


def _activity(event: Mapping[str, object]) -> str:
    return " ".join(pass_record.string(event.get("activity_text")).split())


def completed_reviews(events: Iterable[Mapping[str, object]], phase_instance: str, label: str) -> list[CompletedReview]:
    """Read the completed activities with this label."""
    return [
        CompletedReview(
            pass_record.string(event.get("activity_instance_id")),
            _activity(event),
            pass_record.number(event.get("activity_started_at")),
            " ".join(pass_record.string(event.get("activity_result")).split()),
            pass_record.number(event.get("timestamp_epoch")),
        )
        for event in events
        if event.get("event_type") == "activity_finished" and event.get("status") == "completed"
        and event.get("phase_instance_id") == phase_instance and event.get("activity_label") == label
    ]


def reviews_without_result(events: Collection[Mapping[str, object]], phase_instance: str, label: str,
                           findings: Iterable[Mapping[str, object]]) -> list[ReviewWithoutResult]:
    """Read the activities with this label whose result is not known. A canceled review has no result to know.

    A finding that names the review settles it.
    A completed review with the same activity text that started in the same second or later also settles it.
    """
    # The finish event of an activity replaces its start event.
    latest = {
        pass_record.string(event.get("activity_instance_id")): event
        for event_type in ("activity_started", "activity_finished")
        for event in events
        if event.get("event_type") == event_type
        and event.get("phase_instance_id") == phase_instance and event.get("activity_label") == label
    }
    reviews = [
        ReviewWithoutResult(instance_id, _activity(event), pass_record.number(event.get("activity_started_at")))
        for instance_id, event in latest.items() if event.get("status") not in ("completed", "canceled")
    ]
    completed = completed_reviews(events, phase_instance, label)
    named = {reference for finding in findings for reference in _references(finding)}
    return [
        review for review in reviews
        if review.reference not in named
        and not any(other.activity == review.activity and int(other.started_at) >= int(review.started_at) for other in completed)
    ]


def _references(finding: Mapping[str, object]) -> list[str]:
    """Return the review references in the detail of a finding."""
    return cast(list[str], _REFERENCE.findall(pass_record.string(finding.get("detail"))))


def _sources(reviews: Collection[CompletedReview], opened_at: float) -> list[CompletedReview]:
    """Return the reviews that a finding without a reference comes from.

    They are the last review that ended before the finding opened, and the ended reviews that overlap it.
    If no review ended before, they are the reviews that ran at that time.
    """
    ended = [review for review in reviews if review.finished_at <= opened_at]
    if not ended:
        return [review for review in reviews if review.started_at <= opened_at]
    last = max(ended, key=lambda review: review.finished_at)
    return [review for review in ended if review is last or review.finished_at > last.started_at]


def outside_ledger(reviews: Collection[CompletedReview], findings: Iterable[Mapping[str, object]]) -> list[CompletedReview]:
    """Return the reviews that have no code finding in the ledger.

    A finding whose detail holds review references belongs only to those reviews.
    """
    recorded: set[str] = set()
    for finding in findings:
        if references := _references(finding):
            recorded.update(references)
        elif finding.get("caught_by") in ("worker", "both"):
            recorded.update(review.reference for review in _sources(reviews, pass_record.number(finding.get("opened_at"))))
    return [review for review in reviews if review.reference not in recorded]
