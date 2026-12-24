"""Lock the account stack and the controller work of each AWS folder."""
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
from pathlib import Path

from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.lib import file_lock
from scripts.lib.file_lock import LockResult


LEDGER_WRITER_PROTOCOL = 3
LEDGER_MIGRATION_PENDING = 'cost-ledger-migration.pending'
_WRITERS_LOCK = 'cost-ledger-writers.lock'
_MIGRATION_LOCK = 'cost-ledger-migration.lock'
_writer_folders: ContextVar[frozenset[Path]] = ContextVar('aws_ledger_writer_folders', default=frozenset())


class LedgerWriterFenced(ValueError):
    """The account migration has fenced new writes."""


@contextmanager
def ledger_writer(directory: Path) -> Generator[None]:
    """Let an active writer finish while migration drains the account."""
    folder = directory.resolve()
    active = _writer_folders.get()
    if folder in active:
        yield
        return
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / _WRITERS_LOCK
    # A program that inherits the lock is a writer that the migration waits for.
    inherited = file_lock.inherits(path)
    with file_lock.open_lock_file(path) as lock, file_lock.recorded(lock.fileno(), path):
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LedgerWriterFenced('The AWS ledger migration is in progress') from None
        if not inherited and (folder / LEDGER_MIGRATION_PENDING).exists():
            raise LedgerWriterFenced('The AWS ledger migration has fenced writers')
        token = _writer_folders.set(active | {folder})
        try:
            yield
        finally:
            _writer_folders.reset(token)


@contextmanager
def ledger_migration_fence(directory: Path) -> Generator[Path]:
    """Fence new writers and wait for each active writer to release its lock."""
    if directory.resolve() in _writer_folders.get():
        raise LedgerWriterFenced('An active writer cannot migrate its account')
    with (directory / _MIGRATION_LOCK).open('a') as intent:
        try:
            fcntl.flock(intent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LedgerWriterFenced('Another AWS ledger migration is in progress') from None
        pending = directory / LEDGER_MIGRATION_PENDING
        if not pending.exists():
            write_text_atomic(pending, 'AWS ledger migration in progress\n', new_file_mode=0o600)
        with (directory / _WRITERS_LOCK).open('a') as writers:
            fcntl.flock(writers, fcntl.LOCK_EX)
            yield pending


def release_ledger_migration_fence(pending: Path) -> None:
    pending.unlink()
    sync_folder(pending.parent)


@contextmanager
def account_stack_lock(directory: Path, *, shared: bool = False) -> Generator[LockResult]:
    """Take the account stack lock without waiting."""
    gate = directory / 'gate-up'
    gate.mkdir(parents=True, exist_ok=True)
    path = gate / 'controller.lock'
    with file_lock.open_lock_file(path) as lock, file_lock.recorded(lock.fileno(), path):
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            yield LockResult.BUSY
            return
        yield LockResult.ACQUIRED


@contextmanager
def control_lock(directory: Path, *, existing: bool = False) -> Generator[None, None, None]:
    if not existing:
        directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'controller.lock'
    if existing and not path.exists():
        raise FileNotFoundError(path)
    with file_lock.open_lock_file(path) as lock, file_lock.recorded(lock.fileno(), path):
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
