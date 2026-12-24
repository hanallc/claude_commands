"""Move the decision fixtures of the style suites to List items."""

from __future__ import annotations

from pathlib import Path

from scripts.production import family_move, list_records, list_settings, proposal_issue, staff
from scripts.review_links.decision_items import file_proposal


def write_old_decision(path: Path, owner: staff.StaffId, *fields: str) -> None:
    """Write an open decision in the old form."""
    path.parent.mkdir(parents=True)
    lines = ("---", "tags: [issue, proposal, style]", "status: open", "proposal_id: P51", f"production_id: {owner}",
             f"proposed_by: {owner}", *fields, "---", "Parent: original", proposal_issue.GENERATED_START,
             proposal_issue.GENERATED_END)
    _ = path.write_text("\n".join(lines) + "\n")


def move_decision(path: Path, keeper: staff.StaffId, owner: staff.StaffId) -> Path:
    """Move an old decision file to its List item, select the moved route and return the path of the item."""
    destination = file_proposal(path, staff.snapshot(), owner)
    family = list_settings.Family.PROPOSALS
    plan = family_move.make_plan(family)
    family_move.write_plan(plan)
    for write in family_move.missing_words(plan).values():
        write.save()
    list_settings.write_routes(list_records.folder(keeper), {family: list_settings.Route.MOVED})
    return list_records.item_store(keeper).path(f"L{destination.number}")
