"""Read List references from phase IDs and commit text."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum

TRAILER = "Change-Review"
# This cell marks a text-only entry from a delivery record.
RECORD_CELL = "from delivery record"
WORK_ITEM_TRAILER = f"{TRAILER}-Item"
SEPARATOR = " | "
_NONE = re.compile(r"^none\s*[—–-]+\s*(?P<why>\S.*)$")
REVIEW_LINE = re.compile(rf"^{TRAILER}:\s*(?P<value>.*)$", re.MULTILINE)
WORK_ITEM_LINE = re.compile(rf"^{WORK_ITEM_TRAILER}:[ \t]*(.*)$", re.MULTILINE)
LIST_ITEM = re.compile(r"L[1-9][0-9]*")
_LIST_DIGITS = r"[1-9][0-9]*\b(?![-.:]\d|,0\d{2}\b)"
LIST_SEPARATOR = r"[ \t]*(?:,[ \t]*(?:(?i:and|or)[ \t]+)?|(?i:\b(?:and|or))[ \t]+|[/+&][ \t]*)"
LIST_NUMBER = re.compile(rf"\b(?i:list)[ \t]+(?P<numbers>{_LIST_DIGITS}(?:{LIST_SEPARATOR}{_LIST_DIGITS})*)")
# The l10n prefix denotes localization.
_PHASE_ITEM = re.compile(r"^(?!l10n)l([1-9][0-9]*)(?![0-9])", re.IGNORECASE)
# Review trailers use the image store's 12-digit ID format.
_IMAGE_ID = re.compile(r"[0-9a-f]{12}")


@dataclass(frozen=True)
class ReadyNow:
    """The change needs no further live step."""


@dataclass(frozen=True)
class AfterStep:
    step: str


@dataclass(frozen=True)
class WorkListItem:
    """The List item that requested the work."""

    identity: str


class NoWorkListItem(Enum):
    UNNAMED = "no work item named"


@dataclass(frozen=True)
class ConflictingCheckpoints:
    first: str
    second: str


type CheckpointWorkItem = WorkListItem | NoWorkListItem | ConflictingCheckpoints


@dataclass(frozen=True)
class InvalidFastTrackRange:
    text: str


type FastTrackReferences = tuple[str, ...] | InvalidFastTrackRange


@dataclass(frozen=True)
class Visible:
    change: str
    check: str
    see: str
    readiness: ReadyNow | AfterStep = ReadyNow()
    image: str = ""
    work_item: WorkListItem | NoWorkListItem = NoWorkListItem.UNNAMED
    fallback_items: tuple[WorkListItem | ConflictingCheckpoints, ...] = ()
    reason_items: FastTrackReferences = ()
    from_record: bool = False

    def how(self) -> str:
        """Format the How to check cell."""
        stop = "" if self.check.endswith((".", "!", "?", ":")) else "."
        return f"{self.check}{stop} You see: {self.see}"


@dataclass(frozen=True)
class Invisible:
    why: str


@dataclass(frozen=True)
class Malformed:
    text: str


Entry = Visible | Invisible | Malformed


def parse(value: str) -> Entry:
    text = value.strip()
    if (none := _NONE.match(text)) is not None:
        return Invisible(none.group("why").strip())
    parts = [part.strip() for part in text.split(SEPARATOR)]
    from_record = len(parts) > 3 and parts[-1] == RECORD_CELL
    if from_record:
        _ = parts.pop()
    image = ""
    if len(parts) > 3 and parts[-1].startswith("image "):
        image = parts.pop().removeprefix("image ").strip()
        if _IMAGE_ID.fullmatch(image) is None:
            return Malformed(text)
    work_item: WorkListItem | NoWorkListItem = NoWorkListItem.UNNAMED
    if len(parts) > 3 and parts[-1].startswith("item "):
        identity = parts.pop().removeprefix("item ").strip()
        if LIST_ITEM.fullmatch(identity) is None:
            return Malformed(text)
        work_item = WorkListItem(identity)
    if len(parts) == 3 and all(parts):
        return Visible(parts[0], parts[1], parts[2], image=image, work_item=work_item, from_record=from_record)
    if (len(parts) == 4 and all(parts) and parts[3].startswith("after ")
            and (step := parts[3].removeprefix("after ").strip())):
        return Visible(parts[0], parts[1], parts[2], AfterStep(step), image, work_item, from_record=from_record)
    return Malformed(text)


def entries(message: str) -> list[Entry]:
    return [parse(found.group("value")) for found in REVIEW_LINE.finditer(message)]


def named_list_items(text: str) -> Iterable[str]:
    """Read List references in order."""
    for match in LIST_NUMBER.finditer(text):
        for number in re.finditer(r"[0-9]+", match["numbers"]):
            yield f"L{number[0]}"


def explicit_work_items(messages: Iterable[str]) -> set[WorkListItem]:
    trailers: set[WorkListItem] = set()
    rows: set[WorkListItem] = set()
    for message in messages:
        for trailer in WORK_ITEM_LINE.finditer(message):
            identity = trailer[1].strip()
            if LIST_ITEM.fullmatch(identity):
                trailers.add(WorkListItem(identity))
        for entry in entries(message):
            if isinstance(entry, Visible) and isinstance(entry.work_item, WorkListItem):
                rows.add(entry.work_item)
            elif isinstance(entry, Malformed) and "|" not in entry.text:
                # Older review lines name the item before the title.
                heading, separator, title = entry.text.partition(" — ")
                if separator and title and LIST_NUMBER.fullmatch(heading):
                    rows.update(WorkListItem(item) for item in named_list_items(heading))
    return trailers or rows


def named_work_items(messages: Iterable[str], subjects: Iterable[str]) -> frozenset[str]:
    """Read trailers first, then review lines, then subject references."""
    named = explicit_work_items(messages)
    if named:
        return frozenset(item.identity for item in named)
    return frozenset(item for subject in subjects for item in named_list_items(subject))


def phase_item(phase: str) -> str:
    """Read a List item from a phase ID such as l2607 or L2607p2."""
    match = _PHASE_ITEM.match(phase.strip())
    return f"L{match[1]}" if match else ""


class ItemConflict(ValueError):
    """The request item disagrees with the items that the commit text names."""


def resolve_items(phase: str, messages: Sequence[str], subjects: Sequence[str], *,
                  list_item: str | None = None, commit: str = "", merge_message: str = "",
                  own_message: str = "") -> tuple[str, ...]:
    """Read the phase ID, then trailers, the saved merge message and subjects; use the request item only last.

    own_message is the message of the delivered commit itself. The phase ID wins over the trailers of carried
    ancestors, but not over a different item that the delivered commit names.
    """
    phase_name = phase_item(phase)
    saved = tuple(sorted(named_work_items((merge_message,), ()))) if merge_message else ()
    if phase_name:
        own = tuple(sorted(named_work_items((own_message,), ()))) if own_message else ()
        if own and phase_name not in own:
            raise ItemConflict(f"{commit[:10]} names {', '.join(own)}, but its phase {phase} names {phase_name}; "
                               + "send it again with one item")
        inferred: tuple[str, ...] = (phase_name,)
    else:
        inferred = (tuple(sorted(named_work_items(messages, ()))) or saved
                    or tuple(sorted(named_work_items((), subjects))))
    if list_item:
        for named in (saved, inferred):
            if named and list_item not in named:
                raise ItemConflict(f"{commit[:10]} names {', '.join(named)}, but --list-item is {list_item}; "
                                   + "send it again with one item")
    return inferred or ((list_item,) if list_item else ())


def commit_items(subject: str, message: str) -> tuple[str, ...]:
    """The List items that one commit names."""
    return resolve_items("", [message], [subject])


def item_commits(item: str, commits: Sequence[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """The (hash, subject, message) commits of one item: those that name it, else those that name no item, else all."""
    named = [(commit, commit_items(commit[1], commit[2])) for commit in commits]
    return ([commit for commit, items in named if item in items]
            or [commit for commit, items in named if not items] or list(commits))
