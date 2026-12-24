"""Select Linux processes that still use a checkout."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys

from scripts.lib import process_stat
from scripts.lib.proc_text import read_proc_text


PROC_ROOT = Path('/proc')


class CheckoutProcessesUnresolved(RuntimeError):
    """Process evidence cannot confirm that no process uses the checkout."""


CHECKOUT_PROCESSES_UNRESOLVED = 3


@dataclass(frozen=True)
class ProcessIdentity:
    """Public process fields that remain readable for non-dumpable processes."""

    real_uid: int
    parent: int
    state: str


def process_real_uid(process: Path) -> int:
    # The process name in status can hold any bytes.
    status = read_proc_text(process / 'status')
    uid = re.search(r'^Uid:\s+(\d+)\b', status, re.MULTILINE)
    if uid is None:
        raise ValueError('process real UID is unavailable')
    return int(uid[1])


def read_process_identity(pid: int, proc_root: Path, uid: int) -> ProcessIdentity:
    fields = process_stat.process_fields(pid, proc_root)
    return ProcessIdentity(uid, int(fields[1]), fields[0])


# The kernel sets this stat flag when a process starts to exit, before it closes its files.
PF_EXITING = 0x4


def process_exiting(process: Path) -> bool:
    """The process is gone, a zombie, or past the start of its exit, so it can hold no checkout file."""
    try:
        fields = process_stat.process_fields(int(process.name), process.parent)
    except (FileNotFoundError, ProcessLookupError):
        # A process directory with no stat file is incomplete evidence, not an exit.
        return not process.is_dir()
    return fields[0] in ('Z', 'X') or int(fields[6]) & PF_EXITING != 0


def confirm_clearance_process_exit(process: Path, error: OSError) -> None:
    if not process_exiting(process):
        raise CheckoutProcessesUnresolved(f'process {process.name} has an incomplete file inventory') from error


def checkout_processes(mirror: Path, proc_root: Path = PROC_ROOT, *, include_open_files: bool = False) -> tuple[int, ...]:
    """Return the user's processes that run in the checkout, with their children."""
    skipped: set[int] = set()
    try:
        return _select_checkout_processes(mirror, proc_root, skipped, include_open_files=include_open_files)
    finally:
        if include_open_files:
            print(f'Linux clearance scan skipped {len(skipped)} processes', file=sys.stderr)


def _select_checkout_processes(mirror: Path, proc_root: Path, skipped: set[int], *,
                               include_open_files: bool) -> tuple[int, ...]:
    identities = check_open_checkout_files(mirror, proc_root, skipped) if include_open_files else {}
    selected: set[int] = set()
    parents: dict[int, int] = {}
    root = mirror.resolve()
    own_pid = os.getpid()
    own_uid = os.getuid()
    if not include_open_files:
        for process in proc_root.iterdir():
            if not process.name.isdecimal():
                continue
            pid = int(process.name)
            try:
                identities[pid] = read_process_identity(pid, proc_root, process_real_uid(process))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
    # The checking process and its ancestors cannot be leftovers of a lost run.
    checking_chain: set[int] = set()
    ancestor = own_pid
    while ancestor in identities and ancestor not in checking_chain:
        checking_chain.add(ancestor)
        ancestor = identities[ancestor].parent
    for pid, identity in identities.items():
        if identity.real_uid != own_uid or identity.state in ('Z', 'X') or pid in checking_chain:
            continue
        # Children of a run keep their user; only an orphan can acquire a root parent (PID 1).
        parent = identities.get(identity.parent)
        if identity.parent != 1 and parent is not None and parent.real_uid != own_uid:
            continue
        parents[pid] = identity.parent
        process = proc_root / str(pid)
        link = process / 'cwd'
        try:
            cwd = (Path(os.readlink(link).removesuffix(' (deleted)')) if include_open_files
                   else link.resolve(strict=True))
            if cwd.is_relative_to(root):
                selected.add(pid)
        except PermissionError:
            skipped.add(pid)
        except (FileNotFoundError, ProcessLookupError) as error:
            if include_open_files:
                confirm_clearance_process_exit(process, error)
                skipped.add(pid)
                del parents[pid]
    # A parent chain proves ownership even when a child has a different working folder.
    changed = True
    while changed:
        children = {pid for pid, parent in parents.items() if parent in selected}
        changed = not children.issubset(selected)
        selected.update(children)
    selected.discard(own_pid)
    return tuple(sorted(selected))


def check_process_open_files(descriptors: Sequence[Path], checkout: Path) -> None:
    for fd in descriptors:
        try:
            link = os.readlink(fd)
        except FileNotFoundError:
            # The kernel gives ENOENT only for a descriptor that is closed now or a process that has exited.
            continue
        target = Path(link.removesuffix(' (deleted)'))
        if target.is_absolute() and target.is_relative_to(checkout):
            raise CheckoutProcessesUnresolved('a process has a checkout file open')


def check_open_checkout_files(checkout: Path, proc_root: Path, skipped: set[int]) -> dict[int, ProcessIdentity]:
    """Find checkout use among processes the scanner can read. Skip and count a denied process."""
    root = checkout.resolve()
    identities: dict[int, ProcessIdentity] = {}
    for process in proc_root.iterdir():
        if not process.name.isdecimal():
            continue
        pid = int(process.name)
        try:
            descriptors = tuple((process / 'fd').iterdir())
            uid = process_real_uid(process)
            identity = read_process_identity(pid, proc_root, uid)
            if identity.state in ('Z', 'X'):
                continue
            identities[pid] = identity
            check_process_open_files(descriptors, root)
        except PermissionError:
            skipped.add(pid)
        except (FileNotFoundError, ProcessLookupError) as error:
            confirm_clearance_process_exit(process, error)
            skipped.add(pid)
            _ = identities.pop(pid, None)
    return identities


def print_checkout_processes(mirror: Path, *, include_open_files: bool = False) -> int:
    """Report the result of the external selection."""
    try:
        pids = checkout_processes(mirror, PROC_ROOT, include_open_files=include_open_files)
    except CheckoutProcessesUnresolved as error:
        if include_open_files:
            print(error, file=sys.stderr)
        return CHECKOUT_PROCESSES_UNRESOLVED
    except (OSError, ValueError, IndexError) as error:
        if include_open_files:
            print(error, file=sys.stderr)
        return 1
    if pids:
        print(*pids, sep='\n')
    return 0


def checkout_selector_program(*, include_open_files: bool) -> str:
    return (
        "import sys; from pathlib import Path; "
        "from scripts.mac_test.checkout_processes import print_checkout_processes; "
        f"sys.exit(print_checkout_processes(Path(sys.argv[1]), include_open_files={include_open_files!r}))"
    )
