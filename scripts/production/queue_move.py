"""Prepare the owner's full queue for a move on the Org chart."""

from scripts.production import list_records, queue_order, staff, the_list


def complete_order(keeper: staff.StaffId, identity: str, request: list_records.PageRequest) -> dict[str, staff.StaffId]:
    """Append missing rows in number order and return the keeper of each Queued item."""
    item = list_records.load(keeper, identity)
    owner = item.owner
    if (isinstance(owner, list_records.UnassignedOwner)
            or the_list.previous_page_request(item, request) is not the_list.NoPageRequest.ABSENT):
        return {}
    # A Closed copy in another List folder must not hide a Queued item.
    summaries = (row.summary for row in the_list.list_projections().rows if row.summary.state is list_records.ItemState.QUEUED)
    rows = the_list.owner_queue(owner, summaries, staff.snapshot())
    keepers = {entry.id: entry.keeper for entry in sorted((row.item for row in rows), key=lambda entry: entry.number)}
    with queue_order.locked(owner):
        order = queue_order.read(owner)
        placed = set(order)
        missing = tuple(key for key in keepers if key not in placed)
        if missing:
            queue_order.write(owner, (*order, *missing))
    return keepers
