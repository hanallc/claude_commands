#!/usr/bin/env python3
"""Record an approved queue move, or a grant of moves, for the next admission pass (List 408)."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sys
import time
import uuid

from scripts.build_hold.override_guard import SharedStateWriteRefused
from scripts.build_queue import admission_protocol, admission_records, approved_moves
from scripts.build_queue.build_queue import select_step
from scripts.buildlog import store
from scripts.lib.user_zone import user_zone
from scripts.lint import memory_admit
from scripts.message import unit_labels
from scripts.production import staff

USAGE = "\n".join((
    "Usage: /build:move <position|session|folder> [--place <n>] --words \"<nate's words>\"",
    "       /build:move <position|session|folder> [--place <n>] --grant <grant id>",
    "       /build:move grant <staff id> --units <unit,...> [--start <time>] [--end <time>] [--count <n>]"
    + " --words \"<nate's words>\"",
    "       /build:move revoke <grant id> --words \"<nate's words>\"",
))


def actor_agent(actor: str) -> str:
    """Return the actor's staff ID, or no text when the actor has no staff row."""
    row = staff.local_snapshot().by_member_reference(actor)
    return str(row.id) if row is not None else ""


def record(directory: Path, action: approved_moves.MoveRun | approved_moves.GrantMoves | approved_moves.RevokeGrant,
           unit: str, actor: str, words: str) -> int:
    entry = approved_moves.PersonAction(uuid.uuid4().hex, action, unit, actor, actor_agent(actor), time.time(), words)
    approved_moves.save_action(directory, entry)
    print(f"build queue: recorded {entry.id}")
    return 0


@dataclass(frozen=True)
class MoveCommand:
    words: list[str]
    why: str | admission_protocol.WordsNotGiven
    options: dict[str, str]


@dataclass(frozen=True)
class UsageRefused:
    text: str


OPTIONS = ("--words", "--grant", "--place", "--units", "--start", "--end", "--count")


def parse_command(arguments: list[str]) -> MoveCommand | UsageRefused:
    words: list[str] = []
    why: str | admission_protocol.WordsNotGiven = admission_protocol.WORDS_NOT_GIVEN
    options: dict[str, str] = {}
    remaining = iter(arguments)
    for argument in remaining:
        name, equals, given = argument.partition("=")
        if name not in OPTIONS:
            words.append(argument)
            continue
        if not equals:
            next_value = next(remaining, None)
            if next_value is None:
                return UsageRefused(f"build move: {name} needs a value")
            given = next_value
        if name in options or name == "--words" and not isinstance(why, admission_protocol.WordsNotGiven):
            return UsageRefused(f"build move: give {name} one time")
        if name == "--words":
            why = given
        else:
            options[name] = given
    return MoveCommand(words, why, options)


def step_unit(row: admission_records.Waiter) -> str:
    session = row.get("session_id", "")
    unit = row.get("unit", "")
    if not unit and session:
        unit = memory_admit.queue_unit(unit, session, memory_admit.priority_labels([session]))
    return "" if unit in (unit_labels.OWNER_NOT_RECORDED, "—") else unit


def move(selector: str, approval: approved_moves.WordsApproval | approved_moves.GrantApproval,
         actor: str, words: str, to_place: int) -> int:
    directory = store.root() / "admission"
    selected = select_step(directory, selector)
    if isinstance(selected, admission_protocol.Refused):
        print(f"build queue: {selected.reason}")
        return 3
    if isinstance(selected, admission_records.HeldPlace):
        # A kept place moves as a waiting run does (List 835).
        return record(directory, approved_moves.MoveRun(admission_records.kept_id(selected), selected.position,
                      approval, to_place), selected.unit, actor, words)
    if isinstance(selected, admission_records.NoWaiter):
        print(f"build queue: no waiting run matches {selector}")
        return 3
    step_key = selected.row.get("move_id", "")
    if not step_key:
        print(f"build queue: waiting run {selector} has no queue key")
        return 3
    return record(directory, approved_moves.MoveRun(step_key, selected.place, approval, to_place),
                  step_unit(selected.row), actor, words)


def parse_time(text: str) -> float:
    """Read an ISO time; a time with no zone is in the user's zone."""
    moment = datetime.fromisoformat(text)
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=user_zone())).timestamp()


def grant(agent: str, options: dict[str, str], actor: str, words: str) -> int | UsageRefused:
    units = tuple(unit for unit in options.get("--units", "").split(",") if unit)
    if not units:
        return UsageRefused("build move: a grant needs --units")
    if staff.local_snapshot().by_member_reference(agent) is None:
        return UsageRefused(f"build move: no staff member {agent}")
    if "--end" not in options and "--count" not in options:
        return UsageRefused("build move: a grant needs --end or --count")
    try:
        start = parse_time(options["--start"]) if "--start" in options else time.time()
        end = parse_time(options["--end"]) if "--end" in options else approved_moves.NoGrantEnd()
        count = int(options["--count"]) if "--count" in options else approved_moves.NoGrantCount()
    except ValueError as error:
        return UsageRefused(f"build move: {error}")
    if isinstance(count, int) and count < 1:
        return UsageRefused("build move: --count must be 1 or more")
    if isinstance(end, float) and end <= start:
        return UsageRefused("build move: --end must be after --start")
    return record(store.root() / "admission", approved_moves.GrantMoves(actor_agent(agent) or agent, units, start,
                  end, count), "", actor, words)


def run(command: MoveCommand) -> int | UsageRefused:
    words, options = command.words, command.options
    actor = admission_records.queue_command_actor()
    if words[:1] == ["grant"] or words[:1] == ["revoke"]:
        if len(words) != 2 or "--grant" in options or "--place" in options:
            return UsageRefused(USAGE)
        why = approved_moves.asked_words(command.why, actor)
        if isinstance(why, admission_protocol.Refused):
            return UsageRefused(f"build queue: {why.reason}")
        if words[0] == "grant":
            return grant(words[1], options, actor, why)
        if options:
            return UsageRefused(USAGE)
        return record(store.root() / "admission", approved_moves.RevokeGrant(words[1]), "", actor, why)
    if len(words) != 1 or len(words[0].split()) != 1 or options.keys() - {"--grant", "--place"}:
        return UsageRefused(USAGE)
    place = options.get("--place", "1")
    if not place.isdigit() or int(place) < 1:
        return UsageRefused(f"build move: --place {place} is not a place;"
                            + " give the place number that the Builds page shows")
    if "--grant" in options:
        if not isinstance(command.why, admission_protocol.WordsNotGiven):
            return UsageRefused("build move: a move with --grant uses the grant's words; omit --words")
        return move(words[0], approved_moves.GrantApproval(options["--grant"]), actor, "", int(place))
    why = approved_moves.asked_words(command.why, actor)
    if isinstance(why, admission_protocol.Refused):
        return UsageRefused(f"build queue: {why.reason}")
    return move(words[0], approved_moves.WordsApproval(), actor, why, int(place))


def main() -> int:
    command = parse_command(sys.argv[1:])
    if isinstance(command, UsageRefused):
        print(command.text)
        return 3
    if not command.words or command.words == ["--help"]:
        from scripts.build_queue.memory_feed import page_link

        print(USAGE)
        return page_link()
    try:
        result = run(command)
    except admission_protocol.AdmissionUnavailable as error:
        print(f"build queue: {error.reason}", file=sys.stderr)
        return 2
    except (OSError, ValueError, SharedStateWriteRefused) as error:
        print(f"build queue: {error}", file=sys.stderr)
        return 2
    if isinstance(result, UsageRefused):
        print(result.text)
        return 3
    return result


if __name__ == "__main__":
    raise SystemExit(main())
