"""Correct the seven requester records from List 2633."""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace

from scripts.production import list_destination
from scripts.production import list_records
from scripts.lib import conf
from scripts.production import investigation, record_store, staff, the_list
from scripts.review_links import new_item_dialog


# The producer above the showrunner, by its fixed staff id; the requester of L2631 and L2633.
PRODUCER = staff.StaffId("a898cb38-dbac-4751-b72b-d0b14ab9c38d")
# The showrunner that filed L2617 to L2622, by its fixed staff id.
SHOWRUNNER = staff.StaffId("51505394-82db-43d3-a528-136f4ee38d7a")
RECORDS = {
    "L2617": (SHOWRUNNER, "I479"), "L2618": (SHOWRUNNER, "I480"), "L2620": (SHOWRUNNER, "I481"),
    "L2621": (SHOWRUNNER, "I482"), "L2622": (SHOWRUNNER, "I483"), "L2631": (PRODUCER, ""), "L2633": (PRODUCER, ""),
}


def repair(keeper: staff.StaffId, members: staff.StaffSnapshot, *, write: bool) -> None:
    """Correct the seven List 2633 records and their native copies."""
    store = list_records.item_store(keeper)
    producer = members.by_id(PRODUCER)
    showrunner = members.by_id(SHOWRUNNER)
    if producer is None or showrunner is None:
        raise list_records.ListError("The repair needs one staff row each for the producer and the showrunner.")
    requesters = {producer.id: producer, showrunner.id: showrunner}
    filed = {"nate via /new_item", *(f"{name} via /new_item" for name in showrunner.current_and_former_names)}
    suffix = "\n\n" + new_item_dialog.MOCKUP_FIRST
    with investigation.recipient_locks(producer.id), store.locked():
        planned: list[tuple[list_records.ListItem, list_records.ListItem, str]] = []
        for identity, (name, native) in RECORDS.items():
            item = list_records.load(keeper, identity)
            requester = requesters[name].id
            if not item.log:
                raise list_records.ListError(f"{identity}: the Add log is missing")
            added = item.log[0]
            expected_source = filed if native else set(producer.current_and_former_names)
            if (item.requested_by not in (list_records.RequestedBy.NATE, requester) or added.source not in expected_source
                    or not isinstance(added.what, list_records.FieldChange) or added.what.action != "Added"):
                raise list_records.ListError(f"{identity}: the recorded filer changed")
            report = item.report
            if native:
                if not isinstance(report, list_records.ListReport) or report.evidence_key != f"investigation/{producer.id}/{native}":
                    raise list_records.ListError(f"{identity}: the investigation source changed")
                _ = investigation.repair_list_source_mockup(producer.id, native,
                    list_destination.ListDestination(keeper, item.number), write=False)
                report = replace(report, words=report.words.removesuffix(suffix))
            elif isinstance(report, list_records.ListReport):
                raise list_records.ListError(f"{identity}: the report changed")
            fields = {**added.what.fields, "requested_by": requester}
            added = replace(added, source=f"{requesters[name].name} via /new_item" if native else requesters[name].name,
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
                        _ = investigation.repair_list_source_mockup(producer.id, native,
                            list_destination.ListDestination(keeper, item.number), write=True)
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
        settings = conf.read_or_repository("console")
        keeper = record_store.list_keeper(settings, members)
        if keeper is None:
            raise list_records.ListError(record_store.list_keeper_unavailable(settings, members))
        caller = members.by_current_session(staff.caller_identity())
        if caller is None or caller.id != keeper.id:
            raise list_records.ListError("Only the List producer can run the List 2633 repair.")
        repair(keeper.id, members, write=args.write)
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"repair_l2633_requesters: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
