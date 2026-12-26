#!/usr/bin/env python3
"""Record a phase's berth reservation as `Active` once a first touch has acquired it.

Each open phase of a unit has its own directory (`scripts/direct/phase_paths.py`), holding its
reservation state, its baselines and its `files` list, so a later phase running beside the
current one keeps its own state. A unit director persists `enrolled_awaiting_first_touch` in
the phase's `delegated_phase_reservation_state.json` before dispatch, and the first edit that
a clear `cargo-berth check` acquires turns it `Active`. Each phase checks as its own berth
session from its work record. A phase opened beside another holds its own
reservation; a path a sibling phase already holds answers `left_unmapped` with the sibling's
reservation, which is never recorded here (`docs/direct/phase_reservation.md` →
<PhaseReservationContract/>). The map must name the reservation and run for this phase or the director's bare session.
An open sibling can hold it through its state or its Berth session map.
A missing checkout prevents lookup of a sibling's legacy key when the sibling has no saved name.
Codex workers edit through `apply_patch`, so the Codex
pre-edit hook (`scripts/hooks/pre-tool-use-berth.py`) runs that check and writes `Active`
here. `record-active` is the checkpoint-time backstop for a first touch the hook did not see:
it checks every path the phase changed since its baseline and writes `Active` from the answer.
A merge into the branch, at phase start or later, adds only the paths it resolved by hand.

A phase is open while the progress recorder lists it as started and unfinished. Every change to it goes through a verb,
so no session writes it by hand: `enroll` writes the first state from the `/sync board` answer
and keeps that answer in the phase's `board_result`, `repair` restores a lost record from
berth's session map after the recorder confirms the phase is open and its board confirms the reservation is active, `committed` turns
`Active` into the pending release. `release` can write the same state from the open phase's recorded checkpoint at HEAD.
`clear` removes an inactive state, or a pending one once its release names the
same checkpoint commit and leaves `reservation_released`. A style ticket's checkpoint passes
`committed --ticket`: the pending state then names the ticket and the unit's worktree, step 7 of
<CheckpointCommit/> releases nothing, and `release-held`, run by `style_ledger.py ticket merge`,
releases the reservation from that worktree and clears the record. Released phases take no part in edit
attribution or lost-record repair while their plan review finishes. A recorder-open phase with no
state file and no berth mapping of its own was never enrolled, as FinalGate's `final` phase, and is
no lost record. A mapping to a reservation of another folder is no lost record either, and `repair` refuses it.
A phase that waits for its first edit takes no edit while it has such a mapping. The ad hoc work of the folder takes it.
The hook opens ad hoc work for edits in a folder with no open work.
The release of that work removes its folder. The hook reads the recorder's
state in process. `progress_history.py finish-phase` clears an inactive state when the
phase completes. `start-phase` restores a finished phase's enrolled state from the kept board answer and removes the release marker.
It removes the worktree override and baselines before the next claim.
With one
open phase in the edit's worktree every edited path is that phase's. With several, a path is the phase's whose `files`
list covers it: one repository-relative path per line, a trailing `/` covering the tree below.
The staff row supplies the home folder.
`claim --repo` writes a `worktree` file only when the phase uses a separate model worktree.

`enrolled_awaiting_first_touch` turns `Active`, and an `Active` record follows a new
reservation of its own phase: once cargo-berth releases the recorded one, as a shrink's
checkpoint does, the phase's next edit acquires another, and drift must name that one
(cargo-liner, 2026-10-21). `record-active` on an `Active` record reads the recorded reservation
on berth's board, and a released one takes the phase's live reservation. Every other state is
left as it is: the checkpoint's own states belong to <CheckpointCommit/>.

`repair --to` points an open phase's Active record at a named Active reservation.
The named reservation must belong to the recorded coordination run and phase worktree.
Its scopes must cover a nonempty phase files list.
The check publishes the phase session mapping. The record keeps the log entry so a retry can finish the switch.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import mmap
import os
import pwd
import shlex
import subprocess
import sys
from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from stat import S_ISDIR
from tempfile import TemporaryDirectory
from typing import Literal, NamedTuple, TextIO, TypedDict, cast, overload
from uuid import UUID, uuid4

from scripts.berth import alerts
from scripts.berth.holders import default_order_notice, default_orders
from scripts.herdr.pane_env import BERTH_SESSION_ENV
from scripts.lib.patch_text import patch_paths as patch_paths
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, create_text_atomic, write_bytes_atomic, write_text_atomic
from scripts.lib import berth_board, berth_release, build_folders, copy_record, git_files, session_folder, unit_runs
from scripts.lib.berth_board import CHECK_TIMEOUT_SECONDS as CHECK_TIMEOUT_SECONDS
from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT as BOUND_PHASE_ENVIRONMENT
from scripts.lib.process_failure import failure_detail
from scripts.lib.verify_script_pin import VerifyScriptPin, from_code_root
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.agents import worker_lifecycle
from scripts.worktree import worktree_records

from scripts.direct import recorder_state  # noqa: E402
from scripts.direct.phase_paths import (
    EDIT_WORK_PREFIX as EDIT_WORK_PREFIX,
    PHASES_DIR as PHASES_DIR,
    WORKTREE_FILE as WORKTREE_FILE,
    live_phase_run,
    phase_directory as phase_directory,
    phase_directory_name as phase_directory_name,
    phase_name as phase_name,
    run_directory as run_directory,
    work_directories as work_directories,
)

REPAIRS_FILE = "reservation_repairs.log"
SWITCH_LOG_ENTRY = "reservation_switch_log_entry"
RELEASED_FILE = "reservation_released"
STATE_FILE = "delegated_phase_reservation_state.json"
BASELINE_FILE = "phase_baseline"
BASELINE_STATUS_FILE = "progress_baseline_status"
FILES_FILE = "files"
MOVE_UNIT_HOME = "Move the unit home into the worktree model by the showrunner's order."
AWAITING_FIRST_TOUCH = "enrolled_awaiting_first_touch"
ACTIVE = "active"
NOT_ENROLLED = "repository_not_enrolled"
PENDING = "checkpoint_committed_awaiting_release_confirmation"
PENDING_FIELD = "checkpoint_release_confirmation_pending"
# The style ticket whose merge releases a pending reservation, and the worktree that release runs in.
HELD_FOR_TICKET = "held_for_ticket"
WORKTREE = "worktree"
# Berth keeps an outstanding reservation open even when it has a protected tip.
CHECKPOINT_RELEASED = frozenset({"released_after_checkpoint"})
# A normal release records the checkpoint before Berth confirms integration.
CHECKPOINT_RECORDED = CHECKPOINT_RELEASED | {"outstanding"}
RELEASED_WITHOUT_CHECKPOINT = "released_without_checkpoint"
RELEASED_LIFECYCLES = CHECKPOINT_RELEASED | {RELEASED_WITHOUT_CHECKPOINT}
UNKNOWN_RESERVATION = "unknown_reservation"
# The key under which a board answer keeps the reason for a failed read.
BOARD_READ_FAILURE = "board_read_failure"
HOLDS_RESERVATION = frozenset({ACTIVE, PENDING})
# A checkpoint's display form.
SHORT_COMMIT = 7
# The repository a verb resolves commit names in when the caller names none.
WORKING_DIRECTORY = Path(".")
# The phase's kept `/sync board` answer, and the first state each answer writes.
BOARD_RESULT_FILE = "board_result"
BOARD_STATES = {"board_ready": AWAITING_FIRST_TOUCH, "unconfigured": NOT_ENROLLED}
CLEAR = "clear"
UNCONFIGURED = "unconfigured"
LEDGER_UNREADABLE = "ledger_unreadable"
# Answers that let an edit through unchecked, as the engine's own edit hook does: an unenrolled
# repository, and a ledger it cannot read (a scratch clone has none), since ledger loss fails open.
FAILS_OPEN = frozenset({UNCONFIGURED, LEDGER_UNREADABLE})
# A claim overlaps other holders, and the caller lets it record no order with them.
ORDER_NEEDED = "order_needed"
SESSION_ENVIRONMENT = BERTH_SESSION_ENV
PHASE_BINDINGS = "berth-owner-bindings"
INSTANCE_NAMES_DIR = "berth_instances"
# The engine leaves the phase unmapped when another session holds every checked path.
LEFT_UNMAPPED = "left_unmapped"
# cargo-berth's ledger folder in the repository's common git directory, and its map from a
# harness session id to the reservation that session holds.
LEDGER_DIRECTORY = "cargo-berth"
SESSION_MAP_FILE = "session-identities.json"
JOURNAL_FILE = "journal.ndjson"
# A phase keeps the last folder answer here.
RESERVATION_FOLDER_FILE = "reservation_folder.json"
# The journal events that set the folder of a reservation, with the field that names the folder.
FOLDER_EVENTS = {"claim": "worktree_root", "relocate_worktree": "current_root", "rebind_worktree": "current_worktree_root"}
# cargo-berth refuses a request above 16384 bytes. The rest is for the fields that berth adds to the scopes.
CHECK_REQUEST_BYTES = 12 * 1024


class Acquisition(NamedTuple):
    """The reservation a clear check acquired or found already held."""

    reservation_id: str
    coordination_run_id: str
    phase_start_head: str


class ReservedScope(TypedDict):
    kind: Literal["file", "tree"]
    path: str


class BoundReleaseState(Enum):
    RELEASED = "released"
    RELEASED_BEFORE = "released before"
    STAYS_HELD = "stays held"
    NOTHING_TO_RELEASE = "nothing to release"


class BoundRelease(NamedTuple):
    """The result of a bound release. The detail names the reservation, or the reason for no release."""

    state: BoundReleaseState
    detail: str


class _UnownedAcquisition(Enum):
    SIBLING = "sibling"
    UNMAPPED = "unmapped"


class CheckAnswer(NamedTuple):
    """The answer of cargo-berth, with the reservations that got an order now without a request.

    For `answered`, the default answer recorded that the first ready checkpoint merges first.
    For `after`, the claim recorded that this work merges after the reservation.
    """

    status: str
    message: str
    acquisition: Acquisition | None
    session_mapping: str = ""
    answered: tuple[str, ...] = ()
    after: tuple[str, ...] = ()

    def with_orders(self, other: CheckAnswer) -> CheckAnswer:
        """Add the orders of another check of the same work, because cargo-berth names each one time."""
        return self._replace(answered=tuple(dict.fromkeys((*other.answered, *self.answered))),
                             after=tuple(dict.fromkeys((*other.after, *self.after))))


class KnownPhaseWorktree(NamedTuple):
    """The phase folder from staff or an explicit checkout override."""

    root: Path


class AllPhaseWorktrees(NamedTuple):
    """A caller without an edit root keeps the original attribution across all phases."""


ALL_PHASE_WORKTREES = AllPhaseWorktrees()


class OpenPhase(NamedTuple):
    """A phase open in the recorder, or a legacy run's still-held reservation state."""

    phase: str
    directory: Path
    worktree: KnownPhaseWorktree


class PhaseMissingRecord(NamedTuple):
    """A phase directory whose reservation record must be restored before its paths can be edited."""

    phase: str
    directory: Path


class NoOpenPhaseHere(NamedTuple):
    """No open phase runs in this edit root."""


class Attribution(NamedTuple):
    """Edited scopes grouped by the open phase that owns them, and the scopes no single phase owns."""

    by_phase: dict[OpenPhase, list[str]]
    refused: list[str]


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def repository_root(directory: Path) -> Path | None:
    result = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
    return Path(result.stdout.strip()) if result.returncode == 0 and result.stdout.strip() else None


def repository_paths(root: Path, directory: Path, paths: list[str]) -> list[str]:
    """The paths as berth scopes: repository-relative, with any outside the repository dropped."""
    scopes: list[str] = []
    for path in paths:
        try:
            scope = (directory / path).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            continue
        if scope != "." and scope not in scopes:
            scopes.append(scope)
    return scopes


def _answer_message(envelope: dict[str, object]) -> str:
    """Read the message. For a worktree that cargo-berth could not read, add the reservations of that worktree."""
    message, blocking = _string(envelope.get("message")), envelope.get("blocked_by")
    if envelope.get("status") != alerts.HOLDER_UNREAD or not isinstance(blocking, list) or not blocking:
        return message
    names = ", ".join(map(str, cast(list[object], blocking)))
    return f"{message} Open reservations of that worktree: {names}.".lstrip()


def parse_answer(stdout: str) -> CheckAnswer:
    try:
        envelope = _object(cast(object, json.loads(stdout)))
    except ValueError:
        return CheckAnswer("malformed", f"cargo-berth printed no JSON envelope: {stdout.strip()[:200]}", None)
    alerts.keep(envelope)
    data = _object(_object(envelope.get("payload")).get("data"))
    acquired = _object(data.get("acquisition"))
    fields = (_string(acquired.get(name)) for name in Acquisition._fields)
    acquisition = Acquisition(*fields)
    answered = data.get("answered")
    return CheckAnswer(
        _string(envelope.get("status")) or "malformed",
        _answer_message(envelope),
        acquisition if all(acquisition) else None,
        _string(_object(acquired.get("session_mapping_publication")).get("status")),
        tuple(str(holder) for holder in cast(list[object], answered)) if isinstance(answered, list) else (),
    )


def _git_common_directory(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)


def session_reservation(root: Path, session_id: str) -> tuple[str, str] | None:
    """The reservation and run cargo-berth's session map names for `session_id`, if any."""
    result = _git_common_directory(root)
    if result.returncode != 0 or not session_id:
        return None
    path = Path(result.stdout.strip()) / LEDGER_DIRECTORY / SESSION_MAP_FILE
    try:
        identities = _object(_object(cast(object, json.loads(path.read_text(encoding="utf-8")))).get("identities"))
    except (OSError, UnicodeError, ValueError):
        return None
    return _mapped_reservation(identities, session_id)


def _mapped_reservation(identities: dict[str, object], session_id: str) -> tuple[str, str] | None:
    mapped = _object(identities.get(session_id))
    reservation, run = _string(mapped.get("reservation_id")), _string(mapped.get("coordination_run_id"))
    return (reservation, run) if reservation and run else None


class _KeptFolder(NamedTuple):
    """The last folder answer of a phase, with the journal file and the position that the read reached."""

    folder: str = ""
    journal: str = ""
    end: int = 0


def _read_kept_folder(directory: Path, reservation: str) -> _KeptFolder:
    try:
        saved = _object(cast(object, json.loads((directory / RESERVATION_FOLDER_FILE).read_text(encoding="utf-8"))))
    except (OSError, ValueError):
        return _KeptFolder()
    end = saved.get("end")
    if saved.get("reservation_id") != reservation or not isinstance(end, int):
        return _KeptFolder()
    return _KeptFolder(_string(saved.get("folder")), _string(saved.get("journal")), end)


def _keep_folder(directory: Path, reservation: str, kept: _KeptFolder) -> None:
    # Without a kept answer the next edit reads the full journal again.
    if _live_run_refusal(directory):
        return
    with suppress(OSError):
        write_text_atomic(directory / RESERVATION_FOLDER_FILE,
                          json.dumps({"reservation_id": reservation, **kept._asdict()}) + "\n")


def _journal_folder(journal: mmap.mmap, reservation: str, start: int) -> str:
    """The last folder that the events after `start` give the reservation. A damaged line gives none."""
    name = json.dumps(reservation).encode("utf-8")
    folder = ""
    found = journal.find(name, start)
    while found >= 0:
        end = journal.find(b"\n", found)
        end = end if end >= 0 else len(journal)
        with suppress(ValueError):
            event = _object(cast(object, json.loads(journal[journal.rfind(b"\n", 0, found) + 1:end])))
            if _string(event.get("reservation_id")) == reservation:
                folder = _string(event.get(FOLDER_EVENTS.get(_string(event.get("op")), ""))) or folder
        found = journal.find(name, end)
    return folder


def _reservation_folder(root: Path, reservation: str, directory: Path) -> Path | None:
    """Read the folder that holds a reservation from the berth journal. Return None if no event names it.

    The edit hook calls this. The full board of a large repository takes too long there. The phase keeps the
    answer, so the next read takes only the events that berth added. A later event changes the answer.
    """
    result = _git_common_directory(root)
    if result.returncode != 0 or not reservation:
        return None
    kept = answer = _read_kept_folder(directory, reservation)
    try:
        with (Path(result.stdout.strip()) / LEDGER_DIRECTORY / JOURNAL_FILE).open("rb") as source:
            status = os.fstat(source.fileno())
            identity = f"{status.st_dev}:{status.st_ino}"
            start = kept.end if kept.journal == identity and kept.end <= status.st_size else 0
            # cargo-berth compaction puts a new journal file in place without the claims of expired reservations.
            # The folder from an earlier file ends there. A folder from the board has no journal and stays.
            earlier = "" if kept.journal not in ("", identity) else kept.folder
            with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as journal:
                folder = _journal_folder(journal, reservation, start)
                answer = _KeptFolder(str(Path(folder).resolve()) if folder else earlier, identity,
                                     journal.rfind(b"\n") + 1)
    except (OSError, ValueError):
        pass  # An unreadable or empty journal changes no kept answer.
    if answer != kept and (answer.folder or kept.folder):
        _keep_folder(directory, reservation, answer)
    return Path(answer.folder) if answer.folder else None


def _board_folder(root: Path, reservation: str, directory: Path) -> Path | None:
    """Read the folder from the full board for a repair, and keep it for the edit hook."""
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable):
        return None
    holder = next((entry.holder_worktree_root.resolve() for entry in board.reservations()
                   if entry.reservation_id == reservation), None)
    if holder is not None:
        _keep_folder(directory, reservation, _KeptFolder(str(holder)))
    return holder


def _maps_another_folder(root: Path, reservation: str, directory: Path) -> bool:
    return _reservation_folder(root, reservation, directory) not in (None, root.resolve())


def _own_acquisition(answer: CheckAnswer, root: Path, phases: list[OpenPhase], session_id: str,
                    phase: OpenPhase) -> Acquisition | _UnownedAcquisition | None:
    """Identify this phase's acquisition or the reason it cannot record it.

    Accept `left_unmapped` if the phase or bare session maps the reservation and run and no sibling holds it.
    A sibling can hold it through an `Active` state, a pending release, or its Berth session map.
    Use the saved key to check the map when the sibling's checkout is gone.
    """
    from scripts.berth import work_name

    acquisition = answer.acquisition
    if answer.session_mapping != LEFT_UNMAPPED or acquisition is None:
        return acquisition
    for sibling in phases:
        if sibling.directory == phase.directory:
            continue
        state = read_state(sibling.directory)
        pending = _object(state.get(PENDING_FIELD)) if _string(state.get("kind")) == PENDING else {}
        if acquisition.reservation_id in (_recorded(state), _string(pending.get("reservation_id"))):
            return _UnownedAcquisition.SIBLING
        if not sibling.worktree.root.is_dir() and not work_name.read_work_name(sibling.directory):
            continue
        mapped = session_reservation(root, phase_berth_session(run_directory(sibling.directory), session_id, sibling.phase))
        if mapped is not None and mapped[0] == acquisition.reservation_id:
            return _UnownedAcquisition.SIBLING
    expected = (acquisition.reservation_id, acquisition.coordination_run_id)
    run = run_directory(phase.directory)
    if (session_reservation(root, phase_berth_session(run, session_id, phase.phase)) == expected
            or session_reservation(root, phase_berth_session(run, session_id)) == expected):
        return acquisition
    return _UnownedAcquisition.UNMAPPED


def record_own_acquisition(answer: CheckAnswer, root: Path, phases: list[OpenPhase], session_id: str,
                           phase: OpenPhase) -> Acquisition | None:
    """Record the acquisition under the phase lock."""
    with phase_lock(phase.directory):
        acquisition = _record_own_acquisition_locked(answer, root, phases, session_id, phase)
        return acquisition if isinstance(acquisition, Acquisition) else None


def _style_director(session_id: str) -> staff.StaffRow | None:
    """Find the current director of a style unit."""
    row = staff.local_by_current_session(session_id) if session_id else None
    return row if row is not None and base_kind(row.kind) == "unit" and row.unit_type == staff.UnitDetails("style") else None


def log_style_claim_error(root: Path, detail: str) -> None:
    line = f"phase reservation: could not record a style ticket claim: {detail}"
    print(line, file=sys.stderr)
    try:
        common = _git_common_directory(root)
        if common.returncode == 0:
            log = Path(common.stdout.strip()) / LEDGER_DIRECTORY / "style-claim-errors.log"
            with log.open("a", encoding="utf-8") as output:
                _ = output.write(f"{datetime.now(timezone.utc).isoformat()} {line}\n")
    except OSError:
        pass  # Standard error still carries the failure.


def _record_style_phase_claim(root: Path, phase: OpenPhase, acquisition: Acquisition) -> None:
    """Use the ticket ID that the style planner passes as the phase title."""
    run = run_directory(phase.directory)
    try:
        title = next((_string(entry.get("title")) for entry in recorder_state.read_open_phases(run)
                      if entry.get("id") == phase.phase), "")
        if not title.isdecimal():
            return
        owner = _style_director(unit_runs.director(run))
        if owner is None:
            return
        ledger = import_module("scripts.style.style_ledger")
        record = cast(Callable[[Path, staff.StaffId, str, str, Path], None], ledger.record_phase_berth_claim)
        record(root, owner.id, title, acquisition.reservation_id, phase.directory)
    except Exception as error:
        log_style_claim_error(root, f"phase {phase.phase}, reservation {acquisition.reservation_id}: {error}")


def _record_own_acquisition_locked(answer: CheckAnswer, root: Path, phases: list[OpenPhase], session_id: str,
                                   phase: OpenPhase) -> Acquisition | _UnownedAcquisition | None:
    """Take the run lock after the phase lock for `left_unmapped` answers."""
    session_dir = run_directory(phase.directory)
    with ((session_dir / "phase_reservation.lock").open("a")
          if answer.session_mapping == LEFT_UNMAPPED else nullcontext()) as lock:
        if lock is not None:
            worker_lifecycle.acquire_flock(lock)
        acquisition = _own_acquisition(answer, root, phases, session_id, phase)
        if isinstance(acquisition, Acquisition):
            try:
                _ = _record_active_locked(phase.directory, acquisition)
            finally:
                _record_style_phase_claim(root, phase, acquisition)
        return acquisition


def check(root: Path, scopes: list[str], session_id: str) -> CheckAnswer:
    """Run `cargo-berth check <scopes> --json` from the repository root as `session_id`.

    Berth limits the size of one request, so many scopes go in several checks with one answer (List 6215).
    The later checks continue the reservation that the phase holds. The first answer that is not clear is the answer.
    """
    parts = _check_parts(scopes)
    answer = _check_berth(root, parts[0], session_id)
    for part in parts[1:]:
        if answer.status != CLEAR:
            break
        # A `left_unmapped` answer can name the reservation of a sibling phase. No later check continues that one.
        held = (answer.acquisition.reservation_id
                if answer.acquisition is not None and answer.session_mapping != LEFT_UNMAPPED else "")
        following = _check_berth(root, [*(["--reservation", held] if held else []), *part], session_id)
        if following.status != CLEAR and held:
            following = following._replace(
                message=f"{following.message} (reservation {held} stays with the paths of the earlier checks)")
        # The first acquisition says how the session holds the reservation. A later check only adds paths to it.
        if following.status != CLEAR or not held:
            answer = following.with_orders(answer)
        else:
            answer = answer.with_orders(following)
    return answer


def _check_parts(scopes: list[str]) -> list[list[str]]:
    """Divide the scopes into requests that berth accepts. A normal check is one part."""
    parts: list[list[str]] = [[]]
    used = 0
    for scope in scopes:
        # Berth measures the JSON text of its scope records.
        size = len(json.dumps({"kind": "file", "path": scope}, ensure_ascii=False).encode())
        if parts[-1] and used + size > CHECK_REQUEST_BYTES:
            parts.append([])
            used = 0
        parts[-1].append(scope)
        used += size
    return parts


def _file_arguments(scopes: list[str]) -> list[str]:
    return [argument for scope in scopes for argument in ("--path", f"file:{scope}")]


def _check_berth(root: Path, arguments: list[str], session_id: str) -> CheckAnswer:
    """Run the berth check with the requested arguments and session."""
    environment = dict(os.environ)
    if session_id:
        environment[SESSION_ENVIRONMENT] = session_id
    else:
        _ = environment.pop(SESSION_ENVIRONMENT, None)
    try:
        result = subprocess.run(["cargo-berth", "check", *arguments, "--json"], cwd=root, env=environment,
                                capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
                                timeout=CHECK_TIMEOUT_SECONDS)
    except FileNotFoundError:
        return CheckAnswer("not_installed", "the cargo-berth binary is not on PATH", None)
    except subprocess.TimeoutExpired:
        return CheckAnswer("timed_out", f"cargo-berth check did not answer within {CHECK_TIMEOUT_SECONDS} seconds", None)
    return parse_answer(result.stdout)


def _held_acquisition(root: Path, phase: OpenPhase, phase_session: str) -> Acquisition | None:
    held = _held_reservation(root, phase, phase_session)
    return held[0] if held is not None else None


def _held_reservation(root: Path, phase: OpenPhase, phase_session: str) -> tuple[Acquisition, dict[str, object]] | None:
    """The live reservation berth's session map already names for this phase, with the phase baseline.

    A phase that has no reservation on record can still have the mapping of its earlier folder. It does not hold that one here."""
    mapped = session_reservation(root, phase_session)
    if mapped is None:
        return None
    if (read_state(phase.directory).get("kind") not in HOLDS_RESERVATION
            and _maps_another_folder(root, mapped[0], phase.directory)):
        return None
    board = _reservation_board_data(root, mapped[0])
    if _object(board.get("lifecycle")).get("status") != ACTIVE:
        return None
    try:
        baseline = (phase.directory / BASELINE_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return (Acquisition(*mapped, baseline), board) if baseline else None


def _refuse_unavailable_hold(phase: OpenPhase, held: Acquisition | None) -> None:
    """Refuse a bound edit when the phase's recorded reservation is not the one that it holds."""
    if os.environ.get(BOUND_PHASE_ENVIRONMENT) != "1":
        return
    state = read_state(phase.directory)
    kind = state.get("kind")
    if isinstance(kind, str) and kind in HOLDS_RESERVATION:
        fields = _object(state.get(PENDING_FIELD if kind == PENDING else "active_phase_reservation"))
        if (held is None or (held.reservation_id, held.coordination_run_id)
                != (fields.get("reservation_id"), fields.get("coordination_run_id"))):
            raise StateRefused(f"{phase.directory}: the held reservation is unavailable")


def verify_phase_edit(root: Path, session_id: str, phase: OpenPhase) -> None:
    """Raise the refusals of `check_phase_edit` that need no claim."""
    key = _require_work_name(run_directory(phase.directory), session_id, phase.phase)
    if os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1":
        _refuse_unavailable_hold(phase, _held_acquisition(root, phase, key))


def phase_check(root: Path, scopes: list[str], session_id: str, phase: OpenPhase | None, *,
                exact: bool = False) -> CheckAnswer:
    """Check the edited paths under the stored work name."""
    berth_session = _require_work_name(run_directory(phase.directory), session_id, phase.phase) if phase is not None else session_id
    reservation = _held_reservation(root, phase, berth_session) if phase is not None else None
    if phase is not None:
        _refuse_unavailable_hold(phase, reservation[0] if reservation is not None else None)
    if reservation is not None and not exact:
        acquisition, board = reservation
        extent = _object(board.get("race_extent"))
        if board.get("reservation_id") == acquisition.reservation_id and extent.get("status") == "editing":
            entries = extent.get("scopes")
            if isinstance(entries, list):
                files = {_string(fields.get("path")) for entry in cast(list[object], entries)
                         if (fields := _object(entry)).get("kind") == "file"}
                if files.issuperset(scopes):
                    return CheckAnswer(CLEAR, "the phase already holds its reservation", acquisition)
    if exact:
        return _check_berth(root, _file_arguments(scopes), berth_session)
    return check(root, scopes, berth_session)


def check_phase_edit(root: Path, scopes: list[str], session_id: str,
                     phase: OpenPhase, phases: list[OpenPhase], *, exact: bool = False,
                     owner: staff.StaffRow | None = None, may_order: bool = True) -> CheckAnswer:
    """Keep the phase checkout fixed while the hook checks and records the edit.

    Ad hoc work with no active record goes to the check that starts new work."""
    adhoc = phase.phase.startswith(EDIT_WORK_PREFIX)
    with phase_lock(phase.directory):
        if not adhoc or read_state(phase.directory).get("kind") == ACTIVE:
            return _check_phase_edit_locked(root, scopes, session_id, phase, phases, exact=exact,
                                            owner=owner, may_order=may_order)
    return check_adhoc_edit(run_directory(phase.directory), root, scopes, session_id, owner=owner, may_order=may_order)


def _check_phase_edit_locked(root: Path, scopes: list[str], session_id: str,
                             phase: OpenPhase, phases: list[OpenPhase], *, exact: bool,
                             owner: staff.StaffRow | None, may_order: bool) -> CheckAnswer:
    current = phase_worktree(phase.directory).root.resolve()
    if current != root.resolve():
        raise StateRefused(f"Phase {phase.phase} now uses {current}. Retry the edit in that checkout.")
    state = read_state(phase.directory)
    claimed = None
    if state.get("kind") == AWAITING_FIRST_TOUCH:
        key = _require_work_name(run_directory(phase.directory), session_id, phase.phase)
        if os.environ.get(BOUND_PHASE_ENVIRONMENT) != "1" and key != os.environ.get(SESSION_ENVIRONMENT):
            key = _start_work_name(phase, owner=owner, session_id=session_id)
        if _uses_explicit_claim(phase, key, owner) and _held_acquisition(root, phase, key) is None:
            claimed = _claim_work(phase, scopes, session_id, owner=owner, may_order=may_order)
            if claimed.status != CLEAR:
                return claimed
    answer = phase_check(root, scopes, session_id, phase, exact=exact)
    if claimed is not None:
        answer = answer.with_orders(claimed)
    if answer.status == CLEAR:
        try:
            _ = _record_own_acquisition_locked(answer, root, phases, session_id, phase)
            if phase.phase.startswith(EDIT_WORK_PREFIX):
                files = dict.fromkeys([*_read_phase_files(phase.directory), *scopes])
                write_text_atomic(phase.directory / FILES_FILE, "\n".join(files) + "\n")
        except OSError:
            # The checkpoint backstop records the reservation if this write fails.
            pass
    return answer


def read_state(phase_dir: Path) -> dict[str, object]:
    try:
        return _object(cast(object, json.loads((phase_dir / STATE_FILE).read_text(encoding="utf-8"))))
    except (OSError, UnicodeError, ValueError):
        return {}


def recorded_reservation(phase_dir: Path) -> str:
    """The reservation that the phase record names. The text is empty when no record can be read."""
    nested = (_object(value) for value in read_state(phase_dir).values())
    return next((name for fields in nested if (name := _string(fields.get("reservation_id")))), "")


def _state_phase(state: dict[str, object]) -> str:
    """The phase a state of any kind names."""
    nested = (_object(value) for value in state.values())
    return _string(state.get("phase")) or next((_string(fields.get("phase")) for fields in nested
                                                if _string(fields.get("phase"))), "")


class RetainedPhaseReservation(TypedDict):
    directory: str
    checkout: str
    repository: str
    key: str
    reservation: str
    coordination_run: str
    baseline: str
    state: str
    lifecycle: str
    checkpoint: str


class PhaseHandoff(TypedDict):
    run: str
    home: str
    base_key: str
    phases: dict[str, RetainedPhaseReservation]


class PhaseOwnerBinding(TypedDict):
    member: str
    native_session: str
    generation: int
    operation: str
    work: PhaseHandoff


def _binding_path(run: Path, native: staff.StaffId, generation: int) -> Path:
    return run / PHASE_BINDINGS / f"{staff.native_id(native)}.{generation}.json"


def _phase_owner_binding(row: staff.StaffRow, run: Path) -> PhaseOwnerBinding | None:
    if not is_test_kind(row.kind) or not isinstance(row.ownership, staff.RecordedOwnership):
        return None
    if not (run / PHASE_BINDINGS).is_dir():
        return None
    path = _binding_path(run, row.current_session, row.ownership.generation)
    try:
        value = _object(_read_release_state(path, record="Berth owner binding"))
    except FileNotFoundError:
        return None
    work = _object(value.get("work"))
    if (value.get("member"), value.get("native_session"), value.get("generation")) != (
            row.id, row.current_session, row.ownership.generation) or work.get("run") != str(run):
        raise StateRefused(f"{path}: the Berth owner binding does not match the staff owner")
    if not (_string(work.get("home")) and _string(work.get("base_key")) and isinstance(work.get("phases"), dict)):
        raise StateRefused(f"{path}: the Berth owner binding is incomplete")
    return cast(PhaseOwnerBinding, cast(object, value))


def retained_phase_home(row: staff.StaffRow) -> Path | None:
    """Read the home checkout that a test member retained through its profile switch."""
    binding = _phase_owner_binding(row, row.run.path) if isinstance(row.run, staff.OpenRun) else None
    return Path(binding["work"]["home"]) if binding is not None else None


def _open_phase_instances(run: Path) -> dict[str, str]:
    instances: dict[str, str] = {}
    for record in recorder_state.read_open_phases(run):
        name = phase_directory_name(_string(record.get("id")))
        if name:
            if name in instances:
                raise StateRefused(f"{run}: more than one open phase uses {name}")
            instances[name] = _string(record.get("instance_id")) or name
    return instances


def _handoff_phases(run: Path, instances: dict[str, str]) -> list[Path]:
    directories = {path for path in work_directories(run) if (path / STATE_FILE).is_file()}
    directories.update(phase_directory(run, name) for name in instances)
    if (run / STATE_FILE).is_file():
        phase = _state_phase(_object(_read_release_state(run / STATE_FILE)))
        if not phase_directory_name(phase):
            raise StateRefused(f"{run}: the legacy phase record has no phase")
        directories.add(phase_directory(run, phase))
    return sorted(path for path in directories if not (path / RELEASED_FILE).is_file())


def _handoff_lifecycle(root: Path, reservation: str) -> dict[str, object]:
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable) or not board.configured:
        raise StateRefused(f"{root}: the Berth holder is unavailable for reservation {reservation}")
    holder = next((entry.holder_worktree_root for entry in board.reservations()
                   if entry.reservation_id == reservation), None)
    if holder != root:
        raise StateRefused(f"{root}: the Berth holder does not match reservation {reservation}")
    return _lifecycle(root, reservation)


def _read_handoff_phase(directory: Path, home: Path, base_key: str, *, only_phase: bool,
                        required: bool) -> RetainedPhaseReservation | None:
    from scripts.berth import work_name

    state_dir, state = _read_located_phase_state(directory)
    if (state_dir / STATE_FILE).is_file():
        state = _object(_read_release_state(state_dir / STATE_FILE))
        if phase_directory_name(_state_phase(state)) != phase_name(directory):
            raise StateRefused(f"{directory}: the reservation record names a different phase")
    kind = _string(state.get("kind"))
    if kind not in ("", AWAITING_FIRST_TOUCH, NOT_ENROLLED, ACTIVE, PENDING):
        raise StateRefused(f"{directory}: unknown phase reservation state {kind!r}")
    fields = _object(state.get(PENDING_FIELD if kind == PENDING else "active_phase_reservation"))
    root = (phase_worktree_override(directory) or home).resolve()
    if not root.is_dir():
        if required or fields.get(HELD_FOR_TICKET):
            raise _missing_phase_checkout(directory, root, state, home=home)
        if kind in HOLDS_RESERVATION:
            print(f"Phase handoff skipped: {_missing_phase_checkout(directory, root, state, home=home)}", file=sys.stderr)
        return None
    if saved_worktree := _string(fields.get(WORKTREE)):
        if root != Path(saved_worktree).resolve():
            raise StateRefused(f"{directory}: the pending reservation names a different checkout")
    git = _git_common_directory(root)
    repository = git.stdout.strip() if git.returncode == 0 else ""
    key = work_name.read_work_name(directory)
    if not key and kind in HOLDS_RESERVATION:
        key = read_phase_work_name(directory, base_key, root=root)
    identities: dict[str, object] = {}
    if repository:
        mapping = Path(repository) / LEDGER_DIRECTORY / SESSION_MAP_FILE
        try:
            value = _object(_read_release_state(mapping, record="Berth session map")).get("identities")
        except FileNotFoundError:
            pass
        else:
            if not isinstance(value, dict):
                raise StateRefused(f"{mapping}: the Berth session map is invalid")
            identities = cast(dict[str, object], value)
            for identity in (key, base_key):
                if identity in identities and _mapped_reservation(identities, identity) is None:
                    raise StateRefused(f"{mapping}: the Berth reservation for {identity} is invalid")
    mapped = _mapped_reservation(identities, key)
    bare = _mapped_reservation(identities, base_key)
    reservation = _string(fields.get("reservation_id"))
    run = _string(fields.get("coordination_run_id"))
    checkpoint = _string(fields.get("checkpoint_commit"))
    baseline = read_baseline_file(state_dir / BASELINE_FILE) or _string(fields.get("phase_start_head"))
    status = ""
    if kind in HOLDS_RESERVATION:
        _validate_acquisition_fields(state_dir / STATE_FILE, fields)
        if kind == PENDING and not checkpoint:
            raise StateRefused(f"{directory}: the pending reservation has no checkpoint")
        board = _handoff_lifecycle(root, reservation)
        status = _string(board.get("status"))
        tip = _string(board.get("protected_tip"))
        released = (kind == PENDING and status in CHECKPOINT_RECORDED and bool(tip)
                    and _is_ancestor(root, commit_id(root, checkpoint), tip))
        if mapped is None and bare == (reservation, run):
            key, mapped = base_key, bare
        if ((mapped != (reservation, run) and not (released and mapped is None))
                or not (status == ACTIVE or released)):
            raise StateRefused(f"{directory}: the Berth mapping or lifecycle does not match reservation {reservation}")
    elif mapped is not None or (not kind and only_phase and bare is not None):
        if mapped is None and bare is not None:
            key, mapped = base_key, bare
        assert mapped is not None
        reservation, run = mapped
        status = _string(_handoff_lifecycle(root, reservation).get("status"))
        if status != ACTIVE:
            raise StateRefused(f"{directory}: the mapped reservation {reservation} is not active")
    if reservation:
        if not repository or not baseline:
            raise StateRefused(f"{directory}: the held reservation has no repository or baseline")
        baseline = commit_id(root, baseline)
    return RetainedPhaseReservation(directory=phase_name(directory), checkout=str(root), repository=repository, key=key,
        reservation=reservation, coordination_run=run, baseline=baseline, state=kind, lifecycle=status,
        checkpoint=checkpoint)


def _phase_handoff(row: staff.StaffRow, run: Path, home: Path, base_key: str,
                   phases: dict[str, RetainedPhaseReservation]) -> PhaseHandoff:
    if not run.is_dir():
        raise StateRefused(f"{run}: the open run directory is missing")
    instances = _open_phase_instances(run)
    prior_instances = {phase["directory"]: instance for instance, phase in phases.items()}
    directories = _handoff_phases(run, instances)
    saved: dict[str, RetainedPhaseReservation] = {}
    has_recorder = (run / recorder_state.STATE_FILENAME).is_file()
    for path in directories:
        name = phase_name(path)
        instance = instances.get(name, prior_instances.get(name, name))
        required = (not has_recorder or name in instances or instance in phases
                    or name.startswith(EDIT_WORK_PREFIX))
        retained = _read_handoff_phase(path, home, base_key, only_phase=len(directories) == 1, required=required)
        if retained is None:
            continue
        if instance in saved:
            raise StateRefused(f"{run}: more than one phase uses instance {instance}")
        saved[instance] = retained
    claims = [(phase["repository"], phase["reservation"]) for phase in saved.values() if phase["reservation"]]
    if len(claims) != len(set(claims)):
        raise StateRefused(f"{row.name}: more than one phase names the same Berth reservation")
    return PhaseHandoff(run=str(run), home=str(home), base_key=base_key, phases=saved)


def capture_phase_handoff(row: staff.StaffRow) -> PhaseHandoff | None:
    """Save the original Berth keys and verify the open and held phase records."""
    if not is_test_kind(row.kind) or base_kind(row.kind) not in ("unit", "showrunner") or not isinstance(row.run, staff.OpenRun):
        return None
    run = row.run.path
    if not run.is_dir():
        raise StateRefused(f"{run}: the open run directory is missing")
    if binding := _phase_owner_binding(row, run):
        work = binding["work"]
        return _phase_handoff(row, run, Path(work["home"]), work["base_key"], work["phases"])
    if base_kind(row.kind) != "unit":
        return None
    if not isinstance(row.worktree, staff.PresentWorktree):
        if not _handoff_phases(run, _open_phase_instances(run)):
            return None
        raise StateRefused(f"{row.name}: the open phases have no home checkout")
    return _phase_handoff(row, run, row.worktree.path.resolve(), row.current_session, {})


def verify_phase_handoff(source: staff.StaffRow, handoff: PhaseHandoff) -> None:
    """Verify all reservation pairs before the switch may advance."""
    run = Path(handoff["run"])
    if (not isinstance(source.run, staff.OpenRun) or source.run.path != run
            or handoff != _phase_handoff(source, run, Path(handoff["home"]), handoff["base_key"], handoff["phases"])):
        raise StateRefused(f"{source.name}: the saved phase reservations changed during the switch")


def bind_phase_handoff(fenced: staff.StaffRow, destination: staff.StaffId, operation: str, handoff: PhaseHandoff) -> None:
    """Bind all verified phases to the next native generation before staff publication."""
    if not (is_test_kind(fenced.kind) and isinstance(fenced.ownership, staff.RecordedOwnership)
            and fenced.ownership.fenced):
        raise StateRefused(f"{fenced.name}: the Berth source is not fenced")
    verify_phase_handoff(fenced, handoff)
    generation = fenced.ownership.generation + 1
    path = _binding_path(Path(handoff["run"]), destination, generation)
    binding = PhaseOwnerBinding(member=fenced.id, native_session=destination, generation=generation,
                                operation=operation, work=handoff)
    require_installed_code(path)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not create_text_atomic(path, json.dumps(binding, sort_keys=True)) and _read_release_state(path) != binding:
        raise StateRefused(f"{destination}: the Berth owner binding belongs to another switch")


def berth_handoff_environment(handoff: PhaseHandoff) -> dict[str, str]:
    """Pass the Berth key and run without setting a native agent identity."""
    return {SESSION_ENVIRONMENT: handoff["base_key"], BOUND_PHASE_ENVIRONMENT: "1", "UNIT_RUN_DIR": handoff["run"]}


def retained_phase_environment(row: staff.StaffRow) -> dict[str, str]:
    """Keep the bound Berth run when the current native session resumes."""
    binding = _phase_owner_binding(row, row.run.path) if isinstance(row.run, staff.OpenRun) else None
    return berth_handoff_environment(binding["work"]) if binding is not None else {}


def retained_phase_checkout(row: staff.StaffRow, phase: str) -> Path | None:
    """Read the checkout for a phase that survived the owner's switch."""
    binding = _phase_owner_binding(row, row.run.path) if isinstance(row.run, staff.OpenRun) else None
    if binding is not None and (saved := _bound_phase(binding["work"], phase)):
        return Path(saved["checkout"])
    return None


@dataclass(frozen=True)
class CheckpointWork:
    run: Path
    phase: str
    instance: str = ""


def checkpoint_has_berth_record(owner: staff.StaffRow, work: CheckpointWork) -> bool:
    """Distinguish Berth work records from recorder events alone."""
    from scripts.berth import work_name

    directory = phase_directory(work.run, work.phase)
    if _phase_owner_binding(owner, work.run) is not None:
        return True
    for name in (work_name.WORK_NAME_FILE, INSTANCE_NAMES_DIR, STATE_FILE, BOARD_RESULT_FILE, RELEASED_FILE):
        try:
            _ = (directory / name).stat()
        except FileNotFoundError:
            continue
        return True
    try:
        legacy = _object(_read_release_state(work.run / STATE_FILE))
    except FileNotFoundError:
        return False
    return phase_directory_name(_state_phase(legacy)) == phase_name(directory)


def _instance_name_directory(directory: Path, instance: str) -> Path:
    return directory / INSTANCE_NAMES_DIR / sha256(instance.encode("utf-8")).hexdigest()


def _save_instance_name(directory: Path, instance: str, key: str) -> None:
    from scripts.berth import work_name

    require_installed_code(directory)
    target = _instance_name_directory(directory, instance)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (not create_text_atomic(target / work_name.WORK_NAME_FILE, key + "\n")
            and work_name.read_work_name(target) != key):
        raise StateRefused(f"{target}: the phase instance already has a different Berth key")


def _last_phase_instance(directory: Path) -> str:
    try:
        state = recorder_state.read_state(run_directory(directory) / recorder_state.STATE_FILENAME)
    except FileNotFoundError:
        return ""
    previous = _object(state.get("phase"))
    return (_string(previous.get("instance_id"))
            if phase_directory_name(_string(previous.get("id"))) == phase_name(directory) else "")


def phase_session_for_owner(row: staff.StaffRow, run: Path, phase: str, *, instance: str = "") -> str:
    """Read the assigned work name after validation of a saved owner binding."""
    binding = _phase_owner_binding(row, run)
    return _checked_work_name(run, phase, binding["work"] if binding is not None else None,
                              fallback=row.current_session, instance=instance)


def retained_checkpoint_key(row: staff.StaffRow, phase: str) -> str:
    """Keep a verified bound key for checkpoints that predate history."""
    if isinstance(row.run, staff.OpenRun) and (binding := _phase_owner_binding(row, row.run.path)) is not None:
        return _checked_work_name(row.run.path, phase, binding["work"])
    return ""


def _checked_work_name(run: Path, phase: str, work: PhaseHandoff | None, *,
                       fallback: str = "", instance: str = "") -> str:
    from scripts.berth import work_name

    directory = phase_directory(run, phase)
    current = _open_phase_instances(run).get(phase_name(directory)) if work is not None or instance else None
    instance_key = instance or current
    if work is None:
        saved = None
    elif instance_key:
        saved = work["phases"].get(instance_key)
    else:
        saved = _bound_phase(work, phase)
    if saved is not None and saved["directory"] != phase_name(directory):
        raise StateRefused(f"{directory}: the bound phase instance names a different phase")
    archived = work_name.read_work_name(_instance_name_directory(directory, instance_key)) if instance_key else ""
    if instance and instance != current and archived:
        key = archived
    else:
        if instance and instance != (current or _last_phase_instance(directory)) and (saved is None or not saved["key"]):
            raise StateRefused(f"{directory}: no saved Berth name for phase instance {instance}")
        key = work_name.read_work_name(directory)
        if not key:
            if work is None:
                key = read_phase_work_name(directory, fallback)
            elif saved is not None and saved["key"]:
                key = read_phase_work_name(directory, work["base_key"], root=Path(saved["checkout"]),
                                           preferred=saved["key"])
    if ((archived and key != archived)
            or (saved is not None and key != (saved["key"] or archived))):
        raise StateRefused(f"{directory}: the stored cargo-berth work name does not match the verified bound key")
    return key


def _bound_phase(work: PhaseHandoff, phase: str) -> RetainedPhaseReservation | None:
    name = phase_directory_name(phase)
    if instance := _open_phase_instances(Path(work["run"])).get(name):
        return work["phases"].get(instance)
    return next((saved for saved in work["phases"].values() if saved["directory"] == name), None)


def phase_berth_session(run: Path, session_id: str, phase: str = "") -> str:
    """Read the work name and validate a bound caller."""
    from scripts.berth import work_name

    try:
        work_name.require_native_session(session_id)
    except ValueError as error:
        raise StateRefused(str(error)) from error
    if os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1":
        snapshot = staff.local_snapshot()
        owner = snapshot.by_current_session(session_id)
        if owner is not None and owner.kind == "test_worker":
            owner = snapshot.parent_of(owner)
        if (owner is not None and is_test_kind(owner.kind) and isinstance(owner.ownership, staff.RecordedOwnership)
                and not owner.ownership.fenced and isinstance(owner.run, staff.OpenRun) and owner.run.path == run
                and (binding := _phase_owner_binding(owner, run)) is not None):
            return _checked_work_name(run, phase, binding["work"]) if phase else binding["work"]["base_key"]
        raise StateRefused(f"{run}: the Berth owner is not available")
    return read_phase_work_name(phase_directory(run, phase), session_id) if phase else session_id


def _require_work_name(run: Path, session_id: str, phase: str) -> str:
    from scripts.berth import work_name

    if key := phase_berth_session(run, session_id, phase):
        return key
    directory = phase_directory(run, phase)
    return read_phase_work_name(directory, session_id, preferred=work_name.legacy_work_name(session_id, phase_name(directory)))


def read_phase_work_name(directory: Path, base: str, *, root: Path | None = None, preferred: str = "") -> str:
    """Read the saved name or recover the key of legacy work."""
    from scripts.berth import work_name

    if name := work_name.read_work_name(directory):
        return name
    legacy = preferred or work_name.legacy_work_name(base, phase_name(directory))
    _, state = _read_located_phase_state(directory)
    kind = _string(state.get("kind"))
    if kind not in HOLDS_RESERVATION:
        return legacy if kind in BOARD_STATES.values() or preferred else ""
    fields = _object(state.get(PENDING_FIELD))
    if root is None:
        checkout = _string(fields.get(WORKTREE))
        root = Path(checkout) if checkout else phase_worktree(directory).root
    if not root.is_dir():
        raise _missing_phase_checkout(directory, root, state)
    return _legacy_mapped_name(root, state, legacy, base=base)


def _unmapped_message(acquisition: Acquisition) -> str:
    return f"phase reservation: the reservation is not mapped to a session: {acquisition.reservation_id}"


def _adopt_session_level_files(session_dir: Path) -> None:
    """Move a session's pre-phase-directory files into the directory of the phase they name.

    A unit mid-phase when per-phase directories arrived kept one state file and one pair of
    baselines at the top of its session directory; they move once, before anything reads them.
    """
    phase = _state_phase(read_state(session_dir))
    if not phase_directory_name(phase):
        return
    target = phase_directory(session_dir, phase)
    if (target / STATE_FILE).exists():
        return
    require_installed_code(session_dir)
    target.mkdir(parents=True, exist_ok=True)
    for name in (BASELINE_FILE, BASELINE_STATUS_FILE, STATE_FILE):
        if (session_dir / name).exists():
            os.replace(session_dir / name, target / name)


class _LocatedPhaseState(NamedTuple):
    directory: Path
    state: dict[str, object]


def _read_located_phase_state(directory: Path) -> _LocatedPhaseState:
    state = read_state(directory)
    if state or (directory / STATE_FILE).exists():
        return _LocatedPhaseState(directory, state)
    session_dir = run_directory(directory)
    legacy = read_state(session_dir)
    if phase_directory_name(_state_phase(legacy)) == phase_name(directory):
        return _LocatedPhaseState(session_dir, legacy)
    return _LocatedPhaseState(directory, state)


class _PhaseRunHome(NamedTuple):
    unit: str
    root: Path


def _phase_run_home(directory: Path) -> _PhaseRunHome:
    record = staff.snapshot()
    row = _run_unit(run_directory(directory), record)
    if (retained := retained_phase_home(row)) is not None:
        return _PhaseRunHome(row.name, retained)
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise StateRefused(f"run owner {row.current_session!r}: unit staff row has no home folder")
    return _PhaseRunHome(row.name, row.worktree.path)


def _run_unit(run: Path, record: staff.StaffSnapshot) -> staff.StaffRow:
    owner = unit_runs.director(run, record=record)
    if not owner and os.environ.get(BOUND_PHASE_ENVIRONMENT) != "1":
        raise StateRefused(f"{run}: run owner is unavailable")
    row = record.by_member_reference(owner) if owner else next(
        (member for member in record.rows if isinstance(member.run, staff.OpenRun) and member.run.path == run), None)
    if row is None or (base_kind(row.kind) != "unit" and retained_phase_home(row) is None):
        raise StateRefused(f"run owner {owner!r}: unit staff row is unavailable")
    return row


def home_worktree(directory: Path) -> Path:
    """Read the unit folder from its staff row."""
    return _phase_run_home(directory).root


def phase_worktree_override(directory: Path) -> Path | None:
    """Read the saved checkout path if the phase has an override."""
    path = directory / WORKTREE_FILE
    try:
        checkout = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    except FileNotFoundError:
        return None
    if not checkout:
        return None
    from scripts.worktree.worktree_records import resolve_saved_path

    return resolve_saved_path(Path(checkout))


def phase_worktree(directory: Path) -> KnownPhaseWorktree:
    """Read the explicit checkout override or the unit folder from staff."""
    return KnownPhaseWorktree(phase_worktree_override(directory) or home_worktree(directory))


def claimed_launch_directory(directory: Path, requested: Path) -> Path:
    """Select a start directory in the claimed checkout."""
    if not _has_recorded_checkout(directory):
        return requested
    root = phase_worktree(directory).root.resolve()
    return requested if requested.resolve().is_relative_to(root) else root


class _ModelWorktreePath(NamedTuple):
    repo: str
    unit: str
    short_name: str
    path: Path


def _model_worktree_path(root: Path) -> _ModelWorktreePath | ValueError:
    """Return the model path and its names, or the error that explains the mismatch."""
    try:
        worktree_root = copy_record.worktree_root()
        parts = root.relative_to(worktree_root).parts if root.is_relative_to(worktree_root) else ()
        if len(parts) != 3:
            return ValueError(f"the checkout is not at {worktree_root / '<repo>/<unit>/<short name>'}")
        repo, unit, short_name = parts
        model_path = build_folders.worktree_path(repo, unit, short_name).absolute()
        if root != model_path.resolve():
            return ValueError("the checkout is outside the worktree model")
    except ValueError as error:
        return error
    return _ModelWorktreePath(repo, unit, short_name, model_path)


def _require_model_worktree(
    root: Path, owner_unit: str, *,
    fix: str = "Restore the recorded branch, or run worktrees.py make <repo word> <unit> <new short name>.",
) -> None:
    try:
        model = _model_worktree_path(root)
        if isinstance(model, ValueError):
            raise model
        repo, unit, short_name, model_path = model
        if unit != owner_unit and not worktree_records.has_unit_word(owner_unit, unit):
            raise ValueError(f"the checkout is for unit {unit!r}, and the run belongs to {owner_unit!r}")
        record = worktree_records.checkout_record(model_path)
        if (record is None or record.stage is not worktree_records.MakeStage.DONE
                or not isinstance(record.layout, worktree_records.RecordedWorktreeOutput)
                or (record.layout.unit, record.layout.short_name) != (unit, short_name)):
            raise ValueError("no completed worktree record matches the checkout")
        main = build_folders.verified_main_checkouts().get(repo)
        if main is None:
            raise ValueError(f"repo name is not approved: {repo}")
        if Path(record.repo).resolve() != main or not worktree_records.registered_checkout(root, main, record.branch):
            raise ValueError(
                f"the checkout does not belong to the main checkout for {repo!r} on its recorded branch {record.branch!r}")
    except (OSError, ValueError, worktree_records.Refused) as error:
        raise StateRefused(f"{root}: {error}. {fix}") from error


def read_baseline_file(path: Path) -> str | None:
    """Read the phase baseline. Return None if the file is absent."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None


def _validate_retained_baseline(directory: Path, root: Path) -> bool:
    """Return True if the retained baseline exists and names a commit in the checkout."""
    baseline = directory / BASELINE_FILE
    legacy_baseline = run_directory(directory) / BASELINE_FILE
    if legacy_baseline.is_file() and _read_located_phase_state(directory).directory == legacy_baseline.parent:
        baseline = legacy_baseline
    recorded = read_baseline_file(baseline)
    if recorded is None:
        return False
    try:
        _ = commit_id(root, recorded)
    except StateRefused as refused:
        raise StateRefused(f"phase baseline {baseline} is not a commit in {root}: {refused}") from refused
    return True


def _write_fresh_baselines(directory: Path, root: Path) -> None:
    """Record the first commit and status after the caller publishes the checkout."""
    head = commit_id(root, "HEAD")
    status = subprocess.run(["git", "-C", str(root), "status", "--short"], capture_output=True,
                            text=True, check=False, stdin=subprocess.DEVNULL)
    if status.returncode != 0:
        raise StateRefused(f"git status --short failed in {root}: {status.stderr.strip()}")
    # Publish the commit last. The next claim retries both writes if the first claim stops early.
    write_text_atomic(directory / BASELINE_STATUS_FILE, status.stdout)
    write_text_atomic(directory / BASELINE_FILE, head + "\n")


def _has_recorded_checkout(directory: Path) -> bool:
    if (directory / WORKTREE_FILE).is_file() or (directory / BASELINE_FILE).is_file():
        return True
    session_dir = run_directory(directory)
    return (session_dir / BASELINE_FILE).is_file() and _read_located_phase_state(directory).directory == session_dir


def _require_checkout_move(directory: Path) -> None:
    """Check the reservation state while the caller holds the phase lock."""
    location, state = _read_located_phase_state(directory)
    state_file = location / STATE_FILE
    if not state and not state_file.exists():
        return
    kind = _string(state.get("kind")) or "unreadable"
    if kind == AWAITING_FIRST_TOUCH:
        return
    if kind in HOLDS_RESERVATION:
        action = "Release the phase reservation, then claim again."
    elif kind in BOARD_STATES.values():
        command = shlex.join(["python3", str(Path(__file__).resolve()), "clear",
                              "--session-dir", str(run_directory(directory)), "--phase", phase_name(directory)])
        action = f"Run {command}, then claim again."
    else:
        action = "Check the phase reservation state, then claim again."
    raise StateRefused(f"{state_file}: phase {phase_name(directory)} has reservation state {kind!r}. {action}")


class _NoRecordedCheckout(NamedTuple):
    """The phase has no checkout or baseline record."""


class _RecordedCheckout(NamedTuple):
    root: Path
    usable: bool


def _recorded_checkout(directory: Path, home_root: Path) -> _NoRecordedCheckout | _RecordedCheckout:
    if not _has_recorded_checkout(directory):
        return _NoRecordedCheckout()
    override = phase_worktree_override(directory)
    root = override.resolve() if override is not None else home_root
    git_root = repository_root(root)
    available = git_root is not None and git_root.resolve() == root
    if not available and root.is_relative_to(copy_record.worktree_root()) and root.is_dir() and any(root.iterdir()):
        raise StateRefused(f"{root}: Git cannot read this path inside the worktree model")
    return _RecordedCheckout(root, available and isinstance(_model_worktree_path(root), _ModelWorktreePath))


def _record_claim_checkout(
    directory: Path, requested: Path | None, home: _PhaseRunHome, *, repo_argument: str | None,
    launch: bool,
) -> Path | None:
    """Select and record the checkout while the caller holds the phase lock."""
    recorded = _recorded_checkout(directory, home.root)
    root = requested
    if isinstance(recorded, _RecordedCheckout):
        if repo_argument is None and recorded.usable:
            root = recorded.root
        elif root is None or launch:
            if repo_argument is not None:
                raise StateRefused(f"{repo_argument}: --repo does not name a Git checkout; recorded checkout is {recorded.root}")
            raise StateRefused(f"{recorded.root}: no usable checkout for this phase. Pass --repo with a valid checkout.")
    if root is None:
        return None

    is_home = root == home.root
    if not is_home:
        _require_model_worktree(root, home.unit)
    if isinstance(recorded, _RecordedCheckout) and root != recorded.root:
        _require_checkout_move(directory)
    has_retained_baseline = _validate_retained_baseline(directory, root)
    if is_home:
        (directory / WORKTREE_FILE).unlink(missing_ok=True)
    else:
        write_text_atomic(directory / WORKTREE_FILE, str(root) + "\n")
    if not has_retained_baseline:
        _write_fresh_baselines(directory, root)
    return root


def open_phases(session_dir: Path) -> list[OpenPhase]:
    """Recorder-open phases still awaiting a checkpoint release, including lost records.

    Each phase is named by its directory, as before the recorder listed them: `ad hoc` is `adhoc`.
    An unreadable recorder state raises ValueError."""
    _adopt_session_level_files(session_dir)
    if not (session_dir / recorder_state.STATE_FILENAME).is_file():
        return held_phases(session_dir)
    names = {phase_directory_name(phase) for phase in recorder_state.read_open_phase_ids(session_dir)}
    names.update(name for path in work_directories(session_dir)
                 if (name := phase_name(path)).startswith(EDIT_WORK_PREFIX) and (path / STATE_FILE).is_file())
    directories = {name: phase_directory(session_dir, name) for name in sorted(names - {""})}
    return [OpenPhase(name, path, phase_worktree(path))
            for name, path in directories.items() if not (path / RELEASED_FILE).is_file()]


def held_phases(session_dir: Path) -> list[OpenPhase]:
    """Every phase whose directory still holds a state file, in phase-name order: a run with no recorder list."""
    return [OpenPhase(phase_name(path), path, phase_worktree(path))
            for path in work_directories(session_dir) if (path / STATE_FILE).is_file()]


def enrolled_phases(phases: list[OpenPhase], root: Path, session_id: str) -> list[OpenPhase]:
    """The open phases that hold a state file or a berth mapping of their own.

    A phase with neither was never enrolled. A phase with a mapping but no state file
    is a lost record, which `repair` restores. A mapping to a reservation of another folder
    is no lost record of this folder. A phase that waits for its first edit with such a mapping
    takes no edit here, because berth refuses its work name in this folder (List 6018)."""
    from scripts.berth import work_name

    enrolled: list[OpenPhase] = []
    for phase in phases:
        recorded = (phase.directory / STATE_FILE).is_file()
        # attribute leaves out a phase of another folder, so read the journal only for this folder.
        here = phase.worktree.root.resolve() == root.resolve()
        if recorded and not (here and read_state(phase.directory).get("kind") == AWAITING_FIRST_TOUCH):
            enrolled.append(phase)
            continue
        key = phase_berth_session(run_directory(phase.directory), session_id, phase.phase)
        # Detect a lost legacy record before migration. Only a stored name can authorize an edit.
        if not key:
            key = work_name.legacy_work_name(session_id, phase_name(phase.directory))
        mapped = session_reservation(root, key)
        if mapped is None:
            if recorded:
                enrolled.append(phase)
        elif not (here and _maps_another_folder(root, mapped[0], phase.directory)):
            enrolled.append(phase)
    return enrolled


def _phase_files(phase: OpenPhase | PhaseMissingRecord) -> list[str]:
    try:
        return _read_phase_files(phase.directory)
    except (OSError, UnicodeError):
        return []


def _read_phase_files(directory: Path) -> list[str]:
    try:
        lines = (directory / FILES_FILE).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [line.strip().removeprefix("./") for line in lines if line.strip()]


def _covers(entry: str, scope: str) -> bool:
    return scope.startswith(entry) if entry.endswith("/") else scope == entry


@overload
def attribute(phases: list[OpenPhase], scopes: list[str],
              root: AllPhaseWorktrees = ALL_PHASE_WORKTREES) -> Attribution: ...


@overload
def attribute(phases: list[OpenPhase], scopes: list[str], root: Path) -> Attribution | NoOpenPhaseHere: ...


def attribute(phases: list[OpenPhase], scopes: list[str],
              root: Path | AllPhaseWorktrees = ALL_PHASE_WORKTREES) -> Attribution | NoOpenPhaseHere:
    """Group scopes in the edit root; callers without one keep the original attribution."""
    if isinstance(root, Path):
        phases = [phase for phase in phases if phase.worktree.root.resolve() == root.resolve()]
        if not phases:
            return NoOpenPhaseHere()
        # Ad hoc work cannot take paths from a recorder phase in the same checkout.
        phases = [phase for phase in phases if not phase.phase.startswith(EDIT_WORK_PREFIX)] or phases
    if len(phases) == 1:
        return Attribution({phases[0]: list(scopes)}, [])
    by_phase: dict[OpenPhase, list[str]] = {}
    refused: list[str] = []
    files = {phase: _phase_files(phase) for phase in phases}
    for scope in scopes:
        owners = [phase for phase in phases if any(_covers(entry, scope) for entry in files[phase])]
        if len(owners) == 1:
            by_phase.setdefault(owners[0], []).append(scope)
        else:
            refused.append(scope)
    return Attribution(by_phase, refused)


def refusal_reason(phases: list[OpenPhase], refused: list[str]) -> str:
    names = ", ".join(phase.phase for phase in phases)
    return (f"{', '.join(refused)} is in no single open phase's files list (open phases: {names}); "
            + f"add each path to exactly one {PHASES_DIR}/<phase>/{FILES_FILE}.")


def _recorded(state: dict[str, object]) -> str:
    """The reservation an `Active` record names; empty for every other state."""
    held = _object(state.get("active_phase_reservation"))
    return _string(held.get("reservation_id")) if _string(state.get("kind")) == ACTIVE else ""


def _code_root() -> Path:
    """The checkout of this code. A script pin gives the checkout that it is a copy of."""
    root = Path(__file__).resolve().parents[2]
    pin = from_code_root(root)
    return pin.repository.resolve() if isinstance(pin, VerifyScriptPin) else root


def _live_run_refusal(path: Path) -> str:
    """Tell why this code must not write to the path, or give an empty text.

    Only the installed code writes to a live run folder and its phase folders.
    Code from another worktree can hold a fault (List 6018).
    """
    root = _code_root()
    installed = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude"
    if root == installed.resolve():
        return ""
    run = live_phase_run(path)
    # The closed copy puts a layer on the run and its phase folders, and the layer ends with the program.
    if run is None or session_folder.copy_layer(run).is_mount():
        return ""
    from scripts.list_copy.box import REAL_CODE

    if root == REAL_CODE:
        return ""
    python = str(installed / "scripts/lib/py")
    script = Path(sys.argv[0]).resolve()
    command = (f"Run `{shlex.join([python, str(installed / script.relative_to(root)), *sys.argv[1:]])}`."
               if script.is_file() and script.is_relative_to(root) else f"Run the program from {installed}.")
    probe = shlex.join([python, str(installed / "scripts/direct/closed_copy.py"), "--session-dir", str(run)])
    return (f"{run} is a live run folder, and the code in {root} must not write there. {command}"
            + f" To test this code, use `{probe} --repo <repository> -- <program>`.")


def require_installed_code(path: Path) -> None:
    """Refuse a write to a live run folder or its phase folders by code that is not installed."""
    if refusal := _live_run_refusal(path):
        raise StateRefused(refusal)


@contextmanager
def phase_lock(phase_dir: Path) -> Generator[None]:
    """Hold the phase's one lock across a read of its state or baseline and the write that follows."""
    with _open_phase_lock(phase_dir):
        yield


def _open_phase_lock(phase_dir: Path) -> TextIO:
    """Lock the phase folder. The release of an edit claim can remove the folder during the wait, so lock its new one."""
    require_installed_code(phase_dir)
    path = phase_dir / (BASELINE_FILE + ".lock")
    while True:
        phase_dir.mkdir(parents=True, exist_ok=True)
        with suppress(FileNotFoundError):
            lock = path.open("a")
            try:
                worker_lifecycle.acquire_flock(lock)
                if os.path.samestat(os.fstat(lock.fileno()), path.stat()):
                    return lock
            except BaseException:
                lock.close()
                raise
            lock.close()


def _remove_released_edit(directory: Path) -> None:
    """Remove the folder of a released edit claim under its lock. One rename takes it away from the next claim."""
    temporary = run_directory(directory) / session_folder.TEMP
    temporary.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=temporary, ignore_cleanup_errors=True) as released:
        _ = directory.rename(Path(released) / directory.name)


def _write_state(phase_dir: Path, state: dict[str, object]) -> None:
    """Replace the phase's state file atomically."""
    require_installed_code(phase_dir)
    phase_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(phase_dir / STATE_FILE, json.dumps(state, separators=(",", ":")) + "\n")


class StateRefused(ValueError):
    """A state change the phase's current state does not allow."""


class _AmbiguousLegacyMapping(StateRefused):
    """Several ledger keys identify the same reservation."""


class RepairTargetMappedWithoutConfirmation(RuntimeError):
    """The target mapping is visible. Berth did not confirm it."""


def enroll(phase_dir: Path, phase: str, board: str) -> str:
    """Write the phase's first state from the `/sync board` answer, and keep the answer.

    The kept answer lets `restore` enroll the phase again when a finished phase reopens. A
    reservation the phase holds, `Active` or pending release, is never replaced."""
    kind = BOARD_STATES.get(board)
    if kind is None:
        raise StateRefused(f"unknown /sync board answer {board!r}; expected one of {', '.join(BOARD_STATES)}")
    with phase_lock(phase_dir):
        current = _string(read_state(phase_dir).get("kind"))
        if current in HOLDS_RESERVATION:
            raise StateRefused(f"phase {phase} holds a reservation ({current}); enroll does not replace it")
        write_text_atomic(phase_dir / BOARD_RESULT_FILE, board + "\n")
        (phase_dir / RELEASED_FILE).unlink(missing_ok=True)
        _write_state(phase_dir, {"kind": kind, "phase": phase})
        return kind


def restore(phase_dir: Path, phase: str) -> str:
    """Enroll a reopened phase again from its kept `/sync board` answer; the state written, or ''."""
    try:
        board = (phase_dir / BOARD_RESULT_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if (phase_dir / STATE_FILE).exists() or board not in BOARD_STATES:
        return ""
    return enroll(phase_dir, phase, board)


def reset_for_start(phase_dir: Path, phase: str) -> None:
    """Remove the previous phase instance's placement and baselines before a new start."""
    from scripts.berth import work_name

    if not phase_dir.is_dir():
        return
    with phase_lock(phase_dir):
        _, state = _read_located_phase_state(phase_dir)
        kind = _string(state.get("kind"))
        if kind in HOLDS_RESERVATION:
            try:
                root = phase_worktree(phase_dir).root
            except (StateRefused, OSError) as error:
                raise StateRefused(f"Phase {phase} cannot read its checkout. {error}") from error
            if not root.is_dir():
                raise _missing_phase_checkout(phase_dir, root, state)
            if kind == ACTIVE and (reservation := _recorded(state)):
                recovery = _released_active_recovery(phase_dir, root, reservation)
                if recovery:
                    raise StateRefused(recovery)
            if kind == PENDING:
                pending = _object(state.get(PENDING_FIELD))
                if not pending.get(HELD_FOR_TICKET) and (checkpoint := _string(pending.get("checkpoint_commit"))):
                    command = _phase_state_command(phase_dir, root, "clear", "--released", checkpoint)
                    raise StateRefused(f"Phase {phase} holds a pending checkpoint. "
                                       + f"After Berth confirms release at {checkpoint}, run `{command}`.")
            raise StateRefused(f"phase {phase} holds a reservation ({kind}); confirm its release before restarting")
        if (key := work_name.read_work_name(phase_dir)) and (instance := _last_phase_instance(phase_dir)):
            _save_instance_name(phase_dir, instance, key)
        for name in (BASELINE_FILE, BASELINE_STATUS_FILE, WORKTREE_FILE, work_name.WORK_NAME_FILE):
            (phase_dir / name).unlink(missing_ok=True)


def commit_id(repo: Path, name: str) -> str:
    """The full object id of the commit that `name` names in `repo`.

    berth's `protected_tip` and `git rev-parse HEAD` give full ids, so a checkpoint is recorded and
    compared in that form whatever name the caller gave."""
    result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "--end-of-options",
                             f"{name}^{{commit}}"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise StateRefused(f"{name!r} names no single commit in {repo}")
    return result.stdout.strip()


def committed(phase_dir: Path, commit: str, ticket: str = "", repo: Path | None = None) -> None:
    """Record the checkpoint commit as a full object id.

    A pending checkpoint without a ticket can advance while berth still holds the reservation.
    Another commit replaces it only when berth protects the reservation at exactly that commit.
    A style ticket holds its reservation until `release-held` runs at the ticket's merge."""
    worktree = repository_root(repo) if ticket and repo is not None else None
    if ticket and worktree is None:
        raise StateRefused(f"ticket {ticket} needs the worktree its merge releases from")
    with phase_lock(phase_dir):
        location, state = _read_located_phase_state(phase_dir)
        kind = _string(state.get("kind"))
        if kind == ACTIVE:
            _write_pending_checkpoint(location, state, commit, ticket, worktree)
            return
        if kind == PENDING and not ticket:
            pending = _object(state.get(PENDING_FIELD))
            previous = _string(pending.get("checkpoint_commit"))
            reservation = _string(pending.get("reservation_id"))
            repo = repo if repo is not None else WORKING_DIRECTORY
            if HELD_FOR_TICKET not in pending and previous and reservation:
                try:
                    checkpoint = commit_id(repo, previous)
                except StateRefused:
                    checkpoint = ""
                if checkpoint != commit:
                    found = _lifecycle(repo, reservation)
                    advances = bool(checkpoint) and _is_ancestor(repo, checkpoint, commit)
                    if (advances and found.get("status") == ACTIVE) or _protects(found, commit):
                        _write_state(location, {**state, PENDING_FIELD: {**pending, "checkpoint_commit": commit}})
                        return
                    if checkpoint and _is_ancestor(repo, commit, checkpoint):
                        raise StateRefused(f"the record already names the later checkpoint {checkpoint}, "
                                           + f"which contains {commit}. No step is needed.")
                    if found.get("status") in (ACTIVE, "outstanding"):
                        release = _phase_state_command(phase_dir, repo, "release", "--reservation", reservation)
                        again = _phase_state_command(phase_dir, repo, "committed", "--commit", commit)
                        raise StateRefused(f"the phase is {kind}, not active. Berth does not hold reservation "
                                           + f"{reservation} at {commit}. With that commit checked out, run "
                                           + f"`{release}`. Then run `{again}`.")
        raise StateRefused(f"the phase is {kind or 'not open'}, not active")


def _write_pending_checkpoint(directory: Path, state: dict[str, object], checkpoint: str,
                              ticket: str = "", worktree: Path | None = None) -> None:
    pending = {**_object(state.get("active_phase_reservation")), "checkpoint_commit": checkpoint}
    if worktree is not None:
        pending |= {HELD_FOR_TICKET: ticket, WORKTREE: str(worktree)}
    _write_state(directory, {"kind": PENDING, PENDING_FIELD: pending})


def _phase_state_command(directory: Path, repo: Path, verb: str, *options: str) -> str:
    return shlex.join(["python3", str(Path(__file__).resolve()), verb, "--session-dir", str(run_directory(directory)),
                       "--phase", phase_name(directory), "--repo", str(repo), *options])


def _missing_home_repository(root: Path) -> Path | None:
    """Find a surviving checkout from the worktree record or model path."""
    try:
        record = worktree_records.checkout_record(root)
        if record is not None:
            repo = Path(record.repo)
            if repo.is_absolute() and repository_root(repo) == repo:
                return repo
    except (OSError, ValueError):
        pass
    try:
        model = _model_worktree_path(root)
        if isinstance(model, _ModelWorktreePath):
            return worktree_records.main_checkout_for_word(model.repo)
    except (OSError, RuntimeError, ValueError, worktree_records.Refused):
        pass
    return None


def _missing_phase_checkout(directory: Path, root: Path, state: dict[str, object], *,
                            home: Path | None = None) -> StateRefused:
    detail = f"Phase {phase_name(directory)} cannot read its checkout because {root} is missing."
    if home is None:
        try:
            home = home_worktree(directory)
        except (StateRefused, OSError) as error:
            return StateRefused(f"{detail} Cannot read the unit checkout. {error}")
    repo = home if home.is_dir() else _missing_home_repository(root)
    if reservation := _recorded(state):
        board = _reservation_board_data(repo, reservation) if repo is not None else {}
        return StateRefused(f"{detail} {_missing_checkout_release(directory, repo, reservation, board)}")
    pending = _object(state.get(PENDING_FIELD))
    if ticket := _string(pending.get(HELD_FOR_TICKET)):
        command = shlex.join(["python3", str(Path(__file__).resolve().parents[1] / "style/style_ledger.py"),
                              "ticket", "merge", "--repo", str(root), "--id", ticket])
        return StateRefused(f"{detail} Restore that checkout and run `{command}`.")
    checkpoint = _string(pending.get("checkpoint_commit"))
    options = ("--released", checkpoint) if checkpoint else ()
    command = _phase_state_command(directory, repo or WORKING_DIRECTORY, "clear", *options)
    return StateRefused(f"{detail} After Berth confirms release, run `{command}`.")


def holds_claim(phase_dir: Path) -> bool:
    """Check whether the phase record holds a file claim. Refuse an unreadable record."""
    path = phase_dir / STATE_FILE
    return path.exists() and _object(_read_release_state(path)).get("kind") in HOLDS_RESERVATION


def holds_ticket_claim(phase_dir: Path, ticket: str, reservation: str) -> bool:
    """Check whether this phase record still holds the exact ticket claim."""
    _, state = _read_located_phase_state(phase_dir)
    pending = _object(state.get(PENDING_FIELD))
    return (state.get("kind") == PENDING
            and (pending.get(HELD_FOR_TICKET), pending.get("reservation_id")) == (ticket, reservation))


def clear(phase_dir: Path, released: str = "", repo: Path = WORKING_DIRECTORY, *,
          ticket_claim: tuple[str, str] | None = None, dropped_claim: tuple[str, str] | None = None,
          checkout_claim: str = "", require_finished: bool = False, abandoned_claim: str = "") -> bool:
    """Delete the phase's state; True when deleted, False when there was none.

    A state that owns no reservation clears at once. The pending release state clears only with
    `released`, the checkpoint commit whose release was confirmed: the recorded string itself, or any
    name `repo` resolves to the recorded commit. Without `released`, Berth must show that the reservation ended,
    and Git must show the recorded commit on the target branch. The recorded commit remains in the release marker
    until enrollment restores the phase. An `Active` record clears without a marker if Berth shows
    release without a checkpoint. For a closed phase, Berth and a merge receipt can confirm its checkpoint release.
    A Berth release whose disposition proves integration, rewritten or not, confirms it for any phase.
    For ad hoc edit work, which has no phase history, Berth confirms the release at `released` or a later tip.
    Pass `ticket_claim` after Berth confirms a release. Clear only the matching pending claim.
    Pass `dropped_claim` after Berth confirms release for a dropped ticket. Its phase can still have an active record.
    For checkout removal, verify the active claim ID and the Berth release under the phase lock.
    Pass abandoned_claim only after Berth confirms abandonment. Do not mark its checkpoint as integrated."""
    if not (phase_dir / STATE_FILE).is_file() and not (run_directory(phase_dir) / STATE_FILE).is_file():
        return False
    with phase_lock(phase_dir):
        location, state = _read_located_phase_state(phase_dir)
        kind = _string(state.get("kind"))
        if dropped_claim is not None:
            if phase_name(phase_dir) in _open_phase_instances(run_directory(phase_dir)):
                raise StateRefused(f"{phase_dir}: the phase is still open")
            if kind == ACTIVE:
                if _recorded(state) != dropped_claim[1]:
                    return False
            else:
                ticket_claim = dropped_claim
        if checkout_claim and _recorded(state) != checkout_claim:
            return False
        if checkout_claim and require_finished:
            checkpoints = _finished_checkpoints(phase_dir, _state_phase(state))
            if checkpoints is None:
                return False
            released = checkpoints[-1] if checkpoints else ""
        if ticket_claim is not None:
            pending = _object(state.get(PENDING_FIELD))
            claimed = (_string(pending.get(HELD_FOR_TICKET)), _string(pending.get("reservation_id")))
            if kind != PENDING or claimed != ticket_claim:
                return False
            released = _string(pending.get("checkpoint_commit"))
        if not kind:
            return False
        if abandoned_claim:
            claim = _recorded(state) if kind == ACTIVE else _string(_object(state.get(PENDING_FIELD)).get("reservation_id"))
            if kind not in HOLDS_RESERVATION or claim != abandoned_claim:
                return False
            released = ""
        elif kind == PENDING:
            pending = _object(state.get(PENDING_FIELD))
            commit = _string(pending.get("checkpoint_commit"))
            missing = ""
            if not released and not pending.get(HELD_FOR_TICKET):
                missing = _missing_target_proof(phase_dir, repo, _string(pending.get("reservation_id")), commit)
                released = "" if missing else commit
            if not released or (released != commit and commit_id(repo, released) != commit):
                detail = f"the pending release names checkpoint {commit}; pass --released {commit} after its release."
                raise StateRefused(f"{detail} {missing}".strip())
            released = commit
        elif kind == ACTIVE and checkout_claim and not released:
            board = _reservation_board_data(repo, checkout_claim)
            lifecycle_data = _object(board.get("lifecycle"))
            status = _string(lifecycle_data.get("status")) or _string(board.get("status"))
            if board.get("reservation_id") != checkout_claim or status not in RELEASED_LIFECYCLES:
                return False
            # A discard abandons the reservation and skips the check, so a repeated discard skips it too.
            abandoned = _object(lifecycle_data.get("disposition")).get("kind") == "abandoned"
            if not abandoned and (reason := _open_phase_refusal(phase_dir, _string(lifecycle_data.get("protected_tip")))):
                raise StateRefused(f"{phase_dir}: {reason}")
        elif kind == ACTIVE:
            if dropped_claim is None:
                released = _active_release_checkpoint(phase_dir, repo, state, released)
        elif kind not in BOARD_STATES.values():
            raise StateRefused(f"the phase is {kind}; commit its checkpoint and confirm the release first")
        if location != phase_dir:
            _adopt_session_level_files(location)
        if phase_name(phase_dir).startswith(EDIT_WORK_PREFIX):
            _forget_released_work_name(phase_dir)
            _remove_released_edit(phase_dir)
            return True
        if released:
            # Publish proof before unlinking the state, so a concurrent edit never sees a lost record.
            write_text_atomic(phase_dir / RELEASED_FILE, released + "\n")
        if kind in HOLDS_RESERVATION:
            _forget_released_work_name(phase_dir)
        (phase_dir / STATE_FILE).unlink()
        return True


def record_active(phase_dir: Path, acquisition: Acquisition) -> bool:
    """Write `Active` for the phase from its own reservation; True when written.

    `enrolled_awaiting_first_touch` turns `Active`, and an `Active` record that names another
    reservation takes this one: a phase holds one live reservation at a time."""
    with phase_lock(phase_dir):
        return _record_active_locked(phase_dir, acquisition)


def _record_active_locked(phase_dir: Path, acquisition: Acquisition) -> bool:
    state = read_state(phase_dir)
    kind = _string(state.get("kind"))
    if kind == AWAITING_FIRST_TOUCH:
        phase = _string(state.get("phase"))
    elif kind == ACTIVE and _recorded(state) != acquisition.reservation_id:
        phase = _string(_object(state.get("active_phase_reservation")).get("phase"))
    else:
        phase = ""
    if not phase:
        return False
    _write_active(phase_dir, phase, acquisition)
    return True


def _write_active(phase_dir: Path, phase: str, acquisition: Acquisition) -> None:
    _write_state(phase_dir, _active_state(phase, acquisition))


def _active_state(phase: str, acquisition: Acquisition, *,
                  scopes: tuple[ReservedScope, ...] = ()) -> dict[str, object]:
    """Create the Active phase state with any scopes from the board."""
    active: dict[str, object] = {
        "reservation_id": acquisition.reservation_id,
        "coordination_run_id": acquisition.coordination_run_id,
        "phase": phase,
        "phase_start_head": acquisition.phase_start_head,
    }
    if scopes:
        active["scopes"] = scopes
    return {"kind": ACTIVE, "active_phase_reservation": active}


def _berth(root: Path, *arguments: str, session_key: str = "") -> dict[str, object]:
    """Return the cargo-berth answer or the reason the command failed."""
    try:
        environment = {**os.environ, SESSION_ENVIRONMENT: session_key} if session_key else None
        result = subprocess.run(["cargo-berth", *arguments, "--json"], cwd=root, env=environment, capture_output=True, text=True,
                                check=False, stdin=subprocess.DEVNULL, timeout=CHECK_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
        return {"message": str(error)}
    try:
        answer = _object(cast(object, json.loads(result.stdout)))
    except ValueError:
        answer = {}
    if not _string(answer.get("message")) and (result.returncode or not answer):
        answer["message"] = failure_detail(result)
    return answer


def _reservation_board_data(root: Path, reservation_id: str) -> dict[str, object]:
    """Berth's answer for this reservation. A failed read keeps the message of Berth in `BOARD_READ_FAILURE`."""
    answer = _berth(root, "board", "--reservation", reservation_id)
    data = _object(_object(answer.get("payload")).get("data"))
    message = _string(answer.get("message"))
    if message and data.get("reservation_id") != reservation_id and not data.get("lifecycle"):
        return {**data, BOARD_READ_FAILURE: f"Berth cannot read reservation {reservation_id}: {message}"}
    return data


def _lifecycle(root: Path, reservation_id: str) -> dict[str, object]:
    board = _reservation_board_data(root, reservation_id)
    if failure := _string(board.get(BOARD_READ_FAILURE)):
        raise StateRefused(failure)
    return _object(board.get("lifecycle"))


def lifecycle(root: Path, reservation_id: str) -> str:
    """The reservation's lifecycle status on berth's live board, such as `active`; empty when the
    board cannot be read."""
    try:
        return _string(_lifecycle(root, reservation_id).get("status"))
    except StateRefused:
        return ""


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Whether `ancestor` is `descendant` or a commit it contains; False for a name `repo` does not know."""
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", "--end-of-options", ancestor, descendant],
                          capture_output=True, check=False).returncode == 0


def _protects(found: dict[str, object], commit: str) -> bool:
    """Whether berth recorded this reservation's checkpoint at exactly `commit`."""
    return _string(found.get("status")) in CHECKPOINT_RECORDED and found.get("protected_tip") == commit


def _checkpoint_matches(repo: Path, found: dict[str, object], checkpoint: str, merged: str) -> bool:
    """Berth can protect a later tip when the unit merges style/main after the checkpoint.
    The merged commit must contain that tip (cargo-liner ticket 90).
    """
    tip = _string(found.get("protected_tip"))
    return _string(found.get("status")) in CHECKPOINT_RECORDED and (
        tip == checkpoint or bool(tip) and _is_ancestor(repo, checkpoint, tip) and _is_ancestor(repo, tip, merged))


def _released_active_recovery(directory: Path, root: Path, reservation: str) -> str:
    board = _reservation_board_data(root, reservation)
    if board.get("reservation_id") != reservation:
        return ""
    found = _object(board.get("lifecycle"))
    status = _string(found.get("status"))
    tip = _string(found.get("protected_tip"))
    if status == RELEASED_WITHOUT_CHECKPOINT:
        command = _phase_state_command(directory, root, "clear")
    elif status in CHECKPOINT_RECORDED and tip:
        command = _phase_state_command(directory, root, "committed", "--commit", tip)
    else:
        return ""
    return f"Phase {phase_name(directory)} still records Active. Berth reports {status} for reservation {reservation}. Run `{command}`."


def _missing_checkout_release(directory: Path, repo: Path | None, reservation: str, board: dict[str, object]) -> str:
    """Give recovery commands for the lifecycle on the board."""
    location = f"cd {shlex.quote(str(repo))} && " if repo is not None else ""
    command_repo = repo or WORKING_DIRECTORY
    found = _object(board.get("lifecycle")) if board.get("reservation_id") == reservation else {}
    status = _string(found.get("status"))
    clear_command = _phase_state_command(directory, command_repo, "clear")
    if status == RELEASED_WITHOUT_CHECKPOINT or status in CHECKPOINT_RELEASED:
        return f"Run `{clear_command}`."
    if status == "outstanding":
        return f"Berth still reports reservation {reservation} as outstanding. Keep the phase record."
    checkout = "Use a surviving checkout of this repository. " if repo is None else ""
    release = location + shlex.join(["cargo-berth", "release", reservation, "--json"])
    recovery = (f"Run `{release}`. If Berth reports integrated, run `{clear_command}`. "
                + f"If Berth refuses the release, keep the phase record. Report reservation {reservation} and the refusal to your producer.")
    if status == ACTIVE:
        return checkout + recovery
    query = location + shlex.join(["cargo-berth", "board", "--reservation", reservation, "--json"])
    return (f"{checkout}Run `{query}`. Use the lifecycle for the matching reservation ID. "
            + f"For released_without_checkpoint or released_after_checkpoint, run `{clear_command}`. "
            + f"For active, follow these steps. {recovery} Keep the record if the query gives no proof.")


def _phase_repository(directory: Path) -> Path | None:
    """Find a checkout in the repository of the phase, also after its own checkout is gone."""
    try:
        root = phase_worktree_override(directory) or home_worktree(directory)
    except (OSError, StateRefused):
        return None
    return root if root.is_dir() else _missing_home_repository(root)


def _missing_target_proof(directory: Path, repo: Path, reservation: str, commit: str) -> str:
    """Say why the record must stay. Empty text proves that its reservation ended and its commit is on the target.

    Berth proves the end of the reservation. An unknown reservation counts only on the board of the phase's own
    repository. `_missing_from_target` gives the Git proof.
    """
    if not commit:
        return f"Phase {phase_name(directory)} has no recorded checkpoint commit."
    own = _phase_repository(directory)
    repo = own or repo
    board = _reservation_board_data(repo, reservation)
    if failure := _string(board.get(BOARD_READ_FAILURE)):
        return failure
    status = _string(_object(board.get("lifecycle")).get("status")) or _string(board.get("status"))
    ended = status in RELEASED_LIFECYCLES or own is not None and status == UNKNOWN_RESERVATION
    if board.get("reservation_id") != reservation or not ended:
        return f"The Berth board of {repo} reports {status or 'no lifecycle'} for reservation {reservation}."
    listed = berth_board.read_board(repo)
    if isinstance(listed, berth_board.BoardUnavailable):
        # The reservation can name another branch than the production.
        return f"The Berth board of {repo} is not available ({listed.reason}). Try again."
    target = _recorded_target(repo, directory, reservation, listed)
    if not target:
        return f"No source names the target branch of reservation {reservation}."
    return _missing_from_target(repo, commit, target.removeprefix("refs/heads/"))


def _open_phase_refusal(directory: Path, checkpoint: str) -> str:
    """Say why the `Active` record of an open phase must stay. The text is empty for a phase that is not open.

    An open phase can edit again after its checkpoint, and Berth can lose the reservation of those edits.
    So its checkout must be clean at the checkpoint. With no checkpoint, it must only be clean.
    """
    run = run_directory(directory)
    phase = next((name for record in recorder_state.read_open_phases(run)
                  if phase_directory_name(name := _string(record.get("id"))) == phase_name(directory)), "")
    if not phase:
        return ""
    root = phase_worktree(directory).root
    if not root.is_dir():
        reason = f"its checkout {root} is missing"
    elif (status := worktree_records.git(root, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                                         check=False)).returncode != 0:
        reason = f"Git cannot read {root}: {failure_detail(status)}"
    elif status.stdout:
        reason = f"{root} has uncommitted changes"
    elif checkpoint and (head := commit_id(root, "HEAD")) != checkpoint:
        reason = f"HEAD {head} of {root} is not its checkpoint {checkpoint}"
    else:
        return ""
    finish = shlex.join(["python3", str(Path(__file__).with_name("progress_history.py")), "finish-phase",
                         "--session-dir", str(run), "--phase-id", phase, "--status", "completed"])
    return f"Phase {phase} is open, and {reason}. Finish the phase with `{finish}`, then repeat."


def _missing_from_target(repo: Path, commit: str, branch: str) -> str:
    """Say why Git does not prove the commit on the branch. Empty text means that the branch contains it.

    The fetched branch of the remote gives the proof. A production can push its local merge branch to the default
    branch of the remote, so the local branch and that default branch together also give it.
    A repository with no remote has only its local branch.
    """
    remotes = subprocess.run(["git", "-C", str(repo), "remote"], capture_output=True, text=True, check=False)
    if remotes.returncode != 0:
        return f"Git cannot read the remotes of {repo}: {failure_detail(remotes)}"
    fetched = bool(remotes.stdout.strip())
    target = f"refs/remotes/origin/{branch}" if fetched else f"refs/heads/{branch}"
    contains = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", "--end-of-options", commit, target],
                              capture_output=True, text=True, check=False)
    if contains.returncode == 0:
        return ""
    unset = ""
    if fetched and _is_ancestor(repo, commit, f"refs/heads/{branch}"):
        default = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
                                 capture_output=True, text=True, check=False).stdout.strip()
        if not default:
            unset = f", and {repo} does not set origin/HEAD"
        elif _is_ancestor(repo, commit, default):
            return ""
        elif default != target:
            target = f"{target} or {default}"
    if contains.returncode not in (0, 1):
        return f"Git cannot compare {commit} with {target} in {repo}{unset}: {failure_detail(contains)}"
    fetch = f" If the commit is merged, run `{shlex.join(['git', '-C', str(repo), 'fetch', 'origin'])}` and repeat." \
        if fetched else ""
    return f"Commit {commit} is not on {target}{unset}.{fetch}"


def _finished_checkpoints(directory: Path, phase: str) -> list[str] | None:
    """Return None unless history and the open phase list confirm that the phase finished."""
    from scripts.direct import plan_history

    run = run_directory(directory)
    history = plan_history.read_run_history(plan_history.run_events_path(run))
    if phase_directory_name(phase) != phase_name(directory) or not isinstance(history, plan_history.CompleteRunHistory):
        return None
    events = [event for event in history.events if event.get("phase_id") == phase]
    last = next((event for event in reversed(events) if event.get("event_type") in ("phase_started", "phase_finished")), None)
    if (last is None or last.get("event_type") != "phase_finished"
            or not (instance := _string(last.get("phase_instance_id")))
            or phase_name(directory) in _open_phase_instances(run)):
        return None
    return [commit for event in events
            if event.get("event_type") == "checkpoint" and event.get("phase_instance_id") == instance
            and (commit := _string(event.get("checkpoint_commit")))]


def _active_release_checkpoint(directory: Path, repo: Path, state: dict[str, object], released: str = "") -> str:
    """Find the proof that permits clearing the recorded reservation."""
    reservation = _recorded(state)
    if not reservation:
        raise StateRefused("the active phase record has no reservation ID")
    root = phase_worktree_override(directory)
    if root is not None and not root.is_dir() and (repo == WORKING_DIRECTORY or not repo.is_dir()):
        repo = home_worktree(directory)
        if not repo.is_dir():
            repo = _missing_home_repository(root) or repo
    board = _reservation_board_data(repo, reservation)
    if not _object(board.get("lifecycle")) and (own := _phase_repository(directory)) not in (None, repo):
        # The caller can name another repository. The phase checkout names the one that holds the reservation.
        repo = own
        board = _reservation_board_data(repo, reservation)
    if board.get("reservation_id") != reservation:
        raise StateRefused(f"Berth board did not confirm the identity of reservation {reservation}")
    found = _object(board.get("lifecycle"))
    status = _string(found.get("status")) or _string(board.get("status"))
    if status == RELEASED_WITHOUT_CHECKPOINT:
        return ""
    if status not in CHECKPOINT_RELEASED:
        missing = ""
        if status == UNKNOWN_RESERVATION:
            checkpoint = _recorded_checkpoint(directory, include_finished=True)
            missing = (_missing_target_proof(directory, repo, reservation, checkpoint)
                       or _open_phase_refusal(directory, checkpoint))
            if not missing:
                return checkpoint
        detail = f"Berth board reports {status or 'no lifecycle'} for reservation {reservation}. Release proof is missing."
        if status in (ACTIVE, "outstanding") and root is not None and not root.is_dir():
            detail += f" {_missing_checkout_release(directory, repo, reservation, board)}"
        raise StateRefused(f"{detail} {missing}".strip())
    if phase_name(directory).startswith(EDIT_WORK_PREFIX) and _state_phase(state) == phase_name(directory):
        return _adhoc_release_checkpoint(repo, found, reservation, released)
    if (tip := _string(found.get("protected_tip"))) and _proves_integration(found):
        return tip

    phase = _state_phase(state)
    checkpoints = _finished_checkpoints(directory, phase)
    if checkpoints is None:
        checkpoint = _recorded_open_checkpoint(directory)
        if missing := (_missing_target_proof(directory, repo, reservation, checkpoint)
                       or _open_phase_refusal(directory, checkpoint)):
            raise StateRefused(f"No phase history proves closure for reservation {reservation}. {missing}")
        return checkpoint
    if not checkpoints:
        raise StateRefused(f"Phase {phase} has no recorded checkpoint for reservation {reservation}")

    for checkpoint, merged in _phase_receipts(phase):
        if (checkpoint in checkpoints and merged and _is_ancestor(repo, checkpoint, merged)
                and _checkpoint_matches(repo, found, checkpoint, merged)):
            return checkpoint
    if missing := _missing_target_proof(directory, repo, reservation, checkpoints[-1]):
        raise StateRefused(f"No merge receipt for phase {phase} confirms the release of reservation {reservation}. {missing}")
    return checkpoints[-1]


def _proves_integration(found: dict[str, object]) -> bool:
    """Whether Berth released the reservation because Git proved its work integrated, rewritten or not."""
    disposition = _object(found.get("disposition"))
    kind = _string(disposition.get("kind"))
    return kind == "integrated" or kind == "rewritten_integration" and bool(_string(disposition.get("evidence")))


def _phase_receipts(phase: str) -> Generator[tuple[str, str]]:
    from scripts.direct import pass_record, plan_history

    path = plan_history.history_root() / "merge_receipts.jsonl"
    try:
        with path.open(encoding="utf-8") as receipts:
            for line in receipts:
                receipt = pass_record.json_object(line)
                if receipt is None or (receipt.get("event_type"), receipt.get("phase_id")) != ("merge_receipt", phase):
                    continue
                yield _string(receipt.get("source_checkpoint")), _string(receipt.get("merge_commit"))
    except FileNotFoundError:
        return


def _checkpoint_on_main(repo: Path, checkpoint: str) -> bool:
    """Keep the open phase claim unless origin/main contains the checkpoint."""
    try:
        return _is_ancestor(repo, checkpoint, "refs/remotes/origin/main")
    except (OSError, ValueError):
        return False


def _adhoc_release_checkpoint(repo: Path, found: dict[str, object], reservation: str, released: str) -> str:
    """The checkpoint of a released ad hoc reservation: `released`, when Berth protects it or a later tip.

    Ad hoc edit work opens no recorder phase, so no phase history or merge receipt names its checkpoint.
    """
    tip = _string(found.get("protected_tip"))
    if not tip:
        raise StateRefused(f"Berth board names no protected tip for released ad hoc reservation {reservation}")
    if not released:
        raise StateRefused(f"Ad hoc reservation {reservation} was released at {tip}; pass --released {tip}")
    checkpoint = commit_id(repo, released)
    if checkpoint != tip and not _is_ancestor(repo, checkpoint, tip):
        raise StateRefused(f"Berth released ad hoc reservation {reservation} at {tip}, which does not contain {released}")
    return checkpoint


def _held_commit(worktree: Path, role: str, name: str, reservation: str) -> str:
    """The full id of a commit `release_held` compares; a name that is no commit keeps the reservation held."""
    try:
        return commit_id(worktree, name)
    except StateRefused as refused:
        raise StateRefused(f"{role} {refused}; reservation {reservation} stays held") from None


class PendingPhaseRelease(NamedTuple):
    reservation_id: str
    checkpoint_commit: str
    ticket: str
    worktree: Path | None


def berth_claim_id(value: object, source: str | Path) -> str:
    """Read a claim ID in Berth's canonical UUIDv7 form."""
    if isinstance(value, str):
        try:
            identifier = UUID(value)
        except ValueError:
            pass
        else:
            if identifier.version == 7 and str(identifier) == value:
                return value
    raise StateRefused(f"{source}: invalid Berth claim ID {value!r}")


def _required_field(path: Path, fields: dict[str, object], key: str, *, record: str = "phase record") -> str:
    value = fields.get(key)
    if key not in fields:
        raise StateRefused(f"{path}: the {record} has no {key}")
    if not isinstance(value, str) or not value.strip():
        raise StateRefused(f"{path}: the {record} has an invalid {key}")
    return value


def _validate_acquisition_fields(path: Path, fields: dict[str, object], *, record: str = "phase record") -> None:
    for key in ("reservation_id", "coordination_run_id", "phase", "phase_start_head"):
        _ = _required_field(path, fields, key, record=record)
    if "scopes" in fields:
        scopes = fields["scopes"]
        if not isinstance(scopes, list):
            raise StateRefused(f"{path}: the {record} has invalid scopes")
        for scope in cast(list[object], scopes):
            scope_fields = _object(scope)
            if _required_field(path, scope_fields, "kind", record=record) not in ("file", "tree"):
                raise StateRefused(f"{path}: the {record} has an invalid scope kind")
            _ = _required_field(path, scope_fields, "path", record=record)


def _pending_release_record(path: Path, state: object) -> PendingPhaseRelease | Literal["inactive"]:
    label = "pending phase record"
    fields = _object(state)
    kind = _required_field(path, fields, "kind", record=label)
    if kind in BOARD_STATES.values() and PENDING_FIELD not in fields:
        _ = _required_field(path, fields, "phase", record=label)
        return "inactive"
    if kind != PENDING:
        raise StateRefused(f"{path}: expected a pending phase record, found {kind!r}")
    raw_pending = fields.get(PENDING_FIELD)
    if not isinstance(raw_pending, dict):
        raise StateRefused(f"{path}: the pending phase record needs a {PENDING_FIELD} object")
    pending = cast(dict[str, object], raw_pending)
    _validate_acquisition_fields(path, pending, record=label)
    reservation = _required_field(path, pending, "reservation_id", record=label)
    checkpoint = _required_field(path, pending, "checkpoint_commit", record=label)
    if HELD_FOR_TICKET not in pending and WORKTREE not in pending:
        return PendingPhaseRelease(reservation, checkpoint, "", None)
    owner = _required_field(path, pending, HELD_FOR_TICKET, record=label)
    worktree = Path(_required_field(path, pending, WORKTREE, record=label))
    if not worktree.is_absolute():
        raise StateRefused(f"{path}: the pending phase record needs an absolute worktree path")
    return PendingPhaseRelease(reservation, checkpoint, owner, worktree)


def _read_release_state(path: Path, *, record: str = "phase reservation record") -> object:
    try:
        return cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError) as error:
        raise StateRefused(f"{path}: the {record} is unreadable: {error}") from error


def _active_claim(path: Path, fields: dict[str, object]) -> str:
    claim = _recorded(fields)
    if not claim.strip():
        raise StateRefused(f"{path}: the active phase record needs a reservation ID")
    return claim


def saved_ticket_claim(phase_dir: Path, ticket: str, *, publishing: bool = False) -> str:
    """Read the claim in the phase record that a checkpoint or publication names."""
    path = phase_dir / STATE_FILE
    try:
        state = _read_release_state(path)
    except FileNotFoundError:
        return ""
    fields = _object(state)
    if publishing and fields.get("kind") == ACTIVE:
        return _active_claim(path, fields)
    record = _ticket_checkpoint(path, state, ticket)
    return record.reservation_id if record else ""


def _ticket_checkpoint(path: Path, state: object, ticket: str) -> PendingPhaseRelease | None:
    record = _pending_release_record(path, state)
    if not isinstance(record, PendingPhaseRelease):
        return None
    if record.ticket != ticket:
        raise StateRefused(f"{path}: the pending phase record does not name ticket {ticket}")
    return record


def saved_ticket_checkpoint(phase_dir: Path, ticket: str) -> PendingPhaseRelease | None:
    """Read the claim and its original worktree from the same checkpoint."""
    path = phase_dir / STATE_FILE
    try:
        return _ticket_checkpoint(path, _read_release_state(path), ticket)
    except FileNotFoundError:
        return None


def _holder_staff_rows() -> tuple[staff.StaffRow, ...]:
    path = staff.record_path()
    fields = _object(_read_release_state(path, record="staff record"))
    schema, rows = fields.get("schema"), fields.get("rows")
    if type(schema) is not int or schema not in (1, 2) or not isinstance(rows, list):
        raise StateRefused(f"{path}: invalid staff record")
    return tuple(staff.StaffRow.from_json(row) for row in cast(list[object], rows))


def _optional_record_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        try:
            _ = path.lstat()
        except FileNotFoundError:
            return None
        raise


def holder_path(path: Path) -> Path:
    """Resolve an absolute path to its current directory."""
    if not path.is_absolute():
        raise StateRefused(f"{path}: the holder path must be absolute")
    resolved = path.resolve(strict=True)
    if not S_ISDIR(resolved.stat().st_mode):
        raise NotADirectoryError(str(resolved))
    return resolved


def _report_skip(reported: set[tuple[Path, str]], path: Path, line: str) -> None:
    """Print one skip line once for each path and reason."""
    if (path, line) not in reported:
        print(f"style_ledger: {line}", file=sys.stderr)
        reported.add((path, line))


def existing_holder(checkout: Path, source: str, reported: set[tuple[Path, str]]) -> Path | None:
    """Resolve a holder checkout. Report a removed checkout once and return None."""
    try:
        return holder_path(checkout)
    except FileNotFoundError:
        _report_skip(reported, checkout, f"skipped missing holder checkout {str(checkout)!r} from {source}")
        return None


def _phase_record_worktree(directory: Path, run: Path, record: Path, saved: Path | None,
                           by_id: dict[str, staff.StaffRow], open_runs: dict[Path, staff.StaffRow],
                           *, repo: Path, unit: str, claim: str, keep_missing: bool,
                           reported: set[tuple[Path, str]]) -> Path | None:
    path = directory / WORKTREE_FILE
    override_text = _optional_record_text(path)
    override = Path(override_text.strip()) if override_text is not None else None
    fields = unit_runs.read_run_fields(run, strict=True)
    owner = open_runs.get(run)
    if unit_runs.OWNER_FIELD in fields:
        reference = _required_field(run / unit_runs.STATE_FILE, fields, unit_runs.OWNER_FIELD, record="run record")
        recorded = by_id.get(reference)
        if recorded is None and owner is None and reference != unit and not keep_missing:
            _report_skip(reported, run,
                         f"skipped holder run {str(run)!r} with no staff owner {reference} from record {str(record)!r}")
            return None
        if recorded is None or base_kind(recorded.kind) not in ("unit", "showrunner"):
            raise StateRefused(f"{run}: staff has no run owner {reference}")
        if owner is not None and owner.id != recorded.id:
            raise StateRefused(f"{run}: the run record and staff disagree about the owner")
        owner = recorded
    elif owner is not None:
        raise StateRefused(f"{run}: the run record has no owner")

    expected = override
    if expected is None and owner is not None and not isinstance(owner.worktree, staff.WorktreeUnfilled):
        expected = owner.worktree.path
    if saved is not None and expected is not None and saved != expected:
        saved, expected = holder_path(saved), holder_path(expected)
        if saved != expected:
            raise StateRefused(f"{path}: the phase record names holder {saved}, but the checkout names {expected}")
        return saved
    checkout = saved if saved is not None else expected
    if checkout is None:
        raise StateRefused(f"{directory}: the phase has no recorded holder")
    if keep_missing:
        try:
            return holder_path(checkout)
        except FileNotFoundError as error:
            status = lifecycle(repo, claim)
            if not status or status in (ACTIVE, "outstanding"):
                reason = f"claim {claim} is {status}" if status else f"cannot read the Berth status of claim {claim}"
                raise StateRefused(f"{record}: missing holder checkout {checkout}, {reason}") from error
    return existing_holder(checkout, f"record {str(record)!r}", reported)


def _phase_claim(path: Path, run: Path, by_id: dict[str, staff.StaffRow],
                 open_runs: dict[Path, staff.StaffRow], *, repo: Path, unit: str, keep_missing: bool,
                 reported: set[tuple[Path, str]]) -> tuple[str, Path] | None:
    try:
        state = _read_release_state(path)
    except FileNotFoundError:
        try:
            _ = path.lstat()
        except FileNotFoundError:
            return None
        raise

    fields = _object(state)
    kind = _required_field(path, fields, "kind")
    active_key = "active_phase_reservation"
    saved = None
    if kind == ACTIVE:
        if PENDING_FIELD in fields:
            raise StateRefused(f"{path}: the active phase record also has a pending release")
        claim_fields = _object(fields.get(active_key))
        _validate_acquisition_fields(path, claim_fields)
        claim = berth_claim_id(claim_fields.get("reservation_id"), path)
    else:
        if active_key in fields:
            raise StateRefused(f"{path}: the phase record has an unexpected active claim")
        pending = _pending_release_record(path, state)
        if pending == "inactive":
            _ = _phase_directory_for_record(path, run, _required_field(path, fields, "phase"))
            return None
        claim_fields = _object(fields.get(PENDING_FIELD))
        claim, saved = berth_claim_id(pending.reservation_id, path), pending.worktree
    directory = _phase_directory_for_record(path, run, _required_field(path, claim_fields, "phase"))
    checkout = _phase_record_worktree(directory, run, path, saved, by_id, open_runs,
                                      repo=repo, unit=unit, claim=claim, keep_missing=keep_missing, reported=reported)
    return (claim, checkout) if checkout is not None else None


def _phase_directory_for_record(path: Path, run: Path, phase: str) -> Path:
    directory = phase_directory(run, phase)
    if not phase_directory_name(phase) or path.parent not in (run, directory):
        raise StateRefused(f"{path}: the phase record names a different phase {phase!r}")
    return directory


def phase_claim_holders(repo: Path, checked: set[Path], unit: str, reported: set[tuple[Path, str]]) -> dict[str, Path]:
    """Read phase claims. Skip missing checkouts for other runs that the ledger does not name."""
    rows = _holder_staff_rows()
    by_id: dict[str, staff.StaffRow] = {}
    open_runs: dict[Path, staff.StaffRow] = {}
    for row in rows:
        if row.id in by_id:
            raise StateRefused(f"staff has more than one record for {row.id}")
        by_id[row.id] = row
        if isinstance(row.run, staff.OpenRun):
            run = holder_path(row.run.path)
            if run in open_runs:
                raise StateRefused(f"{run}: staff has more than one owner for the run")
            open_runs[run] = row

    def read_runs() -> set[Path]:
        return {run.resolve(strict=True) for run in unit_runs.run_folders(strict=True)}

    listed_runs = read_runs()
    named_runs = {run_directory(directory).resolve(strict=True) for directory in checked}
    own_runs = {run for run, owner in open_runs.items() if owner.id == unit}
    protected_runs = named_runs | own_runs
    runs = listed_runs | open_runs.keys() | named_runs
    directories = {run: work_directories(run) for run in sorted(runs)}
    claims: dict[str, Path] = {}
    for run, phases in directories.items():
        for directory in (run, *phases):
            found = _phase_claim(directory / STATE_FILE, run, by_id, open_runs,
                                 repo=repo, unit=unit, keep_missing=run in protected_runs, reported=reported)
            if found is not None:
                claim, checkout = found
                if claims.setdefault(claim, checkout) != checkout:
                    raise StateRefused(f"{directory}: phase records disagree about the holder of {claim}")
    for run, phases in directories.items():
        if work_directories(run) != phases:
            raise StateRefused(f"{run}: the phase directory list changed during the release check")
    if read_runs() != listed_runs:
        raise StateRefused("the run directory list changed during the release check")
    return claims


def release_claim(root: Path, reservation: str, name: str, *, keep_work: bool) -> str:
    """Require a release receipt for this claim."""
    options = ["--keep-work", "--why", "The phase stopped. Keep its work on the branch."] if keep_work else []
    environment = {**os.environ, SESSION_ENVIRONMENT: name} if name else None
    result = subprocess.run(["cargo-berth", "release", "--json", *options, "--", reservation], cwd=root,
                            env=environment, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
                            timeout=CHECK_TIMEOUT_SECONDS)
    reply = berth_release.read_reply(result.stdout)
    if (reply.get("reservations") == [reservation]
            and berth_release.read_result(result.returncode, reply) is berth_release.ReleaseResult.ENDED):
        return "integrated" if reply.get("status") == "integrated" else "released"
    raise StateRefused(_string(reply.get("message")) or result.stderr.strip() or "Berth did not confirm release")


def finish_completed(directory: Path) -> None:
    """Keep each claim until its checkpoint release succeeds."""
    location, state = _read_located_phase_state(directory)
    kind = _string(state.get("kind"))
    if location == directory and kind in BOARD_STATES.values():
        _ = clear(directory)
    elif kind in HOLDS_RESERVATION:
        if kind == ACTIVE:
            reservation = _recorded(state)
            reason = "the active claim needs a checkpoint"
        else:
            reservation = _string(_object(state.get(PENDING_FIELD)).get("reservation_id"))
            reason = "the checkpoint release is pending"
        print(f"Phase {phase_name(directory)} reservation {reservation} stays held because {reason}.", file=sys.stderr)


def release_stopped(directory: Path) -> None:
    """Keep the work on its branch when the recorder stops a phase."""
    reservation = "unknown"
    try:
        require_installed_code(directory)
        _, state = _read_located_phase_state(directory)
        if _string(state.get("kind")) not in HOLDS_RESERVATION:
            return
        pending = _object(state.get(PENDING_FIELD))
        reservation = _recorded(state) or _string(pending.get("reservation_id"))
        _ = berth_claim_id(reservation, directory)
        if phase_name(directory) in _open_phase_instances(run_directory(directory)):
            raise StateRefused("the phase is still open")
        checkout = _string(pending.get(WORKTREE))
        root = Path(checkout) if checkout else phase_worktree(directory).root
        name = read_phase_work_name(directory, staff.caller_identity(), root=root)
        try:
            _ = release_claim(root, reservation, name, keep_work=True)
        except (OSError, subprocess.TimeoutExpired, StateRefused):
            if lifecycle(root, reservation) not in (
                    "released_after_checkpoint", "released_without_checkpoint", "integration_verified_without_checkpoint"):
                raise
        _ = clear(directory, repo=root, dropped_claim=(_string(pending.get(HELD_FOR_TICKET)), reservation))
    except (OSError, subprocess.TimeoutExpired, ValueError, staff.StaffRefused, recorder_state.OldRecorderState) as error:
        print(f"Phase {phase_name(directory)} reservation {reservation}: {' '.join(str(error).split())}", file=sys.stderr)


def release_held(phase_dir: Path, ticket: str, merged: str) -> str:
    """Release the reservation the phase's checkpoint kept for this ticket's merge, and clear the record.

    `merged` names the commit the ticket's merge brings in. Returns the released reservation id, or ''
    when the phase holds none for the ticket, so a repeated merge changes nothing. A release an earlier
    run made is confirmed on the board, not made again: berth's `protected_tip` is the checkpoint, or a
    later commit that `merged` contains. Only an `active` reservation is released. berth's
    release snapshots its worktree's HEAD, so a worktree that moved off the checkpoint keeps the
    reservation held, as does a board that shows another lifecycle or does not confirm the release."""
    require_installed_code(phase_dir)
    path = phase_dir / STATE_FILE
    try:
        pending = _pending_release_record(path, _read_release_state(path))
    except FileNotFoundError:
        return ""
    if not isinstance(pending, PendingPhaseRelease) or pending.ticket != ticket or pending.worktree is None:
        return ""
    reservation, commit, worktree = pending.reservation_id, pending.checkpoint_commit, pending.worktree
    # A record may name its checkpoint in short form (cargo-liner ticket 59); berth and git answer in full.
    checkpoint = _held_commit(worktree, "checkpoint", commit, reservation)
    merged_commit = _held_commit(worktree, "merged commit", merged, reservation)
    found = _lifecycle(worktree, reservation)
    if not _checkpoint_matches(worktree, found, checkpoint, merged_commit):
        if _string(found.get("status")) != ACTIVE:
            raise StateRefused(f"berth shows reservation {reservation} {_string(found.get('status')) or 'unreadable'}, "
                               + f"not active or released at checkpoint {checkpoint[:SHORT_COMMIT]} or at a later commit "
                               + f"that {merged_commit[:SHORT_COMMIT]} contains; it stays held")
        head = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=False).stdout.strip()
        if head != checkpoint:
            raise StateRefused(f"{worktree} is at {head[:SHORT_COMMIT] or 'no commit'}, not checkpoint "
                               + f"{checkpoint[:SHORT_COMMIT]}; reservation {reservation} stays held")
        key = _require_work_name(run_directory(phase_dir), staff.caller_identity(), phase_name(phase_dir))
        answer = _berth(worktree, "release", reservation, session_key=key)
        if not _checkpoint_matches(worktree, _lifecycle(worktree, reservation), checkpoint, merged_commit):
            raise StateRefused(f"berth did not release reservation {reservation} at checkpoint {checkpoint[:SHORT_COMMIT]}: "
                               + (_string(answer.get("message")) or "no answer") + "; it stays held")
    _ = clear(phase_dir, commit, worktree)
    return reservation


def _pending_integration(data: dict[str, object]) -> bool:
    """Require observed pending paths. A target without a worktree can also give an outstanding result."""
    paths = data.get("pending_paths")
    return (data.get("status") in ("checkpointed", "outstanding", "resnapshotted")
            and isinstance(paths, list) and paths != []
            and all(isinstance(path, str) and path.strip() for path in cast(list[object], paths)))


def _saved_without_paths(data: dict[str, object]) -> bool:
    """Whether Berth saved the commit and named no pending path: it found none, or it could not list them."""
    status = data.get("status")
    return (status in ("checkpointed", "resnapshotted") and data.get("pending_paths") == []
            or status in ("checkpointed_pending_paths_unavailable", "resnapshotted_pending_paths_unavailable"))


def _judged_not_integrated(payload: dict[str, object]) -> bool:
    """Whether Berth judged the open reservation and found its work absent from the target."""
    data = _object(payload.get("data"))
    return (payload.get("reservation_state") == "open" and data.get("status") == "evidence_revalidated"
            and _object(data.get("evidence")).get("status") == "not_integrated")


@dataclass(frozen=True)
class Discard:
    """The decision to drop the work of a checkout."""

    reason: str
    # Save one commit under a hidden ref and return its restore line. Raise `Refused` when it is not saved.
    save_commit: Callable[[str], str]


def _save_protected_tip(checkout: Path, reservation: str, discard: Discard) -> None:
    """Save the commit that Berth protects when the branch does not have it. The discard saves only the branch tips."""
    tip = _string(_lifecycle(checkout, reservation).get("protected_tip"))
    if not tip:
        raise StateRefused(f"reservation {reservation}: the board names no protected commit to save")
    if _is_ancestor(checkout, tip, "HEAD"):
        return
    try:
        restore = discard.save_commit(tip)
    except (worktree_records.Refused, OSError, ValueError, subprocess.SubprocessError) as error:
        raise StateRefused(f"reservation {reservation}: cannot save protected commit {tip}: {error}") from error
    print(f"Saved protected commit {tip} of reservation {reservation}, which the branch does not have.\n{restore}")


def _release_holder(checkout: Path, reservation: str, discard: Discard | None) -> bool:
    """Return True only when Berth confirms abandonment."""
    options: list[str] = []
    judged_again = False
    while True:
        try:
            result = subprocess.run(["cargo-berth", "release", *options, reservation, "--json"], cwd=checkout,
                                    capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
                                    timeout=CHECK_TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError) as error:
            raise StateRefused(f"reservation {reservation}: {error}") from error
        reply = berth_release.read_reply(result.stdout)
        outcome = berth_release.read_result(result.returncode, reply)
        status = _string(reply.get("status"))
        payload = _object(reply.get("payload"))
        data = _object(payload.get("data"))
        if (reply.get("verb") == "release" and reply.get("reservations") == [reservation]
                and payload.get("kind") == "release" and data.get("reservation_id") == reservation):
            disposition = _object(data.get("disposition"))
            if outcome is berth_release.ReleaseResult.ENDED:
                # The envelope status of an earlier release describes its evidence, not its disposition.
                if disposition.get("kind") == "abandoned":
                    return True
                if status != "released" or disposition.get("kind") in ("unchanged_scopes", "kept_on_branch", "retired_orphan"):
                    return False
            if outcome is berth_release.ReleaseResult.OPEN and status == "outstanding" and discard and not options:
                if _judged_not_integrated(payload) or _pending_integration(data):
                    _save_protected_tip(checkout, reservation, discard)
                    options = ["--abandon", "--why", discard.reason]
                    continue
                if _saved_without_paths(data) and not judged_again:
                    # This answer only saved the commit. The next release judges it.
                    judged_again = True
                    continue
        detail = _string(reply.get("message")) or result.stderr.strip() or status or "Berth did not confirm release"
        raise StateRefused(f"reservation {reservation}: {detail}")


def _removal_reservations(root: Path) -> tuple[berth_board.Reservation, ...]:
    try:
        common = git_files.at(root).common_dir
    except (git_files.GitFilesError, OSError):
        pass  # Let Berth check the repository when Git metadata is unavailable.
    else:
        try:
            _ = (common / LEDGER_DIRECTORY).lstat()
        except FileNotFoundError:
            return ()
        except OSError as error:
            raise StateRefused(f"board unavailable ({error})") from error
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable):
        raise StateRefused(f"board unavailable ({board.reason})")
    return board.reservations()


def release_before_removal(checkout: Path, repository: Path, snapshot: staff.StaffSnapshot, *,
                           discard: Discard | None = None) -> list[str]:
    """Release the checkout's holds while Berth can still inspect its files."""
    checkout = checkout.resolve()
    released: list[str] = []
    abandoned: set[str] = set()
    for row in _removal_reservations(checkout if checkout.is_dir() else repository):
        if row.lifecycle not in (ACTIVE, "outstanding") or row.holder_worktree_root.resolve() != checkout:
            continue
        if _release_holder(checkout, row.reservation_id, discard):
            abandoned.add(row.reservation_id)
        released.append(row.reservation_id)
    for owner in snapshot.rows:
        if not isinstance(owner.run, staff.OpenRun):
            continue
        if (not isinstance(owner.worktree, staff.WorktreeUnfilled) and owner.worktree.path == checkout
                or any(phase_worktree_override(directory) == checkout for directory in _handoff_phases(owner.run.path, {}))):
            release_checkout(owner, checkout, repository, abandoned=abandoned, confirm_removal=True)
    return released


def release_checkout(owner: staff.StaffRow, checkout: Path, repository: Path, *,
                     abandoned: Collection[str] = (), confirm_removal: bool = False) -> None:
    """Confirm phase releases before the checkout removal notice."""
    if not isinstance(owner.run, staff.OpenRun):
        return
    run = owner.run.path
    for directory in _handoff_phases(run, {}):
        root = phase_worktree_override(directory)
        if root is None and not isinstance(owner.worktree, staff.WorktreeUnfilled):
            root = owner.worktree.path
        if root is None or (root != checkout and root.exists()):
            continue
        _, state = _read_located_phase_state(directory)
        claim = _recorded(state) or _string(_object(state.get(PENDING_FIELD)).get("reservation_id"))
        checkpoint = _string(_object(state.get(PENDING_FIELD)).get("checkpoint_commit"))
        if root == checkout and _recorded(state):
            checkpoint = _recorded_checkpoint(directory, include_finished=True)
        was_abandoned = claim in abandoned
        if root == checkout and confirm_removal and claim and checkpoint and not was_abandoned:
            # A previous attempt can abandon a claim before another release fails.
            board = _reservation_board_data(repository, claim)
            lifecycle_data = _object(board.get("lifecycle"))
            if ((board.get("reservation_id") != claim or lifecycle_data.get("status") not in RELEASED_LIFECYCLES)
                    and (missing := _missing_target_proof(directory, repository, claim, checkpoint))):
                raise StateRefused(f"{directory}: cannot confirm release of reservation {claim}. {missing}")
            was_abandoned = _object(lifecycle_data.get("disposition")).get("kind") == "abandoned"
        if root == checkout and was_abandoned:
            if not clear(directory, repo=repository, abandoned_claim=claim):
                raise StateRefused(f"{directory}: reservation {claim} changed during abandonment")
            continue
        phase = _state_phase(state)
        if reservation := _recorded(state):
            if root != checkout:
                # A missing checkout must not block removal of another checkout.
                with suppress(StateRefused):
                    _ = clear(directory, repo=repository, checkout_claim=reservation, require_finished=True)
                continue
            # The active board omits releases from a partial attempt. Check each ID under the phase lock.
            if not checkpoint and confirm_removal:
                if not clear(directory, repo=repository, checkout_claim=reservation):
                    raise StateRefused(f"{directory}: cannot confirm release of reservation {reservation}")
                continue
            if not checkpoint or (not checkout.is_dir() and _finished_checkpoints(directory, phase) is not None):
                _ = clear(directory, checkpoint, repository, checkout_claim=reservation, require_finished=True)
                continue
        if root == checkout and checkpoint:
            release = release_bound_checkpoint(owner, phase, checkpoint, checkpoint, work=CheckpointWork(run, phase),
                                               checkout=checkout, repository=repository)
            if release.state is BoundReleaseState.STAYS_HELD:
                raise StateRefused(f"{directory}: {release.detail}")
            if confirm_removal and claim:
                _, remaining = _read_located_phase_state(directory)
                if remaining.get("kind") in HOLDS_RESERVATION:
                    raise StateRefused(f"{directory}: the phase still holds a reservation: {release.detail}")


def _closed_release(directory: Path, checkpoint: str, repository: Path | None) -> BoundRelease:
    """Say whether an earlier release covered this checkpoint. The phase has no open reservation record."""
    marker = directory / RELEASED_FILE
    released = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
    if not released:
        return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"phase {phase_name(directory)} has no reservation record")
    root = repository or _phase_repository(directory)
    if released == checkpoint or (root is not None and _is_ancestor(root, checkpoint, released)):
        return BoundRelease(BoundReleaseState.RELEASED_BEFORE,
                            f"phase {phase_name(directory)} was released before at checkpoint {released}")
    return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"phase {phase_name(directory)} was released at checkpoint "
                        + f"{released}, which does not contain {checkpoint}")


def _release_steps(directory: Path, root: Path, phase: str, checkpoint: str, *, recorded_kind: object,
                   outstanding: str = "") -> str:
    """The steps that release this checkpoint. An `Active` record must name the checkpoint first.
    An `outstanding` reservation must first move to it."""
    commands: list[str] = []
    if recorded_kind == ACTIVE:
        commands.append(_phase_state_command(directory, root, "committed", "--commit", checkpoint))
    if outstanding:
        commands.append(_phase_state_command(directory, root, "release", "--reservation", outstanding))
    commands.append(shlex.join(["python3", str(Path(__file__).resolve()), "release-checkpoint", "--phase", phase,
                                "--commit", checkpoint]))
    return (f"in the unit session, while its run is open, check out {checkpoint} in {root}, then run "
            + ", then ".join(f"`{command}`" for command in commands))


def release_bound_checkpoint(owner: staff.StaffRow, phase: str, checkpoint: str, merged: str, *,
                             work: CheckpointWork | None = None, checkout: Path | None = None,
                             repository: Path | None = None) -> BoundRelease:
    """Release the checkpoint from its phase checkout. A surviving repository can confirm a prior release.

    Berth protects `HEAD` at a release. If the merged commit does not contain that commit, the reservation stays held."""
    if work is None:
        if not is_test_kind(owner.kind) or not isinstance(owner.run, staff.OpenRun):
            return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"no recorded work of {owner.name} names {checkpoint}")
        work = CheckpointWork(owner.run.path, phase)
    binding = _phase_owner_binding(owner, work.run)
    if binding is None and is_test_kind(owner.kind):
        return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"{owner.name} has no Berth owner binding")
    directory = phase_directory(work.run, work.phase)
    if not (directory / STATE_FILE).is_file() and not (work.run / STATE_FILE).is_file():
        return _closed_release(directory, checkpoint, repository)
    with phase_lock(directory):
        if work.instance:
            active = _open_phase_instances(work.run).get(phase_name(directory)) or _last_phase_instance(directory)
            if active and active != work.instance:
                # A phase can restart only after release of the previous instance.
                _ = phase_session_for_owner(owner, work.run, work.phase, instance=work.instance)
                return BoundRelease(BoundReleaseState.RELEASED_BEFORE,
                                    f"phase {work.phase} was released before it started again")
        state: dict[str, object]
        location, state = _read_located_phase_state(directory)
        recorded_kind = state.get("kind")
        home = Path(binding["work"]["home"]) if binding else (
            owner.worktree.path if not isinstance(owner.worktree, staff.WorktreeUnfilled) else None)
        root = phase_worktree_override(directory) or home
        fields = _object(state.get(PENDING_FIELD))
        claim = _recorded(state) or _string(fields.get("reservation_id"))
        if root is None and checkout is None and claim and not fields.get(HELD_FOR_TICKET):
            return BoundRelease(BoundReleaseState.STAYS_HELD,
                                f"reservation {claim} of phase {work.phase} stays held: the phase has no checkout. "
                                + _missing_checkout_release(directory, repository, claim, {}))
        if root is None or (checkout is not None and root != checkout):
            return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"phase {work.phase} has no checkout here")
        root = root.resolve()
        if checkout is not None and _finished_checkpoints(directory, work.phase) is None:
            if state.get("kind") == ACTIVE and _recorded_checkpoint(directory, include_finished=True) != checkpoint:
                return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE,
                                    f"phase {work.phase} does not record checkpoint {checkpoint}")
            surviving = root if root.is_dir() else repository or root
            if (not _checkpoint_on_main(surviving, checkpoint)
                    and (missing := _missing_target_proof(directory, surviving, claim, checkpoint))):
                return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, missing)
            if state.get("kind") == ACTIVE and (reason := _open_phase_refusal(directory, checkpoint)):
                raise StateRefused(f"{directory}: {reason}")
        if state.get("kind") == ACTIVE and (checkout is not None or work.instance):
            # Keep the original record until Berth confirms the checkpoint.
            state = {"kind": PENDING, PENDING_FIELD: {
                **_object(state.get("active_phase_reservation")), "checkpoint_commit": checkpoint,
            }}
        if state.get("kind") == ACTIVE:
            steps = _release_steps(directory, root, work.phase, checkpoint, recorded_kind=recorded_kind)
            return BoundRelease(BoundReleaseState.STAYS_HELD, f"reservation {claim} of phase {work.phase} stays held: "
                                + f"its record names no checkpoint. To release it, {steps}.")
        if state.get("kind") != PENDING:
            return _closed_release(directory, checkpoint, repository)
        fields = _object(state.get(PENDING_FIELD))
        pending = _pending_release_record(location / STATE_FILE, state)
        if not isinstance(pending, PendingPhaseRelease):
            return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"phase {work.phase} has no pending release")
        if pending.ticket:
            return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"ticket {pending.ticket} holds reservation "
                                + f"{pending.reservation_id} until its merge")
        release_marker = directory / RELEASED_FILE
        if release_marker.is_file():
            if release_marker.read_text(encoding="utf-8").strip() != pending.checkpoint_commit:
                raise StateRefused(f"{directory}: the release marker names a different checkpoint")
            _forget_released_work_name(directory, owner)
            (location / STATE_FILE).unlink()
            return _closed_release(directory, checkpoint, repository)
        original = root
        if not root.is_dir():
            root = repository or home or root
        commit = commit_id(root, pending.checkpoint_commit)
        merged_checkpoint = commit_id(root, checkpoint)
        reservation = pending.reservation_id
        unread = ""
        try:
            found = _lifecycle(root, reservation)
        except StateRefused as refused:
            if original == root:
                raise
            # The target proof below reads the board in the phase's own repository.
            found, unread = {}, str(refused)
        status, tip = _string(found.get("status")), _string(found.get("protected_tip"))
        if commit != merged_checkpoint:
            if (_is_ancestor(root, merged_checkpoint, commit)
                    and (status == ACTIVE or _checkpoint_matches(root, found, commit, tip))):
                return BoundRelease(BoundReleaseState.NOTHING_TO_RELEASE, f"reservation {reservation} belongs to the later "
                                    + f"checkpoint {commit}, which contains {merged_checkpoint}; Berth reports {status}")
            if unread:
                raise StateRefused(f"{directory}: {unread}")
            if not _protects(found, merged_checkpoint) or _is_ancestor(root, merged_checkpoint, commit):
                raise StateRefused(f"{directory}: the pending release names a different checkpoint")
            # Berth protects the merged checkpoint, so the record still names a commit that it replaced.
            commit = merged_checkpoint
            pending = pending._replace(checkpoint_commit=commit)
            state = {**state, PENDING_FIELD: {**fields, "checkpoint_commit": commit}}
            _write_state(location, state)
        merged_commit = commit_id(root, merged)
        confirmed = (_checkpoint_matches(root, found, commit, merged_commit)
                     and (original == root or status in CHECKPOINT_RELEASED))
        missing = ""
        if not confirmed and status != ACTIVE:
            missing = _missing_target_proof(directory, root, reservation, commit)
            confirmed = not missing
        if not confirmed:
            if original != root:
                refusal = _missing_phase_checkout(directory, original, state, home=root)
                raise StateRefused(f"{refusal} {unread}".rstrip())
            key = phase_session_for_owner(owner, work.run, work.phase, instance=work.instance)
            pair = (reservation, _string(fields.get("coordination_run_id")))
            outstanding = status == "outstanding"
            held = (_is_ancestor(root, commit, tip) if outstanding
                    else status == ACTIVE and session_reservation(root, key) == pair)
            if not held:
                raise StateRefused(f"{directory}: the bound reservation or its lifecycle changed. {missing}".rstrip())
            # Berth protects the tip of an outstanding reservation. A release now protects HEAD.
            protected = tip if outstanding else commit_id(root, "HEAD")
            if not _is_ancestor(root, commit, protected):
                raise StateRefused(f"{directory}: the bound checkout does not contain the checkpoint in the merged commit")
            if protected != commit and not _is_ancestor(root, protected, merged_commit):
                steps = _release_steps(directory, root, work.phase, commit, recorded_kind=recorded_kind,
                                       outstanding=reservation if outstanding else "")
                return BoundRelease(
                    BoundReleaseState.STAYS_HELD,
                    f"reservation {reservation} of phase {work.phase} stays {status}: "
                    + (f"Berth protects {protected}" if outstanding else f"{root} is at {protected}")
                    + f", which has commits after checkpoint {commit} that are not in the merged commit. "
                    + f"The merge of the next checkpoint of phase {work.phase} releases it. "
                    + f"If that phase has no further checkpoint, do this after the merge: {steps}.")
            answer = _berth(root, "release", reservation, session_key=key)
            if not _checkpoint_matches(root, _lifecycle(root, reservation), commit, merged_commit):
                detail = _string(answer.get("message")) or "no confirmation"
                raise StateRefused(f"{directory}: Berth did not confirm the release of {reservation}: {detail}")
        if location != directory:
            _adopt_session_level_files(location)
        if phase_name(directory).startswith(EDIT_WORK_PREFIX):
            _forget_released_work_name(directory, owner)
            _remove_released_edit(directory)
            return BoundRelease(BoundReleaseState.RELEASED, f"released reservation {reservation}")
        write_text_atomic(release_marker, pending.checkpoint_commit + "\n")
        _forget_released_work_name(directory, owner)
        (directory / STATE_FILE).unlink()
        return BoundRelease(BoundReleaseState.RELEASED, f"released reservation {reservation}")


def repair_command(session_dir: Path, phase: str, root: Path) -> str:
    """The command that restores this phase's lost record from berth, without caller-supplied ids."""
    return shlex.join(["python3", str(Path(__file__).resolve()), "repair", "--session-dir", str(session_dir),
                       "--phase", phase, "--repo", str(root)])


def missing_record_phases(phases: list[OpenPhase], scopes: list[str], root: Path) -> list[PhaseMissingRecord]:
    """Open phases owning edited paths whose reservation records have been lost.

    A release removes the record of ad hoc work, so that record is not lost. The edit check starts new work."""
    attribution = attribute(phases, scopes, root)
    if isinstance(attribution, NoOpenPhaseHere):
        return []
    owners = attribution.by_phase
    return [PhaseMissingRecord(phase.phase, phase.directory) for phase in owners
            if not phase.phase.startswith(EDIT_WORK_PREFIX) and not (phase.directory / STATE_FILE).is_file()]


def _repair_refused(session_dir: Path, phase: str, root: Path, reason: str) -> int:
    if _string(read_state(phase_directory(session_dir, phase)).get("kind")) in HOLDS_RESERVATION:
        print(f"phase reservation: {reason}; record unchanged", file=sys.stderr)
        return 2
    print(f"phase reservation: {reason}; open the phase again:", file=sys.stderr)
    script = str(Path(__file__).resolve())
    arguments = ["--session-dir", str(session_dir), "--phase", phase]
    print(shlex.join(["python3", script, "enroll", *arguments, "--board", "board_ready"]), file=sys.stderr)
    print(shlex.join(["python3", script, "claim", *arguments, "--repo", str(root)]), file=sys.stderr)
    return 2


def _repair_command(args: argparse.Namespace) -> int:
    session_dir = Path(cast(str, args.session_dir))
    phase = cast(str, args.phase)
    directory = phase_directory(session_dir, phase)
    requested_root = Path(cast(str, args.repo))
    root = repository_root(requested_root)
    target = cast(str | None, args.to)
    if target is not None:
        try:
            if root is None or not phase_directory_name(phase):
                raise StateRefused("no repository or invalid phase")
            with phase_lock(directory):
                return _repair_to_reservation(session_dir, directory, root.resolve(), target)
        except (ValueError, recorder_state.OldRecorderState) as refused:
            print(f"phase reservation: {refused}; record unchanged", file=sys.stderr)
            return 2
        except OSError as error:
            print(f"phase reservation: {error}", file=sys.stderr)
            return 2
    if root is None or not phase_directory_name(phase):
        return _repair_refused(session_dir, phase, requested_root, "no repository or invalid phase")
    if (directory / RELEASED_FILE).is_file():
        print(f"phase reservation: phase {phase} checkpoint released its reservation; record unchanged", file=sys.stderr)
        return 2
    recorded_open = {phase_directory_name(each) for each in recorder_state.read_open_phase_ids(session_dir)}
    if phase_directory_name(phase) not in recorded_open:
        print(f"phase reservation: phase {phase} is finished or was never started; reopen it with:", file=sys.stderr)
        print(shlex.join(["python3", str(Path(__file__).with_name("progress_history.py")), "start-phase",
                          "--session-dir", str(session_dir), "--phase-id", phase, "--phase-title", phase]),
              file=sys.stderr)
        return 2
    with phase_lock(directory):
        return _repair_record(session_dir, phase, directory, root)


def _reservation_claim_run(root: Path, reservation: str) -> str:
    """Read the named reservation's run from its claim in the berth journal."""
    if run := _reservation_claim_runs(root, {reservation}).get(reservation):
        return run
    raise StateRefused("reservation board is unreadable for the named coordination run")


def _reservation_claim_runs(root: Path, reservations: set[str]) -> dict[str, str]:
    return {key: _string(_object(claim.get("actor")).get("run"))
            for key, claim in _reservation_claims(root, reservations).items()}


def _reservation_claims(root: Path, reservations: set[str]) -> dict[str, dict[str, object]]:
    """Read the named claims in one pass through the journal."""
    claims: dict[str, dict[str, object]] = {}
    result = _git_common_directory(root)
    if result.returncode == 0 and result.stdout.strip():
        journal = Path(result.stdout.strip()) / LEDGER_DIRECTORY / JOURNAL_FILE
        try:
            with journal.open(encoding="utf-8") as events:
                for line in events:
                    event = _object(cast(object, json.loads(line)))
                    if event.get("op") != "claim":
                        continue
                    reservation = _string(event.get("reservation_id"))
                    if reservation in reservations:
                        claims[reservation] = event
                        if len(claims) == len(reservations):
                            break
        except (OSError, ValueError):
            pass
    return claims


def _repair_target_scopes(root: Path, target: str) -> tuple[ReservedScope, ...]:
    """Read the target's declared scopes with their file and tree kinds."""
    snapshot = _reservation_board_data(root, target)
    status = _string(_object(snapshot.get("lifecycle")).get("status"))
    if status and status != ACTIVE:
        raise StateRefused(f"reservation {target!r} is not active")
    extent = _object(snapshot.get("race_extent"))
    entries = extent.get("scopes")
    unreadable = "reservation board is unreadable for the named scopes"
    if (snapshot.get("reservation_id") != target or status != ACTIVE
            or extent.get("status") != "editing" or not isinstance(entries, list) or not entries):
        raise StateRefused(unreadable)
    scopes: list[ReservedScope] = []
    for entry in cast(list[object], entries):
        fields = _object(entry)
        kind = fields.get("kind")
        path = _string(fields.get("path"))
        if kind not in ("file", "tree") or not path:
            raise StateRefused(unreadable)
        scopes.append({"kind": kind, "path": path})
    return tuple(scopes)


def _map_repair_target(root: Path, phase_session: str, target: str, run: str,
                       scope: ReservedScope) -> Acquisition:
    """Select an exact path the target already protects and confirm the new mapping."""
    answer = _check_berth(root, ["--reservation", target, "--path", "file:" + scope["path"]], phase_session)
    expected = (target, run)
    if session_reservation(root, phase_session) != expected:
        raise StateRefused(f"could not map the phase session to reservation {target}")
    acquisition = answer.acquisition
    if (answer.status == CLEAR and answer.session_mapping == "published" and acquisition is not None
            and (acquisition.reservation_id, acquisition.coordination_run_id) == expected):
        return acquisition
    raise RepairTargetMappedWithoutConfirmation(answer.message or "Berth did not confirm the target mapping.")


def _scope_covers_phase_entry(scope: ReservedScope, entry: str) -> bool:
    path = scope["path"]
    if scope["kind"] == "file":
        return entry == path
    return entry == path or _covers(path + "/", entry)


def _report_repair_record_pending(old: str, target: str, detail: str, retry_command: str) -> int:
    print(f"phase reservation: session maps to {target}. The record still names {old}.", file=sys.stderr)
    print(detail, file=sys.stderr)
    _print_repair_retry(retry_command)
    return 1


def _print_repair_retry(retry_command: str) -> None:
    print("Run the same command again to complete the repair.", file=sys.stderr)
    print(retry_command, file=sys.stderr)


def _complete_switch_log(directory: Path, entry: str, recorded: str, retry_command: str) -> bool:
    """Add the saved entry once, even if a prior replacement failed to sync."""
    if not entry:
        return True
    log = directory / REPAIRS_FILE
    line = (entry + "\n").encode("utf-8")
    try:
        try:
            contents = log.read_bytes()
        except FileNotFoundError:
            contents = b""
        if line not in contents.splitlines(keepends=True):
            separator = b"\n" if contents and not contents.endswith(b"\n") else b""
            write_bytes_atomic(log, contents + separator + line)
    except OSError as error:
        print(f"phase reservation: record names {recorded}. Could not confirm the repair log. {error}",
              file=sys.stderr)
        _print_repair_retry(retry_command)
        return False
    return True


class _RepairMove(NamedTuple):
    """The phase moves to the target reservation's worktree; home names the unit folder."""
    home: Path


def _repair_move_target(directory: Path, root: Path) -> _RepairMove | None:
    """Check that the phase can move to --repo. Return None when --repo is already the phase worktree."""
    if phase_worktree(directory).root.resolve() == root:
        return None
    home = _phase_run_home(directory)
    if root != home.root:
        _require_model_worktree(root, home.unit)
    _ = _validate_retained_baseline(directory, root)
    return _RepairMove(home.root)


def _record_repair_checkout(directory: Path, root: Path, move: _RepairMove) -> None:
    """Record --repo as the phase worktree, as a claim in that worktree does."""
    if root == move.home:
        (directory / WORKTREE_FILE).unlink(missing_ok=True)
    else:
        write_text_atomic(directory / WORKTREE_FILE, str(root) + "\n")
    if not _validate_retained_baseline(directory, root):
        _write_fresh_baselines(directory, root)


def _repair_to_reservation(session_dir: Path, directory: Path, root: Path, target: str) -> int:
    """Validate the named Active reservation and replace the record under the phase lock."""
    phase = phase_name(directory)
    if (directory / RELEASED_FILE).is_file():
        raise StateRefused(f"phase {phase} checkpoint released its reservation")
    if phase not in {phase_directory_name(each) for each in recorder_state.read_open_phase_ids(session_dir)}:
        raise StateRefused(f"phase {phase} is finished or was never started")
    state = read_state(directory)
    if _string(state.get("kind")) == PENDING:
        raise StateRefused("checkpoint release confirmation is pending")
    old = _recorded(state)
    active = _object(state.get("active_phase_reservation"))
    recorded_phase = _string(active.get("phase"))
    run = _string(active.get("coordination_run_id"))
    if not old or not run or phase_directory_name(recorded_phase) != phase:
        raise StateRefused(f"phase {phase} has no valid Active reservation record")
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable) or not board.configured:
        raise StateRefused("reservation board is unreadable")
    for reservation in board.reservations():
        if reservation.reservation_id == target and reservation.lifecycle == ACTIVE:
            break
    else:
        raise StateRefused(f"reservation {target!r} is not active")
    if reservation.holder_worktree_root != root:
        raise StateRefused(f"reservation {target} belongs to another worktree")
    if _reservation_claim_run(root, target) != run:
        raise StateRefused(f"reservation {target} belongs to another coordination run")
    identity = staff.caller_identity() if os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1" else staff.lead_identity()
    phase_session = phase_berth_session(session_dir, identity, phase)
    if not phase_session:
        raise StateRefused("phase session id is unavailable")
    files = _read_phase_files(directory)
    if not files:
        raise StateRefused(f"phase {phase} has no paths in its files list")
    scopes = _repair_target_scopes(root, target)
    for entry in files:
        if not any(_scope_covers_phase_entry(scope, entry) for scope in scopes):
            raise StateRefused(f"reservation {target} does not cover {entry!r} in the phase's files list")
    # The phase can move to the worktree of the named reservation after the checks above.
    move = _repair_move_target(directory, root)
    retry_command = f"{repair_command(session_dir, phase, root)} --to {shlex.quote(target)}"
    switch_entry = _string(state.get(SWITCH_LOG_ENTRY))
    if old != target and not _complete_switch_log(directory, switch_entry, old, retry_command):
        return 1
    try:
        acquisition = _map_repair_target(root, phase_session, target, run, scopes[0])
    except RepairTargetMappedWithoutConfirmation as error:
        return _report_repair_record_pending(old, target, str(error), retry_command)
    replacement = _active_state(phase, acquisition, scopes=scopes)
    if old != target:
        switch_entry = (f"{datetime.now(timezone.utc).isoformat()} phase={phase} old_reservation_id={old} "
                        + f"new_reservation_id={target} run_id={run} switch_id={uuid4()}")
    if switch_entry:
        replacement[SWITCH_LOG_ENTRY] = switch_entry
    status = 0
    try:
        if move is not None:
            _record_repair_checkout(directory, root, move)
        _write_state(directory, replacement)
    except AtomicDurabilityUnconfirmed as error:
        print(f"phase reservation: record names {target}, but directory sync failed: {error.__cause__ or error}",
              file=sys.stderr)
        status = 1
    except OSError as error:
        return _report_repair_record_pending(old, target, f"Could not replace the record. {error.__cause__ or error}",
                                             retry_command)
    if not _complete_switch_log(directory, switch_entry, target, retry_command):
        return 1
    if status:
        return status
    if old == target:
        print(f"phase reservation: Active, reservation {target} already recorded")
    else:
        print(f"phase reservation: Active, changed reservation {old} to {target}")
    return 0


def _repair_record(session_dir: Path, phase: str, directory: Path, root: Path) -> int:
    """Restore the phase record from the board under the phase lock, so a checkpoint never interleaves."""
    state = read_state(directory)
    recorded = _recorded(state)
    recorded_status = lifecycle(root, recorded) if recorded else ""
    if recorded and recorded_status == ACTIVE:
        print(f"phase reservation: Active, reservation {recorded} is active on the board; record unchanged")
        return 0
    if _string(state.get("kind")) == PENDING:
        print("phase reservation: checkpoint release confirmation is pending; record unchanged", file=sys.stderr)
        return 2
    session_id = staff.caller_identity()
    source = phase_berth_session(session_dir, session_id, phase)
    mapped = session_reservation(root, source)
    if mapped is None and session_id and all(each.directory == directory for each in open_phases(session_dir)):
        source = phase_berth_session(session_dir, session_id)
        mapped = session_reservation(root, source)
    mapped_status = lifecycle(root, mapped[0]) if mapped is not None else ""
    if mapped is not None and not mapped_status:
        return _repair_refused(session_dir, phase, root, "mapped reservation board is unreadable")
    if mapped is None or mapped_status != ACTIVE:
        if recorded and recorded_status in CHECKPOINT_RELEASED:
            line = (f"{datetime.now(timezone.utc).isoformat()} phase={phase} reservation_id={recorded} "
                    + f"board_status={recorded_status} state={AWAITING_FIRST_TOUCH}")
            with (directory / REPAIRS_FILE).open("a", encoding="utf-8") as log:
                _ = log.write(line + "\n")
            if _post_repair(session_dir, line, record_changed=False):
                return 1
            _write_state(directory, {"kind": AWAITING_FIRST_TOUCH, "phase": phase})
            print(shlex.join(["python3", str(Path(__file__).resolve()), "claim", "--session-dir", str(session_dir),
                              "--phase", phase, "--repo", str(root)]))
            return 0
        return _repair_refused(session_dir, phase, root, "no live mapped reservation")
    folder = _reservation_folder(root, mapped[0], directory) or _board_folder(root, mapped[0], directory)
    if folder is not None and folder != root.resolve():
        print(f"phase reservation: mapped reservation {mapped[0]} belongs to {folder}, not to {root}; record unchanged",
              file=sys.stderr)
        return 2
    try:
        baseline = (directory / BASELINE_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        baseline = ""
    if not baseline:
        print("phase reservation: no phase baseline; record unchanged", file=sys.stderr)
        return 2
    reservation, run = mapped
    _write_active(directory, phase, Acquisition(reservation, run, baseline))
    line = (f"{datetime.now(timezone.utc).isoformat()} phase={phase} reservation_id={reservation} "
            + f"run_id={run} mapping_session={source}")
    with (directory / REPAIRS_FILE).open("a", encoding="utf-8") as log:
        _ = log.write(line + "\n")
    print(f"phase reservation: Active, reservation {reservation}; mapping session {source}")
    return _post_repair(session_dir, line)


def _post_repair(session_dir: Path, line: str, *, record_changed: bool = True) -> int:
    try:
        result = subprocess.run(["bash", str(Path(__file__).with_name("board.sh")), "post", str(session_dir),
                                 "director", "status", line], check=False, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=CHECK_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        detail = str(error)
    else:
        if result.returncode == 0:
            return 0
        detail = result.stderr.strip() or f"exit {result.returncode}"
    state = "record repaired and logged, but board post failed" if record_changed else "board post failed; record unchanged"
    print(f"phase reservation: {state}: {detail}", file=sys.stderr)
    return 1


def changed_since_baseline(root: Path, baseline: str, *, target: str = "") -> list[str]:
    """Every path the phase changed, deleted or added since its baseline, untracked files included.

    Only the branch's own commits count. A merge adds only a path its result changes from every
    parent, as a hand-resolved conflict: the paths it brings from another branch are not the phase's.
    With a target, a commit that the target has and a committed path whose HEAD content the target has are
    left out (List 3085, List 6215): an old baseline otherwise names the target's own history.
    A target that git cannot read leaves out nothing.
    """
    def names(*command: str) -> list[str]:
        result = subprocess.run(["git", "-C", str(root), *command], capture_output=True, text=True,
                                check=False, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            raise SystemExit(f"git {' '.join(command)} failed: {result.stderr.strip()}")
        return [line for line in result.stdout.splitlines() if line]

    own = [f"{baseline}..HEAD"]
    merged = ""
    if target:
        try:
            merged = commit_id(root, target)
            own.append(f"^{merged}")
        except StateRefused as error:
            print(f"phase reservation: every path since the baseline counts: {error}", file=sys.stderr)
    committed = names("log", "--first-parent", "--diff-merges=dense-combined", "--no-renames", "--name-only",
                      "--format=", *own)
    if merged and committed:
        differ = set(names("diff", "--name-only", "--no-renames", merged, "HEAD"))
        committed = [path for path in committed if path in differ]
    working = [*names("diff", "--name-only", "--no-renames", "HEAD"), *names("ls-files", "--others", "--exclude-standard")]
    return list(dict.fromkeys([*committed, *working]))


def _worktree_reservations(root: Path) -> tuple[berth_board.Reservation, ...]:
    """The reservations not yet released that this worktree holds."""
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable):
        # The worktree would get a second work name, and then a second reservation.
        raise StateRefused(f"Cannot read the reservations of {root}: board unavailable ({board.reason})")
    return _reservations_held_in(root, board)


def _reservations_held_in(root: Path, board: berth_board.Board) -> tuple[berth_board.Reservation, ...]:
    here = root.resolve()
    return tuple(entry for entry in board.reservations()
                 if entry.holder_worktree_root.resolve() == here and entry.lifecycle != "released")


def _phase_target(root: Path, phase: OpenPhase, recorded: str) -> str:
    """The branch that this phase merges into, or empty when no source names one.

    The recorded reservation names it, also after its release. Then the reservations that this worktree holds
    name it when they agree. A phase with no reservation uses the claim target of its production.
    The text is empty when the board is not available: a reservation can name another branch.
    """
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable):
        return ""
    for entries in (_reservations_named(recorded, board), _reservations_held_in(root, board)):
        if len(targets := {entry.target for entry in entries}) == 1:
            return targets.pop()
    return _production_target(root, phase.directory)


def _recorded_target(root: Path, directory: Path, recorded: str, board: berth_board.Board) -> str:
    """The branch that the recorded reservation names, or the claim target of the unit's production.

    `root` can be a surviving checkout of other work, so the reservations that it holds name no target here.
    """
    for entry in _reservations_named(recorded, board):
        return entry.target
    return _production_target(root, directory)


def _reservations_named(reservation: str, board: berth_board.Board) -> tuple[berth_board.Reservation, ...]:
    return tuple(entry for entry in board.reservations() if entry.reservation_id == reservation)


def _production_target(root: Path, directory: Path) -> str:
    record = staff.snapshot()
    try:
        unit = _run_unit(run_directory(directory), record)
    except StateRefused:
        return ""
    return "".join(_claim_target(root, unit, record)[1:])


def _worktree_work_name(phase: OpenPhase) -> str:
    """List 3085: keep the work name of the one reservation the phase's own worktree already holds.

    Only a phase with its own worktree file qualifies: the unit folder can hold the work of other phases.
    A name that a sibling phase stores is not this phase's.
    """
    from scripts.berth import work_name

    if phase_worktree_override(phase.directory) is None:
        return ""
    result = _git_common_directory(phase.worktree.root)
    if result.returncode != 0:
        return ""
    try:
        identities = _object(_object(cast(object, json.loads(
            (Path(result.stdout.strip()) / LEDGER_DIRECTORY / SESSION_MAP_FILE).read_text(encoding="utf-8")))).get("identities"))
    except (OSError, UnicodeError, ValueError):
        return ""
    siblings = {work_name.read_work_name(each) for each in phase.directory.parent.iterdir()
                if each.is_dir() and each != phase.directory}
    # A bare session key names no work. The board is read last: only a mapped work name needs it.
    mapped = {key: reservation[0] for key in identities
              if key not in siblings and work_name.legacy_session_id(key) != key
              and (reservation := _mapped_reservation(identities, key)) is not None}
    if not mapped:
        return ""
    held = {entry.reservation_id for entry in _worktree_reservations(phase.worktree.root)}
    if len(held) != 1:
        return ""
    keys = [key for key, reservation in mapped.items() if reservation in held]
    # A work name with a start time comes first.
    named = [key for key in keys if work_name.has_start_time(key)] or keys
    return named[0] if len(named) == 1 else ""


def _print_default_order(root: Path, scopes: list[str], answer: CheckAnswer) -> None:
    """Tell the unit director of each order that this check or claim recorded without a request."""
    if orders := default_orders(root, scopes, answered=answer.answered, after=answer.after):
        print(default_order_notice(
            orders, "Continue your work. Decide the order if this is wrong. "
            + "Use `cargo-berth claim --reservation`, with `--replace` for an order after a holder.",
            prefix="phase reservation:"))


def _record_active_command(args: argparse.Namespace) -> int:
    session_dir = Path(cast(str, args.session_dir))
    directory = phase_directory(session_dir, cast(str, args.phase))
    if not (directory / STATE_FILE).is_file() and not (session_dir / STATE_FILE).is_file():
        print("phase reservation: no state; nothing to record")
        return 0
    with phase_lock(directory):
        return _record_active_from_changes_locked(session_dir, directory, Path(cast(str, args.repo)))


def _record_active_from_changes_locked(session_dir: Path, directory: Path, requested: Path) -> int:
    """Read the checkout, check berth, and write Active under the phase lock."""
    phases = open_phases(session_dir)
    phase = next((open_phase for open_phase in phases if open_phase.directory == directory), None)
    state = read_state(phase.directory) if phase is not None else {}
    recorded = _recorded(state)
    if phase is None or (_string(state.get("kind")) != AWAITING_FIRST_TOUCH and not recorded):
        print(f"phase reservation: {_string(state.get('kind')) or 'no state'}; nothing to record")
        return 0
    root = repository_root(requested)
    if root is not None and isinstance(attribute([phase], [], root), NoOpenPhaseHere):
        print("phase reservation: no open phase in this worktree; nothing to record")
        return 0
    status = lifecycle(root, recorded) if recorded and root is not None else ""
    if recorded and status in (ACTIVE, "outstanding", ""):
        # A board that cannot be read leaves the record to drift, which names the failure.
        print(f"phase reservation: Active, reservation {recorded} is {status or 'unread'} on the board")
        if status != ACTIVE:
            return 0
    baseline_file = phase.directory / BASELINE_FILE
    baseline = baseline_file.read_text(encoding="utf-8").strip() if baseline_file.is_file() else ""
    if not baseline and status == ACTIVE:
        baseline = _string(_object(state.get("active_phase_reservation")).get("phase_start_head"))
    if root is None or not baseline:
        raise SystemExit("phase reservation: no repository or no phase baseline to compare against")
    # Paths a sibling phase owns, or no phase owns, are that phase's or the director's to answer.
    # The working changes are the phase's own, so only commits since the baseline need the target.
    target = _phase_target(root, phase, recorded) if commit_id(root, "HEAD") != baseline else ""
    attribution = attribute(phases, changed_since_baseline(root, baseline, target=target), root)
    if isinstance(attribution, NoOpenPhaseHere):
        print("phase reservation: no open phase in this worktree; nothing to record")
        return 0
    scopes = attribution.by_phase.get(phase, [])
    stale = f"reservation {recorded} is {status} on the board"
    if not scopes:
        if status == ACTIVE:
            return 0
        every = attribute(phases, changed_since_baseline(root, baseline), root) if target else attribution
        reason = ("the merge target already has every change of this phase to its paths since its baseline"
                  if isinstance(every, Attribution) and every.by_phase.get(phase)
                  else "nothing of this phase changed since its baseline")
        if recorded:
            print(f"phase reservation: {stale}, and {reason}", file=sys.stderr)
            return 1
        print(f"phase reservation: {reason}; still awaiting first touch")
        return 0
    session_id = staff.caller_identity()
    if os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1":
        answer = phase_check(root, scopes, session_id, phase)
    else:
        answer = check(root, scopes, _require_work_name(session_dir, session_id, phase.phase))
    _print_default_order(root, scopes, answer)
    if answer.status != CLEAR or answer.acquisition is None:
        print(f"phase reservation: cargo-berth check answered {answer.status}: {answer.message}", file=sys.stderr)
        return 1
    acquisition = _record_own_acquisition_locked(answer, root, phases, session_id, phase)
    if acquisition is _UnownedAcquisition.UNMAPPED:
        message = _unmapped_message(answer.acquisition)
        if recorded:
            print(f"{message}; {stale}", file=sys.stderr)
            return 1
        print(message)
        return 0
    if not isinstance(acquisition, Acquisition) or (acquisition.reservation_id == recorded and status != ACTIVE):
        if recorded:
            print(f"phase reservation: {stale}, and no live reservation of this phase replaces it", file=sys.stderr)
            return 1
        print("phase reservation: a sibling phase's reservation holds every changed path; still awaiting first touch")
        return 0
    print(f"phase reservation: Active, reservation {acquisition.reservation_id}"
          + (f"; {stale}" if recorded and recorded != acquisition.reservation_id else ""))
    return 0


type ClaimOrder = dict[str, Literal["--before", "--after"]]


def _skip_claim(order: ClaimOrder, reason: str) -> int:
    if order:
        print(f"phase reservation: the order was not recorded because {reason}", file=sys.stderr)
        return 1
    print(f"phase reservation: {reason}")
    return 0


def _claim_command(args: argparse.Namespace) -> int:
    """Choose the checkout and claim the phase's listed files before dispatch.

    A launch uses the recorded checkout if the phase has one.
    The first edit claims any paths listed as directories.
    """
    from scripts.berth import work_name

    before = cast(list[str], args.before)
    after = cast(list[str], args.after)
    if conflicts := set(before).intersection(after):
        print(f"phase reservation: both --before and --after name {', '.join(sorted(conflicts))}", file=sys.stderr)
        return 2
    order: ClaimOrder = {holder: "--before" for holder in before}
    order.update({holder: "--after" for holder in after})
    session_dir = Path(cast(str, args.session_dir))
    directory = phase_directory(session_dir, cast(str, args.phase))
    repo_argument = cast(str | None, args.repo)
    launch_cwd = cast(str | None, args.launch_cwd)
    start_argument = repo_argument if repo_argument is not None else launch_cwd
    start = Path(start_argument) if start_argument is not None else WORKING_DIRECTORY
    try:
        work_name.require_native_session(staff.caller_identity())
        unit, home_path = _phase_run_home(directory)
        home = _PhaseRunHome(unit, home_path.resolve())
        _require_model_worktree(home.root, home.unit, fix=MOVE_UNIT_HOME)
        requested = repository_root(start)
        if requested is not None or _has_recorded_checkout(directory):
            with phase_lock(directory):
                root = _record_claim_checkout(directory, requested.resolve() if requested is not None else None, home,
                                              repo_argument=repo_argument, launch=launch_cwd is not None)
                if root is not None:
                    return _claim_files_locked(session_dir, directory, root, order)
        if start.resolve().is_relative_to(copy_record.worktree_root()):
            raise StateRefused(f"{start}: Git cannot read this path inside the worktree model")
        if repo_argument is not None:
            raise StateRefused(f"{repo_argument}: --repo does not name a Git checkout")
        if launch_cwd is not None:
            raise StateRefused(f"{launch_cwd}: --launch-cwd does not name a Git checkout")
    except (ValueError, OSError) as refused:
        print(f"phase_reservation: {refused}", file=sys.stderr)
        return 2
    return _skip_claim(order, "no repository or no files to claim; still awaiting first touch")


def _work_name_history_directory() -> Path:
    record = staff.record_path()
    return record.with_name(record.name + "-berth-work")


def _unit_work_names(unit: staff.StaffRow) -> Path:
    """Locate the unit's name history beside the staff record."""
    member = sha256(unit.id.encode("utf-8")).hexdigest()
    return _work_name_history_directory() / (member + ".json")


def _allocated_work_names(path: Path) -> set[str]:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()
    if not isinstance(value, list) or not all(isinstance(name, str) for name in cast(list[object], value)):
        raise StateRefused(f"{path}: invalid cargo-berth name history")
    return set(cast(list[str], value))


def _forget_released_work_name(directory: Path, owner: staff.StaffRow | None = None) -> None:
    """Remove a released name from the unit's list of allocated names."""
    from scripts.berth import work_name

    name = work_name.read_work_name(directory)
    if not name or not _work_name_history_directory().is_dir():
        return
    if owner is None:
        run = run_directory(directory)
        try:
            record = staff.snapshot()
        except staff.StaffUnreadable:
            if work_name.has_start_time(name):
                raise
            return
        recorded = unit_runs.recorded_run_owner(unit_runs.read_run_fields(run), record)
        if isinstance(recorded, staff.StaffRow):
            owner = recorded
        elif isinstance(recorded, unit_runs.RunOwnerUnrecorded):
            owners = [row for row in record.rows if isinstance(row.run, staff.OpenRun) and row.run.path == run]
            if len(owners) == 1:
                owner = owners[0]
    if owner is None:
        return
    history = _unit_work_names(owner)
    if not history.parent.is_dir():
        return
    with history.with_suffix(".lock").open("a") as lock:
        worker_lifecycle.acquire_flock(lock)
        used = _allocated_work_names(history)
        if name in used:
            used.remove(name)
            write_text_atomic(history, json.dumps(sorted(used)) + "\n")


def _open_legacy_session(phase: OpenPhase, unit: staff.StaffRow, instances: dict[str, str]) -> str:
    """Read the old work group in this run and checkout."""
    from scripts.berth import work_name

    run = run_directory(phase.directory)
    root = phase.worktree.root.resolve()
    binding = _phase_owner_binding(unit, run)
    base = binding["work"]["base_key"] if binding is not None else unit.current_session
    home = Path(binding["work"]["home"]) if binding is not None else None
    if home is None and not isinstance(unit.worktree, staff.WorktreeUnfilled):
        home = unit.worktree.path
    has_recorder = (run / recorder_state.STATE_FILENAME).is_file()
    for sibling in _handoff_phases(run, instances):
        if sibling == phase.directory:
            continue
        _, state = _read_located_phase_state(sibling)
        holds_reservation = _string(state.get("kind")) in HOLDS_RESERVATION
        if has_recorder and phase_name(sibling) not in instances and not holds_reservation:
            continue
        checkout = phase_worktree_override(sibling) or home
        if checkout is None or checkout.resolve() != root:
            continue
        try:
            name = read_phase_work_name(sibling, base, root=root)
        except _AmbiguousLegacyMapping:
            continue
        if not (session := work_name.legacy_session_id(name)):
            continue
        if holds_reservation or (state and work_name.read_work_name(sibling)) or session_reservation(root, name) is not None:
            return session
    return ""


def _start_work_name(phase: OpenPhase, *, owner: staff.StaffRow | None = None, session_id: str = "") -> str:
    """Save the work name before any cargo-berth call."""
    from scripts.berth import work_name

    directory = phase.directory
    run = run_directory(directory)
    if saved := work_name.read_work_name(directory):
        return saved
    identity = session_id or staff.caller_identity()
    if _string(read_state(directory).get("kind")) in HOLDS_RESERVATION:
        return read_phase_work_name(directory, identity, root=phase.worktree.root)
    unit = owner if owner is not None else _run_unit(run, staff.snapshot())
    instances = _open_phase_instances(run)
    instance = instances.get(phase_name(directory))
    bound = os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1"
    if bound:
        _ = phase_berth_session(run, identity)
    if instance and (saved := work_name.read_work_name(_instance_name_directory(directory, instance))):
        write_text_atomic(directory / work_name.WORK_NAME_FILE, saved + "\n")
        return saved
    if bound:
        _ = phase_berth_session(run, identity, phase_name(directory))
    elif (legacy := read_phase_work_name(directory, identity)) and session_reservation(phase.worktree.root, legacy):
        return legacy
    elif held := _worktree_work_name(phase):
        if instance:
            _save_instance_name(directory, instance, held)
        write_text_atomic(directory / work_name.WORK_NAME_FILE, held + "\n")
        return held
    started = next((entry.get("started_at") for entry in recorder_state.read_open_phases(run)
                    if phase_directory_name(_string(entry.get("id"))) == phase.phase), None)
    start = (datetime.fromtimestamp(started, timezone.utc)
             if isinstance(started, (int, float)) else datetime.now(timezone.utc))
    history = _unit_work_names(unit)
    history.parent.mkdir(mode=0o700, exist_ok=True)
    with history.with_suffix(".lock").open("a") as lock:
        worker_lifecycle.acquire_flock(lock)
        used = _allocated_work_names(history)
        used.update(work_name.read_work_name(each) for each in directory.parent.iterdir() if each.is_dir())
        used.discard("")
        legacy_session = _open_legacy_session(phase, unit, instances)
        name = work_name.make_work_name(unit.name, start, used, legacy_session=legacy_session,
                                        work_id=instance or phase.phase)
        used.add(name)
        write_text_atomic(history, json.dumps(sorted(used)) + "\n")
        if instance:
            _save_instance_name(directory, instance, name)
        write_text_atomic(directory / work_name.WORK_NAME_FILE, name + "\n")
        return name


def _uses_explicit_claim(phase: OpenPhase, key: str, owner: staff.StaffRow | None) -> bool:
    """Keep the claim path for newly allocated names of either form."""
    from scripts.berth import work_name

    if work_name.has_start_time(key):
        return True
    session = work_name.legacy_session_id(key)
    if not session or session == key or work_name.read_work_name(phase.directory) != key:
        return False
    unit = owner if owner is not None else _run_unit(run_directory(phase.directory), staff.snapshot())
    return key in _allocated_work_names(_unit_work_names(unit))


def _parent_merge_branch(root: Path, lines: list[str]) -> str:
    """The branch of a parent that merges the units of this child production.

    The text is empty for a style production, and when "Branch point" names no local branch.
    """
    from scripts.production.production_doc import FieldPresent, cell_value, optional_field

    if optional_field(lines, "Kind") == FieldPresent("style"):
        return ""
    branch_point = optional_field(lines, "Branch point")
    branch = cell_value(branch_point.text).removeprefix("refs/heads/") if isinstance(branch_point, FieldPresent) else ""
    if not branch:
        return ""
    local = subprocess.run(["git", "-C", str(root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                           capture_output=True, check=False, stdin=subprocess.DEVNULL)
    return "" if local.returncode else branch


def _claim_target(root: Path, unit: staff.StaffRow, record: staff.StaffSnapshot) -> list[str]:
    """The Berth arguments that name the branch that receives the unit's work, or none when Berth selects it."""
    from scripts.production import production_doc, session_staff

    if isinstance(unit.parent, staff.StaffRoot):
        return []
    production = record.parent_of(unit)
    if production is None or not isinstance(production.doc, (staff.LiveDoc, staff.WrappedDoc)):
        return []
    try:
        document = production.doc.path.resolve(strict=True)
        lines = document.read_text(encoding="utf-8").splitlines()
        merge = session_staff.production_merge_git(document, lines)
        edited = _git_common_directory(root)
        target = _git_common_directory(merge.folder)
        if not (edited.returncode or target.returncode) and edited.stdout == target.stdout:
            return ["--target", _parent_merge_branch(root, lines) or merge.branch]
    except (OSError, ValueError, production_doc.Refusal):
        pass
    return []


def _order_arguments(unit: str, phase: str, order: ClaimOrder) -> list[str]:
    flags = [argument for holder, flag in order.items() for argument in (flag, holder)]
    first = [holder for holder, flag in order.items() if flag == "--before"]
    last = [holder for holder, flag in order.items() if flag == "--after"]
    clauses = [f"before {', '.join(first)}"] if first else []
    if last:
        clauses.append(f"after {', '.join(last)}")
    why = f"{unit} phase {phase} integrates {' and '.join(clauses)}."
    return [*flags, "--overlap-why", why]


def _active_order_help(phase: OpenPhase, reservation: str, order: ClaimOrder) -> str:
    if not reservation:
        return ""
    unit = _run_unit(run_directory(phase.directory), staff.snapshot())
    entries = _phase_files(phase)
    files = _file_arguments([entry for entry in entries if not entry.endswith("/")])
    command = shlex.join(["cargo-berth", "claim", "--reservation", reservation,
                          *_order_arguments(unit.name, phase.phase, order), *(files or ["PATH"])])
    hint = ""
    if not files:
        hint = " Replace PATH with the overlapping file."
    elif any(entry.endswith("/") for entry in entries):
        hint = " Add the overlapping file if the command does not name it."
    return (f".\nRun this command in the phase worker's session from the phase checkout at {phase.worktree.root}."
            + f" The director session gets session_worktree_mismatch.{hint}\n{command}")


def _claim_work(phase: OpenPhase, scopes: list[str], session_id: str, *,
                owner: staff.StaffRow | None = None, order: ClaimOrder | None = None,
                may_order: bool = True) -> CheckAnswer:
    """Claim the scopes. When other holders overlap, record this work after each holder that `order` does not name.

    `after` of the answer names the holders that `order` does not name.
    Without `may_order`, an overlap records no claim and no order, and the answer is ORDER_NEEDED with the holders.
    """
    root = phase.worktree.root
    run = run_directory(phase.directory)
    key = _require_work_name(run, session_id, phase.phase)
    if held := _held_acquisition(root, phase, key):
        if order:
            return CheckAnswer("claim_refused", "the order was not recorded because the phase already holds its reservation"
                               + _active_order_help(phase, held.reservation_id, order), None)
        return CheckAnswer(CLEAR, "the phase already holds its reservation", held)
    if not _uses_explicit_claim(phase, key, owner):
        if order:
            return CheckAnswer("claim_refused", "the order was not recorded because the phase uses a legacy check", None)
        return check(root, scopes, key)
    baseline = read_baseline_file(phase.directory / BASELINE_FILE)
    if not baseline:
        if order:
            return CheckAnswer("claim_refused", "the order was not recorded because the phase has no baseline", None)
        return _check_berth(root, _file_arguments(scopes), key)
    record = staff.snapshot()
    unit = owner if owner is not None else _run_unit(run, record)
    target = _claim_target(root, unit, record)
    command = ["cargo-berth", "claim", *target, "--head", baseline, *_file_arguments(scopes), "--json"]
    answer, data = _run_claim(root, key, baseline, command)
    if order and answer.acquisition is not None:
        print("phase reservation: no holder overlaps, so no order was recorded")
    if answer.status != "answered" and not (order and answer.status == "blocked_by_overlap"):
        return answer
    blockers = data.get("blockers")
    if not isinstance(blockers, list) or not blockers:
        return CheckAnswer("malformed", "cargo-berth claim did not name any overlapping holders", None)
    try:
        holders = tuple(dict.fromkeys(berth_claim_id(value, "cargo-berth claim") for value in cast(list[object], blockers)))
    except StateRefused as error:
        return CheckAnswer("malformed", str(error), None)
    if not may_order:
        return CheckAnswer(ORDER_NEEDED, f"Overlapping holders are {', '.join(holders)}.", None)
    requested: ClaimOrder = order or {}
    if missing := set(requested).difference(holders):
        return CheckAnswer("claim_refused", f"The order names nonholders {', '.join(sorted(missing))}. "
                           + f"Overlapping holders are {', '.join(holders)}.", None)
    resolved: ClaimOrder = {holder: requested[holder] if holder in requested else "--after" for holder in holders}
    retry = [*command[:-1], *_order_arguments(unit.name, phase.phase, resolved), "--json"]
    answer, refused = _run_claim(root, key, baseline, retry)
    if order and answer.status in FAILS_OPEN:
        return answer
    if answer.acquisition is not None:
        return answer._replace(after=tuple(holder for holder in holders if holder not in requested))
    recovery = _claim_retry_recovery(root, key, retry, answer.status, refused, _string(data.get("reservation_id")))
    message = "" if recovery and answer.status == "contradicts_live_ordering" else answer.message.rstrip().rstrip(".")
    detail = f" {message}." if message else ""
    return CheckAnswer("claim_refused", f"cargo-berth returned {answer.status}.{detail} "
                       + f"Overlapping holders are {', '.join(holders)}.{recovery}", None)


def _claim_retry_recovery(root: Path, key: str, retry: list[str], status: str, data: dict[str, object], held: str) -> str:
    """Give the recovery that matches the engine's refusal."""
    prefix = f"cd {shlex.quote(str(root))} && {SESSION_ENVIRONMENT}={shlex.quote(key)} "
    if status == "contradicts_live_ordering":
        contradicted = data.get("contradicted")
        if isinstance(contradicted, list):
            edges: list[str] = []
            for entry in cast(list[object], contradicted):
                row = _object(entry)
                edge, holder, reservation = (_string(row.get(field)) for field in ("edge_id", "holder", "reservation_id"))
                if edge and holder and reservation:
                    edges.append(f"Edge {edge} joins holder {holder} and reservation {reservation}.")
            if edges:
                command = shlex.join([*retry[:-1], "--replace", "--json"])
                return (f" Tell your showrunner. Run this only on its word: `{prefix}{command}`."
                        + " Use this command only if the earlier order must change."
                        + f" {' '.join(edges)}")
    if status == "ordering_cycle":
        repair = "cargo-berth init --repair-ordering-cycle --json"
        return (f" Tell your showrunner. Run this only on its word: `{prefix}{repair}`."
                + " Use this command only if the ledger already contains this cycle."
                + " If the ledger is acyclic, agree on a different order with the holders.")
    if status == "reservation_limit_reached":
        return _claim_limit_recovery(root, key, held, prefix)
    return ""


def _claim_limit_recovery(root: Path, key: str, held: str, prefix: str) -> str:
    """Find the nonterminal reservations for the acting run in this checkout."""
    board = berth_board.read_board(root)
    live = {} if isinstance(board, berth_board.BoardUnavailable) else {
        row.reservation_id: row.lifecycle for row in board.reservations()
        if row.holder_worktree_root == root and row.lifecycle in (ACTIVE, "outstanding")}
    candidates = set(live)
    if held:
        candidates.add(held)
    runs = _reservation_claim_runs(root, candidates) if candidates else {}
    mapped = session_reservation(root, key) if not held else None
    run = runs.get(held) or (mapped[1] if mapped is not None else "")
    own = sorted(reservation for reservation in live if (run and runs.get(reservation) == run) or reservation == held)
    if held and isinstance(board, berth_board.BoardUnavailable):
        own = [held]
    if not own:
        return " Berth identified no reservation for this work. Ask the unit director to finish a reservation."
    release = next((reservation for reservation in own if live.get(reservation) == ACTIVE), own[0])
    command = shlex.join(["cargo-berth", "release", release, "--json"])
    return (f" This work holds {', '.join(own)}. When the checkpoint is ready, run `{prefix}{command}`."
            + " Integrate the checkpoint to free a reservation slot.")


def _run_claim(root: Path, key: str, baseline: str, command: list[str]) -> tuple[CheckAnswer, dict[str, object]]:
    """Read the claim result and its structured claim data."""
    try:
        result = subprocess.run(command, cwd=root, env={**os.environ, SESSION_ENVIRONMENT: key},
                                capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
                                timeout=CHECK_TIMEOUT_SECONDS)
    except FileNotFoundError:
        return CheckAnswer("not_installed", "the cargo-berth binary is not on PATH", None), {}
    except subprocess.TimeoutExpired:
        return CheckAnswer("timed_out", f"cargo-berth claim did not answer within {CHECK_TIMEOUT_SECONDS} seconds", None), {}
    try:
        envelope = _object(cast(object, json.loads(result.stdout)))
    except ValueError:
        return CheckAnswer("malformed", result.stderr.strip() or "cargo-berth claim printed no JSON envelope", None), {}
    alerts.keep(envelope)
    status, message = _string(envelope.get("status")), _answer_message(envelope)
    payload = _object(envelope.get("payload"))
    data = _object(payload.get("data")) if payload.get("kind") == "claim" else {}
    if status == "blocked_by_overlap" and data.get("status") == "blocked":
        # Only an answered claim lists the holders in the claim payload's blockers field.
        data["blockers"] = envelope.get("blocked_by")
    if status != "claimed" or result.returncode:
        if status == "answered" and (result.returncode or not data):
            return CheckAnswer("malformed", message or "cargo-berth claim did not report its answer", None), {}
        return CheckAnswer(status or "malformed", message, None), data
    reservation, coordination_run = _string(data.get("reservation_id")), _string(data.get("coordination_run_id"))
    if not reservation or not coordination_run:
        return CheckAnswer("malformed", "cargo-berth claim did not identify the reservation and run", None), {}
    mapping = _string(_object(data.get("session_mapping_publication")).get("status"))
    if mapping not in ("published", LEFT_UNMAPPED) and session_reservation(root, key) != (reservation, coordination_run):
        return CheckAnswer("unmapped", f"cargo-berth did not publish the mapping for {reservation}", None), {}
    return CheckAnswer(CLEAR, message, Acquisition(reservation, coordination_run, baseline), mapping), {}


def _refuse_pending_release(directory: Path) -> None:
    if (directory / RELEASED_FILE).is_file() and (directory / STATE_FILE).is_file():
        raise StateRefused(f"{directory}: confirm the pending release before editing")


def _finish_pending_edit(root: Path, phase: OpenPhase, session_id: str) -> CheckAnswer | None:
    """Prepare the ad hoc record for a claim when Berth proves its pending release. An active reservation keeps the record.

    The files stay in the list, so the next release also checks the files of the ended reservation.
    An answer means that Berth cannot read its ledger, so the edit must claim nothing."""
    from scripts.berth import work_name

    directory = phase.directory
    state = read_state(directory)
    if state.get("kind") != PENDING:
        return None
    pending = _pending_release_record(directory / STATE_FILE, state)
    if not isinstance(pending, PendingPhaseRelease):
        return None
    reservation = pending.reservation_id
    answer = _berth(root, "board", "--reservation", reservation)
    data = _object(_object(answer.get("payload")).get("data"))
    status = _string(_object(data.get("lifecycle")).get("status")) or _string(data.get("status"))
    if status == ACTIVE:
        return None
    if status not in RELEASED_LIFECYCLES | CHECKPOINT_RECORDED | {UNKNOWN_RESERVATION}:
        message = _string(answer.get("message"))
        if (unread := _string(answer.get("status"))) in FAILS_OPEN:
            return CheckAnswer(unread, message, None)
        raise StateRefused(f"{directory}: Berth did not confirm the release of {reservation} at "
                           + f"{pending.checkpoint_commit}: {message or status or 'no confirmation'}")
    mapped = session_reservation(root, _require_work_name(run_directory(directory), session_id, phase.phase))
    if (mapped is not None and mapped[0] != reservation
            and _string(_lifecycle(root, mapped[0]).get("status")) == ACTIVE):
        # An earlier edit claimed this reservation, but the record did not name it.
        start = _string(_object(state.get(PENDING_FIELD)).get("phase_start_head"))
        _write_active(directory, phase.phase, Acquisition(*mapped, start))
        return None
    _write_fresh_baselines(directory, root)
    _forget_released_work_name(directory)
    _write_state(directory, {"kind": AWAITING_FIRST_TOUCH, "phase": phase.phase})
    (directory / work_name.WORK_NAME_FILE).unlink(missing_ok=True)
    return None


def verify_adhoc_edit(run: Path, root: Path) -> None:
    """Raise the refusal of `check_adhoc_edit` that needs no claim."""
    _refuse_pending_release(_adhoc_edit_phase(run, root).directory)


def check_adhoc_edit(run: Path, root: Path, scopes: list[str], session_id: str, *,
                     owner: staff.StaffRow | None = None, may_order: bool = True) -> CheckAnswer:
    """Claim the first edit in a folder with no open work."""
    from scripts.berth import work_name

    phase = _adhoc_edit_phase(run, root)
    with phase_lock(phase.directory):
        _refuse_pending_release(phase.directory)
        if (unavailable := _finish_pending_edit(root, phase, session_id)) is not None:
            return unavailable
        marker = phase.directory / RELEASED_FILE
        if marker.is_file():
            (phase.directory / work_name.WORK_NAME_FILE).unlink(missing_ok=True)
            marker.unlink()
        if not read_state(phase.directory):
            (phase.directory / FILES_FILE).unlink(missing_ok=True)
            write_text_atomic(phase.directory / WORKTREE_FILE, str(phase.worktree.root) + "\n")
            try:
                _write_fresh_baselines(phase.directory, root)
            except StateRefused:
                # An unborn branch has no baseline for a claim. Check under the new work name.
                head = subprocess.run(["git", "-C", str(root), "symbolic-ref", "--quiet", "HEAD"],
                                      capture_output=True, text=True, check=False)
                if head.returncode != 0:
                    raise
                ref = subprocess.run(["git", "-C", str(root), "show-ref", "--exists", head.stdout.strip()],
                                     capture_output=True, check=False)
                if ref.returncode != 2:
                    raise
                _ = _start_work_name(phase, owner=owner, session_id=session_id)
                key = _require_work_name(run, session_id, phase.phase)
                answer = _check_berth(root, _file_arguments(scopes), key)
                if answer.status in FAILS_OPEN:
                    return answer
                raise
            _write_state(phase.directory, {"kind": AWAITING_FIRST_TOUCH, "phase": phase.phase})
        _ = _start_work_name(phase, owner=owner, session_id=session_id)
        # Name the files before the claim. If the caller ends after the claim, the release still knows them.
        earlier = _read_phase_files(phase.directory)
        files = dict.fromkeys([*earlier, *scopes])
        write_text_atomic(phase.directory / FILES_FILE, "\n".join(files) + "\n")
        answer = _claim_work(phase, scopes, session_id, owner=owner, may_order=may_order)
        if answer.status == CLEAR:
            answer = phase_check(root, scopes, session_id, phase, exact=True).with_orders(answer)
        if answer.status == CLEAR:
            _ = _record_own_acquisition_locked(answer, root, [phase], session_id, phase)
        elif earlier:
            write_text_atomic(phase.directory / FILES_FILE, "\n".join(earlier) + "\n")
        else:
            (phase.directory / FILES_FILE).unlink()
        return answer


def _adhoc_edit_phase(run: Path, root: Path) -> OpenPhase:
    root = root.resolve()
    name = EDIT_WORK_PREFIX + sha256(os.fsencode(root)).hexdigest()
    return OpenPhase(name, phase_directory(run, name), KnownPhaseWorktree(root))


def _adhoc_files(directory: Path) -> list[str]:
    files = _read_phase_files(directory)
    if not files:
        raise StateRefused(f"{directory}: the ad hoc file list is empty")
    return files


def _adhoc_files_are_clean(root: Path, directory: Path) -> bool:
    status = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(root), "status", "--porcelain=v1", "-z",
         "--untracked-files=all", "--no-renames", "--", *_adhoc_files(directory)],
        capture_output=True, check=False,
    )
    if status.returncode:
        raise StateRefused(f"{root}: Git cannot check the ad hoc files: {os.fsdecode(status.stderr).strip()}")
    if status.stdout:
        changed = [repr(os.fsdecode(entry[3:])) for entry in status.stdout.split(b"\0") if entry]
        print(f"{root}: ad hoc files have uncommitted changes: {', '.join(changed)}", file=sys.stderr)
        return False
    return True


def _adhoc_commits_are_protected(root: Path, directory: Path, reservation: str, tip: str, checkpoint: str) -> bool:
    """Whether no commit of this branch after `tip` changes the ad hoc files. Merged work does not count."""
    later = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(root), "rev-list", "--first-parent", "--no-merges",
         f"{tip}..{checkpoint}", "--", *_adhoc_files(directory)],
        capture_output=True, text=True, check=False,
    )
    if later.returncode:
        raise StateRefused(f"{root}: Git cannot list the later ad hoc commits: {later.stderr.strip()}")
    if commits := later.stdout.split():
        # Berth moves the tip only from the worktree of the holder.
        command = f"cd {shlex.quote(str(root))} && {shlex.join(['cargo-berth', 'release', reservation])}"
        print(f"{root}: Berth protects {tip}, but later commits change the ad hoc files: "
              + f"{', '.join(commits)}. Run `{command}`. Then retry once.", file=sys.stderr)
        return False
    return True


def _require_adhoc_head(root: Path, checkpoint: str) -> None:
    head = commit_id(root, "HEAD")
    if head != checkpoint:
        raise StateRefused(f"{root}: checkpoint {checkpoint} is not HEAD. Use --commit with HEAD {head}.")


def _report_active_reservations(root: Path) -> None:
    """Name each reservation that this session still holds active in this checkout. Raise OSError when the board is not readable."""
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable):
        if board.ledger_missing:
            return
        raise OSError(board.reason)
    active = [entry for entry in _reservations_held_in(root, board) if entry.lifecycle == ACTIVE]
    if not active:
        return
    claims = _reservation_claims(root, {entry.reservation_id for entry in active})
    caller = staff.caller_identity()
    for entry in active:
        reservation = entry.reservation_id
        claim = claims.get(reservation, {})
        session = _string(_object(claim.get("resolved_session")).get("session_id"))
        if session and session != caller:
            continue
        files = ", ".join(scope.removeprefix("tree:").rstrip("/") + "/" if scope.startswith("tree:")
                          else scope.removeprefix("file:") for scope in entry.scopes)
        note = "" if session else " (its session is not known)"
        command = f"cd {shlex.quote(str(root))} && {shlex.join(['cargo-berth', 'release', reservation])}"
        print(f"reservation {reservation} stays active: {files}{note}. If its work is complete, run `{command}`.")


def release_adhoc_edit(run: Path, root: Path, checkpoint: str) -> str:
    """Release the unit's ad hoc work at the checkpoint in this checkout, and remove its folder."""
    def read_board(reservation: str) -> tuple[dict[str, object], str]:
        answer = _berth(root, "board", "--reservation", reservation)
        data = _object(_object(answer.get("payload")).get("data"))
        return _object(data.get("lifecycle")), _string(answer.get("message"))

    phase = _adhoc_edit_phase(run, root)
    path = phase.directory / STATE_FILE
    if not phase.directory.is_dir():
        return ""
    with phase_lock(phase.directory):
        try:
            state = _object(_read_release_state(path))
        except FileNotFoundError:
            return ""
        if phase_worktree_override(phase.directory) != phase.worktree.root or _state_phase(state) != phase.phase:
            raise StateRefused(f"{path}: the ad hoc edit record names different work")
        checkpoint = commit_id(root, checkpoint)
        kind = state.get("kind")
        key = _require_work_name(run, staff.caller_identity(), phase.phase)
        if kind in BOARD_STATES.values():
            if (held := _held_acquisition(root, phase, key)) is None:
                if session_reservation(root, key) is not None:
                    raise StateRefused(f"{path}: cannot confirm the ad hoc reservation")
                # A refused claim can leave the files of an earlier reservation.
                if _read_phase_files(phase.directory) and not _adhoc_files_are_clean(root, phase.directory):
                    return ""
                _forget_released_work_name(phase.directory)
                _remove_released_edit(phase.directory)
                return ""
            state = _active_state(phase.phase, held)
            kind = ACTIVE
        fields = _object(state.get("active_phase_reservation" if kind == ACTIVE else PENDING_FIELD))
        reservation = _string(fields.get("reservation_id"))
        if not reservation or kind not in (ACTIVE, PENDING):
            raise StateRefused(f"{path}: the ad hoc reservation is unavailable")
        board, detail = read_board(reservation)
        # Berth removes the session mapping when it releases the reservation.
        released = board.get("status") in RELEASED_LIFECYCLES
        if not released:
            _require_adhoc_head(root, checkpoint)
            if board.get("status") == "outstanding":
                # Berth keeps the reservation open and protects the work at its tip until the merge.
                tip = _string(board.get("protected_tip"))
                if not tip:
                    raise StateRefused(f"{path}: Berth has no commit for reservation {reservation}")
                if not _is_ancestor(root, tip, checkpoint):
                    raise StateRefused(f"{path}: Berth protects {tip}, which HEAD does not contain")
                if not _adhoc_files_are_clean(root, phase.directory):
                    return ""
                _require_adhoc_head(root, checkpoint)
                if not _adhoc_commits_are_protected(root, phase.directory, reservation, tip, checkpoint):
                    return ""
                released = True
        if released:
            _forget_released_work_name(phase.directory)
            _remove_released_edit(phase.directory)
            return reservation
        if kind == ACTIVE:
            _validate_acquisition_fields(path, fields)
            if session_reservation(root, key) != (reservation, fields["coordination_run_id"]):
                raise StateRefused(f"{path}: the ad hoc reservation mapping changed")
            if not _adhoc_files_are_clean(root, phase.directory):
                return ""
            pending = {**fields, "checkpoint_commit": checkpoint}
            pending_state: dict[str, object] = {"kind": PENDING, PENDING_FIELD: pending}
            _write_state(phase.directory, pending_state)
            state = pending_state
        pending_release = _pending_release_record(path, state)
        if not isinstance(pending_release, PendingPhaseRelease) or pending_release.ticket:
            raise StateRefused(f"{path}: the pending release names different work")
        saved = pending_release.checkpoint_commit
        if saved != checkpoint and not _is_ancestor(root, saved, checkpoint):
            raise StateRefused(f"{path}: HEAD {checkpoint} does not contain the saved checkpoint {saved}")
        if kind == ACTIVE and board.get("status") == ACTIVE:
            # Berth can release the reservation while we write the pending record.
            board, detail = read_board(reservation)
        if board.get("status") == ACTIVE:
            if kind == ACTIVE:
                _require_adhoc_head(root, checkpoint)
            if session_reservation(root, key) != (reservation, fields.get("coordination_run_id")):
                raise StateRefused(f"{path}: the ad hoc reservation mapping changed")
            if kind == PENDING and not _adhoc_files_are_clean(root, phase.directory):
                return ""
            answer = _berth(root, "release", reservation, session_key=key)
            board, detail = read_board(reservation)
            release_message = _string(answer.get("message"))
            if release_message:
                detail = f"{release_message}. {detail}" if detail and not board else release_message
        if board.get("status") not in RELEASED_LIFECYCLES and not _checkpoint_matches(root, board, saved, checkpoint):
            raise StateRefused(f"{path}: Berth did not confirm the release of {reservation} at {checkpoint}: "
                               + (detail or "no confirmation"))
        _forget_released_work_name(phase.directory)
        _remove_released_edit(phase.directory)
        return reservation


def _claim_files_locked(session_dir: Path, directory: Path, root: Path, order: ClaimOrder) -> int:
    """Check the phase's listed files while the checkout is locked."""
    phases = open_phases(session_dir)
    phase = next((open_phase for open_phase in phases if open_phase.directory == directory), None)
    state = read_state(phase.directory) if phase is not None else {}
    kind = _string(state.get("kind"))
    if order and kind != AWAITING_FIRST_TOUCH:
        reason = f"the phase has state {kind or 'unknown'}"
        if kind == ACTIVE and phase is not None:
            reason += _active_order_help(phase, _recorded(state), order)
        return _skip_claim(order, reason)
    if phase is not None and kind in HOLDS_RESERVATION:
        _ = _require_work_name(session_dir, staff.caller_identity(), phase.phase)
    if phase is not None and kind not in HOLDS_RESERVATION:
        _ = _start_work_name(phase)
    if phase is None or kind != AWAITING_FIRST_TOUCH:
        print(f"phase reservation: {kind or 'no state'}; nothing to claim")
        return 0
    scopes = [entry for entry in _phase_files(phase) if not entry.endswith("/")]
    if not scopes:
        return _skip_claim(order, "no repository or no files to claim; still awaiting first touch")
    session_id = staff.caller_identity()
    answer = _claim_work(phase, scopes, session_id, order=order)
    _print_default_order(root, scopes, answer)
    if answer.status in FAILS_OPEN:
        return _skip_claim(order, f"cargo-berth claim answered {answer.status}; still awaiting first touch")
    if answer.status != CLEAR:
        print(f"phase reservation: cargo-berth claim answered {answer.status}: {answer.message}", file=sys.stderr)
        return 1
    acquisition = _record_own_acquisition_locked(answer, root, phases, session_id, phase)
    if acquisition is _UnownedAcquisition.UNMAPPED and answer.acquisition is not None:
        print(_unmapped_message(answer.acquisition))
        return 0
    if not isinstance(acquisition, Acquisition):
        print("phase reservation: a sibling phase's reservation holds every file; still awaiting first touch")
        return 0
    print(f"phase reservation: Active, reservation {acquisition.reservation_id}")
    return 0


def _legacy_mapped_name(root: Path, state: dict[str, object], preferred: str, *, base: str) -> str:
    """Recover the ledger key when an older release used a different legacy name."""
    from scripts.berth import work_name

    fields = _object(state.get(PENDING_FIELD if state.get("kind") == PENDING else "active_phase_reservation"))
    pair = (_string(fields.get("reservation_id")), _string(fields.get("coordination_run_id")))
    if not all(pair):
        return preferred
    repository = _git_common_directory(root)
    if repository.returncode != 0:
        raise StateRefused(f"{root}: Git cannot read the cargo-berth session map location")
    mapping = Path(repository.stdout.strip()) / LEDGER_DIRECTORY / SESSION_MAP_FILE
    try:
        identities = _object(_object(_read_release_state(mapping, record="Berth session map")).get("identities"))
    except FileNotFoundError:
        identities = {}
    matches = [key for key in identities
               if (key == base or work_name.legacy_session_id(key) != key)
               and _mapped_reservation(identities, key) == pair]
    if preferred in matches:
        return preferred
    if len(matches) == 1:
        return matches[0]
    if base in matches:
        return base
    if matches:
        raise _AmbiguousLegacyMapping(f"{mapping}: several keys name reservation {pair[0]}")
    return preferred


def _migration_refused(directory: Path, reason: object) -> None:
    print(f"{directory}: migration refused: {reason}", file=sys.stderr)


def _migrate_checkout_names(root: Path, directories: list[Path], run: Path, base: str, handoff: PhaseHandoff | None,
                            instances: dict[str, str], *, apply: bool) -> bool:
    from scripts.berth import work_name

    bare = session_reservation(root, base)
    if bare is not None:
        board = berth_board.read_board(root)
        if isinstance(board, berth_board.BoardUnavailable):
            raise StateRefused(f"{root}: {board.reason}")
        if not any(entry.reservation_id == bare[0] and entry.lifecycle == ACTIVE
                   and entry.holder_worktree_root == root for entry in board.reservations()):
            bare = None

    unnamed: list[tuple[Path, str, dict[str, object], bool]] = []
    bare_phases: set[Path] = set()
    refused = False
    for directory in directories:
        try:
            if stored := work_name.read_work_name(directory):
                if stored == base:
                    bare_phases.add(directory)
                continue
            previous = _bound_phase(handoff, phase_name(directory)) if handoff is not None else None
            key = previous["key"] if previous is not None else ""
            verified = bool(key)
            _, state = _read_located_phase_state(directory)
            if not verified:
                key = _legacy_mapped_name(root, state, work_name.legacy_work_name(base, phase_name(directory)), base=base)
            if key == base:
                bare_phases.add(directory)
            unnamed.append((directory, key, state, verified))
        except (OSError, ValueError) as error:
            _migration_refused(directory, error)
            refused = True

    ambiguous = len(bare_phases) > 1 or (bare is not None and not bare_phases and len(directories) > 1)
    ambiguity = f"{root}: unresolved legacy mapping for {base!r}; more than one open phase could own it"
    ambiguous_phases: set[Path] = set(bare_phases) if ambiguous else set()
    for directory, key, state, verified in unnamed:
        try:
            mapped = session_reservation(root, key)
            if ambiguous and (key == base or not (verified or mapped is not None)):
                ambiguous_phases.add(directory)
                continue
            if (bare is not None and not (ambiguous or verified or bare_phases or mapped is not None)
                    and state.get("kind") not in HOLDS_RESERVATION):
                key, mapped = base, bare
            if not state and mapped is None:
                continue
            if apply:
                with phase_lock(directory):
                    if work_name.read_work_name(directory) or (directory / RELEASED_FILE).is_file():
                        continue
                    if instance := instances.get(phase_name(directory)):
                        if _open_phase_instances(run).get(phase_name(directory)) != instance:
                            raise StateRefused("the phase instance changed during migration")
                        _save_instance_name(directory, instance, key)
                    write_text_atomic(directory / work_name.WORK_NAME_FILE, key + "\n")
            print(f"{directory / work_name.WORK_NAME_FILE} = {key!r}")
        except (OSError, ValueError) as error:
            _migration_refused(directory, error)
            refused = True
    if ambiguous:
        for directory in sorted(ambiguous_phases or set(directories)):
            _migration_refused(directory, ambiguity)
    return refused or ambiguous


def _migrate_work_names(runs: list[str], *, apply: bool, record: staff.StaffSnapshot) -> int:
    refused = False
    for path in runs:
        try:
            run = Path(path).resolve(strict=True)
            if apply:
                require_installed_code(run)
            owner = _run_unit(run, record)
            binding = _phase_owner_binding(owner, run)
            handoff = binding["work"] if binding is not None else None
            base = handoff["base_key"] if handoff is not None else owner.current_session
            instances = _open_phase_instances(run)
            phases = _handoff_phases(run, instances)
        except (OSError, ValueError) as error:
            _migration_refused(Path(path), error)
            refused = True
            continue

        checkouts: dict[Path, list[Path]] = {}
        for directory in phases:
            try:
                root = phase_worktree(directory).root.resolve()
                try:
                    _ = root.stat()
                except FileNotFoundError:
                    print(f"{directory}: skipped missing checkout {root}")
                    continue
                checkouts.setdefault(root, []).append(directory)
            except (OSError, ValueError) as error:
                _migration_refused(directory, error)
                refused = True
        for root, directories in checkouts.items():
            try:
                if _migrate_checkout_names(root, directories, run, base, handoff, instances, apply=apply):
                    refused = True
            except (OSError, ValueError) as error:
                for directory in directories:
                    _migration_refused(directory, error)
                refused = True
    return 2 if refused else 0


def _checkpoint_berth(args: argparse.Namespace, verb: str) -> int:
    run = Path(cast(str, args.session_dir))
    phase = cast(str, args.phase)
    directory = phase_directory(run, phase)
    requested = Path(cast(str, args.repo))
    reservation = cast(str, args.reservation)
    with phase_lock(directory):
        root = phase_worktree(directory).root.resolve()
        location, state = _read_located_phase_state(directory)
        if not root.is_dir():
            raise _missing_phase_checkout(directory, root, state)
        if repository_root(requested) != root:
            raise StateRefused(f"Phase {phase} uses {root}. Run the checkpoint in that checkout.")
        key = _require_work_name(run, staff.caller_identity(), phase)
        if verb == "release":
            _prepare_checkpoint_release(directory, location, state, root, reservation)
        arguments = ["--full", "--reservation", reservation] if verb == "drift" else [reservation]
        return subprocess.run(["cargo-berth", verb, *arguments, "--json"], cwd=root,
                              env={**os.environ, SESSION_ENVIRONMENT: key}, check=False).returncode


def _prepare_checkpoint_release(directory: Path, location: Path, state: dict[str, object], root: Path,
                                reservation: str) -> None:
    if _recorded(state) != reservation or not reservation or phase_directory_name(_state_phase(state)) != phase_name(directory):
        return
    try:
        _validate_acquisition_fields(location / STATE_FILE, _object(state.get("active_phase_reservation")))
        checkpoint = _recorded_open_checkpoint(directory)
        matches = bool(checkpoint) and commit_id(root, "HEAD") == checkpoint
    except (OSError, ValueError, recorder_state.OldRecorderState):
        return
    if matches:
        _write_pending_checkpoint(location, state, checkpoint)


def _recorded_open_checkpoint(directory: Path) -> str:
    return _recorded_checkpoint(directory, include_finished=False)


def _recorded_checkpoint(directory: Path, *, include_finished: bool) -> str:
    from scripts.direct import plan_history

    run = run_directory(directory)
    instance = _open_phase_instances(run).get(phase_name(directory))
    if not instance and not include_finished:
        return ""
    history = plan_history.read_run_history(plan_history.run_events_path(run))
    if not isinstance(history, plan_history.CompleteRunHistory):
        return ""
    if not instance:
        instance = next((_string(event.get("phase_instance_id")) for event in reversed(history.events)
                         if event.get("event_type") in ("phase_started", "phase_finished")
                         and phase_directory_name(_string(event.get("phase_id"))) == phase_name(directory)), "")
        if not instance:
            return ""
    return next((_string(event.get("checkpoint_commit")) for event in reversed(history.events)
                 if event.get("event_type") == "checkpoint" and event.get("phase_instance_id") == instance
                 and phase_directory_name(_string(event.get("phase_id"))) == phase_name(directory)), "")


def main(argv: list[str]) -> int:
    """Run the command, then print each alert of cargo-berth, also after a refusal or a fault."""
    try:
        return _run_command(argv)
    finally:
        for text in alerts.take():
            print(alerts.LINE_START + text, file=sys.stderr)


def _run_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record-active", help="write Active for a first touch the hook did not see")
    _ = record.add_argument("--session-dir", required=True)
    _ = record.add_argument("--phase", required=True)
    _ = record.add_argument("--repo", default=".")
    claim = commands.add_parser("claim", help="acquire a phase's reservation over its files before its workers open")
    _ = claim.add_argument("--session-dir", required=True)
    _ = claim.add_argument("--phase", required=True)
    _ = claim.add_argument("--before", action="append", default=[], metavar="RESERVATION_ID")
    _ = claim.add_argument("--after", action="append", default=[], metavar="RESERVATION_ID")
    checkout = claim.add_mutually_exclusive_group()
    _ = checkout.add_argument("--repo")
    _ = checkout.add_argument("--launch-cwd", help="use this checkout for the first launch")
    repair = commands.add_parser("repair", help="restore or redirect a phase reservation record")
    _ = repair.add_argument("--session-dir", required=True)
    _ = repair.add_argument("--phase", required=True)
    _ = repair.add_argument("--repo", required=True)
    _ = repair.add_argument("--to", metavar="RESERVATION_ID", help="point the phase record at a named Active reservation")
    enrolled = commands.add_parser("enroll", help="write a phase's first state from the /sync board answer")
    _ = enrolled.add_argument("--board", required=True, choices=tuple(BOARD_STATES))
    done = commands.add_parser("committed", help="record the checkpoint commit for a pending release")
    _ = done.add_argument("--commit", required=True, help="any name of the checkpoint commit; its full object id is recorded")
    _ = done.add_argument("--ticket", default="", help="a style ticket whose merge releases the reservation")
    _ = done.add_argument("--repo", default=".")
    cleared = commands.add_parser("clear", help="delete a phase's state that owns no reservation, or a confirmed release")
    _ = cleared.add_argument("--released", default="", help="any name of the released checkpoint commit")
    _ = cleared.add_argument("--repo", default=".")
    held = commands.add_parser("release-held", help="release the reservation a style ticket's checkpoint kept, at its merge")
    _ = held.add_argument("--ticket", required=True)
    _ = held.add_argument("--merged", required=True, help="any name of the commit the ticket's merge brings in")
    release = commands.add_parser("release-checkpoint", help="release a bound phase's checkpoint")
    _ = release.add_argument("--commit", required=True)
    adhoc = commands.add_parser("release-adhoc-edit", help="release ad hoc edits at the checkpoint")
    _ = adhoc.add_argument("--session-dir", required=True)
    _ = adhoc.add_argument("--repo", default=".")
    _ = adhoc.add_argument("--commit", required=True)
    for verb in ("drift", "release"):
        checkpoint = commands.add_parser(verb, help=f"run cargo-berth {verb} under the stored work name")
        _ = checkpoint.add_argument("--session-dir", required=True)
        _ = checkpoint.add_argument("--phase", required=True)
        _ = checkpoint.add_argument("--repo", default=".")
        _ = checkpoint.add_argument("--reservation", required=True)
    migrate = commands.add_parser("migrate-work-names", help="save the names of open legacy work")
    _ = migrate.add_argument("--session-dir", action="append", required=True)
    _ = migrate.add_argument("--staff-file", type=Path, help="read the owners from this staff record")
    _ = migrate.add_argument("--apply", action="store_true")
    for each in (enrolled, done, cleared, held):
        _ = each.add_argument("--session-dir", required=True)
        _ = each.add_argument("--phase", required=True)
    _ = release.add_argument("--phase", required=True)
    args = parser.parse_args(argv)
    command = cast(str, args.command)
    if command != "migrate-work-names" and command != "release-checkpoint":
        try:
            require_installed_code(Path(cast(str, args.session_dir)))
        except StateRefused as refused:
            print(f"phase_reservation: {refused}", file=sys.stderr)
            return 2
    if command == "release-checkpoint":
        try:
            owner = staff.local_snapshot().by_current_session(staff.caller_identity())
            if owner is None:
                raise StateRefused("the bound checkpoint owner is unavailable")
            if not isinstance(owner.run, staff.OpenRun):
                raise StateRefused(f"{owner.name} has no open unit run")
            phase, commit = cast(str, args.phase), cast(str, args.commit)
            release = release_bound_checkpoint(owner, phase, commit, commit, work=CheckpointWork(owner.run.path, phase))
            if release.state not in (BoundReleaseState.RELEASED, BoundReleaseState.RELEASED_BEFORE):
                raise StateRefused(release.detail)
            print(release.detail)
            return 0
        except (OSError, StateRefused) as refused:
            print(f"phase_reservation: {refused}", file=sys.stderr)
            return 2
    if command in ("enroll", "committed", "clear", "release-held"):
        return _state_command(command, args)
    try:
        if command == "release-adhoc-edit":
            repo = Path(cast(str, args.repo))
            root = repository_root(repo)
            if root is None:
                raise StateRefused(f"{repo}: Git cannot read the checkpoint checkout")
            reservation = release_adhoc_edit(Path(cast(str, args.session_dir)), root, cast(str, args.commit))
            if reservation:
                print(f"ended the record of ad hoc reservation {reservation}", flush=True)
            try:
                _report_active_reservations(root)
            except (OSError, ValueError, RecursionError) as fault:
                # The release is complete, so a damaged board or journal changes no exit code.
                reason = " ".join(str(fault).splitlines())
                print(f"Cannot read which reservations stay active in {root}: {reason}", file=sys.stderr)
            return 0
        if command == "migrate-work-names":
            staff_file = cast(Path | None, args.staff_file)
            record = (staff.decode_authority_snapshot(staff_file.read_text(encoding="utf-8"))
                      if staff_file is not None else staff.snapshot())
            with staff.supplied_snapshot(record):
                return _migrate_work_names(cast(list[str], args.session_dir), apply=cast(bool, args.apply),
                                           record=record)
        if command in ("drift", "release"):
            return _checkpoint_berth(args, command)
        if command == "repair":
            return _repair_command(args)
        return _claim_command(args) if command == "claim" else _record_active_command(args)
    except (OSError, ValueError) as refused:
        print(f"phase_reservation: {refused}", file=sys.stderr)
        return 2


def _state_command(command: str, args: argparse.Namespace) -> int:
    phase = cast(str, args.phase)
    phase_dir = phase_directory(Path(cast(str, args.session_dir)), phase)
    try:
        if command == "enroll":
            print(f"phase {phase}: {enroll(phase_dir, phase, cast(str, args.board))}")
        elif command == "committed":
            ticket = cast(str, args.ticket)
            repo = Path(cast(str, args.repo))
            committed(phase_dir, commit_id(repo, cast(str, args.commit)), ticket, repo)
            print(f"phase {phase}: {PENDING}" + (f", held for ticket {ticket}" if ticket else ""))
        elif command == "release-held":
            ticket = cast(str, args.ticket)
            reservation = release_held(phase_dir, ticket, cast(str, args.merged))
            print(f"phase {phase}: released reservation {reservation}" if reservation
                  else f"phase {phase}: no reservation held for ticket {ticket}")
        else:
            cleared = clear(phase_dir, cast(str, args.released), Path(cast(str, args.repo)))
            print(f"phase {phase}: {'cleared' if cleared else 'no state to clear'}")
    except StateRefused as refused:
        print(f"phase_reservation: {refused}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
