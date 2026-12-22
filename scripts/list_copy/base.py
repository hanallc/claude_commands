"""Keep a private copy of the shared stores until the last run releases it."""

import fcntl
import json
import re
import secrets
import shutil
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.lib.atomic_file import write_locked_atomic
from scripts.lib.file_lock import LockResult, exclusive, open_lock_file
from scripts.list_copy.manifest import BaseSettings, PrivateStores, Store


@dataclass(frozen=True)
class SharedStore:
    store: Store
    source: Path


@dataclass
class Base:
    path: Path
    started: float
    stores: tuple[Store, ...]
    complete: bool

    def sources(self) -> tuple[SharedStore, ...]:
        return tuple(SharedStore(store, self.path / store.path.relative_to("/")) for store in self.stores)

    @property
    def lock(self) -> Path:
        return self.path.with_suffix(".lock")


def _save(record: Path, bases: list[Base]) -> None:
    rows = [{"path": str(entry.path), "started": entry.started, "complete": entry.complete,
             "stores": [{"name": store.name, "path": str(store.path), "leave_out": store.leave_out,
                         "only": store.only} for store in entry.stores]} for entry in bases]
    write_locked_atomic(record, json.dumps(rows), mode=0o600)


def _patterns(value: object) -> tuple[str, ...]:
    if isinstance(value, list) and all(isinstance(word, str) for word in cast(list[object], value)):
        return tuple(cast(list[str], value))
    raise ValueError("invalid store patterns")


def _fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("invalid object in the base record")
    return cast(dict[str, object], value)


def _store(value: object) -> Store:
    match _fields(value):
        case {"name": str(name), "path": str(path), "leave_out": excluded, "only": only}:
            return Store(name, Path(path), _patterns(excluded), _patterns(only))
        case _:
            raise ValueError("invalid store in the base record")


def _read(record: Path) -> list[Base]:
    try:
        text = record.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    rows = cast(object, json.loads(text))
    if not isinstance(rows, list):
        raise ValueError(f"{record}: expected a list of bases")
    bases: list[Base] = []
    for row in cast(list[object], rows):
        match _fields(row):
            case {"path": str(name), "started": float(started), "complete": bool(complete),
                  "stores": stores} if isinstance(stores, list):
                path = Path(name)
                if path.parent != record.parent or not re.fullmatch(r"base-[0-9a-f]{32}", path.name):
                    raise ValueError(f"{record}: invalid base path {path}")
                members = tuple(_store(store) for store in cast(list[object], stores))
                bases.append(Base(path, started, members, complete))
            case _:
                raise ValueError(f"{record}: invalid base row")
    return bases


def _select(settings: BaseSettings, new_base: bool, copy_store: Callable[[Store, Path], None]) -> Base:
    record = settings.folder / "bases.json"
    bases = _read(record)
    now = time.time()
    available: list[Base] = []
    for entry in bases.copy():
        if (not new_base and entry.complete and entry.stores == settings.stores
                and now - entry.started <= settings.max_age_minutes * 60
                and all(source.source.is_dir() for source in entry.sources())):
            available.append(entry)
            continue
        # Retire the base before deletion. A stop or a busy lock must never make it available again.
        if entry.complete:
            entry.complete = False
            _save(record, bases)
        with exclusive(entry.lock, wait=False) as lock:
            if lock is LockResult.BUSY:
                continue
            if entry.path.exists():
                shutil.rmtree(entry.path)
            entry.lock.unlink()
            bases.remove(entry)
            _save(record, bases)
    if available:
        return available[-1]
    path = settings.folder / f"base-{secrets.token_hex(16)}"
    base = Base(path, time.time(), settings.stores, False)
    bases.append(base)
    _save(record, bases)
    path.mkdir(mode=0o700)
    for source in base.sources():
        copy_store(source.store, source.source)
    base.complete = True
    _save(record, bases)
    return base


@contextmanager
def acquire(settings: BaseSettings | PrivateStores, copy_store: Callable[[Store, Path], None], *,
            new_base: bool = False) -> Generator[tuple[SharedStore, ...]]:
    """Select a base under the folder lock. Keep its shared lock for the full run."""
    if isinstance(settings, PrivateStores):
        yield ()
        return
    for store in settings.stores:
        if not store.path.is_dir():
            raise ValueError(f"shared_copy.stores: {store.name} must be a folder store")
    settings.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings.folder.chmod(0o700)
    with ExitStack() as run:
        with exclusive(settings.folder / "bases.lock"):
            base = _select(settings, new_base, copy_store)
            handle = run.enter_context(open_lock_file(base.lock))
            fcntl.flock(handle, fcntl.LOCK_SH)
        yield base.sources()
