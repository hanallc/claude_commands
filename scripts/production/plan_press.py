"""Keep the last Plan press and the results that its retries must preserve."""

import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal, TypedDict, cast

from scripts.lib import atomic_file
from scripts.production import record_store, staff


type ApprovalButton = Literal["Work on now", "Add to queue"]


@dataclass(frozen=True)
class Started:
    """The page delivers the saved notice to the owner."""

    notice: str


@dataclass(frozen=True)
class Moved:
    """The item has its place in the owner's queue."""


@dataclass(frozen=True)
class Unchanged:
    reason: str


@dataclass(frozen=True)
class Refused:
    """The plan's producer must repair the item. A repeat cannot help."""


@dataclass(frozen=True)
class Failed:
    """The next repeat tries this line again."""

    error: str


type ButtonResult = Started | Moved | Unchanged | Refused | Failed


@dataclass(frozen=True)
class LineResult:
    number: int
    title: str
    made: bool
    result: ButtonResult


@dataclass(frozen=True)
class ProducerLine:
    title: str
    reason: str


@dataclass(frozen=True)
class PlanApprovalResult:
    revision: str
    lines: tuple[LineResult, ...]
    for_producer: tuple[ProducerLine, ...]
    approved: bool
    earlier: tuple[LineResult, ...] = ()


def approved_text(keeper: staff.StaffId, revision: str) -> Path:
    return record_store.state_root() / keeper / "approved-plans" / f"{revision}.md"


class NoPress(Enum):
    ABSENT = "no press"


class PressUnreadable(OSError):
    """The press file is damaged. The server keeps the request and repeats it, so the producer gets the alert."""


@dataclass(frozen=True)
class PlanPress:
    request: str
    button: ApprovalButton
    revision: str
    lines: tuple[LineResult, ...]
    replaced: tuple[str, ...]
    for_producer: tuple[ProducerLine, ...]
    # Items that the replaced presses started. Their start notices waited when this press began.
    earlier: tuple[LineResult, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class OpenPress(PlanPress):
    """The server still has work for this request."""


@dataclass(frozen=True)
class CompletePress(PlanPress):
    texts: dict[int, str]
    completed_at: datetime


type Press = NoPress | OpenPress | CompletePress


def path(keeper: staff.StaffId, identity: str) -> Path:
    return record_store.state_root() / keeper / "approved-plans" / f"{identity}.json"


class SavedItem(TypedDict):
    title: str
    made: bool
    kind: Literal["started", "moved", "unchanged", "refused"]
    reason: str
    notice: str


class SavedPress(TypedDict):
    request: str
    revision: str
    button: ApprovalButton
    items: dict[str, SavedItem]
    earlier: list[tuple[int, SavedItem]]
    replaced: list[str]
    for_producer: list[tuple[str, str]]
    complete: bool
    texts: dict[str, str]
    completed_at: str


def _item(line: LineResult) -> SavedItem:
    result = line.result
    return SavedItem(title=line.title, made=line.made,
                     kind="started" if isinstance(result, Started) else "moved" if isinstance(result, Moved)
                     else "refused" if isinstance(result, Refused) else "unchanged",
                     reason=result.reason if isinstance(result, Unchanged) else "",
                     notice=result.notice if isinstance(result, Started) else "")


def write(keeper: staff.StaffId, identity: str, press: OpenPress | CompletePress) -> None:
    saved = SavedPress(request=press.request, revision=press.revision, button=press.button,
                       items={str(line.number): _item(line) for line in press.lines if not isinstance(line.result, Failed)},
                       earlier=[(line.number, _item(line)) for line in press.earlier],
                       replaced=list(press.replaced), for_producer=[(issue.title, issue.reason) for issue in press.for_producer],
                       complete=isinstance(press, CompletePress), texts={}, completed_at="")
    if isinstance(press, CompletePress):
        saved["texts"] = {str(number): text for number, text in press.texts.items()}
        saved["completed_at"] = press.completed_at.isoformat()
    atomic_file.write_text_atomic(path(keeper, identity), json.dumps(saved) + "\n", new_file_mode=0o600)


def _result(item: SavedItem) -> ButtonResult:
    match item["kind"]:
        case "started":
            return Started(item["notice"])
        case "moved":
            return Moved()
        case "unchanged":
            return Unchanged(item["reason"])
        case "refused":
            return Refused()


def _line(number: int, item: SavedItem) -> LineResult:
    return LineResult(number, item["title"], item["made"], _result(item))


def read(keeper: staff.StaffId, identity: str) -> Press:
    source = path(keeper, identity)
    try:
        return _press(cast(SavedPress, json.loads(source.read_text(encoding="utf-8"))))
    except FileNotFoundError:
        return NoPress.ABSENT
    except (ValueError, LookupError, TypeError, AttributeError) as error:
        raise PressUnreadable(f"{source}: the press file is damaged: {error!r}") from error


def _press(saved: SavedPress) -> OpenPress | CompletePress:
    lines = tuple(_line(int(number), item) for number, item in saved["items"].items())
    earlier = tuple(_line(number, item) for number, item in saved["earlier"])
    problems = tuple(ProducerLine(title, reason) for title, reason in saved["for_producer"])
    if saved["complete"]:
        return CompletePress(saved["request"], saved["button"], saved["revision"], lines, tuple(saved["replaced"]),
                             problems, {int(number): text for number, text in saved["texts"].items()},
                             datetime.fromisoformat(saved["completed_at"]), earlier=earlier)
    return OpenPress(saved["request"], saved["button"], saved["revision"], lines, tuple(saved["replaced"]), problems,
                     earlier=earlier)
