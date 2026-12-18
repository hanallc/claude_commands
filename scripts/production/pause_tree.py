"""Select pause targets from the staff hierarchy and the producer map."""
from __future__ import annotations

from scripts.production import investigation, producer_map, staff
from scripts.production.development_roles import base_kind, is_test_kind, staff_kind

DIRECTORS: tuple[staff.Kind, ...] = ("producer", "showrunner", "unit")


def tree(root: staff.StaffRow, record: staff.StaffSnapshot,
         mapping: producer_map.ProducerMapSnapshot) -> tuple[staff.StaffRow, ...]:
    kind = base_kind(root.kind)
    if kind not in ("producer", "showrunner"):
        return (root,)
    test = is_test_kind(root.kind)
    leads = staff.active(record, staff_kind("showrunner", test=test))
    units = staff.active(record, staff_kind("unit", test=test))
    if kind == "showrunner":
        return (root, *(row for row in (*leads, *units)
                        if row.id != root.id and root.id in investigation.owner_chain(row.id, record)))

    def owner(row: staff.StaffRow) -> staff.StaffId | None:
        found = mapping.producer_for(row.id, record)
        return found.producer.id if isinstance(found, producer_map.MappedProducer) else None

    unit_owners = {unit.id: owner(unit) for unit in units}
    split = {producer_map.showrunner_of(unit, record).id for unit in units if unit_owners[unit.id] != root.id}
    return (root, *(lead for lead in leads if owner(lead) == root.id and lead.id not in split),
            *(unit for unit in units if unit_owners[unit.id] == root.id))


def paused_descendants(record: staff.StaffSnapshot, mapping: producer_map.ProducerMapSnapshot) -> set[staff.StaffId]:
    """Find paused members in a paused director's tree."""
    return {member.id for parent in record.rows
            if isinstance(parent.paused, staff.Paused) and base_kind(parent.kind) in ("producer", "showrunner")
            for member in tree(parent, record, mapping)[1:] if isinstance(member.paused, staff.Paused)}


def can_run(row: staff.StaffRow) -> bool:
    return not isinstance(row.paused, staff.Paused) and not isinstance(row.exited, staff.Exited)
