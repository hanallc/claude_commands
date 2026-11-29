"""Release the exact suite folder of one ended Linux gate process."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import Enum
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
from typing import NoReturn, cast, final

from scripts.buildlog import store
from scripts.lib import build_folder_lock, build_folders, cancellation
from scripts.lib.boot_identity import boot_identity
from scripts.lib.build_folders import CheckedRemovalTree, GateSuiteLease, HeldFolderRemovalLease
from scripts.lib.process_start import Gone, Started, Unreadable, Zombie, proc_table_start


PROC = Path("/proc")
_CHILD = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
          + "from scripts.production.gate_folder_helper import serve_parent; serve_parent(*sys.argv[1:])")


class CleanupOutcome(Enum):
    REMOVED = "removed"
    ABSENT = "absent"
    KEPT = "kept"


@dataclass(frozen=True)
class CleanupResult:
    outcome: CleanupOutcome
    reason: str = ""


class CleanupKept(RuntimeError):
    """Keep the folder because removal could not be proved safe."""


@final
class FolderInUse(Exception):
    """One exact process uses the folder."""

    def __init__(self, pid: int, start: Started | Zombie) -> None:
        super().__init__(f"process {pid} uses the suite folder")
        self.pid = pid
        self.start = start


class NoGateFolderHelper(Enum):
    START_SKIPPED = "the gate did not start a folder helper"


def _journal(path: Path, result: CleanupResult) -> None:
    now = time.time()
    host = store.host_name()
    store.append_line(store.host_file(host, now), {
        "kind": "gate_folder_cleanup", "host": host, "at": store.utc_iso(now),
        "path": str(path), "outcome": result.outcome.value, "reason": result.reason,
    })


def _read_lease(path: Path) -> GateSuiteLease:
    with build_folder_lock.open_folder_parent(path, Path("/"), create=False) as parent:
        return GateSuiteLease.read(path, parent)


def start(path: Path) -> subprocess.Popen[bytes] | NoGateFolderHelper:
    """Start a child with the current process pidfd and one suite lease."""
    if sys.platform != "linux":
        return NoGateFolderHelper.START_SKIPPED
    try:
        root = build_folders.configured_gate_root().resolve(strict=True)
        if (path != path.resolve(strict=True) or not path.is_relative_to(root)
                or path == root or not path.name.startswith(("g-", "t-"))):
            raise CleanupKept("the suite folder is outside the gate allocation")
        owner = _read_lease(path)
        if (owner.pid != os.getpid() or owner.boot_id != boot_identity()
                or proc_table_start(owner.pid, PROC) != Started(owner.process_start)
                or not owner.matches_folder(path.lstat())):
            raise CleanupKept("the suite lease does not identify this allocation")
        pidfd = os.pidfd_open(owner.pid)
        try:
            ready, child_ready = os.pipe()
            try:
                try:
                    child = subprocess.Popen(
                        [sys.executable, "-I", "-S", "-B", "-c", _CHILD, str(Path(__file__).resolve().parents[2]),
                         str(path), json.dumps(asdict(owner)), str(pidfd), str(child_ready)],
                        cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True, pass_fds=(pidfd, child_ready),
                    )
                finally:
                    os.close(child_ready)
                if os.read(ready, 1) != b"1":
                    raise CleanupKept("the helper could not confirm the gate pidfd")
            finally:
                os.close(ready)
        finally:
            os.close(pidfd)
        return child
    except (OSError, ValueError, RuntimeError) as error:
        try:
            _journal(path, CleanupResult(CleanupOutcome.KEPT, str(error)))
        except OSError as journal_error:
            detail = " ".join(str(journal_error).splitlines())
            print(f"gate folder cleanup not written: {detail}", file=sys.stderr)
        return NoGateFolderHelper.START_SKIPPED


def _wait_for_exit(pidfd: int) -> None:
    event = select.poll()
    event.register(pidfd, select.POLLIN)
    if not any(flags & (select.POLLIN | select.POLLHUP) for _, flags in event.poll()):
        raise CleanupKept("the process exit could not be confirmed")


def _wait_for_user(user: FolderInUse) -> None:
    if user.pid == os.getpid():
        raise CleanupKept("the helper uses the suite folder")
    try:
        pidfd = os.pidfd_open(user.pid)
    except ProcessLookupError:
        return
    try:
        current = proc_table_start(user.pid, PROC)
        if isinstance(current, Unreadable):
            raise CleanupKept(f"cannot read process {user.pid}: {current.reason}")
        if current == user.start:
            _wait_for_exit(pidfd)
    finally:
        os.close(pidfd)


def _raise_walk_error(error: OSError) -> NoReturn:
    raise error


@dataclass(frozen=True)
class SuiteFiles:
    """Identify the files in the checked tree by name and inode."""

    names: frozenset[bytes]
    device: int
    inodes: frozenset[int]

    @classmethod
    def read(cls, tree: CheckedRemovalTree, original: Path) -> SuiteFiles:
        if not build_folders.may_remove_folder_tree(tree.path):
            raise CleanupKept("the suite tree overlaps a mount")
        handle = os.open(tree.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=tree.parent)
        try:
            if not os.path.samestat(os.fstat(handle), tree.info):
                raise CleanupKept("the suite folder identity changed")
            inodes: set[int] = set()
            for _, directories, files, descriptor in os.fwalk(".", dir_fd=handle, onerror=_raise_walk_error):
                for name in (".", *directories, *files):
                    item = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    if item.st_dev != tree.info.st_dev:
                        raise CleanupKept("the suite tree crosses a device")
                    inodes.add(item.st_ino)
        finally:
            os.close(handle)
        return cls(frozenset(map(os.fsencode, (tree.path, original))), tree.info.st_dev, frozenset(inodes))

    def contains_path(self, name: bytes, *, maps: bool = False) -> bool:
        roots = (root.replace(b"\n", b"\\012") for root in self.names) if maps else self.names
        return any(name in (root, root + b" (deleted)") or name.startswith(root + b"/") for root in roots)

    def uses_link(self, link: Path) -> bool:
        if self.contains_path(os.readlink(os.fsencode(link))):
            return True
        item = link.stat()
        return item.st_dev == self.device and item.st_ino in self.inodes

    def uses_maps(self, maps: Path) -> bool:
        major, minor = os.major(self.device), os.minor(self.device)
        with maps.open("rb") as mappings:
            for line in mappings:
                fields = line.removesuffix(b"\n").split(maxsplit=5)
                inode = int(fields[4])
                if not inode:
                    continue
                device = tuple(int(part, 16) for part in fields[3].split(b":"))
                if len(device) != 2:
                    raise ValueError("invalid device in the process maps")
                if device == (major, minor) and inode in self.inodes:
                    return True
                if len(fields) == 6 and self.contains_path(fields[5], maps=True):
                    return True
        return False


def _ids(directory: Path) -> set[int]:
    return {int(entry.name) for entry in directory.iterdir() if entry.name.isdecimal()}


def _task_uses(task: Path, files: SuiteFiles) -> bool:
    status = (task / "status").read_bytes().splitlines()
    state = next((line.split()[1] for line in status if line.startswith(b"State:")), b"")
    if not state:
        raise ValueError("the task state is missing")
    if state in (b"Z", b"X") or b"Kthread:\t1" in status:
        return False
    if files.uses_link(task / "cwd") or files.uses_link(task / "root"):
        return True
    with os.scandir(task / "fd") as descriptors:
        for descriptor in descriptors:
            try:
                if files.uses_link(Path(descriptor.path)):
                    return True
            except FileNotFoundError:
                # The process closed this descriptor during the scan.
                continue
    return files.uses_maps(task / "maps")


def _process_uses(pid: int, files: SuiteFiles) -> bool:
    tasks = PROC / str(pid) / "task"
    before = _ids(tasks)
    if not before:
        raise ValueError("the process has no readable tasks")
    for tid in before:
        task = tasks / str(tid)
        try:
            if _task_uses(task, files):
                return True
        except (FileNotFoundError, ProcessLookupError):
            if tid in _ids(tasks):
                raise
    if _ids(tasks) - before:
        raise ValueError("new tasks appeared during the scan")
    return False


def _require_visible_processes() -> None:
    for line in (PROC / "self/mountinfo").read_bytes().splitlines():
        local, _, filesystem = line.partition(b" - ")
        fields = local.split()
        if len(fields) < 6:
            raise CleanupKept("the process table mount could not be read")
        kind, _, options = filesystem.split()
        if fields[4] == os.fsencode(PROC) and kind == b"proc":
            settings = fields[5].split(b",") + options.split(b",")
            if any(option.startswith(b"hidepid=") and option not in (b"hidepid=0", b"hidepid=off")
                   for option in settings):
                raise CleanupKept("the process table hides processes")
            return
    raise CleanupKept("the process table mount is missing")


def _require_unused(tree: CheckedRemovalTree, original: Path) -> None:
    files = SuiteFiles.read(tree, original)
    _require_visible_processes()
    before = _ids(PROC)
    if os.getpid() not in before:
        raise CleanupKept("the process table omits the helper")
    for pid in before:
        start = proc_table_start(pid, PROC)
        if isinstance(start, Gone):
            continue
        if isinstance(start, Unreadable):
            raise CleanupKept(f"cannot read process {pid}: {start.reason}")
        try:
            in_use = _process_uses(pid, files)
        except (OSError, ValueError, IndexError) as error:
            if isinstance(proc_table_start(pid, PROC), Gone):
                continue
            raise CleanupKept(f"cannot scan process {pid}: {error}") from error
        current = proc_table_start(pid, PROC)
        if isinstance(current, Gone):
            continue
        if current != start:
            raise CleanupKept(f"process {pid} changed during the scan")
        if in_use:
            raise FolderInUse(pid, start)
    if _ids(PROC) - before:
        raise CleanupKept("new processes appeared during the scan")


def _remove_one(path: Path, owner: GateSuiteLease) -> CleanupResult:
    try:
        original = path.lstat()
    except FileNotFoundError:
        return CleanupResult(CleanupOutcome.ABSENT)
    if not owner.matches_folder(original):
        raise CleanupKept("the suite folder identity changed")
    with build_folders.folder_removal_lease(path, root=Path("/"), wait=False) as lease:
        if not isinstance(lease, HeldFolderRemovalLease):
            raise CleanupKept("the suite folder lock is unavailable")
        sidecars = lease.sidecar_identities()

        def check_sidecars() -> None:
            if (len(sidecars) != 2 or lease.sidecar_identities() != sidecars
                    or GateSuiteLease.read(path, lease.directory) != owner
                    or not build_folder_lock.parent_current(path, lease.directory)):
                raise CleanupKept("the suite lease or parent changed")

        def before_stage(_tree: CheckedRemovalTree) -> None:
            check_sidecars()

        def delete(tree: CheckedRemovalTree) -> None:
            _require_unused(tree, path)
            check_sidecars()
            tree.remove(repair_access=True)

        check_sidecars()
        _require_unused(CheckedRemovalTree(path, lease.directory, original), path)
        if not lease.remove_tree(path, original, wait=False, repair_access=True,
                                 before_stage=before_stage, delete=delete):
            raise CleanupKept("the build folder release refused the suite tree")
        if lease.unlink_matching_sidecars(sidecars, reject_parent_links=True) != set(sidecars):
            return CleanupResult(CleanupOutcome.REMOVED, "a changed sidecar was kept")
    return CleanupResult(CleanupOutcome.REMOVED)


def _reap(path: Path, owner: GateSuiteLease, pidfd: int) -> None:
    try:
        _wait_for_exit(pidfd)
        while True:
            try:
                result = _remove_one(path, owner)
            except FolderInUse as user:
                _wait_for_user(user)
            else:
                break
    except (OSError, ValueError, RuntimeError) as error:
        result = CleanupResult(CleanupOutcome.KEPT, str(error))
    _journal(path, result)


def serve_parent(path_text: str, lease_text: str, pidfd_text: str, ready_text: str) -> None:
    """Confirm a live parent's allocation before accepting its cleanup."""
    path = Path(path_text)
    pidfd, ready = int(pidfd_text), int(ready_text)
    fields = cast(Mapping[str, object], json.loads(lease_text))
    try:
        owner = _read_lease(path)
        expected_pid = f"Pid:\t{owner.pid}"
        info = (PROC / "self/fdinfo" / str(pidfd)).read_text().splitlines()
        if (fields != asdict(owner) or owner.pid != os.getppid() or expected_pid not in info
                or os.readlink(PROC / "self/fd" / str(pidfd)) != "anon_inode:[pidfd]"
                or proc_table_start(owner.pid, PROC) != Started(owner.process_start)
                or owner.boot_id != boot_identity() or not owner.matches_folder(path.lstat())):
            return
        _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, cancellation.CANCELLATION_SIGNALS)
        try:
            _ = os.write(ready, b"1")
        except BrokenPipeError:
            pass
    finally:
        os.close(ready)
    try:
        _reap(path, owner, pidfd)
    finally:
        os.close(pidfd)
