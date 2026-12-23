#!/usr/bin/env python3
"""Change a unit's staff parent."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from dataclasses import dataclass, replace
import subprocess
import sys
from typing import cast


from scripts.production import add_unit, showrunners, staff, staff_move, staff_sources
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.production.production_doc import Production, Refusal, read_production


@dataclass(frozen=True)
class UnitTransfer:
    member: staff.StaffRow
    parent: staff.StaffRow
    receiving: Production
    unit: str


def build(from_name: str, given: str, to_name: str) -> UnitTransfer:
    record = staff.snapshot()
    giving = read_production(from_name, record=record)
    receiving = read_production(to_name, record=record)
    if is_test_kind(giving.owner.kind) != is_test_kind(receiving.owner.kind):
        raise ValueError("cannot transfer between live and test productions")
    selected = record.by_id(staff.StaffId(given))
    if (selected is not None and base_kind(selected.kind) == "unit"
            and (selected.reports_to(giving.owner.id) or selected.reports_to(receiving.owner.id))
            and is_test_kind(selected.kind) == is_test_kind(giving.owner.kind)):
        return UnitTransfer(selected, receiving.owner, receiving, selected.name)
    found = staff_sources.member(staff_sources.UnitMember(giving.name, given), record)
    if isinstance(found, staff_sources.NoSuchMember):
        found = staff_sources.member(staff_sources.UnitMember(receiving.name, given), record)
    parent = staff_sources.member(staff_sources.ShowrunnerMember(receiving.name), record)
    if isinstance(found, staff_sources.NoSuchMember) or isinstance(parent, staff_sources.NoSuchMember):
        raise ValueError(f"{given}: no unit or destination staff row")
    return UnitTransfer(found.row, parent.row, receiving, found.row.name)


def _transfer_parents(from_name: str, to_name: str, unit: str, record: staff.StaffSnapshot,
                           ) -> tuple[staff.StaffRow, staff.StaffRow] | None:
    try:
        giving = showrunners.owner_for(from_name, record)
        receiving = showrunners.owner_for(to_name, record)
    except ValueError:
        return None
    if giving.kind != receiving.kind:
        return None
    if not is_test_kind(giving.kind):
        member = next((row for row in record.rows if row.kind == "unit" and unit in (row.id, row.name)
                       and (row.reports_to(giving.id) or row.reports_to(receiving.id))), None)
        if member is None or not staff.has_director_profile(record, (
                replace(member, parent=staff.ReportsTo(giving.id)), replace(member, parent=staff.ReportsTo(receiving.id)))):
            return None
    return giving, receiving


def apply(from_name: str, unit: str, to_name: str) -> UnitTransfer:
    record = staff.snapshot()
    parents = _transfer_parents(from_name, to_name, unit, record)
    recovered = None if parents is None else staff.recover_profile_transfer(parents[0].id, unit, parents[1].id)
    if recovered is None:
        with staff.supplied_snapshot(record):
            request = build(from_name, unit, to_name)
    else:
        assert parents is not None
        receiving = parents[1]
        request = UnitTransfer(recovered.member, receiving, read_production(receiving), recovered.member.name)
    selectors = None
    if parents is not None:
        selectors = parents[0].id, request.member.id, request.parent.id
    with staff.row_operation(str(request.member.id)):
        saved = staff.recover_profile_transfer(*selectors) if selectors is not None else None
        changed = saved is None and request.member.parent != staff.ReportsTo(request.parent.id)
        if saved is not None:
            request = UnitTransfer(saved.member, request.parent, request.receiving, saved.member.name)
        if changed:
            assert isinstance(request.member.unit_type, staff.UnitDetails)
            add_unit.require_serving_merge_unit(request.receiving, request.member.unit_type.value,
                                                 add_unit.document_paths(request.receiving))
            _ = staff.move(request.member.id, staff.ReportsTo(request.parent.id))
            if selectors is not None:
                saved = staff.recover_profile_transfer(*selectors)
        notified = saved is not None and saved.notice == staff.ProfileNoticeState.ACCEPTED
        notify = changed if saved is None else not notified
        if notify:
            delivery = {"delivery_id": f"profile-transfer:{saved.operation}"} if saved is not None else {}
            notice = showrunners.send_to_address(
                str(request.member.id), f"transfer:{request.member.id}:{request.parent.id}",
                f"Your unit now belongs to production {request.receiving.name}.", recipient=request.unit, **delivery)
            for line in notice.lines:
                print(line)
            if saved is not None and not notice.failed:
                staff.record_profile_transfer_delivery(saved.operation, staff.ProfileNoticeState.ACCEPTED)
                notified = True
        place_unit(from_name, request)
        if saved is not None and notified:
            staff.record_profile_transfer_delivery(saved.operation, staff.ProfileNoticeState.PLACED)
        print("done" if changed or notify else "unchanged")
        return request


def place_unit(from_name: str, request: UnitTransfer) -> None:
    """Place the retained unit tab in its parent's workspace."""
    _ = staff_move.move_unit(from_name, request.unit, request.receiving.name,
                             identity=staff_move.PinnedUnit(request.member.id, request.parent.id))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("action", choices=("plan", "apply", "verify"))
    _ = parser.add_argument("from_name")
    _ = parser.add_argument("unit")
    _ = parser.add_argument("to_name")
    _ = parser.add_argument("--scratch", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    def run() -> int:
        try:
            if cast(str, args.action) == "plan":
                request = build(cast(str, args.from_name), cast(str, args.unit), cast(str, args.to_name))
                print(f"Move {request.unit} to {request.receiving.name}")
            else:
                _ = apply(cast(str, args.from_name), cast(str, args.unit), cast(str, args.to_name))
            return 0
        except subprocess.TimeoutExpired as error:
            print(f"transfer_unit: error: {str(error).splitlines()[0]}", file=sys.stderr)
            return 1
        except (ValueError, OSError, Refusal) as error:
            print(f"transfer_unit: {error}", file=sys.stderr)
            return 1
    return staff.cli_result(run)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
