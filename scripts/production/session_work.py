"""Show the work of a staff member at session start."""

from scripts.production import staff, unit_queue_map
from scripts.production.development_roles import base_kind


def text(row: staff.StaffRow | None) -> str:
    if (row is None or base_kind(row.kind) == "worker" or isinstance(row.paused, staff.Paused)
            or row.awaits_legacy_removal or not unit_queue_map.moved(row.id)):
        return ""
    try:
        from scripts.production import owner_work
        rows = owner_work.read(row.id)
        reminder = (f"Run the_list.py queue --owner {row.id} after a message that an item can start "
                    + "or belongs to you.")
        if not rows:
            return f"{row.name} has no work on the List.\n{reminder}"
        lines = [f"List work for {row.name} (item, title, state, place, step, action, reasons)"]
        for work in rows:
            place = str(work.place) if isinstance(work.place, int) else ""
            step = owner_work.step_text(work)
            lines.append("\t".join((work.item.id, work.item.title, work.state.value, place, step,
                                    owner_work.action_text(work), owner_work.reason_text(work))))
        style = ("For 'take-style-tickets', run the refill of docs/direct/style_unit.md. "
                 if any(owner_work.action_text(work) == "take-style-tickets" for work in rows) else "")
        lines.append("Continue rows with 'continue' unless they await a merge or proof. "
                     + "For 'take', run the_list.py take L<n>. "
                     + "For 'take-design', run the_list.py design-take --id L<n> --run <design run>. "
                     + "For 'continue-design', continue the design of that item. " + style + "Start nothing else. " + reminder)
        return "\n".join(lines)
    except Exception as error:
        cause = " ".join(str(error).splitlines()) or type(error).__name__
        return f"Cannot read the List ({cause}). Run the_list.py queue --owner {row.id}"
