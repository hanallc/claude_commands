"""Create, rename, and retire a producer."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import cast
from urllib.parse import quote
from uuid import uuid4

from scripts.production import list_records
from scripts.agents import pane_record, producer_creation, remote, restart, restart_support, shutdown_record, stop_resume
from scripts.herdr import pane_reader, herdr
from scripts.herdr.place import HerdrPlace
from scripts.lib import atomic_file, build_folders, models_registry, session_move
from scripts.maintenance.vault_save import install_producer_media_rules
from scripts.message import roster
from scripts.production import broadcast, staff
from scripts.worktree import worktree_links
from scripts.production.development_roles import base_kind, is_test_kind

REPOSITORY = Path(__file__).resolve().parents[2]
TEMPLATE = REPOSITORY / "templates/producer/README.md"
AGENTS_PROGRAM = REPOSITORY / "scripts/agents/shutdown.py"
RETIRE_SOURCE = "agents retire"
# Only these standard files can go with a retired test producer.
TEST_PRODUCER_FILES = frozenset({"README.md", ".gitignore", "handoff.md"})


def _path(operation: str, key: str) -> Path:
    return pane_record.record_directory() / f".producer-{operation}-{quote(key, safe='')}"


def _read(path: Path) -> dict[str, object]:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{path}: invalid producer operation")
    return cast(dict[str, object], value)


def _write(path: Path, values: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text_atomic(path, json.dumps(values, sort_keys=True) + "\n")


def _text(values: Mapping[str, object], key: str) -> str:
    value = values.get(key)
    if not isinstance(value, str):
        raise ValueError(f"the producer operation lacks {key}")
    return value


def _producer_rows(record: staff.StaffSnapshot, name: str) -> list[staff.StaffRow]:
    return [row for row in record.all_rows if base_kind(row.kind) == "producer" and name in (row.name, row.id, row.current_session)]


def lookup(name: str, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    matches = _producer_rows(record, name)
    if len(matches) > 1:
        raise staff.StaffRefused(f"{name}: several producers match; use a staff id")
    return matches[0] if matches else None


def pending_rename(old: str) -> bool:
    return _path("rename", old).exists()


def forget_absent_producer_rename(old: str, new: str) -> None:
    """Remove a saved rename whose producer has no staff row, so the member that has the name now can be renamed."""
    path = _path("rename", old)
    if not path.exists():
        return
    with staff.slot_operation("producer-lifecycle", old):
        saved = _read(path)
        if not saved:
            return
        record = staff.authority_snapshot()
        if record.by_id(staff.StaffId(_text(saved, "staff"))) is not None:
            return
        if record.completeness is not staff.StaffCompleteness.COMPLETE:
            raise ValueError(f"{path}: incomplete staff record. Run agents rename {old} {new} again.")
        _complete_vault_lines(path, saved, f"agents rename {old} {new}",
                              old_name_in_use=any(row.name == saved.get("old") for row in record.all_rows))
        path.unlink(missing_ok=True)


def pending_test_rename_reference(old: str, new: str, record: staff.StaffSnapshot) -> staff.StaffId | None:
    """Find the journal when a retry uses the original test producer name."""
    row = lookup(new, record)
    if row is None or row.name != new or not is_test_kind(row.kind):
        return None
    for reference in dict.fromkeys((row.id, row.current_session)):
        saved = _read(_path("rename", reference))
        if (saved.get("staff"), saved.get("old"), saved.get("name")) == (row.id, old, new):
            return reference
    return None


def require_free_name(name: str, record: staff.StaffSnapshot, *,
                       own: staff.StaffRow | None = None, pane: str = "") -> None:
    """Refuse a name that a staff row holds now or held before, or that a live session holds.

    A machine that is not reached (the Mac is off, for example) does not stop the launch: its named
    sessions have staff rows, and the staff record is read first.
    """
    key = name.casefold()
    if any(key in (held.casefold() for held in row.current_and_former_names) and (own is None or row.id != own.id)
           for row in record.all_rows):
        raise ValueError(f"{name}: another staff row has this name")
    report = roster.roster(os.environ, roster.AllMachines(), membership=record)
    for row in report.entries:
        names = {row.name.casefold()}
        if isinstance(row.registry_name, roster.RegistryName):
            names.add(row.registry_name.value.casefold())
        if key not in names:
            continue
        if own is not None and (row.session == roster.ClaudeSession(own.current_session)
                                or row.thread == roster.CodexThread(own.current_session)):
            continue
        if pane and row.machine == remote.local_machine() and isinstance(row.pane, HerdrPlace) and row.pane.pane == pane:
            continue
        raise ValueError(f"{name}: a live session has this name")
    problems = [problem for problem in report.problems if not isinstance(problem, roster.PeerNotReachedProblem)]
    if problems:
        raise ValueError(f"{name}: cannot check live session names: {problems[0]}")
    for problem in report.problems:
        if isinstance(problem, roster.PeerNotReachedProblem):
            print(f"{name}: live session names not checked on {problem}; the staff record was checked",
                  file=sys.stderr)


def _print_started(row: staff.StaffRow, account: str, tab: str) -> None:
    print(f"{row.name}: staff {row.id}, account {account}, tab {tab}")


def tell_list_producer(row: staff.StaffRow, job: str) -> None:
    """Tell the List producer about a regular producer once per staff ID."""
    if is_test_kind(row.kind):
        print(f"{row.name}: test producers send no notice to the List producer.")
        return
    try:
        keeper = staff.list_keeper_id()
    except staff.ListKeeperUnset as error:
        print(f"{row.name}: no notice to the List producer: {error}", file=sys.stderr)
        return
    if keeper == row.id:
        return
    text = f"Added producer {row.name} with staff ID {row.id}. Job is {job or 'No job supplied'}."
    try:
        outcome = restart_support.send_message(keeper, "producer added", text, key=f"producer-added-{row.id}",
                                               repeat_minutes=1440, recipient_kind="producer")
    except RuntimeError as error:
        raise ValueError(f"{row.name}: the List producer notice failed: {error}. Repeat the command.") from error
    if outcome["kind"] not in ("sent", "queued", "kept", "acknowledged", "accepted", "previously sent",
                               "window skipped"):
        raise ValueError(f"{row.name}: the List producer notice is unconfirmed: {outcome}. Repeat the command.")


def _create_readme(path: Path, text: str) -> None:
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if not atomic_file.create_text_atomic(path, text) and not path.is_file():
        raise FileExistsError(f"{path}: the README path is occupied")


def check_request(name: str, job: str) -> None:
    producer_creation.check_name(name)
    if len(job.splitlines()) > 1 or "\n" in job or "\r" in job:
        raise ValueError("--job must contain one line")


def producer_readme(name: str, job: str) -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    values = {"name": name, "job": job}
    return re.sub(r"\{(name|job)\}", lambda match: values[match[1]], template)


def prepare_folder(folder: Path, readme: str) -> None:
    _create_readme(folder / "README.md", readme)
    install_producer_media_rules(folder)


def add(name: str, *, job: str = "") -> int:
    """Save the creation request before it changes the registry or document."""
    check_request(name, job)
    folder = stop_resume.producer_folder(name)
    path = producer_creation.record_path(name)
    with producer_creation.operation(name):
        record = staff.initial_snapshot()
        matches = [row for row in _producer_rows(record, name) if row.name == name]
        if len(matches) > 1:
            raise ValueError(f"{name}: several producer rows have this name")
        own = matches[0] if matches else None
        saved = producer_creation.read_record(path)
        current_marker = producer_creation.require_record(name, saved)
        if saved:
            folder = Path(_text(saved, "folder"))
            if job and job != _text(saved, "job"):
                raise ValueError(f"{name}: retry the creation with its original options")
            if "staff" in saved:
                if own is None or own.id != _text(saved, "staff"):
                    raise ValueError(f"{name}: the saved creation belongs to another staff state")
                if isinstance(saved.get("opening_confirmed"), str):
                    tell_list_producer(own, _text(saved, "job"))
                    _print_started(own, _text(saved, "account"), _text(saved, "tab"))
                    return 0
            if own is not None and (own.doc != staff.LiveDoc(remote.local_machine(), folder)
                                    or own.worktree != staff.PresentWorktree(remote.local_machine(), folder)):
                raise ValueError(f"{name}: another staff row has this name")
            reservation = _read(stop_resume.producer_admission_record(name))
            require_free_name(name, record, own=own, pane=_text(reservation, "pane") if reservation else "")
        else:
            require_free_name(name, record)
            _ = models_registry.producer_launch_settings(name=name, kind=staff.admission_kind("producer", name))
            readme = producer_readme(name, job)
            saved = {"job": job, "readme": readme, "folder": str(folder),
                     "opening_since": datetime.now(timezone.utc).isoformat(), "creation_id": uuid4().hex}
            producer_creation.write_record(path, saved)
        if current_marker is None and not isinstance(saved.get("opening_confirmed"), str):
            producer_creation.claim(name, producer_creation.marker_for(saved))
        prepare_folder(folder, _text(saved, "readme"))
        request = stop_resume.ProducerFirstStart(name, folder)
        result = stop_resume._locked_first_producer_resume(request, to="")  # pyright: ignore[reportPrivateUsage]
        if not isinstance(result, stop_resume.ClaudeUp):
            raise ValueError(result.reason if isinstance(result, stop_resume.ResumeFailed) else f"{name}: first start failed")
        admitted = staff.initial_snapshot().by_current_session(result.session_id)
        if admitted is None or admitted.name != name or base_kind(admitted.kind) != "producer":
            raise ValueError(f"{name}: the first start did not record the producer")
        producer_creation.write_record(path, {**producer_creation.read_record(path), "staff": admitted.id,
                                               "account": result.account, "tab": result.pane_id})
        tell_list_producer(admitted, _text(saved, "job"))
        _print_started(admitted, result.account, result.pane_id)
        return 0


def _creation_is_of(row: staff.StaffRow, saved: Mapping[str, object]) -> bool:
    if "staff" in saved:
        return saved["staff"] == row.id
    # The start saves the conversation before add-producer saves the staff ID.
    return saved.get("opening_confirmed") in (row.id, row.current_session)


def _cast_is_of(row: staff.StaffRow, saved: Mapping[str, object]) -> bool:
    return (saved.get("staff") == row.id
            or (saved.get("stage") == "started" and saved.get("identity") in (row.id, row.current_session)))


def _clone_is_of(row: staff.StaffRow, saved: Mapping[str, object]) -> bool:
    return saved.get("native") in (row.id, row.current_session)


def _rename_is_of(row: staff.StaffRow, saved: Mapping[str, object]) -> bool:
    return saved.get("staff") == row.id


def _name_is_free(name: str, record: staff.StaffSnapshot) -> bool:
    """Tell if no staff row and no open creation has the name."""
    held = {held.casefold() for row in record.all_rows for held in row.current_and_former_names}
    return (name.casefold() not in held
            and staff.producer_creation_registry("read", name) is staff.ProducerCreationRegistryStatus.ABSENT)


def _forget_producer_creation(row: staff.StaffRow) -> None:
    """Remove the producer's own start and rename records, so another producer can use its names."""
    for name in dict.fromkeys((*row.current_and_former_names, _document_folder(row).name)):
        is_free = partial(_name_is_free, name)
        with staff.slot_operation("producer-first-" + name, name):
            for path, is_own in ((producer_creation.record_path(name), _creation_is_of),
                                 (producer_creation.cast_path(name), _cast_is_of),
                                 (producer_creation.clone_path(name), _clone_is_of)):
                _forget_own_record(row, path, is_own, is_free)
            path = _path("rename", name)
            _forget_own_record(row, path, _rename_is_of, is_free,
                               before_remove=partial(_complete_retired_vault_lines, row, path))
    # A rename command can give an ID as the old name, and the conversation ID can change later.
    # The content names the owner, not the file name. A damaged record names no owner and blocks no name.
    for path in sorted(pane_record.record_directory().glob(".producer-rename-*")):
        try:
            saved = producer_creation.read_record(path)
        except (OSError, ValueError):
            continue
        if _rename_is_of(row, saved):
            _complete_retired_vault_lines(row, path, saved)
            path.unlink(missing_ok=True)


def _complete_retired_vault_lines(row: staff.StaffRow, path: Path, saved: Mapping[str, object]) -> None:
    _complete_vault_lines(path, saved, f"agents retire {row.id}", row_folder=_document_folder(row))


def _forget_own_record(row: staff.StaffRow, path: Path,
                       is_own: Callable[[staff.StaffRow, Mapping[str, object]], bool],
                       is_free: Callable[[staff.StaffSnapshot], bool], *,
                       before_remove: Callable[[Mapping[str, object]], None] = lambda _saved: None) -> None:
    """Remove the record if the producer owns it, or if it is damaged and its name is free."""
    if not path.exists():
        return
    try:
        saved = producer_creation.read_record(path)
        remove = is_own(row, saved)
    except ValueError as error:
        # A damaged record names no owner. No start can use it.
        record = staff.authority_snapshot()
        if record.completeness is not staff.StaffCompleteness.COMPLETE:
            raise ValueError(f"{path}: incomplete staff record. Run agents retire {row.id} again.") from error
        remove = is_free(record)
        result = ("removed a damaged record: " + " ".join(str(error).splitlines()) if remove
                  else "kept a damaged record: the name is in use")
        print(f"anomaly: {path}: {result}", file=sys.stderr)
    else:
        if remove:
            before_remove(saved)
    if remove:
        path.unlink(missing_ok=True)


def _list_keeper_id(record: staff.StaffSnapshot, action: str) -> staff.StaffId:
    """Refuse the producer change when page.list.owner gives no staff ID of a producer row (List 3016)."""
    try:
        return staff.require_list_producer_id(record.rows, action)
    except staff.StaffRefused as error:
        raise ValueError(str(error)) from error


def _protect_list_producer(row: staff.StaffRow, record: staff.StaffSnapshot, action: str) -> None:
    if row.id == _list_keeper_id(record, action):
        raise ValueError(f"{row.name}: keep the List producer")


def _document_folder(row: staff.StaffRow) -> Path:
    if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
        return row.doc.path
    return stop_resume.producer_folder(row.name)


def _require_local(row: staff.StaffRow) -> None:
    machine = stop_resume.member_machine(row)
    if machine and machine != remote.local_machine():
        raise ValueError(f"{row.name}: run the command on {machine}")


def pending_admission(name: str) -> bool:
    return (bool(name) and Path(name).name == name and name not in {".", ".."}
            and stop_resume.producer_admission_record(name).exists())


def _require_no_admission(name: str) -> None:
    if pending_admission(name):
        raise ValueError(f"{name}: producer admission is pending. Run agents resume {name} first.")


def rename(old: str, new: str, repair_displays: Callable[[staff.StaffRow, str], bool], *, journal_reference: str) -> int:
    """Move the document folder and the conversation to the new name, rename the row, and correct the vault paths.

    The journal keeps each step, so a rerun after an interruption continues from the first step not done.
    """
    producer_creation.check_name(new)
    path = _path("rename", journal_reference)
    hand_off = False
    with staff.slot_operation("producer-lifecycle", journal_reference):
        record = staff.initial_snapshot()
        saved = _read(path)
        if journal_reference != old and (not saved or _text(saved, "old") != old):
            raise ValueError(f"{old}: the saved producer rename changed")
        row = record.by_id(staff.StaffId(_text(saved, "staff"))) if saved else lookup(old, record)
        if row is None:
            _require_no_admission(old)
            if saved:
                raise ValueError(f"{path}: the saved rename no longer matches its producer")
            raise ValueError(f"{old}: no active producer")
        previous = _text(saved, "old") if saved else row.name
        if saved:
            if _text(saved, "name") != new:
                raise ValueError(f"{old}: retry the rename to {_text(saved, 'name')}")
            if (base_kind(row.kind) != "producer" or row.name not in (previous, new)
                    or journal_reference != old and journal_reference not in (row.id, row.current_session)):
                raise ValueError(f"{path}: the saved rename no longer matches its producer")
        if base_kind(row.kind) != "producer" or row.awaits_legacy_removal:
            raise ValueError(f"{old}: no active producer")
        _protect_list_producer(row, record, "renamed")
        _require_local(row)
        with (staff.slot_operation("producer-first-" + previous, previous),
              staff.slot_operation("producer-first-" + new, new),
              staff.row_operation(row.id)):
            _require_no_admission(previous)
            _require_no_admission(new)
            record = staff.initial_snapshot()
            row = record.by_id(row.id)
            if (row is None or base_kind(row.kind) != "producer" or row.name not in (previous, new)
                    or row.awaits_legacy_removal):
                raise ValueError(f"{old}: the producer changed before the rename")
            _require_local(row)
            folder = _document_folder(row)
            if saved:
                folder = Path(_text(saved, "folder"))
                require_free_name(new, record, own=row)
            elif row.name != new:
                require_free_name(new, record, own=row)
                destination = folder.with_name(new) if folder.name == row.name else folder
                if destination != folder and os.path.lexists(destination):
                    raise ValueError(f"{destination}: the folder exists")
                live = bool(restart.live_members([row], record))
                journal: dict[str, object] = {"staff": row.id, "name": new, "old": row.name, "folder": str(folder),
                                              "destination": str(destination), "live": live, "notice": uuid4().hex}
                saved = journal
                _write(path, saved)
            else:
                _ = repair_displays(row, previous)
                print(f"{row.name}: the document folder remains {folder}")
                return 0
            destination = _saved_destination(saved, folder)
            # The stop ends the session that runs this command, so that session hands the rest to a detached process.
            hand_off = _runs_in(row) and destination != folder and os.path.lexists(folder)
            if not hand_off:
                row = _move_and_rename(row, path, saved, destination, repair_displays)
                _notify_rename(row, path, saved, previous, destination)
                if destination != folder:
                    _require_no_old_path(folder, destination, f"agents rename {old} {new}")
                    print(f"{new}: {saved.get('rewritten', 0)} vault lines have the new folder path")
                path.unlink(missing_ok=True)
    if hand_off:
        # The locks are free now, so the detached process can take them.
        log = stop_resume.detach(["rename", old, new], "rename", program=AGENTS_PROGRAM)
        print(f"{previous}: this session runs the rename, so a detached process continues it. "
              + f"This session stops, and the same conversation starts as {new}. Log: {log}")
        return 0
    print(f"{new}: the document folder is {destination}")
    return 0


def _saved_destination(saved: Mapping[str, object], folder: Path) -> Path:
    """Give the new folder of a saved rename. A record without this value moves no folder."""
    return Path(value) if isinstance(value := saved.get("destination"), str) else folder


def _runs_in(row: staff.StaffRow) -> bool:
    """Tell if the session of the row runs this command."""
    callers = {os.environ.get("CLAUDE_CODE_SESSION_ID"), os.environ.get("CODEX_THREAD_ID")} - {None, ""}
    return str(row.current_session) in callers


def _move_and_rename(row: staff.StaffRow, path: Path, saved: dict[str, object], destination: Path,
                     repair_displays: Callable[[staff.StaffRow, str], bool]) -> staff.StaffRow:
    """Stop the session, move its folders, publish the paths, rename, and start the same conversation.

    The vault lines change while the session is stopped, so it starts with the new paths.
    """
    folder = Path(_text(saved, "folder"))
    previous = _text(saved, "old")
    client = herdr.Herdr(herdr.shared_session())
    if destination != folder and os.path.lexists(folder):
        if restart.live_members([row], staff.snapshot()):
            if saved.get("live") is not True:
                saved["live"] = True
                _write(path, saved)
            if not restart.stop_row(row, client):
                raise ValueError(f"{row.name}: the conversation did not stop")
        moves = worktree_links.transcript_moves(folder, destination, session=str(row.current_session))
        with moves.renaming():
            if os.path.lexists(destination):
                raise ValueError(f"{destination}: the folder exists")
            os.rename(folder, destination)
    row = _current(row)
    if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) and row.doc.path == folder != destination:
        row = staff.set_doc(row.id, replace(row.doc, path=destination), expected=row.doc)
    if isinstance(row.worktree, staff.PresentWorktree) and row.worktree.path == folder != destination:
        row = staff.set_worktree(row.id, replace(row.worktree, path=destination), expected=row.worktree)
    if row.name != _text(saved, "name"):
        row = staff.rename(row.id, _text(saved, "name"))
    _ = repair_displays(row, previous)
    if destination != folder and (lines := rewrite_old_paths(folder, destination)):
        earlier = saved.get("rewritten")
        saved["rewritten"] = lines + (earlier if isinstance(earlier, int) else 0)
        _write(path, saved)
    if saved.get("live") is True and not restart.live_members([row], staff.snapshot()):
        _ = restart.start_row(row, staff.snapshot(), client)
    return row


def _current(row: staff.StaffRow) -> staff.StaffRow:
    current = staff.snapshot().by_id(row.id)
    if current is None:
        raise ValueError(f"{row.name}: the producer row is missing")
    return current


class _GitGrepFailed(ValueError):
    """Git could not search the files."""


def _git_grep(directory: Path, *options: str) -> str:
    result = subprocess.run(["git", "-C", str(directory), "grep", "-l", "--no-color", "--no-full-name",
                             "--no-recurse-submodules", *options],
                            check=False, capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise _GitGrepFailed(f"{directory}: git grep failed: {result.stderr.strip()}")
    return result.stdout


def old_name_files(name: str) -> tuple[str, ...]:
    """List the tracked files that hold the name as a whole word."""
    return tuple(_git_grep(REPOSITORY, "-w", "-F", "-e", name).splitlines())


_ERE_SPECIAL = re.compile(r"[.\[\]()*+?{}|^$\\]")


def _vault(directory: Path) -> Path | None:
    top = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
                         check=False, capture_output=True, text=True)
    return None if top.returncode else Path(top.stdout.strip())


def _text_files(directory: Path, pattern: str, *options: str) -> tuple[Path, ...]:
    names = _git_grep(directory, "-z", "-I", *options, "-E", "-e", pattern)
    return tuple(directory / name for name in names.split("\0") if name)


def _vault_files(vault: Path, text: str, *options: str) -> tuple[Path, ...]:
    """List the vault files that hold the text at the start of a path part."""
    pattern = r"(^|[^[:alnum:]_.-])" + _ERE_SPECIAL.sub(r"\\\g<0>", text)
    return _text_files(vault, pattern, *options)


def _document_files(destination: Path, previous: str) -> tuple[Path, ...]:
    """Find the whole name only in the producer's document folder."""
    if _vault(destination) is None:
        return ()
    name = _ERE_SPECIAL.sub(r"\\\g<0>", previous)
    return _text_files(destination, rf"(^|[^[:alnum:]_-]){name}([^[:alnum:]_-]|$)", "--untracked")


def old_folder_files(folder: Path, destination: Path) -> tuple[str, ...]:
    """List the tracked vault files that link to the old document folder by its vault path."""
    vault = _vault(destination.parent)
    if vault is None or not folder.is_relative_to(vault):
        return ()
    return tuple(map(str, _vault_files(vault, folder.relative_to(vault).as_posix() + "/")))


def _full_path_text(folder: Path) -> str:
    """Give the part that each full spelling of the folder path has, for example hanadocs/NAME/."""
    return f"{folder.parent.name}/{folder.name}/"


def _old_path_files(folder: Path, destination: Path) -> tuple[Path, ...]:
    vault = _vault(destination.parent)
    return () if vault is None else _vault_files(vault, _full_path_text(folder), "--untracked")


class _FileChanged(Exception):
    """Another program wrote the file after this program read it."""


def _rewrite_file(path: Path, pattern: re.Pattern[bytes], new: bytes) -> int:
    """Replace the old path in one file, and return the number of changed lines."""
    while True:
        before = path.read_bytes()
        lines = before.splitlines(keepends=True)
        after = [pattern.sub(lambda _match: new, line) for line in lines]

        def require_unchanged(expected: bytes = before) -> None:
            if path.read_bytes() != expected:
                raise _FileChanged

        try:
            atomic_file.write_bytes_atomic(path, b"".join(after), before_replace=require_unchanged)
        except _FileChanged:
            continue
        return sum(old_line != new_line for old_line, new_line in zip(lines, after, strict=True))


def rewrite_old_paths(folder: Path, destination: Path) -> int:
    """Change each vault line that has the full path of the old folder. Never change the bare name."""
    pattern = re.compile(rb"(?<![\w.-])" + re.escape(_full_path_text(folder).encode()))
    changed = 0
    for path in _old_path_files(folder, destination):
        try:
            changed += _rewrite_file(path, pattern, _full_path_text(destination).encode())
        except OSError as error:
            # The producer must start again. The check at the end of the rename reports this file.
            print(f"{path}: the old folder path stays: {error}", file=sys.stderr)
    return changed


def _require_no_old_path(folder: Path, destination: Path, command: str) -> None:
    if remaining := _old_path_files(folder, destination):
        raise ValueError("\n".join((f"These vault files still have {_full_path_text(folder)}:", *map(str, remaining),
                                    f"Run {command} again.")))


def _complete_vault_lines(path: Path, saved: Mapping[str, object], command: str, *,
                          row_folder: Path | None = None, old_name_in_use: bool = False) -> None:
    """Correct the vault lines of a stopped rename before its record goes away.

    The lines change only if the old folder is gone and the new folder exists. A new producer can own a folder
    at the old path, here or on the other machine, so its lines must not change.
    A later rename can move the new folder. The folder of the staff row then gives the new path.
    """
    if not isinstance(value := saved.get("folder"), str):
        print(f"anomaly: {path}: the vault lines are not checked: the saved rename lacks folder", file=sys.stderr)
        return
    folder = Path(value)
    destination = _saved_destination(saved, folder)
    old_exists, new_exists = os.path.lexists(folder), os.path.lexists(destination)
    if destination == folder or old_exists and not new_exists:
        return
    if not old_exists and not new_exists and row_folder is not None and os.path.lexists(row_folder):
        destination, new_exists = row_folder, True
    state = ("both folders exist" if old_exists else "the two folders are missing" if not new_exists
             else f"another staff row has the name {saved.get('old')} now" if old_name_in_use else "")
    try:
        if state:
            if files := _old_path_files(folder, destination):
                print(f"anomaly: the rename from {folder} to {destination} stopped, and {state}. These vault files "
                      + f"still have {_full_path_text(folder)}: {', '.join(map(str, files))}", file=sys.stderr)
            return
        if lines := rewrite_old_paths(folder, destination):
            print(f"{destination.name}: {lines} vault lines have the new folder path")
        _require_no_old_path(folder, destination, command)
    except (OSError, UnicodeError, _GitGrepFailed) as error:
        raise ValueError(f"{error}. Run {command} again.") from error


def _notify_rename(row: staff.StaffRow, path: Path, saved: dict[str, object], previous: str, destination: Path) -> None:
    """Send the old-name and old-folder file lists to the renamed session, then tell each live session the new name."""
    notice = _text(saved, "notice")
    if saved.get("listed") is not True:
        folder = Path(_text(saved, "folder"))
        files = old_name_files(previous)
        documents = _document_files(destination, previous)
        lines = [f"These tracked files still name {previous}:", *files] if files else []
        if documents:
            lines.append(f"These files in {destination} still name {previous}:")
            lines.extend(str(file.relative_to(destination)) for file in documents)
        if folder != destination:
            listed = set(map(str, documents))
            links = [link for link in old_folder_files(folder, destination) if link not in listed]
            if links:
                lines.extend((f"These tracked vault files link to {folder}/:", *links))
        if lines:
            _send(_address(row), "\n".join((f"{previous} is now {row.name}. {lines[0]}", *lines[1:],
                                            "Correct them in your own commit. Do not change a file that records history.")),
                  f"producer-rename-files:{notice}", summary="producer rename")
        saved["listed"] = True
        _write(path, saved)
    if saved.get("notified") is not True:
        deliveries = broadcast.broadcast("agents rename", {broadcast.AllRoles(): f"{previous} is now {row.name}"},
                                         delivery_id=f"producer-rename:{notice}")
        _ = broadcast.report(deliveries)
        saved["notified"] = True
        _write(path, saved)


def _address(row: staff.StaffRow) -> str:
    prefix = "codex:" if models_registry.producer_launch_settings().kind == "codex" else "session:"
    return prefix + row.current_session


def _send(recipient: str, text: str, key: str, *, summary: str = "producer retirement") -> None:
    try:
        outcome = restart_support.send_message(recipient, summary, text, key=key, repeat_minutes=1440)
    except RuntimeError as error:
        raise ValueError(f"{recipient}: {error}") from error
    if outcome["kind"] not in ("sent", "queued", "kept", "acknowledged", "window skipped"):
        raise ValueError(f"{recipient}: handoff notice is unconfirmed: {outcome}")


def _request_handoff(row: staff.StaffRow, handoff: Path) -> None:
    receipt = _path("handoff", row.id)
    saved = _read(receipt)
    if not saved:
        saved = {"notice": uuid4().hex}
        _write(receipt, saved)
    if saved.get("sent") is not True:
        _send(_address(row),
              f"Write {handoff}. List each item, its state, and its open design points.",
              f"producer-handoff:{_text(saved, 'notice')}")
        _write(receipt, {**saved, "sent": True})


def _clear_retirement_state(identity: staff.StaffId) -> None:
    for operation in ("handoff", "retire"):
        _path(operation, identity).unlink(missing_ok=True)


def _remove_test_documents(row: staff.StaffRow) -> None:
    if not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
        return
    folder = row.doc.path
    try:
        if row.doc.machine != remote.local_machine():
            raise session_move.MoveRefused(f"documents belong to {row.doc.machine}")
        if folder.parent != stop_resume.producer_folder(row.name).parent or folder.name == "..":
            raise session_move.MoveRefused("the folder is outside the first level of the producer root")
        with staff.slot_operation("producer-first-" + folder.name, folder.name):
            record = staff.authority_snapshot()
            if record.completeness is not staff.StaffCompleteness.COMPLETE:
                raise ValueError("incomplete staff record")
            if record.by_id(row.id) is not None:
                raise ValueError("the producer still has a staff row")
            for other in record.all_rows:
                if isinstance(other.clone_of, staff.ProducerClone) and other.clone_of.source == row.id:
                    raise session_move.MoveRefused(f"{other.name} is a clone of this producer")
                for location in (other.doc, other.worktree):
                    if (isinstance(location, (staff.LiveDoc, staff.WrappedDoc, staff.PresentWorktree, staff.RemovedWorktree))
                            and (location.path.is_relative_to(folder) or location.path.resolve().is_relative_to(folder))):
                        raise session_move.MoveRefused(f"{other.name} uses this folder")
            if (pending_admission(folder.name) or producer_creation.record_path(folder.name).exists()
                    or producer_creation.cast_path(folder.name).exists()):
                raise session_move.MoveRefused("a producer start is pending")
            session_move.remove_retired_folder(folder.parent, folder.name, allowed=TEST_PRODUCER_FILES,
                                               before_remove=lambda: print(f"Removing {folder}", flush=True))
    except session_move.MoveRefused as error:
        print(f"Keeping {folder}. {error}")
    except (OSError, ValueError, staff.StaffRefused) as error:
        raise ValueError(f"{folder}: {error}. Run agents retire {row.id} again.") from error


def _complete_retirement_cleanup(row: staff.StaffRow, receipt: Path,
                                 cleanup_profile: Callable[[staff.StaffRow], None] | None) -> None:
    pane_record.forget_retired_producer(row)
    _forget_producer_creation(row)
    if cleanup_profile is not None:
        cleanup_profile(row)
    if row.kind == "test_producer":
        _remove_test_documents(row)
    staff.forget_retired_producer_state(row)
    _clear_retirement_state(row.id)
    receipt.unlink(missing_ok=True)
    print(f"{row.name}: retired")


def _retirement_completion_path(row: staff.StaffRow) -> Path:
    references = "@".join(sha256(value.encode()).hexdigest() for value in (row.name, row.current_session, row.id))
    return pane_record.record_directory() / f".producer-retired-{references}"


def finish_removed(reference: str, record: staff.StaffSnapshot, *,
                   cleanup_profile: Callable[[staff.StaffRow], None] | None = None) -> bool:
    """Clear receipts for a producer whose staff row is gone."""
    encoded = sha256(reference.encode()).hexdigest()
    paths = [path for path in pane_record.record_directory().glob(".producer-retired-*")
             if encoded in path.name.removeprefix(".producer-retired-").split("@")]
    legacy_path = _path("retire", reference)
    matches: dict[staff.StaffId, tuple[staff.StaffRow, Path]] = {}
    for path in (legacy_path, *paths):
        raw = _read(path).get("completed_row")
        if raw is None:
            continue
        row = staff.StaffRow.from_json(raw)
        if (base_kind(row.kind) == "producer" and path in (_path("retire", row.id), _retirement_completion_path(row))
                and record.by_id(row.id) is None and reference in (row.id, row.name, row.current_session)):
            matches[row.id] = row, path
    if len(matches) > 1:
        raise ValueError(f"{reference}: several retirement receipts match; use a staff id")
    if not matches:
        return False
    row, receipt = next(iter(matches.values()))
    _complete_retirement_cleanup(row, receipt, cleanup_profile)
    return True


def _showrunner(item: list_records.ListItem, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    row = record.by_id(item.owner) if not isinstance(item.owner, list_records.UnassignedOwner) else None
    while row is not None and base_kind(row.kind) != "showrunner":
        row = record.parent_of(row)
    return row


def _machinery_stop(row: staff.StaffRow) -> None:
    client = herdr.Herdr(herdr.shared_session())
    panes = restart.read_row_panes([row], client)
    if isinstance(panes, restart.RowPanesUnreadable):
        raise ValueError(f"{row.name}: cannot read producer panes: {panes.reason}")
    terminals: dict[str, str] = {}
    for _, pane in panes:
        place = client.pane_row(pane)
        if not isinstance(place, pane_reader.NoPane):
            terminals[pane] = pane_reader.json_text(place.get("terminal_id"), "producer terminal")
    if not restart.stop_row(row, client):
        raise ValueError(f"{row.name}: the conversation did not stop")
    for pane, terminal in terminals.items():
        client.wait_for_shell_after_stop(pane)
        if not client.close_tab_confirmed(pane, target=row.current_session, terminal=terminal):
            raise ValueError(f"{row.name}: the tab did not close")
    shutdown_record.remove_started([row.id])


def retire(reference: str, *, to: str | None, duty_to: str | None = None,
           cleanup_profile: Callable[[staff.StaffRow], None] | None = None) -> int:
    """Record each required handoff before removing the producer."""
    with staff.slot_operation("producer-lifecycle", reference):
        record = staff.initial_snapshot()
        row = lookup(reference, record)
        if row is None:
            _require_no_admission(reference)
            raise ValueError(f"{reference}: no producer row")
        _protect_list_producer(row, record, "retired")
        _require_local(row)
        path = _path("retire", row.id)
        name = row.name
        checkouts = (row.worktree.path,) if isinstance(row.worktree, (staff.PresentWorktree, staff.RemovedWorktree)) else ()
        expected_worktree = row.worktree
        expected_kind = row.kind
        with (build_folders.hold_checkout_publication(*checkouts),
              staff.slot_operation("producer-first-" + name, name), staff.row_operation(row.id)):
            _require_no_admission(name)
            record = staff.initial_snapshot()
            row = record.by_id(row.id)
            if row is None or row.kind != expected_kind or row.name != name or row.worktree != expected_worktree:
                raise ValueError(f"{reference}: the producer changed before retirement")
            _require_local(row)
            if staff.hand_over_retirement_duties(record, row, duty_to, list_to=to):
                row = replace(row, duties=())
                record = staff.authority_snapshot()
            if row.awaits_legacy_removal:
                _machinery_stop(row)
                _record_and_remove_producer(row)
            elif _retire(row, record, path, to) is RetirementOutcome.HANDOFF_REQUESTED:
                return 0
    _complete_retirement_cleanup(row, _retirement_completion_path(row), cleanup_profile)
    return 0


def requires_handoff(row: staff.StaffRow) -> bool:
    """Check if retirement needs a handoff document."""
    return row.kind != "test_producer" and not row.awaits_legacy_removal and not isinstance(row.clone_of, staff.ProducerClone)


def _record_and_remove_producer(row: staff.StaffRow) -> None:
    path = _path("retire", row.id)
    _write(path, {**_read(path), "completed_row": row.to_json()})
    completion = _retirement_completion_path(row)
    _write(completion, {"completed_row": row.to_json()})
    _ = staff.retire(row.id)


def _require_live_destination(row: staff.StaffRow) -> None:
    machine = stop_resume.member_machine(row)
    if machine and machine != remote.local_machine():
        report = roster.peer_roster(os.environ)
        live = any(entry.machine == machine and (
            entry.session == roster.ClaudeSession(row.current_session)
            or (entry.thread == roster.CodexThread(row.current_session)
                and entry.status in ("active", "idle", "working", "done", "blocked", "running"))
        ) for entry in report.entries)
    else:
        live = isinstance(herdr.read_conversation(row.current_session), herdr.LiveConversation)
    if not live:
        raise ValueError(f"{row.name}: choose a live destination producer")


def _receipt_item_ids(saved: Mapping[str, object], field: str) -> list[str]:
    values = saved.get(field)
    if not isinstance(values, list) or not all(isinstance(value, str) for value in cast(list[object], values)):
        raise ValueError(f"the retirement receipt has invalid {field} List items")
    return cast(list[str], values)


class RetirementOutcome(Enum):
    HANDOFF_REQUESTED = "handoff requested"
    ROW_REMOVED = "row removed"


def _retire(row: staff.StaffRow, record: staff.StaffSnapshot, path: Path, to: str | None) -> RetirementOutcome:
    # The list and the question records load the review pages; only a retirement reads them.
    from scripts.production import the_list, update_registration

    try:
        questions = update_registration.question_records_for_document(
            row, update_registration.QuestionStaff.for_record(record), statuses=("open",), strict=True)
    except update_registration.RegistrationFailure as error:
        raise ValueError(str(error)) from error
    if questions:
        raise ValueError(f"{row.name}: close its open questions before retirement")
    keeper_id = _list_keeper_id(record, "retired")
    keeper = record.by_id(keeper_id)
    if keeper is None:
        raise ValueError(f"no staff row has the List producer ID {keeper_id} from {staff.LIST_KEEPER_KEY}. "
                         + f"Check the row with: {staff.row_check(keeper_id)}")
    saved: dict[str, object] = _read(path)
    if saved and (session := _text(saved, "session")) != row.current_session:
        raise ValueError(f"{row.name}: retirement belongs to session {session}. Current session is {row.current_session}.")
    destination = (record.by_id(staff.StaffId(_text(saved, "destination"))) if saved else lookup(to, record) if to else keeper)
    if destination is None or destination not in staff.active(record, "producer") or destination.id == row.id:
        raise ValueError(f"{to or keeper.name}: choose a different active producer")
    if to and to not in (destination.name, destination.id, destination.current_session):
        raise ValueError(f"{row.name}: finish the retirement to {destination.name}")
    if to or destination.id != keeper.id:
        _require_live_destination(destination)
    handoff = _document_folder(row) / "handoff.md"
    if requires_handoff(row) and not saved and not handoff.is_file():
        _request_handoff(row, handoff)
        print(f"{row.name}: run agents retire again after {handoff} exists.")
        return RetirementOutcome.HANDOFF_REQUESTED
    _ = the_list.read_records_for_write(keeper.id)
    if not saved:
        saved = {"destination": destination.id, "session": row.current_session,
                 "pending": [], "notified": [], "notice": uuid4().hex}
        _write(path, saved)
    _machinery_stop(row)
    open_items = [item.id for item in the_list.read_records_for_write(keeper.id)
                  if item.state is not list_records.ItemState.CLOSED and item.producer == row.id]
    pending = list(dict.fromkeys([*_receipt_item_ids(saved, "pending"), *open_items]))
    notified = _receipt_item_ids(saved, "notified")
    saved["pending"] = pending
    _write(path, saved)
    for index, identity in enumerate(pending):
        item = the_list.move_open_producer(keeper.id, identity, row.id, destination.id, source=RETIRE_SOURCE)
        owner = _showrunner(item, record)
        if owner is not None and item.producer == destination.id and identity not in notified:
            _send("session:" + owner.id, f"{item.id} {item.title}: the new producer is {destination.name}.",
                  f"producer-retire:{_text(saved, 'notice')}:{identity}")
            notified.append(identity)
        saved["pending"] = pending[index + 1:]
        _write(path, saved)
    with the_list.require_no_open_producer_items(keeper.id, row.id):
        _record_and_remove_producer(row)
    return RetirementOutcome.ROW_REMOVED
