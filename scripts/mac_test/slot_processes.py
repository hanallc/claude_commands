"""Select Linux processes that still use a build slot."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
import json
import os
from pathlib import Path
import re
import sys
from typing import NotRequired, TypedDict, cast

from scripts.lib import process_stat
from scripts.lib.boot_identity import boot_identity
from scripts.lib.proc_text import read_proc_text


PROC_ROOT = Path('/proc')


class SlotBoot(Enum):
    CURRENT = 'current'
    PREVIOUS = 'previous'
    LEGACY = 'legacy'


def slot_boot(lease: SlotRun, current_boot: str, *, require_boot_identity: bool = False) -> SlotBoot:
    """Keep unconfirmed AWS ownership separate from a confirmed earlier boot."""
    if 'boot_id' not in lease:
        if require_boot_identity:
            raise SlotProcessesUnresolved('retained marker has no boot identity')
        return SlotBoot.LEGACY
    identity = lease['boot_id']
    if not identity:
        raise ValueError('invalid slot boot identity')
    return SlotBoot.CURRENT if identity == current_boot else SlotBoot.PREVIOUS


class SlotRun(TypedDict):
    """A process group that owns one slot until every process ends."""

    pid: int
    start_time: int
    process_group: int
    token: str
    boot_id: NotRequired[str]


@dataclass(frozen=True)
class UnmarkedSlot:
    """The slot has no process marker."""


def read_slot_run(marker: Path) -> SlotRun | UnmarkedSlot:
    if not marker.exists():
        return UnmarkedSlot()
    raw = cast(object, json.loads(marker.read_text()))
    if not isinstance(raw, dict):
        raise ValueError('invalid slot process marker')
    fields = cast(dict[str, object], raw)
    for key in ('pid', 'start_time', 'process_group'):
        if type(fields.get(key)) is not int or cast(int, fields[key]) < 1:
            raise ValueError('invalid slot process identity')
    if not isinstance(fields.get('token'), str) or not fields['token']:
        raise ValueError('invalid slot process token')
    lease: SlotRun = {'pid': cast(int, fields['pid']), 'start_time': cast(int, fields['start_time']),
                      'process_group': cast(int, fields['process_group']), 'token': cast(str, fields['token'])}
    if 'boot_id' in fields:
        identity = fields['boot_id']
        if not isinstance(identity, str) or not identity:
            raise ValueError('invalid slot boot identity')
        lease['boot_id'] = identity
    return lease


@dataclass(frozen=True)
class SlotProcessSelection:
    """Confirmed slot processes and evidence that prevents release."""

    pids: tuple[int, ...]
    unresolved: bool


class SlotProcessesUnresolved(RuntimeError):
    """Process evidence cannot confirm that the slot has ended."""


SLOT_PROCESSES_UNRESOLVED = 3


@dataclass(frozen=True)
class ProcessIdentity:
    """Public process fields that remain readable for non-dumpable processes."""

    real_uid: int
    parent: int
    group: int
    start_time: int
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
    return ProcessIdentity(uid, int(fields[1]), int(fields[2]), int(fields[19]), fields[0])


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
        raise SlotProcessesUnresolved(f'process {process.name} has an incomplete file inventory') from error


@contextmanager
def read_slot_evidence(pid: int, unavailable: set[int], *, clearance: bool) -> Generator[None, None, None]:
    try:
        yield
    except PermissionError:
        unavailable.add(pid)
    except (FileNotFoundError, ProcessLookupError):
        if clearance:
            raise
        unavailable.add(pid)


def select_slot_processes(mirror: Path, proc_root: Path = PROC_ROOT, *,
                          require_boot_identity: bool = False,
                          include_open_files: bool = False) -> SlotProcessSelection:
    """Read each ownership source independently before deciding uncertainty."""
    skipped: set[int] = set()
    try:
        return _select_slot_processes(mirror, proc_root, skipped,
                                      require_boot_identity=require_boot_identity, include_open_files=include_open_files)
    finally:
        if include_open_files:
            print(f'Linux clearance scan skipped {len(skipped)} processes', file=sys.stderr)


def _select_slot_processes(mirror: Path, proc_root: Path, skipped: set[int], *,
                           require_boot_identity: bool, include_open_files: bool) -> SlotProcessSelection:
    identities = check_open_checkout_files(mirror, proc_root, skipped) if include_open_files else {}
    lease = read_slot_run(mirror / '.linux-run.json')
    if not isinstance(lease, UnmarkedSlot):
        current_boot = boot_identity(proc_root) if 'boot_id' in lease or require_boot_identity else ''
        if slot_boot(lease, current_boot, require_boot_identity=require_boot_identity) is SlotBoot.PREVIOUS:
            return SlotProcessSelection((), False)
    selected: set[int] = set()
    parents: dict[int, int] = {}
    uncertain: set[int] = set()
    unavailable = skipped if include_open_files else set[int]()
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
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                if not isinstance(lease, UnmarkedSlot):
                    uncertain.add(pid)
    # The checking process and its ancestors cannot be leftovers of a lost run.
    checking_chain: set[int] = set()
    ancestor = own_pid
    while ancestor in identities and ancestor not in checking_chain:
        checking_chain.add(ancestor)
        ancestor = identities[ancestor].parent
    for pid, identity in identities.items():
        if identity.real_uid != own_uid or identity.state in ('Z', 'X'):
            continue
        if not isinstance(lease, UnmarkedSlot):
            if pid == lease['pid']:
                if (identity.start_time != lease['start_time']
                        or identity.group != lease['process_group']):
                    raise ValueError('slot process identity changed')
                selected.add(pid)
                parents[pid] = identity.parent
                continue
            if identity.start_time < lease['start_time']:
                continue
        if pid in checking_chain:
            continue
        # Slot children keep their user; only an orphan can acquire a root parent (PID 1).
        parent = identities.get(identity.parent)
        if identity.parent != 1 and parent is not None and parent.real_uid != own_uid:
            continue
        parents[pid] = identity.parent
        process = proc_root / str(pid)
        try:
            command: list[bytes] = []
            with read_slot_evidence(pid, unavailable, clearance=include_open_files):
                command = (process / 'cmdline').read_bytes().split(b'\0')
            runner = any(word.endswith(b'/linux_runner.py') for word in command)
            if runner and b'--mirror' in command:
                index = command.index(b'--mirror') + 1
                if index < len(command):
                    path = Path(os.fsdecode(command[index]))
                    invocation_root = path if path.is_absolute() else Path.home() / path
                    if invocation_root.resolve() == root:
                        selected.add(pid)
            if not isinstance(lease, UnmarkedSlot):
                with read_slot_evidence(pid, unavailable, clearance=include_open_files):
                    environment = (process / 'environ').read_bytes().split(b'\0')
                    token = f"BUILD_TARGET_RUN_TOKEN={lease['token']}".encode()
                    if token in environment:
                        selected.add(pid)
            with read_slot_evidence(pid, unavailable, clearance=include_open_files):
                link = process / 'cwd'
                cwd = (Path(os.readlink(link).removesuffix(' (deleted)')) if include_open_files
                       else link.resolve(strict=True))
                if cwd.is_relative_to(root):
                    selected.add(pid)
        except (FileNotFoundError, ProcessLookupError) as error:
            confirm_clearance_process_exit(process, error)
            skipped.add(pid)
            selected.discard(pid)
            del parents[pid]
            continue
        if not include_open_files and pid in unavailable and pid not in selected and not isinstance(lease, UnmarkedSlot):
            # Ownership selection checks for exit before it reports uncertainty.
            try:
                if process_stat.process_fields(pid, proc_root)[0] in ('Z', 'X'):
                    continue
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                pass
            uncertain.add(pid)
    # A parent chain proves ownership even when a child hides its environment.
    changed = True
    while changed:
        children = {pid for pid, parent in parents.items() if parent in selected}
        changed = not children.issubset(selected)
        selected.update(children)
    uncertain.difference_update(selected)
    selected.discard(own_pid)
    return SlotProcessSelection(tuple(sorted(selected)), bool(uncertain))


def slot_processes(mirror: Path, proc_root: Path = PROC_ROOT, *,
                   require_boot_identity: bool = False,
                   include_open_files: bool = False) -> tuple[int, ...]:
    """Return only confirmed processes, or refuse uncertain cleanup."""
    selection = select_slot_processes(mirror, proc_root, require_boot_identity=require_boot_identity,
                                      include_open_files=include_open_files)
    if selection.unresolved:
        raise SlotProcessesUnresolved('slot process ownership remains unresolved')
    if not selection.pids:
        (mirror / '.linux-run.json').unlink(missing_ok=True)
    return selection.pids


def check_process_open_files(descriptors: Sequence[Path], checkout: Path) -> None:
    for fd in descriptors:
        try:
            link = os.readlink(fd)
        except FileNotFoundError:
            # The kernel gives ENOENT only for a descriptor that is closed now or a process that has exited.
            continue
        target = Path(link.removesuffix(' (deleted)'))
        if target.is_absolute() and target.is_relative_to(checkout):
            raise SlotProcessesUnresolved('a process has a checkout file open')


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


def print_slot_processes(mirror: Path, *, require_boot_identity: bool = False, include_open_files: bool = False) -> int:
    """Report the result of the external selection."""
    try:
        pids = slot_processes(mirror, PROC_ROOT, require_boot_identity=require_boot_identity,
                              include_open_files=include_open_files)
    except SlotProcessesUnresolved as error:
        if include_open_files:
            print(error, file=sys.stderr)
        return SLOT_PROCESSES_UNRESOLVED
    except (OSError, ValueError, IndexError) as error:
        if include_open_files:
            print(error, file=sys.stderr)
        return 1
    if pids:
        print(*pids, sep='\n')
    return 0


def slot_selector_program(*, require_boot_identity: bool, include_open_files: bool) -> str:
    return (
        "import sys; from pathlib import Path; "
        "from scripts.mac_test.slot_processes import print_slot_processes; "
        f"sys.exit(print_slot_processes(Path(sys.argv[1]), require_boot_identity={require_boot_identity!r}, "
        f"include_open_files={include_open_files!r}))"
    )
