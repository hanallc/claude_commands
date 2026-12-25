"""The immutable backup of the List stores for one stop, and its restore."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TypedDict, cast

from scripts.lib.atomic_file import sync_folder, temporary_target, write_bytes_atomic, write_text_atomic
from scripts.lib.showrunner_state import state_root
from scripts.list_stop import admission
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


class _Checksums(TypedDict):
    """The files that the change named, and the entries of each store and of each named file."""
    files: list[str]
    stores: dict[str, Entries]


class BackupFault(ValueError):
    """The backup and its checksums, or the restored stores and the backup, are not the same."""


def entry(path: Path) -> Entry:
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
    entries: Entries = {SELF: entry(store.path)}
    if store.path.is_file():
        return entries
    for current, folders, files in os.walk(store.path):
        place = PurePosixPath(Path(current).relative_to(store.path).as_posix())
        folders[:] = [name for name in folders if not store.leaves_out(place / name)]
        for name in (*folders, *files):
            path = Path(current) / name
            if not store.holds(place / name) or path.is_socket() or path.is_fifo():
                continue
            entries[str(place / name)] = entry(path)
    return entries


def _copied(store: Store, folder: Path) -> Store:
    return replace(store, path=folder / store.name)


def _named(files: Sequence[Path]) -> tuple[Store, ...]:
    return tuple(Store(f"file.{number}", path) for number, path in enumerate(files))


def back_up(stores: tuple[Store, ...], folder: Path, files: Sequence[Path] = ()) -> None:
    """Copy each store and each named file, prove the copy with checksums, and make it read only."""
    if wrong := [str(path) for path in files if not path.is_absolute() or path.is_dir()]:
        raise BackupFault(f"name each file by its absolute path: {', '.join(wrong)}")
    folder.mkdir(parents=True)
    saved: dict[str, Entries] = {}
    for store in (*stores, *_named(files)):
        saved[store.name] = scan(store)
        if saved[store.name]:
            copy_store(store, folder / store.name)
        _check(store.name, saved[store.name], scan(_copied(store, folder)))
    checksums: _Checksums = {"files": [str(path) for path in files], "stores": saved}
    write_text_atomic(folder / CHECKSUMS, json.dumps(checksums, indent=0, sort_keys=True) + "\n")
    for current, _, names in os.walk(folder, topdown=False):
        for name in names:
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


TEMPORARY_NOTICE = "Temporary file: "


def _temporary_files(stores: tuple[Store, ...]) -> set[Path]:
    """Select the target of each temporary file, even when the store excludes the temporary name."""
    found: set[Path] = set()
    single = {state_root() / admission.STATE_FILE}
    for store in stores:
        if not store.path.is_dir():
            single.add(store.path)
            continue
        for current, folders, names in os.walk(store.path):
            place = PurePosixPath(Path(current).relative_to(store.path).as_posix())
            folders[:] = [name for name in folders if not store.leaves_out(place / name)]
            for name in names:
                target = temporary_target(name)
                if target and store.holds(place / target):
                    found.add(Path(current) / name)
    for parent in {path.parent for path in single}:
        for path in parent.glob(".*.tmp"):
            target = temporary_target(path.name)
            if target and parent / target in single and path.is_file():
                found.add(path)
    return found


def _checksums(folder: Path) -> _Checksums:
    return cast(_Checksums, json.loads((folder / CHECKSUMS).read_text(encoding="utf-8")))


def named_files(folder: Path) -> tuple[Path, ...]:
    """Give each file that the change named at the backup."""
    return tuple(Path(path) for path in _checksums(folder)["files"])


def restore(stores: tuple[Store, ...], folder: Path) -> None:
    """Give each store and each named file the content of the backup. A named file that was absent goes away.

    An interrupted restore can run again from its start.
    """
    saved = _checksums(folder)["stores"]
    stores = (*stores, *_named(named_files(folder)))
    if set(saved) != {store.name for store in stores}:
        raise BackupFault("the backup holds other stores than the config")
    for store in stores:
        _check(store.name, saved[store.name], scan(_copied(store, folder)))
    for store in stores:
        _restore_store(store, saved[store.name], folder / store.name)
        _check(store.name, saved[store.name], scan(store))
    for path in sorted(_temporary_files(stores)):
        print(f"{TEMPORARY_NOTICE}{path}")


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


def size(folder: Path) -> int:
    """Count the bytes of the files of a backup."""
    return sum((Path(current) / name).lstat().st_size for current, _, names in os.walk(folder) for name in names)


def remove(folder: Path) -> None:
    """Remove a backup that no recovery needs. Only a test or a proof calls this, for its own backup."""
    for current, _, _ in os.walk(folder):
        Path(current).chmod(0o700)
    shutil.rmtree(folder)
