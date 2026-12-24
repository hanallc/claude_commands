"""Check the holder of each delivery duty and, for Claude, its listener. The check changes no staff state."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, cast

from scripts.agents import remote
from scripts.herdr import herdr, herdr_types
from scripts.lib import conf, file_lock, peer_reach
from scripts.production import staff

# A copy of the staff record to the Mac takes about a second.
MAC_COPY_WAIT_SECONDS = 10
# A copy that has started takes its lock in this time.
MAC_COPY_START_SECONDS = 1
# The staff writer puts the copy in this file.
MAC_DIGEST = '/usr/bin/shasum -a 256 "$HOME/.local/state/staff/staff.json"'


@dataclass(frozen=True)
class Proof:
    """The holder passes each check on this machine."""

    holder: staff.StaffRow
    generation: int


@dataclass(frozen=True)
class Fault:
    """The first check that fails. The repair is empty when no command repairs the fault."""

    reason: str
    repair: str = ""


@dataclass(frozen=True)
class Endpoint:
    """The fields of the endpoint file that name its Courier."""

    generation: int
    session: str
    pid: int


class Check(Enum):
    PASSED = "passed"


MAC_DIFFERS = Fault(f"The staff record on the Mac differs from the record on {staff.OWNER_MACHINE}. "
                    + "The next change of the staff record copies it to the Mac")


def check() -> int:
    """Print one line for each family. Return 0 only when each family passes."""
    if not staff.is_owner():
        raise staff.StaffRefused(f"Run agents delivery check on {staff.OWNER_MACHINE}, which owns the staff record.")
    record = staff.snapshot()
    results = {duty: _holder_proof(record, duty) for duty in staff.DELIVERY_FAMILY}
    if any(isinstance(result, Proof) for result in results.values()):
        mac = _check_mac_copy()
        later = staff.authority_snapshot()
        results = {duty: _confirmed(result, mac, later, duty) for duty, result in results.items()}
    for duty, result in results.items():
        print(f"{staff.DELIVERY_FAMILY[duty].capitalize()}: {_result_text(duty, result)}")
    return int(any(isinstance(result, Fault) for result in results.values()))


def _confirmed(result: Proof | Fault, mac: Fault | Literal[Check.PASSED], later: staff.StaffSnapshot,
               duty: staff.Duty) -> Proof | Fault:
    """Keep the proof only when the Mac has the record and the later record has the same holder."""
    if isinstance(result, Fault):
        return result
    if isinstance(mac, Fault):
        return mac
    if any((row.id, row.current_session, row.delivery_generation)
           == (result.holder.id, result.holder.current_session, result.generation)
           for row in later.rows if duty in row.duties):
        return result
    return Fault("The staff record changed during the check", "agents delivery check")


def _result_text(duty: staff.Duty, result: Proof | Fault) -> str:
    if isinstance(result, Proof):
        return f"ready. {result.holder.name} holds {duty} with generation {result.generation}."
    repair = f" Run: {result.repair}" if result.repair else ""
    return f"not ready. {result.reason.rstrip('.')}.{repair}"


def _holder_proof(record: staff.StaffSnapshot, duty: staff.Duty) -> Proof | Fault:
    """Check the holder, its family, its live process and, for Claude, its endpoint."""
    move = staff.duty_move_command(duty)
    try:
        holder = staff.duty_holder(record, duty)
    except staff.StaffRefused as error:
        return Fault(str(error))
    if isinstance(holder, staff.NoDutyHolder):
        for row in record.rows:
            if duty in row.duties and isinstance(row.worktree, staff.RemovedWorktree):
                return Fault(f"The worktree of {row.name} is removed", move)
        return Fault(f"No staff row holds {duty}", move)
    try:
        staff.require_delivery_holder(holder, duty)
    except staff.StaffRefused as error:
        return Fault(str(error), move)
    resume = f"agents resume {holder.id}"
    if isinstance(holder.exited, staff.Exited):
        return Fault(f"{holder.name} has exited", resume)
    family = staff.DELIVERY_FAMILY[duty]
    try:
        observed = herdr.read_conversation(holder.current_session, family)
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        observed = herdr.UnknownConversation(str(error))
    if isinstance(observed, herdr.UnknownConversation):
        return Fault(f"The live process of {holder.name} is not known: {' '.join(observed.reason.split())}")
    if isinstance(observed, herdr.StoppedConversation):
        return Fault(f"The session of {holder.name} has no live process on {staff.OWNER_MACHINE}", resume)
    generation = holder.delivery_generation
    if isinstance(generation, staff.NoDeliveryGeneration):
        return Fault(f"The staff record has no generation for {holder.name}", f"agents duty move {duty} --to {holder.id}")
    if family == "claude":
        endpoint = _check_endpoint(holder, generation, observed.pids)
        if isinstance(endpoint, Fault):
            return endpoint
    return Proof(holder, generation)


def endpoint_path(generation: int) -> Path:
    """The endpoint file of one generation.

    The rule is `run_root` in `src/constants.rs` and `folder` in `src/transport/claude/endpoint.rs` of cargo-courier.
    """
    runtime, state = (Path(os.environ.get(name, "")) for name in ("XDG_RUNTIME_DIR", "XDG_STATE_HOME"))
    state = state if state.is_absolute() else Path.home() / ".local/state"
    run_root = runtime / "cargo-courier" if runtime.is_absolute() else state / "cargo-courier/run"
    return run_root / "claude" / str(generation) / "endpoint.json"


def _check_endpoint(holder: staff.StaffRow, generation: int, pids: tuple[int, ...]) -> Fault | Literal[Check.PASSED]:
    """Compare the endpoint of the generation with the holder and its live process, then require its listener."""
    path = endpoint_path(generation)
    name = f"The endpoint of {holder.name} for generation {generation}"
    try:
        endpoint = _read_endpoint(path)
    except FileNotFoundError:
        return Fault(f"{holder.name} has no endpoint for generation {generation}")
    except OSError as error:
        return Fault(f"{name} is not readable: {error.strerror or error}")
    except ValueError:
        return Fault(f"{name} has a wrong form")
    if endpoint.generation != generation:
        return Fault(f"{name} names generation {endpoint.generation}")
    if endpoint.session != holder.current_session:
        return Fault(f"{name} names another session")
    if endpoint.pid not in pids:
        return Fault(f"{name} names another process than the live Claude process")
    try:
        listens = _listener_runs(path.parent)
    except OSError as error:
        return Fault(f"{name} is not readable: {error.strerror or error}")
    return Check.PASSED if listens else Fault(f"No cargo-courier listen process runs for generation {generation} of {holder.name}")


def _listener_runs(folder: Path) -> bool:
    """Tell if a listen process holds its lock on the folder.

    The endpoint file stays after a signal ends the process. The rule is `HeldFolder::is_held` in
    `src/transport/claude/held_folder.rs` of cargo-courier.
    """
    try:
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        # The close releases the lock.
        os.close(descriptor)
    return False


def _read_endpoint(path: Path) -> Endpoint:
    """Read the form of `Endpoint` in `src/transport/claude/endpoint.rs`. Raise ValueError for another form."""
    value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    match fields:
        case {"generation": int() as generation, "session": str() as session, "pid": int() as pid,
              "start": str(), "wake_socket": str()} if len(fields) == 5 and bool not in (type(generation), type(pid)):
            return Endpoint(generation, session, pid)
        case _:
            raise ValueError("unknown form")


def _check_mac_copy() -> Fault | Literal[Check.PASSED]:
    """Compare the records. After a difference, compare again, because a new copy can start before it takes its lock."""
    result = _compare_mac_copy()
    if result == MAC_DIFFERS:
        time.sleep(MAC_COPY_START_SECONDS)
        result = _compare_mac_copy()
    return result


def _compare_mac_copy() -> Fault | Literal[Check.PASSED]:
    """Compare the record on the Mac with the local record. The lock keeps a new copy away until the end."""
    record = staff.record_path()
    seconds = remote.STANDARD_TIME_LIMIT["seconds"]

    def call(command: list[str]) -> peer_reach.Reply:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=seconds, check=False)
        return done.returncode, done.stdout, done.stderr

    try:
        with file_lock.exclusive_within(record.with_name(staff.MAC_COPY_LOCK), MAC_COPY_WAIT_SECONDS) as lock:
            if lock is file_lock.LockResult.BUSY:
                return Fault(f"The copy of the staff record to the Mac did not end in {MAC_COPY_WAIT_SECONDS} s")
            digest = hashlib.sha256(record.read_bytes()).hexdigest()
            code, output, errors = peer_reach.run(remote.other_machine(), [MAC_DIGEST], call)
    except subprocess.TimeoutExpired:
        return Fault(f"The Mac did not answer in {seconds:g} s")
    except (OSError, conf.Unusable) as error:
        return Fault(f"The staff record on the Mac is not compared: {error}")
    if code:
        reason = " ".join(errors.split()) or f"exit {code}"
        return Fault(f"The Mac did not answer: {reason}" if code == peer_reach.SSH_NOT_CONNECTED
                     else f"The Mac did not read its staff record: {reason}")
    if output.split()[:1] != [digest]:
        return MAC_DIFFERS
    return Check.PASSED
