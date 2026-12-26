"""Keep a private copy of the shared stores until the last run releases it."""

import fcntl
import json
import re
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

from scripts.lib.file_lock import LockAvailability, exclusive, probe_existing_exclusive, wait_limit
from scripts.list_copy.manifest import BaseSettings, PrivateStores, Store


@dataclass(frozen=True)
class SharedStore:
    store: Store
    source: Path


@dataclass(frozen=True)
class Base:
    path: Path
    started: float
    stores: tuple[Store, ...]

    def sources(self) -> tuple[SharedStore, ...]:
        return tuple(SharedStore(store, self.path / store.path.relative_to("/")) for store in self.stores)

    @property
    def lock(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def release(self, handle: TextIO) -> None:
        """Only the last holder removes the base. The caller holds bases.lock."""
        with handle:
            if _take_exclusive(handle):
                remove_locked(self.path)


def _take_exclusive(handle: TextIO) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def remove_locked(path: Path) -> None:
    """The caller holds bases.lock and the exclusive lock of this base."""
    if path.exists():
        shutil.rmtree(path)
    path.with_name(path.name + ".lock").unlink()


def is_base(path: Path) -> bool:
    return bool(re.fullmatch(r"base-[0-9a-f]{32}", path.name)) and not path.is_symlink() and path.is_dir()


@contextmanager
def lock_free_base(path: Path, seconds: float) -> Generator[None]:
    """Test one base under the folder lock. Never create a missing lock file."""
    folder_lock = path.parent / "bases.lock"
    if not stat.S_ISREG(folder_lock.lstat().st_mode):
        raise OSError(f"{folder_lock} is not a regular file")
    with wait_limit(seconds), exclusive(folder_lock):
        if not is_base(path):
            raise OSError(f"{path} is no longer a base folder")
        record = path.with_name(path.name + ".lock")
        if not stat.S_ISREG(record.lstat().st_mode):
            raise OSError(f"{record} is not a regular file")
        with record.open("r", encoding="utf-8") as handle:
            _ = handle.buffer.read(1)
            if not _take_exclusive(handle):
                raise OSError("a run holds the base lock")
            yield


def _available(settings: BaseSettings, stores: list[dict[str, object]], new_base: bool) -> Generator[Base]:
    now = time.time()
    for path in settings.folder.glob("base-*"):
        if path.is_symlink() or not path.is_dir():
            continue
        record = path.with_name(path.name + ".lock")
        try:
            if probe_existing_exclusive(record) is LockAvailability.AVAILABLE:
                size = sum(file.lstat().st_size for file in path.rglob("*") if not file.is_dir())
                print(f"Left base: {path} ({size} bytes)", file=sys.stderr)
                continue
            data = cast(object, json.loads(record.read_text(encoding="utf-8")))
            if not isinstance(data, dict):
                raise ValueError("invalid base record")
            fields = cast(dict[str, object], data)
            started = fields["started"]
            if not isinstance(started, (float, int)) or not isinstance(fields["stores"], list):
                raise ValueError("invalid base record")
            if not new_base and fields["stores"] == stores and 0 <= now - started <= settings.max_age_minutes * 60:
                yield Base(path, started, settings.stores)
        except (OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
            print(f"Cannot read {record}: {error}", file=sys.stderr)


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
    lock = settings.folder / "bases.lock"
    stores: list[dict[str, object]] = [
        {"name": store.name, "path": str(store.path), "leave_out": list(store.leave_out), "only": list(store.only)}
        for store in settings.stores]
    with ExitStack() as run:
        with exclusive(lock):
            base = max(_available(settings, stores, new_base), key=lambda entry: entry.started, default=None)
            if base is None:
                base = Base(settings.folder / f"base-{secrets.token_hex(16)}", time.time(), settings.stores)
                handle = run.enter_context(base.lock.open("x", encoding="utf-8"))
                try:
                    json.dump({"started": base.started, "stores": stores}, handle)
                    handle.flush()
                    fcntl.flock(handle, fcntl.LOCK_SH)
                    base.path.mkdir(mode=0o700)
                except BaseException:
                    base.lock.unlink()
                    raise
                try:
                    for source in base.sources():
                        copy_store(source.store, source.source)
                except BaseException:
                    base.release(handle)
                    raise
            else:
                handle = run.enter_context(base.lock.open("r+", encoding="utf-8"))
                fcntl.flock(handle, fcntl.LOCK_SH)
        try:
            yield base.sources()
        finally:
            with exclusive(lock):
                base.release(handle)
