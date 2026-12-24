"""Link a Plan to its document on either machine."""

from enum import Enum
from pathlib import Path

from scripts.production import staff, the_list
from scripts.production.list_records import ListItem, PlanApproved


class NoDocument(Enum):
    ABSENT = "no Plan document"


def save_document(keeper: staff.StaffId, identity: str, document: Path, run: str) -> ListItem:
    """Save the path and finish the design if the run still owns it."""
    # Keep each `..`: after a link folder, its removal names another file.
    path = document.expanduser().absolute()
    home = Path.home()
    saved = f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)
    return the_list.link_document(keeper, identity, saved, run)


def document(plan: ListItem) -> Path | NoDocument:
    """Read the path with the home folder of this machine."""
    saved = plan.record_details.get("plan", {}).get("document")
    return Path(saved).expanduser() if isinstance(saved, str) else NoDocument.ABSENT


def settled_revisions(plan: ListItem) -> tuple[str, ...]:
    """Give the revision of the last press and the revision that the last owner move wrote."""
    pressed = next((entry.what.revision for entry in reversed(plan.log) if isinstance(entry.what, PlanApproved)), None)
    moved = plan.record_details.get("plan", {}).get("moved_revision")
    return tuple(revision for revision in (pressed, moved) if isinstance(revision, str))


def awaits_press(plan: ListItem, revision: str) -> bool:
    """Tell if nate must press a button for this revision. An owner move settles the revision that it writes."""
    return revision not in settled_revisions(plan)
