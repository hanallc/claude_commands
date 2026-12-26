"""Account transitions: a request is distinct from a confirmed session move."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cache
from hashlib import sha256
from importlib import import_module
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4
from typing import TYPE_CHECKING, Literal, NotRequired, ReadOnly, TypeGuard, TypedDict, Protocol, cast, override, assert_never

from scripts.production.development_roles import base_kind
from scripts.accounts import role_map, worker_names
from scripts.agents.stop_results import MoveHandedOff, StopFailed, WorkerKeptStopped, WorkerSessionState
from scripts.lib import conf, file_lock, machines, process_start
from scripts.lib.atomic_file import write_text_atomic
from scripts.message import session_records
from scripts.production import development_roles, staff
from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label


@dataclass(frozen=True)
class FollowMemberGroup:
    """There is no pin for the current group selection."""


class MemberPinAction(Enum):
    MOVE = "move"
    ROLLBACK = "rollback"
    UNPIN = "unpin"
    PROFILE = "profile"


@dataclass(frozen=True)
class MemberPinSelection:
    """The role selection that bounds a member pin."""

    role: role_map.Role
    label: str
    revision: object


AccountFamily = Literal["claude", "codex"]


@dataclass(frozen=True)
class CheckedMoveLaunchAccount:
    member: staff.StaffId
    group: role_map.Role
    account: NumberedAccountLabel


_move_launch_account: ContextVar[CheckedMoveLaunchAccount | None] = ContextVar("move_launch_account", default=None)


@contextmanager
def use_move_launch_account(member: staff.StaffId, group: role_map.Role, target: str) -> Generator[None]:
    """Use the account checked before the worker lock for this launch."""
    token = _move_launch_account.set(CheckedMoveLaunchAccount(member, group, _pin_label(target, group)))
    try:
        yield
    finally:
        _move_launch_account.reset(token)


def worker_stop_seconds() -> int:
    """Allow both shutdown grace periods and the extra time for a move."""
    shutdown = conf.read("shutdown")
    return (shutdown.whole("stop_grace_seconds") + shutdown.whole("kill_grace_seconds")
            + conf.read("accounts").whole("move.stop_margin_seconds"))


def move_member(reference: str) -> staff.StaffRow | None:
    """Resolve a member from the authority staff record."""
    return staff.local_snapshot().by_member_reference(reference)


def development_move_member(reference: str) -> bool:
    row = move_member(reference)
    return row is not None and development_roles.is_test_kind(row.kind)


def member_group(row: staff.StaffRow) -> role_map.ClaudeGroup:
    """Return the Claude group that owns a staff launch."""
    return "units" if base_kind(row.kind) == "unit" else "producers" if base_kind(row.kind) == "producer" else "showrunners"


def _member_pin_document(path: Path) -> dict[str, object]:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        value = {}
    if not isinstance(value, dict):
        raise ValueError(f"{path}: the role map must contain an object")
    return cast(dict[str, object], value)


def _member_pins(path: Path, document: dict[str, object], key: str) -> dict[str, object]:
    pins = document.get(key, {})
    if not isinstance(pins, dict):
        raise ValueError(f"{path}: {key} must contain an object")
    return cast(dict[str, object], pins)


def test_pin_members() -> frozenset[staff.StaffId]:
    """Read the member IDs in the test pin store."""
    if not role_map.is_role_map_host():
        raise ValueError("read test pins on the account authority")
    path = role_map.groups_file()
    return frozenset(staff.StaffId(member) for member in
                     _member_pins(path, _member_pin_document(path), role_map.TEST_MEMBER_PINS))


def clear_claude_worker_pins() -> None:
    """Let workers on both machines use the Claude route at their next launch."""
    if not role_map.is_role_map_host():
        _ = role_map.ssh_role_map(("member-pin-write", "clear-claude-workers"))
        return
    with _member_selection_lock() as path:
        document = _member_pin_document(path)
        pins = _member_pins(path, document, role_map.LIVE_MEMBER_PINS)
        if not pins:
            return
        staged = _member_pins(path, document, _PAUSED_PROFILE_PINS)
        legacy = _member_pins(path, document, role_map.TEST_MEMBER_PINS)
        changed = False
        for row in staff.authority_snapshot().rows:
            if row.kind != "worker" or row.is_document_worker or row.id in staged:
                continue
            families = role_map.member_family_pins(pins.get(row.id))
            if "claude" not in families:
                continue
            del families["claude"]
            codex = families.get("codex")
            if isinstance(codex, dict):
                pins[row.id] = {**cast(dict[str, object], codex), "families": families}
            else:
                # A missing live entry would let an old Codex profile select the account again.
                old = role_map.member_family_pins(legacy.get(row.id)).get("codex")
                if isinstance(old, dict) and cast(dict[str, object], old).get("profile") is True:
                    pins[row.id] = {"families": {}}
                else:
                    del pins[row.id]
            changed = True
        if changed:
            write_text_atomic(path, json.dumps(document, sort_keys=True) + "\n")


def remove_retired_test_pins(members: Collection[staff.StaffId], *,
                             live_members: Collection[staff.StaffId] = ()) -> None:
    """Remove the pins of absent test members and selected absent live members."""
    if not members and not live_members:
        return
    if not role_map.is_role_map_host():
        raise ValueError("remove test pins on the account authority")
    if not members:
        path = role_map.groups_file()
        document = _member_pin_document(path)
        if not any(_member_pins(path, document, key).keys() & live_members
                   for key in (role_map.LIVE_MEMBER_PINS, role_map.TEST_MEMBER_PINS, _PAUSED_PROFILE_PINS)):
            return
    with _member_selection_lock() as path:
        record = staff.authority_snapshot()
        if record.completeness is not staff.StaffCompleteness.COMPLETE:
            raise ValueError("the staff record is incomplete")
        enrolled = {member.id for member in record.all_rows} | {member.current_session for member in record.all_rows}
        document = _member_pin_document(path)
        changed = False
        selected = set(members) | set(live_members)
        for key, ids in ((role_map.TEST_MEMBER_PINS, selected), (role_map.LIVE_MEMBER_PINS, set(live_members)),
                         (_PAUSED_PROFILE_PINS, selected)):
            pins = _member_pins(path, document, key)
            for member in (pins.keys() & ids) - enrolled:
                del pins[member]
                changed = True
        if changed:
            write_text_atomic(path, json.dumps(document, sort_keys=True) + "\n")


_PAUSED_PROFILE_PINS = "paused_profile_pins"
PAUSED_PROFILE_PUBLICATION_PENDING = "The paused profile move is pending. Retry the move before resuming the member."


@dataclass(frozen=True)
class PausedProfilePublication:
    operation: str
    action: MemberPinAction | None = None
    registry_host: str = ""

    def __post_init__(self) -> None:
        if (not re.fullmatch(r"[a-f0-9]{32}", self.operation)
                or self.registry_host and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", self.registry_host)):
            raise ValueError(PAUSED_PROFILE_PUBLICATION_PENDING)


def paused_profile_publication(member: staff.StaffId, group: role_map.Role) -> PausedProfilePublication | None:
    """Read the receipt location and the action of a staged profile pin."""
    if not role_map.is_role_map_host():
        arguments = ("member-pin-read", member, group, "test-role")
        try:
            data = role_map.ssh_role_map((*arguments, "paused-profile-route")).strip()
        except role_map.RemoteCommandRefused as error:
            if not development_pin_command_unsupported(error):
                raise
            operation = paused_profile_operation(member, group)
            return PausedProfilePublication(operation) if operation else None
        return _decode_paused_profile_publication(_json_object(cast(object, json.loads(data)))) if data else None
    path = role_map.groups_file()
    pending = _member_pins(path, _member_pin_document(path), _PAUSED_PROFILE_PINS).get(member)
    return _decode_paused_profile_publication(_json_object(pending)) if pending is not None else None


def _decode_paused_profile_publication(fields: dict[str, object]) -> PausedProfilePublication:
    operation, action, host = fields.get("operation"), fields.get("action"), fields.get("registry_host", "")
    if not isinstance(operation, str) or not isinstance(host, str) or action not in (None, "move", "profile"):
        raise ValueError(PAUSED_PROFILE_PUBLICATION_PENDING)
    return PausedProfilePublication(operation, MemberPinAction(action) if isinstance(action, str) else None, host)


def paused_profile_operation(member: staff.StaffId, group: role_map.Role) -> str:
    """Read the operation for a staged profile pin."""
    if role_map.is_role_map_host():
        publication = paused_profile_publication(member, group)
        return publication.operation if publication is not None else ""
    try:
        return role_map.ssh_role_map(("member-pin-read", member, group, "test-role", "paused-profile")).strip()
    except role_map.RemoteCommandRefused as error:
        if not development_pin_command_unsupported(error):
            raise
        _ = member_pin(member, group, test_member=True)
        return ""


def _pin_selection(path: Path, groups: dict[str, object], group: role_map.Role) -> MemberPinSelection:
    if group != "workers":
        active = role_map.effective_claude_group(groups, group)
        revision = groups.get(active)
        if isinstance(revision, dict):
            fields = cast(dict[str, object], revision)
            label = fields.get("label")
            return MemberPinSelection(active, label if isinstance(label, str) else "", fields)
        return MemberPinSelection(active, revision if isinstance(revision, str) else "", revision)
    try:
        label = worker_names.configuration(worker_names.read_accounts_document()).get("workers", "")
    except FileNotFoundError:
        label = ""
    if not isinstance(label, str):
        raise ValueError("invalid workers account")
    history = path.with_name("roles.jsonl")
    try:
        lines = history.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    revision = ""
    for line in reversed(lines):
        if not line.strip():
            continue
        entry = worker_names.journal_entry(cast(object, json.loads(line)))
        if isinstance(entry, dict) and cast(dict[str, object], entry).get("role") == "workers":
            revision = line
            break
    return MemberPinSelection(group, label, {"label": label, "revision": revision})


def _local_member_pin(staff_id: staff.StaffId, group: role_map.Role, *,
                      test_member: bool) -> NumberedAccountLabel | FollowMemberGroup:
    path = role_map.groups_file()
    group_map = _member_pin_document(path)
    if staff_id in _member_pins(path, group_map, _PAUSED_PROFILE_PINS):
        raise ValueError(PAUSED_PROFILE_PUBLICATION_PENDING)
    if test_member:
        return role_map.test_accounts(group_map).account(_pin_family(group))
    pins = _member_pins(path, group_map, role_map.LIVE_MEMBER_PINS)
    entry = pins.get(staff_id)
    legacy_profile = entry is None and group == "workers"
    if legacy_profile:
        entry = _member_pins(path, group_map, role_map.TEST_MEMBER_PINS).get(staff_id)
    pin = role_map.member_family_pins(entry).get(_pin_family(group))
    if not isinstance(pin, dict):
        return FollowMemberGroup()
    fields = cast(dict[str, object], pin)
    if legacy_profile and fields.get("profile") is not True:
        return FollowMemberGroup()
    selection = _pin_selection(path, group_map, group)
    if fields.get("group") != selection.role or fields.get("selection") != selection.revision:
        return FollowMemberGroup()
    return _pin_label(fields.get("label"), group)


def check_live_member_pin_accounts(change: role_map.TestAccountRouteChange) -> None:
    """Refuse a test route that uses a current live member pin."""
    path = role_map.groups_file()
    document = _member_pin_document(path)
    pins = _member_pins(path, document, role_map.LIVE_MEMBER_PINS)
    if not pins:
        return
    for group in (*role_map.CLAUDE_GROUPS, "workers"):
        selection = _pin_selection(path, document, group)
        label = change.codex if group == "workers" else change.claude
        for entry in pins.values():
            pin = role_map.member_family_pins(entry).get(_pin_family(group))
            if isinstance(pin, dict):
                fields = cast(dict[str, object], pin)
                if fields.get("group") != selection.role or fields.get("selection") != selection.revision:
                    continue
                target = fields.get("label")
                if isinstance(target, str) and parse_account_label(target) == parse_account_label(label):
                    raise role_map.RoleMapWriteRefused(f"{label}: a live member pin uses this account")


def _pin_family(group: role_map.Role) -> AccountFamily:
    return "codex" if group == "workers" else "claude"


def _test_pin_selection(group_map: dict[str, object], group: role_map.Role, *, requested: str = "") -> MemberPinSelection:
    account = role_map.test_accounts(group_map).account(_pin_family(group), requested=requested)
    return MemberPinSelection(group, account.label, {"test": account.label})


def test_member_account(group: role_map.Role, *, requested: str = "") -> NumberedAccountLabel:
    """Check the configured test account on the authority."""
    routes = (role_map.test_accounts(_member_pin_document(role_map.groups_file())) if role_map.is_role_map_host()
              else role_map.read_authoritative_role_map().test)
    return routes.account(_pin_family(group), requested=requested)


def _pin_label(label: object, group: role_map.Role) -> NumberedAccountLabel:
    parsed = parse_account_label(label if isinstance(label, str) else "")
    family = _pin_family(group)
    if not isinstance(parsed, NumberedAccountLabel) or parsed.tool != family:
        raise ValueError(f"member pin requires a numbered {family.capitalize()} account")
    return parsed


def development_pin_command_unsupported(error: role_map.RemoteCommandRefused) -> bool:
    """Recognize the base authority response to a test pin command."""
    return str(error) in ("accounts: invalid member pin request", "accounts: invalid member move claim request")


def member_pin(staff_id: staff.StaffId, group: role_map.Role, *,
               test_member: bool) -> NumberedAccountLabel | FollowMemberGroup:
    """Read the pin while its group selection is current."""
    launch = _move_launch_account.get()
    if launch is not None and (staff_id, group) == (launch.member, launch.group):
        if test_member:
            return test_member_account(group)
        return launch.account
    if role_map.is_role_map_host():
        return _local_member_pin(staff_id, group, test_member=test_member)
    arguments = ("member-pin-read", staff_id, group)
    account = test_member_account(group) if test_member else None
    try:
        result = role_map.ssh_role_map((*arguments, "test-role")).strip()
    except role_map.RemoteCommandRefused as error:
        if not development_pin_command_unsupported(error):
            raise
        if account is not None:
            return account
    else:
        if account is None:
            return _pin_label(result, group) if result else FollowMemberGroup()
        if result and result != account.label:
            raise role_map.RoleAccountUnavailable(f"{result}: the {account.tool} test account is {account.label}")
        return account
    result = role_map.ssh_role_map(arguments).strip()
    return _pin_label(result, group) if result else FollowMemberGroup()


@dataclass(frozen=True)
class PausedProfilePin:
    operation: str
    stage: bool
    registry_host: str | None = None

    def __post_init__(self) -> None:
        _ = PausedProfilePublication(self.operation, registry_host=self.registry_host or "")


def write_base_member_pin(member: staff.StaffId, group: role_map.Role, target: str, *,
                          action: MemberPinAction = MemberPinAction.MOVE) -> None:
    """Use the flat command after the remote authority refuses the claim form."""
    arguments = ("member-pin-write", member, group, _pin_label(target, group).label)
    _ = role_map.ssh_role_map((*arguments, action.value) if action is MemberPinAction.ROLLBACK else arguments)


def worker_account_refusal(label: str, workers: str) -> str:
    return (f"{label} is not the configured worker account {workers}. "
            f"To move all live workers, run accounts.py move workers {label}.")


def pin_member(staff_id: staff.StaffId, group: role_map.Role, target: str, *, test_member: bool,
               action: MemberPinAction = MemberPinAction.MOVE, expected_revision: str = "",
               paused_profile: PausedProfilePin | None = None) -> bool:
    """Save a pin and report whether its expected selection was current."""
    label = _pin_label(target, group).label
    if paused_profile is not None and action is MemberPinAction.ROLLBACK:
        raise ValueError("A rollback cannot stage a profile move.")
    if not role_map.is_role_map_host():
        if test_member and (paused_profile is None or paused_profile.stage):
            _ = test_member_account(group, requested=label)
        arguments = ("member-pin-write", staff_id, group, label)
        if paused_profile is not None:
            phase = "stage" if paused_profile.stage else "publish"
            request = (*arguments, "test-role", "paused-profile", action.value, phase, paused_profile.operation)
            if paused_profile.stage:
                try:
                    return role_map.ssh_role_map((*request, machines.this_machine())).strip() != "changed"
                except role_map.RemoteCommandRefused as error:
                    if not development_pin_command_unsupported(error):
                        raise
            return role_map.ssh_role_map(request).strip() != "changed"
        try:
            return role_map.ssh_role_map((*arguments, "test-role", action.value, expected_revision)).strip() != "changed"
        except role_map.RemoteCommandRefused as error:
            if test_member or action is MemberPinAction.UNPIN or not development_pin_command_unsupported(error):
                raise
            write_base_member_pin(staff_id, group, label, action=action)
            return True
    with _member_selection_lock() as path:
        group_map = _member_pin_document(path)
        live_pins = _member_pins(path, group_map, role_map.LIVE_MEMBER_PINS)
        publishing = paused_profile is not None and not paused_profile.stage
        selection = (_test_pin_selection(group_map, group, requested="" if publishing else label) if test_member
                     else _pin_selection(path, group_map, group))
        if expected_revision and _pin_revision(selection) != expected_revision:
            return False
        clear = not test_member and group == "workers" and action is MemberPinAction.MOVE
        if _stage_or_publish_paused_pin(path, group_map, staff_id, group, label, action, paused_profile,
                                        selection, clear=clear):
            return True
        if clear and label != selection.label:
            raise ValueError(worker_account_refusal(label, selection.label))
        pin = role_map.StoredMemberPin(group=selection.role, selection=selection.revision, label=label)
        if test_member:
            test_pins = _member_pins(path, group_map, role_map.TEST_MEMBER_PINS)
            family_pins = role_map.member_family_pins(test_pins.get(staff_id))
            family = _pin_family(group)
            family_pins[family] = {**pin, "written_at_ns": time.time_ns(),
                                  **({"profile": True} if action is MemberPinAction.PROFILE else {})}
            test_pins[staff_id] = family_pins
            group_map[role_map.TEST_MEMBER_PINS] = test_pins
            if staff_id in live_pins:
                del live_pins[staff_id]
                group_map[role_map.LIVE_MEMBER_PINS] = live_pins
        else:
            family_pins = role_map.member_family_pins(live_pins.get(staff_id))
            family = _pin_family(group)
            if clear or (group == "workers" and action is MemberPinAction.UNPIN):
                legacy = _member_pins(path, group_map, role_map.TEST_MEMBER_PINS)
                profiles = role_map.member_family_pins(legacy.get(staff_id))
                old = profiles.get(family)
                if isinstance(old, dict) and cast(dict[str, object], old).get("profile") is True:
                    del profiles[family]
                    if profiles:
                        legacy[staff_id] = profiles
                    else:
                        del legacy[staff_id]
                    group_map[role_map.TEST_MEMBER_PINS] = legacy
                elif family not in family_pins and paused_profile is None:
                    return True
                _ = family_pins.pop(family, None)
                remaining = family_pins.get("claude")
                if isinstance(remaining, dict):
                    live_pins[staff_id] = {**cast(dict[str, object], remaining), "families": family_pins}
                else:
                    _ = live_pins.pop(staff_id, None)
            else:
                family_pins[family] = pin
                entry = {**pin, "families": family_pins}
                if live_pins.get(staff_id) == entry and paused_profile is None:
                    return True
                live_pins[staff_id] = entry
            group_map[role_map.LIVE_MEMBER_PINS] = live_pins
        write_text_atomic(path, json.dumps(group_map, sort_keys=True) + "\n")
    return True


def _stage_or_publish_paused_pin(path: Path, document: dict[str, object], member: staff.StaffId, group: role_map.Role,
                                 label: str, action: MemberPinAction, paused: PausedProfilePin | None,
                                 selection: MemberPinSelection, *, clear: bool) -> bool:
    pending = _member_pins(path, document, _PAUSED_PROFILE_PINS)
    if paused is None:
        if member in pending:
            raise ValueError("The paused profile move is pending.")
        return False
    requested = {"operation": paused.operation, "group": group, "label": label, "action": action.value}
    saved = pending.get(member)
    if saved is not None and any(_json_object(saved).get(key) != value for key, value in requested.items()):
        raise ValueError("The member has a different paused profile move.")
    if paused.stage:
        if saved is not None:
            return True
        if clear and label != selection.label:
            raise ValueError(worker_account_refusal(label, selection.label))
        requested["selection"] = _pin_revision(selection)
        requested["registry_host"] = role_map.ROLE_MAP_HOST if paused.registry_host is None else paused.registry_host
        pending[member] = requested
        document[_PAUSED_PROFILE_PINS] = pending
        write_text_atomic(path, json.dumps(document, sort_keys=True) + "\n")
        return True
    if saved is None:
        raise ValueError("The paused profile move was not staged.")
    del pending[member]
    revision = _pin_revision(selection)
    if _json_object(saved).get("selection", revision) != revision:
        write_text_atomic(path, json.dumps(document, sort_keys=True) + "\n")
        return True
    return False


def group_has_member_pins(group: role_map.ClaudeGroup) -> bool:
    """Check whether a group move needs a new selection even on the same account."""
    if not role_map.is_role_map_host():
        return role_map.ssh_role_map(("member-pins-current", group)).strip() == "yes"
    path = role_map.groups_file()
    group_map = _member_pin_document(path)
    for entry in _member_pins(path, group_map, role_map.LIVE_MEMBER_PINS).values():
        pin = role_map.member_family_pins(entry).get("claude")
        if isinstance(pin, dict):
            fields = cast(dict[str, object], pin)
            if fields.get("group") == group and fields.get("selection") == group_map.get(group):
                return True
    return False


class TestPinExpiryMode(Enum):
    CURRENT = "current"
    STALE = "stale"


def expire_test_group_pins(group: role_map.ClaudeGroup, selection_id: str, members: Collection[staff.StaffId], *,
                           mode: TestPinExpiryMode = TestPinExpiryMode.CURRENT, before: int = 0) -> None:
    """Remove test pins that point away from the selected group account."""
    if not members:
        return
    if not role_map.is_role_map_host():
        try:
            verb = "expire-stale" if mode is TestPinExpiryMode.STALE else "expire"
            cutoff = ("--before", str(before)) if before else ()
            _ = role_map.ssh_role_map(("member-pin-write", "test-role", group, verb, selection_id, *cutoff, *members))
        except role_map.RemoteCommandRefused as error:
            if mode is TestPinExpiryMode.STALE or not development_pin_command_unsupported(error):
                raise
        return
    path = role_map.groups_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock"), wait=False) as locked:
        if locked is file_lock.LockResult.BUSY:
            raise ValueError("test pin cleanup pending: the account selection is busy")
        group_map = _member_pin_document(path)
        selection = _pin_selection(path, group_map, group)
        revision = selection.revision
        if not isinstance(revision, dict) or cast(dict[str, object], revision).get("move_id") != selection_id:
            return
        pins = _member_pins(path, group_map, role_map.TEST_MEMBER_PINS)
        changed = False
        for member in members:
            family_pins = role_map.member_family_pins(pins.get(member))
            pin = family_pins.get("claude")
            if not isinstance(pin, dict):
                continue
            fields = cast(dict[str, object], pin)
            label = fields.get("label")
            saved_selection = fields.get("selection")
            current = saved_selection == selection.revision
            written = fields.get("written_at_ns", 0)
            earlier = before > 0 and type(written) is int and written < before
            if isinstance(saved_selection, dict) and "test" in saved_selection:
                expired = mode is TestPinExpiryMode.STALE and earlier
            else:
                expired = current if mode is TestPinExpiryMode.CURRENT else not current or earlier
            if (fields.get("group") != selection.role or not expired
                    or not isinstance(label, str) or label == selection.label):
                continue
            del family_pins["claude"]
            if family_pins:
                pins[member] = family_pins
            else:
                del pins[member]
            changed = True
        if changed:
            write_text_atomic(path, json.dumps(group_map, sort_keys=True) + "\n")


def member_move_revision(group: role_map.Role, *, member: str, target: str = "", test_member: bool) -> str:
    """Read a member selection revision from its authority."""
    if not test_member and group == "workers" and member and target and _profile_switch_owns_account(staff.StaffId(member), target):
        target = ""
    if not role_map.is_role_map_host():
        arguments = ("member-pin-read", member, group, "test-role", "revision")
        return role_map.ssh_role_map((*arguments, target) if target else arguments).strip()
    with _member_selection_lock() as path:
        group_map = _member_pin_document(path)
        selection = _test_pin_selection(group_map, group) if test_member else _pin_selection(path, group_map, group)
        if target and selection.label != target and (test_member or group == "workers"):
            if test_member:
                return ""
            current = _local_member_pin(staff.StaffId(member), group, test_member=False)
            if not isinstance(current, NumberedAccountLabel) or current.label != target:
                return ""
        return _pin_revision(selection)


def has_open_family_switch(member: staff.StaffId) -> bool:
    """Check for a change between Claude and Codex that did not end."""
    claim = read_member_move_claims(member).admitted
    return isinstance(claim, MemberMoveClaim) and claim.request.driver is ProfileFamilyMove.SWITCH


def _profile_switch_owns_account(member: staff.StaffId, target: str) -> bool:
    claim = read_member_move_claims(member).admitted
    return (isinstance(claim, MemberMoveClaim) and claim.request.driver is ProfileFamilyMove.SWITCH
            and claim.request.account == target)


@contextmanager
def _member_selection_lock() -> Generator[Path]:
    path = role_map.groups_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        yield path


def _pin_revision(selection: MemberPinSelection) -> str:
    return json.dumps((selection.role, selection.revision), sort_keys=True)


@dataclass(frozen=True)
class NativeGroupMove:
    reference: str
    identity: str


class PaneWorkerMove(Enum):
    PANE = "pane"


class ProfileFamilyMove(Enum):
    SWITCH = "profile switch"


@dataclass(frozen=True)
class MemberMoveRequest:
    operation: str
    revision: str
    account: str
    driver: NativeGroupMove | PaneWorkerMove | ProfileFamilyMove = PaneWorkerMove.PANE


class NoPendingMemberMove(Enum):
    NONE = "none"


class ContinuationDelivery(Enum):
    PREPARED = "prepared"
    SUBMITTED = "submitted without proof"
    CONFIRMED = "receipt confirmed"


@dataclass(frozen=True)
class WorkerContinuationIntent:
    prompt: str
    delivery: ContinuationDelivery = ContinuationDelivery.PREPARED


class NoWorkerContinuationIntent(Enum):
    NONE = "none"


class NativeMoveStart(Enum):
    NOT_REQUESTED = "not requested"
    RESERVED = "reserved"


@dataclass(frozen=True)
class MemberMoveClaim:
    request: MemberMoveRequest
    generation: int
    source_account: str = ""
    continuation: WorkerContinuationIntent | NoWorkerContinuationIntent = NoWorkerContinuationIntent.NONE
    authority_generation: int = 0
    native_start: NativeMoveStart = NativeMoveStart.NOT_REQUESTED
    hand_move: bool = False


class NoAdmittedMemberMove(Enum):
    NONE = "none"


@dataclass(frozen=True)
class MemberMoveClaims:
    generation: int = 0
    pending: MemberMoveRequest | NoPendingMemberMove = NoPendingMemberMove.NONE
    admitted: MemberMoveClaim | NoAdmittedMemberMove = NoAdmittedMemberMove.NONE
    retained_identity: str = ""


def member_move_claim_folder() -> Path:
    return store_file().parent / "member-move-claims"


def has_pending_member_move(operation: str) -> bool:
    """Check the claim files for a pending request before reading staff."""
    for path in member_move_claim_folder().glob("native-*"):
        try:
            request = _read_member_move_claims(path).pending
        except (OSError, ValueError):
            continue
        if (isinstance(request, MemberMoveRequest) and request.driver is not ProfileFamilyMove.SWITCH
                and (not operation or request.operation == operation)):
            return True
    return False


def _member_move_claim_path(member: staff.StaffId) -> Path:
    return member_move_claim_folder() / native_row_key(member)


@contextmanager
def keep_member_move_claim_fresh(member: staff.StaffId, claim: MemberMoveClaim) -> Generator[None]:
    """Refresh this claim until the move exits or loses the claim."""
    path = _member_move_claim_path(member)
    try:
        interval = conf.read("accounts").number("move.admitted_claim_lease_seconds") / 3
    except conf.Unusable:
        yield
        return
    end = Event()

    def touch_claim() -> bool:
        try:
            with claim_lock():
                current = _read_member_move_claims(path).admitted
                if (end.is_set() or not isinstance(current, MemberMoveClaim)
                        or (current.request, current.generation) != (claim.request, claim.generation)):
                    return False
                now = time.time()
                os.utime(path, (now, now))
        except Exception as error:
            print(f"{member}: could not refresh the admitted move claim: {error}", file=sys.stderr)
        return True

    def renew() -> None:
        while not end.wait(interval) and touch_claim():
            pass

    if not touch_claim():
        yield
        return
    renewal = Thread(target=renew, daemon=True)
    renewal.start()
    try:
        yield
    finally:
        end.set()
        renewal.join()


class NoProfileMoveClaimRenewals(Enum):
    NONE = "no profile move holds this scope"


_profile_move_claim_renewals: ContextVar[ExitStack | NoProfileMoveClaimRenewals] = ContextVar(
    "profile_move_claim_renewals", default=NoProfileMoveClaimRenewals.NONE)


@contextmanager
def profile_move_claim_renewals() -> Generator[None]:
    """Keep profile claims fresh through the stop, export, and start."""
    if isinstance(_profile_move_claim_renewals.get(), ExitStack):
        yield
        return
    with ExitStack() as renewals:
        token = _profile_move_claim_renewals.set(renewals)
        try:
            yield
        finally:
            _profile_move_claim_renewals.reset(token)


def renew_profile_move_claim(member: staff.StaffId, claim: MemberMoveClaim) -> None:
    renewals = _profile_move_claim_renewals.get()
    if isinstance(renewals, ExitStack):
        renewals.enter_context(keep_member_move_claim_fresh(member, claim))


def _decode_member_move_request(value: object) -> MemberMoveRequest:
    fields = _json_object(value)
    operation, revision, account = fields.get("operation"), fields.get("revision"), fields.get("account")
    if not isinstance(operation, str) or not isinstance(revision, str) or not isinstance(account, str):
        raise ValueError("invalid member move request")
    if "group_member" not in fields:
        driver = ProfileFamilyMove.SWITCH if fields.get("profile_switch") is True else PaneWorkerMove.PANE
        return MemberMoveRequest(operation, revision, account, driver)
    group = _json_object(fields["group_member"])
    reference, identity = group.get("reference"), group.get("identity")
    if not isinstance(reference, str) or not isinstance(identity, str):
        raise ValueError("invalid group move member")
    return MemberMoveRequest(operation, revision, account, NativeGroupMove(reference, identity))


def read_member_move_claims(member: staff.StaffId) -> MemberMoveClaims:
    """Read a member's admitted operation and latest pending request."""
    return _read_member_move_claims(_member_move_claim_path(member))


def _read_member_move_claims(path: Path) -> MemberMoveClaims:
    try:
        fields = _read_stop_document(path)
    except RecursionError as error:
        raise ValueError("member move claim JSON exceeds the nesting limit") from error
    if not fields:
        return MemberMoveClaims()
    generation = fields.get("generation")
    source = fields.get("source_account", "")
    authority = fields.get("authority_generation", 0)
    retained = fields.get("retained_identity", "")
    continued = fields.get("continued", False)
    prompt = fields.get("continuation_prompt", "")
    if (type(generation) is not int or generation < 0 or type(authority) is not int or authority < 0 or not isinstance(source, str)
            or not isinstance(continued, bool) or not isinstance(prompt, str) or not isinstance(retained, str)):
        raise ValueError("invalid member move generation")
    pending = _decode_member_move_request(fields["pending"]) if "pending" in fields else NoPendingMemberMove.NONE
    delivery = fields.get("continuation_delivery", ContinuationDelivery.CONFIRMED.value if continued
                          else ContinuationDelivery.PREPARED.value)
    continuation = WorkerContinuationIntent(prompt, ContinuationDelivery(delivery)) if prompt else NoWorkerContinuationIntent.NONE
    native_start = NativeMoveStart(fields.get("native_start", NativeMoveStart.NOT_REQUESTED.value))
    admitted = (MemberMoveClaim(_decode_member_move_request(fields["admitted"]), generation, source, continuation, authority,
                                native_start, fields.get("hand_move") is True)
                if "admitted" in fields else NoAdmittedMemberMove.NONE)
    return MemberMoveClaims(generation, pending, admitted, retained)


class StoredMemberMoveRequest(TypedDict):
    operation: str
    revision: str
    account: str
    group_member: NotRequired[dict[str, str]]
    profile_switch: NotRequired[bool]


def _encode_member_move_request(request: MemberMoveRequest) -> StoredMemberMoveRequest:
    fields = StoredMemberMoveRequest(operation=request.operation, revision=request.revision, account=request.account)
    if isinstance(request.driver, NativeGroupMove):
        fields["group_member"] = {"reference": request.driver.reference, "identity": request.driver.identity}
    elif request.driver is ProfileFamilyMove.SWITCH:
        fields["profile_switch"] = True
    return fields


def _write_member_move_claims(member: staff.StaffId, claims: MemberMoveClaims) -> None:
    path = _member_move_claim_path(member)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields: dict[str, object] = {"generation": claims.generation}
    if isinstance(claims.pending, MemberMoveRequest):
        fields["pending"] = _encode_member_move_request(claims.pending)
        if claims.retained_identity:
            fields["retained_identity"] = claims.retained_identity
    if isinstance(claims.admitted, MemberMoveClaim):
        fields["admitted"] = _encode_member_move_request(claims.admitted.request)
        fields["source_account"] = claims.admitted.source_account
        if claims.admitted.hand_move:
            fields["hand_move"] = True
        if claims.admitted.authority_generation:
            fields["authority_generation"] = claims.admitted.authority_generation
        if claims.admitted.native_start is NativeMoveStart.RESERVED:
            fields["native_start"] = claims.admitted.native_start.value
        if isinstance(claims.admitted.continuation, WorkerContinuationIntent):
            fields["continuation_prompt"] = claims.admitted.continuation.prompt
            fields["continuation_delivery"] = claims.admitted.continuation.delivery.value
    write_text_atomic(path, json.dumps(fields), new_file_mode=0o600)


def queue_member_move(member: staff.StaffId, request: MemberMoveRequest) -> MemberMoveClaims:
    """Replace the latest pending request while preserving the admitted move."""
    with claim_lock():
        claims = read_member_move_claims(member)
        if (claims.pending == request or isinstance(claims.admitted, MemberMoveClaim)
                and claims.admitted.request.operation == request.operation):
            return claims
        claims = replace(claims, pending=request, retained_identity="")
        _write_member_move_claims(member, claims)
        return claims


class CheckedMoveAdmission(Enum):
    CHECKED = "admit the checked request"


@dataclass(frozen=True)
class AccountSelectionAdmission:
    group: role_map.Role
    test_member: bool

    def selection(self, path: Path) -> MemberPinSelection:
        document = _member_pin_document(path)
        if self.test_member:
            return _test_pin_selection(document, self.group)
        return _pin_selection(path, document, self.group)

    def permits(self, selection: MemberPinSelection, target: str) -> bool:
        return selection.label == target or (not self.test_member and self.group != "workers")


def replacement_member_move_claims(member: staff.StaffId) -> MemberMoveClaims:
    try:
        return read_member_move_claims(member)
    except (ValueError, RecursionError):
        claims = MemberMoveClaims()
        _write_member_move_claims(member, claims)
        return claims


def admit_authority_member_move(member: staff.StaffId, admission: AccountSelectionAdmission,
                                request: MemberMoveRequest, source: str) -> int:
    """Compare the account selection and admit one operation on the authority."""
    if not role_map.is_role_map_host():
        if admission.test_member:
            _ = test_member_account(admission.group, requested=request.account)
        identity = request.driver.identity if isinstance(request.driver, NativeGroupMove) else ""
        result = role_map.ssh_role_map(("member-pin-write", member, admission.group, request.account, "test-role", "admit",
                                       request.operation, request.revision, source, identity)).strip()
        return int(result)
    with _member_selection_lock() as path, claim_lock():
        selection = admission.selection(path)
        if not admission.permits(selection, request.account) and (admission.test_member or not isinstance(request.driver, NativeGroupMove)):
            return 0
        claims = replacement_member_move_claims(member)
        prior = claims.admitted
        if isinstance(prior, MemberMoveClaim) and prior.request.operation == request.operation:
            if (prior.request.account, prior.request.driver) != (request.account, request.driver):
                return 0
            if prior.request != request:
                if request.revision != _pin_revision(selection):
                    return 0
                _write_member_move_claims(member, replace(claims, admitted=replace(prior, request=request)))
            return prior.generation
        if isinstance(prior, MemberMoveClaim) and prior.request.driver is ProfileFamilyMove.SWITCH:
            return 0
        if request.revision != _pin_revision(selection):
            return 0
        claim = _admit_member_move(member, replace(claims, pending=request, admitted=NoAdmittedMemberMove.NONE),
                                   request, request.revision, source)
        return claim.generation if isinstance(claim, MemberMoveClaim) else 0


def bind_authority_member_move(member: staff.StaffId, claim: MemberMoveClaim, generation: int) -> MemberMoveClaim:
    """Save the peer generation with the local claim before the stop."""
    with claim_lock():
        claims = read_member_move_claims(member)
        if claims.admitted != claim:
            raise ValueError("the member move changed before authority admission")
        updated = replace(claim, authority_generation=generation)
        _write_member_move_claims(member, replace(claims, admitted=updated))
        return updated


def finish_authority_member_move(member: staff.StaffId, operation: str, generation: int) -> bool:
    """Finish a proved operation and accept a replay after the claim was cleared."""
    if not role_map.is_role_map_host():
        result = role_map.ssh_role_map(("member-move-claim", "finish", member, operation, str(generation))).strip()
        return result == "finished"
    with claim_lock():
        receipt = _read_stop_document(_authority_member_receipt(member, operation))
        claims = read_member_move_claims(member)
        claim = claims.admitted
        matches = isinstance(claim, MemberMoveClaim) and (claim.request.operation, claim.generation) == (operation, generation)
        if not matches:
            return receipt.get("generation") == generation
        path = _authority_member_receipt(member, operation)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps({"generation": generation}), new_file_mode=0o600)
        _write_member_move_claims(member, replace(claims, admitted=NoAdmittedMemberMove.NONE))
        return True


def _authority_member_receipt(member: staff.StaffId, operation: str) -> Path:
    return member_move_claim_folder() / "finished" / native_row_key(member) / native_row_key(operation)


@dataclass(frozen=True)
class AuthorityGroupClaim:
    admission: GroupMemberAdmission
    generation: int
    revision: str


def read_authority_group_claim(member: staff.StaffId, operation: str) -> AuthorityGroupClaim | None:
    """Read a peer claim by its fixed member and operation ID."""
    if role_map.is_role_map_host():
        claim = read_member_move_claims(member).admitted
        if (isinstance(claim, MemberMoveClaim) and claim.request.operation == operation
                and isinstance(claim.request.driver, NativeGroupMove) and claim.request.driver.reference == member):
            return AuthorityGroupClaim(GroupMemberAdmission(member, claim.request.driver.identity, claim.request.account),
                                       claim.generation, claim.request.revision)
        return None
    value = role_map.ssh_role_map(("member-move-claim", "read", member, operation)).strip()
    if not value:
        return None
    fields = _json_object(cast(object, json.loads(value)))
    generation = fields.get("generation")
    revision = fields.get("revision")
    if type(generation) is not int or generation < 1 or not isinstance(revision, str):
        raise ValueError("invalid authority move generation")
    admission = _decode_group_member_admission(fields)
    if admission.reference != member:
        raise ValueError("the authority move refers to another member")
    return AuthorityGroupClaim(admission, generation, revision)


def admit_member_move(member: staff.StaffId, request: MemberMoveRequest, checked_revision: str, *,
                      previous: MemberMoveClaim | NoAdmittedMemberMove = NoAdmittedMemberMove.NONE,
                      source_account: str = "",
                      admission: CheckedMoveAdmission | AccountSelectionAdmission = CheckedMoveAdmission.CHECKED,
                      ) -> MemberMoveClaim | NoAdmittedMemberMove:
    """Admit a checked request or renew a recovered claim."""
    if (isinstance(admission, AccountSelectionAdmission) and role_map.is_role_map_host()
            and (not isinstance(previous, MemberMoveClaim) or previous.request != request)):
        with _member_selection_lock() as path, claim_lock():
            current = admission.selection(path)
            claims = read_member_move_claims(member)
            if (claims.admitted != previous or _pin_revision(current) != checked_revision
                    or not admission.permits(current, request.account)):
                return NoAdmittedMemberMove.NONE
            return _admit_member_move(member, claims, request, checked_revision, source_account)
    with claim_lock():
        claims = read_member_move_claims(member)
        if claims.admitted != previous:
            return NoAdmittedMemberMove.NONE
        return _admit_member_move(member, claims, request, checked_revision, source_account)


def _admit_member_move(member: staff.StaffId, claims: MemberMoveClaims, request: MemberMoveRequest,
                       checked_revision: str, source_account: str, *, hand_move: bool = False
                       ) -> MemberMoveClaim | NoAdmittedMemberMove:
    previous = claims.admitted
    generation = claims.generation + 1
    if (isinstance(previous, MemberMoveClaim)
            and request in (previous.request, replace(previous.request, revision=checked_revision))):
        pending = claims.pending
        claim = replace(previous, request=request, generation=generation, source_account=previous.source_account or source_account)
    else:
        if (not hand_move and claims.pending != request) or request.revision != checked_revision:
            return NoAdmittedMemberMove.NONE
        pending = claims.pending if hand_move else NoPendingMemberMove.NONE
        claim = MemberMoveClaim(request, generation, source_account, hand_move=hand_move)
    retained = claims.retained_identity if pending == claims.pending else ""
    _write_member_move_claims(member, MemberMoveClaims(claim.generation, pending, claim, retained))
    return claim


def replace_admitted_member_move_request(member: staff.StaffId, claim: MemberMoveClaim, request: MemberMoveRequest) -> None:
    """Replace the request on the expected admitted claim."""
    with claim_lock():
        claims = read_member_move_claims(member)
        if claims.admitted != claim:
            raise ValueError("the deferred profile switch claim changed")
        _write_member_move_claims(member, replace(claims, admitted=replace(claim, request=request)))


def record_member_move_continuation(member: staff.StaffId, claim: MemberMoveClaim, prompt: str) -> MemberMoveClaim:
    """Save the exact prompt that recovery must check before sending."""
    with claim_lock():
        claims = read_member_move_claims(member)
        if claims.admitted != claim or isinstance(claim.continuation, WorkerContinuationIntent):
            raise ValueError("The worker move changed before continuation.")
        intent = replace(claim, continuation=WorkerContinuationIntent(prompt))
        _write_member_move_claims(member, replace(claims, admitted=intent))
        return intent


def record_member_move_submission(member: staff.StaffId, claim: MemberMoveClaim) -> MemberMoveClaim:
    """Record the send attempt before the transport can accept it."""
    return _record_continuation_delivery(member, claim, ContinuationDelivery.SUBMITTED)


def mark_member_move_continued(member: staff.StaffId, claim: MemberMoveClaim) -> MemberMoveClaim:
    """Record the receipt for the saved continuation."""
    return _record_continuation_delivery(member, claim, ContinuationDelivery.CONFIRMED)


def _record_continuation_delivery(member: staff.StaffId, claim: MemberMoveClaim,
                                  delivery: ContinuationDelivery) -> MemberMoveClaim:
    with claim_lock():
        claims = read_member_move_claims(member)
        if (claims.admitted != claim or not isinstance(claim.continuation, WorkerContinuationIntent)
                or claim.continuation.delivery is ContinuationDelivery.CONFIRMED):
            raise ValueError("The worker move changed during continuation.")
        updated = replace(claim, continuation=replace(claim.continuation, delivery=delivery))
        _write_member_move_claims(member, replace(claims, admitted=updated))
        return updated


def finish_member_move(member: staff.StaffId, claim: MemberMoveClaim) -> bool:
    """Clear the admitted operation after an account check proves the outcome."""
    with claim_lock():
        claims = read_member_move_claims(member)
        current = claims.admitted
        if (not isinstance(current, MemberMoveClaim) or (current.request, current.generation) != (claim.request, claim.generation)
                or (isinstance(current.continuation, WorkerContinuationIntent)
                    and current.continuation.delivery is not ContinuationDelivery.CONFIRMED)):
            return False
        _write_member_move_claims(member, replace(claims, admitted=NoAdmittedMemberMove.NONE))
        return True


def finish_profile_switch_group(requests: dict[staff.StaffId, MemberMoveRequest]) -> None:
    """Release the completed switches in one claim lock."""
    with claim_lock():
        finished: dict[staff.StaffId, MemberMoveClaims] = {}
        for member, request in requests.items():
            claims = read_member_move_claims(member)
            claim = claims.admitted
            if not isinstance(claim, MemberMoveClaim) or claim.request.operation != request.operation:
                continue  # The completed submission can replay after another move starts.
            if claim.request != request:
                raise ValueError("the group profile switch claim changed before completion")
            finished[member] = replace(claims, admitted=NoAdmittedMemberMove.NONE)
        for member, claims in finished.items():
            _write_member_move_claims(member, claims)


def discard_pending_member_move(member: staff.StaffId, operation: str) -> None:
    """Clear one pending request after a check finds no work to move."""
    with claim_lock():
        claims = read_member_move_claims(member)
        if isinstance(claims.pending, MemberMoveRequest) and claims.pending.operation == operation:
            _write_member_move_claims(member, replace(claims, pending=NoPendingMemberMove.NONE, retained_identity=""))


@dataclass(frozen=True)
class ProfileMoveScope:
    role: str
    member: str = ""


@dataclass(frozen=True)
class ProfileMoveTarget:
    model: str = ""
    effort: str = ""
    account: str = ""
    remove_override: bool = False


PROFILE_ROLES: tuple[tuple[str, str, str, str], ...] = (
    ("producer", "producers", "producer", "producers"),
    ("showrunner", "showrunners", "showrunner", "showrunners"),
    ("unit", "units", "unit director", "units"),
    ("impl", "workers", "implementation worker", "workers · implement"),
    ("test", "workers", "test worker", "workers · test"),
    ("fix", "workers", "repair worker", "workers · fix"),
    ("review", "workers", "review worker", "workers · review"),
    ("designer", "", "", "designer"),
    ("reviewer", "", "", "reviewer"),
)


PROFILE_PILOT_REGISTRY_ENV = "ACCOUNTS_PROFILE_PILOT_REGISTRY"


def is_profile_pilot_registry(path: Path) -> bool:
    """Allow default changes only in the configured pilot registry."""
    from scripts.lib import models_registry

    configured = Path(os.environ.get(PROFILE_PILOT_REGISTRY_ENV, ""))
    if not configured.is_absolute():
        return False
    registry = path.resolve()
    return (registry == configured.resolve() == models_registry.registry_path().resolve()
            and registry != models_registry.DEFAULT_PATH.resolve())


def profile_submission_inputs(scope: ProfileMoveScope, target: ProfileMoveTarget) -> str:
    """Encode the scope and target saved with a move submission."""
    return json.dumps((scope.role, scope.member, target.model, target.effort, target.account, target.remove_override))


def is_test_profile_member(row: staff.StaffRow, kind: str) -> bool:
    """Identify a continuing test member of a role."""
    return development_roles.is_test_kind(row.kind) and is_profile_member(row, kind)


def is_profile_member(row: staff.StaffRow, kind: str) -> bool:
    """Identify a continuing member of a role. Document jobs keep their saved profile."""
    if row.awaits_legacy_removal or (not development_roles.is_test_kind(row.kind) and
                                    (isinstance(row.worktree, staff.RemovedWorktree) or isinstance(row.doc, staff.WrappedDoc))):
        return False
    if base_kind(row.kind) != "worker":
        return base_kind(row.kind) == kind
    return (isinstance(row.role, staff.KnownWorkerRole)
            and any(group == "workers" and role == row.role.value and kind in ("worker", role)
                    for role, group, _, _ in PROFILE_ROLES)
            and not isinstance(row.job_binding, staff.DocumentJobBinding))


def profile_preview_digest(preview_id: str) -> str:
    """Get the digest from an operator preview ID."""
    return preview_id.rsplit(":", 1)[-1]


class PreviewProfile(TypedDict):
    family: str
    model: str
    effort: str


class ProfileMemberResult(TypedDict):
    member: str
    owner: str
    account: str
    actual_profile: PreviewProfile
    profile: PreviewProfile
    observed_profile: NotRequired[PreviewProfile]
    actual_account: NotRequired[str]
    observed_account: NotRequired[str]
    native_session: NotRequired[str]
    owner_generation: NotRequired[int]
    eligible: bool
    reason: str
    short_reason: NotRequired[str]  # The reason for the row of the member, without its name or a command.
    revision: str
    operation_id: str
    status: str


class ModelPreview(TypedDict):
    role: str
    key: str
    source: str
    account: str
    requested_account: str
    account_verified: bool
    eligible: bool
    reason: str
    actual_profile: PreviewProfile
    profile: PreviewProfile
    revision: str
    request_id: str
    preview_id: str
    member: NotRequired[str]
    owner: NotRequired[str]
    remove_override: NotRequired[bool]
    operation_id: NotRequired[str]
    observed_profile: NotRequired[PreviewProfile]
    actual_account: NotRequired[str]
    observed_account: NotRequired[str]
    status: NotRequired[str]
    members: NotRequired[list[ProfileMemberResult]]
    # One text for each unit that keeps its program, because it delivers mail for that program.
    left_out: NotRequired[list[str]]
    exit_code: NotRequired[int]


@dataclass(frozen=True)
class ProfileMoveResult:
    report: ModelPreview
    exit_code: int


class StaleProfilePreview(ValueError):
    """The preview no longer matches the requested move."""

    def __init__(self) -> None:
        super().__init__("the preview is stale or belongs to a different request")


@dataclass(frozen=True)
class ProfileSubmission:
    request_id: str
    inputs: str
    preview_id: str
    operation_id: str
    preview: str
    result: str = ""
    owner: ClaimOwner | None = None
    progress: str = ""
    registry: str = ""
    pilot: bool | None = None

    def request_target(self) -> tuple[ProfileMoveScope, ProfileMoveTarget]:
        """Read the original scope and target from a receipt."""
        match cast(object, json.loads(self.inputs)):
            case [str(role), str(member), str(model), str(effort), str(account), bool(remove)]:
                return ProfileMoveScope(role, member), ProfileMoveTarget(model, effort, account, remove)
            case _:
                raise ValueError("invalid profile move inputs")


def _profile_submission_path(request_id: str) -> Path:
    key = sha256(request_id.encode()).hexdigest()
    return store_file().parent / "profile-move-requests" / f"{key}.json"


def queued_profile_request_id(registry: Path, entry_id: str, *, scope: ProfileMoveScope | None = None,
                              host: str = "") -> str:
    key = ("queued profile move", str(registry), entry_id)
    identity = json.dumps(key if scope is None else (*key, host, scope.role, scope.member))
    return sha256(identity.encode()).hexdigest()


def profile_submission_for_request(request_id: str) -> ProfileSubmission | None:
    """Read the controller receipt for a queued or bound request."""
    fields = _read_stop_document(_profile_submission_path(request_id))
    if not fields:
        return None
    saved = _decode_profile_submission(fields)
    if saved.request_id != request_id:
        raise ValueError("The profile move receipt belongs to a different request.")
    return saved


def read_profile_submission(request_id: str, inputs: str, preview_id: str, *, digest: bool = False
                            ) -> ProfileSubmission | None:
    """Find a saved submission and check that its request binds the same inputs."""
    saved = profile_submission_for_request(request_id)
    if saved is None:
        return None
    saved_id = profile_preview_digest(saved.preview_id) if digest else saved.preview_id
    if (saved.inputs, saved_id) != (inputs, preview_id):
        raise ValueError("the request ID already belongs to a different submission or preview")
    return saved


def _decode_profile_submission(fields: dict[str, object]) -> ProfileSubmission:
    saved_id, saved_inputs, saved_preview_id = fields.get("request_id"), fields.get("inputs"), fields.get("preview_id")
    operation, preview, result = fields.get("operation_id"), fields.get("preview"), fields.get("result", "")
    progress = fields.get("progress", "")
    registry, pilot = fields.get("registry", ""), fields.get("pilot")
    pid, start = fields.get("pid"), fields.get("start")
    if (not isinstance(saved_id, str) or not isinstance(saved_inputs, str) or not isinstance(saved_preview_id, str)
            or not isinstance(operation, str) or not re.fullmatch(r"[a-f0-9]{32}", operation)
            or not isinstance(preview, str) or not isinstance(result, str) or not isinstance(progress, str)
            or not isinstance(registry, str) or pilot is not None and not isinstance(pilot, bool)):
        raise ValueError("invalid profile move submission")
    if type(pid) is int and isinstance(start, str):
        owner = ClaimOwner(pid, start)
    elif pid is None and start is None:
        owner = None
    else:
        raise ValueError("invalid profile move owner")
    return ProfileSubmission(saved_id, saved_inputs, saved_preview_id, operation, preview, result, owner, progress,
                             registry, pilot)


def profile_submissions() -> Generator[ProfileSubmission]:
    """Read available move records in modification order."""
    records: list[tuple[int, ProfileSubmission]] = []
    for path in _profile_submission_path("").parent.glob("*.json"):
        try:
            modified = path.stat().st_mtime_ns
            saved = _decode_profile_submission(_read_stop_document(path))
            if path == _profile_submission_path(saved.request_id):
                records.append((modified, saved))
        except (OSError, ValueError, RecursionError) as error:
            print(f"Accounts move record {path}: {error}", file=sys.stderr)
    yield from (saved for _, saved in sorted(records, key=lambda record: record[0]))


def _profile_publication_path(request_id: str) -> Path:
    path = _profile_submission_path(request_id)
    return path.parent.with_name("profile-move-publications") / path.name


def save_profile_publication(submission: ProfileSubmission, commit: str) -> None:
    """Save the original request and its shared registry commit."""
    path = _profile_publication_path(submission.request_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = dict(request_id=submission.request_id, inputs=submission.inputs, preview_id=submission.preview_id,
                    operation_id=submission.operation_id, preview=submission.preview, commit=commit)
    write_text_atomic(path, json.dumps(document), new_file_mode=0o600)


def read_peer_profile_publication(filename: str) -> str:
    """Read a published move record from the other listener."""
    command = f'cat "$HOME/.local/state/accounts/profile-move-publications/"{shlex.quote(filename)}'
    try:
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", machines.other_machine(), command],
                                capture_output=True, text=True,
                                timeout=conf.read("accounts").whole("profile_publication.peer_timeout_seconds"),
                                check=False)
    except subprocess.TimeoutExpired:
        return ""
    return result.stdout if result.returncode == 0 else ""


def read_profile_publication(request_id: str, inputs: str, preview_id: str) -> tuple[ProfileSubmission, str] | None:
    """Read the publication record for this exact submission."""
    path = _profile_publication_path(request_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = read_peer_profile_publication(path.name)
    if not text:
        return None
    fields = _json_object(cast(object, json.loads(text)))
    saved = _decode_profile_submission(fields)
    commit = fields.get("commit")
    if (saved.request_id, saved.inputs, saved.preview_id) != (request_id, inputs, preview_id):
        return None
    if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40,64}", commit):
        raise ValueError("invalid profile move publication commit")
    return saved, commit


def find_open_profile_submission(operation: str, inputs: str) -> ProfileSubmission | None:
    """Find the submitted command for an admitted profile switch."""
    for path in _profile_submission_path("").parent.glob("*.json"):
        fields = _read_stop_document(path)
        if fields.get("operation_id") != operation or fields.get("inputs") != inputs or fields.get("result"):
            continue
        request_id, preview_id = fields.get("request_id"), fields.get("preview_id")
        if isinstance(request_id, str) and isinstance(preview_id, str) and path == _profile_submission_path(request_id):
            return read_profile_submission(request_id, inputs, preview_id)
    return None


def _write_profile_submission(saved: ProfileSubmission) -> None:
    fields: dict[str, str | int] = {
        "request_id": saved.request_id, "inputs": saved.inputs, "preview_id": saved.preview_id,
        "operation_id": saved.operation_id, "preview": saved.preview, "result": saved.result}
    if saved.owner is not None:
        fields.update(pid=saved.owner.pid, start=saved.owner.start)
    if saved.progress:
        fields["progress"] = saved.progress
    if saved.registry:
        fields["registry"] = saved.registry
    if saved.pilot is not None:
        fields["pilot"] = saved.pilot
    write_text_atomic(_profile_submission_path(saved.request_id), json.dumps(fields), new_file_mode=0o600)


def profile_submission_is_running(saved: ProfileSubmission) -> bool:
    """Check for a live process that applies this submission."""
    return not saved.result and saved.owner is not None and _claim_owner_is_live(saved.owner)


@contextmanager
def claim_profile_submission(request_id: str, inputs: str, preview_id: str, preview: str, *, operation_id: str = "",
                             digest: bool = False, admission: AbstractContextManager[None] | None = None
                             ) -> Generator[ProfileSubmission]:
    """Claim one submission and release the filesystem lock before executing it."""
    path = _profile_submission_path(request_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (admission if admission is not None else nullcontext()), claim_lock():
        saved = read_profile_submission(request_id, inputs, preview_id, digest=digest)
        if saved is None:
            from scripts.lib import models_registry

            registry = models_registry.registry_path()
            saved = ProfileSubmission(request_id, inputs, preview_id, operation_id or uuid4().hex, preview,
                                      registry=str(registry.absolute()), pilot=is_profile_pilot_registry(registry))
        if not saved.result:
            if profile_submission_is_running(saved):
                raise ValueError("the profile move request is in progress")
            saved = replace(saved, owner=own_claim_owner())
            _write_profile_submission(saved)
    try:
        with profile_move_claim_renewals():
            yield saved
    finally:
        if saved.owner is not None:
            with claim_lock():
                current = read_profile_submission(request_id, inputs, saved.preview_id)
                if current is not None and current.owner == saved.owner:
                    _write_profile_submission(replace(current, owner=None))


def finish_profile_submission(submission: ProfileSubmission, result: str) -> None:
    """Save the terminal result before returning the reply."""
    with claim_lock():
        current = read_profile_submission(submission.request_id, submission.inputs, submission.preview_id)
        if current != submission or submission.owner is None:
            raise ValueError("the profile move no longer owns this request")
        _write_profile_submission(replace(submission, result=result, owner=None))


def record_profile_submission_progress(submission: ProfileSubmission, progress: str) -> ProfileSubmission:
    """Save completed members while the submission still owns the request."""
    with claim_lock():
        current = read_profile_submission(submission.request_id, submission.inputs, submission.preview_id)
        if current != submission or submission.owner is None:
            raise ValueError("the profile move no longer owns this request")
        updated = replace(submission, progress=progress)
        _write_profile_submission(updated)
        return updated


if TYPE_CHECKING:
    from scripts.whoami.account import ResolvedHistoryLabel, HistoricalAccountUnresolved


class HistoryResolver(Protocol):
    def resolve_history_label(self, label: str, at: str, *, login: str = "") -> ResolvedHistoryLabel | HistoricalAccountUnresolved: ...


@dataclass(frozen=True)
class HomeAccountUnresolved:
    """The journal lacks evidence of the numbered login this home held then."""

    home: Path

    @override
    def __str__(self) -> str:
        return "home account unresolved"


HistoricalAccountLabel = str | HomeAccountUnresolved


class MoveCommon(TypedDict):
    request_id: NotRequired[str]
    at: str
    tool: Literal["claude", "codex"]
    subject: str
    move_id: str


RequestedFields = TypedDict("RequestedFields", {"from": HistoricalAccountLabel, "to": HistoricalAccountLabel, "why": str,
                                              "window": role_map.RecordedRefusalWindow, "reset": NotRequired[str]})


MoveCause = Literal["refusal", "credits off", "by hand", "auto"]


class RecordedMoveRequest(MoveCommon, RequestedFields):
    terminal: NotRequired[str]
    kind: Literal["requested"]
    cause: NotRequired[MoveCause]
    scope: NotRequired[ReadOnly[Literal["group", "session"]]]


class RequestedMove(RecordedMoveRequest):
    scope: Literal["group", "session"]


class ConfirmedMove(MoveCommon):
    kind: Literal["confirmed"]
    home: NotRequired[str]
    config_dir: NotRequired[str]
    worker: NotRequired[str]
    run: NotRequired[str]
    # The members that a confirmed group move left on their account, with the reason.
    unmoved: NotRequired[dict[str, str]]


class FailedMove(MoveCommon):
    kind: Literal["failed"]
    reason: str


class WaitedMove(MoveCommon):
    kind: Literal["waited"]
    window: role_map.RecordedRefusalWindow
    reset: str


class WaitEndedMove(MoveCommon):
    kind: Literal["wait ended"]


class NoRoomMove(MoveCommon):
    kind: Literal["no room"]
    earliest_reset: str


class RoomAgainMove(MoveCommon):
    kind: Literal["room again"]
    label: HistoricalAccountLabel


MoveOutcomeEntry = ConfirmedMove | FailedMove | WaitedMove | WaitEndedMove | NoRoomMove | RoomAgainMove
MoveEntry = RecordedMoveRequest | MoveOutcomeEntry
MoveWriteEntry = RequestedMove | MoveOutcomeEntry


@dataclass(frozen=True)
class UnknownFallbackOwner:
    """The routing has no recorded numbered owner."""

    @override
    def __str__(self) -> str:
        return "owner unknown"


class RoutingCommon(TypedDict):
    at: str
    tool: Literal["codex"]
    fallback_at: str
    owner: str | UnknownFallbackOwner


class RoutedToClaude(RoutingCommon):
    kind: Literal["routed to claude"]
    cause: Literal["refusal", "credits off", "auto"]
    why: str
    moved: list[str]
    claude_account: NotRequired[str]


class RoutedBack(RoutingCommon):
    kind: Literal["routed back"]
    restored: list[str]
    kept: list[str]


class RoutingNotRestored(RoutingCommon):
    kind: Literal["routing not restored"]
    outcome: Literal["partial", "failed"]
    restored: list[str]
    kept: list[str]
    failed: list[str]


RoutingEntry = RoutedToClaude | RoutedBack | RoutingNotRestored
JournalEntry = MoveEntry | RoutingEntry


def store_file() -> Path:
    return Path.home() / ".local" / "state" / "accounts" / "moves.jsonl"


@dataclass(frozen=True)
class MoveInProgress(MoveHandedOff):
    account: str
    command: str = field(default="", compare=False)


@dataclass(frozen=True)
class MoveWaitingForRow(StopFailed):
    """The batch could not take the session or staff row lock."""

    command: str = field(default="", compare=False)


@dataclass(frozen=True)
class MoveSuperseded(StopFailed):
    """A later request replaced this detached move."""

    reason: str = "a newer move ran"


class ExplicitMoveTarget(Enum):
    REQUESTED_ACCOUNT = "use the requested account"
    GROUP_ACCOUNT = "use the account requested by a group operation"


@dataclass(frozen=True)
class FollowGroupAccount:
    group: role_map.ClaudeGroup


@dataclass(frozen=True)
class SelectedGroupMove(FollowGroupAccount):
    """Move members for one published group selection."""

    selection_id: str
    initial_batch: str = ""
    previous_selection: PreviousGroupSelection | None = None


@dataclass(frozen=True)
class MoveMember:
    reference: str
    name: str


@dataclass(frozen=True)
class HandMoveSession:
    name: str


class MoveInitiator(Enum):
    AUTOMATIC = "automatic"
    CONSOLE = "console page"
    HAND = "terminal"


# A workers move keeps who started it as its reason, also in a detached process.
WORKERS_MOVE_BY_CONSOLE = f"nate: {MoveInitiator.CONSOLE.value}"
WORKERS_MOVE_BY_QUEUE = "nate: queued workers move"

GROUP_MOVE_BUSY_REASON = "Another move is in progress. Try again when it ends."


@dataclass(frozen=True)
class MoveQueued:
    """The move has not started this member."""


@dataclass(frozen=True)
class MoveDestinationUnselected:
    """The move has no recorded destination."""


MoveDestination = str | MoveDestinationUnselected


@dataclass(frozen=True)
class MemberMoving:
    started: datetime
    target: MoveDestination = field(default_factory=MoveDestinationUnselected)
    stopped: bool = False


@dataclass(frozen=True)
class MemberMoved:
    ended: datetime
    elapsed: timedelta
    recovered_holder: str = ""
    target: MoveDestination = field(default_factory=MoveDestinationUnselected)
    # The staff record shows a later start on the target.
    later: bool = False
    # The worker is paused or exited, or it has no work, and the move did not start it.
    kept_stopped: bool = False
    stopped_state: str = ""


@dataclass(frozen=True)
class MemberAlreadyOnTarget:
    ended: datetime
    elapsed: timedelta
    target: str
    # The worker is paused or exited, or it has no work, and the move did not start it.
    kept_stopped: bool = False
    stopped_state: str = ""


class MoveFailureKind(Enum):
    MOVE_IN_PROGRESS = "move in progress"
    NO_SAVED_SESSION = "no saved session"
    ROW_HELD = "row held"
    MOVE_ENDED = "move ended"
    USER_STOP = "Stopped by nate"
    WORKER_PAUSED = "worker paused"
    PROGRAM_CHANGE_OPEN = "program change open"
    NO_USAGE = "no usage"
    OTHER = "other"


ROW_HELD_REASON = "Another operation held this row."
MOVE_ENDED_REASON = "The move process ended before this row moved."
USER_STOP_REASON = MoveFailureKind.USER_STOP.value


@dataclass(frozen=True)
class MoveStoppedByUser(StopFailed):
    """The batch released a member before the first stop signal."""

    reason: str = USER_STOP_REASON


class GroupAdmissionClosed(ValueError):
    """The group selection no longer permits the batch to stop a member."""


@dataclass(frozen=True)
class MemberMoveFailed:
    ended: datetime
    elapsed: timedelta
    reason: str
    target: MoveDestination = field(default_factory=MoveDestinationUnselected)
    stopped: bool = False
    failure_kind: MoveFailureKind = MoveFailureKind.OTHER
    turn_pending: bool = False
    account_unsaved: bool = False
    pane_stopped: bool = False

    def without_running_account(self, *, pane_stopped: bool = False) -> MemberMoveFailed:
        return MemberMoveFailed(self.ended, self.elapsed, self.reason, self.target, failure_kind=self.failure_kind,
                                turn_pending=self.turn_pending, account_unsaved=self.account_unsaved, pane_stopped=pane_stopped)


@dataclass(frozen=True, kw_only=True)
class MemberRetainedOnAccount(MemberMoveFailed):
    """The live replacement stayed on its current account."""

    account: str


@dataclass(frozen=True)
class MemberWaiting:
    """A job holds the member or group lock."""

    started: datetime
    holder: str
    target: MoveDestination = field(default_factory=MoveDestinationUnselected)


MoveMemberState = MoveQueued | MemberWaiting | MemberMoving | MemberMoved | MemberAlreadyOnTarget | MemberMoveFailed


class MoveMemberKind(Enum):
    NATIVE = "native"
    STAFF = "staff"
    REQUEST = "request"


class MoveResumeMessage(Enum):
    DELIVERED = "delivered"
    PENDING = "pending"
    SENT = "sent"
    QUEUED = "queued"
    UNCONFIRMED = "unconfirmed"


class MoveStep(Enum):
    TRIGGER_TO_ADMISSION = "trigger_to_admission"
    MEMBER_DISCOVERY = "member_discovery"
    OWNER_LOOKUP = "owner_lookup"
    SOURCE_READ = "source_read"
    ROW_LOCK = "row_lock"
    CLAIM = "claim"
    CLAIM_RECHECK = "claim_recheck"
    SHUTDOWN_CONFIG_READ = "shutdown_config_read"
    SCHEDULED_PROGRESS_READ = "scheduled_progress_read"
    FIRST_SIGNAL = "first_signal"
    CONFIRMED_EXIT = "confirmed_exit"
    TRIGGER_TO_SIGNAL = "trigger_to_signal"
    TRIGGER_TO_EXIT = "trigger_to_exit"
    SIGNAL_LOCK_WAIT = "signal_lock_wait"
    CLAIM_LOCK_WAIT = "claim_lock_wait"
    ADMISSION_TO_STOP = "admission_to_stop"
    DELIVERY_LOCK_WAIT = "delivery_lock_wait"
    DIRECTOR_RELEASE = "director_release"
    PROGRESS_LOCK_WAIT = "progress_lock_wait"
    PROGRESS_FILE_LOCK_WAIT = "progress_file_lock_wait"
    PROGRESS_PUBLISH = "progress_publish"
    RESUME_CLAIM_LOCK_WAIT = "resume_claim_lock_wait"
    RESUME_RESERVE = "resume_reserve"
    REBOOT_LOCK_WAIT = "reboot_lock_wait"
    RESUME_ROW_LOCK_WAIT = "resume_row_lock_wait"
    PANE_READ = "pane_read"
    PANE_LOCK_WAIT = "pane_lock_wait"
    PANE_WRITE = "pane_write"
    PANE_RESTORE = "pane_restore"
    REGISTRY_READ = "registry_read"
    CONVERSATION_PLACE = "conversation_place"
    LAUNCH_SELECTION = "launch_selection"
    RETITLE = "retitle"
    OPENING_BUILD = "opening_build"
    WORKER_RECOVERY = "worker_recovery"
    CODE_MODE = "code_mode"
    TRANSCRIPT_OFFSETS = "transcript_offsets"
    RESUME_SETUP = "resume_setup"
    PANE_OPEN = "pane_open"
    COMMAND_BUILD = "command_build"
    EXIT_TO_SUBMIT = "exit_to_submit"
    EXIT_TO_SUBMIT_GAP = "exit_to_submit_gap"
    LAUNCH_NAMES = "launch_names"
    PROMPT_RETIRE = "prompt_retire"
    PANE_PROOF = "pane_proof"
    COMMAND_SUBMIT = "command_submit"
    NATIVE_START = "native_start"
    NATIVE_PROOF = "native_proof"
    COUNT = "count"


class OutsideMemberMove(Enum):
    INACTIVE = "no member timing"


member_step_times: ContextVar[dict[MoveStep, float] | OutsideMemberMove] = ContextVar(
    "member_step_times", default=OutsideMemberMove.INACTIVE)


@contextmanager
def time_step(step: MoveStep, *, exclude: tuple[MoveStep, ...] = ()) -> Generator[None]:
    """Add each interval to the current member, including work that fails."""
    times = member_step_times.get()
    if isinstance(times, OutsideMemberMove):
        yield
        return
    previous = sum(times.get(part, 0.0) for part in exclude) if exclude else 0.0
    began = time.monotonic()
    try:
        yield
    finally:
        elapsed = time.monotonic() - began
        if exclude:
            elapsed -= sum(times.get(part, 0.0) for part in exclude) - previous
        times[step] = times.get(step, 0.0) + max(0.0, elapsed)


@dataclass(frozen=True)
class MovePreparation:
    triggered_at: float
    step_times: Mapping[MoveStep, float] = field(default_factory=dict[MoveStep, float])

    def with_step(self, step: MoveStep, seconds: float) -> MovePreparation:
        return replace(self, step_times={**self.step_times, step: self.step_times.get(step, 0) + seconds})

    def admitted(self) -> MovePreparation:
        if MoveStep.TRIGGER_TO_ADMISSION in self.step_times:
            return self
        return replace(self, step_times={
            **self.step_times, MoveStep.TRIGGER_TO_ADMISSION: time.monotonic() - self.triggered_at})


current_move_preparation: ContextVar[MovePreparation | None] = ContextVar("move_preparation", default=None)


@contextmanager
def use_move_preparation(preparation: MovePreparation) -> Generator[None]:
    token = current_move_preparation.set(preparation)
    try:
        yield
    finally:
        current_move_preparation.reset(token)


@dataclass(frozen=True)
class LateResume:
    identity: str
    move_id: str
    message: str


@dataclass(frozen=True)
class MoveMemberProgress:
    member: MoveMember
    state: MoveMemberState
    kind: MoveMemberKind = MoveMemberKind.NATIVE
    source_account: str | None = None
    step_times: Mapping[MoveStep, float] = field(default_factory=dict[MoveStep, float], kw_only=True)
    resume_message: MoveResumeMessage | None = field(default=None, kw_only=True)
    resume_command: str = field(default="", kw_only=True)
    late_resume: LateResume | None = field(default=None, kw_only=True)
    waited_for: str = field(default="", kw_only=True)
    retry_batch: str = field(default="", kw_only=True, compare=False)
    writer_ended: bool | None = field(default=None, kw_only=True, compare=False)

    def account_if_skipped(self, previous_group_account: str) -> str:
        if isinstance(self.state, MemberRetainedOnAccount):
            return self.state.account
        return previous_group_account if self.source_account is None else self.source_account


@dataclass(frozen=True)
class StoppedGroupMove:
    source: str
    ended: datetime
    restored: bool
    restored_account: str | None = None


@dataclass(frozen=True)
class MoveCardSelection:
    """A later result can hide the last active member of an earlier batch."""

    live: bool
    member_batches: Mapping[str, str]


class MoveScope(Enum):
    """The members that a move selects."""

    GROUP = "group"
    MEMBER = "member"


@dataclass(frozen=True)
class MoveProgress:
    batch_id: str
    group: str
    target: MoveDestination
    reason: str
    initiator: HandMoveSession | MoveInitiator
    started: datetime
    members: tuple[MoveMemberProgress, ...]
    cause: MoveCause = "by hand"
    selection_id: str = ""
    stopped: StoppedGroupMove | None = None
    stop_requested: bool = False
    stop_allowed: bool = False
    previous_selection: PreviousGroupSelection | None = None
    machine: str = ""
    staged_revision: str = ""
    step_times: Mapping[MoveStep, float] = field(default_factory=dict[MoveStep, float], kw_only=True)
    ended_at: datetime | None = field(default=None, kw_only=True, compare=False)
    writer_dead: bool = field(default=False, kw_only=True, compare=False)
    retry_of: str = field(default="", kw_only=True)
    scope: MoveScope = field(default=MoveScope.GROUP, kw_only=True)
    card_selection: MoveCardSelection | None = field(default=None, kw_only=True)

    @property
    def active(self) -> bool:
        if self.card_selection is not None:
            return self.card_selection.live
        return any(isinstance(row.state, (MoveQueued, MemberWaiting, MemberMoving)) for row in self.members)

    @property
    def moved_count(self) -> int:
        return sum(isinstance(row.state, MemberMoved) for row in self.members)

    @property
    def not_moved_count(self) -> int:
        return sum(row.kind is not MoveMemberKind.REQUEST and not isinstance(row.state, (MemberMoved, MemberAlreadyOnTarget))
               for row in self.members)


@dataclass(frozen=True)
class MoveBatchResult:
    target: str | FollowGroupAccount
    pending: tuple[MoveMember, ...]


def native_row_key(reference: str) -> str:
    return "native-" + sha256(reference.encode()).hexdigest()


@dataclass(frozen=True)
class ClaimOwner:
    """The process of a user command; its claim is live while this process lives."""

    pid: int
    start: str


@dataclass(frozen=True)
class MoveNotEnded:
    """The writer has not marked the end of the batch."""


@dataclass(frozen=True)
class TrackedMove:
    progress: MoveProgress
    owner: ClaimOwner
    updated: datetime
    ended: datetime | MoveNotEnded = field(default_factory=MoveNotEnded)
    remote_expires: datetime | None = None


def _progress_folder() -> Path:
    return store_file().parent / "move-progress"


def _progress_path(batch_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", batch_id):
        raise ValueError("invalid move batch id")
    return _progress_folder() / f"{batch_id}.json"


def _json_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a move record object")
    return cast(dict[str, object], value)


def _read_stop_document(path: Path) -> dict[str, object]:
    try:
        return _json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    except FileNotFoundError:
        return {}


def group_revision(groups: role_map.StoredGroupSelections, group: role_map.ClaudeGroup) -> str:
    effective = role_map.effective_claude_group(groups, group)
    return json.dumps((effective, groups.get(effective)), sort_keys=True)


def selection_id(groups: role_map.StoredGroupSelections, group: role_map.ClaudeGroup) -> str:
    selected = cast(str | role_map.StoredGroupSelection | None, groups.get(group))
    return selected["move_id"] if isinstance(selected, dict) else ""


@dataclass(frozen=True)
class PreviousExplicitSelection:
    entry: str | role_map.StoredGroupSelection
    source: str


@dataclass(frozen=True)
class PreviousInheritedSelection:
    source: str


@dataclass(frozen=True)
class PreviouslyUnconfiguredGroup:
    source: Literal[""] = ""


PreviousGroupSelection = PreviousExplicitSelection | PreviousInheritedSelection | PreviouslyUnconfiguredGroup


def selection_progress_path(move_id: str) -> Path:
    return _progress_folder() / "selections" / _progress_path(move_id).name


def encode_previous_group_selection(previous: PreviousGroupSelection) -> dict[str, object]:
    if isinstance(previous, PreviousExplicitSelection):
        return {"kind": "explicit", "previous": previous.entry, "source": previous.source}
    if isinstance(previous, PreviousInheritedSelection):
        return {"kind": "inherited", "source": previous.source}
    return {"kind": "unconfigured"}


def decode_previous_group_selection(group: role_map.ClaudeGroup, value: object) -> PreviousGroupSelection:
    fields = _json_object(value)
    kind = fields["kind"]
    source = fields.get("source", "")
    if not isinstance(source, str):
        raise ValueError("invalid previous group account")
    if kind == "explicit":
        decoded = role_map.decode_role_map_strict(json.dumps({"groups": {group: fields["previous"]}, "workers": ""}))
        entry = cast(str | role_map.StoredGroupSelection | None, decoded.groups.get(group))
        if isinstance(entry, (str, dict)):
            return PreviousExplicitSelection(entry, source)
    elif kind == "inherited":
        return PreviousInheritedSelection(source)
    elif kind == "unconfigured":
        return PreviouslyUnconfiguredGroup()
    raise ValueError("invalid previous group selection")


def previous_group_selection(group: role_map.ClaudeGroup, groups: role_map.StoredGroupSelections,
                             source: str) -> PreviousGroupSelection:
    entry = cast(str | role_map.StoredGroupSelection | None, groups.get(group))
    if isinstance(entry, (str, dict)):
        return PreviousExplicitSelection(entry, source)
    if role_map.effective_claude_group(groups, group) in groups:
        return PreviousInheritedSelection(source)
    return PreviouslyUnconfiguredGroup()


def _save_selection_history(group: role_map.ClaudeGroup, move_id: str, previous: PreviousGroupSelection) -> None:
    path = selection_progress_path(move_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = encode_previous_group_selection(previous) | {"group": group}
    write_text_atomic(path, json.dumps(fields), new_file_mode=0o600)


def retain_selection_history(progress: MoveProgress) -> None:
    group = claude_move_group(progress.group)
    if group is not None and progress.selection_id == progress.batch_id and progress.previous_selection is not None:
        _save_selection_history(group, progress.batch_id, progress.previous_selection)


def save_selection_progress(group: role_map.ClaudeGroup, move_id: str, groups: role_map.StoredGroupSelections,
                            source: str) -> None:
    """Save the previous entry before the selection write."""
    previous = previous_group_selection(group, groups, source)
    try:
        record = read_tracked_move(move_id)
    except FileNotFoundError:
        _save_selection_history(group, move_id, previous)
        return
    write_move_progress(replace(record, progress=replace(record.progress, previous_selection=previous)))


def read_previous_selection(group: role_map.ClaudeGroup, move_id: str) -> PreviousGroupSelection | None:
    if not re.fullmatch(r"[a-f0-9]{32}", move_id):
        return None
    try:
        progress = read_tracked_move(move_id).progress
    except FileNotFoundError:
        pass
    else:
        if progress.group == group and progress.previous_selection is not None:
            return progress.previous_selection
    fields = _read_stop_document(selection_progress_path(move_id))
    if not fields:
        return None
    if fields["group"] != group:
        raise ValueError("invalid previous group selection")
    return decode_previous_group_selection(group, fields)


@dataclass(frozen=True)
class PendingGroupRestore:
    selection: str
    previous: PreviousGroupSelection
    revision: str
    batches: tuple[str, ...] = ()


@dataclass(frozen=True)
class GroupStopRequest:
    source: str
    revision: str
    requested: datetime
    restored_account: str | None = None


def _group_stop_path(group: role_map.ClaudeGroup) -> Path:
    return _progress_folder() / "stops" / f"{group}.json"


@contextmanager
def group_admission_lock(group: role_map.ClaudeGroup) -> Generator[None]:
    """Order group selection and progress writes."""
    path = _group_stop_path(group).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path):
        yield


@contextmanager
def group_signal_fence(group: role_map.ClaudeGroup, *, exclusive: bool = False) -> Generator[None]:
    """Allow concurrent signals. Close admission before a stop or selection write."""
    path = _group_stop_path(group).with_suffix(".signal-fence.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


def request_group_stop(group: role_map.ClaudeGroup, batches: set[str], selections: set[str], *,
                       restore: PendingGroupRestore | None, now: datetime, paused_revision: str = "") -> None:
    """Record acceptance and the pending restore in one write."""
    path = _group_stop_path(group)
    document = _read_stop_document(path)
    requests = _json_object(document.get("requests", {}))
    for key in batches | selections:
        _ = requests.setdefault(key, {"requested": now.isoformat()})
    document["requests"] = requests
    if restore is not None:
        document["restore"] = encode_previous_group_selection(restore.previous) | {
            "selection": restore.selection, "revision": restore.revision, "state": "pending",
            "batches": sorted(batches)}
    if paused_revision:
        document["paused_revision"] = paused_revision
    write_text_atomic(path, json.dumps(document), new_file_mode=0o600)


def pending_group_restore(group: role_map.ClaudeGroup) -> PendingGroupRestore | None:
    document = _read_stop_document(_group_stop_path(group))
    restore = _json_object(document.get("restore", {}))
    if restore.get("state") != "pending":
        return None
    selection, revision = restore.get("selection"), restore.get("revision")
    if not isinstance(selection, str) or not isinstance(revision, str):
        raise ValueError("invalid pending group restore")
    batches = restore.get("batches", [selection])
    if not isinstance(batches, list) or any(not isinstance(item, str) for item in cast(list[object], batches)):
        raise ValueError("invalid batches for group restore")
    return PendingGroupRestore(selection, decode_previous_group_selection(group, restore), revision, tuple(cast(list[str], batches)))


def finish_group_restore(group: role_map.ClaudeGroup, revision: str, restored_account: str) -> None:
    """Save the restore result after the selection write."""
    path = _group_stop_path(group)
    document = _read_stop_document(path)
    restore = _json_object(document["restore"])
    restore["state"] = "restored" if revision else "superseded"
    if revision:
        document["paused_revision"] = revision
        requests = _json_object(document["requests"])
        request = _json_object(requests[cast(str, restore["selection"])])
        request["revision"] = revision
        request["restored_account"] = restored_account
    write_text_atomic(path, json.dumps(document), new_file_mode=0o600)


def update_pending_restore_revision(group: role_map.ClaudeGroup, revision: str) -> None:
    path = _group_stop_path(group)
    document = _read_stop_document(path)
    restore = _json_object(document["restore"])
    restore["revision"] = revision
    write_text_atomic(path, json.dumps(document), new_file_mode=0o600)


def mark_stopped_batches_restored(group: role_map.ClaudeGroup, restore: PendingGroupRestore,
                                 restored_account: str) -> None:
    for batch_id in restore.batches:
        try:
            record = read_tracked_move(batch_id)
        except (FileNotFoundError, ValueError):
            continue
        progress = record.progress
        stop = progress.stopped
        if progress.group == group and progress.selection_id == restore.selection and stop is not None and not stop.restored:
            stopped = replace(stop, restored=True, restored_account=restored_account)
            write_move_progress(replace(record, progress=replace(progress, stopped=stopped)))


def group_stop_request(group: role_map.ClaudeGroup, batch_id: str, move_id: str) -> GroupStopRequest | None:
    document = _read_stop_document(_group_stop_path(group))
    requests = _json_object(document.get("requests", {}))
    raw = requests.get(batch_id, requests.get(move_id))
    if raw is None:
        return None
    fields = _json_object(raw)
    source, revision = fields.get("source", ""), fields.get("revision", "")
    if not isinstance(source, str) or not isinstance(revision, str):
        raise ValueError("invalid group stop request")
    restored_account = fields.get("restored_account")
    if move_id and move_id != batch_id and not revision and move_id in requests:
        selection_request = _json_object(requests[move_id])
        revision = selection_request.get("revision", "")
        restored_account = selection_request.get("restored_account")
    if not isinstance(revision, str) or restored_account is not None and not isinstance(restored_account, str):
        raise ValueError("invalid group stop restore result")
    return GroupStopRequest(source, revision, _progress_time(fields["requested"]), restored_account)


def completion_paused(group: role_map.ClaudeGroup, groups: role_map.StoredGroupSelections) -> bool:
    document = _read_stop_document(_group_stop_path(group))
    revision = group_revision(groups, group)
    restore = _json_object(document.get("restore", {}))
    return (document.get("paused_revision") == revision
            or (restore.get("state") == "pending" and restore.get("revision") == revision)
            or group_stop_request(group, "", selection_id(groups, group)) is not None)


def completion_selection_id(groups: role_map.StoredGroupSelections, group: role_map.ClaudeGroup) -> str:
    return selection_id(groups, group) or group_revision(groups, group)


def has_group_stops(group: role_map.ClaudeGroup) -> bool:
    return _group_stop_path(group).exists()


@dataclass(frozen=True)
class RemoteGroupBatch:
    batch_id: str
    selection_id: str
    machine: str
    pid: int
    expires: datetime


def register_remote_group_batch(group: role_map.ClaudeGroup, batch_id: str, move_id: str, payload: str) -> None:
    """Renew the lease and update the host progress in one write."""
    record = _remote_group_progress(group, batch_id, move_id, payload)
    if isinstance(record.ended, datetime):
        return
    expires = datetime.now(timezone.utc) + timedelta(seconds=remote_group_registration_lifetime())
    write_move_progress(replace(record, remote_expires=expires))


def remote_group_registration_lifetime() -> int:
    return conf.read("accounts").whole("remote_group_registration_expiry_seconds")


def remote_group_batches(group: role_map.ClaudeGroup) -> tuple[RemoteGroupBatch, ...]:
    return tuple(RemoteGroupBatch(record.progress.batch_id, record.progress.selection_id, record.progress.machine,
                                  record.owner.pid, record.remote_expires)
                 for record in open_group_batches(group) if record.remote_expires is not None)


def _remote_group_progress(group: role_map.ClaudeGroup, batch_id: str, move_id: str, payload: str) -> TrackedMove:
    incoming = _decode_tracked_move(batch_id, _json_object(cast(object, json.loads(payload))))
    progress = incoming.progress
    if (progress.group != group or progress.selection_id != move_id or not move_id or not progress.stop_allowed
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", progress.machine)):
        raise ValueError("invalid remote group progress")
    try:
        existing = read_tracked_move(batch_id)
    except FileNotFoundError:
        previous = read_previous_selection(group, move_id) or progress.previous_selection
        return replace(incoming, progress=replace(progress, previous_selection=previous))
    if existing.progress.machine != progress.machine or existing.progress.group != group:
        raise ValueError("the move belongs to another machine or group")
    if isinstance(existing.ended, datetime) or (
            isinstance(incoming.ended, MoveNotEnded) and existing.updated > incoming.updated):
        return existing
    if existing.progress.selection_id == move_id:
        previous = existing.progress.previous_selection or progress.previous_selection
        incoming = replace(incoming, progress=replace(progress, previous_selection=previous))
    return incoming


def publish_remote_group_result(group: role_map.ClaudeGroup, batch_id: str, move_id: str, payload: str) -> None:
    record = _remote_group_progress(group, batch_id, move_id, payload)
    if not isinstance(record.ended, datetime):
        raise ValueError("the remote group move has not ended")
    if record.progress.stopped is None and all(row.kind is MoveMemberKind.REQUEST for row in record.progress.members):
        retain_selection_history(record.progress)
        _progress_path(batch_id).unlink(missing_ok=True)
    else:
        write_move_progress(replace(record, remote_expires=None))


def tracked_group_batches(group: role_map.ClaudeGroup) -> Generator[TrackedMove]:
    for path in _progress_folder().glob("*.json"):
        try:
            record = read_tracked_move(path.stem)
        except (FileNotFoundError, ValueError):
            continue
        progress = record.progress
        if progress.group == group and progress.stop_allowed:
            yield record


def open_group_batches(group: role_map.ClaudeGroup) -> tuple[TrackedMove, ...]:
    records = (record for record in tracked_group_batches(group) if isinstance(record.ended, MoveNotEnded)
               and (record.progress.active or record.remote_expires is not None or group_batch_live(record)
                    or group_stop_request(group, record.progress.batch_id, record.progress.selection_id) is not None))
    return tuple(sorted(records, key=lambda record: record.progress.started, reverse=True))


@dataclass(frozen=True)
class AnyGroupSelection:
    """A refusal must leave every live selection of this group alone."""


def running_group_batch(group: role_map.ClaudeGroup, selection: str | AnyGroupSelection) -> TrackedMove | None:
    """Find the local owner of this selection, including a child without a user claim."""
    return next((record for record in tracked_group_batches(group)
                 if not record.progress.machine and record.remote_expires is None
                 and (isinstance(selection, AnyGroupSelection) or record.progress.selection_id == selection)
                 and isinstance(record.ended, MoveNotEnded)
                 and group_batch_live(record)), None)


def group_batch_live(record: TrackedMove) -> bool:
    if record.remote_expires is not None:
        return record.remote_expires > datetime.now(timezone.utc)
    if record.progress.machine:
        return False
    return _claim_owner_is_live(record.owner)


@dataclass(frozen=True)
class ActiveMovesOnEitherHost:
    """Accept active move records from either host."""


@dataclass(frozen=True)
class LocalMovesStartedAfter:
    """Accept local member moves that started after the cutoff."""

    cutoff: datetime


ACTIVE_MOVES_ON_EITHER_HOST = ActiveMovesOnEitherHost()


def read_moving_staff_ids(identities: Collection[staff.StaffId], *,
                          scope: ActiveMovesOnEitherHost | LocalMovesStartedAfter = ACTIVE_MOVES_ON_EITHER_HOST,
                          ) -> set[staff.StaffId]:
    """Read staff IDs that are moving now without writing recovery results."""
    pending = set(identities)
    if not pending:
        return set()
    moving: set[staff.StaffId] = set()
    for path in _progress_folder().glob("*.json"):
        try:
            record = read_tracked_move(path.stem)
        except (OSError, ValueError):
            continue
        if not isinstance(record.ended, MoveNotEnded):
            continue
        if isinstance(scope, LocalMovesStartedAfter) and (record.progress.machine or record.remote_expires is not None):
            continue
        matching = {identity for row in record.progress.members
                    if row.kind is MoveMemberKind.STAFF and (identity := staff.StaffId(row.member.reference)) in pending
                    and isinstance(row.state, MemberMoving)
                    and (isinstance(scope, ActiveMovesOnEitherHost) or row.state.started > scope.cutoff)}
        if matching and group_batch_live(record):
            moving.update(matching)
            pending.difference_update(matching)
            if not pending:
                break
    return moving


@dataclass(frozen=True)
class GroupMemberAdmission:
    reference: str
    identity: str
    target: str


def _group_admissions(batch_id: str) -> Path:
    return _progress_folder() / "admissions" / _progress_path(batch_id).stem


def _read_group_admission(path: Path) -> GroupMemberAdmission | None:
    fields = _read_stop_document(path)
    if not fields:
        return None
    return _decode_group_member_admission(fields)


def _decode_group_member_admission(fields: dict[str, object]) -> GroupMemberAdmission:
    reference, identity, target = fields.get("reference"), fields.get("identity"), fields.get("target")
    if not isinstance(reference, str) or not isinstance(identity, str) or not isinstance(target, str):
        raise ValueError("invalid group member admission")
    return GroupMemberAdmission(reference, identity, target)


@dataclass(frozen=True)
class GroupAdmissionFence:
    reference: str
    identity: str
    operation: str
    generation: str
    revision: str
    claim_generation: int
    authority_generation: int = 0


def save_group_member_admission(batch_id: str, reference: str, identity: str, target: str, *,
                                claim_locked: bool = False) -> bool:
    """Save the recovery account while the batch owns the request."""
    with nullcontext() if claim_locked else claim_lock(shared=True):
        saved = read_latest_request(identity)
        if not isinstance(saved, LatestMoveRequest) or saved.request_id != batch_id:
            return False
        return _save_group_member_admission(batch_id, GroupMemberAdmission(reference, identity, target))


def _save_group_member_admission(batch_id: str, admission: GroupMemberAdmission) -> bool:
    path = _group_admissions(batch_id) / native_row_key(admission.reference)
    existing = _read_group_admission(path)
    if existing is not None:
        return existing == admission
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps({"reference": admission.reference, "identity": admission.identity,
                                      "target": admission.target}), new_file_mode=0o600)
    return True


def admit_group_member(fence: GroupAdmissionFence, target: str, *, workers_pool: bool = False
                       ) -> MemberMoveClaim | NoAdmittedMemberMove:
    if fence.authority_generation or not workers_pool or not development_move_member(fence.reference):
        return _admit_group_member(fence, target)
    if not fence.revision:
        return _admit_group_member(fence, target, recovering_only=True)
    if role_map.is_role_map_host():
        with _member_selection_lock() as path:
            selection = AccountSelectionAdmission("workers", True).selection(path)
            if _pin_revision(selection) != fence.revision or selection.label != target:
                return NoAdmittedMemberMove.NONE
            return _admit_group_member(fence, target)
    return _admit_group_member(fence, target)


def _admit_group_member(fence: GroupAdmissionFence, target: str, *, recovering_only: bool = False
                        ) -> MemberMoveClaim | NoAdmittedMemberMove:
    with claim_lock():
        saved = read_latest_request(fence.identity)
        if not isinstance(saved, LatestMoveRequest) or (saved.request_id, saved.generation) != (fence.operation, fence.generation):
            return NoAdmittedMemberMove.NONE
        member = staff.StaffId(fence.reference)
        claims = read_member_move_claims(member)
        if claims.generation != fence.claim_generation:
            return NoAdmittedMemberMove.NONE
        receipt = GroupMemberAdmission(fence.reference, fence.identity, target)
        path = _group_admissions(fence.operation) / native_row_key(fence.reference)
        existing = _read_group_admission(path)
        if existing is not None and existing != receipt:
            return NoAdmittedMemberMove.NONE
        request = MemberMoveRequest(fence.operation, fence.revision, target, NativeGroupMove(fence.reference, fence.identity))
        previous = claims.admitted
        if isinstance(previous, MemberMoveClaim) and previous.request.driver is ProfileFamilyMove.SWITCH:
            return NoAdmittedMemberMove.NONE
        if isinstance(previous, MemberMoveClaim) and previous.request.operation == fence.operation:
            if previous.request.driver != request.driver or previous.request.account != target:
                return NoAdmittedMemberMove.NONE
            if not fence.revision:
                request = previous.request
        elif recovering_only:
            return NoAdmittedMemberMove.NONE
        # A hand move leaves the pending group request for Retry.
        hand_move = not saved.explicit_group_scope and not saved.target.startswith("group:")
        if not hand_move and (not isinstance(previous, MemberMoveClaim) or previous.request.operation != fence.operation):
            claims = replace(claims, pending=request, admitted=NoAdmittedMemberMove.NONE)
        claim = _admit_member_move(member, claims, request, request.revision, saved.source_account, hand_move=hand_move)
        if isinstance(claim, MemberMoveClaim) and fence.authority_generation:
            claim = replace(claim, authority_generation=fence.authority_generation)
            admitted = read_member_move_claims(member)
            _write_member_move_claims(member, replace(admitted, admitted=claim))
        if isinstance(claim, MemberMoveClaim) and existing is None:
            _ = _save_group_member_admission(fence.operation, receipt)
        return claim


def native_group_claim(member: staff.StaffId, identity: str) -> MemberMoveClaim | NoAdmittedMemberMove:
    claim = read_member_move_claims(member).admitted
    if isinstance(claim, MemberMoveClaim) and claim.request.driver == NativeGroupMove(member, identity):
        return claim
    return NoAdmittedMemberMove.NONE


def member_move_claim(member: staff.StaffId, identity: str) -> MemberMoveClaim | NoAdmittedMemberMove:
    claim = read_member_move_claims(member).admitted
    if (isinstance(claim, MemberMoveClaim) and move_claim_matches_member(claim.request, member, identity)
            and member_move_claim_is_fresh(member)):
        return claim
    return NoAdmittedMemberMove.NONE


def member_move_claim_is_fresh(member: staff.StaffId) -> bool:
    with suppress(FileNotFoundError, conf.Unusable):
        return _read_admitted_claim_lease(_member_move_claim_path(member)).is_fresh()
    return False


@dataclass(frozen=True)
class AdmittedMoveClaimLease:
    expires_at: float

    def is_fresh(self) -> bool:
        return time.time() <= self.expires_at


def _read_admitted_claim_lease(path: Path) -> AdmittedMoveClaimLease:
    seconds = conf.read("accounts").number("move.admitted_claim_lease_seconds")
    return AdmittedMoveClaimLease(path.stat().st_mtime + seconds)


def native_group_claim_lease(identity: str) -> AdmittedMoveClaimLease | NoAdmittedMemberMove:
    """Find an admitted native claim after its staff row is gone."""
    with claim_lock():
        for path in member_move_claim_folder().glob("native-*"):
            try:
                claim = _read_member_move_claims(path).admitted
                if (isinstance(claim, MemberMoveClaim) and isinstance(claim.request.driver, NativeGroupMove)
                        and claim.request.driver.identity == identity):
                    lease = _read_admitted_claim_lease(path)
                    if lease.is_fresh():
                        return lease
            except (OSError, ValueError):
                continue
    return NoAdmittedMemberMove.NONE


def reserve_group_resume(member: staff.StaffId, claim: MemberMoveClaim) -> MemberMoveClaim:
    """Fence the start against a hand move that took the group claim."""
    with ExitStack() as locks:
        with time_step(MoveStep.RESUME_CLAIM_LOCK_WAIT):
            locks.enter_context(claim_lock())
        with time_step(MoveStep.RESUME_RESERVE):
            claims = read_member_move_claims(member)
            if claims.admitted != claim:
                raise GroupAdmissionClosed("The group move no longer owns this request.")
            updated = replace(claim, native_start=NativeMoveStart.RESERVED)
            _write_member_move_claims(member, replace(claims, admitted=updated))
            return updated


def supersede_group_member_move(member: staff.StaffId, identity: str) -> MemberMoveRequest | NoPendingMemberMove:
    """Keep the group request for Retry and release its admitted claim."""
    with claim_lock():
        try:
            claims = replacement_member_move_claims(member)
            claim = claims.admitted
            if (isinstance(claim, MemberMoveClaim) and claim.request.driver is not ProfileFamilyMove.SWITCH
                    and move_claim_matches_member(claim.request, member, identity)):
                request = claim.request
                receipt = GroupMemberAdmission(member, identity, request.account)
                with suppress(OSError, ValueError, RecursionError):
                    _ = _save_group_member_admission(request.operation, receipt)
                pending = claims.pending
                retained = claims.retained_identity
                delivered = (isinstance(claim.continuation, WorkerContinuationIntent)
                             and claim.continuation.delivery is ContinuationDelivery.CONFIRMED)
                if isinstance(pending, NoPendingMemberMove) and not delivered and not claim.hand_move:
                    pending, retained = request, identity
                _write_member_move_claims(member, MemberMoveClaims(claims.generation, pending, retained_identity=retained))
            else:
                request = claims.pending
                if (not isinstance(request, MemberMoveRequest)
                        or (claims.retained_identity != identity and not _retained_move_matches(request, member, identity))):
                    return NoPendingMemberMove.NONE
            _end_hand_move(identity, request.operation)
            _remove_latest_request(identity, request.operation)
            return request
        except (OSError, ValueError, RecursionError):
            return NoPendingMemberMove.NONE


def move_claim_matches_member(request: MemberMoveRequest, member: staff.StaffId, identity: str) -> bool:
    return not isinstance(request.driver, NativeGroupMove) or request.driver == NativeGroupMove(member, identity)


def _retained_move_matches(request: MemberMoveRequest, member: staff.StaffId, identity: str) -> bool:
    if isinstance(request.driver, NativeGroupMove):
        return request.driver == NativeGroupMove(member, identity)
    if request.driver is ProfileFamilyMove.SWITCH:
        return False
    path = _group_admissions(request.operation) / native_row_key(member)
    return _read_group_admission(path) == GroupMemberAdmission(member, identity, request.account)


def group_admission_target(batch_id: str, identity: str, *, member: staff.StaffId | None = None) -> str | None:
    if not re.fullmatch(r"[a-f0-9]{32}", batch_id):
        return None
    admission = _read_group_admission(_group_admissions(batch_id) / native_row_key(identity))
    if admission is not None:
        return admission.target
    for admission in _saved_group_admissions(batch_id).values():
        if admission.identity == identity:
            return admission.target
    if member is None:
        return None
    try:
        claim = native_group_claim(member, identity)
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(claim, MemberMoveClaim) and claim.request.operation == batch_id:
        return claim.request.account
    return None


def _saved_group_admissions(batch_id: str) -> dict[str, GroupMemberAdmission]:
    return {admission.reference: admission for path in _group_admissions(batch_id).glob("native-*")
            if (admission := _read_group_admission(path)) is not None}


def group_member_admissions(batch_id: str, *,
                            members: Collection[staff.StaffId] = ()) -> dict[str, GroupMemberAdmission]:
    admissions = _saved_group_admissions(batch_id)
    _add_claim_admissions(batch_id, members, admissions)
    return admissions


def _add_claim_admissions(batch_id: str, members: Collection[staff.StaffId],
                          admissions: dict[str, GroupMemberAdmission]) -> None:
    for member in members:
        if member not in admissions and (admission := _group_claim_admission(batch_id, member)) is not None:
            admissions[member] = admission


def _group_claim_admission(batch_id: str, member: staff.StaffId) -> GroupMemberAdmission | None:
    try:
        claim = read_member_move_claims(member).admitted
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(claim, MemberMoveClaim) and claim.request.operation == batch_id:
        driver = claim.request.driver
        if isinstance(driver, NativeGroupMove) and driver.reference == member:
            return GroupMemberAdmission(member, driver.identity, claim.request.account)
    return None


def remove_group_batch_requests(batch_id: str, *, retained: Collection[str] = ()) -> None:
    for item in pending_move_requests():
        if item.request.request_id == batch_id and item.member.reference not in retained:
            remove_latest_request(item.member.reference, batch_id)


def progress_revision() -> tuple[tuple[str, int, int], ...]:
    """Name, change time and size of each move progress record; a write changes the result."""
    revision: list[tuple[str, int, int]] = []
    for path in _progress_folder().glob("*.json"):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        revision.append((path.name, info.st_mtime_ns, info.st_size))
    return tuple(sorted(revision))


def move_destination(target: object) -> MoveDestination:
    return target if isinstance(target, str) and _numbered_target(target) else MoveDestinationUnselected()


def move_display_reason(cause: MoveCause, why: str) -> str:
    """Use only the safe parts of a recorded cause in the console."""
    if cause == "by hand":
        return ""
    quota = re.fullmatch(r"(?:claude|codex)[1-9][0-9]* at ([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)%(?: Fable)?", why)
    if quota and 0 <= float(quota[1]) <= 100:
        return quota[0]
    weekly = re.fullmatch(r"(?:claude|codex)[1-9][0-9]* reached its weekly limit", why)
    if weekly:
        return weekly[0]
    if cause == "refusal":
        refusal = re.match(r"^((?:claude|codex)[1-9][0-9]*) refused: (weekly_fable|five_hour|weekly|unknown|five-hour|Fable weekly) limit\b", why)
        if refusal:
            window = {"weekly_fable": "Fable weekly", "five_hour": "five-hour"}.get(refusal[2], refusal[2])
            return f"{refusal[1]} refused: {window} limit"
        return "Claude reaches its weekly limit"
    return "credits off" if cause == "credits off" else "scheduled quota limit"


def move_failure_reason(reason: str) -> str:
    """Keep one line and remove email addresses from the diagnostic."""
    return re.sub(r"[\w.!#$%&'*+/=?^_`{|}~-]+@[\w-]+(?:\.[\w-]+)*", "[account identity]", " ".join(reason.splitlines()))


def _progress_reason(reason: object, origin: HandMoveSession | MoveInitiator) -> str:
    if origin is not MoveInitiator.AUTOMATIC:
        return ""
    detail = reason if isinstance(reason, str) else ""
    if detail == "credits off":
        return detail
    cause = "refusal" if detail in ("refusal", "quota refusal", "Claude reaches its weekly limit") or " refused: " in detail else "auto"
    return move_display_reason(cause, detail)


def _progress_time(value: object) -> datetime:
    if isinstance(value, str):
        at = datetime.fromisoformat(value)
        if at.tzinfo is not None:
            return at
    raise ValueError("move progress time needs a zone")


def _decode_step_times(value: object) -> dict[MoveStep, float]:
    if not isinstance(value, dict):
        return {}
    fields = cast(dict[object, object], value)
    return {step: float(seconds) for step in MoveStep
            if isinstance(seconds := fields.get(step.value), (int, float)) and not isinstance(seconds, bool)
            and 0 <= seconds < timedelta.max.total_seconds()}


def _encode_step_times(times: Mapping[MoveStep, float]) -> dict[str, float]:
    return {step.value: seconds for step, seconds in times.items()}


def _read_failure_kind(fields: dict[str, object], reason: str) -> MoveFailureKind:
    if "failure_kind" in fields:
        try:
            kind = MoveFailureKind(fields["failure_kind"])
        except ValueError:
            return MoveFailureKind.OTHER
        # Rows from before ROW_HELD saved a held row as OTHER; only the held-row path writes this reason.
        return MoveFailureKind.ROW_HELD if kind is MoveFailureKind.OTHER and reason == ROW_HELD_REASON else kind
    if reason == "Another move is in progress.":
        return MoveFailureKind.MOVE_IN_PROGRESS
    if reason == "No saved session was found.":
        return MoveFailureKind.NO_SAVED_SESSION
    if reason == ROW_HELD_REASON:
        return MoveFailureKind.ROW_HELD
    return MoveFailureKind.OTHER


def _is_native_session_id(value: str) -> bool:
    try:
        _ = staff.native_id(value)
    except staff.StaffRefused:
        return False
    return True


def _progress_member(value: object, target: MoveDestination) -> MoveMemberProgress:
    if not isinstance(value, dict):
        raise ValueError("invalid member progress")
    fields = cast(dict[str, object], value)
    reference, name = fields.get("reference"), fields.get("name")
    if not isinstance(reference, str) or not reference or not isinstance(name, str) or not name:
        raise ValueError("invalid move member")
    member = MoveMember(reference, "unnamed session" if name == reference and _is_native_session_id(name) else name)
    kind = MoveMemberKind(fields.get("kind", MoveMemberKind.NATIVE.value))
    source_account = fields.get("source_account")
    if source_account is not None and not isinstance(source_account, str):
        raise ValueError("invalid source account")
    waited_for = fields.get("waited_for", "")
    if not isinstance(waited_for, str):
        raise ValueError("invalid move holder")
    state = fields.get("state")
    destination = move_destination(fields["target"]) if "target" in fields else target
    step_times = _decode_step_times(fields.get("step_times"))
    if state == "queued":
        return MoveMemberProgress(member, MoveQueued(), kind, source_account, step_times=step_times)
    if state == "waiting" and isinstance(holder := fields.get("holder"), str) and holder:
        return MoveMemberProgress(member, MemberWaiting(_progress_time(fields.get("started")), holder, destination),
                                  kind, source_account, step_times=step_times, waited_for=waited_for)
    message = next((item for item in MoveResumeMessage if item.value == fields.get("resume_message")), None)
    command = fields.get("resume_command", "")
    if not isinstance(command, str):
        raise ValueError("invalid resume command")
    if state == "moving":
        return MoveMemberProgress(member, MemberMoving(_progress_time(fields.get("started")), destination,
                                                       fields.get("stopped") is True), kind, source_account,
                                  step_times=step_times, waited_for=waited_for,
                                  resume_message=message, resume_command=command)
    elapsed = fields.get("elapsed")
    if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool) or not 0 <= elapsed < timedelta.max.total_seconds():
        raise ValueError("invalid move duration")
    ended, duration = _progress_time(fields.get("ended")), timedelta(seconds=elapsed)
    late = None
    if "late_resume" in fields:
        saved = _json_object(fields["late_resume"])
        identity, move_id, text = saved.get("identity"), saved.get("move_id"), saved.get("message")
        if not isinstance(identity, str) or not isinstance(move_id, str) or not isinstance(text, str):
            raise ValueError("invalid late resume")
        late = LateResume(identity, move_id, text)
    kept_stopped = fields.get("kept_stopped") is True
    saved = fields.get("stopped_state")
    stopped_state = saved if kept_stopped and isinstance(saved, str) and saved in ("paused", "exited", "no task") else ""
    result: MemberMoved | MemberAlreadyOnTarget | MemberMoveFailed
    if state == "moved" and isinstance(holder := fields.get("recovered_holder", ""), str):
        result = MemberMoved(ended, duration, "task" if holder == "operation" else holder,
                             destination, later=fields.get("later") is True, kept_stopped=kept_stopped,
                             stopped_state=stopped_state)
    elif state == "already on target" and isinstance(destination, str):
        result = MemberAlreadyOnTarget(ended, duration, destination, kept_stopped, stopped_state)
    elif state == "failed" and isinstance(reason := fields.get("reason"), str):
        failure = move_failure_reason(reason)
        if isinstance(account := fields.get("retained_account"), str) and account:
            result = MemberRetainedOnAccount(ended, duration, failure, destination, account=account,
                                             failure_kind=_read_failure_kind(fields, reason),
                                             account_unsaved=fields.get("account_unsaved") is True)
        else:
            result = MemberMoveFailed(ended, duration, failure, destination, stopped=fields.get("stopped") is True,
                                      failure_kind=_read_failure_kind(fields, reason), turn_pending=fields.get("turn_pending") is True,
                                      account_unsaved=fields.get("account_unsaved") is True,
                                      pane_stopped=fields.get("pane_stopped") is True)
    else:
        raise ValueError("invalid move member state")
    return MoveMemberProgress(member, result, kind, source_account, step_times=step_times,
                              resume_message=message, resume_command=command, waited_for=waited_for, late_resume=late)


def _encode_member(row: MoveMemberProgress) -> dict[str, object]:
    fields: dict[str, object] = {"reference": row.member.reference, "name": row.member.name, "kind": row.kind.value}
    if row.source_account is not None:
        fields["source_account"] = row.source_account
    if row.step_times:
        fields["step_times"] = _encode_step_times(row.step_times)
    if row.resume_message is not None:
        fields["resume_message"] = row.resume_message.value
    if row.waited_for:
        fields["waited_for"] = row.waited_for
    if late := row.late_resume:
        fields["late_resume"] = {"identity": late.identity, "move_id": late.move_id, "message": late.message}
    if row.resume_command:
        fields["resume_command"] = row.resume_command
    state = row.state
    if isinstance(state, MoveQueued):
        return fields | {"state": "queued"}
    fields["target"] = state.target if isinstance(state.target, str) else None
    if isinstance(state, MemberWaiting):
        return fields | {"state": "waiting", "started": state.started.isoformat(), "holder": state.holder}
    if isinstance(state, MemberMoving):
        return fields | {"state": "moving", "started": state.started.isoformat()} | (
            {"stopped": True} if state.stopped else {})
    fields |= {"ended": state.ended.isoformat(), "elapsed": state.elapsed.total_seconds()}
    if isinstance(state, (MemberMoved, MemberAlreadyOnTarget)) and state.kept_stopped:
        fields["kept_stopped"] = True
        if state.stopped_state:
            fields["stopped_state"] = state.stopped_state
    if isinstance(state, MemberMoved):
        return fields | {"state": "moved", "recovered_holder": state.recovered_holder} | (
            {"later": True} if state.later else {})
    if isinstance(state, MemberAlreadyOnTarget):
        return fields | {"state": "already on target"}
    if isinstance(state, MemberRetainedOnAccount):
        fields["retained_account"] = state.account
    if state.pane_stopped:
        fields["pane_stopped"] = True
    if state.account_unsaved:
        fields["account_unsaved"] = True
    if state.turn_pending:
        fields["turn_pending"] = True
    return fields | {"state": "failed", "reason": move_failure_reason(state.reason),
                     "stopped": state.stopped, "failure_kind": state.failure_kind.value}


def _numbered_target(target: str) -> bool:
    return re.fullmatch(r"(?:claude|codex)[1-9][0-9]*", target) is not None


def read_tracked_move(batch_id: str) -> TrackedMove:
    fields = _json_object(cast(object, json.loads(_progress_path(batch_id).read_text(encoding="utf-8"))))
    return _decode_tracked_move(batch_id, fields)


def _decode_tracked_move(batch_id: str, fields: dict[str, object]) -> TrackedMove:
    group, target = fields.get("group"), move_destination(fields.get("target"))
    pid, start = fields.get("pid"), fields.get("start")
    members, initiator, session = fields.get("members"), fields.get("initiator"), fields.get("session")
    if (not isinstance(group, str) or not group or not isinstance(pid, int) or isinstance(pid, bool)
            or pid <= 0 or not isinstance(start, str) or not isinstance(members, list) or not members):
        raise ValueError("invalid move progress fields")
    if initiator == "session" and isinstance(session, str) and session:
        origin: HandMoveSession | MoveInitiator = HandMoveSession("unnamed" if _is_native_session_id(session) else session)
    elif initiator in tuple(source.value for source in MoveInitiator):
        origin = MoveInitiator(initiator)
    else:
        raise ValueError("invalid move initiator")
    reason = _progress_reason(fields.get("reason", fields.get("cause")), origin)
    rows = tuple(_progress_member(row, target) for row in cast(list[object], members))
    if len({row.member.reference for row in rows}) != len(rows):
        raise ValueError("duplicate move member")
    raw_cause = fields.get("cause")
    cause: MoveCause = (raw_cause if raw_cause in ("by hand", "auto", "refusal", "credits off")
                       else "auto" if origin is MoveInitiator.AUTOMATIC else "by hand")
    selection_id = fields.get("selection_id", "")
    if not isinstance(selection_id, str):
        raise ValueError("invalid move selection id")
    stopped: StoppedGroupMove | None = None
    raw_stop = fields.get("stopped")
    if raw_stop is not None:
        stop = _json_object(raw_stop)
        source, restored = stop.get("source"), stop.get("restored")
        if not isinstance(source, str) or not isinstance(restored, bool):
            raise ValueError("invalid stopped group move")
        restored_account = stop.get("restored_account")
        if restored_account is not None and not isinstance(restored_account, str):
            raise ValueError("invalid restored group account")
        stopped = StoppedGroupMove(source, _progress_time(stop.get("ended")), restored, restored_account)
    previous = fields.get("previous_selection")
    machine = fields.get("machine", "")
    retry_of = fields.get("retry_of", "")
    if not isinstance(retry_of, str) or (retry_of and not re.fullmatch(r"[a-f0-9]{32}", retry_of)):
        raise ValueError("invalid original move")
    # A record from before this field has no scope.
    scope = MoveScope(fields.get("scope", MoveScope.GROUP.value))
    staged_revision = fields.get("staged_revision", "")
    if not isinstance(machine, str) or not isinstance(staged_revision, str):
        raise ValueError("invalid move machine or staged revision")
    claude_group = claude_move_group(group)
    progress = MoveProgress(batch_id, group, target, reason, origin, _progress_time(fields.get("started")),
                            rows, cause, selection_id=selection_id, stopped=stopped, retry_of=retry_of, scope=scope,
                            stop_allowed=bool(selection_id) and fields.get("stop_allowed") is True,
                            previous_selection=decode_previous_group_selection(claude_group, previous)
                            if previous is not None and claude_group is not None else None, machine=machine,
                            staged_revision=staged_revision, step_times=_decode_step_times(fields.get("step_times")))
    updated = _progress_time(fields.get("updated"))
    ended = fields.get("ended")
    expires = fields.get("expires")
    return TrackedMove(progress, ClaimOwner(pid, start), updated,
                       _progress_time(ended) if ended is not None else MoveNotEnded(),
                       _progress_time(expires) if expires is not None else None)


def encode_move_progress(record: TrackedMove) -> str:
    progress, owner = record.progress, record.owner
    origin = progress.initiator
    fields: dict[str, object] = {"group": progress.group, "target": progress.target if isinstance(progress.target, str) else None,
              "reason": _progress_reason(progress.reason, origin), "cause": progress.cause,
              "initiator": "session" if isinstance(origin, HandMoveSession) else origin.value,
              "session": origin.name if isinstance(origin, HandMoveSession) else "",
              "started": progress.started.isoformat(), "updated": record.updated.isoformat(),
              "ended": record.ended.isoformat() if isinstance(record.ended, datetime) else None,
              "pid": owner.pid, "start": owner.start, "members": [_encode_member(row) for row in progress.members]}
    if progress.retry_of:
        fields["retry_of"] = progress.retry_of
    if progress.scope is not MoveScope.GROUP:
        fields["scope"] = progress.scope.value
    if progress.selection_id:
        fields["selection_id"] = progress.selection_id
    if progress.stop_allowed:
        fields["stop_allowed"] = True
    if progress.previous_selection is not None:
        fields["previous_selection"] = encode_previous_group_selection(progress.previous_selection)
    if progress.machine:
        fields["machine"] = progress.machine
    if progress.staged_revision:
        fields["staged_revision"] = progress.staged_revision
    if progress.step_times:
        fields["step_times"] = _encode_step_times(progress.step_times)
    if record.remote_expires is not None:
        fields["expires"] = record.remote_expires.isoformat()
    if progress.stopped is not None:
        stopped = progress.stopped
        fields["stopped"] = {"status": USER_STOP_REASON, "source": stopped.source, "restored": stopped.restored,
                             "restored_account": stopped.restored_account, "ended": stopped.ended.isoformat(),
                             "moved": progress.moved_count,
                             "not_moved": progress.not_moved_count}
    return json.dumps(fields)


def record_resume_delivery(session: str, prompt: str) -> None:
    """Record receipt of the saved resume text in the destination session."""
    directory = _progress_folder()
    plain = re.sub(r"\nSender native id: [^\n]*\nShown sender: shutdown\nSent: [^\n]*", "", prompt)
    address = f"session:{session}"
    for path in directory.glob("*.json"):
        try:
            if address.encode() not in path.read_bytes():
                continue
            with file_lock.exclusive(directory / ".lock"):
                record = read_tracked_move(path.stem)
                progress = record.progress
                for row in progress.members:
                    if not row.resume_command or not isinstance(row.state, (MemberMoving, MemberMoved, MemberMoveFailed)):
                        continue
                    args = shlex.split(row.resume_command)
                    text = args[args.index("--text") + 1]
                    if args[args.index("--to") + 1] != address or not text or text not in plain:
                        continue
                    delivered = replace(row, resume_message=MoveResumeMessage.DELIVERED, resume_command="")
                    members = tuple(delivered if member is row else member for member in progress.members)
                    _write_move_progress(replace(record, progress=replace(progress, members=members)), path)
                    return
        except (FileNotFoundError, ValueError, IndexError):
            continue


def _write_move_progress(record: TrackedMove, path: Path) -> None:
    write_text_atomic(path, encode_move_progress(record), new_file_mode=0o600)


def write_move_progress(record: TrackedMove) -> None:
    path = _progress_path(record.progress.batch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as locks:
        with time_step(MoveStep.PROGRESS_FILE_LOCK_WAIT):
            _ = locks.enter_context(file_lock.exclusive(path.parent / ".lock"))
        # The receiver can confirm delivery while the batch still writes other members.
        # A later move can also settle a failed row in that time.
        progress = record.progress
        confirms = any(row.resume_command for row in progress.members)
        if (confirms or any(isinstance(row.state, MemberMoveFailed) for row in progress.members)) and path.exists():
            saved: dict[str, MoveMemberProgress] = {}
            try:
                saved = {row.member.reference: row for row in read_tracked_move(progress.batch_id).progress.members}
            except (OSError, ValueError, RecursionError):
                # Only a resume command needs the saved row. A damaged record must not stop the other writes.
                if confirms:
                    raise
            members: list[MoveMemberProgress] = []
            for row in progress.members:
                kept = saved.get(row.member.reference)
                if (kept is not None and isinstance(kept.state, MemberMoveFailed) and kept.state.pane_stopped
                        and isinstance(row.state, MemberMoveFailed)
                        and kept.state == row.state.without_running_account(pane_stopped=True)):
                    row = replace(row, state=kept.state)
                if kept is not None and _later_move_settled(kept, row):
                    row = kept
                elif confirms and kept is not None and kept.resume_message is MoveResumeMessage.DELIVERED:
                    row = replace(row, resume_message=MoveResumeMessage.DELIVERED, resume_command="")
                members.append(row)
            record = replace(record, progress=replace(progress, members=tuple(members)))
        _write_move_progress(record, path)


def _later_move_settled(saved: MoveMemberProgress, row: MoveMemberProgress) -> bool:
    """The saved row is this same failure, and a later move settled it."""
    return (isinstance(row.state, MemberMoveFailed) and isinstance(saved.state, MemberMoved)
            and saved.state.later and saved.state.ended == row.state.ended)


def finish_move_progress(record: TrackedMove) -> None:
    """Save the end mark. An ended batch stays until nate clears it on the Accounts page."""
    write_move_progress(replace(record, ended=record.updated))


def remove_move_progress(batch_id: str) -> None:
    """Remove the record of a move that found nothing to move."""
    path = _progress_path(batch_id)
    with file_lock.exclusive(path.parent / ".lock"):
        path.unlink(missing_ok=True)


def finish_stopped_group_batch(record: TrackedMove, stop: GroupStopRequest) -> None:
    write_move_progress(stopped_group_batch_result(record, stop))


def group_move_members(progress: MoveProgress) -> tuple[staff.StaffId, ...]:
    """Return the staff IDs from the saved move."""
    return tuple(staff.StaffId(row.member.reference) for row in progress.members
                 if row.kind is MoveMemberKind.STAFF)


def stopped_group_batch_result(record: TrackedMove, stop: GroupStopRequest) -> TrackedMove:
    """End the batch and preserve recovery for any member that still needs a start."""
    progress = record.progress
    ended = max(record.updated, stop.requested)
    members: list[MoveMemberProgress] = []
    admissions = group_member_admissions(progress.batch_id, members=group_move_members(progress))
    recovery: dict[str, str] = {}
    for row in progress.members:
        state = row.state
        admission = admissions.get(row.member.reference)
        admitted = admission is not None
        if isinstance(state, (MoveQueued, MemberWaiting, MemberMoving)):
            started = state.started if isinstance(state, (MemberWaiting, MemberMoving)) else progress.started
            state = MemberMoveFailed(ended, max(timedelta(), ended - started), USER_STOP_REASON, progress.target,
                                     stopped=(isinstance(state, MemberMoving) and state.stopped or admitted),
                                     failure_kind=MoveFailureKind.USER_STOP)
            row = replace(row, state=state)
        if (isinstance(state, MemberMoveFailed) and not isinstance(state, MemberRetainedOnAccount)
                and (state.stopped or admitted)):
            row = replace(row, state=replace(state, stopped=True))
            if admission is not None:
                recovery[admission.identity] = admission.target
            elif isinstance(progress.target, str):
                _add_legacy_recovery(row, progress.target, recovery)
        members.append(row)
    retained = _preserve_group_recovery(progress.batch_id, recovery, preserve_operation=progress.group == "producers")
    remove_group_batch_requests(progress.batch_id, retained=retained)
    previous = progress.previous_selection
    stopped = StoppedGroupMove(stop.source or (previous.source if previous is not None else ""), ended, bool(stop.revision),
                               stop.restored_account)
    return replace(record, updated=ended, ended=ended,
                   progress=replace(progress, members=tuple(members), stopped=stopped))


def _add_legacy_recovery(row: MoveMemberProgress, target: str, recovery: dict[str, str]) -> None:
    if row.kind is MoveMemberKind.NATIVE:
        recovery[row.member.reference] = target
    elif row.kind is MoveMemberKind.STAFF:
        staff_row = staff.initial_snapshot().by_id(staff.StaffId(row.member.reference))
        if staff_row is not None:
            recovery[staff_row.current_session] = target


def _preserve_group_recovery(batch_id: str, recovery: dict[str, str], *, preserve_operation: bool,
                             producers: Collection[str] = ()) -> set[str]:
    retained: set[str] = set()
    if not recovery:
        return retained
    try:
        membership = staff.local_snapshot()
    except staff.StaffUnreadable:
        membership = staff.StaffSnapshot(())
    with claim_lock():
        for identity, target in recovery.items():
            saved = _read_move_request(latest_request_path(identity))
            if isinstance(saved, PendingMoveRequest) and saved.request.request_id == batch_id:
                account = saved.request.target if saved.request.explicit_group_scope else target
                producer = identity in producers
                owner = membership.by_current_session(identity)
                claim = native_group_claim(owner.id, identity) if owner else NoAdmittedMemberMove.NONE
                keep_id = (producer or (preserve_operation and owner is not None)
                           or (isinstance(claim, MemberMoveClaim) and claim.request.operation == batch_id))
                request = replace(saved.request, request_id=batch_id if keep_id else uuid4().hex, target=account,
                                  explicit_group_scope=True, owner=None)
                write_latest_request(identity, request, name=saved.member.name)
                if keep_id:
                    retained.add(identity)
    return retained


class ActiveMoveNotCleared(ValueError):
    """A running move cannot be cleared."""


def clear_moves(batch_id: str | None) -> int:
    """Remove one ended move, or all ended moves when batch_id is None; give the count removed."""
    directory = _progress_folder()
    paths = [_progress_path(batch_id)] if batch_id is not None else sorted(directory.glob("*.json"))
    if not directory.is_dir():
        return 0
    removed = 0
    with ExitStack() as lock:
        _ = lock.enter_context(file_lock.exclusive(directory / ".lock"))
        retry_parents: set[str] = set()
        for candidate in directory.glob("*.json"):
            try:
                child = read_tracked_move(candidate.stem)
            except (OSError, ValueError):
                continue
            parent = child.progress.retry_of
            if parent and visible_move_progress(child).active:
                retry_parents.add(parent)
            if batch_id is not None and parent == batch_id:
                paths.append(candidate)
        for path in paths:
            try:
                record = read_tracked_move(path.stem)
                progress = visible_move_progress(record)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                if batch_id is not None:
                    raise
                continue
            group = claude_move_group(progress.group)
            if path.stem in retry_parents:
                if batch_id is not None:
                    raise ActiveMoveNotCleared("A retry is running. Clear this move after the retry ends.")
                continue
            if (progress.active or (isinstance(record.ended, MoveNotEnded) and group is not None
                    and group_stop_request(group, progress.batch_id, progress.selection_id) is not None)):
                if batch_id is not None:
                    raise ActiveMoveNotCleared("A running move cannot be cleared.")
                continue
            staff_ids = group_move_members(progress)
            peer_admissions: dict[str, GroupMemberAdmission] = {}
            if staff_ids and not role_map.is_role_map_host():
                lock.close()
                for member in staff_ids:
                    try:
                        claim = read_authority_group_claim(member, path.stem)
                    except (OSError, subprocess.SubprocessError):
                        continue
                    if claim is not None:
                        peer_admissions[member] = claim.admission
                _ = lock.enter_context(file_lock.exclusive(directory / ".lock"))
                try:
                    current = read_tracked_move(path.stem)
                except FileNotFoundError:
                    continue
                if current != record:
                    if batch_id is not None:
                        raise ValueError("the move changed before Clear")
                    continue
            retain_selection_history(progress)
            admissions = _saved_group_admissions(path.stem)
            has_receipts = bool(admissions)
            _add_claim_admissions(path.stem, staff_ids, admissions)
            for member, admission in peer_admissions.items():
                _ = admissions.setdefault(member, admission)
            producers: set[str] = set()
            if staff_ids and admissions:
                # A producer move can use the sessions group in the saved progress.
                try:
                    membership = staff.local_snapshot()
                except staff.StaffUnreadable:
                    membership = staff.StaffSnapshot(())
                producers = {admission.identity for member, admission in admissions.items()
                                  if (owner := membership.by_id(staff.StaffId(member))) is not None
                                  and base_kind(owner.kind) == "producer"}
            _ = _preserve_group_recovery(path.stem, {admission.identity: admission.target for admission in admissions.values()},
                                         preserve_operation=progress.group == "producers", producers=producers)
            if has_receipts:
                admission_directory = _group_admissions(path.stem)
                for receipt in admission_directory.glob("native-*"):
                    receipt.unlink(missing_ok=True)
                admission_directory.rmdir()
            path.unlink(missing_ok=True)
            if not progress.retry_of:
                removed += 1
    return removed


def refusal_failure_kind(reason: str) -> MoveFailureKind:
    """Give the failure kind of a refused move from its reason."""
    return MoveFailureKind.MOVE_IN_PROGRESS if reason == GROUP_MOVE_BUSY_REASON else MoveFailureKind.OTHER


def record_console_group_refusal(group: role_map.ClaudeGroup, target: str, reason: str) -> None:
    """Record a refused request with no members to retry."""
    now = datetime.now(timezone.utc)
    destination = move_destination(target)
    member = MoveMemberProgress(MoveMember(group, group),
                                MemberMoveFailed(now, timedelta(), reason, destination,
                                                 failure_kind=refusal_failure_kind(reason)),
                                MoveMemberKind.REQUEST)
    progress = MoveProgress(uuid4().hex, group, destination, "", MoveInitiator.CONSOLE, now, (member,))
    finish_move_progress(TrackedMove(progress, own_claim_owner(), now))


def _local_moves_of(owner: ClaimOwner) -> Generator[TrackedMove]:
    for path in _progress_folder().glob("*.json"):
        try:
            record = read_tracked_move(path.stem)
        except (FileNotFoundError, ValueError):
            continue
        if (not record.progress.machine and record.remote_expires is None and isinstance(record.ended, MoveNotEnded)
                and record.owner.pid == owner.pid and record.owner.start in ("", owner.start)):
            yield record


def signal_stalled_holder(owner: ClaimOwner, stuck_seconds: float, send: Callable[[], None]) -> bool:
    """Check the last group update under the writer lock before each signal."""
    directory = _progress_folder()
    directory.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(directory / ".lock"):
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=stuck_seconds)
        for record in _local_moves_of(owner):
            if not record.progress.stop_allowed:
                continue
            if record.updated > cutoff:
                return False
            # The owner still has the only copy of the opening message before launch.
            if any(isinstance(row.state, MemberMoving) and row.state.stopped and row.resume_message is None
                   for row in record.progress.members):
                return False
        send()
        return True


def record_ended_moves(owner: ClaimOwner, deliver: Callable[[str, str], MoveResumeMessage]) -> None:
    """Close the old batches once. Send their saved messages outside the writer lock."""
    pending: list[tuple[Path, MoveMemberProgress]] = []
    with file_lock.exclusive(_progress_folder() / ".lock"):
        now = datetime.now(timezone.utc)
        for record in _local_moves_of(owner):
            ended = replace(record, updated=now, ended=now)
            progress = ended_move_progress(ended)
            path = _progress_path(progress.batch_id)
            _write_move_progress(replace(ended, progress=progress), path)
            if not progress.stopped and not progress.stop_requested:
                pending.extend((path, row) for row in progress.members
                               if row.resume_message is MoveResumeMessage.PENDING and row.resume_command)
    for path, row in pending:
        receipt = MoveResumeMessage.UNCONFIRMED
        try:
            args = shlex.split(row.resume_command)
            address = args[args.index("--to") + 1]
            message = args[args.index("--text") + 1]
            identity = address.removeprefix("session:")
            if address != identity and _is_native_session_id(identity) and message:
                receipt = deliver(identity, message)
        except (IndexError, OSError, ValueError) as error:
            print(f"moves: {path.stem}: resume failed ({type(error).__name__})", file=sys.stderr)
        with file_lock.exclusive(path.parent / ".lock"):
            try:
                current = read_tracked_move(path.stem)
            except FileNotFoundError:
                continue
            members = tuple(replace(item, resume_message=receipt,
                                    resume_command=item.resume_command if receipt is MoveResumeMessage.UNCONFIRMED else "")
                            if item.member == row.member and item.resume_message is MoveResumeMessage.PENDING
                            and item.resume_command == row.resume_command else item for item in current.progress.members)
            _write_move_progress(replace(current, progress=replace(current.progress, members=members)), path)


def visible_move_progress(record: TrackedMove) -> MoveProgress:
    progress = record.progress
    pending = any(row.resume_message is MoveResumeMessage.PENDING for row in progress.members)
    if not progress.active and (not pending or isinstance(record.ended, datetime)):
        return progress
    if group_batch_live(record):
        return progress
    return ended_move_progress(record)


def ended_move_progress(record: TrackedMove) -> MoveProgress:
    """Mark each member that the move did not finish as not moved."""
    progress = record.progress
    members: list[MoveMemberProgress] = []
    for row in progress.members:
        if isinstance(row.state, (MoveQueued, MemberWaiting, MemberMoving)):
            began = row.state.started if isinstance(row.state, (MemberWaiting, MemberMoving)) else progress.started
            state = MemberMoveFailed(record.updated, max(timedelta(), record.updated - began), MOVE_ENDED_REASON,
                                     row.state.target if isinstance(row.state, (MemberWaiting, MemberMoving)) else progress.target,
                                     stopped=isinstance(row.state, MemberMoving) and row.state.stopped,
                                     failure_kind=MoveFailureKind.MOVE_ENDED)
            row = replace(row, state=state)
        members.append(row)
    return replace(progress, members=tuple(members), writer_dead=True)


_SETTLED_LATER = frozenset({MoveFailureKind.ROW_HELD, MoveFailureKind.MOVE_ENDED})


def _recoverable_failure(state: MoveMemberState) -> TypeGuard[MemberMoveFailed]:
    """Only another successful move can correct a failure to save the account."""
    return isinstance(state, MemberMoveFailed) and not state.account_unsaved


def _unfinished_row(row: MoveMemberProgress) -> bool:
    """The move did not finish this staff row: a held row, or a move process that ended first.

    No live session read finds a Codex account, so each Codex row that did not move is also unfinished.
    """
    state = row.state
    return (row.kind is MoveMemberKind.STAFF and _recoverable_failure(state)
            and (state.failure_kind in _SETTLED_LATER
                 or not state.stopped and isinstance(state.target, str) and state.target.startswith("codex")))


def _codex_starts(members: Collection[str]) -> dict[str, datetime]:
    """Read when the newest Codex session of each member started, from the pane records.

    After a reboot, an old process identity gives a time later than its own record. It proves no start.
    """
    if not members:
        return {}
    from scripts.herdr import launch_records, pane_launch

    try:
        launches = pane_launch.LaunchPublications.read(pane_launch.record_directory())
    except (OSError, ValueError):
        return {}
    starts: dict[str, datetime] = {}
    for member in members:
        publication = launches.newest((member,))
        if publication is None or launch_records.launched_kind(publication.entry) != "codex":
            continue
        with suppress(ValueError):
            started = staff.session_started_at(publication.entry.get("proc_start", ""))
            if started <= _progress_time(publication.entry["written_at"]):
                starts[member] = started
    return starts


def _move_staff() -> staff.StaffSnapshot:
    """Read the current session and last account of each staff member."""
    try:
        return staff.initial_snapshot()
    except (OSError, ValueError, staff.StaffRefused):
        return staff.StaffSnapshot(())


def worker_hold_state(reference: str) -> str:
    """Read the hold when the move reports that the worker stayed stopped."""
    row = _move_staff().by_id(staff.StaffId(reference))
    if row is None or not staff.is_paused_or_exited(row):
        return ""
    return "paused" if isinstance(row.paused, staff.Paused) else "exited"


def _names_target(row: MoveMemberProgress, accounts: Mapping[str, str]) -> bool:
    """The move did not finish this row, and its staff row names the target account."""
    return (_unfinished_row(row) and isinstance(row.state, MemberMoveFailed)
            and accounts.get(row.member.reference) == row.state.target)


class PaneMoves(Protocol):
    def worker_accounts(self, workers: dict[staff.StaffId, staff.StaffRow], record: staff.StaffSnapshot
                        ) -> dict[staff.StaffId, str | WorkerSessionState]: ...
    def worker_is_stopped(self, row: staff.StaffRow, record: staff.StaffSnapshot) -> bool | None: ...


def _pane_moves() -> PaneMoves:
    return cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))


def _settle_held_rows(progress: MoveProgress, accounts: Mapping[str, str], codex_starts: Mapping[str, datetime],
                      stopped: Callable[[str], str | None]) -> MoveProgress:
    """A member that the move did not finish shows as moved when its staff row names the target.

    A Codex worker can have the target account before the refusal, so it needs a start after the refusal.
    A paused or exited worker counts as running while its session runs.
    """
    if progress.stopped is not None or progress.stop_requested:
        return progress
    members: list[MoveMemberProgress] = []
    for row in progress.members:
        state = row.state
        if (_names_target(row, accounts) and isinstance(state, MemberMoveFailed)
                and (not isinstance(state.target, str) or not state.target.startswith("codex")
                     or (started := codex_starts.get(row.member.reference)) is not None and started > state.ended)
                and (hold := stopped(row.member.reference)) is not None):
            row = replace(row, state=MemberMoved(state.ended, state.elapsed, target=state.target, later=True,
                                                 kept_stopped=bool(hold), stopped_state=hold))
        members.append(row)
    return replace(progress, members=tuple(members))


@dataclass(frozen=True)
class ClaudeMoveTarget:
    """The native session and destination folder that can confirm a failed move."""

    identity: str
    directory: Path


def _recoverable_claude_account(row: MoveMemberProgress) -> str | None:
    state = row.state
    if (row.kind is not MoveMemberKind.REQUEST
            and (_recoverable_failure(state) and not state.turn_pending and not state.pane_stopped
            or isinstance(state, MemberMoved) and row.late_resume is not None)
            and not isinstance(state, MemberRetainedOnAccount)
            and isinstance(state.target, str) and state.target.startswith("claude")):
        return state.target
    return None


def _can_recover(progress: MoveProgress) -> bool:
    if progress.stopped is not None or progress.stop_requested:
        return False
    active = progress.active
    return any(_unfinished_row(row) or (not active and _recoverable_claude_account(row) is not None)
               for row in progress.members)


def _failed_claude_targets(progress: MoveProgress, owners: dict[str, staff.StaffRow]) -> dict[str, ClaudeMoveTarget]:
    class AccountDirectories(Protocol):
        def account_dir(self, label: str) -> Path: ...

    accounts = cast(AccountDirectories, cast(object, import_module("scripts.accounts.accounts")))
    targets: dict[str, ClaudeMoveTarget] = {}
    for row in progress.members:
        target = _recoverable_claude_account(row)
        if target is None:
            continue
        reference = row.member.reference
        identity = reference
        if row.kind is MoveMemberKind.STAFF:
            owner = owners.get(reference)
            if owner is None:
                continue
            identity = str(owner.current_session)
        if row.late_resume and row.late_resume.identity != identity:
            continue
        if _is_native_session_id(identity):
            targets[reference] = ClaudeMoveTarget(identity, accounts.account_dir(target))
    return targets


def _live_claude_targets(wanted: set[ClaudeMoveTarget]) -> set[ClaudeMoveTarget]:
    """Prove each selected session's process generation and account."""
    from scripts.whoami import account

    identities = {target.identity for target in wanted}
    try:
        registry = session_records.read_registry()
    except (OSError, ValueError):
        return set()
    found: set[ClaudeMoveTarget] = set()
    for observation in registry.entries:
        row = observation.record
        identity, pid, started = row["sessionId"], row["pid"], row.get("procStart", "")
        if identity not in identities or not started or not session_records.running_session(row):
            continue
        setting = account.process_config_dir(pid)
        if isinstance(setting, account.ConfiguredClaudeFolder) and session_records.process_start(pid) == started:
            target = ClaudeMoveTarget(identity, setting.path)
            if target in wanted:
                found.add(target)
    return found


def confirmed_session_move(request: MoveCommon) -> ConfirmedMove:
    return ConfirmedMove(kind="confirmed", move_id=request["move_id"], tool=request["tool"],
                         subject=request["subject"], at=datetime.now(timezone.utc).isoformat(),
                         worker=request["subject"].split(": ", 1)[-1])


def _confirm_late_moves(ids: set[str]) -> None:
    """Correct only the failed outcomes for these launch attempts."""
    def confirm(value: object) -> object:
        if not _valid(value):
            return value
        row = cast(JournalEntry, value)
        if row["kind"] == "failed" and row["move_id"] in ids:
            return confirmed_session_move(row)
        return value

    path = store_file()
    with path.open("r+", encoding="utf-8") as source:
        fcntl.flock(source.fileno(), fcntl.LOCK_EX)
        _ = worker_names.update_locked_journal(source, path, confirm)


def _save_recovered_members(original: TrackedMove, recovered: MoveProgress) -> None:
    """Preserve newer writes and leave a cleared record absent."""
    path = _progress_path(original.progress.batch_id)
    try:
        ids = {row.late_resume.move_id for row in recovered.members
               if row.late_resume and isinstance(row.state, MemberMoved)}
        if ids:
            _confirm_late_moves(ids)
        with file_lock.exclusive(path.parent / ".lock"):
            if read_tracked_move(path.stem) == original:
                _write_move_progress(replace(original, progress=recovered), path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        print(f"moves: {path.stem}: could not save live move results ({type(error).__name__})", file=sys.stderr)


def settle_worker_move(reference: str, target: str, result: WorkerKeptStopped) -> bool:
    """Return true if an older row records this successful move."""
    class WorkerState(Protocol):
        def worker_stopped_state(self, result: WorkerKeptStopped) -> str: ...

    if result.saved_account != target:
        return False
    kept_stopped = result.running_account is WorkerSessionState.STOPPED
    if not kept_stopped and result.running_account != target:
        return False
    accounts = cast(WorkerState, cast(object, import_module("scripts.accounts.accounts")))
    stopped_state = accounts.worker_stopped_state(result) if kept_stopped else ""
    changed = False
    moved_at = datetime.now(timezone.utc)
    directory = _progress_folder()
    try:
        with file_lock.exclusive(directory / ".lock"):
            records: dict[str, TrackedMove] = {}
            for path in directory.glob("*.json"):
                with suppress(OSError, ValueError, RecursionError):
                    record = read_tracked_move(path.stem)
                    if any(row.member.reference == reference for row in record.progress.members):
                        records[path.stem] = record
            # The page shows only the newest attempt of a retried move. A change of an older attempt splits them.
            newest: dict[str, TrackedMove] = {}
            for record in sorted(records.values(), key=lambda item: (bool(item.progress.retry_of), item.progress.started)):
                progress = record.progress
                newest[progress.retry_of if progress.retry_of in records else progress.batch_id] = record
            for record in newest.values():
                if _settle_failed_row(record, reference, target, moved_at, kept_stopped, stopped_state):
                    changed = True
    except FileNotFoundError:
        pass  # No move has a record.
    except (OSError, ValueError, RecursionError) as error:
        print(f"moves: {reference}: could not settle a failed move ({type(error).__name__})", file=sys.stderr)
    return changed


def _settle_failed_row(record: TrackedMove, reference: str, target: str, moved_at: datetime, kept_stopped: bool,
                       stopped_state: str) -> bool:
    """Change one saved row. The caller holds the progress lock."""
    members = list(record.progress.members)
    for index, row in enumerate(visible_move_progress(record).members):
        state = row.state
        if row.member.reference == reference and isinstance(state, MemberMoveFailed) and state.ended <= moved_at:
            # Discard the message from the failed move.
            members[index] = replace(row, state=MemberMoved(state.ended, state.elapsed, target=move_destination(target), later=True,
                                                            kept_stopped=kept_stopped, stopped_state=stopped_state),
                                     resume_message=None, resume_command="", late_resume=None)
    if tuple(members) != record.progress.members:
        _write_move_progress(replace(record, progress=replace(record.progress, members=tuple(members))),
                             _progress_path(record.progress.batch_id))
        return True
    return False


class LocalMoveRoute:
    """This machine ran the batch."""


def recorded_move_routes(names: set[str]) -> dict[str, LocalMoveRoute | machines.MachineAlias]:
    """Resolve batch routes with one read of the machine settings."""
    local = LocalMoveRoute()
    routes: dict[str, LocalMoveRoute | machines.MachineAlias] = {"": local} if "" in names else {}
    pending = names - {""}
    if not pending:
        return routes
    try:
        hostname = socket.gethostname().split(".", 1)[0]
    except OSError:
        return routes
    if hostname in pending:
        routes[hostname] = local
        pending.remove(hostname)
    if not pending:
        return routes
    try:
        configured = machines.workstations()
    except conf.Unusable:
        return routes
    platform = "darwin" if sys.platform == "darwin" else "linux"
    local_alias = next((row.alias for row in configured if row.platform == platform), None)
    if local_alias is None:
        return routes
    aliases: dict[str, str] = {}
    for row in configured:
        for name in (row.alias, *row.host_names):
            _ = aliases.setdefault(name.casefold(), row.alias)
    for name in pending:
        alias = aliases.get(name.casefold())
        if alias is not None:
            routes[name] = local if alias == local_alias else machines.MachineAlias(alias)
    return routes


def _set_late_receipt(batch: str, late: LateResume, receipt: MoveResumeMessage) -> bool:
    """Claim the saved message under the progress lock before the relay runs."""
    path = _progress_path(batch)
    with file_lock.exclusive(path.parent / ".lock"):
        record = read_tracked_move(batch)
        progress = record.progress
        if progress.stopped or progress.stop_requested:
            return False
        claiming = receipt is MoveResumeMessage.PENDING
        expected = None if claiming else MoveResumeMessage.PENDING
        members = tuple(replace(row, late_resume=late if claiming else None,
                                resume_message=receipt)
                        if row.late_resume == late and isinstance(row.state, MemberMoved)
                        and row.resume_message is expected
                        else row for row in progress.members)
        if members == progress.members:
            return False
        _write_move_progress(replace(record, progress=replace(progress, members=members)), path)
        return True


def read_move_progress() -> tuple[MoveProgress, ...]:
    """Recover move results without sending messages."""
    return _recover_moves(None)


def complete_late_resumes(deliver: Callable[[str, str], MoveResumeMessage]) -> None:
    """Only a completion pass can claim and deliver a late message."""
    _ = _recover_moves(deliver)


def _recover_moves(deliver: Callable[[str, str], MoveResumeMessage] | None) -> tuple[MoveProgress, ...]:
    """Read recorded batches. Recover results from live sessions."""
    directory = _progress_folder()
    tracked: list[TrackedMove] = []
    records: list[MoveProgress] = []
    for path in directory.glob("*.json"):
        try:
            record = read_tracked_move(path.stem)
            if deliver is not None and not any(row.late_resume for row in record.progress.members):
                continue
            progress = visible_move_progress(record)
            if isinstance(record.ended, datetime):
                progress = replace(progress, ended_at=record.ended)
            group = claude_move_group(progress.group)
            if group is not None and progress.stop_allowed and isinstance(record.ended, MoveNotEnded):
                stopped = group_stop_request(group, progress.batch_id, progress.selection_id)
                if stopped is not None:
                    progress = replace(progress, stop_requested=True)
        except (OSError, ValueError):
            continue
        tracked.append(record)
        records.append(progress)
    candidates = [index for index, progress in enumerate(records) if _can_recover(progress)]
    routes = recorded_move_routes({records[index].machine for index in candidates})
    local_indexes = [index for index in candidates if isinstance(routes.get(records[index].machine), LocalMoveRoute)]
    needs_staff = any(row.kind is MoveMemberKind.STAFF
                      and (isinstance(row.state, MemberMoveFailed) or row.late_resume is not None)
                      for index in local_indexes for row in records[index].members)
    snapshot = _move_staff() if needs_staff else staff.StaffSnapshot(())
    owners = {str(row.id): row for row in snapshot.rows}
    targets: list[dict[str, ClaudeMoveTarget]] = []
    for index in local_indexes:
        original, progress = tracked[index], records[index]
        batch = _failed_claude_targets(progress, owners) if not progress.active else {}
        if (batch and isinstance(original.ended, MoveNotEnded)
                and _claim_owner_is_live(original.owner)):
            batch = {}
        targets.append(batch)
    wanted = {target for batch in targets for target in batch.values()}
    live: set[ClaudeMoveTarget] = _live_claude_targets(wanted) if wanted else set()
    for index, batch in zip(local_indexes, targets):
        if not batch:
            continue
        original, progress = tracked[index], records[index]
        members = tuple(
            replace(row, state=MemberMoved(state.ended, state.elapsed, target=state.target, later=_unfinished_row(row)))
            if isinstance(state := row.state, MemberMoveFailed) and batch.get(row.member.reference) in live
            else row for row in progress.members)
        if members != progress.members:
            recovered = replace(progress, members=members)
            records[index] = recovered
            _save_recovered_members(original, recovered)
        if deliver is not None:
            for row in members:
                late = row.late_resume
                target = batch.get(row.member.reference)
                if late is None or target not in live:
                    continue
                try:
                    if _set_late_receipt(progress.batch_id, late, MoveResumeMessage.PENDING):
                        receipt = deliver(late.identity, late.message)
                        _ = _set_late_receipt(progress.batch_id, late, receipt)
                except (OSError, ValueError) as error:
                    print(f"moves: {progress.batch_id}: late resume: {error}", file=sys.stderr)
    if any(_unfinished_row(row) for index in local_indexes for row in records[index].members):
        homes = {identity: row.home.path.name.removeprefix(".") for identity, row in owners.items()
                 if isinstance(row.home, staff.SessionHome)}
        starts = _codex_starts({row.member.reference for index in local_indexes for row in records[index].members
                                if _names_target(row, homes) and homes[row.member.reference].startswith("codex")})
        proved = {member: homes[member] for member in starts}

        @cache
        def stopped_state(reference: str) -> str | None:
            worker = owners[reference]
            if not staff.must_stay_stopped(worker):
                return ""
            stopped = _pane_moves().worker_is_stopped(worker, snapshot)
            if stopped is None:
                return None
            if not stopped:
                return ""
            return "paused" if isinstance(worker.paused, staff.Paused) else "exited"

        for index in local_indexes:
            original, progress = tracked[index], records[index]
            records[index] = _settle_held_rows(progress, homes, starts, stopped_state)
            if progress.active or isinstance(original.ended, MoveNotEnded) and _claim_owner_is_live(original.owner):
                continue
            # The pane record holds the proof of a Codex start only until the pane closes.
            recovered = _settle_held_rows(progress, proved, starts, stopped_state)
            if recovered.members != progress.members:
                _save_recovered_members(original, recovered)
    return tuple(sorted(records, key=lambda move: (move.started, move.batch_id), reverse=True))


def claude_move_group(value: str) -> role_map.ClaudeGroup | None:
    return value if value in role_map.CLAUDE_GROUPS else None


@dataclass(frozen=True)
class LatestMoveRequest:
    request_id: str
    target: str
    explicit_group_scope: bool = False
    # The user command that wrote the claim; None for an automatic move or a plain request.
    owner: ClaimOwner | None = field(default=None, compare=False)
    source_account: str = field(default="", compare=False)
    generation: str = field(default="", compare=False)


class NoLatestMoveRequest:
    """The session has no saved move request."""


@dataclass(frozen=True)
class PendingMoveRequest:
    member: MoveMember
    request: LatestMoveRequest


@dataclass(frozen=True)
class SavedMoveRequestKey:
    """Identify a saved request by its ID and scope within a member's queue."""

    request_id: str
    target: str
    explicit_group_scope: bool

    @classmethod
    def from_request(cls, request: LatestMoveRequest) -> SavedMoveRequestKey:
        return cls(request.request_id, request.target, request.explicit_group_scope)


class NoSavedMoveRetry:
    """The hand move has no saved request to retry."""


_NO_SAVED_MOVE_RETRY = NoSavedMoveRetry()


def latest_request_path(native_session: str) -> Path:
    return store_file().parent / "latest-requests" / native_row_key(native_session)


@contextmanager
def claim_lock(*, shared: bool = False) -> Generator[None]:
    """Make each read, check and write of the latest-request files one atomic step."""
    path = latest_request_path("").parent.with_name("latest-requests.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


class GroupLockHolder(Enum):
    """The task that holds a group lock, as the Moves card names it."""

    MOVE = "a move"
    QUOTA_CHECK = "the quota check"


UNKNOWN_LOCK_HOLDER = "another task"


def _group_lock_path(group: role_map.ClaudeGroup) -> Path:
    return store_file().parent / f"move-{group}.lock"


def group_lock_holder(group: role_map.ClaudeGroup) -> str:
    """Name the task that holds the group lock; a lock file without a known name gives another task."""
    try:
        text = _group_lock_path(group).read_text(encoding="utf-8").strip()
    except OSError:
        return UNKNOWN_LOCK_HOLDER
    return text if text in {holder.value for holder in GroupLockHolder} else UNKNOWN_LOCK_HOLDER


@dataclass(frozen=True)
class HandMoveWait:
    """The progress record from group startup through member discovery."""

    group: role_map.ClaudeGroup
    target: str
    initiator: MoveInitiator
    batch_id: str = field(default_factory=lambda: uuid4().hex)

    def stage(self, selection_id: str, *, holder: str = "", cause: MoveCause = "by hand",
              previous: PreviousGroupSelection | None = None, revision: str = "") -> MoveProgress:
        now = datetime.now(timezone.utc)
        try:
            old = read_tracked_move(self.batch_id).progress
            started = old.started
            previous = previous if previous is not None else old.previous_selection
            revision = revision or old.staged_revision
        except FileNotFoundError:
            started = now
        state = MemberWaiting(now, holder, move_destination(self.target)) if holder else MoveQueued()
        member = MoveMemberProgress(MoveMember(self.group, self.group), state, MoveMemberKind.REQUEST)
        progress = MoveProgress(self.batch_id, self.group, move_destination(self.target), "", self.initiator,
                                started, (member,), cause, selection_id=selection_id, stop_allowed=True,
                                previous_selection=previous, staged_revision=revision)
        write_move_progress(TrackedMove(progress, own_claim_owner(), now))
        return progress

    def discard_startup(self) -> None:
        _progress_path(self.batch_id).unlink(missing_ok=True)

    def begin(self, holder: str) -> None:
        with group_admission_lock(self.group):
            groups = role_map.read_role_map(fresh=True).groups
            _ = self.stage(self.batch_id, holder=holder, revision=group_revision(groups, self.group))
        print(f"{self.group}: waits for {holder} to end.", file=sys.stderr, flush=True)

    def end(self) -> None:
        with group_admission_lock(self.group):
            try:
                record = read_tracked_move(self.batch_id)
            except FileNotFoundError:
                return
            if not all(row.kind is MoveMemberKind.REQUEST and isinstance(row.state, MemberWaiting)
                       for row in record.progress.members):
                return
            stopped = group_stop_request(self.group, self.batch_id, record.progress.selection_id)
            if stopped is None:
                self.discard_startup()
            else:
                finish_stopped_group_batch(record, stopped)


QUOTA_CHECK_HOLDS_REASON = "The quota check holds the group. The move tries again when it ends."


class QuotaCheckHolds(Exception):
    """The quota check holds the group lock and no move runs."""


@dataclass(frozen=True)
class ForwardedHandMove:
    """A move by hand from the other machine: it waits there, so the quota check here refuses it with its own reason."""

    batch_id: str = ""

    def begin(self, holder: str) -> None:
        raise QuotaCheckHolds(holder)

def _group_move_running(group: role_map.ClaudeGroup, wait: HandMoveWait | ForwardedHandMove | None) -> bool:
    own = wait.batch_id if wait is not None else ""
    active = tuple(move for move in read_move_progress() if move.group == group and move.active)
    if isinstance(wait, ForwardedHandMove) and own and not any(move.batch_id == own for move in active):
        staged = tuple(move.batch_id for move in active
                       if move.machine and move.selection_id == own and move.initiator is MoveInitiator.CONSOLE
                       and all(row.kind is MoveMemberKind.REQUEST for row in move.members))
        if len(staged) == 1:
            own = staged[0]
    active = tuple(move for move in active if move.batch_id != own)
    if any(move.initiator is MoveInitiator.CONSOLE for move in active):
        return True
    active_ids = {move.batch_id for move in active}
    return bool(active_ids) and any(
        saved.request.request_id in active_ids
        and (saved.request.target == f"group:{group}" or saved.request.explicit_group_scope)
        and claim_is_live(saved.request) for saved in pending_move_requests())


# A holder writes its name just after it takes the lock; read the file again before a refusal.
UNNAMED_HOLDER_READS = 10


def _take_for_hand_move(group: role_map.ClaudeGroup,
                        wait: HandMoveWait | ForwardedHandMove) -> file_lock.ExclusiveLock | None:
    """Take the lock, waiting with no time limit while the quota check holds it; None when a move holds it."""
    path = _group_lock_path(group)
    waiting = False
    unnamed = 0
    while True:
        if waiting and isinstance(wait, HandMoveWait) and group_stop_request(group, wait.batch_id, "") is not None:
            raise GroupAdmissionClosed(USER_STOP_REASON)
        lock = file_lock.take_exclusive(path)
        if isinstance(lock, file_lock.ExclusiveLock):
            if waiting and isinstance(wait, HandMoveWait) and group_stop_request(group, wait.batch_id, "") is not None:
                lock.release()
                raise GroupAdmissionClosed(USER_STOP_REASON)
            return lock
        holder = group_lock_holder(group)
        if holder == GroupLockHolder.QUOTA_CHECK.value:
            if not waiting:
                if _group_move_running(group, wait):
                    return None
                wait.begin(holder)
                waiting = True
        elif holder == UNKNOWN_LOCK_HOLDER and unnamed < UNNAMED_HOLDER_READS:
            unnamed += 1
        else:
            return None
        time.sleep(file_lock.LOCK_RETRY_SECONDS)


@contextmanager
def group_move_lock(group: role_map.ClaudeGroup, holder: GroupLockHolder = GroupLockHolder.MOVE,
                    wait: HandMoveWait | ForwardedHandMove | None = None) -> Generator[file_lock.LockResult]:
    """Keep the group selection stable while a move requests its members.

    With a wait, a move by hand waits for the quota check, then starts; another move holding the lock refuses it.
    """
    path = _group_lock_path(group)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock = file_lock.take_exclusive(path) if wait is None else _take_for_hand_move(group, wait)
        if not isinstance(lock, file_lock.ExclusiveLock):
            yield file_lock.LockResult.BUSY
            return
        try:
            os.ftruncate(lock.descriptor, 0)
            _ = os.pwrite(lock.descriptor, holder.value.encode(), 0)
            yield file_lock.LockResult.BUSY if _group_move_running(group, wait) else file_lock.LockResult.ACQUIRED
        finally:
            try:
                os.ftruncate(lock.descriptor, 0)
            finally:
                lock.release()
    finally:
        if isinstance(wait, HandMoveWait):
            wait.end()


def own_claim_owner() -> ClaimOwner:
    """Read the own process start, with one more read after a failure; no start is recorded after two failures."""
    for _ in range(2):
        started = process_start.process_start(os.getpid())
        if isinstance(started, process_start.Started):
            return ClaimOwner(os.getpid(), started.start)
    return ClaimOwner(os.getpid(), "")


def claim_is_live(request: LatestMoveRequest) -> bool:
    """A user claim is live while its process lives or cannot be read; a claim with no start, while its pid exists."""
    if request.owner is None:
        return False
    return _claim_owner_is_live(request.owner)


def _claim_owner_is_live(owner: ClaimOwner) -> bool:
    state = process_start.process_start(owner.pid)
    return (isinstance(state, process_start.Unreadable)
            or isinstance(state, process_start.Started) and owner.start in ("", state.start))


def _hand_queue_path(identity: str) -> Path:
    path = latest_request_path(identity)
    return path.parent.with_name("hand-move-queues") / path.name


def _hand_queue(identity: str) -> dict[str, ClaimOwner]:
    try:
        raw = cast(object, json.loads(_hand_queue_path(identity).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("invalid hand move queue")
    queued: dict[str, ClaimOwner] = {}
    for request, owner in cast(dict[str, object], raw).items():
        match owner:
            case [int(pid), str(start)] if type(pid) is int and pid > 1:
                queued[request] = ClaimOwner(pid, start)
            case _:
                raise ValueError("invalid hand move queue owner")
    return queued


def _save_hand_queue(identity: str, queued: dict[str, ClaimOwner]) -> None:
    path = _hand_queue_path(identity)
    if queued:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps({request: (owner.pid, owner.start) for request, owner in queued.items()}),
                          new_file_mode=0o600)
    else:
        path.unlink(missing_ok=True)


def _hand_retry_path(identity: str) -> Path:
    queue = _hand_queue_path(identity)
    return queue.parent.with_name("hand-move-retries") / queue.name


def _hand_retries(identity: str) -> dict[str, SavedMoveRequestKey]:
    path = _hand_retry_path(identity)
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(raw, dict):
            raise ValueError("invalid hand move retries")
        retries: dict[str, SavedMoveRequestKey] = {}
        for request_id, fields in cast(dict[str, object], raw).items():
            match fields:
                case [str(saved_id), str(target), bool(group_scope)] if request_id and saved_id and target:
                    retries[request_id] = SavedMoveRequestKey(saved_id, target, group_scope)
                case _:
                    raise ValueError("invalid saved request key for a hand move retry")
        return retries
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        path.unlink(missing_ok=True)
        return {}


def _save_hand_retries(identity: str, retries: dict[str, SavedMoveRequestKey]) -> None:
    path = _hand_retry_path(identity)
    if retries:
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = {batch_id: (retry.request_id, retry.target, retry.explicit_group_scope)
                  for batch_id, retry in retries.items()}
        write_text_atomic(path, json.dumps(fields), new_file_mode=0o600)
    else:
        path.unlink(missing_ok=True)


def queue_hand_move(identity: str, request_id: str, owner: ClaimOwner, *,
                    retry: SavedMoveRequestKey | NoSavedMoveRetry = _NO_SAVED_MOVE_RETRY
                    ) -> SavedMoveRequestKey | NoSavedMoveRetry:
    """Register a hand move and return the saved request it retries."""
    with claim_lock():
        queued = _hand_queue(identity)
        retries = _hand_retries(identity)
        if request_id in queued:
            return retries.get(request_id, _NO_SAVED_MOVE_RETRY)
        current = {batch_id: key for batch_id, key in retries.items() if batch_id in queued}
        if isinstance(retry, SavedMoveRequestKey):
            current[request_id] = retry
        if current != retries:
            # Write the retry key before publishing the queue entry. Older readers see the same queue format.
            _save_hand_retries(identity, current)
        queued[request_id] = owner
        _save_hand_queue(identity, queued)
        return retry


def move_holds_session(identity: str) -> bool:
    """Read live claims and hand moves without changing the queue."""
    claim = read_latest_request(identity)
    return ((isinstance(claim, LatestMoveRequest) and claim_is_live(claim))
            or hand_move_ahead(identity, "") is not None)


class MoveRetryRefusal(Enum):
    ALREADY_ON_TARGET = "The member is already on the destination account."
    LATER_SUCCESS = "A later move reached the destination account."
    ROW_HELD = "Another operation holds this row. Try again when it ends."
    STATE_UNAVAILABLE = "The member's move state could not be checked."
    NO_FAILED_MEMBER = "This move no longer has a failed member to retry."


def _failed_move_retries(history: Sequence[MoveProgress], batch_ids: Collection[str]
                         ) -> list[tuple[str, MoveMemberProgress, datetime, str]]:
    return [(move.batch_id, row, state.ended, state.target)
            for move in history if move.batch_id in batch_ids and move.stopped is None and not move.stop_requested
            for row in move.members if row.kind is not MoveMemberKind.REQUEST
            if isinstance(state := row.state, MemberMoveFailed) and isinstance(state.target, str)]


def _move_retry_successes(history: Sequence[MoveProgress], record: staff.StaffSnapshot
                          ) -> dict[tuple[str, str], MemberMoved | MemberAlreadyOnTarget]:
    """Give the last success of each member on each account."""
    successes: dict[tuple[str, str], MemberMoved | MemberAlreadyOnTarget] = {}
    for move in history:
        for row in move.members:
            state = row.state
            if not isinstance(state, (MemberMoved, MemberAlreadyOnTarget)) or not isinstance(state.target, str):
                continue
            if row.kind is MoveMemberKind.REQUEST or (isinstance(state, MemberMoved) and state.later):
                continue
            reference = row.member.reference
            owner = record.by_member_reference(reference)
            key = (owner.id if owner is not None else reference, state.target)
            previous = successes.get(key)
            if previous is None or state.ended > previous.ended:
                successes[key] = state
    return successes


def recorded_move_retry_observations(history: Sequence[MoveProgress]) -> dict[tuple[str, str], MoveRetryObservation]:
    """Check for a later success in the saved history for one remote machine."""
    failed = _failed_move_retries(history, {move.batch_id for move in history})
    if not failed:
        return {}
    successes = _move_retry_successes(history, staff.StaffSnapshot(()))
    checks: dict[tuple[str, str], MoveRetryObservation] = {}
    for batch_id, row, ended, target in failed:
        success = successes.get((row.member.reference, target))
        checks[batch_id, row.member.reference] = (
            MoveRetryObservation(MoveRetryRefusal.LATER_SUCCESS, kept_stopped=success.kept_stopped,
                                 stopped_state=success.stopped_state)
            if success is not None and success.ended > ended else MoveRetryObservation(MoveRetryAllowed()))
    return checks


class MoveRetryAllowed:
    """The local eligibility check permits the retry."""


@dataclass(frozen=True)
class MoveRetryObservation:
    check: MoveRetryAllowed | MoveRetryRefusal
    running_account: str | None = None
    succeeded_at: datetime | None = None
    # The last success kept the worker stopped.
    kept_stopped: bool = False
    stopped_state: str = ""


def _retry_pane_accounts(failed: Sequence[tuple[str, MoveMemberProgress, datetime, str]], record: staff.StaffSnapshot,
                         live: Mapping[str, str]) -> dict[tuple[str, str], str]:
    """Read the selected panes once. Save only confirmed stops on unchanged rows."""
    workers: dict[staff.StaffId, staff.StaffRow] = {}
    selected: dict[tuple[str, str], tuple[MoveMemberProgress, staff.StaffId]] = {}
    for batch, row, _, _ in failed:
        state = row.state
        if (not isinstance(state, MemberMoveFailed) or state.pane_stopped
                or not (state.account_unsaved or isinstance(state, MemberRetainedOnAccount))):
            continue
        reference = row.member.reference
        owner = (record.by_id(staff.StaffId(reference)) if row.kind is MoveMemberKind.STAFF
                 else record.by_current_session(reference))
        if owner is None or base_kind(owner.kind) != "worker" or str(owner.current_session) in live:
            continue
        workers[owner.id] = owner
        selected[batch, reference] = row, owner.id
    if not workers:
        return {}
    originals: dict[str, TrackedMove] = {}
    for (parent, _), (row, _) in selected.items():
        batch = row.retry_batch or parent
        if batch in originals:
            continue
        with suppress(OSError, ValueError):
            originals[batch] = read_tracked_move(batch)
    accounts = _pane_moves().worker_accounts(workers, record)
    running: dict[tuple[str, str], str] = {}
    stopped: dict[str, dict[str, MoveMemberProgress]] = {}
    for (batch, reference), (row, worker) in selected.items():
        account = accounts.get(worker)
        if isinstance(account, str):
            running[batch, reference] = account
        elif account is WorkerSessionState.STOPPED:
            stopped.setdefault(row.retry_batch or batch, {})[reference] = row
    for batch, rows in stopped.items():
        original = originals.get(batch)
        if original is None:
            continue
        progress = original.progress
        # The join uses the parent name for a retry. Keep the name in the retry record.
        members = tuple(
            replace(row, state=row.state.without_running_account(pane_stopped=True))
            if isinstance(row.state, MemberMoveFailed) and (shown := rows.get(row.member.reference)) is not None
            and row == (replace(shown, member=row.member) if shown.retry_batch else shown) else row
            for row in progress.members)
        if members != progress.members:
            _save_recovered_members(original, replace(progress, members=members))
    return running


def local_move_retry_observations(history: Sequence[MoveProgress], live: Collection[tuple[str, str]],
                                  batch_ids: Collection[str]) -> dict[tuple[str, str], MoveRetryObservation]:
    """Check retry eligibility and use the same session read to show the running account."""
    class RestartRows(Protocol):
        def active(self) -> bool: ...
        def read(self) -> list[str]: ...

    failed = _failed_move_retries(history, batch_ids)
    if not failed:
        return {}
    shutdown_record = cast(RestartRows, cast(object, import_module("scripts.agents.shutdown_record")))
    try:
        try:
            record = staff.local_snapshot()
        except staff.StaffAbsent:
            record = staff.StaffSnapshot(())
        restarting: set[str] = set(shutdown_record.read()) if shutdown_record.active() else set()
    except (OSError, ValueError, staff.StaffRefused):
        return {(batch_id, row.member.reference): MoveRetryObservation(MoveRetryRefusal.STATE_UNAVAILABLE)
                for batch_id, row, _, _ in failed}
    successes = _move_retry_successes(history, record)
    live_by_identity = {identity: account for identity, account in sorted(live)}
    panes = _retry_pane_accounts(failed, record, live_by_identity)
    checks: dict[tuple[str, str], MoveRetryObservation] = {}
    for batch_id, row, ended, target in failed:
        reference = row.member.reference
        candidate = (batch_id, reference)
        owner = record.by_id(staff.StaffId(reference)) if row.kind is MoveMemberKind.STAFF else None
        try:
            if row.kind is MoveMemberKind.STAFF and owner is None:
                checks[candidate] = MoveRetryObservation(MoveRetryRefusal.STATE_UNAVAILABLE)
                continue
            identity = str(owner.current_session if owner is not None else staff.native_id(reference))
            owner = owner or record.by_current_session(identity)
            key = (owner.id if owner is not None else reference, target)
            running = target if (identity, target) in live else live_by_identity.get(identity, panes.get(candidate))
            success = successes.get(key)
            if _recoverable_failure(row.state) and running == target:
                check = MoveRetryRefusal.ALREADY_ON_TARGET
            elif success is not None and success.ended > ended:
                check = MoveRetryRefusal.LATER_SUCCESS
            elif (not isinstance(staff.row_activity(native_row_key(identity)), staff.RowAvailable)
                  or (owner is not None and (owner.id in restarting
                      or not isinstance(staff.row_activity(owner.id), staff.RowAvailable)))
                  or move_holds_session(identity)):
                check = MoveRetryRefusal.ROW_HELD
            else:
                check = MoveRetryAllowed()
            checks[candidate] = (MoveRetryObservation(check, running) if success is None
                                 else MoveRetryObservation(check, running, success.ended, success.kept_stopped,
                                                           success.stopped_state))
        except (OSError, ValueError, staff.StaffRefused):
            checks[candidate] = MoveRetryObservation(MoveRetryRefusal.STATE_UNAVAILABLE)
    return checks


def local_move_retry_checks(history: Sequence[MoveProgress], live: Collection[tuple[str, str]],
                            batch_ids: Collection[str]) -> dict[tuple[str, str], MoveRetryAllowed | MoveRetryRefusal]:
    """Check retry eligibility on the machine that ran the move."""
    return {key: observation.check for key, observation in local_move_retry_observations(history, live, batch_ids).items()}


def hand_move_ahead(identity: str, request_id: str) -> ClaimOwner | None:
    """Read the oldest live hand move before this request. The caller holds the claim lock."""
    for queued_id, owner in _hand_queue(identity).items():
        if queued_id == request_id:
            break
        if _claim_owner_is_live(owner):
            return owner
    return None


def hand_move_is_queued(identity: str, request_id: str) -> bool:
    return request_id in _hand_queue(identity)


def end_hand_move(identity: str, request_id: str) -> None:
    with claim_lock():
        _end_hand_move(identity, request_id)


def _end_hand_move(identity: str, request_id: str) -> None:
    queued = _hand_queue(identity)
    if queued.pop(request_id, None) is not None:
        queued = {key: owner for key, owner in queued.items() if _claim_owner_is_live(owner)}
        _save_hand_queue(identity, queued)
        retries = _hand_retries(identity)
        current = {batch_id: key for batch_id, key in retries.items() if batch_id in queued}
        if current != retries:
            _save_hand_retries(identity, current)


def write_latest_request(native_session: str, request: LatestMoveRequest, *, name: str = "") -> None:
    """Replace the request of a native session; a caller that reads and checks first holds `claim_lock`.

    A move writes its request while it holds the session locks.
    One exception: a user command writes its claim without the row lock while another operation holds the row.
    An automatic holder reads the request again before its stop and drops the row if a hand move took its claim.
    An automatic move never takes a row while a live user claim is current.
    Concurrent hand moves use the queue to preserve the order of their claims.
    """
    path = latest_request_path(native_session)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields: dict[str, str | bool | int] = {"request_id": request.request_id, "target": request.target,
        "name": name or "unnamed session", "native_session": native_session}
    if request.explicit_group_scope:
        fields["explicit_group_scope"] = True
    if request.owner is not None:
        fields["pid"], fields["start"] = request.owner.pid, request.owner.start
    if request.source_account:
        fields["source_account"] = request.source_account
    saved = _read_stop_document(path)
    previous = saved.get("generation")
    same_owner = saved.get("pid") == fields.get("pid") and saved.get("start") == fields.get("start")
    fields["generation"] = (previous if same_owner and previous and isinstance(previous, str)
                            and saved.get("request_id") == request.request_id else uuid4().hex)
    write_text_atomic(path, json.dumps(fields), new_file_mode=0o600)


def _read_move_request(path: Path) -> PendingMoveRequest | NoLatestMoveRequest:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoLatestMoveRequest()
    except RecursionError as error:
        raise ValueError("move request JSON exceeds the nesting limit") from error
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        request_id, target = fields.get("request_id"), fields.get("target")
        explicit_group_scope = fields.get("explicit_group_scope", False)
        pid, start = fields.get("pid"), fields.get("start")
        owner = ClaimOwner(pid, start) if isinstance(pid, int) and isinstance(start, str) else None
        native_session, name = fields.get("native_session"), fields.get("name")
        source_account = fields.get("source_account", "")
        if (isinstance(request_id, str) and request_id and isinstance(target, str) and target
                and (not target.startswith("group:") or target[6:] in role_map.CLAUDE_GROUPS)
                and isinstance(native_session, str) and native_session and latest_request_path(native_session) == path
                and isinstance(name, str) and name and isinstance(explicit_group_scope, bool)
                and isinstance(source_account, str)
                and (owner is not None or pid is None and start is None)):
            generation = fields.get("generation", "")
            if not isinstance(generation, str):
                generation = ""
            return PendingMoveRequest(MoveMember(native_session, name),
                                      LatestMoveRequest(request_id, target, explicit_group_scope, owner, source_account, generation))
    raise ValueError("invalid latest move request")


def retained_group_retry(row: staff.StaffRow) -> PendingMoveRequest | NoLatestMoveRequest:
    """Read a group move that a hand move superseded."""
    try:
        claims = read_member_move_claims(row.id)
        request = claims.pending
        if (isinstance(request, MemberMoveRequest)
                and (claims.retained_identity == row.current_session or _retained_move_matches(request, row.id, row.current_session))):
            return PendingMoveRequest(MoveMember(row.current_session, row.name),
                                      LatestMoveRequest(request.operation, request.account, explicit_group_scope=True))
    except (OSError, ValueError, RecursionError):
        return NoLatestMoveRequest()
    return NoLatestMoveRequest()


def read_pending_move_request(native_session: str) -> PendingMoveRequest | NoLatestMoveRequest:
    """Read the request and display name for one native session."""
    return _read_move_request(latest_request_path(native_session))


def read_latest_request(native_session: str) -> LatestMoveRequest | NoLatestMoveRequest:
    saved = read_pending_move_request(native_session)
    return saved if isinstance(saved, NoLatestMoveRequest) else saved.request


def transfer_profile_move_request(source: str, destination: str) -> None:
    """Move the pending request to the proved native owner without replacing a newer request."""
    if source == destination:
        return
    with claim_lock():
        path = latest_request_path(source)
        fields = _read_stop_document(path)
        if not fields:
            return
        new_path = latest_request_path(destination)
        current = _read_stop_document(new_path)
        if not current:
            write_text_atomic(new_path, json.dumps({**fields, "native_session": destination}), new_file_mode=0o600)
        path.unlink(missing_ok=True)


def read_group_admission_fence(batch_id: str, reference: str, identity: str, revision: str) -> GroupAdmissionFence:
    """Read the request that can use the result of a group admission check."""
    saved = read_latest_request(identity)
    if not isinstance(saved, LatestMoveRequest) or saved.request_id != batch_id:
        raise GroupAdmissionClosed("The group move no longer owns this request.")
    generation = read_member_move_claims(staff.StaffId(reference)).generation
    return GroupAdmissionFence(reference, identity, batch_id, saved.generation, revision, generation)


def check_group_admission_fence(fence: GroupAdmissionFence) -> None:
    current = read_group_admission_fence(fence.operation, fence.reference, fence.identity, fence.revision)
    if current != replace(fence, authority_generation=0):
        raise GroupAdmissionClosed("The group move no longer owns this request.")


def record_move_source(native_session: str, request_id: str, source_account: str) -> bool:
    """Save the source if this request still owns the move."""
    with claim_lock():
        saved = _read_move_request(latest_request_path(native_session))
        if not isinstance(saved, PendingMoveRequest) or saved.request.request_id != request_id:
            return False
        if source_account and saved.request.source_account != source_account:
            write_latest_request(native_session, replace(saved.request, source_account=source_account),
                                 name=saved.member.name)
        return True


def pending_move_requests() -> tuple[PendingMoveRequest, ...]:
    pending: list[PendingMoveRequest] = []
    for path in sorted(latest_request_path("").parent.glob("native-*")):
        try:
            saved = _read_move_request(path)
        except (OSError, ValueError):
            print(f"Could not read move request {path.name}.", file=sys.stderr)
            continue
        if isinstance(saved, PendingMoveRequest):
            pending.append(saved)
    return tuple(pending)


MOVE_COMMAND = "~/.claude/scripts/lib/py ~/.claude/scripts/agents/stop_resume.py"
RETRY_COMMAND = f"{MOVE_COMMAND} retry"


def batch_move_arguments(reference: str, destination: str | FollowGroupAccount, *, user_command: bool = False) -> list[str]:
    options = (["--group", destination.group] if isinstance(destination, FollowGroupAccount)
               else ["--target", destination])
    if user_command:
        options.append("--user-command")
    return ["batch", *options, "--", reference]


def batch_move_command(reference: str, destination: str | FollowGroupAccount, *, user_command: bool = False) -> str:
    return f"{MOVE_COMMAND} {shlex.join(batch_move_arguments(reference, destination, user_command=user_command))}"


def remove_latest_request(native_session: str, request_id: str) -> None:
    """Remove only this request.

    A move removes its request while it holds the session locks.
    A user command that stops its wait for a held row removes its claim without the row lock.
    The request id check under `claim_lock` keeps a newer request in place.
    """
    with claim_lock():
        _remove_latest_request(native_session, request_id)


def _remove_latest_request(native_session: str, request_id: str) -> None:
    current = read_latest_request(native_session)
    if isinstance(current, LatestMoveRequest) and current.request_id == request_id:
        latest_request_path(native_session).unlink(missing_ok=True)


def set_claim_owner(native_session: str, request_id: str, owner: ClaimOwner | None) -> bool:
    """Give this request a new owner and keep its other fields; False when another request replaced it.

    The detached child takes the claim of its parent. A user command at its end keeps a plain request for a retry.
    """
    with claim_lock():
        saved = _read_move_request(latest_request_path(native_session))
        queued = _hand_queue(native_session)
        if owner is not None and request_id in queued and queued[request_id] != owner:
            queued[request_id] = owner
            _save_hand_queue(native_session, queued)
        if not isinstance(saved, PendingMoveRequest) or saved.request.request_id != request_id:
            return owner is not None and request_id in queued
        if saved.request.owner != owner:
            write_latest_request(native_session, replace(saved.request, owner=owner), name=saved.member.name)
        return True


def _batch_path(batch_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", batch_id):
        raise ValueError("invalid move batch id")
    return store_file().parent / "move-results" / f"{batch_id}.json"


def read_batch_result(batch_id: str) -> MoveBatchResult:
    value = cast(object, json.loads(_batch_path(batch_id).read_text(encoding="utf-8")))
    if not isinstance(value, dict):
        raise ValueError("invalid move batch result")
    fields = cast(dict[str, object], value)
    group, target, pending = fields.get("group"), fields.get("target"), fields.get("pending")
    if group is not None:
        if group not in role_map.CLAUDE_GROUPS:
            raise ValueError("invalid move batch group")
        target = FollowGroupAccount(group)
    if not isinstance(target, (str, FollowGroupAccount)) or not isinstance(pending, list):
        raise ValueError("invalid move batch result")
    members: list[MoveMember] = []
    for member in cast(list[object], pending):
        if not isinstance(member, dict):
            raise ValueError("invalid move batch member")
        saved = cast(dict[str, object], member)
        reference, name = saved.get("reference"), saved.get("name")
        if not isinstance(reference, str) or not reference or not isinstance(name, str) or not name:
            raise ValueError("invalid move batch member")
        members.append(MoveMember(reference, name))
    return MoveBatchResult(target, tuple(members))


def legacy_batch_ids() -> tuple[str, ...]:
    """Read newer reports first when more than one report names a session."""
    directory = store_file().parent / "move-results"
    reports: list[tuple[int, str]] = []
    for path in directory.glob("*.json"):
        if not re.fullmatch(r"[a-f0-9]{32}", path.stem):
            continue
        try:
            reports.append((path.stat().st_mtime_ns, path.stem))
        except FileNotFoundError:
            continue
    return tuple(batch_id for _, batch_id in sorted(reports, reverse=True))


def _valid(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    fields = cast(dict[str, object], value)
    kind = fields.get("kind")
    if kind in ("routed to claude", "routed back", "routing not restored"):
        if "move_id" in fields or "subject" in fields or fields.get("tool") != "codex":
            return False
        if not isinstance(fields.get("owner"), (str, UnknownFallbackOwner)):
            return False
        try:
            for key in ("at", "fallback_at"):
                stamp = fields.get(key)
                if not isinstance(stamp, str) or datetime.fromisoformat(stamp).tzinfo is None:
                    return False
        except ValueError:
            return False
        keys = ("moved",) if kind == "routed to claude" else ("restored", "kept")
        if kind == "routed to claude" and (fields.get("cause") not in ("refusal", "credits off", "auto")
                                               or not isinstance(fields.get("why"), str)):
            return False
        if "claude_account" in fields:
            target = fields["claude_account"]
            if not isinstance(target, str) or not re.fullmatch(r"claude[1-9][0-9]*", target):
                return False
        if kind == "routing not restored":
            if fields.get("outcome") not in ("partial", "failed"):
                return False
            keys += ("failed",)
        return all(isinstance(fields.get(key), list) and all(isinstance(item, str) for item in cast(list[object], fields[key])) for key in keys)
    if not all(isinstance(fields.get(key), str) and fields[key] for key in ("at", "subject", "move_id")):
        return False
    if "request_id" in fields and (not isinstance(fields["request_id"], str) or not fields["request_id"]):
        return False
    if fields.get("tool") not in ("claude", "codex"):
        return False
    try:
        if datetime.fromisoformat(cast(str, fields["at"])).tzinfo is None:
            return False
        for field in ("reset", "earliest_reset"):
            if field in fields and isinstance(fields[field], str) and fields[field]:
                if datetime.fromisoformat(cast(str, fields[field])).tzinfo is None:
                    return False
    except ValueError:
        return False
    if "window" in fields and fields["window"] not in ("weekly", "five_hour", "weekly_fable", "unknown"):
        return False
    kind = fields.get("kind")
    if "cause" in fields and (kind != "requested" or fields["cause"] not in ("refusal", "credits off", "by hand", "auto")):
        return False
    if "scope" in fields and (kind != "requested" or fields["scope"] not in ("group", "session")):
        return False
    if kind in ("requested", "waited") and "reset" in fields:
        if not isinstance(fields["reset"], str) or not fields["reset"]:
            return False
    required = {"requested": ("from", "to", "why", "window"),
                "failed": ("reason",), "waited": ("window", "reset"),
                "wait ended": (), "no room": ("earliest_reset",), "room again": ("label",)}
    if kind == "confirmed":
        return "worker" not in fields or isinstance(fields["worker"], str)
    return isinstance(kind, str) and kind in required and all(isinstance(fields.get(key), str) for key in required[kind])


def _canonical_entry[Entry: MoveEntry](entry: Entry) -> Entry:
    from scripts.whoami.note_file import canonical_label

    fields: dict[str, object] = dict(entry)
    for field in ("from", "to", "label"):
        value = fields.get(field)
        if isinstance(value, str):
            fields[field] = canonical_label(value)
    return cast(Entry, cast(object, fields))



def append_journal_line(descriptor: int, document: str) -> None:
    role_map.append_journal_line(descriptor, document, valid_row=_valid_legacy_journal_row)


def _valid_legacy_journal_row(value: object) -> bool:
    if isinstance(value, dict):
        fields = dict(cast(dict[str, object], value))
        if fields.get("kind") == "routed to claude":
            _ = fields.setdefault("why", fields.get("cause"))
        return _valid(fields)
    return False


@dataclass(frozen=True)
class RecordedAutoEntries:
    entry_ids: frozenset[str]


@dataclass(frozen=True)
class UnreadableMoveJournal:
    """Workers entries cannot safely run without their replay evidence."""



@dataclass(frozen=True)
class ReadCurrentMoveJournal:
    """A standalone caller requests current replay evidence."""


READ_CURRENT_MOVE_JOURNAL = ReadCurrentMoveJournal()


@dataclass(frozen=True)
class MoveReplayEvidence:
    """Validated move rows and recorded queue entries from one journal read."""

    entries: tuple[MoveEntry, ...]
    history: RecordedAutoEntries


def read_replay_evidence() -> MoveReplayEvidence | UnreadableMoveJournal:
    """Read replay evidence under the same flock as journal appenders."""
    path = store_file()
    try:
        worker_names.recover_pending_journal(path)
        with path.open("rb") as source:
            fcntl.flock(source.fileno(), fcntl.LOCK_SH)
            lines = source.read().splitlines(keepends=True)
        rows: list[dict[str, object]] = []
        for index, line in enumerate(lines):
            try:
                raw = cast(object, json.loads(line))
                if not isinstance(raw, dict):
                    raise ValueError("expected a move journal object")
                row = cast(dict[str, object], worker_names.journal_entry(cast(dict[str, object], raw)))
                if row.get("kind") == "routed to claude":
                    _ = row.setdefault("why", row.get("cause"))
                if not _valid(row):
                    raise ValueError("invalid move journal row")
                rows.append(row)
            except (ValueError, UnicodeError):
                if index == len(lines) - 1 and not line.endswith(b"\n"):
                    print(f"account moves: skipping torn final line in {path}")
                    continue
                raise
        failed = {row.get("move_id") for row in rows if row.get("kind") == "failed"}
        ids: set[str] = set()
        for row in rows:
            why = row.get("why")
            if not isinstance(why, str) or not why.startswith("auto: "):
                continue
            if (row.get("kind") == "routed to claude"
                    or row.get("kind") == "requested" and row.get("tool") == "codex" and row.get("subject") == "workers"
                    and row.get("cause") == "auto" and row.get("move_id") not in failed):
                ids.add(why.removeprefix("auto: "))
        journal = _resolve_journal_entries(cast(list[JournalEntry], cast(object, rows)))
        return MoveReplayEvidence(tuple(account_moves(journal)), RecordedAutoEntries(frozenset(ids)))
    except FileNotFoundError:
        return MoveReplayEvidence((), RecordedAutoEntries(frozenset()))
    except (OSError, ValueError, UnicodeError) as error:
        print(f"account moves: anomaly: cannot read recorded workers moves: {error}")
        return UnreadableMoveJournal()


def recorded_auto_entries() -> RecordedAutoEntries | UnreadableMoveJournal:
    """Return recorded queue entries from the shared replay reader."""
    evidence = read_replay_evidence()
    return evidence.history if isinstance(evidence, MoveReplayEvidence) else evidence


def append_move(entry: MoveWriteEntry) -> None:
    """Append a complete transition while holding the shared writer lock."""
    entry = _canonical_entry(entry)
    if entry["kind"] == "requested":
        source = entry["from"]
        if isinstance(source, HomeAccountUnresolved):
            entry = entry.copy()
            entry["from"] = str(source.home)
    if any(entry.get(field) == "default" for field in ("from", "to", "label")):
        raise ValueError("name the account by number")
    path = store_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+", encoding="utf-8", errors="replace") as output:
        fcntl.flock(output.fileno(), fcntl.LOCK_EX)
        lines = worker_names.migrate_locked_journal(output, path)
        if entry["kind"] in ("requested", "confirmed", "wait ended", "room again", "failed"):
            for line in lines:
                try:
                    previous = cast(object, json.loads(line))
                except ValueError:
                    continue
                if not _valid(previous):
                    continue
                held = cast(dict[str, object], previous)
                if held.get("kind") != entry["kind"] or held.get("move_id") != entry["move_id"]:
                    continue
                if entry["kind"] == "requested":
                    return
                if (held.get("tool") == entry["tool"] and held.get("subject") == entry["subject"]
                        and (entry["kind"] != "confirmed" or
                             (held.get("worker") == entry.get("worker") and held.get("run") == entry.get("run")))):
                    return
        _ = output.seek(0, os.SEEK_END)
        append_journal_line(output.fileno(), json.dumps(entry, sort_keys=True))


def _resolve_journal_entries(journal: list[JournalEntry]) -> list[JournalEntry]:
    """Resolve legacy homes through historical evidence for both journal readers."""
    from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label

    def numbered(value: object, tool: str) -> str | HomeAccountUnresolved:
        parsed = parse_account_label(value) if isinstance(value, str) else None
        if isinstance(parsed, NumberedAccountLabel) and parsed.tool == tool:
            return parsed.label
        return HomeAccountUnresolved(Path.home() / f".{tool}")

    evidence = _role_evidence(store_file().with_name("roles.jsonl"))
    # Never read a present-day login to interpret a past home.
    homes = {"claude": Path.home() / ".claude",
             "codex": Path.home() / ".codex"}

    def historical(entry: MoveEntry, field: str) -> HistoricalAccountLabel:
        tool = entry["tool"]
        home = homes[tool]
        recorded_login = dict(entry).get("login", "") if field == "from" else ""
        from scripts.whoami.account import ResolvedHistoryLabel
        resolver = cast(HistoryResolver, cast(object, import_module("scripts.accounts.accounts")))
        resolved = resolver.resolve_history_label(f"~/.{tool}", entry["at"], login=recorded_login if isinstance(recorded_login, str) else "")
        if isinstance(resolved, ResolvedHistoryLabel):
            return resolved.label
        at = datetime.fromisoformat(entry["at"])
        matching = sorted((item for item in evidence if item.tool == tool and item.at <= at), key=lambda item: item.at)
        return numbered(matching[-1].label, tool) if matching else HomeAccountUnresolved(home)

    entries: list[JournalEntry] = []
    for value in journal:
        raw: dict[str, object] = dict(value)
        if raw["kind"] in ("routed to claude", "routed back", "routing not restored"):
            raw["owner"] = _routing_owner(raw["owner"])
            entries.append(cast(RoutingEntry, cast(object, raw)))
            continue
        entry = _canonical_entry(cast(MoveEntry, value))
        fields: dict[str, object] = dict(entry)
        for field in ("from", "to", "label"):
            if fields.get(field) in ("default", f"~/.{entry['tool']}", str(homes[entry["tool"]])):
                fields[field] = historical(entry, field)
        if fields["kind"] == "requested":
            _ = fields.setdefault("cause", "refusal")
        entries.append(cast(MoveEntry, cast(object, fields)))
    return entries


def read_journal() -> list[JournalEntry]:
    """Read valid transitions in order, skipping malformed or incomplete lines."""
    try:
        with store_file().open("r+", encoding="utf-8", errors="replace") as source:
            fcntl.flock(source.fileno(), fcntl.LOCK_EX)
            lines = worker_names.migrate_locked_journal(source, store_file())
    except FileNotFoundError:
        return []
    entries: list[JournalEntry] = []
    for index, line in enumerate(lines):
        try:
            value = cast(object, json.loads(line))
        except ValueError:
            if index == len(lines) - 1 and not line.endswith("\n"):
                print(f"account moves: skipping torn final line in {store_file()}")
            continue
        if isinstance(value, dict):
            legacy = cast(dict[str, object], value)
            if legacy.get("kind") == "routed to claude":
                _ = legacy.setdefault("why", legacy.get("cause"))
        if _valid(cast(object, value)):
            entries.append(cast(JournalEntry, value))
    return _resolve_journal_entries(entries)


def account_moves(journal: list[JournalEntry]) -> list[MoveEntry]:
    """Narrow journal entries exhaustively to account transitions."""
    entries: list[MoveEntry] = []
    for entry in journal:
        match entry["kind"]:
            case "requested" | "confirmed" | "failed" | "waited" | "wait ended" | "no room" | "room again":
                entries.append(entry)
                continue
            case "routed to claude" | "routed back" | "routing not restored":
                continue
        assert_never(entry)
    return entries


def read_moves() -> list[MoveEntry]:
    """Account transitions only; work routing never participates in a move."""
    return account_moves(read_journal())


def _routing_owner(value: object) -> str | UnknownFallbackOwner:
    class RoutingOwnerLabels(Protocol):
        AccountsError: type[Exception]

        def numbered_account_label(self, label: str, tool: Literal["claude", "codex"]) -> NumberedAccountLabel: ...

    if isinstance(value, str) and value not in ("unknown", "default"):
        # Resolve the shared input parser lazily: accounts also consumes this journal.
        accounts = cast(RoutingOwnerLabels, cast(object, import_module("scripts.accounts.accounts")))
        try:
            return accounts.numbered_account_label(value, "codex").label
        except accounts.AccountsError:
            pass
    return UnknownFallbackOwner()


@dataclass(frozen=True)
class HomeAccountEvidence:
    at: datetime
    tool: Literal["claude", "codex"]
    label: HistoricalAccountLabel


def _role_evidence(path: Path) -> list[HomeAccountEvidence]:
    try:
        lines = worker_names.role_history_lines(path)
    except (OSError, UnicodeError):
        return []
    found: list[HomeAccountEvidence] = []
    for line in lines:
        try:
            raw = cast(object, json.loads(line))
            if not isinstance(raw, dict):
                continue
            row = cast(dict[str, object], raw)
            role, at = row.get("role"), row.get("at")
            if role not in ("unit", "workers") or not isinstance(at, str):
                continue
            tool = "claude" if role == "unit" else "codex"
            account_label = row.get("account_label")
            label = (account_label if row.get("label") == "default" and isinstance(account_label, str)
                     else HomeAccountUnresolved(Path.home() / f".{tool}"))
            stamp = datetime.fromisoformat(at)
            if stamp.tzinfo is not None:
                found.append(HomeAccountEvidence(stamp, tool, label))
        except ValueError:
            continue
    return found
