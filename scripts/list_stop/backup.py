"""The immutable backup of the List stores for one stop, and its restore."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TypedDict, cast

from scripts.lib.atomic_file import sync_folder, write_bytes_atomic, write_text_atomic
from scripts.list_copy.box import copy_store
from scripts.list_copy.manifest import Store

CHECKSUMS = "checksums.json"
# The entry of a store that is one file, and of the store folder itself.
SELF = "."


class Entry(TypedDict):
    """One path of a store: a folder, a link with its target, or a file with its checksum."""
    kind: str
    content: str
    mode: int


type Entries = dict[str, Entry]


class BackupFault(ValueError):
    """The backup and its checksums, or the restored stores and the backup, are not the same."""


def _entry(path: Path) -> Entry:
    status = path.lstat()
    if stat.S_ISLNK(status.st_mode):
        return {"kind": "link", "content": os.readlink(path), "mode": 0}
    mode = stat.S_IMODE(status.st_mode)
    if stat.S_ISDIR(status.st_mode):
        return {"kind": "folder", "content": "", "mode": mode}
    with path.open("rb") as stream:
        return {"kind": "file", "content": hashlib.file_digest(stream, "sha256").hexdigest(), "mode": mode}


def scan(store: Store) -> Entries:
    """Read each path of a store that the backup holds. An absent store has no entry."""
    if not store.path.exists():
        return {}
    entries: Entries = {SELF: _entry(store.path)}
    if store.path.is_file():
        return entries
    for current, folders, files in os.walk(store.path):
        place = PurePosixPath(Path(current).relative_to(store.path).as_posix())
        folders[:] = [name for name in folders if not store.leaves_out(place / name)]
        for name in (*folders, *files):
            path = Path(current) / name
            if not store.holds(place / name) or path.is_socket() or path.is_fifo():
                continue
            entries[str(place / name)] = _entry(path)
    return entries


def _copied(store: Store, folder: Path) -> Store:
    return replace(store, path=folder / store.name)


def back_up(stores: tuple[Store, ...], folder: Path) -> None:
    """Copy each store, prove the copy with checksums, and make it read only."""
    folder.mkdir(parents=True)
    saved: dict[str, Entries] = {}
    for store in stores:
        saved[store.name] = scan(store)
        if saved[store.name]:
            copy_store(store, folder / store.name)
        _check(store.name, saved[store.name], scan(_copied(store, folder)))
    write_text_atomic(folder / CHECKSUMS, json.dumps(saved, indent=0, sort_keys=True) + "\n")
    for current, _, files in os.walk(folder, topdown=False):
        for name in files:
            path = Path(current) / name
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
        Path(current).chmod(0o500)
    sync_folder(folder.parent)


def _check(name: str, wanted: Entries, found: Entries) -> None:
    """Compare two reads of a store. The backup files are read only, so the write bits of its modes do not count."""
    def content(entries: Entries) -> dict[str, tuple[str, str]]:
        return {path: (entry["kind"], entry["content"]) for path, entry in entries.items()}
    left, right = content(wanted), content(found)
    changed = sorted(path for path in left.keys() | right.keys() if left.get(path) != right.get(path))
    if changed:
        raise BackupFault(f"store {name} is different at {len(changed)} paths, first {changed[0]}")


def restore(stores: tuple[Store, ...], folder: Path) -> None:
    """Give each store the content of the backup. An interrupted restore can run again from its start."""
    saved = cast(dict[str, Entries], json.loads((folder / CHECKSUMS).read_text(encoding="utf-8")))
    if set(saved) != {store.name for store in stores}:
        raise BackupFault("the backup holds other stores than the config")
    for store in stores:
        _check(store.name, saved[store.name], scan(_copied(store, folder)))
    for store in stores:
        _restore_store(store, saved[store.name], folder / store.name)
        _check(store.name, saved[store.name], scan(store))


def _restore_store(store: Store, wanted: Entries, copy: Path) -> None:
    found = scan(store)
    # A folder comes after its content in this order.
    for name in sorted(found, reverse=True):
        if name not in wanted or wanted[name]["kind"] != found[name]["kind"]:
            path = store.path / name
            if found[name]["kind"] == "folder":
                # The folder can hold paths that the backup leaves out, such as a lock file of a new record.
                shutil.rmtree(path)
            else:
                path.unlink()
            del found[name]
    for name in sorted(wanted):
        entry, path = wanted[name], store.path / name
        if found.get(name) == entry:
            continue
        if entry["kind"] == "folder":
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(entry["mode"])
        elif entry["kind"] == "link":
            path.unlink(missing_ok=True)
            path.symlink_to(entry["content"])
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(path, (copy / name).read_bytes(), mode=entry["mode"])


def remove(folder: Path) -> None:
    """Remove a backup that no recovery needs."""
    for current, _, _ in os.walk(folder):
        Path(current).chmod(0o700)
    shutil.rmtree(folder)
