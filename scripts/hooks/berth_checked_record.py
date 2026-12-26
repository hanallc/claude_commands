"""Keep checked paths and the holders that both hooks named in one session."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Generator, Iterable
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

from scripts.lib import atomic_file

if TYPE_CHECKING:
    from scripts.berth.holders import DefaultOrder, KnownHolders, UncountedHolders

type Released = tuple[int, str]
type Checked = dict[str, int | Released]
type HolderIds = dict[str, set[str]]
type Pending = dict[Path, HolderIds]

CHECKED = 0
CHECKED_HELD = 1


def repository(cwd: str) -> tuple[str, str] | None:
    """Find the worktree root and its git directory above cwd, without a git process."""
    folder = os.path.abspath(cwd)
    while True:
        marker = os.path.join(folder, ".git")
        if os.path.isdir(marker):
            return folder, marker
        if os.path.isfile(marker):
            try:
                with open(marker, encoding="utf-8") as pointer:
                    line = pointer.readline().strip()
            except (OSError, UnicodeError):
                return None
            if not line.startswith("gitdir: "):
                return None
            return folder, os.path.normpath(os.path.join(folder, line.removeprefix("gitdir: ")))
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def record_place(fields: dict[str, object], cwd: str) -> tuple[str, Path] | None:
    session = fields.get("session_id")
    if not isinstance(session, str) or not session or (places := repository(cwd)) is None:
        return None
    root, git_dir = places
    key = hashlib.sha256(session.encode()).hexdigest()[:16]
    return root, Path(git_dir) / f"berth-shell-checked-{key}.json"


def _read(record: Path) -> tuple[Checked, HolderIds]:
    try:
        value = cast(object, json.loads(record.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError, RecursionError):
        return {}, {}
    if isinstance(value, list):
        return {path: CHECKED for path in cast(list[object], value) if isinstance(path, str) and path}, {}
    if not isinstance(value, dict):
        return {}, {}
    data = cast(dict[str, object], value)
    named: HolderIds = {}
    notices = data.pop("", None)
    if isinstance(notices, dict):
        for path, ids in cast(dict[str, object], notices).items():
            if isinstance(ids, list):
                items = cast(list[object], ids)
                if all(isinstance(item, str) and item for item in items):
                    named[path] = set(cast(list[str], items))
    checked: Checked = {}
    for path, state in data.items():
        if type(state) is int and state in (CHECKED, CHECKED_HELD):
            checked[path] = state
        elif isinstance(state, list):
            match cast(list[object], state):
                case [int(time), str(content)]:
                    checked[path] = (time, content)
                case _:
                    pass
    return checked, named


def read(record: Path) -> tuple[Checked, HolderIds]:
    with suppress(OSError):
        return _read(record)
    return {}, {}


@contextmanager
def update(record: Path, *, wait: bool = True, write_checked: bool = False) -> Generator[tuple[Checked, HolderIds]]:
    """Read the latest state under the lock. Keep the checked path write even for an empty check."""
    directory = os.open(record.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked, named = _read(record)
        before = checked.copy(), named.copy()
        yield checked, named
        if write_checked or before != (checked, named):
            data: dict[str, object] = dict(checked)
            if named:
                data[""] = {path: sorted(ids) for path, ids in named.items()}
            atomic_file.write_text_atomic(record, json.dumps(data, sort_keys=True))
    finally:
        os.close(directory)


def remember(pending: Pending) -> None:
    """Save only the holders of a notice that the hook sent. A failed write permits another notice."""
    for record, additions in pending.items():
        if not additions:
            continue
        with suppress(Exception), update(record, wait=False) as state:
            named = state[1]
            for path, ids in additions.items():
                named[path] = named.get(path, set[str]()) | ids


def new_groups(paths: tuple[str, ...], holders: KnownHolders | UncountedHolders, named: HolderIds,
               additions: HolderIds, current: HolderIds) -> Generator[tuple[tuple[str, ...], KnownHolders | UncountedHolders]]:
    """Group paths with the same new holders. Keep the full text when the board gives no IDs."""
    from scripts.berth.holders import KnownHolders

    groups: dict[KnownHolders | UncountedHolders, list[str]] = {}
    for path in paths:
        ids = set(holders.ids) if isinstance(holders, KnownHolders) else current.get(path, set[str]())
        visible = holders
        if ids:
            fresh = ids - named.get(path, set[str]())
            if not fresh:
                continue
            additions.setdefault(path, set[str]()).update(fresh)
            if isinstance(holders, KnownHolders) and fresh != ids:
                visible = KnownHolders(tuple(name for key, name in zip(holders.ids, holders.names) if key in fresh),
                                       tuple(key for key in holders.ids if key in fresh), holders.confirmed)
        groups.setdefault(visible, []).append(path)
    for visible, group in groups.items():
        yield tuple(group), visible


def new_orders(fields: dict[str, object], orders: Iterable[DefaultOrder], pending: Pending) -> list[DefaultOrder]:
    by_root: dict[Path, list[DefaultOrder]] = {}
    for order in orders:
        by_root.setdefault(order.root, []).append(order)
    result: list[DefaultOrder] = []
    for root, local in by_root.items():
        if (place := record_place(fields, str(root))) is None:
            result.extend(local)
            continue
        record = place[1]
        named = read(record)[1]
        additions = pending.setdefault(record, {})
        for order in local:
            for paths, holders in new_groups(order.paths, order.holders, named, additions, {}):
                result.append(replace(order, paths=paths, holders=holders))
    return result
