"""File a New item from a session."""
from __future__ import annotations

import argparse
import calendar
import difflib
import hashlib
import io
import json
import os
import platform
import re
import secrets
import shlex
import subprocess
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager, redirect_stderr
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time
from enum import Enum, IntEnum, StrEnum
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, BinaryIO, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scripts.list_stop.admission import admitted, is_stopped
from scripts.production import list_records, list_settings
from scripts.agents import catch_up, staff_record
from scripts.lib import atomic_file, conf, main_publish, prompt_ledger, transcripts
from scripts.lib.file_lock import exclusive
from scripts.lib.user_zone import user_zone
from scripts.message import send_result
from scripts.production import (
    investigation, list_exchange, nate_turns, producer_map, prompt_record, record_store, repeat_rule, staff, the_list,
)
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.review_links import (
    change_page, for_you, list_draft, new_item_dialog, page_frame, review_page, review_submissions, send_hold,
)
from scripts.console_text import check as console_text

if TYPE_CHECKING:
    from scripts.notify import review

SOURCE = "nate via /new_item"
OPTIONS_TARGET = f"{review_page.NEW_ITEM_PATH}?page=list"
FORM = "/new_item <type> <assignee> <description> [extra, such as a time]"
RESEND_FORM = "new_item.py resend-reply <item-id>"
MAY_BE_FILED = "The result is not known. You can safely run the same command again: it files the item only one time."
SAVE_REPEATS = ("The console server has the item and repeats the save until the List has it. "
                "Run the same command again later to read the List number: it files the item only one time.")


class ItemType(StrEnum):
    BUG = "bug"
    QUESTION = "question"
    INVESTIGATION = "investigation"
    PROPOSAL = "proposal"
    EFFICIENCY = "efficiency"
    ENHANCEMENT = "enhancement"
    FEATURE = "feature"
    TASK = "task"


type _NewItemRequestKind = new_item_dialog.SubmissionKind | new_item_dialog.ListKind


# The server files Efficiency as an investigation.
FILED_KINDS: dict[ItemType, _NewItemRequestKind] = {
    ItemType.BUG: new_item_dialog.SubmissionKind.BUG,
    ItemType.QUESTION: new_item_dialog.SubmissionKind.QUESTION,
    ItemType.INVESTIGATION: new_item_dialog.SubmissionKind.INVESTIGATION,
    ItemType.PROPOSAL: new_item_dialog.SubmissionKind.PROPOSAL,
    ItemType.EFFICIENCY: new_item_dialog.SubmissionKind.INVESTIGATION,
    ItemType.ENHANCEMENT: "enhancement",
    ItemType.FEATURE: "feature",
    ItemType.TASK: "task",
}


class Outcome(IntEnum):
    """The exit code tells the command doc what to do next."""

    FILED = 0
    FAILED = 1
    REFUSED = 2
    NO_PRODUCER = 3
    UNKNOWN_NAME = 4
    USAGE = 5
    PENDING = 6


class ServerUnavailable(Exception):
    """The console server does not answer, or answers without a JSON object."""


@dataclass(frozen=True)
class ServerReply:
    status: int
    fields: dict[str, object]


@dataclass(frozen=True)
class Recipient:
    """One name in the To row of the New item window."""

    id: staff.StaffId
    name: str


@dataclass(frozen=True)
class Options:
    token: str
    recipients: tuple[Recipient, ...]


@dataclass(frozen=True)
class Refusal:
    reason: str


_UTC_OFFSET = r"Z\b|[+-][0-9]{2}:[0-5][0-9]"
_ZONE_NAME = r"[a-z0-9_+/-]+"
_START_TIME = re.compile(
    r"(?:(?P<iso>[0-9]{4}-[0-9]{2}-[0-9]{2})[T ]|"
    + r"(?P<weekday>[a-z]{3})\s+(?P<day>[a-z]{3}\s+[0-9]{1,2})(?:\s+(?P<year>[0-9]{4}))?\s+)"
    + rf"(?P<clock>[0-9]{{2}}:[0-5][0-9])\s*(?P<offset>{_UTC_OFFSET})?\s*(?P<zone>\[{_ZONE_NAME}\]|{_ZONE_NAME})?",
    re.IGNORECASE,
)
_WEEKDAYS = {day.name.lower(): day for day in repeat_rule.Weekday}
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "last": -1}
_MENU_FREQUENCIES = {
    "daily": repeat_rule.Frequency.DAILY, "weekly": repeat_rule.Frequency.WEEKLY,
    "monthly": repeat_rule.Frequency.MONTHLY, "annually": repeat_rule.Frequency.YEARLY,
}
_CUSTOM_FREQUENCIES = {
    "day": repeat_rule.Frequency.DAILY, "week": repeat_rule.Frequency.WEEKLY,
    "month": repeat_rule.Frequency.MONTHLY, "year": repeat_rule.Frequency.YEARLY,
}
_REPEAT_MENU_ERROR = "Use a repeat from the List menu or a Custom repeat."
Scheduled = list_records.ScheduledRun | list_records.ScheduledSeries


class NoRepeat(StrEnum):
    ONCE = "one scheduled run"


def _start_time(text: str, *, now: datetime, zone: ZoneInfo) -> datetime:
    match = _START_TIME.fullmatch(text)
    if match is None:
        raise ValueError("Use a start time such as Fri Nov 27 2026 13:00 or 2026-11-27T13:00.")
    name, offset = match["zone"], match["offset"]
    try:
        named_zone = ZoneInfo(name.removeprefix("[").removesuffix("]")) if name else zone
    except ZoneInfoNotFoundError:
        raise ValueError("Use an IANA time zone such as America/Los_Angeles or a UTC offset.") from None
    fixed_zone = time.fromisoformat("00:00" + offset.upper()).tzinfo if offset else named_zone
    start_zone = named_zone if name else fixed_zone
    if match["iso"]:
        day = match["iso"]
    else:
        year = match["year"] or str(now.astimezone(start_zone).year)
        dated = datetime.strptime(f"{match['day']} {year}", "%b %d %Y")
        if dated.strftime("%a").lower() != match["weekday"].lower():
            raise ValueError(f"The start date falls on {dated:%A}.")
        day = dated.date().isoformat()
    wall = datetime.fromisoformat(f"{day}T{match['clock']}")
    start = wall.replace(tzinfo=fixed_zone).astimezone(start_zone) if offset else wall.replace(tzinfo=named_zone)
    instant = start.astimezone(UTC)
    if instant.astimezone(start.tzinfo).replace(tzinfo=None) != wall:
        if offset:
            raise ValueError("The start offset does not match its time zone.")
        raise ValueError("The start time does not exist in its time zone.")
    if not offset and start.utcoffset() != start.replace(fold=1).utcoffset():
        raise ValueError("This start time occurs twice. Give its UTC offset and time zone.")
    if instant <= now.astimezone(UTC):
        raise ValueError("The start must be in the future.")
    return start


def _repeat_end(text: str, start: datetime) -> tuple[
        str, repeat_rule.RepeatUntilLimit | repeat_rule.RunCount | repeat_rule.RunUntil]:
    rule, _, end = re.sub(r"[.,;]?\s+ends\s+", " ends ", text).partition(" ends ")
    if not end:
        match = re.fullmatch(r"(.+?)\s+(never|until .+|after .+|for .+)", rule)
        if match is not None:
            rule, end = match[1], match[2]
    if not end or end == "never":
        return rule, repeat_rule.RepeatUntilLimit.REACHED
    count = re.fullmatch(r"(?:after|for) ([0-9]+) (?:occurrences?|runs?)", end)
    if count is not None:
        return rule, repeat_rule.RunCount(int(count[1]))
    until = re.fullmatch(r"(?:on|until) (.+)", end)
    if until is not None:
        for form in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y"):
            try:
                day = datetime.strptime(until[1], form).date()
            except ValueError:
                continue
            last = datetime.combine(day, time(23, 59, 59), start.tzinfo).astimezone(UTC)
            return rule, repeat_rule.RunUntil(last)
        raise ValueError("Use an end date such as Mar 1, 2027 or 2027-03-01.")
    raise ValueError("End a repeat with Never, On a date, or After a number of occurrences.")


def _monthly_days(selector: str, start: datetime) -> repeat_rule.MonthDay | repeat_rule.MonthWeekday:
    if selector in ("same day number", "the same day number"):
        return repeat_rule.MonthDay(start.day)
    day = re.fullmatch(r"day ([0-9]{1,2})", selector)
    if day is not None:
        return repeat_rule.MonthDay(int(day[1]))
    if selector.removesuffix(" of the month") in ("same weekday", "the same weekday"):
        weekday = tuple(repeat_rule.Weekday)[start.weekday()]
        last_day = calendar.monthrange(start.year, start.month)[1]
        ordinal = (start.day - 1) // 7 + 1
        is_last = start.day + 7 > last_day
        if ordinal == 4 and is_last:
            name = weekday.name.title()
            raise ValueError(f"Choose the fourth {name} or the last {name}.")
        return repeat_rule.MonthWeekday(-1 if is_last else ordinal, weekday)
    weekday_of_month = re.fullmatch(r"the (first|second|third|fourth|last) ([a-z]+)", selector)
    if weekday_of_month is not None and (weekday := _WEEKDAYS.get(weekday_of_month[2])) is not None:
        return repeat_rule.MonthWeekday(_ORDINALS[weekday_of_month[1]], weekday)
    raise ValueError(_REPEAT_MENU_ERROR)


def _repeat_days(frequency: repeat_rule.Frequency, selector: str, start: datetime
                 ) -> repeat_rule.StartDay | repeat_rule.WeeklyDays | repeat_rule.MonthDay | repeat_rule.MonthWeekday:
    if not selector:
        return repeat_rule.StartDay.SAME
    if frequency is repeat_rule.Frequency.WEEKLY:
        names = re.split(r",\s*(?:and )?|\s+and\s+", selector)
        if all(name in _WEEKDAYS for name in names):
            days = sorted((_WEEKDAYS[name] for name in names), key=lambda day: day.day_number)
            return repeat_rule.WeeklyDays(tuple(days))
    if frequency is repeat_rule.Frequency.MONTHLY:
        return _monthly_days(selector, start)
    if frequency is repeat_rule.Frequency.YEARLY and selector in (
            start.strftime("%B %-d").lower(), start.strftime("%b %-d").lower()):
        return repeat_rule.StartDay.SAME
    raise ValueError(_REPEAT_MENU_ERROR)


def _repeat(text: str, start: datetime) -> repeat_rule.RepeatRule | NoRepeat:
    text = " ".join(text.lower().split()).removeprefix("repeat ")
    if text in ("", "does not repeat"):
        return NoRepeat.ONCE
    rule, end = _repeat_end(text, start)
    if rule in ("every weekday", "every weekday (monday to friday)"):
        result = repeat_rule.RepeatRule(repeat_rule.Frequency.WEEKLY, 1,
                                        repeat_rule.WeeklyDays(tuple(repeat_rule.Weekday)[:5]), end)
    else:
        cadence, _, selector = rule.partition(" on ")
        frequency = _MENU_FREQUENCIES.get(cadence)
        interval = 1
        if frequency is None:
            custom = re.fullmatch(r"every (?:([0-9]+) )?(day|week|month|year)s?", cadence)
            if custom is None:
                raise ValueError(_REPEAT_MENU_ERROR)
            frequency = _CUSTOM_FREQUENCIES[custom[2]]
            if custom[1]:
                interval = int(custom[1])
        result = repeat_rule.RepeatRule(frequency, interval, _repeat_days(frequency, selector, start), end)
    result = repeat_rule.parse(result.rrule)
    result.validate_start(start)
    return result


def read_schedule(text: str, *, now: datetime, zone: ZoneInfo) -> Scheduled:
    """Read the instruction, start, and repeat from the user's words."""
    parts = re.fullmatch(r"(.+)\s+Start\s+(.+)", text.strip(), re.IGNORECASE | re.DOTALL)
    if parts is None or not parts[1].strip():
        raise ValueError("Give the instruction followed by Start and a date and time.")
    start_words, _, repeat_words = parts[2].partition(".")
    start = _start_time(start_words.strip(), now=now, zone=zone)
    run = list_records.ScheduledRun(start, parts[1].strip())
    rule = _repeat(repeat_words.strip().removesuffix(".").rstrip(), start)
    if isinstance(rule, NoRepeat):
        return run
    return _scheduled_series(run, rule)


def _scheduled_series(run: list_records.ScheduledRun, rule: repeat_rule.RepeatRule) -> list_records.ScheduledSeries:
    limit = list_records.series_run_limit()
    if isinstance(rule.end, repeat_rule.RunCount) and rule.end.count > limit:
        raise ValueError(f"The repeat exceeds the series limit of {limit} runs.")
    return list_records.ScheduledSeries(run, rule, limit)


def schedule_lines(schedule: Scheduled) -> tuple[str, str]:
    start = schedule.first.start if isinstance(schedule, list_records.ScheduledSeries) else schedule.start
    local = start.astimezone(user_zone())
    starts = f"Starts: {start:%a %b %-d %Y %H:%M %Z}"
    if start.utcoffset() != local.utcoffset():
        equivalent = "%H:%M %Z" if start.date() == local.date() else "%a %b %-d %Y %H:%M %Z"
        starts += f" ({local:{equivalent}})"
    if isinstance(schedule, list_records.ScheduledRun):
        return starts, "Does not repeat"
    rule = schedule.rule
    if isinstance(rule.end, repeat_rule.RunUntil):
        calendar_date = rule.end.utc.astimezone(start.tzinfo).date()
        cadence = replace(rule, end=repeat_rule.RepeatUntilLimit.REACHED).describe(start)
        return starts, f"Repeats: {cadence} until {calendar_date:%b %-d, %Y}"
    return starts, f"Repeats: {rule.describe(start)}"


def _say_schedule(lines: tuple[str, str]) -> None:
    print(*lines, sep="\n", flush=True)


def usage() -> str:
    return "\n".join((
        FORM,
        f"Types: {', '.join((*ItemType, new_item_dialog.SCHEDULED_KIND))}",
        "Assignee: a producer, a showrunner or a unit",
        "/new_item scheduled natedev Set the time zone back to Eastern time. Start Fri Nov 27 13:00.",
        f"Resend a reply command: {RESEND_FORM}",
    ))


def unit_of(member: staff.StaffRow, members: staff.StaffSnapshot) -> str:
    """Name a unit with its showrunner: "tile, a unit of cargo-liner"."""
    showrunner = producer_map.showrunner_of(member, members)
    return member.name if showrunner == member else f"{member.name}, a unit of {showrunner.name}"


def _which_one(name: str, matches: list[str] | tuple[str, ...]) -> str:
    return f'More than one session has the name "{name}": {", ".join(matches)}. Which one?'


def unknown_name(unknown: producer_map.UnknownMember, members: staff.StaffSnapshot) -> str:
    """Ask about a name that is not known, with the nearest name as a guess."""
    if unknown.matches:
        return _which_one(unknown.reference, unknown.matches)
    rows = [row for kind in producer_map.ASSIGNEE_KINDS for row in staff.active(members, kind)]
    line = f'No session has the name "{unknown.reference}".'
    guess = difflib.get_close_matches(unknown.reference.casefold(), {row.name.casefold() for row in rows}, n=1)
    if not guess:
        return line
    named = [row for row in rows if row.name.casefold() == guess[0]]
    if len(named) > 1:
        # A "yes" to a name that many sessions share would only get this question next.
        return f"{line} {_which_one(named[0].name, [members.qualified_name(row) for row in named])}"
    return f"{line} Do you mean {unit_of(named[0], members)}? yes / a different name"


def producer_question(member: staff.StaffRow, missing: producer_map.NoProducer, members: staff.StaffSnapshot) -> str:
    """Ask nate which producer; the answer replaces a stale row, else it maps the showrunner of a unit."""
    if isinstance(missing, producer_map.StaleRow):
        question = f"{missing.reason()} Which producer for {missing.holder.name}?"
    else:
        showrunner = producer_map.showrunner_of(member, members)
        question = (f"{member.name} has no producer yet." if showrunner == member else
                    f"{member.name} is a unit of {showrunner.name}. Neither has a producer yet.") + " Which producer?"
    producers = " / ".join(row.name for row in staff.active(members, "producer"))
    return f"{question}\n{producers}"


def assignment_receipt(item_type: ItemType | Literal["scheduled"], member: staff.StaffRow,
                       mapped: producer_map.MappedProducer, members: staff.StaffSnapshot, *, this_session: bool) -> str:
    to = unit_of(member, members) + (", this session" if this_session else "")
    return f"{item_type.capitalize()} → {to}.{producer_line(member, mapped)}"


def filing_number_label(number: int) -> str:
    return f"List item {number}"


def filing_receipt(assignment: str, identity: str) -> str:
    return f"{assignment} {filing_number_label(int(identity.removeprefix('L')))}."


def producer_line(member: staff.StaffRow, mapped: producer_map.MappedProducer) -> str:
    """Name the producer selected for a new filing."""
    if base_kind(member.kind) == "producer":
        return ""
    if mapped.set_by.id == mapped.producer.id:
        return f" Producer: {mapped.producer.name}."
    why = "set for" if mapped.set_by == member else "from"
    return f" Producer: {mapped.producer.name} ({why} {mapped.set_by.name})."


def console_address() -> for_you.ConsoleAddress:
    """Find the console server as the statusline does."""
    try:
        return for_you.console_address()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ServerUnavailable(f"cannot find the console server address: {error}") from error


def _unavailable(reason: str, *, sent: bool) -> ServerUnavailable:
    """A failure after the POST was sent can follow a filed item."""
    return ServerUnavailable(f"{reason}. {MAY_BE_FILED}" if sent else reason)


def exchange(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str, body: bytes = b"") -> ServerReply:
    """Send one request and read the JSON object in the reply."""
    timeout = conf.read_or_repository("review_links").whole("page_request_timeout_seconds")
    connection = HTTPConnection(address.host, address.port, timeout=timeout)
    origin = f"http://{address.host}:{address.port}"
    sent = False
    try:
        headers = ({"Content-Type": "application/json"} if method == "POST"
                   else {"X-New-Item-Route": "producer"})
        connection.request(method, target, body=body if method == "POST" else None, headers=headers)
        sent = method == "POST"
        response = connection.getresponse()
        status, raw = response.status, response.read()
    except (HTTPException, OSError) as error:
        raise _unavailable(f"the console server at {origin} does not answer: {error}", sent=sent) from error
    finally:
        connection.close()
    try:
        payload = cast(object, json.loads(raw))
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise _unavailable(f"the console server at {origin} sent HTTP {status} without a JSON object",
                           sent=method == "POST")
    fields = cast(dict[str, object], payload)
    if method == "POST" and status == 202 and isinstance(hold := fields.get("hold"), str):
        return _held_result(address, hold)
    return ServerReply(status, fields)


def _held_result(address: for_you.ConsoleAddress, hold: str) -> ServerReply:
    """Read the result of a send that the server holds. Each read waits on the server.

    A List stop has no time limit here. A save that failed repeats on the server, so the command ends after the page limit.
    """
    print("The console server holds the send until it can apply it. This command waits for the result.",
          file=sys.stderr)
    limit = conf.read_or_repository("review_links").whole("page_request_timeout_seconds")
    end = monotonic() + limit
    while True:
        try:
            reply = exchange(address, "GET", f"{send_hold.HOLD_PATH}/{hold}")
        except ServerUnavailable as error:
            raise _unavailable(str(error), sent=True) from error
        if reply.status != 202:
            return reply
        if is_stopped():
            end = monotonic() + limit
        elif monotonic() >= end:
            return ServerReply(202, {"error": SAVE_REPEATS})


def _server_error(reply: ServerReply) -> str:
    error = reply.fields.get("error")
    return error if isinstance(error, str) and error else f"the console server sent HTTP {reply.status}"


def read_options(address: for_you.ConsoleAddress) -> Options:
    """Read the window token and the To row."""
    reply = exchange(address, "GET", OPTIONS_TARGET)
    if reply.status != 200:
        raise ServerUnavailable(_server_error(reply))
    disabled = reply.fields.get("send_disabled")
    token = reply.fields.get("token")
    entries = reply.fields.get("recipients")
    if isinstance(disabled, str) and disabled:
        raise ServerUnavailable(disabled)
    if not isinstance(token, str) or not token or not isinstance(entries, list):
        raise ServerUnavailable("the console server sent no New item token or To row")
    recipients: list[Recipient] = []
    for entry in cast(list[object], entries):
        fields = cast(dict[str, object], entry) if isinstance(entry, dict) else {}
        identity, name = fields.get("id"), fields.get("name")
        if isinstance(identity, str) and isinstance(name, str):
            recipients.append(Recipient(staff.StaffId(identity), name))
    return Options(token, tuple(recipients))


def _names(rows: tuple[Recipient, ...]) -> str:
    return ", ".join(row.name for row in rows) or "none"


def recipient_for(producer: staff.StaffRow, options: Options) -> Recipient | Refusal:
    """Find the mapped producer in the To row."""
    found = next((row for row in options.recipients if row.id == producer.id), None)
    if found is None:
        return Refusal(f"{producer.name} is not in the To row: {_names(options.recipients)}")
    return found


@dataclass(frozen=True)
class LegacyFilingCaller:
    """Use the existing New item author and caller route."""


LEGACY_FILING_CALLER = LegacyFilingCaller()


class StaleFilingCaller(record_store.SubmissionConflict):
    """The caller proof no longer identifies an active owner."""


@dataclass(frozen=True)
class FilingCaller:
    """The native session proof of a caller with recorded ownership."""

    address: str
    host: str
    generation: int

    @classmethod
    def from_owner(cls, owner: staff.StaffOwner) -> FilingCaller:
        return cls(owner.native_address, owner.host, owner.generation)

    @classmethod
    def read(cls, value: object) -> FilingCaller:
        if isinstance(value, dict):
            match cast(dict[str, object], value):
                case {"address": str(address), "host": str(host), "generation": int(generation)} if type(generation) is int:
                    return cls(address, host, generation)
                case _:
                    pass
        raise StaleFilingCaller("The New item caller proof is invalid.")

    def fields(self) -> dict[str, object]:
        return {"address": self.address, "host": self.host, "generation": self.generation}

    def owner(self, members: staff.StaffSnapshot) -> staff.StaffOwner:
        session = self.address.partition(":")[2]
        owner = staff.resolve_native_owner(members, session)
        if isinstance(owner, staff.StaffOwner) and self == FilingCaller.from_owner(owner):
            return owner
        raise StaleFilingCaller("The New item caller is no longer the current owner.")


@dataclass(frozen=True)
class RegisteredFilingCaller:
    """The current session of a caller with a legacy staff row."""

    session: staff.StaffId
    staff_id: staff.StaffId

    def fields(self) -> dict[str, object]:
        return {"session": self.session, "staff_id": self.staff_id}


type FilingIdentity = FilingCaller | RegisteredFilingCaller | LegacyFilingCaller


def filing_author(value: object, members: staff.StaffSnapshot) -> staff.StaffRow:
    match value:
        case {"session": str(session), "staff_id": str(identity)}:
            owner = staff.resolve_native_owner(members, session)
            if isinstance(owner, staff.LegacyOwner) and owner.row.id == identity:
                return owner.row
            raise StaleFilingCaller("The New item caller is no longer the current owner.")
        case _:
            pass
    return FilingCaller.read(value).owner(members).row


def current_filing_caller(session: str, members: staff.StaffSnapshot
                          ) -> staff.StaffOwner | staff.LegacyOwner | LegacyFilingCaller:
    """Resolve the exported session to the caller's staff row."""
    if not session:
        return LEGACY_FILING_CALLER
    if members.by_current_session(session) is None:
        raise StaleFilingCaller("The New item session has no staff row. Use --for-nate only to relay nate's request.")
    owner = staff.resolve_native_owner(members, session)
    if isinstance(owner, staff.LegacyOwner):
        return owner
    family = "codex" if os.environ.get("CODEX_THREAD_ID") else "claude"
    if isinstance(owner, staff.StaffOwner) and owner.family == family:
        return owner
    raise StaleFilingCaller("The New item caller has no current owner proof.")


def filing_identity(caller: staff.StaffOwner | staff.LegacyOwner | LegacyFilingCaller) -> FilingIdentity:
    if isinstance(caller, staff.StaffOwner):
        return FilingCaller.from_owner(caller)
    if isinstance(caller, staff.LegacyOwner):
        return RegisteredFilingCaller(caller.row.current_session, caller.row.id)
    return caller


def request_body(options: Options, item_type: ItemType, recipient: staff.StaffId, words: str,
                 assignee: staff.StaffId, request_id: str, routing: new_item_dialog.PageRecipient, *,
                 filing: new_item_dialog.CommandFiling | new_item_dialog.NoCommandFiling =
                     new_item_dialog.NoCommandFiling.RECORDED,
                 caller: FilingIdentity = LEGACY_FILING_CALLER) -> bytes:
    """Send the List window fields for a new List draft."""
    notice = new_item_dialog.SubmissionNotice("efficiency" if item_type is ItemType.EFFICIENCY
                                              else FILED_KINDS[item_type], True, filing)
    return json.dumps({
        "token": options.token, "request_id": request_id, "kind": FILED_KINDS[item_type],
        "notice": notice.fields(),
        "recipient_id": recipient, "words": words, "evidence": {"kind": "none"}, "images": [],
        "page": "list", "page_recipient": routing,
        ("assignee_id" if routing == new_item_dialog.PageRecipient.PRODUCER else "list_assignee"): assignee,
        **({"caller": caller.fields()} if not isinstance(caller, LegacyFilingCaller) else {}),
        **({"mockup_first": mockup_first(words)} if item_type in DESCRIPTION_KINDS else {}),
    }).encode()


_NO_MOCKUP = re.compile(r"\bno mockup\b", re.IGNORECASE)


def mockup_first(words: str) -> bool:
    """A Bug, Enhancement or Feature asks for a mockup first unless nate's words say "no mockup"."""
    return _NO_MOCKUP.search(words) is None


type DraftRequester = staff.StaffId | list_exchange.Nate


class UnrecordedDraftRequester(Enum):
    LEGACY_DRAFT = "legacy draft has no requester"


def _draft_requester(caller: staff.StaffOwner | staff.LegacyOwner | LegacyFilingCaller) -> DraftRequester:
    return list_exchange.Nate.USER if isinstance(caller, LegacyFilingCaller) else caller.row.id


@dataclass(frozen=True)
class PendingListDraft:
    """Keep the requester and routing while the result is uncertain."""

    request_id: str
    recipient: staff.StaffId
    routing: new_item_dialog.PageRecipient
    assignee: staff.StaffId
    assignee_reference: str
    requester: DraftRequester | UnrecordedDraftRequester


@dataclass(frozen=True)
class NoPendingListDraft:
    """The command has no draft with an uncertain result."""


def draft_path(address: for_you.ConsoleAddress, session: str, assignee: staff.StaffId,
               item_type: ItemType, words: str, *, legacy: bool = False) -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "new-item"
    scope: list[object] = [address.host, address.port, session, assignee, FILED_KINDS[item_type], words]
    if not legacy:
        scope.append(item_type)
    return state / hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def draft_scope(address: for_you.ConsoleAddress, session: str, item_type: ItemType, words: str) -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "new-item"
    scope = json.dumps([address.host, address.port, session, item_type, words])
    return state / hashlib.sha256(scope.encode()).hexdigest()


def _parse_draft(fields: list[str]) -> PendingListDraft:
    if (len(fields) not in (5, 6) or not re.fullmatch(r"r6-[0-9a-f]{32}", fields[0])
            or not all(fields[1:])
            or fields[2] not in (new_item_dialog.PageRecipient.SELECTED, new_item_dialog.PageRecipient.PRODUCER)):
        raise OSError("Cannot read the pending New item draft.")
    requester: DraftRequester | UnrecordedDraftRequester = UnrecordedDraftRequester.LEGACY_DRAFT
    if len(fields) == 6:
        if fields[5] == list_exchange.Nate.USER:
            requester = list_exchange.Nate.USER
        elif staff_record.valid_staff_id(fields[5]):
            requester = staff.StaffId(fields[5])
        else:
            raise OSError("Cannot read the requester of the pending New item draft.")
    return PendingListDraft(fields[0], staff.StaffId(fields[1]), new_item_dialog.PageRecipient(fields[2]),
                            staff.StaffId(fields[3]), fields[4], requester)


def _draft_for_reference(scope: Path, reference: str, member: staff.StaffRow | producer_map.UnknownMember,
                         requester: DraftRequester,
                         ) -> tuple[Path, PendingListDraft | NoPendingListDraft]:
    """Prefer a typed fixed ID, then the saved spelling, then the resolved assignee."""
    by_member: tuple[Path, PendingListDraft | NoPendingListDraft] = (scope, NoPendingListDraft())
    by_reference = by_member
    for path in scope.glob("*.draft"):
        draft = _parse_draft(path.read_text(encoding="utf-8").splitlines())
        if draft.requester not in (requester, UnrecordedDraftRequester.LEGACY_DRAFT):
            continue
        if draft.assignee == reference:
            return path, draft
        if draft.assignee_reference == reference:
            by_reference = path, draft
        elif isinstance(member, staff.StaffRow) and draft.assignee == member.id:
            by_member = path, draft
    return by_reference if isinstance(by_reference[1], PendingListDraft) else by_member


class LegacyDraftAssigneeUnproven(Exception):
    """The draft cannot prove that this name still identifies the same assignee."""

    def __init__(self, reference: str) -> None:
        super().__init__(f'Cannot prove the assignee of the pending New item draft for "{reference}". '
                         + 'Retry with the original fixed staff ID or the new name.')


def _legacy_draft(address: for_you.ConsoleAddress, session: str, item_type: ItemType, words: str,
                  typed_reference: str, reference: str, member: staff.StaffRow | producer_map.UnknownMember
                  ) -> tuple[Path, PendingListDraft | NoPendingListDraft]:
    def path_for(value: str, *, legacy: bool = False) -> Path:
        return draft_path(address, session, staff.StaffId(value), item_type, words, legacy=legacy)

    def existing_path(value: str) -> Path:
        path = path_for(value)
        return path if path.is_file() else path_for(value, legacy=True)

    exact = existing_path(reference)
    if exact.is_file():
        path = exact
        if isinstance(member, staff.StaffRow) and member.id == reference:
            assignee = member.id
        elif staff_record.valid_staff_id(reference):
            assignee = staff.StaffId(reference)
        else:
            raise LegacyDraftAssigneeUnproven(reference)
    else:
        if typed_reference != reference and existing_path(typed_reference).is_file():
            raise LegacyDraftAssigneeUnproven(reference)
        if isinstance(member, producer_map.UnknownMember):
            return exact, NoPendingListDraft()
        path = existing_path(member.id)
        if not path.is_file():
            return path, NoPendingListDraft()
        assignee = member.id
    fields = path.read_text(encoding="utf-8").splitlines()
    if len(fields) == 2:
        fields.append(new_item_dialog.PageRecipient.SELECTED.value)
    if len(fields) != 3:
        raise OSError("Cannot read the pending New item draft.")
    return path, _parse_draft([*fields, assignee, reference])


def _filed_reply(draft: PendingListDraft) -> ServerReply | None:
    """Confirm the saved request against the List row. A number reservation alone proves no filing."""
    from scripts.review_links import review_actions

    try:
        saved = review_submissions.filed_list_submission(draft.request_id, draft.recipient)
        if saved is None:
            return None
        fields = review_actions.submission_list_receipt(saved, staff.snapshot())
        if "list_url" in fields:
            return ServerReply(200, {**fields, "id": saved.id, "reply_owner": saved.owner})
    except (OSError, ValueError, staff.StaffRefused):
        return None
    return None


def post_item(address: for_you.ConsoleAddress, options: Options, item_type: ItemType,
              draft: PendingListDraft, words: str, *,
              filing: new_item_dialog.CommandFiling | new_item_dialog.NoCommandFiling =
                  new_item_dialog.NoCommandFiling.RECORDED,
              caller: FilingIdentity = LEGACY_FILING_CALLER) -> ServerReply:
    """Retry an unconfirmed POST with the same draft ID and recipient."""
    def send(current: Options) -> ServerReply:
        body = request_body(current, item_type, draft.recipient, words, draft.assignee, draft.request_id, draft.routing,
                            filing=filing, caller=caller)
        try:
            reply = exchange(address, "POST", review_page.NEW_ITEM_PATH, body)
        except ServerUnavailable:
            if filed := _filed_reply(draft):
                return filed
            raise
        return (_filed_reply(draft) or reply) if reply.status in (202, 503) else reply

    try:
        reply = send(options)
    except ServerUnavailable:
        reply = send(options)
    else:
        if reply.status == 503:
            reply = send(options)
    if reply.status == 403 and reply.fields.get("code") == "stale_token":
        reply = send(read_options(address))
    return reply


def words_text(item_type: ItemType, description: str, extra: str) -> str:
    """Add the Efficiency prefix and append any extra words."""
    first = f"Efficiency: {description.strip()}" if item_type == ItemType.EFFICIENCY else description.strip()
    return first + (f"\n\n{extra.strip()}" if extra.strip() else "")


DESCRIPTION_KINDS = frozenset({ItemType.BUG, ItemType.ENHANCEMENT, ItemType.FEATURE})
"""These types also skip the title and text checks for a session’s own words."""


def _review_draft(key: review.QuestionKey, kind: str, words: str, *, title_refusal: str = "") -> None:
    """Give the model the title once and keep the original words for filing.

    A title limit or fixed-rule refusal is the one refusal of the draft, and it also gives the model findings (List 2474).
    Each refusal names the title limit and the fixed rules, so the corrected draft can keep them.
    """
    title, _, body = words.lstrip().partition("\n")
    original_title = title.removeprefix("Efficiency: ") if kind == ItemType.EFFICIENCY else title
    title_findings = "\n".join(filter(None, (title_refusal, console_text.fast_refusal(original_title.strip(), "list field"))))
    draft = f"## {title.strip()}\n\n{body.lstrip()}" if body.strip() else f"## {title.strip()}"
    try:
        console_text.require(draft, cast(console_text.Kind, kind), identity=key, refusal=record_store.SubmissionError,
                             one_refusal=console_text.OneRefusal.ANY, caller_refused=bool(title_findings))
    except record_store.SubmissionError as error:
        findings = "\n".join(filter(None, (title_findings, str(error))))
    else:
        findings = title_findings
    if findings:
        rules = "" if console_text.FIXED_RULES in findings else console_text.FIXED_RULES
        limits = the_list.text_limit_words("title")
        raise record_store.SubmissionError("\n".join(filter(None, (findings, " ".join(filter(None, (limits, rules)))))))


def has_filing_record(request_id: str, *, receipt_only: bool) -> bool:
    """Check for a draft filing without taking its write lock."""
    folder = review_submissions._request_folder(request_id)  # pyright: ignore[reportPrivateUsage]
    index = review_submissions._draft_index(folder)  # pyright: ignore[reportPrivateUsage]
    for location in (index, folder):
        record = review_submissions._read_location_hint(location, receipt_only=receipt_only)  # pyright: ignore[reportPrivateUsage]
        if isinstance(record, (review_submissions.NativeSubmissionDestination, review_submissions.ListItemDestination)):
            return True
    return False


class FilingRefusal(StrEnum):
    INVALID_SCHEDULE = "invalid schedule"
    UNKNOWN_ASSIGNEE = "unknown assignee"
    UNMAPPED_PRODUCER = "unmapped producer"
    UNAVAILABLE_OWNER = "unavailable owner"
    UNAVAILABLE_PRODUCER = "unavailable producer"


class FilingRefused(record_store.SubmissionError):
    """The filing checks failed before the item was saved."""

    def __init__(self, reason: FilingRefusal, message: str) -> None:
        super().__init__(message)
        self.reason: FilingRefusal = reason


def _assignment(assignee: str, members: staff.StaffSnapshot) -> tuple[staff.StaffRow, producer_map.MappedProducer]:
    member = producer_map.find_member(assignee, members, producer_map.ASSIGNEE_KINDS)
    if isinstance(member, producer_map.UnknownMember):
        raise FilingRefused(FilingRefusal.UNKNOWN_ASSIGNEE, unknown_name(member, members))
    return member, _mapped_producer(member, members)


def _mapped_producer(member: staff.StaffRow, members: staff.StaffSnapshot) -> producer_map.MappedProducer:
    mapped = producer_map.producer_for(member.id, members)
    if isinstance(mapped, producer_map.NoProducer):
        raise FilingRefused(FilingRefusal.UNMAPPED_PRODUCER, producer_question(member, mapped, members))
    return mapped


def _filing_label(reply: ServerReply, item_type: ItemType, words: str) -> str:
    number = reply.fields.get("list_number")
    if type(number) is int and number > 0:
        return filing_number_label(number)
    title = new_item_dialog.submitted_title(words, FILED_KINDS[item_type])
    return review_submissions.submission_title(title)


def file_bug(assignee: staff.StaffId, words: str, *, request_key: str) -> str:
    """File one Bug for a stable request key and return its receipt."""
    members = staff.snapshot()
    member, mapped = _assignment(assignee, members)
    address = console_address()
    options = read_options(address)
    recipient = recipient_for(mapped.producer, options)
    if isinstance(recipient, Refusal):
        raise record_store.SubmissionError(recipient.reason)
    request_id = "r6-" + hashlib.sha256(request_key.encode()).hexdigest()[:32]
    caller = current_filing_caller(staff.caller_identity(), members)
    draft = PendingListDraft(request_id, recipient.id, new_item_dialog.PageRecipient.PRODUCER, member.id, assignee,
                             _draft_requester(caller))
    reply = post_item(address, options, ItemType.BUG, draft, words, caller=filing_identity(caller))
    if reply.status == 200 or (reply.status == 409 and reply.fields.get("code") == "already_filed"):
        number, identity = reply.fields.get("list_number"), reply.fields.get("id")
        if (type(number) is int and number > 0) or (isinstance(identity, str) and identity):
            return _filing_label(reply, ItemType.BUG, words)
    raise record_store.SubmissionError(_server_error(reply))


def _checked_schedule(words: str) -> Scheduled:
    try:
        schedule = read_schedule(words, now=the_list.now(), zone=user_zone())
    except (ValueError, OverflowError) as error:
        raise FilingRefused(FilingRefusal.INVALID_SCHEDULE, str(error)) from error
    return schedule


@dataclass(frozen=True)
class ScheduledFiling:
    keeper: staff.StaffId
    member: staff.StaffRow
    producer: staff.StaffId
    schedule: Scheduled
    assignment: str
    readback: tuple[str, str]

    @property
    def instruction(self) -> str:
        run = self.schedule.first if isinstance(self.schedule, list_records.ScheduledSeries) else self.schedule
        return run.words

    def save(self, *,
             assignment_notices: the_list.AssignmentNotices = lambda item: (),
             new_item_draft_id: review_submissions.ListDraftOrigin = review_submissions.NoNewItemDraft.ABSENT,
             assignee_copy: the_list.ScheduledAssigneeCopy | the_list.NoScheduledAssigneeCopy = the_list.NoScheduledAssigneeCopy.ABSENT,
             before_save: Callable[[int], None] | None = None, source: str = SOURCE,
             requested_by: list_records.ListRequester = list_records.RequestedBy.NATE) -> list_records.ListItem:
        model = list_settings.read_model(list_records.folder(self.keeper))
        changes: the_list.ItemChanges = {
            "state": list_records.ItemState.SCHEDULED, "schedule": self.schedule, "producer": self.producer,
            "description": self.instruction,
            "unit": self.member.name if base_kind(self.member.kind) == "unit" else "",
            "item_type": list_records.ItemType.SCHEDULED if model is list_settings.Model.NEW else list_records.ItemType.TASK,
        }
        return the_list.add(self.keeper, review_submissions.submission_title(self.instruction), owner=self.member.id,
                            source=source, changes=changes, assignment_notices=assignment_notices,
                            new_item_draft_id=new_item_draft_id, assignee_copy=assignee_copy, before_save=before_save,
                            requested_by=requested_by)


def prepare_scheduled(assignee: str | staff.StaffRow, schedule: Scheduled, members: staff.StaffSnapshot, *,
                      producer: staff.StaffRow | None = None) -> ScheduledFiling:
    """Check the schedule, owner and producer before the List write."""
    if isinstance(assignee, str):
        member, mapped = _assignment(assignee, members)
        try:
            review_submissions.require_available_recipient(member, members)
        except record_store.SubmissionConflict as error:
            raise FilingRefused(FilingRefusal.UNAVAILABLE_OWNER, str(error)) from error
    elif producer is None:
        member, mapped = assignee, _mapped_producer(assignee, members)
    else:
        member, mapped = assignee, producer_map.MappedProducer(producer, producer)
    if member.id != mapped.producer.id:
        try:
            _ = review_submissions.selected_recipient(mapped.producer.id, members)
        except record_store.SubmissionConflict as error:
            raise FilingRefused(FilingRefusal.UNAVAILABLE_PRODUCER, str(error)) from error
    keeper = the_list.list_producer_row(members).id
    run = schedule.first if isinstance(schedule, list_records.ScheduledSeries) else schedule
    if run.start.astimezone(UTC) <= the_list.now():
        raise FilingRefused(FilingRefusal.INVALID_SCHEDULE, "The start must be in the future.")
    assignment = assignment_receipt(new_item_dialog.SCHEDULED_KIND, member, mapped, members, this_session=False)
    return ScheduledFiling(keeper, member, mapped.producer.id, schedule, assignment, schedule_lines(schedule))


def _assignment_notices(title: str, producer_id: staff.StaffId, keeper: staff.StaffId, member: staff.StaffRow,
                        members: staff.StaffSnapshot, *, producer_assigns: bool = False
                        ) -> tuple[tuple[review_submissions.ListAssignmentNotice, ...], str]:
    if producer_id == keeper:
        return (), ""
    producer = members.by_id(producer_id)
    if producer is None:
        return (), "At least one assignment notice failed. The List item is saved."
    title = title if title.endswith((".", "?", "!")) else title + "."
    if producer_assigns:
        return (review_submissions.ListAssignmentNotice(producer.id, "producer", f"{title} You assign it.",
                                                            producer_name=producer.name),), ""
    showrunner = producer_map.showrunner_of(member, members)
    if base_kind(showrunner.kind) == "showrunner":
        notices = (
            review_submissions.ListAssignmentNotice(producer.id, "producer", f"{title} Its showrunner is {showrunner.name}.",
                                                    producer_name=producer.name),
            review_submissions.ListAssignmentNotice(showrunner.id, "showrunner", f"{title} "
                + f"Send design questions on this item to {producer.name}.", producer_name=producer.name),
        )
        return notices, ""
    notice = review_submissions.ListAssignmentNotice(producer.id, "producer", f"{title} The item has no assigned showrunner.",
                                                       producer_name=producer.name)
    return (notice,), "At least one assignment notice failed. The List item is saved."


def _assignment_message(notice: review_submissions.ListAssignmentNotice, identity: str) -> str:
    number = identity.removeprefix("L")
    if notice.role == "producer":
        launcher = cast(str, getattr(the_list, "_LAUNCHER"))
        update = ", ".join(f"`{option}`" for option in the_list.PRODUCER_SCHEDULE_UPDATE_OPTIONS)
        source = shlex.quote(notice.producer_name or notice.recipient)
        return (f"You are the producer of item {number}: {notice.text}\n"
                + f"Run `{launcher} list --all --latest-status` to read it. "
                + f"Run `{launcher} update --id {identity} --source {source}` to update it. Use any of {update}.")
    if notice.producer_name:
        return f"{notice.producer_name} is the producer of item {number}: {notice.text}"
    return f"Item {number}: {notice.text}"


def _deliver_scheduled_notice(notice: review_submissions.ListAssignmentNotice, identity: str, key: str) -> bool:
    message = _assignment_message(notice, identity)
    try:
        members = staff.snapshot()
    except (OSError, subprocess.SubprocessError, UnicodeError, staff.StaffRefused):
        members = staff.StaffSnapshot(())
    try:
        owner = page_frame.console_owner(members, notice.recipient)
        if isinstance(owner, staff.LegacyOwner) or members.by_id(notice.recipient) is None:
            outcome, error = change_page.console_words_outcome(
                notice.recipient, the_list.list_sender_name(members), message, key, notice.recipient, "--recipient-kind", notice.role)
        else:
            outcome, error = change_page.owned_words_outcome(owner, the_list.list_sender_name(members), message, key, "--recipient-kind", notice.role)
    except (OSError, subprocess.SubprocessError, UnicodeError, change_page.FinalSendFailure) as failure:
        error = str(failure)
    else:
        if isinstance(outcome, change_page.UnprovedDelivery):
            error = outcome.reason
        elif isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome in {
                "sent", "queued", "skipped"}:
            return True
    print(f"new_item: {identity} notice to {notice.recipient}: {error}", file=sys.stderr)
    return False


def _load_list_draft(keeper: staff.StaffId, identity: str) -> list_draft.ListDraftOrigin:
    return list_records.load(keeper, identity).new_item_draft_id


def refuse_scheduled_draft_reuse(request_id: str) -> None:
    review_submissions.refuse_scheduled_draft_reuse(request_id, load_list_draft=_load_list_draft)


def check_scheduled_request(request: new_item_dialog.ScheduledSubmission, *,
                            live_words_limit: int) -> Scheduled | record_store.SubmissionError:
    """Refuse invalid schedules unless a filing record can recover the original send."""
    try:
        words = new_item_dialog.read_words(request.words, "Your words", live_words_limit)
        selection = request.schedule
        if isinstance(selection, new_item_dialog.SelectedSchedule):
            try:
                zone = ZoneInfo(selection.zone)
                start = datetime.fromisoformat(selection.start).replace(tzinfo=zone)
                if selection.zone != user_zone().key:
                    raise ValueError(f"The time zone is now {user_zone().key}. Check the start time. Then select Send.")
                if repeat_rule.start_instant(start) <= the_list.now().astimezone(UTC):
                    raise ValueError("Select a time in the future.")
                run = list_records.ScheduledRun(start, words)
                if not selection.repeat:
                    return run
                rule = repeat_rule.parse(selection.repeat)
                rule.validate_start(start)
                return _scheduled_series(run, rule)
            except ZoneInfoNotFoundError as error:
                raise FilingRefused(FilingRefusal.INVALID_SCHEDULE, "Select a known time zone.") from error
            except (ValueError, OverflowError) as error:
                raise FilingRefused(FilingRefusal.INVALID_SCHEDULE, str(error)) from error
        return _checked_schedule(words)
    except record_store.SubmissionError as error:
        if not has_filing_record(request.request_id.value, receipt_only=False):
            raise
        return error


def submit_scheduled(request: new_item_dialog.ScheduledSubmission, *,
                     live_words_limit: int) -> review_submissions.ListItemDestination:
    """File a browser Schedule and recover its receipt and notices on Retry."""
    fields: list[object] = [request.page, request.recipient_id, request.words]
    if isinstance(request.schedule, new_item_dialog.SelectedSchedule):
        fields.extend((request.schedule.start, request.schedule.zone, request.schedule.repeat))
    if request.producer_route:
        fields.extend(("producer", new_item_dialog.assignment_id(request.assignment)))
    digest = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    schedule = check_scheduled_request(request, live_words_limit=live_words_limit)

    @contextmanager
    def prepare() -> Generator[tuple[review_submissions.ListDraftClaim, review_submissions.ListDraftWriter]]:
        if isinstance(schedule, record_store.SubmissionError):
            raise schedule
        with investigation.recipient_locks(request.recipient_id):
            members = staff.snapshot()
            recipient = review_submissions.selected_recipient(request.recipient_id, members)
            if request.producer_route and base_kind(recipient.kind) != "producer":
                raise record_store.SubmissionError("Pick a producer.")
            producer = recipient if request.producer_route else None
            owner = review_submissions.assigned_member(request.assignment, recipient, members)
            filing = prepare_scheduled(owner, schedule, members, producer=producer)
            notices, warning = _assignment_notices(
                filing.instruction, filing.producer, filing.keeper, owner, members,
                producer_assigns=request.producer_route and isinstance(request.assignment, new_item_dialog.ProducerAssigns))
            claim = review_submissions.ListDraftClaim(digest, filing.keeper, filing.assignment, filing.readback, notices, warning)
            draft = review_submissions.NewItemDraft(request.request_id, claim)
            copy = (the_list.ScheduledAssigneeCopy(request.request_id, owner.id, request.words)
                    if isinstance(request.assignment, new_item_dialog.ChosenAssignee) and owner.id != recipient.id
                    else the_list.NoScheduledAssigneeCopy.ABSENT)

            def save(claim_number: Callable[[int], None]) -> str:
                new_item_dialog.log_page_send(request.page, request.request_id.value)
                return filing.save(new_item_draft_id=draft, assignee_copy=copy, before_save=claim_number).id

            yield claim, save

    return review_submissions.file_list_draft(request.request_id, digest, prepare=prepare,
                                              load_list_draft=_load_list_draft)


def deliver_scheduled_notices(root: Path, draft_id: new_item_dialog.ScheduledDraftId) -> None:
    review_submissions.deliver_list_notices(root, draft_id, _deliver_scheduled_notice)


def recover_scheduled_notices(root: Path, *, stopping: Callable[[], bool] = lambda: False) -> None:
    for draft_id in review_submissions.pending_scheduled_notices(root, stopping=stopping):
        if stopping():
            return
        try:
            deliver_scheduled_notices(root, draft_id)
        except Exception as error:
            print(f"Review Scheduled notice {draft_id.value}: {error}", file=sys.stderr)


@admitted
def _save_scheduled(filing: ScheduledFiling, source: str, requester: list_records.ListRequester,
                    members: staff.StaffSnapshot) -> tuple[list_records.ListItem, str]:
    """Save a Scheduled item from the command and tell its keeper, as one List operation."""
    member = members.by_id(filing.member.id)
    if member is None:
        return filing.save(source=source, requested_by=requester), "The owner is unavailable. The List item is saved."
    notices, warning = _assignment_notices(filing.instruction, filing.producer, filing.keeper, member, members)

    def messages(item: list_records.ListItem) -> tuple[list_records.PageFeedback, ...]:
        return tuple(list_records.PageFeedback(secrets.token_hex(16), _assignment_message(notice, item.id),
                                               action="scheduled-assignment", recipient=notice.recipient)
                     for notice in notices)

    item = filing.save(source=source, requested_by=requester, assignment_notices=messages)
    if warning and notices:
        print(f"the_list: {item.id} was saved. The showrunner notice to {item.owner} failed. "
              + "the owner has no current showrunner staff row", file=sys.stderr)
    for notice in the_list.feedback_requests(item).values():
        if notice.action != "scheduled-assignment":
            continue
        try:
            the_list.deliver_assignment(filing.keeper, item.id, notice, members)
        except (ValueError, OSError, staff.StaffRefused, subprocess.SubprocessError) as error:
            print(f"new_item: {item.id} notice to {notice.recipient}: {error}", file=sys.stderr)
            warning = "At least one assignment notice failed. The List item is saved."
    return item, warning


class Arguments(argparse.Namespace):
    for_nate: bool = False
    item_type: str = ""
    assignee: str = ""
    description: str = ""
    extra: str = ""
    session: str = ""
    forwarded_words: new_item_dialog.FilingWords | None = None
    preview: bool = False


class ResendArguments(argparse.Namespace):
    item: str = ""


@admitted
def resend_reply(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="new_item.py resend-reply",
                                     description="Send the reply command of a waiting item to its current owner.",
                                     epilog="The command refuses completed requests and unknown IDs. "
                                     + "It sends the waiting old form of a moved proposal, also when its item is Closed.")
    _ = parser.add_argument("item", help="the native item ID or full submission key")
    args = parser.parse_args(arguments, namespace=ResendArguments())
    try:
        identity = change_page.resend_submission_reply(args.item)
    except (OSError, ValueError, RuntimeError) as error:
        print("new_item: " + " ".join(str(error).splitlines()), file=sys.stderr)
        return Outcome.REFUSED
    if isinstance(identity, change_page.ReplyCommandPending):
        print(f"Delivery of the reply command for {identity.item} is pending.")
        return Outcome.PENDING
    print(f"Accepted the reply command for delivery to the owner of {identity}.")
    return Outcome.FILED


def _newest_transcript_lines(stream: BinaryIO) -> Iterator[bytes]:
    """Yield lines from the end of the transcript, including a line without a final newline."""
    position = stream.seek(0, os.SEEK_END)
    fragments: list[bytes] = []
    while position:
        size = min(position, 64 * 1024)
        position -= size
        _ = stream.seek(position)
        parts = stream.read(size).split(b"\n")
        if len(parts) == 1:
            fragments.append(parts[0])
            continue
        fragments.append(parts[-1])
        yield b"".join(reversed(fragments))
        yield from reversed(parts[1:-1])
        fragments = [parts[0]]
    if fragments:
        yield b"".join(reversed(fragments))


def _newest_transcript_rows(stream: BinaryIO) -> Iterator[dict[str, object]]:
    for line in _newest_transcript_lines(stream):
        try:
            row = transcripts.transcript_fields(line)
        except RecursionError:
            continue
        if row is not None:
            yield row


def _filing_words(session: str, description: str) -> new_item_dialog.FilingWords:
    if not session or os.environ.get("CODEX_THREAD_ID"):
        return new_item_dialog.FilingWords.FILER
    try:
        source = catch_up.find_transcript("session:" + session).resolve()
        if not transcripts.in_account_projects(source) or not source.is_file():
            return new_item_dialog.FilingWords.FILER
        prompt_record.wait_for_import(prompt_ledger.directory())
        ledger = prompt_ledger.Index.current()
        refreshed = False
        description = " ".join(description.split())
        with transcripts.open_transcript(source) as stream:
            for turn in nate_turns.transcript_prompts(_newest_transcript_rows(stream), all_ages=False):
                if description not in " ".join(turn.text.split()):
                    continue
                recorded = ledger.has(session, turn.full_text, turn.time)
                if isinstance(turn, nate_turns.QueuedNateWords) and not recorded and not refreshed:
                    prompt_record.record_queued(source)
                    ledger, refreshed = prompt_ledger.Index.current(), True
                    recorded = ledger.has(session, turn.full_text, turn.time)
                if recorded:
                    return new_item_dialog.FilingWords.NATE
        return new_item_dialog.FilingWords.FILER
    except (OSError, ValueError, RuntimeError, catch_up.NoSavedTranscript, subprocess.CalledProcessError):
        return new_item_dialog.FilingWords.FILER


def _command_filing(session: str, words: new_item_dialog.FilingWords,
                    members: staff.StaffSnapshot) -> new_item_dialog.CommandFiling:
    filer = members.by_current_session(session) if session else None
    identity = session if new_item_dialog.valid_filing_session(session) else new_item_dialog.UNKNOWN_FILING_SESSION
    origin = (new_item_dialog.StaffFiler(filer.id) if filer is not None
              else new_item_dialog.SessionFiler(identity))
    return new_item_dialog.CommandFiling(origin, words)

def test_filing_caller(session: str) -> bool:
    """Read the stored kind of the calling session."""
    try:
        with redirect_stderr(io.StringIO()):
            row = staff.local_by_current_session(staff.native_id(session))
    except (OSError, ValueError, staff.StaffRefused):
        return False
    return row is not None and is_test_kind(row.kind)


def forward_filing(arguments: list[str], session: str, ssh_program: str) -> int:
    """Carry the Mac hook identity to the natedev filing process."""
    variables = ["env", "CODEX_THREAD_ID=", f"CLAUDE_CODE_SESSION_ID={session}"]
    if "--for-nate" not in arguments and test_filing_caller(session):
        try:
            owner = current_filing_caller(session, staff.snapshot())
        except (OSError, record_store.SubmissionConflict) as error:
            print(f"new_item: {error}", file=sys.stderr)
            return Outcome.REFUSED
        if isinstance(owner, staff.StaffOwner):
            if owner.family == "codex":
                variables[1:] = [f"CODEX_THREAD_ID={session}", "CLAUDE_CODE_SESSION_ID="]
            variables.append("NEW_ITEM_CALLER_PROOF=" + json.dumps(FilingCaller.from_owner(owner).fields()))
    environment = shlex.join(variables)
    command = ('"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/review_links/new_item.py" '
               + shlex.join(arguments))
    limit = main_publish.CommandTimeLimit(conf.read_or_repository("live_settings").whole("natedev_forward_seconds"))
    result = main_publish.ssh(f"{environment} {command}", ssh_program=ssh_program, host="natedev", time_limit=limit)
    if isinstance(result, str):
        print(f"new_item: natedev: {result}", file=sys.stderr)
        return Outcome.FAILED
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    return result.returncode


def main(arguments: list[str] | None = None) -> int:
    argv = sys.argv[1:] if arguments is None else arguments
    if not argv:
        print(usage())
        return Outcome.USAGE
    session = staff.caller_identity()
    on_mac = platform.system() == "Darwin"
    ssh_program = os.environ.get("ZONE_SSH") or "ssh"
    if argv[0] == "resend-reply":
        if on_mac:
            return main_publish.forward("review_links/new_item.py", argv, label="new_item", ssh_program=ssh_program)
        return resend_reply(argv[1:])
    parser = argparse.ArgumentParser(prog="new_item.py", description=__doc__, epilog=(
        "The item owner receives the reply command through Review delivery. "
        f"To send it again, run {RESEND_FORM}."))
    _ = parser.add_argument("item_type", type=str.lower, choices=(*ItemType, new_item_dialog.SCHEDULED_KIND))
    _ = parser.add_argument("assignee")
    _ = parser.add_argument("description")
    _ = parser.add_argument("extra", nargs="?", default="")
    _ = parser.add_argument("--session", default=session, help=argparse.SUPPRESS)
    _ = parser.add_argument("--forwarded-words", type=new_item_dialog.FilingWords, help=argparse.SUPPRESS)
    _ = parser.add_argument("--for-nate", action="store_true", help="file a request from nate")
    _ = parser.add_argument("--preview", action="store_true", help="read a Scheduled start and repeat without saving")
    args = parser.parse_args(argv, namespace=Arguments())
    if not args.description.strip():
        parser.error("the description is empty")
    if args.preview and args.item_type != new_item_dialog.SCHEDULED_KIND:
        parser.error("--preview requires the scheduled type")
    try:
        if args.forwarded_words is not None and (
            on_mac or not os.environ.get("SSH_CONNECTION") or os.environ.get("CODEX_THREAD_ID")
        ):
            raise ValueError("Filing attribution must come from the forwarding session.")
        if on_mac:
            if not args.preview and not args.for_nate and not os.environ.get("CODEX_THREAD_ID"):
                words_author = _filing_words(session, args.description)
                argv = [*argv, "--forwarded-words", words_author.value]
            return forward_filing(argv, session, ssh_program)
        if args.preview:
            _say_schedule(schedule_lines(_checked_schedule(f"{args.description} {args.extra}")))
            return Outcome.FILED
        members = staff.snapshot()
        proof = os.environ.get("NEW_ITEM_CALLER_PROOF", "")
        if args.for_nate:
            caller = LEGACY_FILING_CALLER
        elif proof:
            caller = FilingCaller.read(cast(object, json.loads(proof))).owner(members)
            if caller.native_session != session:
                raise StaleFilingCaller("The forwarded New item caller does not match this session.")
        else:
            caller = current_filing_caller(session, members)
        previous_scope = args.session
        if isinstance(caller, staff.StaffOwner):
            args.session = caller.staff_id
        elif isinstance(caller, staff.LegacyOwner):
            args.session = caller.row.id
        command_filing: new_item_dialog.CommandFiling | new_item_dialog.NoCommandFiling = new_item_dialog.NoCommandFiling.RECORDED
        words_author = new_item_dialog.FilingWords.NATE
        if session:
            words_author = (new_item_dialog.FilingWords.NATE if args.for_nate
                            else args.forwarded_words or _filing_words(session, args.description))
            command_filing = _command_filing(session, words_author, members)
        check_words = words_author is new_item_dialog.FilingWords.FILER and args.item_type not in DESCRIPTION_KINDS
        if args.item_type == new_item_dialog.SCHEDULED_KIND:
            words = f"{args.description} {args.extra}"
            schedule = _checked_schedule(words)
            filing = prepare_scheduled(args.assignee, schedule, members)
            key = console_text.draft_key("new-item", args.session, filing.member.id, args.item_type)
            if check_words:
                limit = the_list.title_limit_failure(" ".join(filing.instruction.split()))
                try:
                    _review_draft(key, args.item_type, filing.instruction, title_refusal=limit)
                except record_store.SubmissionError as error:
                    if limit:
                        raise FilingRefused(FilingRefusal.INVALID_SCHEDULE, str(error)) from error
                    raise
            _say_schedule(filing.readback)
            requester = (list_records.RequestedBy.NATE if isinstance(caller, LegacyFilingCaller)
                         else caller.row.id)
            source = command_filing.source if isinstance(command_filing, new_item_dialog.CommandFiling) else SOURCE
            saved, warning = _save_scheduled(filing, source, requester, members)
            console_text.clear_refusal(key)
            print(filing_receipt(filing.assignment, saved.id))
            if warning:
                print(warning)
            return Outcome.FILED
        item_type = ItemType(args.item_type)
        member = producer_map.find_member(args.assignee, members, producer_map.ASSIGNEE_KINDS)
        words = words_text(item_type, args.description, args.extra)
        try:
            address = console_address()
        except ServerUnavailable:
            if isinstance(member, producer_map.UnknownMember):
                print(unknown_name(member, members))
                return Outcome.UNKNOWN_NAME
            mapped = producer_map.producer_for(member.id, members)
            if isinstance(mapped, producer_map.NoProducer):
                print(producer_question(member, mapped, members))
                return Outcome.NO_PRODUCER
            raise
        reference = args.assignee if "/" in args.assignee else args.assignee.casefold()
        requester = _draft_requester(caller)
        sessions = (args.session, session, previous_scope) if isinstance(caller, staff.LegacyOwner) else (args.session,)
        scopes = {identity: draft_scope(address, identity, item_type, words) for identity in sessions}
        scope = scopes[args.session]

        def find_draft(assignee: staff.StaffRow | producer_map.UnknownMember
                       ) -> tuple[str, Path, PendingListDraft | NoPendingListDraft]:
            for draft_session, folder in scopes.items():
                path, draft = _draft_for_reference(folder, reference, assignee, requester)
                if isinstance(draft, NoPendingListDraft):
                    path, draft = _legacy_draft(address, draft_session, item_type, words, args.assignee, reference, assignee)
                if isinstance(draft, PendingListDraft):
                    return draft_session, path, draft
            return args.session, scope, NoPendingListDraft()

        scope.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        producer_note = ""
        with ExitStack() as locks:
            for folder in sorted(scopes.values()):
                _ = locks.enter_context(exclusive(folder.with_suffix(".lock")))
            draft_session, path, draft = find_draft(member)
            if isinstance(draft, NoPendingListDraft):
                if isinstance(member, producer_map.UnknownMember):
                    print(unknown_name(member, members))
                    return Outcome.UNKNOWN_NAME
                mapped = producer_map.producer_for(member.id, members)
                if isinstance(mapped, producer_map.NoProducer):
                    print(producer_question(member, mapped, members))
                    return Outcome.NO_PRODUCER
                options = read_options(address)
                recipient = recipient_for(mapped.producer, options)
                if isinstance(recipient, Refusal):
                    print(f"new_item: {recipient.reason}", file=sys.stderr)
                    return Outcome.REFUSED
                key = console_text.draft_key("new-item", args.session, member.id, item_type)
                if check_words:
                    title = new_item_dialog.submitted_title(words, FILED_KINDS[item_type])
                    _review_draft(key, item_type, words, title_refusal=the_list.title_limit_failure(title))
                draft = PendingListDraft("r6-" + secrets.token_hex(16), recipient.id,
                                         new_item_dialog.PageRecipient.PRODUCER, member.id, reference, requester)
                path = scope / f"{draft.request_id}.draft"
                scope.mkdir(mode=0o700, exist_ok=True)
                fields = (draft.request_id, draft.recipient, draft.routing, draft.assignee,
                          draft.assignee_reference, requester, "")
                atomic_file.write_text_atomic(path, "\n".join(fields), new_file_mode=0o600)
                atomic_file.sync_folder(scope.parent)
                producer_note = producer_line(member, mapped)
            else:
                options = read_options(address)
            reply = post_item(address, options, item_type, draft, words, filing=command_filing,
                              caller=filing_identity(caller))
            refused = reply.status == 400 or (reply.status == 409 and not isinstance(caller, staff.StaffOwner)
                                              and reply.fields.get("code") != "already_filed")
            if reply.status == 200 or refused:
                path.unlink()
                folder = scopes[draft_session]
                if path.parent == folder and not any(folder.iterdir()):
                    folder.rmdir()
            if reply.status == 200:
                key = console_text.draft_key("new-item", draft_session, draft.assignee, item_type)
                console_text.clear_refusal(key)
        if reply.status != 200:
            reason = _server_error(reply)
            if reply.status == 409 and reply.fields.get("code") == "already_filed":
                reason = f"Already filed as {_filing_label(reply, item_type, words)}. The server did not save the edits."
            print(f"new_item: {reason}", file=sys.stderr)
            return Outcome.FAILED
    except FilingRefused as error:
        if error.reason in (FilingRefusal.INVALID_SCHEDULE, FilingRefusal.UNAVAILABLE_OWNER, FilingRefusal.UNAVAILABLE_PRODUCER):
            print(f"new_item: {error}", file=sys.stderr)
            return Outcome.REFUSED
        print(error)
        return Outcome.NO_PRODUCER if error.reason is FilingRefusal.UNMAPPED_PRODUCER else Outcome.UNKNOWN_NAME
    except (LegacyDraftAssigneeUnproven, StaleFilingCaller) as error:
        print(f"new_item: {error}", file=sys.stderr)
        return Outcome.REFUSED
    except (ServerUnavailable, OSError, ValueError, staff.StaffRefused) as error:
        print(f"new_item: {error}", file=sys.stderr)
        return Outcome.FAILED
    caller_row = caller.row if isinstance(caller, staff.StaffOwner) else members.by_current_session(session) if session else None
    saved_recipient = reply.fields.get("reply_owner")
    recipient = staff.StaffId(saved_recipient) if isinstance(saved_recipient, str) and saved_recipient else draft.recipient
    session_label = ", this session" if caller_row is not None and caller_row.id == recipient else ""
    member = members.by_id(draft.assignee)
    assignee = unit_of(member, members) if member is not None else draft.assignee
    delivery = ""
    if recipient == draft.assignee:
        assignee += session_label
    elif session_label or recipient != draft.recipient or draft.routing == new_item_dialog.PageRecipient.SELECTED:
        recipient_row = members.by_id(recipient)
        recipient_name = recipient_row.name if recipient_row is not None else next(
            (row.name for row in options.recipients if row.id == recipient), recipient)
        delivery = f" Reply command goes to {recipient_name}{session_label}."
    number = reply.fields.get("list_number")
    if type(number) is int and number > 0:
        filed = f"{filing_number_label(number)}."
    else:
        filed = f"Filed “{_filing_label(reply, item_type, words)}” in Review. No List row was filed."
    print(f"{item_type.value.capitalize()} → {assignee}.{producer_note} {filed}{delivery}")
    return Outcome.FILED


if __name__ == "__main__":
    raise SystemExit(main())
