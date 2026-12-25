"""Keep one active restart failure per session."""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.agents.stop_results import shutdown_state_root
from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic

_KEY_PREFIX = "resume-ended:"
# An older version kept one record per session and account under a hash. Its records are not read.
_ACCOUNT_RECORD = re.compile(r"[a-f0-9]{64}")
_FAILURE_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{64})")


class RestartFailureNotice(TypedDict):
    account: str
    generation: str
    session: str
    reference: str
    # Older watchdog records have no failure ID.
    failure_id: NotRequired[str]
    cause: NotRequired[str]
    # The move that started this process, when its mover started the stay check.
    move_batch: NotRequired[str]
    delivered: NotRequired[bool]


@dataclass(frozen=True)
class ActiveRestartFailure:
    id: str
    accepted: bool
    # The failure ends at this time at the latest. A session that runs without quota sets it to the reset of its account.
    latest_end: float = math.inf


@dataclass(frozen=True)
class NoActiveRestartFailure:
    """There is no failure for this launch to close."""


def _path() -> Path:
    return shutdown_state_root() / "restart-failures.json"


def _sender_accepted(key: str) -> bool:
    from scripts.message import send

    state = send.read_key_states(require_readable=True).get(key)
    if state is None:
        return False
    pending = send.pending_deliveries(state)
    return "acknowledged" in state or any(
        address not in pending or pending[address]["started"] != at for address, at in state["last"].items())


def _saved(path: Path) -> dict[str, object]:
    """Return every saved entry, also one that is no longer active."""
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("invalid restart failures")
    return cast(dict[str, object], raw)


def _read(path: Path) -> dict[str, ActiveRestartFailure]:
    now = datetime.now(timezone.utc).timestamp()
    failures: dict[str, ActiveRestartFailure] = {}
    for session, entry in _saved(path).items():
        if _ACCOUNT_RECORD.fullmatch(session):
            continue
        if isinstance(entry, dict):
            fields = cast(dict[str, object], entry)
            failure_id, accepted = fields.get("id"), fields.get("accepted")
            latest_end = fields.get("latest_end", math.inf)
            if (isinstance(failure_id, str) and _FAILURE_ID.fullmatch(failure_id) and isinstance(accepted, bool)
                    and isinstance(latest_end, (int, float))):
                if now < latest_end:
                    failures[session] = ActiveRestartFailure(failure_id, accepted, latest_end)
                continue
        raise ValueError("invalid active restart failure")
    return failures


@contextmanager
def _edit() -> Generator[dict[str, ActiveRestartFailure]]:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        failures = _read(path)
        before = dict(failures)
        yield failures
        if failures != before:
            write_text_atomic(path, json.dumps({session: asdict(failure) for session, failure in failures.items()}),
                              new_file_mode=0o600)


def active(identity: str) -> ActiveRestartFailure | NoActiveRestartFailure:
    return _read(_path()).get(identity, NoActiveRestartFailure())


def any_active() -> bool:
    return bool(_read(_path()))


def _reserve_failure(identity: str) -> ActiveRestartFailure:
    with _edit() as failures:
        failure = failures.get(identity)
        if failure is None:
            failure = ActiveRestartFailure(uuid4().hex, False)
            failures[identity] = failure
    return failure


def prepare(identity: str, notice: RestartFailureNotice) -> RestartFailureNotice:
    if "failure_id" in notice:
        return notice
    return {**notice, "failure_id": _reserve_failure(identity).id}


def reserve_notice_key(identity: str) -> str:
    """Use the same key space as the restart failure notice."""
    return _KEY_PREFIX + _reserve_failure(identity).id


def deliver(identity: str, notice: RestartFailureNotice, send: Callable[[str], bool]) -> bool:
    """Serialize delivery for this session without holding the state lock during transport."""
    folder = _path().parent / "restart-notice-locks"
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / sha256(identity.encode()).hexdigest()):
        prepared = prepare(identity, notice)
        failure = active(identity)
        if not isinstance(failure, ActiveRestartFailure) or failure.id != prepared.get("failure_id"):
            return True
        if failure.accepted:
            return True
        key = _KEY_PREFIX + failure.id
        if not _sender_accepted(key) and not send(key):
            return False
        with _edit() as failures:
            current = failures.get(identity)
            if current is not None and current.id == failure.id:
                failures[identity] = replace(current, accepted=True)
        return True


def close(identity: str, failure_id: str) -> None:
    """Close only the failure associated with the observed launch."""
    with _edit() as failures:
        failure = failures.get(identity)
        if failure is not None and failure.id == failure_id:
            del failures[identity]


def forget(identities: Collection[str]) -> bool:
    """Delete the records of removed sessions. Report if a record was deleted."""
    path = _path()
    # Most removed sessions have no record. Those take no lock and write nothing.
    if _saved(path).keys().isdisjoint(identities):
        return False
    with file_lock.exclusive(path.with_suffix(".lock")):
        saved = _saved(path)
        kept = {session: entry for session, entry in saved.items() if session not in identities}
        if len(kept) == len(saved):
            return False
        write_text_atomic(path, json.dumps(kept), new_file_mode=0o600)
    return True


def end_at(identity: str, failure_id: str, at: datetime) -> None:
    """Keep the failure of a session that runs without quota until the quota returns."""
    with _edit() as failures:
        failure = failures.get(identity)
        if failure is not None and failure.id == failure_id:
            failures[identity] = replace(failure, latest_end=at.timestamp())
