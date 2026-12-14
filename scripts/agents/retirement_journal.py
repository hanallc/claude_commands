"""Read the retirement journal for a staff member."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.message.review_hold import retirement_journal_folder
from scripts.production import staff


@dataclass(frozen=True)
class NoRetirementJournal:
    """The journal file does not exist."""


def retirement_journal(row: staff.StaffRow) -> Path:
    return retirement_journal_folder() / f"{row.id}.json"


def read_retirement_journal(journal: Path) -> dict[str, object] | NoRetirementJournal:
    try:
        saved = cast(object, json.loads(journal.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoRetirementJournal()
    if not isinstance(saved, dict):
        raise ValueError(f"{journal}: invalid retirement journal")
    return cast(dict[str, object], saved)


def saved_retirement(row: staff.StaffRow) -> dict[str, object]:
    """Read the facts needed to retry one removal."""
    saved = read_retirement_journal(retirement_journal(row))
    if isinstance(saved, NoRetirementJournal):
        return {}
    require_retirement_journal_location(row, saved)
    return saved


def require_retirement_journal_location(row: staff.StaffRow, saved: dict[str, object]) -> None:
    if not all(isinstance(saved.get(key), str) for key in ("branch", "checkout", "pane_id", "pane_session")):
        raise ValueError("invalid retirement journal")
    if (isinstance(row.worktree, staff.WorktreeUnfilled)
            or saved.get("session") != row.current_session
            or saved.get("worktree") != str(row.worktree.path)):
        raise ValueError("retirement retry facts belong to another conversation or worktree")
