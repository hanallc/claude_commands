"""Keep the order of each owner's queue of List items (List 1103).

The item records hold the Queued state. This file holds only the order, one list for each owner.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import exclusive
from scripts.production import record_store, staff

QUEUE_FILE = "queue.json"


def path(owner: staff.StaffId) -> Path:
    """The owner's queue order file, beside the owner's List folder."""
    if not owner or Path(owner).name != owner or owner in (".", ".."):
        raise ValueError("invalid owner staff id")
    return record_store.state_root() / owner / QUEUE_FILE


def read(owner: staff.StaffId) -> tuple[str, ...]:
    """Read the item ids in queue order. A missing file is an empty queue."""
    try:
        raw = cast(object, json.loads(path(owner).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return ()
    items = cast(dict[str, object], raw).get("items") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not all(isinstance(entry, str) for entry in cast(list[object], items)):
        raise ValueError(f"{path(owner)}: the queue order must be a list of item ids")
    return tuple(cast(list[str], items))


@contextmanager
def locked(owner: staff.StaffId) -> Generator[None]:
    """Hold the owner's queue lock for one read and write of the order."""
    target = path(owner)
    target.parent.mkdir(parents=True, exist_ok=True)
    with exclusive(target.with_name(QUEUE_FILE + ".lock")):
        yield


def write(owner: staff.StaffId, items: tuple[str, ...]) -> None:
    """Write the order. Call it under locked(owner)."""
    write_text_atomic(path(owner), json.dumps({"items": list(dict.fromkeys(items))}, indent=1) + "\n")


def placed(order: tuple[str, ...], identity: str, *, top: bool) -> tuple[str, ...]:
    """Put the item at the top or the bottom of the order."""
    rest = tuple(entry for entry in order if entry != identity)
    return (identity, *rest) if top else (*rest, identity)


def on_top(order: tuple[str, ...], identities: tuple[str, ...]) -> tuple[str, ...]:
    """Put the selected items first in the given order."""
    return tuple(dict.fromkeys((*identities, *order)))


def before(order: tuple[str, ...], identity: str, target: str) -> tuple[str, ...]:
    """Put the item just before the target item."""
    rest = [entry for entry in order if entry != identity]
    if target not in rest:
        raise ValueError(f"{target} is not in this queue")
    rest.insert(rest.index(target), identity)
    return tuple(rest)
