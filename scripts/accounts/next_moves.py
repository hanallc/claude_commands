"""The ordered, one-shot Claude group and Codex workers moves kept on the role-map host."""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from importlib import import_module
from pathlib import Path
from typing import Literal, Protocol, cast
from uuid import uuid4

from scripts.accounts import role_map
from scripts.lib import conf, user_zone
from scripts.lib.conf import UseConfiguredValue
from scripts.whoami import run_out


class NextMoveError(ValueError):
    """The next-move log or requested change is invalid or unavailable."""


class NextMoveCommit(Protocol):
    def commit(self, entries: tuple[NextMove, ...]) -> None: ...

    def commit_rule_replacement(self, entries: tuple[NextMove, ...], previous_id: str) -> None: ...


class NextMoveEdit(Protocol):
    def editing_next_moves(self) -> AbstractContextManager[NextMoveCommit]: ...


@dataclass(frozen=True)
class GroupPosition:
    value: int

    def __post_init__(self) -> None:
        value = cast(object, self.value)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise NextMoveError("next: position must be a positive integer")


@dataclass(frozen=True)
class AppendToGroup:
    """Add after the group's existing entries."""


@dataclass(frozen=True)
class InsertAt:
    position: GroupPosition


class GroupPositionOutOfRange(NextMoveError):
    group: NextMoveGroup
    requested: GroupPosition
    size: int

    def __init__(self, group: NextMoveGroup, requested: GroupPosition, size: int) -> None:
        self.group = group
        self.requested = requested
        self.size = size
        super().__init__(f"next: {group} has {size} entries; position {requested.value} is out of range")


def _check_group_position(group: NextMoveGroup, position: GroupPosition, size: int, *, insert: bool = False) -> None:
    if position.value > size + int(insert):
        raise GroupPositionOutOfRange(group, position, size)


APPEND_TO_GROUP = AppendToGroup()
FIRST_GROUP_POSITION = GroupPosition(1)


@dataclass(frozen=True)
class FixedHold:
    minutes: float

    def __post_init__(self) -> None:
        try:
            valid = not isinstance(self.minutes, bool) and self.minutes >= 0 and math.isfinite(self.minutes)
        except OverflowError:
            valid = False
        if not valid:
            raise NextMoveError("next: hold_minutes must be finite and nonnegative")


@dataclass(frozen=True)
class HalfPointHold:
    """Wait for an estimated half point of the selected account's allowance."""


HoldMode = FixedHold | HalfPointHold


@dataclass(frozen=True)
class PaceEstimate:
    points_per_hour: float


@dataclass(frozen=True)
class NoUsablePace:
    """Use the default because account history gives no positive pace."""


@dataclass(frozen=True)
class ResolvedHold:
    minutes: float
    source: FixedHold | PaceEstimate | NoUsablePace


@dataclass(frozen=True)
class StartedHold:
    at: datetime
    duration: ResolvedHold


@dataclass(frozen=True)
class HoldNotStarted:
    """This entry has no current resolved hold."""


HOLD_NOT_STARTED = HoldNotStarted()


@dataclass(frozen=True)
class WatchStateUnreadable:
    """Started holds cannot be shown because their state could not be read."""


class StartedHoldReader(Protocol):
    def started_next_move_holds(self, entries: tuple[NextMove, ...]) -> dict[str, StartedHold] | WatchStateUnreadable: ...


class GroupHoldResolver(Protocol):
    def group_half_point_hold(self, group: role_map.ClaudeGroup, now: datetime) -> ResolvedHold: ...


class AccountUsageRateReader(Protocol):
    def account_usage_rate(self, label: str, now: datetime, *, account_config: conf.ConfigRead) -> run_out.PageUsageRate: ...


def account_pace(label: str, now: datetime, *,
                 account_config: conf.ConfigRead) -> PaceEstimate | NoUsablePace:
    reader = cast(AccountUsageRateReader, cast(object, import_module("scripts.accounts.accounts")))
    rate = reader.account_usage_rate(label, now, account_config=account_config)
    # The page can show a zero rate; the hold uses the default for it.
    if isinstance(rate, run_out.NoUsageRate) or rate.points_per_hour <= 0:
        return NoUsablePace()
    return PaceEstimate(rate.points_per_hour)


def resolve_hold(mode: HoldMode, label: str, now: datetime, *,
                 account_config: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> ResolvedHold:
    if isinstance(mode, FixedHold):
        return ResolvedHold(mode.minutes, mode)
    if isinstance(account_config, UseConfiguredValue):
        account_config = conf.read("accounts")
    pace = account_pace(label, now, account_config=account_config)
    minutes = math.ceil(account_config.whole("half_point_pace_minutes") / pace.points_per_hour) if isinstance(pace, PaceEstimate) else account_config.whole("hold_default_minutes")
    return ResolvedHold(minutes, pace)


def parse_hold_mode(text: str) -> HoldMode:
    if text == "half-point":
        return HalfPointHold()
    try:
        return FixedHold(float(text))
    except ValueError as error:
        raise NextMoveError("next: hold must be half-point or nonnegative minutes") from error


class QuotaMeasure(StrEnum):
    """The Claude quota window that triggers a next move."""
    ALL_MODELS = "all-models"
    FABLE = "fable"


def parse_quota_measure(value: object) -> QuotaMeasure:
    if value == QuotaMeasure.ALL_MODELS.value:
        return QuotaMeasure.ALL_MODELS
    if value == QuotaMeasure.FABLE.value:
        return QuotaMeasure.FABLE
    raise NextMoveError("next: measure must be all-models or fable")


def check_next_move_percent(percent: float) -> None:
    if isinstance(percent, bool) or not 0 <= percent <= 100 or not math.isfinite(percent):
        raise NextMoveError("next: percent must be from 0 to 100")


def _check_move_input(percent: float, added_at: datetime) -> None:
    check_next_move_percent(percent)
    if added_at.utcoffset() is None:
        raise NextMoveError("next: added_at needs a zone")


@dataclass(frozen=True)
class TargetReset:
    """Move the group when the target's weekly quota resets."""

    at: datetime

    def __post_init__(self) -> None:
        if self.at.utcoffset() is None:
            raise NextMoveError("next: the reset time needs a zone")


@dataclass(frozen=True)
class NoTargetReset:
    """The entry moves when the source reaches its percent."""


NO_TARGET_RESET = NoTargetReset()


@dataclass(frozen=True, init=False)
class ClaudeGroupMove:
    id: str
    group: role_map.ClaudeGroup
    at_percent: float
    hold_mode: HoldMode
    to: str
    added_at: datetime
    fallback_targets: tuple[str, ...]
    measure: QuotaMeasure
    at_reset: TargetReset | NoTargetReset

    def __init__(self, id: str, group: role_map.ClaudeGroup, at_percent: float,
                 hold_mode: HoldMode | float, to: str, added_at: datetime,
                 fallback_targets: tuple[str, ...] = (), *, measure: QuotaMeasure = QuotaMeasure.ALL_MODELS,
                 at_reset: TargetReset | NoTargetReset = NO_TARGET_RESET) -> None:
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "group", group)
        object.__setattr__(self, "at_percent", at_percent)
        object.__setattr__(self, "hold_mode", hold_mode if isinstance(hold_mode, (FixedHold, HalfPointHold)) else FixedHold(hold_mode))
        object.__setattr__(self, "to", to)
        object.__setattr__(self, "added_at", added_at)
        object.__setattr__(self, "fallback_targets", fallback_targets)
        object.__setattr__(self, "measure", measure)
        object.__setattr__(self, "at_reset", at_reset)
        self.__post_init__()

    @property
    def hold_minutes(self) -> float:
        if not isinstance(self.hold_mode, FixedHold):
            raise NextMoveError("next: half-point hold has no fixed minutes")
        return self.hold_mode.minutes

    def __post_init__(self) -> None:
        if not self.id or self.group not in role_map.CLAUDE_GROUPS:
            raise NextMoveError("next: expected an id and a Claude group")
        _check_move_input(self.at_percent, self.added_at)
        if any(not re.fullmatch(r"claude[1-9][0-9]*", target) for target in (self.to, *self.fallback_targets)):
            raise NextMoveError("next: target must be a numbered Claude account")
        # A reset entry moves when the target has any quota left after its reset.
        if isinstance(self.at_reset, TargetReset) and (
                self.at_percent != 0 or self.measure is not QuotaMeasure.ALL_MODELS
                or self.hold_mode != FixedHold(0) or self.fallback_targets):
            raise NextMoveError("next: a reset entry takes no percent, measure, hold or else target")


@dataclass(frozen=True)
class CodexWorkersTarget:
    label: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"codex[1-9][0-9]*", self.label):
            raise NextMoveError("next: workers target must be a numbered Codex account")


@dataclass(frozen=True)
class DefaultClaudeAccount:
    """Use the caller's account or the showrunners account for Claude work."""


@dataclass(frozen=True)
class ClaudeWorkersTarget:
    label: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"claude[1-9][0-9]*", self.label):
            raise NextMoveError("next: workers target must be a numbered Claude account")


@dataclass(frozen=True)
class WorkersToClaude:
    """Route future workers work to Claude until the source weekly reset."""

    account: ClaudeWorkersTarget | DefaultClaudeAccount = DefaultClaudeAccount()


@dataclass(frozen=True)
class WorkersMove:
    id: str
    at_percent: float
    to: CodexWorkersTarget | WorkersToClaude
    added_at: datetime

    @property
    def group(self) -> Literal["workers"]:
        return "workers"

    def __post_init__(self) -> None:
        if not self.id:
            raise NextMoveError("next: expected an id")
        _check_move_input(self.at_percent, self.added_at)


NextMove = ClaudeGroupMove | WorkersMove
NextMoveGroup = role_map.Role


def has_same_family_move(entries: tuple[NextMove, ...], group: NextMoveGroup,
                         family: Literal["claude", "codex"]) -> bool:
    """Check the first scheduled move without treating a family change as recovery."""
    head = next((entry for entry in entries if entry.group == group), None)
    return (isinstance(head, ClaudeGroupMove) if family == "claude"
            else isinstance(head, WorkersMove) and isinstance(head.to, CodexWorkersTarget))


def target_label(entry: NextMove) -> str:
    if isinstance(entry, ClaudeGroupMove):
        return entry.to
    if isinstance(entry.to, CodexWorkersTarget):
        return entry.to.label
    return entry.to.account.label if isinstance(entry.to.account, ClaudeWorkersTarget) else "claude"


def next_moves_file() -> Path:
    return Path.home() / ".local/state/accounts/next_moves.json"


def encode_next_moves(entries: tuple[NextMove, ...]) -> str:
    return json.dumps([dict(id=entry.id, group=entry.group, at_percent=entry.at_percent,
                            **(encode_hold_mode(entry.hold_mode) | {"measure": entry.measure.value}
                               if isinstance(entry, ClaudeGroupMove) else {}),
                            **({"else": entry.fallback_targets} if isinstance(entry, ClaudeGroupMove) and entry.fallback_targets else {}),
                            **({"at_reset": entry.at_reset.at.isoformat()}
                               if isinstance(entry, ClaudeGroupMove) and isinstance(entry.at_reset, TargetReset) else {}),
                            to=target_label(entry), added_at=entry.added_at.isoformat()) for entry in entries])


def encode_hold_mode(mode: HoldMode) -> dict[str, object]:
    return ({"hold_mode": "fixed", "hold_minutes": mode.minutes} if isinstance(mode, FixedHold)
            else {"hold_mode": "half-point"})


@dataclass(frozen=True)
class DecodedNextMoves:
    entries: tuple[NextMove, ...]
    unknown_groups: dict[str, list[dict[str, object]]]


def _decode_next_moves(text: str) -> DecodedNextMoves:
    try:
        raw = cast(object, json.loads(text))
        if not isinstance(raw, list):
            raise NextMoveError("next: expected an entry list")
        entries: list[NextMove] = []
        unknown_groups: dict[str, list[dict[str, object]]] = {}
        ids: set[str] = set()
        for item in cast(list[object], raw):
            if not isinstance(item, dict):
                raise NextMoveError("next: expected an entry object")
            fields = cast(dict[str, object], item)
            name, group, target, added = (fields.get(key) for key in ("id", "group", "to", "added_at"))
            if not isinstance(group, str) or not group:
                raise NextMoveError("next: invalid entry fields")
            if group not in ("units", "showrunners", "producers", "workers"):
                unknown_groups.setdefault(group, []).append(fields)
                continue
            percent, hold = fields.get("at_percent"), fields.get("hold_minutes", 0)
            mode = fields.get("hold_mode", "fixed")
            if mode not in ("fixed", "half-point"):
                raise NextMoveError("next: unknown hold mode")
            if (not isinstance(name, str) or not isinstance(target, str) or not isinstance(added, str)
                    or not isinstance(percent, (int, float)) or isinstance(percent, bool)
                    or not isinstance(hold, (int, float)) or isinstance(hold, bool)):
                raise NextMoveError("next: invalid entry fields")
            fallbacks = fields.get("else", [])
            if not isinstance(fallbacks, list) or any(not isinstance(label, str) for label in cast(list[object], fallbacks)):
                raise NextMoveError("next: else must be a list of Claude accounts")
            fallback_targets = tuple(cast(list[str], fallbacks))
            entry: NextMove
            measure = parse_quota_measure(fields.get("measure", QuotaMeasure.ALL_MODELS.value))
            reset = fields.get("at_reset")
            if reset is not None and not isinstance(reset, str):
                raise NextMoveError("next: at_reset must be a time")
            if group == "workers":
                if reset is not None:
                    raise NextMoveError("next: workers entries cannot move at a reset")
                if measure is QuotaMeasure.FABLE:
                    raise NextMoveError("next: workers entries cannot use a Fable measure")
                if fallback_targets:
                    raise NextMoveError("next: workers entries cannot use --else")
                if hold != 0 or mode != "fixed":
                    raise NextMoveError("next: workers entries cannot hold minutes")
                destination = (WorkersToClaude() if target == "claude" else
                               WorkersToClaude(ClaudeWorkersTarget(target)) if target.startswith("claude") else
                               CodexWorkersTarget(target))
                entry = WorkersMove(name, float(percent), destination, datetime.fromisoformat(added))
            else:
                entry = ClaudeGroupMove(name, group, float(percent),
                                        HalfPointHold() if mode == "half-point" else FixedHold(float(hold)),
                                        target, datetime.fromisoformat(added), fallback_targets, measure=measure,
                                        at_reset=NO_TARGET_RESET if reset is None else TargetReset(datetime.fromisoformat(reset)))
            if entry.id in ids:
                raise NextMoveError("next: duplicate entry id")
            ids.add(entry.id)
            entries.append(entry)
        return DecodedNextMoves(tuple(entries), unknown_groups)
    except (ValueError, TypeError, OverflowError) as error:
        raise NextMoveError(f"next: invalid log: {error}") from error


def decode_next_moves(text: str) -> tuple[NextMove, ...]:
    decoded = _decode_next_moves(text)
    if decoded.unknown_groups:
        names = ", ".join(repr(group) for group in sorted(decoded.unknown_groups))
        print(f"next: anomaly: skipped entries for unknown groups {names}", file=sys.stderr)
    return decoded.entries


def read_next_move_log_text() -> str:
    """Read the stored queue with its original formatting."""
    try:
        with next_moves_file().open(encoding="utf-8", newline="") as log:
            return log.read()
    except FileNotFoundError:
        return "[]\n"
    except OSError as error:
        raise NextMoveError(f"next: cannot read log: {error}") from error


def read_next_moves() -> tuple[NextMove, ...]:
    if role_map.is_role_map_host():
        return decode_next_moves(read_next_move_log_text())
    try:
        return decode_next_moves(role_map.ssh_role_map(("next-read",)))
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NextMoveError(f"next: cannot read log: {error}") from error


def _check_log_host() -> None:
    if not role_map.is_role_map_host():
        raise NextMoveError("next: log writes belong on natedev")


@contextmanager
def next_moves_lock() -> Generator[None]:
    """Serialize local edits and the engine's selection/consumption pass."""
    _check_log_host()
    path = next_moves_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_next_moves(entries: tuple[NextMove, ...]) -> None:
    """Replace the local log; the caller holds next_moves_lock."""
    _check_log_host()
    path = next_moves_file()
    encoded = encode_next_moves(entries)
    try:
        previous = path.read_text()
    except FileNotFoundError:
        pass
    else:
        unknown = _decode_next_moves(previous).unknown_groups
        if unknown:
            known_fields = cast(list[dict[str, object]], json.loads(encoded))
            encoded = json.dumps([*known_fields, *(item for group in unknown.values() for item in group)])
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".next-")
    try:
        with os.fdopen(descriptor, "w") as output:
            _ = output.write(encoded + "\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def insert_next_move(entry: NextMove, insertion: AppendToGroup | InsertAt = APPEND_TO_GROUP) -> None:
    """Insert a validated machine entry, resolving positions under both edit locks."""
    watcher = cast(NextMoveEdit, cast(object, import_module("scripts.accounts.refusal_watch")))
    try:
        with watcher.editing_next_moves() as edit:
            entries = list(read_next_moves())
            if any(saved.id == entry.id for saved in entries):
                raise NextMoveError("next: duplicate entry")
            indices = [index for index, saved in enumerate(entries) if saved.group == entry.group]
            if isinstance(insertion, InsertAt):
                position = insertion.position
                _check_group_position(entry.group, position, len(indices), insert=True)
                index = (indices[position.value - 1] if position.value <= len(indices)
                         else indices[-1] + 1 if indices else len(entries))
            else:
                index = indices[-1] + 1 if indices else len(entries)
            entries.insert(index, entry)
            edit.commit(tuple(entries))
    except OSError as error:
        raise NextMoveError(f"next: cannot add entry: {error}") from error


def new_next_move(group: NextMoveGroup, at_percent: float, to: str, hold_minutes: float | HoldMode = 0, *,
                  fallback_targets: tuple[str, ...] = (), measure: QuotaMeasure = QuotaMeasure.ALL_MODELS,
                  at_reset: TargetReset | NoTargetReset = NO_TARGET_RESET) -> NextMove:
    # All text-to-domain conversions use the same boundary as file and remote reads.
    return decode_next_moves(json.dumps([dict(id=uuid4().hex, group=group, at_percent=at_percent,
        **encode_hold_mode(hold_minutes if isinstance(hold_minutes, (FixedHold, HalfPointHold)) else FixedHold(hold_minutes)),
        to=to, measure=measure.value, **{"else": fallback_targets}, added_at=datetime.now(timezone.utc).isoformat(),
        **({"at_reset": at_reset.at.isoformat()} if isinstance(at_reset, TargetReset) else {}))]))[0]


def _write_remote_next_move(entry: NextMove, *options: str) -> NextMove:
    received = decode_next_moves(role_map.ssh_role_map(("next-write", encode_next_moves((entry,)), *options)))
    if len(received) != 1:
        raise NextMoveError("next: remote write returned no entry")
    return received[0]


def add_next_move(group: NextMoveGroup, at_percent: float, to: str,
                  hold_minutes: float | HoldMode = 0, *, fallback_targets: tuple[str, ...] = (),
                  insertion: AppendToGroup | InsertAt = APPEND_TO_GROUP,
                  measure: QuotaMeasure = QuotaMeasure.ALL_MODELS) -> NextMove:
    entry = new_next_move(group, at_percent, to, hold_minutes, fallback_targets=fallback_targets, measure=measure)
    if not role_map.is_role_map_host():
        try:
            options = ("--at", str(insertion.position.value)) if isinstance(insertion, InsertAt) else ()
            return _write_remote_next_move(entry, *options)
        except role_map.RemoteCommandRefused as error:
            raise NextMoveError(str(error)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NextMoveError(f"next: remote add failed: {error}") from error
    insert_next_move(entry, insertion)
    return entry


def console_next_move_percent() -> float:
    """Read the default percent for an empty next-move form."""
    return conf.read("accounts").number("next_move_percent")


def set_first_next_move(group: NextMoveGroup, at_percent: float, to: str, *,
                        measure: QuotaMeasure = QuotaMeasure.ALL_MODELS,
                        at_reset: TargetReset | NoTargetReset = NO_TARGET_RESET) -> NextMove:
    """Set the target and the trigger of the group's first entry."""
    entry = new_next_move(group, at_percent, to, measure=measure, at_reset=at_reset)
    if not role_map.is_role_map_host():
        try:
            return _write_remote_next_move(entry, "--replace-first")
        except role_map.RemoteCommandRefused as error:
            raise NextMoveError(str(error)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NextMoveError(f"next: remote save failed: {error}") from error
    watcher = cast(NextMoveEdit, cast(object, import_module("scripts.accounts.refusal_watch")))
    try:
        with watcher.editing_next_moves() as edit:
            entries = list(read_next_moves())
            for index, saved in enumerate(entries):
                if saved.group != group:
                    continue
                if isinstance(saved, WorkersMove) and isinstance(entry, WorkersMove):
                    if (saved.to, saved.at_percent) == (entry.to, at_percent):
                        return saved
                    entry = replace(saved, id=entry.id, to=entry.to, at_percent=at_percent)
                elif isinstance(saved, ClaudeGroupMove):
                    if (saved.to, saved.at_percent, saved.measure, saved.at_reset) == (to, at_percent, measure, at_reset):
                        return saved
                    # A reset entry has no hold or else target.
                    at_target_reset = isinstance(at_reset, TargetReset)
                    entry = replace(saved, id=entry.id, to=to, at_percent=at_percent, measure=measure, at_reset=at_reset,
                                    hold_mode=FixedHold(0) if at_target_reset else saved.hold_mode,
                                    fallback_targets=() if at_target_reset else saved.fallback_targets)
                entries[index] = entry
                edit.commit_rule_replacement(tuple(entries), saved.id)
                return entry
            entries.append(entry)
            edit.commit(tuple(entries))
    except OSError as error:
        raise NextMoveError(f"next: cannot set entry: {error}") from error
    return entry


def remove_next_move(group: NextMoveGroup, position: GroupPosition) -> None:
    if not role_map.is_role_map_host():
        try:
            _ = role_map.ssh_role_map(("next", "remove", group, str(position.value)))
        except role_map.RemoteCommandRefused as error:
            raise NextMoveError(str(error)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NextMoveError(f"next: remote remove failed: {error}") from error
        return
    try:
        watcher = cast(NextMoveEdit, cast(object, import_module("scripts.accounts.refusal_watch")))
        with watcher.editing_next_moves() as edit:
            entries = read_next_moves()
            group_entries = [entry for entry in entries if entry.group == group]
            _check_group_position(group, position, len(group_entries))
            removed = group_entries[position.value - 1]
            edit.commit(tuple(entry for entry in entries if entry.id != removed.id))
    except OSError as error:
        raise NextMoveError(f"next: cannot remove entry: {error}") from error


def move_next_move(group: NextMoveGroup, source: GroupPosition, destination: GroupPosition) -> None:
    if not role_map.is_role_map_host():
        try:
            _ = role_map.ssh_role_map(("next", "move", group, str(source.value), str(destination.value)))
        except role_map.RemoteCommandRefused as error:
            raise NextMoveError(str(error)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NextMoveError(f"next: remote move failed: {error}") from error
        return
    try:
        watcher = cast(NextMoveEdit, cast(object, import_module("scripts.accounts.refusal_watch")))
        with watcher.editing_next_moves() as edit:
            entries = read_next_moves()
            group_entries = [entry for entry in entries if entry.group == group]
            for position in (source, destination):
                _check_group_position(group, position, len(group_entries))
            if source == destination:
                return
            entry = group_entries.pop(source.value - 1)
            group_entries.insert(destination.value - 1, entry)
            reordered = iter(group_entries)
            edit.commit(tuple(next(reordered) if entry.group == group else entry for entry in entries))
    except OSError as error:
        raise NextMoveError(f"next: cannot move entry: {error}") from error


def format_next_move_percent(percent: float) -> str:
    return "0" if percent == 0 else repr(float(percent)).removesuffix(".0")


def format_next_move_threshold(percent: float, measure: QuotaMeasure) -> str:
    suffix = " Fable" if measure is QuotaMeasure.FABLE else ""
    return f"{format_next_move_percent(percent)}%{suffix}"


RESET_TIME_FORMAT = "%a %m-%d %H:%M %Z"


def reset_minute(at: datetime) -> datetime:
    """Round a weekly reset time to the nearest minute, so each place shows the same time for one reset."""
    return (at + timedelta(seconds=30)).replace(second=0, microsecond=0)


def format_next_move_trigger(entry: ClaudeGroupMove) -> str:
    """Name the condition that makes the entry due."""
    if isinstance(entry.at_reset, TargetReset):
        return f"{entry.to} reset {reset_minute(entry.at_reset.at).astimezone(user_zone.user_zone()):{RESET_TIME_FORMAT}}"
    return format_next_move_threshold(entry.at_percent, entry.measure)


def render_time() -> datetime:
    return datetime.now(timezone.utc)


def render_next_move(entry: NextMove, position: GroupPosition = FIRST_GROUP_POSITION, *,
                     started_hold: StartedHold | HoldNotStarted = HOLD_NOT_STARTED) -> str:
    return _render_next_move(entry, position, started_hold, render_time())


def _render_next_move(entry: NextMove, position: GroupPosition,
                      started_hold: StartedHold | HoldNotStarted, now: datetime) -> str:
    hold = ""
    if isinstance(entry, ClaudeGroupMove):
        if isinstance(started_hold, StartedHold):
            duration = started_hold.duration
            left = math.ceil(duration.minutes - (now - started_hold.at).total_seconds() / 60)
            remaining = f"{left} min left" if left > 0 else "hold over"
            if isinstance(duration.source, FixedHold):
                hold = f", hold {duration.minutes:g} min ({remaining})"
            else:
                source = (f"at {round(duration.source.points_per_hour, 2):g} points/hour"
                          if isinstance(duration.source, PaceEstimate) else "default: no pace history")
                hold = f", hold half a point ({duration.minutes:g} min {source}, {remaining})"
        elif isinstance(entry.hold_mode, FixedHold):
            if entry.hold_mode.minutes:
                hold = f", hold {entry.hold_mode.minutes:g} min"
        else:
            resolver = cast(GroupHoldResolver, cast(object, import_module("scripts.accounts.accounts")))
            duration = resolver.group_half_point_hold(entry.group, now)
            estimate = (f"{duration.minutes:g} min default: no pace history" if isinstance(duration.source, NoUsablePace)
                        else f"≈{duration.minutes:g} min")
            hold = f", hold half a point ({estimate})"
    fallback = "".join(f", else {target}" for target in entry.fallback_targets) if isinstance(entry, ClaudeGroupMove) else ""
    threshold = (format_next_move_trigger(entry) if isinstance(entry, ClaudeGroupMove)
                 else format_next_move_threshold(entry.at_percent, QuotaMeasure.ALL_MODELS))
    return f"{entry.group} {position.value}: at {threshold} → {target_label(entry)}{fallback}{hold}"


def render_next_moves(entries: tuple[NextMove, ...]) -> str:
    if not entries:
        return "nothing set up"
    now = render_time()
    watcher = cast(StartedHoldReader, cast(object, import_module("scripts.accounts.refusal_watch")))
    holds = watcher.started_next_move_holds(entries)
    current = {} if isinstance(holds, WatchStateUnreadable) else holds
    sections = ["\n".join(_render_next_move(entry, GroupPosition(index), current.get(entry.id, HOLD_NOT_STARTED), now)
                          for index, entry in enumerate((entry for entry in entries if entry.group == group), 1))
                for group in ("showrunners", "units", "producers", "workers")]
    return _with_watch_state_notice("\n\n".join(section for section in sections if section), holds)


def _with_watch_state_notice(text: str, holds: dict[str, StartedHold] | WatchStateUnreadable) -> str:
    if isinstance(holds, WatchStateUnreadable):
        return text + "\nstarted holds not shown: watch state unreadable"
    return text


def list_next_moves() -> str:
    if role_map.is_role_map_host():
        return render_next_moves(read_next_moves())
    try:
        return role_map.ssh_role_map(("next", "list")).rstrip("\n")
    except role_map.RemoteCommandRefused as error:
        raise NextMoveError(str(error)) from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NextMoveError(f"next: remote list failed: {error}") from error


@dataclass(frozen=True)
class ExpectedNextMove:
    percent: float
    target: str


@dataclass(frozen=True)
class UncheckedNextMove:
    """Apply the hold change to the current entry at this position."""


UNCHECKED_NEXT_MOVE = UncheckedNextMove()


def update_next_move_hold(group: NextMoveGroup, position: GroupPosition, mode: HoldMode,
                          expected: ExpectedNextMove | UncheckedNextMove = UNCHECKED_NEXT_MOVE) -> str:
    if group == "workers":
        raise NextMoveError("next: workers entries cannot hold")
    if not role_map.is_role_map_host():
        arguments = ("next", "hold", group, str(position.value),
                     "half-point" if isinstance(mode, HalfPointHold) else repr(float(mode.minutes)))
        if isinstance(expected, ExpectedNextMove):
            arguments += ("--expect", repr(float(expected.percent)), expected.target)
        try:
            return role_map.ssh_role_map(arguments).rstrip("\n")
        except role_map.RemoteCommandRefused as error:
            raise NextMoveError(str(error)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NextMoveError(f"next: remote hold failed: {error}") from error
    watcher = cast(NextMoveEdit, cast(object, import_module("scripts.accounts.refusal_watch")))
    try:
        with watcher.editing_next_moves() as edit:
            entries = read_next_moves()
            group_entries = [entry for entry in entries if entry.group == group]
            _check_group_position(group, position, len(group_entries))
            entry = group_entries[position.value - 1]
            if isinstance(expected, ExpectedNextMove) and (entry.at_percent != expected.percent or target_label(entry) != expected.target):
                raise NextMoveError(f"next: {group} {position.value} is now at {format_next_move_percent(entry.at_percent)}% → {target_label(entry)}; nothing changed")
            if not isinstance(entry, ClaudeGroupMove):
                raise NextMoveError("next: workers entries cannot hold")
            changed = replace(entry, hold_mode=mode)
            updated = tuple(changed if saved.id == entry.id else saved for saved in entries)
            edit.commit(updated)
            reader = cast(StartedHoldReader, cast(object, watcher))
            holds = reader.started_next_move_holds(updated)
            current = {} if isinstance(holds, WatchStateUnreadable) else holds
            reply = render_next_move(changed, position, started_hold=current.get(changed.id, HOLD_NOT_STARTED))
            return _with_watch_state_notice(reply, holds)
    except OSError as error:
        raise NextMoveError(f"next: cannot update hold: {error}") from error
