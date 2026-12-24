"""Save approved queue moves and move grants for the next admission pass (List 408)."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
from typing import BinaryIO, cast

from scripts.build_hold import override_guard
from scripts.build_queue import admission_protocol as wire, admission_records as records
from scripts.build_queue import snapshot_codec as codec
from scripts.buildlog import store
from scripts.lib.atomic_file import sync_folder

JOURNAL_NAME = "queue_moves.jsonl"
STATE_KEY = "moves"


def asked_words(why: str | wire.WordsNotGiven, actor: str) -> str | wire.Refused:
    """Resolve nate's words before a queue change."""
    if isinstance(why, str) and why.strip():
        return why
    if actor == records.PLAIN_SHELL_ACTOR:
        return records.PLAIN_SHELL_WORDS
    return wire.Refused("--words is required: pass nate's words; the queue did not change")


@dataclass(frozen=True)
class WordsApproval:
    """nate's words in the request approve this one move."""


@dataclass(frozen=True)
class GrantApproval:
    """A grant of nate in force approves this move of its agent."""
    grant: str


@dataclass(frozen=True)
class MoveRun:
    """Put one exact waiting run, or one kept place, at the place the asker names, as a page drag does."""
    step_key: str
    from_place: int
    approval: WordsApproval | GrantApproval
    # The place number on the Builds page; 1 is the head.
    to_place: int


@dataclass(frozen=True)
class NoGrantEnd:
    """The grant has no end time; its count closes it."""


@dataclass(frozen=True)
class NoGrantCount:
    """The grant allows each move until its end time."""


@dataclass(frozen=True)
class GrantMoves:
    """nate lets one agent, by staff ID, move the runs of named units."""
    agent: str
    units: tuple[str, ...]
    start: float
    end: float | NoGrantEnd
    count: int | NoGrantCount


@dataclass(frozen=True)
class RevokeGrant:
    grant: str


@dataclass(frozen=True)
class PersonAction:
    id: str
    action: MoveRun | GrantMoves | RevokeGrant
    unit: str
    actor: str
    # The actor's staff ID, or no text when the actor has no staff row.
    agent: str
    written_at: float
    words: str


@dataclass(frozen=True)
class ActionRefused:
    """The service does not apply the record, for this reason."""
    reason: str


@dataclass(frozen=True)
class ActionNotApplied:
    id: str
    unit: str
    actor: str
    reason: str
    step_key: str = ""


@dataclass(frozen=True)
class AppliedMove:
    """An approved move in force. It ends when its run starts, cancels or exits."""
    id: str
    unit: str
    actor: str
    agent: str
    # nate's words: the move's own words, or the words of its grant.
    words: str
    approval: WordsApproval | GrantApproval
    from_place: int
    at: float
    to_place: int


@dataclass(frozen=True)
class NotRevoked:
    pass


@dataclass(frozen=True)
class SavedGrant:
    grant: GrantMoves
    words: str
    given_by: str
    given_at: float
    used: int = 0
    revoked_at: float | NotRevoked = NotRevoked()


@dataclass(frozen=True)
class MoveProgress:
    offset: int = 0
    refusals: tuple[ActionNotApplied, ...] = ()
    # The queue key of the waiting run, or the id of the kept place.
    moves: dict[str, AppliedMove] = field(default_factory=dict)
    grants: dict[str, SavedGrant] = field(default_factory=dict)


def grant_refusal(saved: SavedGrant, agent: str, unit: str, at: float) -> str:
    """Name why a grant does not approve this move, or return no text."""
    grant = saved.grant
    if not isinstance(saved.revoked_at, NotRevoked):
        return "the grant was revoked"
    if agent != grant.agent:
        return "the grant names another agent"
    if unit not in grant.units:
        return f"the grant does not name unit {unit or 'with no name'}"
    if at < grant.start:
        return "the grant has not started"
    if isinstance(grant.end, float) and at >= grant.end:
        return "the grant ended"
    if isinstance(grant.count, int) and saved.used >= grant.count:
        return "the grant has no moves left"
    return ""


def _saved_state(directory: Path) -> MoveProgress:
    try:
        state = cast(dict[str, object], json.loads((directory / "state.json").read_bytes()))
    except FileNotFoundError:
        return MoveProgress()
    value = state.get(STATE_KEY)
    return cast(MoveProgress, codec.parse_snapshot_value(value, MoveProgress)) if value is not None else MoveProgress()


def _entries(stream: BinaryIO, offset: int) -> Iterator[tuple[int, PersonAction]]:
    if offset < 0 or offset > os.fstat(stream.fileno()).st_size:
        raise ValueError("invalid saved move offset")
    _ = stream.seek(offset)
    while (line := stream.readline()).endswith(b"\n"):
        yield stream.tell(), wire.parse_record(line.decode(), PersonAction)


def pending_actions(directory: Path, offset: int) -> Iterator[tuple[int, PersonAction]]:
    try:
        stream = (directory / JOURNAL_NAME).open("rb")
    except FileNotFoundError:
        return
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        # Release the lock before the service applies or persists any change.
        pending = tuple(_entries(stream, offset))
    yield from pending


def move_progress(directory: Path) -> MoveProgress:
    return _saved_state(directory) if (directory / JOURNAL_NAME).exists() else MoveProgress()


def action_status(directory: Path, progress: MoveProgress | None = None
                  ) -> tuple[PersonAction | ActionNotApplied, ...]:
    if progress is None:
        progress = move_progress(directory)
    return (*progress.refusals, *(action for _, action in pending_actions(directory, progress.offset)))


class RevokeRefused(ValueError):
    """The named grant does not exist or already has a revocation."""


def _check_revoke(directory: Path, stream: BinaryIO, grant: str) -> None:
    """Check the saved grant and the pending records under the append lock."""
    progress = _saved_state(directory)
    saved = progress.grants.get(grant)
    known = saved is not None
    if saved is not None and not isinstance(saved.revoked_at, NotRevoked):
        raise RevokeRefused("the grant was revoked")
    for _, entry in _entries(stream, progress.offset):
        if isinstance(entry.action, GrantMoves) and entry.id == grant:
            known = True
        elif known and isinstance(entry.action, RevokeGrant) and entry.action.grant == grant:
            raise RevokeRefused("the grant was revoked")
    if not known:
        raise RevokeRefused(f"no grant {grant}")


def save_action(directory: Path, action: PersonAction) -> None:
    path = directory / JOURNAL_NAME
    override_guard.require_shared_state_write(Path(__file__), "build_queue/approved_moves.py", path)
    with store.locked_append(path) as stream:
        if isinstance(action.action, RevokeGrant):
            _check_revoke(directory, stream, action.action.grant)
        store.append_locked(stream, codec.snapshot_value(action))
    sync_folder(directory)
