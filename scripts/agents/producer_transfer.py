"""Give a producer role to the conversation that runs the command."""
from __future__ import annotations

import os
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from scripts.accounts import accounts
from scripts.agents import member_account, pane_record, remote, restart, set_model, shutdown_record, stop_resume
from scripts.herdr import herdr, pane_launch
from scripts.lib import models_registry
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind


def _producer(record: staff.StaffSnapshot, name: str) -> staff.StaffRow:
    owners = [row for row in record.rows if base_kind(row.kind) == "producer" and row.name == name]
    if len(owners) != 1:
        raise ValueError(f"{name}: {'several producer rows match' if owners else 'no producer row'}")
    return owners[0]


def _require_take(record: staff.StaffSnapshot, row: staff.StaffRow, caller: str) -> None:
    # The row id can be the caller's own id: the first conversation of a producer takes its role back.
    member = next((other for other in record.rows
                   if other.id != row.id and caller in (other.id, other.current_session)), None)
    if member is not None:
        raise ValueError(f"this conversation is the {member.kind} {member.name}; a staff member cannot take a producer role")
    machine, _folder = shutdown_record.row_folder(row, record)
    if machine != remote.local_machine():
        raise ValueError(f"{row.name} runs on {machine}; run the transfer there")


def _take(name: str, caller: str, client: herdr.Herdr, expected: staff.StaffRow,
          entry: pane_launch.CurrentLaunch, native: staff.StaffId, home: staff.SessionHome,
          folder: staff.PresentWorktree) -> staff.StaffRow:
    """Run the transfer steps under the row lock. Each step is safe to run again."""
    record = staff.initial_snapshot()
    row = _producer(record, name)
    if (row.id, row.current_session, row.worktree) != (expected.id, expected.current_session, expected.worktree):
        raise ValueError(f"{name}: the producer changed during transfer lock acquisition")
    _require_take(record, row, caller)
    if not entry["pane_id"]:
        raise ValueError("this conversation has no herdr pane")
    kind = pane_launch.saved_kind(entry)
    account = member_account.resume_account(kind, row)
    configuration = models_registry.launch_snapshot() if is_test_kind(row.kind) else None
    bound_profile = configuration is not None and models_registry.producer_profile_is_bound(row.name, configuration)
    selected_home = account.dir if isinstance(account, accounts.NamedAccount) else account.home
    if ((isinstance(account, accounts.NamedAccount) or bound_profile)
            and selected_home.resolve() != home.path.resolve()):
        raise ValueError(f"{name} runs on {account.label}; first run: agents move {native} {account.label}")
    settings = (models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind, configuration=configuration)
                if configuration is not None else models_registry.producer_launch_settings())
    if settings.kind != kind:
        raise ValueError(f"producers use {settings.kind}; this conversation uses {kind}")
    if bound_profile and configuration is not None:
        observed = client.foreground_launch(entry["pane_id"], kind)
        if (observed.pid != entry.get("pid") or observed.process.started != entry.get("proc_start")
                or observed.process.current_identity != native):
            raise ValueError(f"{name}: the native process changed before transfer")
        set_model.verify_live_pane_profile(client, entry["pane_id"], native, settings)
        if models_registry.current_launch_snapshot().revision != configuration.revision:
            raise ValueError(f"{name}: the producer profile revision changed before transfer")
    expected_owner = None
    producer_start: staff.NativeOwnerStart | Literal["probe"] = "probe"
    if is_test_kind(row.kind) and isinstance(row.ownership, staff.RecordedOwnership):
        expected_owner = row
        producer_start = staff.NativeOwnerStart(kind, folder.machine, datetime.fromisoformat(entry["written_at"]))
    if row.current_session != caller:
        old_panes = [old for _row, old in restart.row_panes([row], client)]
        if not restart.stop_row(row, client):
            raise ValueError(f"{name}: the old conversation {row.current_session} did not stop")
        print(f"{name}: the old conversation stopped; read it with: "
              + f"~/.claude/scripts/lib/py ~/.claude/scripts/agents/catch_up.py {row.current_session}")
        for old in old_panes:
            client.wait_for_shell_after_stop(old)
            if not client.close_retained_pane(old):
                raise ValueError(f"{name}: the old pane {old} did not close")
    row = staff.transfer_producer(row.id, native, home, folder,
                                  producer_start=producer_start, expected_owner=expected_owner)
    entry["name"] = name
    # The pane record is a producer publication after the staff write: the row names this conversation.
    request = pane_launch.ProducerLaunchRequest(row.id, native, kind, folder.path, home.path)
    with ExitStack() as publication:
        if bound_profile and configuration is not None:
            request = replace(pane_record.producer_launch_request(row, native, folder.path, home.path, settings, configuration),
                              profile_check=pane_launch.ProducerProfileCheck.LIVE_TRANSFER)
            publication.enter_context(pane_launch.producer_publication_configuration(configuration))
        publication.enter_context(pane_launch.producer_launch_request(request))
        pane_record.write(client.session, entry)
        row = pane_launch.staff_admitted(row)
    binding = pane_record.read(client.session).get(entry["pane_id"])
    if (binding is None or binding.get("staff_id") != row.id or not binding.get("producer_binding", False)
            or (bound_profile and binding.get("profile_revision") != request.revision)):
        raise ValueError(f"{name}: the pane publication is unproved; run the transfer again")
    # The tab takes the producer name and the saved position of the producer's old tab.
    _ = client.retitle_row(str(row.id))
    client.remember_row_tab(str(row.id), entry["pane_id"])
    print(f"{name}: session {native} holds the role; {kind}:{settings.model}:{settings.effort}, folder {folder.path}")
    return row


def transfer(name: str) -> int:
    """Move the producer row to the caller, then restart the caller as the producer."""
    staff.validate_unit_name_for_write(name)
    caller, pane = staff.runtime_id(), os.environ.get("HERDR_PANE_ID", "")
    if not caller or not pane:
        raise ValueError("run the transfer in the conversation that takes the role, in its herdr pane")
    record = staff.initial_snapshot()
    row = _producer(record, name)
    _require_take(record, row, caller)
    client = herdr.Herdr(herdr.shared_session())
    entry = stop_resume.producer_adoption_launch(caller, pane, client)
    native = staff.native_id(entry["session_id"])
    home = pane_launch.config_home(entry, record=staff.StaffSnapshot(()))
    if not isinstance(home, staff.SessionHome):
        raise ValueError("the account of this conversation is unavailable")
    folder = staff.PresentWorktree(remote.local_machine(), Path(entry["cwd"]))
    with (staff.hold_producer_transfer(row, native, home, folder),
          staff.slot_operation("producer-first-" + name, name), staff.row_operation(str(row.id))):
        if stop_resume.producer_admission_record(row.name).exists():
            raise ValueError(f"{name}: producer admission is pending. Run agents resume {name} first.")
        row = _take(name, caller, client, row, entry, native, home, folder)
    # The restart takes the row lock in a process outside this conversation.
    return restart.restart(stop_all=True, only=(str(row.id),), why=f"agents transfer {name} ran")
