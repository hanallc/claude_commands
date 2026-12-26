"""Keep evidence of completed unit retirements separate from open journals."""
from __future__ import annotations

import json
import stat
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import time_ns
from typing import cast

from scripts.agents import staff_record
from scripts.lib import atomic_file, removal_guard
from scripts.message.review_hold import retirement_journal_folder
from scripts.production import staff


@dataclass(frozen=True)
class RetiredUnit:
    staff_id: staff.StaffId
    name: str
    former_names: tuple[str, ...]
    retired_ns: int
    # The showrunner that the unit reported to. An empty ID means that no showrunner is known.
    parent: staff.StaffId = staff.StaffId("")


@dataclass(frozen=True)
class RetirementHistory:
    records: tuple[RetiredUnit, ...]
    problems: tuple[str, ...]


@dataclass(frozen=True)
class CleanupNames:
    names: frozenset[str]
    problems: tuple[str, ...]


def record_folder() -> Path:
    return retirement_journal_folder().with_name("retired_units")


def _path(identity: staff.StaffId) -> Path:
    if not staff_record.valid_staff_id(identity):
        raise ValueError(f"invalid staff ID: {identity!r}")
    folder = record_folder()
    if folder.is_symlink():
        raise ValueError(f"{folder} is a symbolic link")
    return folder / f"{identity}.json"


def _files(folder: Path) -> list[Path]:
    try:
        mode = folder.lstat().st_mode
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(mode):
        raise ValueError(f"{folder} is not a directory")
    return sorted(path for path in folder.iterdir() if path.suffix == ".json")


def _fields(path: Path) -> dict[str, object]:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("expected a regular file")
    raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(raw, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], raw)


def _unit_name(value: object) -> str:
    if not isinstance(value, str) or value in (".", ".."):
        raise ValueError("invalid unit name")
    staff.validate_name("unit", value)
    return value


def _read(path: Path) -> RetiredUnit:
    fields = _fields(path)
    if fields.keys() - {"parent"} != {"staff_id", "name", "former_names", "retired_ns"}:
        raise ValueError("invalid retirement fields")
    identity = staff.StaffId(path.stem)
    if not staff_record.valid_staff_id(identity):
        raise ValueError("invalid staff ID")
    if fields["staff_id"] != identity:
        raise ValueError("staff ID differs from the file name")
    former = fields["former_names"]
    if not isinstance(former, list):
        raise ValueError("expected a list of former names")
    retired = fields["retired_ns"]
    if type(retired) is not int or retired <= 0:
        raise ValueError("invalid retirement time")
    parent = fields.get("parent", "")
    if not isinstance(parent, str) or (parent and not staff_record.valid_staff_id(parent)):
        raise ValueError("invalid parent staff ID")
    return RetiredUnit(identity, _unit_name(fields["name"]),
                       tuple(_unit_name(name) for name in cast(list[object], former)), retired, staff.StaffId(parent))


def record_retirement(row: staff.StaffRow) -> None:
    """Keep the recorded time unless the unit adds a name."""
    if row.kind != "unit":
        return
    with staff.retain_local_staff_read():
        current = staff.authority_snapshot()
    if (current.completeness != staff.StaffCompleteness.COMPLETE or current.by_id(row.id) is not None
            or row.id in current.retirement_cleanup):
        raise staff.StaffRefused(f"{row.id}: staff cannot confirm retirement")
    _publish(row)


def record_legacy_retirement(row: staff.StaffRow) -> None:
    """Save the retired names if the row still matches or staff already removed it."""
    if row.kind != "unit":
        return
    with staff.retain_local_staff_read():
        current = staff.authority_snapshot()
    if current.completeness != staff.StaffCompleteness.COMPLETE or not isinstance(row.worktree, staff.RemovedWorktree):
        raise staff.StaffRefused(f"{row.id}: cannot confirm the retired staff row")
    saved = current.by_id(row.id)
    if saved is None or saved == row:
        _publish(row)


def _publish(row: staff.StaffRow) -> None:
    path = _path(row.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not stat.S_ISDIR(path.parent.lstat().st_mode):
        raise ValueError(f"{path.parent} is not a directory")
    parent = row.parent.id if isinstance(row.parent, staff.ReportsTo) else staff.StaffId("")
    record = RetiredUnit(row.id, _unit_name(row.name), tuple(map(_unit_name, row.former_names)), time_ns(), parent)
    if not atomic_file.create_text_atomic(path, json.dumps(asdict(record)) + "\n"):
        prior = _read(path)
        known = (prior.name, *prior.former_names)
        if set(row.current_and_former_names).issubset(known):
            atomic_file.sync_folder(path.parent)
        else:
            names = dict.fromkeys((*known, *record.former_names))
            former = tuple(name for name in names if name != record.name)
            updated = replace(record, former_names=former)
            atomic_file.write_text_atomic(path, json.dumps(asdict(updated)) + "\n")
    atomic_file.sync_folder(path.parent.parent)


def delete_record(identity: staff.StaffId) -> None:
    path = _path(identity)
    path.unlink()
    atomic_file.sync_folder(path.parent)


READ_ERRORS = (OSError, ValueError, staff.StaffRefused, RecursionError, TypeError, KeyError)


def read_records() -> RetirementHistory:
    records: list[RetiredUnit] = []
    problems: list[str] = []
    try:
        for path in _files(record_folder()):
            try:
                records.append(_read(path))
            except READ_ERRORS as error:
                problems.append(f"{path}: {error}")
    except READ_ERRORS as error:
        problems.append(f"{record_folder()}: {error}")
    return RetirementHistory(tuple(records), tuple(problems))


def parent_of(name: str) -> staff.StaffId:
    """Return the showrunner of the last retired unit of this name. An empty ID means that no showrunner is known."""
    records = [record for record in read_records().records
               if name.casefold() in (known.casefold() for known in (record.name, *record.former_names))]
    return max(records, key=lambda record: record.retired_ns).parent if records else staff.StaffId("")


def parent_of_id(identity: staff.StaffId) -> staff.StaffId:
    """Return the showrunner of this retired unit. An empty ID means that no showrunner is known."""
    return next((record.parent for record in read_records().records if record.staff_id == identity), staff.StaffId(""))


def free_names() -> CleanupNames:
    history = read_records()
    try:
        with staff.retain_local_staff_read():
            current = staff.authority_snapshot()
        if current.completeness != staff.StaffCompleteness.COMPLETE:
            raise ValueError("incomplete staff record")
        owners = {row.id: row for row in current.all_rows}
        for path in _files(retirement_journal_folder()):
            try:
                row = staff.StaffRow.from_json(_fields(path).get("completed_row"))
                if row.kind not in ("unit", "test_unit", "showrunner", "test_showrunner"):
                    raise ValueError("unexpected retirement role")
                for name in row.current_and_former_names:
                    _ = _unit_name(name)
                if row.id != path.stem:
                    raise ValueError("journal staff ID differs from the file name")
            except READ_ERRORS as error:
                raise ValueError(f"{path}: {error}") from error
            owners[row.id] = row
        # Receipts contain IDs, not names. An unresolved ID can hide any alias.
        for identity, receipt in current.retirement_cleanup.items():
            if isinstance(receipt, staff.ShowrunnerRetirementReceipt):
                continue
            if identity not in owners or owners[identity].kind not in ("unit", "test_unit"):
                raise ValueError(f"no staff row or journal identifies retirement names for {identity}")
    except READ_ERRORS as error:
        return CleanupNames(frozenset(), (*history.problems, f"cannot check staff and retirement journals: {error}"))
    held = {name.casefold() for row in (*current.all_rows, *owners.values()) for name in row.current_and_former_names}
    names = frozenset(name.casefold() for record in history.records for name in (record.name, *record.former_names))
    return CleanupNames(names - held - removal_guard.RESERVED_UNIT_NAMES, history.problems)
