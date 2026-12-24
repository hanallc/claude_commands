"""Move fixture proposals to the List, as the production move does."""

from __future__ import annotations

import io
import os
from collections.abc import Iterable
from contextlib import redirect_stdout
from pathlib import Path

from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import family_move, list_records, list_settings, proposal_issue, staff
from scripts.production.staff_test_support import fixture_member
from scripts.review_links.decision_items import file_proposal

FAMILY = list_settings.Family.PROPOSALS


def configured_keeper() -> staff.StaffRow:
    """Add a List keeper to the private configuration that CONF_DIR names."""
    keeper = fixture_member("producer", name="morty")
    _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "console.conf", f"page.list.owner={keeper.id}\n")
    return keeper


def use_moved_route(keeper: staff.StaffId) -> None:
    list_settings.write_routes(list_records.folder(keeper), {FAMILY: list_settings.Route.MOVED})


def write_old_decision(path: Path, owner: staff.StaffId, *fields: str) -> None:
    """Write an open decision in the old form."""
    path.parent.mkdir(parents=True)
    lines = ("---", "tags: [issue, proposal, style]", "status: open", "proposal_id: P51", f"production_id: {owner}",
             f"proposed_by: {owner}", *fields, "---", "Parent: original", proposal_issue.GENERATED_START,
             proposal_issue.GENERATED_END)
    _ = path.write_text("\n".join(lines) + "\n")


def move_to_list(paths: Iterable[Path], owner: staff.StaffId, keeper: staff.StaffId) -> tuple[Path, ...]:
    """File each proposal as an item, change the route and return the item paths."""
    with redirect_stdout(io.StringIO()):
        filed = tuple(file_proposal(path, staff.snapshot(), owner) for path in paths)
        plan = family_move.make_plan(FAMILY)
        family_move.write_plan(plan)
        for write in family_move.missing_words(plan).values():
            write.save()
    use_moved_route(keeper)
    return tuple(list_records.item_store(keeper).path(f"L{destination.number}") for destination in filed)
