"""Name the holders of paths, and the order with them that a check or a claim recorded without a request."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from scripts.agents import remote
from scripts.lib import berth_board, copy_record
from scripts.production import staff


class RecordedOrder(Enum):
    """The order that this work has with the holders. The value is the sentence of the notice."""

    FIRST_READY = "The default answer of this repository recorded that the first ready checkpoint merges first."
    AFTER_HOLDERS = "The claim recorded that this work merges after these holders."


@dataclass(frozen=True)
class DefaultOrder:
    """Paths that the same holders also have, and the order that nobody asked for."""

    paths: tuple[str, ...]
    holders: str
    recorded: RecordedOrder


def holder_name(entry: berth_board.Reservation) -> str:
    """Name the unit that holds the reservation, with its branch and its reservation id."""
    root = entry.holder_worktree_root
    unit = ""
    try:
        row = staff.local_snapshot().by_worktree(remote.local_machine(), root)
        unit = row.name if row is not None else ""
    except (OSError, ValueError):
        pass
    if not unit:
        # A worktree of the model is at <worktree root>/<repo>/<unit>/<short name>.
        try:
            parts = root.relative_to(copy_record.worktree_root()).parts
        except (OSError, ValueError):
            parts = ()
        unit = parts[1] if len(parts) == 3 else ""
    facts = f"branch {entry.holder_branch.removeprefix('refs/heads/')}, reservation {entry.reservation_id}"
    return f"unit {unit} ({facts})" if unit else f"{root} ({facts})"


def held_by(names: Iterable[str]) -> str:
    return "held by " + " and ".join(names)


def held_paths(paths: Iterable[str], entries: Sequence[berth_board.Reservation]) -> list[tuple[tuple[str, ...], str]]:
    """Group the paths that block other work by their holders. Omit a path that no entry blocks."""
    groups: dict[tuple[berth_board.Reservation, ...], list[str]] = {}
    for path in paths:
        if blocking := tuple(entry for entry in entries if entry.blocks_foreign(path)):
            groups.setdefault(blocking, []).append(path)
    return [(tuple(found), held_by(map(holder_name, blocking))) for blocking, found in groups.items()]


def default_orders(root: Path, scopes: list[str], *, answered: tuple[str, ...], after: tuple[str, ...]) -> list[DefaultOrder]:
    """Name the paths of each holder. A holder with no such path on the board gets all the checked paths."""
    if not answered and not after:
        return []
    board = berth_board.read_board(root)
    entries = {entry.reservation_id: entry for entry in board.reservations()} if isinstance(board, berth_board.Board) else {}
    orders: list[DefaultOrder] = []
    for recorded, holders in ((RecordedOrder.FIRST_READY, answered), (RecordedOrder.AFTER_HOLDERS, after)):
        blocking = [entries[holder] for holder in holders
                    if holder in entries and any(map(entries[holder].blocks_foreign, scopes))]
        orders += [DefaultOrder(paths, names, recorded) for paths, names in held_paths(scopes, blocking)]
        found = {entry.reservation_id for entry in blocking}
        if others := [holder_name(entries[holder]) if holder in entries else f"reservation {holder}"
                      for holder in holders if holder not in found]:
            orders.append(DefaultOrder(tuple(scopes), held_by(others), recorded))
    return orders


def default_order_notice(orders: Sequence[DefaultOrder],
                         next_step: str = "Continue your work. Tell your unit director.") -> str:
    """Name the paths, the holders and each recorded order; "" without an order."""
    sentences: list[str] = []
    for recorded in RecordedOrder:
        if found := [f"{', '.join(order.paths)}: {order.holders}." for order in orders if order.recorded is recorded]:
            sentences += ["Another unit also holds these files.", *found, recorded.value]
    return " ".join([*sentences, next_step]).rstrip() if sentences else ""
