"""Correct the seven requester records from List 2633."""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace

from scripts.lib import conf
from scripts.production import investigation, record_store, staff, the_list
from scripts.review_links import new_item_dialog


RECORDS = {
    "L2617": ("builds", "I479"), "L2618": ("builds", "I480"), "L2620": ("builds", "I481"),
    "L2621": ("builds", "I482"), "L2622": ("builds", "I483"), "L2631": ("bob", ""), "L2633": ("bob", ""),
}


def repair(keeper: staff.StaffId, members: staff.StaffSnapshot, *, write: bool) -> None:
    """Correct the seven List 2633 records and their native copies."""
    store = the_list._store(keeper)  # pyright: ignore[reportPrivateUsage]
    bob = members.resolve_member_reference("bob")
    builds = members.resolve_member_reference("builds")
    if not isinstance(bob, staff.StaffRow) or not isinstance(builds, staff.StaffRow):
        raise the_list.ListError("The repair needs one staff row each for bob and builds.")
    requesters = {bob.name: bob.id, builds.name: builds.id}
    suffix = "\n\n" + new_item_dialog.MOCKUP_FIRST
    with investigation.recipient_locks(bob.id), store.locked():
        planned: list[tuple[the_list.ListItem, the_list.ListItem, str]] = []
        for identity, (name, native) in RECORDS.items():
            item = the_list.load(keeper, identity)
            requester = requesters[name]
            if not item.log:
                raise the_list.ListError(f"{identity}: the Add log is missing")
            added = item.log[0]
            expected_source = {"nate via /new_item", "builds via /new_item"} if native else {"bob"}
            if (item.requested_by not in (the_list.RequestedBy.NATE, requester) or added.source not in expected_source
                    or not isinstance(added.what, the_list.FieldChange) or added.what.action != "Added"):
                raise the_list.ListError(f"{identity}: the recorded filer changed")
            report = item.report
            if native:
                if not isinstance(report, the_list.ListReport) or report.evidence_key != f"investigation/{bob.id}/{native}":
                    raise the_list.ListError(f"{identity}: the investigation source changed")
                _ = investigation.repair_list_source_mockup(bob.id, native,
                    investigation.ListDestination(keeper, item.number), write=False)
                report = replace(report, words=report.words.removesuffix(suffix))
            elif isinstance(report, the_list.ListReport):
                raise the_list.ListError(f"{identity}: the report changed")
            fields = {**added.what.fields, "requested_by": requester}
            added = replace(added, source=f"{name} via /new_item" if native else name,
                            what=replace(added.what, fields=fields))
            changed = replace(item, requested_by=requester, report=report,
                              latest_status=item.latest_status.removesuffix(suffix), log=(added, *item.log[1:]))
            planned.append((item, changed, native))
        for before, item, native in planned:
            if write:
                with record_store.keep_file_on_error(store.path(item.id)):
                    if item != before:
                        the_list._save(store, item)  # pyright: ignore[reportPrivateUsage]
                    if native:
                        _ = investigation.repair_list_source_mockup(bob.id, native,
                            investigation.ListDestination(keeper, item.number), write=True)
            action = "Set" if write else "Would set"
            print(f"{item.id}: {action} requester to {members.page_name(item.requested_by)}.")


class Arguments(argparse.Namespace):
    write: bool = False


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--write", action="store_true", help="save the corrections")
    args = parser.parse_args(arguments, namespace=Arguments())
    try:
        members = staff.snapshot()
        morty = the_list.producer_id(members, "morty")
        caller = members.by_current_session(staff.caller_identity())
        if caller is None or caller.id != morty:
            raise the_list.ListError("Only morty can run the List 2633 repair.")
        keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
        if keeper is None:
            raise the_list.ListError("The List keeper is unavailable.")
        repair(keeper.id, members, write=args.write)
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"repair_l2633_requesters: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
