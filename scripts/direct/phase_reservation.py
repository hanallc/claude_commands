#!/usr/bin/env python3
"""Record a phase's berth reservation as `Active` once a first touch has acquired it.

Each open phase of a unit has its own directory, `${SESSION_DIR}/phases/<phase>/`, holding its
reservation state, its baselines and its `files` list, so a later phase running beside the
current one keeps its own state. A unit director persists `enrolled_awaiting_first_touch` in
the phase's `delegated_phase_reservation_state.json` before dispatch, and the first edit that
a clear `cargo-berth check` acquires turns it `Active`. Each phase checks as its own berth
session, `<director session id>.phase-<phase>`, so a phase opened beside another holds its own
reservation; a path a sibling phase already holds answers `left_unmapped` with the sibling's
reservation, which is never recorded here (`docs/direct/phase_reservation.md` →
<PhaseReservationContract/>). The map must name the reservation and run for this phase or the director's bare session.
An open sibling can hold the reservation through an `Active` state, a pending release, or its berth session map.
Codex workers edit through `apply_patch`, so the Codex
pre-edit hook (`scripts/hooks/pre-tool-use-berth.py`) runs that check and writes `Active`
here. `record-active` is the checkpoint-time backstop for a first touch the hook did not see:
it checks every path the phase changed since its baseline and writes `Active` from the answer.
A merge into the branch, at phase start or later, adds only the paths it resolved by hand.

A phase is open while the progress recorder lists it as started and unfinished. Every change to it goes through a verb,
so no session writes it by hand: `enroll` writes the first state from the `/sync board` answer
and keeps that answer in the phase's `board_result`, `repair` restores a lost record from
berth's session map after the recorder confirms the phase is open and its board confirms the reservation is active, `committed` turns
`Active` into the pending release, and `clear` removes an inactive state, or a pending one once its release names the
same checkpoint commit and leaves `reservation_released`. A style ticket's checkpoint passes
`committed --ticket`: the pending state then names the ticket and the unit's worktree, step 7 of
<CheckpointCommit/> releases nothing, and `release-held`, run by `style_ledger.py ticket merge`,
releases the reservation from that worktree and clears the record. Released phases take no part in edit
attribution or lost-record repair while their plan review finishes. A recorder-open phase with no
state file and no berth mapping of its own was never enrolled, as FinalGate's `final` phase, and is
no lost record: its edits check under the bare session id. The hook reads the recorder's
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
The reservation must belong to the recorded coordination run and the checkout in `--repo`.
A different checkout must be a model worktree of the run's unit.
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
import os
import shlex
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict, cast, overload
from uuid import uuid4

from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, write_bytes_atomic, write_text_atomic
from scripts.lib import atomic_file, berth_board, build_folders, copy_record, unit_runs
from scripts.production import staff
from scripts.agents import worker_lifecycle
from scripts.worktree import worktree_records

from scripts.direct import recorder_state  # noqa: E402

PHASES_DIR = "phases"
REPAIRS_FILE = "reservation_repairs.log"
SWITCH_LOG_ENTRY = "reservation_switch_log_entry"
PENDING_CHECKOUT_MOVE_FILE = "reservation_checkout_move_pending.json"
RELEASED_FILE = "reservation_released"
STATE_FILE = "delegated_phase_reservation_state.json"
BASELINE_FILE = "phase_baseline"
BASELINE_STATUS_FILE = "progress_baseline_status"
FILES_FILE = "files"
WORKTREE_FILE = "worktree"
MOVE_UNIT_HOME = "Move the unit home into the worktree model by the showrunner's order."
AWAITING_FIRST_TOUCH = "enrolled_awaiting_first_touch"
ACTIVE = "active"
NOT_ENROLLED = "repository_not_enrolled"
PENDING = "checkpoint_committed_awaiting_release_confirmation"
PENDING_FIELD = "checkpoint_release_confirmation_pending"
# The style ticket whose merge releases a pending reservation, and the worktree that release runs in.
HELD_FOR_TICKET = "held_for_ticket"
WORKTREE = "worktree"
# Lifecycles of a released reservation; `protected_tip` names the commit it was released at.
CHECKPOINT_RELEASED = frozenset({"outstanding", "released_after_checkpoint"})
RELEASED_WITHOUT_CHECKPOINT = "released_without_checkpoint"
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
SESSION_ENVIRONMENT = "CARGO_BERTH_SESSION_ID"
# The engine leaves the phase unmapped when another session holds every checked path.
LEFT_UNMAPPED = "left_unmapped"
# cargo-berth's ledger folder in the repository's common git directory, and its map from a
# harness session id to the reservation that session holds.
LEDGER_DIRECTORY = "cargo-berth"
SESSION_MAP_FILE = "session-identities.json"
JOURNAL_FILE = "journal.ndjson"
# A check over a phase's whole files list took 77 s on 2026-10-29, against a ten-second ledger deadline.
CHECK_TIMEOUT_SECONDS = 90
PATCH_PATH_HEADERS = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")


class Acquisition(NamedTuple):
    """The reservation a clear check acquired or found already held."""

    reservation_id: str
    coordination_run_id: str
    phase_start_head: str


class ReservedScope(TypedDict):
    kind: Literal["file", "tree"]
    path: str


class _UnownedAcquisition(Enum):
    SIBLING = "sibling"
    UNMAPPED = "unmapped"


class CheckAnswer(NamedTuple):
    status: str
    message: str
    acquisition: Acquisition | None
    session_mapping: str = ""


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
    """No open phase runs in this edit root; check under the bare session id."""


class Attribution(NamedTuple):
    """Edited scopes grouped by the open phase that owns them, and the scopes no single phase owns."""

    by_phase: dict[OpenPhase, list[str]]
    refused: list[str]


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def patch_paths(patch: str) -> list[str]:
    """Every path an `apply_patch` text writes, deletes or moves to, in patch order."""
    found: list[str] = []
    for line in patch.splitlines():
        header = next((header for header in PATCH_PATH_HEADERS if line.startswith(header)), "")
        path = line.removeprefix(header).strip() if header else ""
        if path and path not in found:
            found.append(path)
    return found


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


def parse_answer(stdout: str) -> CheckAnswer:
    try:
        envelope = _object(cast(object, json.loads(stdout)))
    except ValueError:
        return CheckAnswer("malformed", f"cargo-berth printed no JSON envelope: {stdout.strip()[:200]}", None)
    data = _object(_object(envelope.get("payload")).get("data"))
    acquired = _object(data.get("acquisition"))
    fields = (_string(acquired.get(name)) for name in Acquisition._fields)
    acquisition = Acquisition(*fields)
    return CheckAnswer(
        _string(envelope.get("status")) or "malformed",
        _string(envelope.get("message")),
        acquisition if all(acquisition) else None,
        _string(_object(acquired.get("session_mapping_publication")).get("status")),
    )


def _git_common_directory(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)


class _MappedSession(NamedTuple):
    reservation_id: str
    coordination_run_id: str


class _SessionMappingState(Enum):
    ABSENT = "absent"
    UNAVAILABLE = "unavailable"


def _parse_mapped_session(value: object) -> _MappedSession | Literal[_SessionMappingState.UNAVAILABLE]:
    fields = _object(value)
    reservation = _string(fields.get("reservation_id"))
    run = _string(fields.get("coordination_run_id"))
    return _MappedSession(reservation, run) if reservation and run else _SessionMappingState.UNAVAILABLE


def _read_session_mapping(root: Path, session_id: str) -> _MappedSession | _SessionMappingState:
    """Read the session mapping and distinguish absence from a read failure."""
    result = _git_common_directory(root)
    common = Path(result.stdout.strip())
    if result.returncode != 0 or not common.is_absolute() or not session_id:
        return _SessionMappingState.UNAVAILABLE
    path = common / LEDGER_DIRECTORY / SESSION_MAP_FILE
    try:
        identities = _object(cast(object, json.loads(path.read_text(encoding="utf-8")))).get("identities")
    except FileNotFoundError:
        return _SessionMappingState.ABSENT
    except (OSError, UnicodeError, ValueError):
        return _SessionMappingState.UNAVAILABLE
    if not isinstance(identities, dict):
        return _SessionMappingState.UNAVAILABLE
    sessions = cast(dict[str, object], identities)
    if session_id not in sessions:
        return _SessionMappingState.ABSENT
    return _parse_mapped_session(sessions[session_id])


def session_reservation(root: Path, session_id: str) -> tuple[str, str] | None:
    """The reservation and run cargo-berth's session map names for `session_id`, if any."""
    mapped = _read_session_mapping(root, session_id)
    return (mapped.reservation_id, mapped.coordination_run_id) if isinstance(mapped, _MappedSession) else None


def _own_acquisition(answer: CheckAnswer, root: Path, phases: list[OpenPhase], session_id: str,
                    phase: OpenPhase) -> Acquisition | _UnownedAcquisition | None:
    """Identify this phase's acquisition or the reason it cannot record it.

    Accept `left_unmapped` if the phase or bare session maps the reservation and run and no sibling holds it.
    A sibling can hold it through an `Active` state, a pending release, or its berth session map.
    """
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
        mapped = session_reservation(root, phase_session_id(session_id, sibling.phase))
        if mapped is not None and mapped[0] == acquisition.reservation_id:
            return _UnownedAcquisition.SIBLING
    expected = (acquisition.reservation_id, acquisition.coordination_run_id)
    if (session_reservation(root, phase_session_id(session_id, phase.phase)) == expected
            or session_reservation(root, session_id) == expected):
        return acquisition
    return _UnownedAcquisition.UNMAPPED


def record_own_acquisition(answer: CheckAnswer, root: Path, phases: list[OpenPhase], session_id: str,
                           phase: OpenPhase) -> Acquisition | None:
    """Record the acquisition under the phase lock."""
    with phase_lock(phase.directory):
        acquisition = _record_own_acquisition_locked(answer, root, phases, session_id, phase)
        return acquisition if isinstance(acquisition, Acquisition) else None


def _record_own_acquisition_locked(answer: CheckAnswer, root: Path, phases: list[OpenPhase], session_id: str,
                                   phase: OpenPhase) -> Acquisition | _UnownedAcquisition | None:
    """Take the run lock after the phase lock for `left_unmapped` answers."""
    session_dir = phase.directory.parent.parent
    with ((session_dir / "phase_reservation.lock").open("a")
          if answer.session_mapping == LEFT_UNMAPPED else nullcontext()) as lock:
        if lock is not None:
            worker_lifecycle.acquire_flock(lock)
        acquisition = _own_acquisition(answer, root, phases, session_id, phase)
        if isinstance(acquisition, Acquisition):
            _ = _record_active_locked(phase.directory, acquisition)
        return acquisition


def check(root: Path, scopes: list[str], session_id: str) -> CheckAnswer:
    """Run `cargo-berth check <scopes> --json` from the repository root as `session_id`."""
    return _check_berth(root, scopes, session_id)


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
    """The live reservation berth's session map already names for this phase, with the phase baseline."""
    mapped = session_reservation(root, phase_session)
    if mapped is None or lifecycle(root, mapped[0]) != ACTIVE:
        return None
    try:
        baseline = (phase.directory / BASELINE_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return Acquisition(*mapped, baseline) if baseline else None


def phase_check(root: Path, scopes: list[str], session_id: str, phase: OpenPhase | None) -> CheckAnswer:
    """`check` for an edit or claim in `phase`, as its berth session; clear at once when the phase holds a live reservation.

    A held phase's reservation was claimed over its whole files list, and attribution keeps every
    scope inside that list, so cargo-berth has nothing to add.
    """
    berth_session = phase_session_id(session_id, phase.phase) if phase is not None else session_id
    held = _held_acquisition(root, phase, berth_session) if phase is not None else None
    if held is not None:
        return CheckAnswer(CLEAR, "the phase already holds its reservation", held)
    return check(root, scopes, berth_session)


def check_phase_edit(root: Path, scopes: list[str], session_id: str,
                     phase: OpenPhase, phases: list[OpenPhase]) -> CheckAnswer:
    """Keep the phase checkout fixed while the hook checks and records the edit."""
    with phase_lock(phase.directory):
        _require_no_pending_checkout_move(phase.directory)
        current = phase_worktree(phase.directory).root.resolve()
        if current != root.resolve():
            raise StateRefused(f"Phase {phase.phase} now uses {current}. Retry the edit in that checkout.")
        answer = phase_check(root, scopes, session_id, phase)
        if answer.status == CLEAR:
            try:
                _ = _record_own_acquisition_locked(answer, root, phases, session_id, phase)
            except OSError:
                # The checkpoint backstop records the reservation if this write fails.
                pass
        return answer


def read_state(phase_dir: Path) -> dict[str, object]:
    try:
        return _object(cast(object, json.loads((phase_dir / STATE_FILE).read_text(encoding="utf-8"))))
    except (OSError, UnicodeError, ValueError):
        return {}


def _state_phase(state: dict[str, object]) -> str:
    """The phase a state of any kind names."""
    nested = (_object(value) for value in state.values())
    return _string(state.get("phase")) or next((_string(fields.get("phase")) for fields in nested
                                                if _string(fields.get("phase"))), "")


def phase_directory_name(phase: str) -> str:
    """The phase id's letters, digits, `.`, `_` and `-`: `ad hoc` is `adhoc`, as the launchers name it."""
    name = "".join(character for character in phase if character.isalnum() or character in "._-")
    return "" if name in (".", "..") else name


def phase_directory(session_dir: Path, phase: str) -> Path:
    return session_dir / PHASES_DIR / phase_directory_name(phase)


def phase_session_id(session_id: str, phase: str) -> str:
    """The berth session a phase checks under, so two open phases each hold a reservation of their own."""
    return f"{session_id}.phase-{phase_directory_name(phase)}" if session_id else ""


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
    session_dir = directory.parent.parent
    legacy = read_state(session_dir)
    if phase_directory_name(_state_phase(legacy)) == directory.name:
        return _LocatedPhaseState(session_dir, legacy)
    return _LocatedPhaseState(directory, state)


class _PhaseRunHome(NamedTuple):
    unit: str
    root: Path


def _phase_run_home(directory: Path) -> _PhaseRunHome:
    run = directory.parent.parent
    owner = unit_runs.director(run)
    if not owner:
        raise StateRefused(f"{run}: run owner is unavailable")
    row = staff.snapshot().by_member_reference(owner)
    if row is None or row.kind != "unit":
        raise StateRefused(f"run owner {owner!r}: unit staff row is unavailable")
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise StateRefused(f"run owner {owner!r}: unit staff row has no home folder")
    return _PhaseRunHome(row.name, row.worktree.path)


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
    return Path(checkout) if checkout else None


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
        main = worktree_records.main_checkout_for_word(repo)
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
    legacy_baseline = directory.parent.parent / BASELINE_FILE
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


class _RetainedBaseline(NamedTuple):
    """The checkout contains the recorded phase baseline."""


class _FreshBaseline(NamedTuple):
    head: str
    status: str


def _prepare_checkout_baseline(directory: Path, root: Path) -> _RetainedBaseline | _FreshBaseline:
    """Validate the retained commit or read the first commit and status."""
    if _validate_retained_baseline(directory, root):
        return _RetainedBaseline()
    return _read_fresh_baseline(root)


def _read_fresh_baseline(root: Path) -> _FreshBaseline:
    head = commit_id(root, "HEAD")
    status = subprocess.run(["git", "-C", str(root), "--no-optional-locks", "status", "--short"], capture_output=True,
                            text=True, check=False, stdin=subprocess.DEVNULL)
    if status.returncode != 0:
        raise StateRefused(f"git status --short failed in {root}: {status.stderr.strip()}")
    return _FreshBaseline(head, status.stdout)


def _write_fresh_baseline(directory: Path, baseline: _FreshBaseline) -> None:
    # Publish the commit last so a retry can detect an incomplete baseline.
    write_text_atomic(directory / BASELINE_STATUS_FILE, baseline.status)
    write_text_atomic(directory / BASELINE_FILE, baseline.head + "\n")


def _write_checkout_override(directory: Path, root: Path, home: Path) -> None:
    if root == home:
        (directory / WORKTREE_FILE).unlink(missing_ok=True)
    else:
        write_text_atomic(directory / WORKTREE_FILE, str(root) + "\n")


def _has_recorded_checkout(directory: Path) -> bool:
    if (directory / WORKTREE_FILE).is_file() or (directory / BASELINE_FILE).is_file():
        return True
    session_dir = directory.parent.parent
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
                              "--session-dir", str(directory.parent.parent), "--phase", directory.name])
        action = f"Run {command}, then claim again."
    else:
        action = "Check the phase reservation state, then claim again."
    raise StateRefused(f"{state_file}: phase {directory.name} has reservation state {kind!r}. {action}")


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
    _require_no_pending_checkout_move(directory)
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
    _write_checkout_override(directory, root, home.root)
    if not has_retained_baseline:
        _write_fresh_baseline(directory, _read_fresh_baseline(root))
    return root


def open_phases(session_dir: Path) -> list[OpenPhase]:
    """Recorder-open phases still awaiting a checkpoint release, including lost records.

    Each phase is named by its directory, as before the recorder listed them: `ad hoc` is `adhoc`.
    An unreadable recorder state raises ValueError."""
    _adopt_session_level_files(session_dir)
    if not (session_dir / recorder_state.STATE_FILENAME).is_file():
        return held_phases(session_dir)
    names = {phase_directory_name(phase) for phase in recorder_state.read_open_phase_ids(session_dir)}
    return [OpenPhase(name, session_dir / PHASES_DIR / name,
                      phase_worktree(session_dir / PHASES_DIR / name))
            for name in sorted(names - {""}) if not (session_dir / PHASES_DIR / name / RELEASED_FILE).is_file()]


def held_phases(session_dir: Path) -> list[OpenPhase]:
    """Every phase whose directory still holds a state file, in phase-name order: a run with no recorder list."""
    phases = session_dir / PHASES_DIR
    found = sorted(phases.iterdir()) if phases.is_dir() else []
    return [OpenPhase(path.name, path, phase_worktree(path)) for path in found if (path / STATE_FILE).is_file()]


def enrolled_phases(phases: list[OpenPhase], root: Path, session_id: str) -> list[OpenPhase]:
    """The open phases that hold a state file or a berth mapping of their own.

    A phase with neither was never enrolled, as FinalGate's `final` phase: its edits check under
    the bare session id, as they did before the recorder listed open phases. A phase with a
    mapping but no state file is a lost record, which `repair` restores."""
    return [phase for phase in phases if (phase.directory / STATE_FILE).is_file()
            or session_reservation(root, phase_session_id(session_id, phase.phase)) is not None]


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


def _phase_owns_checkout(phase: OpenPhase, root: Path) -> bool:
    if phase.worktree.root.resolve() == root:
        return True
    pending = _read_pending_checkout_move(phase.directory)
    return isinstance(pending, _PendingCheckoutMove) and root in (pending.source, pending.destination)


@overload
def attribute(phases: list[OpenPhase], scopes: list[str],
              root: AllPhaseWorktrees = ALL_PHASE_WORKTREES) -> Attribution: ...


@overload
def attribute(phases: list[OpenPhase], scopes: list[str], root: Path) -> Attribution | NoOpenPhaseHere: ...


def attribute(phases: list[OpenPhase], scopes: list[str],
              root: Path | AllPhaseWorktrees = ALL_PHASE_WORKTREES) -> Attribution | NoOpenPhaseHere:
    """Group scopes in the edit root; callers without one keep the original attribution."""
    if isinstance(root, Path):
        resolved = root.resolve()
        phases = [phase for phase in phases if _phase_owns_checkout(phase, resolved)]
        if not phases:
            return NoOpenPhaseHere()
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


@contextmanager
def phase_lock(phase_dir: Path) -> Generator[None]:
    """Hold the phase's one lock across a read of its state or baseline and the write that follows."""
    phase_dir.mkdir(parents=True, exist_ok=True)
    with (phase_dir / (BASELINE_FILE + ".lock")).open("a") as lock:
        worker_lifecycle.acquire_flock(lock)
        yield


def _write_state(phase_dir: Path, state: dict[str, object]) -> None:
    """Replace the phase's state file atomically."""
    phase_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(phase_dir / STATE_FILE, json.dumps(state, separators=(",", ":")) + "\n")


class StateRefused(ValueError):
    """A state change the phase's current state does not allow."""


class RepairTargetMappedWithoutConfirmation(RuntimeError):
    """The target mapping is visible. Berth did not confirm it."""


class _RepairMappingUnchanged(StateRefused):
    """The refusal leaves the original session mapping intact."""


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
    if not phase_dir.is_dir():
        return
    with phase_lock(phase_dir):
        kind = _string(read_state(phase_dir).get("kind"))
        if kind in HOLDS_RESERVATION:
            raise StateRefused(f"phase {phase} holds a reservation ({kind}); confirm its release before restarting")
        for name in (BASELINE_FILE, BASELINE_STATUS_FILE, WORKTREE_FILE):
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


def committed(phase_dir: Path, commit: str, ticket: str = "", worktree: Path | None = None) -> None:
    """Replace `Active` with the pending release state that names the checkpoint commit, a full object id.

    With a style ticket, the state also names the ticket and the worktree: the reservation stays held
    until `release-held` runs at that ticket's merge."""
    if ticket and worktree is None:
        raise StateRefused(f"ticket {ticket} needs the worktree its merge releases from")
    with phase_lock(phase_dir):
        _require_no_pending_checkout_move(phase_dir)
        state = read_state(phase_dir)
        if _string(state.get("kind")) != ACTIVE:
            raise StateRefused(f"the phase is {_string(state.get('kind')) or 'not open'}, not active")
        pending = {**_object(state.get("active_phase_reservation")), "checkpoint_commit": commit}
        if ticket:
            pending |= {HELD_FOR_TICKET: ticket, WORKTREE: str(worktree)}
        _write_state(phase_dir, {"kind": PENDING, PENDING_FIELD: pending})


def clear(phase_dir: Path, released: str = "", repo: Path = WORKING_DIRECTORY) -> bool:
    """Delete the phase's state; True when deleted, False when there was none.

    A state that owns no reservation clears at once. The pending release state clears only with
    `released`, the checkpoint commit whose release was confirmed: the recorded string itself, or any
    name `repo` resolves to the recorded commit. The recorded commit remains in the release marker
    until enrollment restores the phase. `Active` clears only when berth's board in `repo` shows its
    reservation released without a checkpoint; that clear writes no release marker."""
    if not (phase_dir / STATE_FILE).is_file() and not (phase_dir.parent.parent / STATE_FILE).is_file():
        return False
    with phase_lock(phase_dir):
        _require_no_pending_checkout_move(phase_dir)
        location, state = _read_located_phase_state(phase_dir)
        kind = _string(state.get("kind"))
        if not kind:
            return False
        if kind == PENDING:
            commit = _string(_object(state.get(PENDING_FIELD)).get("checkpoint_commit"))
            if not released or (released != commit and commit_id(repo, released) != commit):
                raise StateRefused(f"the pending release names checkpoint {commit}; pass --released {commit} after its release")
            released = commit
        elif kind == ACTIVE and lifecycle(repo, _recorded(state)) == RELEASED_WITHOUT_CHECKPOINT:
            released = ""
        elif kind not in BOARD_STATES.values():
            raise StateRefused(f"the phase is {kind}; commit its checkpoint and confirm the release first")
        if location != phase_dir:
            _adopt_session_level_files(location)
        if released:
            # Publish proof before unlinking the state, so a concurrent edit never sees a lost record.
            write_text_atomic(phase_dir / RELEASED_FILE, released + "\n")
        (phase_dir / STATE_FILE).unlink()
        return True


def record_active(phase_dir: Path, acquisition: Acquisition) -> bool:
    """Write `Active` for the phase from its own reservation; True when written.

    `enrolled_awaiting_first_touch` turns `Active`, and an `Active` record that names another
    reservation takes this one: a phase holds one live reservation at a time."""
    with phase_lock(phase_dir):
        return _record_active_locked(phase_dir, acquisition)


def _record_active_locked(phase_dir: Path, acquisition: Acquisition) -> bool:
    _require_no_pending_checkout_move(phase_dir)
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


def _berth(root: Path, *arguments: str, environment: dict[str, str] | None = None) -> dict[str, object]:
    """cargo-berth's JSON answer to the command; empty when it cannot run or answers no JSON."""
    try:
        result = subprocess.run(["cargo-berth", *arguments, "--json"], cwd=root, capture_output=True, text=True,
                                check=False, stdin=subprocess.DEVNULL, timeout=CHECK_TIMEOUT_SECONDS,
                                env=environment)
        return _object(cast(object, json.loads(result.stdout)))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}


def _reservation_board_data(root: Path, reservation_id: str, *,
                            environment: dict[str, str] | None = None) -> dict[str, object]:
    answer = _berth(root, "board", "--reservation", reservation_id, environment=environment)
    return _object(_object(answer.get("payload")).get("data"))


def _lifecycle(root: Path, reservation_id: str) -> dict[str, object]:
    return _object(_reservation_board_data(root, reservation_id).get("lifecycle"))


def lifecycle(root: Path, reservation_id: str) -> str:
    """The reservation's lifecycle status on berth's live board, such as `active`; empty when the
    board cannot be read."""
    return _string(_lifecycle(root, reservation_id).get("status"))


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Whether `ancestor` is `descendant` or a commit it contains; False for a name `repo` does not know."""
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", "--end-of-options", ancestor, descendant],
                          capture_output=True, check=False).returncode == 0


def _released_at(repo: Path, found: dict[str, object], checkpoint: str, merged: str) -> bool:
    """Whether a lifecycle from berth's board shows the reservation released at this checkpoint commit, or at a
    later commit of the unit's branch that the merged commit contains.

    A unit that merges style/main after its checkpoint releases at that later merge, so berth's
    `protected_tip` is the merge, not the checkpoint (cargo-liner ticket 90)."""
    tip = _string(found.get("protected_tip"))
    return _string(found.get("status")) in CHECKPOINT_RELEASED and (
        tip == checkpoint or bool(tip) and _is_ancestor(repo, checkpoint, tip) and _is_ancestor(repo, tip, merged))


def _held_commit(worktree: Path, role: str, name: str, reservation: str) -> str:
    """The full id of a commit `release_held` compares; a name that is no commit keeps the reservation held."""
    try:
        return commit_id(worktree, name)
    except StateRefused as refused:
        raise StateRefused(f"{role} {refused}; reservation {reservation} stays held") from None


def release_held(phase_dir: Path, ticket: str, merged: str) -> str:
    """Release the reservation the phase's checkpoint kept for this ticket's merge, and clear the record.

    `merged` names the commit the ticket's merge brings in. Returns the released reservation id, or ''
    when the phase holds none for the ticket, so a repeated merge changes nothing. A release an earlier
    run made is confirmed on the board, not made again: berth's `protected_tip` is the checkpoint, or a
    later commit that `merged` contains. Only an `active` reservation is released. berth's
    release snapshots its worktree's HEAD, so a worktree that moved off the checkpoint keeps the
    reservation held, as does a board that shows another lifecycle or does not confirm the release."""
    _require_no_pending_checkout_move(phase_dir)
    state = read_state(phase_dir)
    pending = _object(state.get(PENDING_FIELD))
    if _string(state.get("kind")) != PENDING or _string(pending.get(HELD_FOR_TICKET)) != ticket:
        return ""
    reservation = _string(pending.get("reservation_id"))
    commit = _string(pending.get("checkpoint_commit"))
    worktree = Path(_string(pending.get(WORKTREE)))
    # A record may name its checkpoint in short form (cargo-liner ticket 59); berth and git answer in full.
    checkpoint = _held_commit(worktree, "checkpoint", commit, reservation)
    merged_commit = _held_commit(worktree, "merged commit", merged, reservation)
    found = _lifecycle(worktree, reservation)
    if not _released_at(worktree, found, checkpoint, merged_commit):
        if _string(found.get("status")) != ACTIVE:
            raise StateRefused(f"berth shows reservation {reservation} {_string(found.get('status')) or 'unreadable'}, "
                               + f"not active or released at checkpoint {checkpoint[:SHORT_COMMIT]} or at a later commit "
                               + f"that {merged_commit[:SHORT_COMMIT]} contains; it stays held")
        head = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=False).stdout.strip()
        if head != checkpoint:
            raise StateRefused(f"{worktree} is at {head[:SHORT_COMMIT] or 'no commit'}, not checkpoint "
                               + f"{checkpoint[:SHORT_COMMIT]}; reservation {reservation} stays held")
        answer = _berth(worktree, "release", reservation)
        if not _released_at(worktree, _lifecycle(worktree, reservation), checkpoint, merged_commit):
            raise StateRefused(f"berth did not release reservation {reservation} at checkpoint {checkpoint[:SHORT_COMMIT]}: "
                               + (_string(answer.get("message")) or "no answer") + "; it stays held")
    _ = clear(phase_dir, commit, worktree)
    return reservation


def repair_command(session_dir: Path, phase: str, root: Path) -> str:
    """The command that restores this phase's lost record from berth, without caller-supplied ids."""
    return shlex.join(["python3", str(Path(__file__).resolve()), "repair", "--session-dir", str(session_dir),
                       "--phase", phase, "--repo", str(root)])


def missing_record_phases(phases: list[OpenPhase], scopes: list[str], root: Path) -> list[PhaseMissingRecord]:
    """Open phases owning edited paths whose reservation records have been lost."""
    attribution = attribute(phases, scopes, root)
    if isinstance(attribution, NoOpenPhaseHere):
        return []
    owners = attribution.by_phase
    return [PhaseMissingRecord(phase.phase, phase.directory) for phase in owners
            if not (phase.directory / STATE_FILE).is_file()]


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
    result = _git_common_directory(root)
    if result.returncode == 0 and result.stdout.strip():
        journal = Path(result.stdout.strip()) / LEDGER_DIRECTORY / JOURNAL_FILE
        try:
            with journal.open(encoding="utf-8") as events:
                for line in events:
                    event = _object(cast(object, json.loads(line)))
                    if event.get("op") == "claim" and event.get("reservation_id") == reservation:
                        run = _string(_object(event.get("actor")).get("run"))
                        if run:
                            return run
                        break
        except (OSError, ValueError):
            pass
    raise StateRefused("reservation board is unreadable for the named coordination run")


def _repair_target_scopes(root: Path, target: str) -> tuple[ReservedScope, ...]:
    """Read the target's declared scopes with their file and tree kinds."""
    snapshot = _reservation_board_data(root, target, environment={**os.environ, SESSION_ENVIRONMENT: ""})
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
                       scope: ReservedScope, original: _MappedSession | _SessionMappingState) -> Acquisition:
    """Select an exact path the target already protects and confirm the new mapping."""
    answer = _check_berth(
        root, ["--reservation", target, "--rebind-run", run, "--path", "file:" + scope["path"]], phase_session)
    expected = _MappedSession(target, run)
    mapped = _read_session_mapping(root, phase_session)
    message = f"could not map the phase session to reservation {target}"
    if (answer.status not in (CLEAR, "malformed", "not_installed", "timed_out")
            and mapped is not _SessionMappingState.UNAVAILABLE and mapped == original):
        raise _RepairMappingUnchanged(f"{message}. {answer.message}" if answer.message else message)
    if mapped != expected:
        raise StateRefused(message)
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


def _report_repair_retry(detail: str, retry_command: str) -> int:
    print(f"phase reservation: {detail}", file=sys.stderr)
    _print_repair_retry(retry_command)
    return 1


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


class _UnchangedCheckout(NamedTuple):
    """The requested checkout already belongs to the phase."""


class _RepairCheckoutMove(NamedTuple):
    home: Path
    baseline: _RetainedBaseline | _FreshBaseline


class _RepairOrigin(NamedTuple):
    phase_session: str
    recorded_reservation: str
    mapping: _MappedSession | Literal[_SessionMappingState.ABSENT]


class _UnrecordedRepairOrigin(NamedTuple):
    """The marker has no evidence of the original mapping."""


class _PendingCheckoutMove(NamedTuple):
    source: Path
    destination: Path
    reservation: str
    origin: _RepairOrigin | _UnrecordedRepairOrigin


class _NoPendingCheckoutMove(NamedTuple):
    """The phase has no pending checkout move."""


def _read_pending_checkout_move(directory: Path) -> _PendingCheckoutMove | _NoPendingCheckoutMove:
    path = directory / PENDING_CHECKOUT_MOVE_FILE
    try:
        saved = _object(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    except FileNotFoundError:
        return _NoPendingCheckoutMove()
    except (OSError, ValueError) as error:
        raise StateRefused(f"cannot read the pending checkout move in {path}: {error}") from error
    source = Path(_string(saved.get("source")))
    destination = Path(_string(saved.get("destination")))
    reservation = _string(saved.get("reservation"))
    if not source.is_absolute() or not destination.is_absolute() or not reservation:
        raise StateRefused(f"invalid pending checkout move in {path}")
    if "origin" not in saved:
        return _PendingCheckoutMove(source, destination, reservation, _UnrecordedRepairOrigin())
    origin = _object(saved["origin"])
    phase_session = _string(origin.get("phase_session"))
    recorded = _string(origin.get("recorded_reservation"))
    mapping = (_SessionMappingState.ABSENT if "mapping" in origin and origin["mapping"] is None
               else _parse_mapped_session(origin.get("mapping")))
    if not phase_session or not recorded or mapping is _SessionMappingState.UNAVAILABLE:
        raise StateRefused(f"invalid original mapping for the pending checkout move in {path}")
    return _PendingCheckoutMove(source, destination, reservation, _RepairOrigin(phase_session, recorded, mapping))


def _named_repair_command(directory: Path, root: Path, target: str) -> str:
    return f"{repair_command(directory.parent.parent, directory.name, root)} --to {shlex.quote(target)}"


def _pending_checkout_move_refusal(directory: Path, pending: _PendingCheckoutMove) -> StateRefused:
    retry = _named_repair_command(directory, pending.destination, pending.reservation)
    return StateRefused(f"phase {directory.name} checkout move is pending. Run {retry}")


def _require_no_pending_checkout_move(directory: Path) -> None:
    pending = _read_pending_checkout_move(directory)
    if isinstance(pending, _PendingCheckoutMove):
        raise _pending_checkout_move_refusal(directory, pending)


def _write_pending_checkout_move(directory: Path, source: Path, destination: Path, target: str,
                                 origin: _RepairOrigin | _UnrecordedRepairOrigin) -> _PendingCheckoutMove:
    saved: dict[str, object] = {"source": str(source), "destination": str(destination), "reservation": target}
    if isinstance(origin, _RepairOrigin):
        saved["origin"] = {
            "phase_session": origin.phase_session, "recorded_reservation": origin.recorded_reservation,
            "mapping": origin.mapping._asdict() if isinstance(origin.mapping, _MappedSession) else None}
    write_text_atomic(directory / PENDING_CHECKOUT_MOVE_FILE, json.dumps(saved) + "\n")
    return _PendingCheckoutMove(source, destination, target, origin)


def _confirm_repair_directory(directory: Path, retry_command: str) -> bool:
    try:
        atomic_file.sync_folder(directory)
    except OSError as error:
        _ = _report_repair_retry(f"directory sync failed in {directory}. {error}", retry_command)
        return False
    return True


def _clear_pending_checkout_move(directory: Path, retry_command: str) -> bool:
    try:
        (directory / PENDING_CHECKOUT_MOVE_FILE).unlink()
    except OSError as error:
        _ = _report_repair_retry(f"Could not clear the pending checkout move. {error}", retry_command)
        return False
    return _confirm_repair_directory(directory, retry_command)


def _repair_to_reservation(session_dir: Path, directory: Path, root: Path, target: str) -> int:
    """Validate the named Active reservation and replace the record under the phase lock."""
    phase = directory.name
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
    pending = _read_pending_checkout_move(directory)
    if isinstance(pending, _PendingCheckoutMove) and (root, target) != (pending.destination, pending.reservation):
        raise _pending_checkout_move_refusal(directory, pending)
    current = phase_worktree(directory).root.resolve()
    home = _phase_run_home(directory) if current != root else _UnchangedCheckout()
    if isinstance(home, _PhaseRunHome):
        _require_model_worktree(root, home.unit)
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
    phase_session = phase_session_id(os.environ.get("CLAUDE_CODE_SESSION_ID", ""), phase)
    if not phase_session:
        raise StateRefused("phase session id is unavailable")
    files = _read_phase_files(directory)
    if not files:
        raise StateRefused(f"phase {phase} has no paths in its files list")
    scopes = _repair_target_scopes(root, target)
    for entry in files:
        if not any(_scope_covers_phase_entry(scope, entry) for scope in scopes):
            raise StateRefused(f"reservation {target} does not cover {entry!r} in the phase's files list")
    checkout = (_RepairCheckoutMove(home.root.resolve(), _prepare_checkout_baseline(directory, root))
                if isinstance(home, _PhaseRunHome) else home)
    retry_command = _named_repair_command(directory, root, target)
    switch_entry = _string(state.get(SWITCH_LOG_ENTRY))
    if old != target and not _complete_switch_log(directory, switch_entry, old, retry_command):
        return 1
    record_matches = (old == target and bool(_string(active.get("phase_start_head")))
                      and active.get("scopes") == list(scopes))
    mapping = _read_session_mapping(root, phase_session)
    if record_matches and mapping == _MappedSession(target, run):
        # Berth decodes the full index when a named board read supplies a session.
        session_board = _reservation_board_data(
            root, target, environment={**os.environ, SESSION_ENVIRONMENT: phase_session})
        if session_board.get("reservation_id") != target:
            mapping = _SessionMappingState.UNAVAILABLE
    needs_mapping = not record_matches or mapping != _MappedSession(target, run)
    if isinstance(pending, _PendingCheckoutMove):
        if not _confirm_repair_directory(directory, retry_command):
            return 1
    elif isinstance(checkout, _RepairCheckoutMove) or (record_matches and needs_mapping):
        # A matching record cannot show that a new mapping still needs confirmation.
        origin = (_UnrecordedRepairOrigin() if mapping is _SessionMappingState.UNAVAILABLE
                  else _RepairOrigin(phase_session, old, mapping))
        try:
            pending = _write_pending_checkout_move(directory, current, root, target, origin)
        except OSError as error:
            return _report_repair_retry(f"Could not confirm the pending checkout move. {error}", retry_command)
    status = 0
    if needs_mapping or isinstance(pending, _PendingCheckoutMove):
        original = _SessionMappingState.UNAVAILABLE
        if (isinstance(pending, _PendingCheckoutMove) and isinstance(pending.origin, _RepairOrigin)
                and current == pending.source and old == pending.origin.recorded_reservation
                and phase_session == pending.origin.phase_session):
            original = pending.origin.mapping
        try:
            acquisition = _map_repair_target(root, phase_session, target, run, scopes[0], original)
        except RepairTargetMappedWithoutConfirmation as error:
            if old == target:
                return _report_repair_retry(str(error), retry_command)
            return _report_repair_record_pending(old, target, str(error), retry_command)
        except _RepairMappingUnchanged:
            if isinstance(pending, _PendingCheckoutMove) and not _clear_pending_checkout_move(directory, retry_command):
                return 1
            raise
        except StateRefused as refused:
            if isinstance(pending, _PendingCheckoutMove):
                return _report_repair_retry(str(refused), retry_command)
            raise
        if needs_mapping:
            replacement = _active_state(phase, acquisition, scopes=scopes)
            if old != target:
                switch_entry = (f"{datetime.now(timezone.utc).isoformat()} phase={phase} old_reservation_id={old} "
                                + f"new_reservation_id={target} run_id={run} switch_id={uuid4()}")
            if switch_entry:
                replacement[SWITCH_LOG_ENTRY] = switch_entry
            try:
                _write_state(directory, replacement)
            except AtomicDurabilityUnconfirmed as error:
                print(f"phase reservation: record names {target}, but directory sync failed: {error.__cause__ or error}",
                      file=sys.stderr)
                status = 1
            except OSError as error:
                return _report_repair_record_pending(
                    old, target, f"Could not replace the record. {error.__cause__ or error}", retry_command)
    if isinstance(checkout, _RepairCheckoutMove):
        try:
            # Keep the old checkout visible until the baseline is complete.
            if isinstance(checkout.baseline, _FreshBaseline):
                _write_fresh_baseline(directory, checkout.baseline)
            _write_checkout_override(directory, root, checkout.home)
        except OSError as error:
            return _report_repair_retry(
                f"record names {target}. Could not confirm the checkout in {root}. {error}", retry_command)
    if not _complete_switch_log(directory, switch_entry, target, retry_command):
        return 1
    if status:
        _print_repair_retry(retry_command)
        return status
    if not _confirm_repair_directory(directory, retry_command):
        return 1
    if isinstance(pending, _PendingCheckoutMove) and not _clear_pending_checkout_move(directory, retry_command):
        return 1
    if old == target:
        print(f"phase reservation: Active, reservation {target} already recorded")
    else:
        print(f"phase reservation: Active, changed reservation {old} to {target}")
    return 0


def _repair_record(session_dir: Path, phase: str, directory: Path, root: Path) -> int:
    """Restore the phase record from the board under the phase lock, so a checkpoint never interleaves."""
    try:
        _require_no_pending_checkout_move(directory)
    except StateRefused as refused:
        print(f"phase reservation: {refused}", file=sys.stderr)
        return 2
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
    source = phase_session_id(session_id, phase)
    mapped = session_reservation(root, source)
    if mapped is None and session_id and all(each.directory == directory for each in open_phases(session_dir)):
        source = session_id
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


def changed_since_baseline(root: Path, baseline: str) -> list[str]:
    """Every path the phase changed, deleted or added since its baseline, untracked files included.

    Only the branch's own commits count. A merge adds only a path its result changes from every
    parent, as a hand-resolved conflict: the paths it brings from another branch are not the phase's.
    """
    paths: list[str] = []
    for command in (["log", "--first-parent", "--diff-merges=dense-combined", "--no-renames", "--name-only",
                     "--format=", f"{baseline}..HEAD"],
                    ["diff", "--name-only", "--no-renames", "HEAD"],
                    ["ls-files", "--others", "--exclude-standard"]):
        result = subprocess.run(["git", "-C", str(root), *command], capture_output=True, text=True,
                                check=False, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            raise SystemExit(f"git {' '.join(command)} failed: {result.stderr.strip()}")
        paths.extend(line for line in result.stdout.splitlines() if line and line not in paths)
    return paths


def _record_active_command(args: argparse.Namespace) -> int:
    session_dir = Path(cast(str, args.session_dir))
    directory = phase_directory(session_dir, cast(str, args.phase))
    if not (directory / STATE_FILE).is_file() and not (session_dir / STATE_FILE).is_file():
        print("phase reservation: no state; nothing to record")
        return 0
    with phase_lock(directory):
        try:
            _require_no_pending_checkout_move(directory)
        except StateRefused as refused:
            print(f"phase reservation: {refused}", file=sys.stderr)
            return 2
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
    if recorded and status in ("active", ""):
        # A board that cannot be read leaves the record to drift, which names the failure.
        print(f"phase reservation: Active, reservation {recorded} is {status or 'unread'} on the board")
        return 0
    baseline_file = phase.directory / BASELINE_FILE
    baseline = baseline_file.read_text(encoding="utf-8").strip() if baseline_file.is_file() else ""
    if root is None or not baseline:
        raise SystemExit("phase reservation: no repository or no phase baseline to compare against")
    # Paths a sibling phase owns, or no phase owns, are that phase's or the director's to answer.
    attribution = attribute(phases, changed_since_baseline(root, baseline), root)
    if isinstance(attribution, NoOpenPhaseHere):
        print("phase reservation: no open phase in this worktree; nothing to record")
        return 0
    scopes = attribution.by_phase.get(phase, [])
    stale = f"reservation {recorded} is {status} on the board"
    if not scopes:
        if recorded:
            print(f"phase reservation: {stale}, and nothing of this phase changed since its baseline",
                  file=sys.stderr)
            return 1
        print("phase reservation: nothing of this phase changed since its baseline; still awaiting first touch")
        return 0
    session_id = staff.caller_identity()
    answer = check(root, scopes, phase_session_id(session_id, phase.phase))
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
    if not isinstance(acquisition, Acquisition) or acquisition.reservation_id == recorded:
        if recorded:
            print(f"phase reservation: {stale}, and no live reservation of this phase replaces it", file=sys.stderr)
            return 1
        print("phase reservation: a sibling phase's reservation holds every changed path; still awaiting first touch")
        return 0
    print(f"phase reservation: Active, reservation {acquisition.reservation_id}"
          + (f"; {stale}" if recorded else ""))
    return 0


def _claim_command(args: argparse.Namespace) -> int:
    """Choose the checkout and claim the phase's listed files before dispatch.

    A launch uses the recorded checkout if the phase has one.
    The first edit claims any paths listed as directories.
    """
    session_dir = Path(cast(str, args.session_dir))
    directory = phase_directory(session_dir, cast(str, args.phase))
    repo_argument = cast(str | None, args.repo)
    launch_cwd = cast(str | None, args.launch_cwd)
    start_argument = repo_argument if repo_argument is not None else launch_cwd
    start = Path(start_argument) if start_argument is not None else WORKING_DIRECTORY
    try:
        unit, home_path = _phase_run_home(directory)
        home = _PhaseRunHome(unit, home_path.resolve())
        _require_model_worktree(home.root, home.unit, fix=MOVE_UNIT_HOME)
        requested = repository_root(start)
        if requested is not None or _has_recorded_checkout(directory):
            with phase_lock(directory):
                root = _record_claim_checkout(directory, requested.resolve() if requested is not None else None, home,
                                              repo_argument=repo_argument, launch=launch_cwd is not None)
                if root is not None:
                    return _claim_files_locked(session_dir, directory, root)
        if start.resolve().is_relative_to(copy_record.worktree_root()):
            raise StateRefused(f"{start}: Git cannot read this path inside the worktree model")
        if repo_argument is not None:
            raise StateRefused(f"{repo_argument}: --repo does not name a Git checkout")
        if launch_cwd is not None:
            raise StateRefused(f"{launch_cwd}: --launch-cwd does not name a Git checkout")
    except (StateRefused, OSError) as refused:
        print(f"phase_reservation: {refused}", file=sys.stderr)
        return 2
    print("phase reservation: no repository or no files to claim; still awaiting first touch")
    return 0


def _claim_files_locked(session_dir: Path, directory: Path, root: Path) -> int:
    """Check the phase's listed files while the checkout is locked."""
    phases = open_phases(session_dir)
    phase = next((open_phase for open_phase in phases if open_phase.directory == directory), None)
    state = read_state(phase.directory) if phase is not None else {}
    if phase is None or _string(state.get("kind")) != AWAITING_FIRST_TOUCH:
        print(f"phase reservation: {_string(state.get('kind')) or 'no state'}; nothing to claim")
        return 0
    scopes = [entry for entry in _phase_files(phase) if not entry.endswith("/")]
    if not scopes:
        print("phase reservation: no repository or no files to claim; still awaiting first touch")
        return 0
    session_id = staff.caller_identity()
    answer = phase_check(root, scopes, session_id, phase)
    if answer.status in FAILS_OPEN:
        print(f"phase reservation: cargo-berth check answered {answer.status}; still awaiting first touch")
        return 0
    if answer.status != CLEAR:
        print(f"phase reservation: cargo-berth check answered {answer.status}: {answer.message}", file=sys.stderr)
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


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record-active", help="write Active for a first touch the hook did not see")
    _ = record.add_argument("--session-dir", required=True)
    _ = record.add_argument("--phase", required=True)
    _ = record.add_argument("--repo", default=".")
    claim = commands.add_parser("claim", help="acquire a phase's reservation over its files before its workers open")
    _ = claim.add_argument("--session-dir", required=True)
    _ = claim.add_argument("--phase", required=True)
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
    done = commands.add_parser("committed", help="replace Active with the pending release of a checkpoint commit")
    _ = done.add_argument("--commit", required=True, help="any name of the checkpoint commit; its full object id is recorded")
    _ = done.add_argument("--ticket", default="", help="a style ticket whose merge releases the reservation")
    _ = done.add_argument("--repo", default=".")
    cleared = commands.add_parser("clear", help="delete a phase's state that owns no reservation, or a confirmed release")
    _ = cleared.add_argument("--released", default="", help="any name of the released checkpoint commit")
    _ = cleared.add_argument("--repo", default=".")
    held = commands.add_parser("release-held", help="release the reservation a style ticket's checkpoint kept, at its merge")
    _ = held.add_argument("--ticket", required=True)
    _ = held.add_argument("--merged", required=True, help="any name of the commit the ticket's merge brings in")
    for each in (enrolled, done, cleared, held):
        _ = each.add_argument("--session-dir", required=True)
        _ = each.add_argument("--phase", required=True)
    args = parser.parse_args(argv)
    command = cast(str, args.command)
    if command in ("enroll", "committed", "clear", "release-held"):
        return _state_command(command, args)
    if command == "repair":
        return _repair_command(args)
    return _claim_command(args) if command == "claim" else _record_active_command(args)


def _state_command(command: str, args: argparse.Namespace) -> int:
    phase = cast(str, args.phase)
    phase_dir = phase_directory(Path(cast(str, args.session_dir)), phase)
    try:
        if command == "enroll":
            print(f"phase {phase}: {enroll(phase_dir, phase, cast(str, args.board))}")
        elif command == "committed":
            ticket = cast(str, args.ticket)
            repo = Path(cast(str, args.repo))
            committed(phase_dir, commit_id(repo, cast(str, args.commit)), ticket, repository_root(repo) if ticket else None)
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
