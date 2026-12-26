"""Publish complete files atomically. Persist them by default."""
from __future__ import annotations

import fcntl
import os
import re
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from enum import Enum, auto
from pathlib import Path
from typing import BinaryIO, TextIO, cast

TEMPORARY_NAME = re.compile(r"\.(?P<target>.+)\.(?P<pid>\d+)\.[^.]+\.tmp", re.DOTALL)


class StagingFile(Enum):
    UNIQUE = auto()
    WRITER_LOCKED = auto()
    WRITER_LOCKED_REBUILDABLE = auto()


@contextmanager
def existing_writer_lock(path: Path) -> Generator[None]:
    """Hold a writer lock if its file exists. Leave a missing path alone."""
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        yield
        return
    with stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def temporary_target(name: str) -> str | None:
    """Return the destination name of an atomic temporary file."""
    match = TEMPORARY_NAME.fullmatch(name)
    return match.group("target") if match is not None else None


def is_staging_file_name(name: str) -> bool:
    """Match unique staging names and the writer-locked name."""
    return TEMPORARY_NAME.fullmatch(name) is not None


def sync_folder(folder: Path) -> None:
    """Persist the folder's directory entries, including a completed replacement."""
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def remove_abandoned_temporary_file(path: Path, writer_pid: int) -> None:
    """Try to remove a staging file after its writer exits."""
    if writer_pid <= 1:
        return
    try:
        os.kill(writer_pid, 0)
    except (ProcessLookupError, OverflowError):
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            print(f"cannot remove abandoned staging file {path}: {error.strerror or error}", file=sys.stderr)
    except PermissionError:
        return


def remove_dead_temporary_files(path: Path) -> None:
    """Remove sibling temporary files whose writing process has ended."""
    folder = path.parent
    with os.scandir(folder) as entries:
        names = [entry.name for entry in entries]
    # Each temporary name of this target has this prefix and the .tmp suffix; the pattern decides each such name.
    prefix = f".{path.name}."
    for name in names:
        if not (name.startswith(prefix) and name.endswith(".tmp")):
            continue
        match = TEMPORARY_NAME.fullmatch(name)
        if match is None or match.group("target") != path.name:
            continue
        remove_abandoned_temporary_file(folder / name, int(match.group("pid")))


@contextmanager
def _flushed_temporary_file(path: Path, content: str | bytes, *, mode: int = 0o600,
                            staging: StagingFile = StagingFile.UNIQUE, make_folder: bool = True) -> Generator[Path]:
    """Keep a complete, private sibling file until publication finishes."""
    if make_folder:
        path.parent.mkdir(parents=True, exist_ok=True)
    if staging in (StagingFile.WRITER_LOCKED, StagingFile.WRITER_LOCKED_REBUILDABLE):
        temporary = path.with_name(f".{path.name}.0.locked.tmp")
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    else:
        remove_dead_temporary_files(path)
        import tempfile  # Loaded here: short commands that only read pay no tempfile import (L643).
        descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.{os.getpid()}.", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
    try:
        with cast(TextIO | BinaryIO, os.fdopen(
                descriptor, "w" if isinstance(content, str) else "wb",
                encoding="utf-8" if isinstance(content, str) else None)) as stream:
            os.fchmod(stream.fileno(), mode)
            if isinstance(content, str):
                _ = cast(TextIO, stream).write(content)
            else:
                _ = cast(BinaryIO, stream).write(content)
            stream.flush()
            if staging is not StagingFile.WRITER_LOCKED_REBUILDABLE:
                os.fsync(stream.fileno())
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


class AtomicPublicationFailed(OSError):
    """Replacement did not happen; the previous destination remains whole."""


class AtomicDurabilityUnconfirmed(OSError):
    """Complete new content is visible, but directory durability is unconfirmed."""


@contextmanager
def prepared_replacement(path: Path, content: str | bytes, *, mode: int) -> Generator[Path]:
    """Prepare and fsync a sibling; the caller owns replace and folder sync.

    The caller supplies the source mode and checks it again before replacement.
    Keep this context outside publication locks: preparation scans stale files,
    writes and syncs content, and exiting removes an unused temporary file.
    """
    with _flushed_temporary_file(path, content, mode=mode) as temporary:
        yield temporary


def write_text_atomic(path: Path, text: str, *, new_file_mode: int | None = None,
                      before_replace: Callable[[], None] | None = None, make_folder: bool = True) -> None:
    """Publish complete text and preserve existing permissions. Use new_file_mode for a new file.

    With make_folder=False, a missing parent folder raises FileNotFoundError.
    """
    _write_atomic(path, text, new_file_mode=new_file_mode, before_replace=before_replace, make_folder=make_folder)


def write_bytes_atomic(path: Path, data: bytes, *, mode: int | None = None,
                       before_replace: Callable[[], None] | None = None) -> None:
    """Publish exact bytes with the same durability guarantees as text publication."""
    _write_atomic(path, data, mode=mode, before_replace=before_replace)


def write_locked_atomic(path: Path, content: str | bytes, *, mode: int | None = None) -> None:
    """Publish under the target's writer lock without scanning sibling files."""
    _write_atomic(path, content, mode=mode, staging=StagingFile.WRITER_LOCKED)


def write_rebuildable_locked_atomic(path: Path, content: str | bytes, *, mode: int) -> None:
    """Replace rebuildable data under the writer lock without a disk flush."""
    _write_atomic(path, content, mode=mode, staging=StagingFile.WRITER_LOCKED_REBUILDABLE)


def _default_permissions(path: Path) -> int:
    """Read kernel-selected permissions from an empty sibling without changing the process umask."""
    import secrets  # Loaded here for the same reason as tempfile above (L643).
    while True:
        probe = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            descriptor = os.open(probe, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            continue
        break
    try:
        probe.unlink()
        return os.fstat(descriptor).st_mode & 0o777
    finally:
        os.close(descriptor)


def _write_atomic(path: Path, content: str | bytes, *, mode: int | None = None,
                  new_file_mode: int | None = None, staging: StagingFile = StagingFile.UNIQUE,
                  before_replace: Callable[[], None] | None = None, make_folder: bool = True) -> None:
    """Own the single replacement boundary for text and binary evidence."""
    replaced = False
    try:
        with _flushed_temporary_file(path, content, mode=mode if mode is not None else 0o600,
                                     staging=staging, make_folder=make_folder) as temporary:
            if mode is None:
                try:
                    mode = path.stat().st_mode
                except FileNotFoundError:
                    mode = new_file_mode if new_file_mode is not None else _default_permissions(path)
            temporary.chmod(mode)
            if before_replace is not None:
                before_replace()
            os.replace(temporary, path)
            replaced = True
            if staging is not StagingFile.WRITER_LOCKED_REBUILDABLE:
                sync_folder(path.parent)
    except OSError as error:
        if not make_folder and isinstance(error, FileNotFoundError) and not path.parent.exists():
            raise
        failure = AtomicDurabilityUnconfirmed if replaced else AtomicPublicationFailed
        state = "new content visible; durability unconfirmed" if replaced else "not replaced; previous content retained"
        raise failure(error.errno, f"{state}: {error}", str(path)) from error


def create_text_atomic(path: Path, text: str) -> bool:
    """Publish private text without replacing a file; return whether it was created."""
    with _flushed_temporary_file(path, text) as temporary:
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        sync_folder(path.parent)
        return True


def atomic_sample(path: Path, value: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        _ = temporary.write_text(value)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
