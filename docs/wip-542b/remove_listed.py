"""Remove entries from a reviewed list after a fresh safety check."""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import os
import pwd
import re
import secrets
import stat
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Protocol, cast

ROOT = Path("/dev/shm")
RECENT_SECONDS = 60 * 60
RENAME_NOREPLACE = 1
PRIVATE_NAME_PREFIX = ".removing-"
PRIVATE_NAME_BYTES = 16
FORMS = (
    ("t-", re.compile(r"t-[a-z0-9_]{8}\Z")),
    ("g-", re.compile(r"g-[a-z0-9_]{8}\Z")),
    ("fc-", re.compile(r"fc-")),
    ("targeted-test-", re.compile(r"targeted-test-")),
    ("mg-", re.compile(r"mg-")),
    ("merge-gate-", re.compile(r"merge-gate-")),
    ("phase-*-gate-", re.compile(r"phase-[^-]+-gate-")),
)
SIDE_SUFFIXES = (".lock", ".lease.json")
TEMP_VARS = (b"TMPDIR", b"TMP", b"TEMP")


class Outcome(Enum):
    REMOVED = "removed"
    KEPT = "kept"
    REFUSED = "refused"


class KeepEntry(Exception):
    """The entry has a reason to stay."""


class RenameAt2(Protocol):
    def __call__(self, old_fd: int, old: bytes, new_fd: int, new: bytes, flags: int, /) -> int: ...


@dataclass(frozen=True)
class RemovalPaths:
    root: Path
    proc: Path
    audit: Path


@dataclass(frozen=True)
class Review:
    form: str
    outcome: Outcome
    reason: str
    allocated_bytes: int = 0
    measured: bool = False
    stop_run: bool = False


@dataclass
class RemovalProgress:
    removed_any: bool = False


@dataclass
class Totals:
    count: int = 0
    allocated_bytes: int = 0
    unmeasured: int = 0


def form_of(name: str) -> str:
    if not name.endswith(SIDE_SUFFIXES):
        for form, pattern in FORMS:
            if pattern.match(name):
                return form
    return "unknown"


def directly_below(raw: str, root: Path) -> Path:
    name = os.path.basename(raw)
    if (not name or name in (".", "..") or raw != str(root / name)
            or any(character in raw for character in "\t\r\0")):
        raise ValueError("expected one literal absolute path directly under the root")
    return root / name


def in_entry(reference: bytes, candidate: bytes) -> bool:
    return (reference == candidate or reference.startswith(candidate + b"/")
            or reference == candidate + b" (deleted)")


def can_ignore_process_error(pid: Path, uid: int) -> bool:
    try:
        status = (pid / "status").read_bytes()
    except FileNotFoundError:
        try:
            _ = pid.stat()
        except FileNotFoundError:
            return True
        raise
    fields = dict(line.split(b":", 1) for line in status.splitlines() if b":" in line)
    owners = tuple(int(value) for value in fields[b"Uid"].split())
    state = fields[b"State"].split()[0]
    return state in (b"Z", b"X", b"x") or (len(owners) == 4 and uid not in owners)


@contextmanager
def process_source(pid: Path, uid: int) -> Generator[None]:
    try:
        yield
    except OSError as error:
        try:
            if can_ignore_process_error(pid, uid):
                return
        except (OSError, ValueError, KeyError, IndexError):
            pass
        raise KeepEntry(f"process {pid.name} has an unreadable path: {error}") from error


def process_uses(pid: Path, candidates: tuple[bytes, ...], uid: int, review_descriptor: str) -> bool:
    def matches(path: bytes) -> bool:
        return any(in_entry(path, candidate) for candidate in candidates)

    def matches_resolved(path: bytes) -> bool:
        return matches(path) or matches(os.path.realpath(path, strict=os.path.ALLOW_MISSING))

    cwd = b""
    with process_source(pid, uid):
        cwd = os.fsencode(os.readlink(pid / "cwd"))
        if matches(cwd):
            return True
    with process_source(pid, uid), os.scandir(pid / "fd") as descriptors:
        for descriptor in descriptors:
            if descriptor.name == review_descriptor:
                continue
            with process_source(pid, uid):
                if matches(os.fsencode(os.readlink(descriptor.path))):
                    return True
    with process_source(pid, uid):
        for variable in (pid / "environ").read_bytes().split(b"\0"):
            key, _, value = variable.partition(b"=")
            if key in TEMP_VARS and value and (cwd or value.startswith(b"/")):
                if matches_resolved(os.path.join(cwd, value)):
                    return True
    with process_source(pid, uid):
        for argument in (pid / "cmdline").read_bytes().split(b"\0"):
            if any(candidate in argument for candidate in candidates):
                return True
            value = argument.partition(b"=")[2] if argument.startswith(b"-") else argument
            if (value.startswith(b"/") or (cwd and value.startswith((b"./", b"../")))):
                if matches_resolved(os.path.join(cwd, value)):
                    return True
    with process_source(pid, uid), (pid / "maps").open("rb") as maps:
        for mapping in maps:
            fields = mapping.rstrip(b"\n").split(None, 5)
            if len(fields) == 6:
                mapped = fields[5].replace(rb"\012", b"\n")
                if matches(mapped) or matches(fields[5]):
                    return True
    return False


def check_processes(proc: Path, uid: int, *paths: Path, review_directory: int = -1) -> None:
    candidates = tuple(os.fsencode(path) for path in paths)
    own_pid = str(os.getpid())
    with os.scandir(proc) as processes:
        for process in processes:
            if not process.name.isascii() or not process.name.isdecimal():
                continue
            pid = Path(process.path)
            review_descriptor = str(review_directory) if process.name == own_pid else ""
            if process_uses(pid, candidates, uid, review_descriptor):
                raise KeepEntry(f"process {process.name} uses the entry")


def lock_is_held(proc: Path, lock: os.stat_result) -> bool:
    identity = (os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino)
    for line in (proc / "locks").read_text(encoding="ascii").splitlines():
        fields = line.split()
        column = 6 if fields[1] == "->" else 5
        major, minor, inode = fields[column].split(":")
        if (int(major, 16), int(minor, 16), int(inode)) == identity:
            return True
    return False


def check_nested_mounts(proc: Path, path: Path) -> None:
    escapes = {b"040": b" ", b"011": b"\t", b"012": b"\n", b"134": b"\\"}
    with (proc / "self/mountinfo").open("rb") as mounts:
        for record in mounts:
            mountpoint = record.split()[4]
            mountpoint = re.sub(rb"\\(040|011|012|134)", lambda match: escapes[match[1]], mountpoint)
            if in_entry(mountpoint, os.fsencode(path)):
                raise KeepEntry("the entry contains a mount")


def tree_usage(root_fd: int, name: str, device: int, cutoff: float, *, renamed: bool = False) -> tuple[int, bool]:
    allocated = 0
    recent = False
    seen = False

    def refuse_walk_error(error: OSError) -> None:
        raise error

    for relative, dirs, files, directory in os.fwalk(name, dir_fd=root_fd, onerror=refuse_walk_error):
        seen = True
        for child in (".", *dirs, *files):
            info = os.stat(child, dir_fd=directory, follow_symlinks=False)
            if info.st_dev != device:
                raise KeepEntry("the entry contains another file system")
            if stat.S_ISREG(info.st_mode) and not os.access(child, os.R_OK, dir_fd=directory):
                raise KeepEntry(f"unreadable file: {child}")
            if child == "." or not stat.S_ISDIR(info.st_mode):
                allocated += info.st_blocks * 512
            # The rename changes only the ctime of the top directory.
            modified = info.st_mtime if renamed and relative == name and child == "." else max(
                info.st_mtime, info.st_ctime)
            recent |= modified >= cutoff
    if not seen:
        raise KeepEntry("the directory changed during review")
    return allocated, recent


def side_file(root_fd: int, name: str, uid: int) -> os.stat_result | None:
    try:
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
        raise KeepEntry(f"invalid side file: {name}")
    if not os.access(name, os.R_OK, dir_fd=root_fd):
        raise KeepEntry(f"unreadable side file: {name}")
    return info


def same_entry(before: os.stat_result, after: os.stat_result) -> bool:
    return (os.path.samestat(before, after) and before.st_mode == after.st_mode
            and before.st_uid == after.st_uid and before.st_ctime_ns == after.st_ctime_ns
            and before.st_mtime_ns == after.st_mtime_ns)


@contextmanager
def open_at(parent: int, name: str, flags: int) -> Generator[int]:
    descriptor = os.open(name, flags | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def hold_reviewed_lock(root_fd: int, name: str, lock: os.stat_result | None) -> Generator[None]:
    if lock is None:
        yield
        return
    with open_at(root_fd, name, os.O_RDONLY | os.O_NONBLOCK) as descriptor:
        if not same_entry(lock, os.fstat(descriptor)):
            raise KeepEntry("the lock changed during review")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise KeepEntry("the lock is held") from error
        yield


def rename_without_replacement(root_fd: int, old: str, new: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = cast(RenameAt2 | None, getattr(libc, "renameat2", None))
    if renameat2 is None:
        raise OSError("renameat2 is unavailable")
    if renameat2(root_fd, os.fsencode(old), root_fd, os.fsencode(new), RENAME_NOREPLACE) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), old, None, new)


def require_name(parent: int, name: str, descriptor: int) -> None:
    if not os.path.samestat(os.fstat(descriptor), os.stat(name, dir_fd=parent, follow_symlinks=False)):
        raise KeepEntry(f"the directory entry changed: {name}")


def mount_id(descriptor: int) -> int:
    for line in Path(f"/proc/self/fdinfo/{descriptor}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise OSError("the kernel did not report the mount of an open entry")


def remove_contents(directory: int, mount: int, progress: RemovalProgress) -> None:
    for name in os.listdir(directory):
        with open_at(directory, name, os.O_PATH) as child:
            if mount_id(child) != mount:
                raise KeepEntry(f"the entry contains a mount: {name}")
            require_name(directory, name, child)
            if stat.S_ISDIR(os.fstat(child).st_mode):
                with open_at(child, ".", os.O_RDONLY | os.O_DIRECTORY) as contents:
                    remove_contents(contents, mount, progress)
                require_name(directory, name, child)
                os.rmdir(name, dir_fd=directory)
            else:
                os.unlink(name, dir_fd=directory)
            progress.removed_any = True


def remove_tree(root_fd: int, name: str, directory: int, progress: RemovalProgress) -> None:
    mount = mount_id(root_fd)
    if mount_id(directory) != mount:
        raise KeepEntry("the entry is a mount")
    require_name(root_fd, name, directory)
    remove_contents(directory, mount, progress)
    require_name(root_fd, name, directory)
    os.rmdir(name, dir_fd=root_fd)
    progress.removed_any = True


def private_name_form(root: Path) -> Path:
    return root / f"{PRIVATE_NAME_PREFIX}<{2 * PRIVATE_NAME_BYTES} hex digits>"


def write_audit(log: Path, fields: tuple[str, ...], uid: int) -> None:
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(log, flags, 0o600)
    with os.fdopen(descriptor, "ab") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
            raise OSError("invalid audit log")
        _ = handle.write(os.fsencode("\t".join(fields) + "\n"))
        handle.flush()
        os.fsync(handle.fileno())


def review_entry(paths: RemovalPaths, root_fd: int, raw: str, list_file: Path,
                 approval: str) -> Review:
    form = form_of(os.path.basename(raw))
    allocated = 0
    measured = False
    try:
        path = directly_below(raw, paths.root)
    except ValueError as error:
        return Review(form, Outcome.REFUSED, str(error))
    uid = os.getuid()
    progress = RemovalProgress()
    audit_written = False
    stop_run = False
    try:
        original = os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
        if form == "unknown":
            if stat.S_ISDIR(original.st_mode):
                check_nested_mounts(paths.proc, path)
                allocated, _ = tree_usage(root_fd, path.name, original.st_dev, float("inf"))
            else:
                allocated = original.st_blocks * 512
            return Review(form, Outcome.KEPT, "unknown form", allocated, True)
        if not stat.S_ISDIR(original.st_mode) or os.path.realpath(path, strict=True) != raw:
            return Review(form, Outcome.REFUSED, "expected a directory with the same real path",
                          original.st_blocks * 512, not stat.S_ISDIR(original.st_mode))
        if original.st_uid != uid:
            raise KeepEntry("the current user does not own the entry")

        lock_name = path.name + ".lock"
        lease_name = path.name + ".lease.json"
        lock = side_file(root_fd, lock_name, uid)
        lease = side_file(root_fd, lease_name, uid)
        check_nested_mounts(paths.proc, path)
        allocated, recent = tree_usage(root_fd, path.name, original.st_dev, time.time() - RECENT_SECONDS)
        allocated += sum(info.st_blocks * 512 for info in (lock, lease) if info is not None)
        measured = True
        if lock is None and recent:
            raise KeepEntry("the entry changed in the last 60 minutes")
        check_processes(paths.proc, uid, path)
        if lock is not None and lock_is_held(paths.proc, lock):
            raise KeepEntry("the lock is held")
        if not approval:
            return Review(form, Outcome.KEPT, "dry-run: eligible", allocated, measured)
        session = (os.environ.get("CLAUDE_SESSION_NAME") or os.environ.get("CODEX_THREAD_ID")
                   or pwd.getpwuid(uid).pw_name)
        evidence = ("lock free; process scan clean" if lock is not None
                    else "no lock; unchanged 60 min; process scan clean")
        private_name = PRIVATE_NAME_PREFIX + secrets.token_hex(PRIVATE_NAME_BYTES)
        quarantine = path.with_name(private_name)
        identity = f"realpath same; private path {quarantine}; form {private_name_form(paths.root)}"
        fields = (datetime.now().astimezone().isoformat(), raw, f"reviewed list {list_file}", identity,
                  evidence, f"temporary test data: {form}", session, approval)
        if any(any(character in field for character in "\t\r\n\0") for field in fields):
            raise OSError("an audit field contains a record separator")
        if any(item.resolve().is_relative_to(path) for item in (list_file, paths.audit)):
            raise KeepEntry("the entry contains the list or audit log")
        with (hold_reviewed_lock(root_fd, lock_name, lock),
              open_at(root_fd, path.name, os.O_RDONLY | os.O_DIRECTORY) as directory):
            if not same_entry(original, os.fstat(directory)):
                raise KeepEntry("the entry changed during review")
            write_audit(paths.audit, fields, uid)
            audit_written = True

            sides = ((lease_name, lease), (lock_name, lock))
            if (not os.path.samestat(os.fstat(root_fd), paths.root.lstat())
                    or not same_entry(original, os.stat(path.name, dir_fd=root_fd, follow_symlinks=False))
                    or any(side_file(root_fd, name, uid) != info for name, info in sides)):
                raise KeepEntry("the entry or a side file changed during review")
            check_processes(paths.proc, uid, path, review_directory=directory)
            rename_without_replacement(root_fd, path.name, private_name)
            try:
                require_name(root_fd, private_name, directory)
                renamed = os.fstat(directory)
                if (renamed.st_mode, renamed.st_uid, renamed.st_mtime_ns) != (
                        original.st_mode, original.st_uid, original.st_mtime_ns):
                    raise KeepEntry("the entry changed during rename")
                if mount_id(directory) != mount_id(root_fd):
                    raise KeepEntry("the entry is a mount")
                check_nested_mounts(paths.proc, quarantine)
                if lock is None:
                    _, recent = tree_usage(root_fd, private_name, original.st_dev, time.time() - RECENT_SECONDS,
                                           renamed=True)
                    if recent:
                        raise KeepEntry("the renamed entry changed in the last 60 minutes")
                check_processes(paths.proc, uid, path, quarantine, review_directory=directory)
                if (not os.path.samestat(os.fstat(root_fd), paths.root.lstat())
                        or not same_entry(renamed, os.fstat(directory))
                        or any(side_file(root_fd, name, uid) != info for name, info in sides)):
                    raise KeepEntry("the renamed entry or a side file changed during review")
                require_name(root_fd, private_name, directory)
                remove_tree(root_fd, private_name, directory, progress)
            except (KeepEntry, OSError, ValueError, IndexError, RecursionError) as error:
                try:
                    rename_without_replacement(root_fd, private_name, path.name)
                except OSError as restore_error:
                    stop_run = True
                    detail = restore_error.strerror or str(restore_error)
                    raise OSError(f"{error}. Cannot restore {quarantine} to {path}: {detail}") from restore_error
                raise KeepEntry(str(error)) from error

            for name, original_side in sides:
                if original_side is not None:
                    if os.path.lexists(path):
                        raise OSError("the original path is in use again")
                    current = side_file(root_fd, name, uid)
                    if current is None or not same_entry(original_side, current):
                        raise OSError(f"side file changed during removal: {name}")
                    os.unlink(name, dir_fd=root_fd)
        outcome, details = Outcome.REMOVED, ""
    except KeepEntry as error:
        outcome = Outcome.REFUSED if progress.removed_any else Outcome.KEPT
        details = str(error)
        if form == "unknown":
            details = f"unknown form; {details}"
    except (OSError, ValueError, IndexError, RecursionError) as error:
        details = str(error)
        outcome = Outcome.REFUSED
        if form == "unknown":
            outcome = Outcome.KEPT
            details = f"unknown form; {details}"
    partial = stop_run or (progress.removed_any and outcome is not Outcome.REMOVED)
    if partial:
        details = f"removal may be incomplete: {details}"
    if audit_written:
        result = "removed" if outcome is Outcome.REMOVED else f"{'partial' if partial else 'kept'}: {details}"
        result = result.translate(str.maketrans({"\t": r"\t", "\r": r"\r", "\n": r"\n", "\0": r"\0"}))
        try:
            write_audit(paths.audit, (datetime.now().astimezone().isoformat(), raw, result), uid)
        except OSError as error:
            status = f"{result}. Cannot write the audit result: {error}"
            return Review(form, Outcome.REFUSED, status, allocated, measured, stop_run=True)
    return Review(form, outcome, details, allocated, measured, stop_run)


def show_df(root: Path, when: str) -> None:
    output = subprocess.check_output(("df", "-k", "--", str(root)), text=True)
    print(f"df {when}:\n{output}", end="")


def run(paths: RemovalPaths, list_file: Path, approval: str) -> int:
    entries = list_file.read_bytes().split(b"\n")
    if entries[-1] == b"":
        _ = entries.pop()

    print(f"List: {list_file}")
    print(f"Private name form: {private_name_form(paths.root)}", flush=True)
    show_df(paths.root, "before")
    root_fd = os.open(paths.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    totals: defaultdict[tuple[Outcome, str, str], Totals] = defaultdict(Totals)
    failed = False
    try:
        for entry in entries:
            raw = os.fsdecode(entry)
            review = review_entry(paths, root_fd, raw, list_file, approval)
            failed |= review.outcome is Outcome.REFUSED
            print(f"{review.outcome.value}\t{review.form}\t{raw!r}\t{review.reason}")
            reason = review.reason if review.outcome is Outcome.KEPT else ""
            total = totals[review.outcome, review.form, reason]
            total.count += 1
            total.allocated_bytes += review.allocated_bytes
            total.unmeasured += not review.measured
            if review.stop_run:
                print("Run stopped. The remaining entries stay.")
                break
    finally:
        os.close(root_fd)
    print("Summary by form (allocated bytes from before removal):")
    for outcome in Outcome:
        groups = [(form, reason, total) for (status, form, reason), total in totals.items() if status is outcome]
        if not groups:
            print(f"{outcome.value}\tcount=0\tbytes=0")
        for form, reason, total in sorted(groups):
            count = f"{outcome.value}\t{form}\tcount={total.count}"
            print(f"{count}\tbytes={total.allocated_bytes}\tunmeasured={total.unmeasured}\t{reason}")
    show_df(paths.root, "after")
    return int(failed)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     epilog="Without --go, check entries without removing them.")
    _ = parser.add_argument("list_file", type=Path, help="file with one literal absolute path per line")
    _ = parser.add_argument("--go", metavar="WHO, WHEN", help="remove eligible entries with this approval")
    args = parser.parse_args(argv)
    approval = cast(str | None, args.go)
    if approval is not None:
        who, separator, when = approval.partition(",")
        if not (separator and who.strip() and when.strip()) or any(c in approval for c in "\t\r\n\0"):
            parser.error("--go requires 'who, when'")
    list_file = cast(Path, args.list_file).absolute()
    audit = Path.home() / ".local/state/removal-lists/by-hand.log"
    try:
        return run(RemovalPaths(ROOT, Path("/proc"), audit), list_file, approval or "")
    except (OSError, subprocess.SubprocessError) as error:
        print(f"remove_listed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
