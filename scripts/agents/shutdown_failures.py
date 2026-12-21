"""Keep one active restart failure per session and account."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.agents.stop_results import shutdown_state_root
from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic

_KEY_PREFIX = "resume-ended:"
_PAIR = re.compile(r"[a-f0-9]{64}")
_FAILURE_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{64})")


class RestartFailureNotice(TypedDict):
    account: str
    generation: str
    session: str
    reference: str
    # Older watchdog records have no failure ID.
    failure_id: NotRequired[str]
    delivered: NotRequired[bool]


@dataclass(frozen=True)
class ActiveRestartFailure:
    id: str
    accepted: bool


@dataclass(frozen=True)
class NoActiveRestartFailure:
    """There is no failure for this launch to close."""


def _pair(identity: str, account: str) -> str:
    return sha256(f"{identity}\0{account}".encode()).hexdigest()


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


def _read(path: Path) -> dict[str, ActiveRestartFailure]:
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("invalid restart failures")
    failures: dict[str, ActiveRestartFailure] = {}
    for pair, entry in cast(dict[str, object], raw).items():
        if _PAIR.fullmatch(pair) and isinstance(entry, dict):
            fields = cast(dict[str, object], entry)
            identity, accepted = fields.get("id"), fields.get("accepted")
            if isinstance(identity, str) and _FAILURE_ID.fullmatch(identity) and isinstance(accepted, bool):
                failures[pair] = ActiveRestartFailure(identity, accepted)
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
            write_text_atomic(path, json.dumps({pair: asdict(failure) for pair, failure in failures.items()}),
                              new_file_mode=0o600)


def active(identity: str, account: str) -> ActiveRestartFailure | NoActiveRestartFailure:
    return _read(_path()).get(_pair(identity, account), NoActiveRestartFailure())


def any_active() -> bool:
    return bool(_read(_path()))


def _reserve_failure(identity: str, account: str) -> ActiveRestartFailure:
    pair = _pair(identity, account)
    with _edit() as failures:
        failure = failures.get(pair)
        if failure is None:
            failure = ActiveRestartFailure(uuid4().hex, False)
            failures[pair] = failure
    return failure


def prepare(identity: str, notice: RestartFailureNotice) -> RestartFailureNotice:
    if "failure_id" in notice:
        return notice
    return {**notice, "failure_id": _reserve_failure(identity, notice["account"]).id}


def reserve_notice_key(identity: str, account: str) -> str:
    """Use the same key space as the restart failure notice."""
    return _KEY_PREFIX + _reserve_failure(identity, account).id


def deliver(identity: str, notice: RestartFailureNotice, send: Callable[[str], bool]) -> bool:
    """Serialize delivery for this pair without holding the state lock during transport."""
    pair = _pair(identity, notice["account"])
    folder = _path().parent / "restart-notice-locks"
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / pair):
        prepared = prepare(identity, notice)
        failure = active(identity, notice["account"])
        if not isinstance(failure, ActiveRestartFailure) or failure.id != prepared.get("failure_id"):
            return True
        if failure.accepted:
            return True
        key = _KEY_PREFIX + failure.id
        if not _sender_accepted(key) and not send(key):
            return False
        with _edit() as failures:
            if failures.get(pair) == failure:
                failures[pair] = ActiveRestartFailure(failure.id, True)
        return True


def close(identity: str, account: str, failure_id: str) -> None:
    """Close only the failure associated with the observed launch."""
    pair = _pair(identity, account)
    with _edit() as failures:
        failure = failures.get(pair)
        if failure is not None and failure.id == failure_id:
            del failures[pair]
