"""Choose the folder name of each piece of work in a unit that has no run level.

Work with a List item uses the item number. Other work uses its kind and its own name.
A second piece of work with the same item gets a folder inside the item folder.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from scripts.direct import work_record
from scripts.direct.work_record import WorkKind

# A plan with one of these file names takes its name from its folder.
_GENERIC_PLAN_NAMES = frozenset({"readme", "plan", "index"})


def phase_directory_name(phase: str) -> str:
    """Keep the same characters as the phase launchers."""
    name = "".join(character for character in phase if character.isalnum() or character in "._-")
    return "" if name in (".", "..") else name


@dataclass(frozen=True)
class Work:
    """What a folder name says about the work. `plan` is the plan name of a plan phase."""

    phase: str
    kind: WorkKind
    item: str = ""
    title: str = ""
    plan: str = ""


def plan_name(plan: Path | None) -> str:
    if plan is None:
        return ""
    return phase_directory_name(plan.parent.name if plan.stem.casefold() in _GENERIC_PLAN_NAMES else plan.stem)


def unnamed_work(phase: str) -> Work:
    """Read the work from the phase id, before the recorder knows more."""
    item = work_record.inferred_item(phase, "")
    return Work(phase, WorkKind.ITEM if item else WorkKind.TASK, item)


def base_name(work: Work) -> str:
    """Return the name of the work when no other work uses it."""
    if work.item:
        return work.item
    label = phase_directory_name(work.phase)
    match work.kind:
        case WorkKind.PHASE:
            prefix = f"{work.plan}-phase" if work.plan else "phase"
        case WorkKind.STYLE:
            # A style phase has a plan number as its id. The title is the ticket.
            prefix, label = "style", phase_directory_name(work.title) or label
        case WorkKind.MERGE:
            prefix = "merge"
        case WorkKind.ITEM | WorkKind.TASK:
            prefix = "task"
    return label if label.casefold().startswith(f"{prefix}-".casefold()) else f"{prefix}-{label}"


def _candidates(work: Work) -> Iterator[str]:
    base, label = base_name(work), phase_directory_name(work.phase)
    yield base
    part = label[len(work.item):].lstrip("._-") if work.item and label.casefold().startswith(work.item.casefold()) else ""
    for name in (part, label):
        if name and not name.startswith("."):
            yield f"{base}/{name}"
    yield from (f"{base}/{label.lstrip('.')}-{number}" for number in count(2))


def _has_other_work(folder: Path, phase: str) -> bool:
    record = work_record.read(folder)
    return not isinstance(record, work_record.NoWorkRecord) and not (
        isinstance(record, work_record.WorkRecord) and phase_directory_name(record.id) == phase_directory_name(phase))


def free_name(unit: Path, names: Mapping[str, str], work: Work) -> str:
    """Return the first name that no other work of the unit uses."""
    taken = {name for phase, name in names.items() if phase != phase_directory_name(work.phase)}
    return next(name for name in _candidates(work) if name not in taken and not _has_other_work(unit / name, work.phase))


def belongs_to_other_work(unit: Path, name: str, work: Work) -> bool:
    """Whether a saved name is from an earlier plan phase or ticket with the same phase id."""
    numbered = (WorkKind.PHASE, WorkKind.STYLE)
    if work.kind not in numbered or work.item:
        return False
    record = work_record.read(unit / name)
    return (isinstance(record, work_record.WorkRecord) and record.kind in numbered and not record.item
            and name.partition("/")[0] != base_name(work))
