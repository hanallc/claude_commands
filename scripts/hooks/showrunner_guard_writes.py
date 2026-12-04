"""Record changes observed between an enrolled session's tool hooks."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from enum import Enum
from pathlib import Path
from threading import current_thread, main_thread
from typing import TypedDict, cast
from uuid import uuid4

from scripts.lib import git_files
from scripts.lib.showrunner_state import state_root

GUARD_REPORT_PREFIX = "showrunner guard report: "
SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")
ENROLLMENT_TIMEOUT = "The local enrollment check exceeded its deadline."
HOOK_IO_OVERHEAD_SECONDS = 5
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_RUNTIME_FOLDERS = frozenset(("debug", "telemetry", "cache", "backups", "jobs"))
_RUNTIME_FILES = frozenset(("stats-cache.json", "daemon.log"))
# Keep this list in sync with the five config exclusions in ~/.claude/.gitignore.
_CONFIG_FILES = frozenset(("config/showrunners.json", "config/showrunners.lock",
                           "config/accounts.json", "config/accounts.lock"))
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def guard_applies_here() -> bool:
    """Use the guard on the staff host and in private test fixtures."""
    return sys.platform != "darwin" or bool(os.environ.get("STAFF_FILE"))


class GuardEnrollmentCheck(Enum):
    UNENROLLED = "unenrolled"
    NEEDS_GUARD = "needs guard"
    TIMED_OUT = "timed out"


class EnrollmentDeadline(BaseException):
    """Send an expired read deadline past the handlers for staff and document errors."""


def _can_set_alarm() -> bool:
    return current_thread() is main_thread() and not any(signal.getitimer(signal.ITIMER_REAL))


@contextmanager
def enrollment_read_limit(deadline: float) -> Generator[None]:
    """Bound enrollment reads without changing an active caller timer."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise EnrollmentDeadline(ENROLLMENT_TIMEOUT)
    if not _can_set_alarm():
        yield
        return

    active = True

    def expire(signum: int, frame: object) -> None:
        del signum, frame
        if active:
            raise EnrollmentDeadline(ENROLLMENT_TIMEOUT)

    handler = signal.signal(signal.SIGALRM, expire)
    try:
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, remaining)
            yield
        finally:
            active = False
    finally:
        # Discard an alarm that arrives before the previous handler is restored.
        _ = signal.signal(signal.SIGALRM, signal.SIG_IGN)
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            _ = signal.signal(signal.SIGALRM, handler)


def check_local_enrollment(session: object) -> GuardEnrollmentCheck:
    """Skip only when the local record proves the session has no enrollment."""
    if not guard_applies_here():
        return GuardEnrollmentCheck.UNENROLLED
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return GuardEnrollmentCheck.NEEDS_GUARD
    if not _can_set_alarm():
        return GuardEnrollmentCheck.NEEDS_GUARD
    try:
        with enrollment_read_limit(time.monotonic() + HOOK_IO_OVERHEAD_SECONDS):
            from scripts.production import staff

            if staff.local_proves_guard_unenrolled(session):
                return GuardEnrollmentCheck.UNENROLLED
    except EnrollmentDeadline:
        return GuardEnrollmentCheck.TIMED_OUT
    except Exception:
        return GuardEnrollmentCheck.NEEDS_GUARD
    return GuardEnrollmentCheck.NEEDS_GUARD


class CheckoutSnapshot(TypedDict):
    index: dict[str, list[str]]
    worktree: dict[str, str]
    untracked: dict[str, str]
    refs: dict[str, str]


class Snapshot(TypedDict):
    session_id: str
    tool_use_id: str
    checkouts: dict[str, CheckoutSnapshot]


def matched_tools(matcher: str, tools: frozenset[str]) -> set[str]:
    """Return the tool names that the hook matcher covers."""
    if matcher in ("", "*"):
        return set(tools)
    try:
        return {tool for tool in tools if re.fullmatch(matcher, tool)}
    except re.error:
        return set()


def report_fault(error: BaseException) -> None:
    print(GUARD_REPORT_PREFIX + " ".join(str(error).splitlines()), file=sys.stderr)


def report_budget() -> float:
    from scripts.lib import conf

    with conf.diagnostics(report=False):
        config = conf.read_or_repository("showrunner_write_guard")
        seconds = config.value("report_budget_seconds", float, recover_invalid=False)
    if not math.isfinite(seconds) or seconds < 0.001:
        raise ValueError("invalid showrunner guard report budget")
    return seconds


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("report budget expired")
    return seconds


def _known_untracked(path: str, *, claude_home: bool) -> bool:
    if "__pycache__" in path.split("/")[:-1]:
        return True
    if not claude_home:
        return False
    folder, slash, name = path.partition("/")
    return (path in _RUNTIME_FILES or (bool(slash) and folder in _RUNTIME_FOLDERS) or path in _CONFIG_FILES
            or (folder == "config" and name.startswith("models.conf.") and "/" not in name))


def _git(root: Path, env: dict[str, str], deadline: float, *args: str, no_config_match: bool = False) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
         "-C", str(root), *args],
        env=env, capture_output=True, timeout=_remaining(deadline),
    )
    if not (no_config_match and result.returncode == 1):
        result.check_returncode()
    return result.stdout


def _entries(output: bytes) -> Generator[str]:
    return (os.fsdecode(entry) for entry in output.split(b"\0") if entry)


def _status(root: Path, env: dict[str, str], deadline: float) -> bytes:
    # The settings clean filter writes a local file. Keep all external filters off.
    keys = _git(root, env, deadline, "config", "--null", "--name-only", "--get-regexp",
                r"^filter\..*\.(clean|process|required)$", no_config_match=True)
    overrides: list[str] = []
    for key in _entries(keys):
        value = "false" if key.endswith(".required") else ""
        overrides.extend(("-c", f"{key}={value}"))
    return _git(root, env, deadline, *overrides, "status", "--porcelain=v1", "-z", "--no-renames",
                "--untracked-files=all", "--ignore-submodules=dirty")


def _fingerprint(path: Path, deadline: float, *, content: bool) -> str:
    _ = _remaining(deadline)
    try:
        status = path.lstat()
        mode = status.st_mode
        if stat.S_ISLNK(mode):
            return f"link:{os.readlink(path)}"
        if not content or not stat.S_ISREG(mode):
            return f"{mode:o}:{status.st_size}:{status.st_ctime_ns}"
        with os.fdopen(os.open(path, _READ_FLAGS), "rb") as source:
            current = os.fstat(source.fileno())
            if not stat.S_ISREG(current.st_mode) or not os.path.samestat(status, current):
                raise ValueError(f"{path}: file changed during capture")
            digest = hashlib.sha256()
            while block := source.read(65536):
                _ = _remaining(deadline)
                digest.update(block)
        return f"{mode:o}:{digest.hexdigest()}"
    except (FileNotFoundError, NotADirectoryError):
        return "absent"


def _checkout(root: Path, claude_home: Path, env: dict[str, str], deadline: float) -> CheckoutSnapshot:
    checkout = git_files.at(root)
    head = git_files.head(checkout)
    refs = {".git/HEAD": f"refs/heads/{head.name}" if isinstance(head, git_files.OnBranch) else head.commit}
    branches = _git(root, env, deadline, "for-each-ref", "--format=%(refname)%00%(objectname)",
                    "refs/heads", "refs/remotes")
    for entry in branches.splitlines():
        name, revision = entry.split(b"\0")
        refs[f".git/{os.fsdecode(name)}"] = revision.decode("ascii")

    index: dict[str, list[str]] = {}
    for entry in _entries(_git(root, env, deadline, "ls-files", "--stage", "-z")):
        fields, path = entry.split("\t", 1)
        index.setdefault(path, []).append(fields)

    worktree: dict[str, str] = {}
    untracked: dict[str, str] = {}
    for entry in _entries(_status(root, env, deadline)):
        path = entry[3:]
        if entry.startswith("?? "):
            if not _known_untracked(path, claude_home=root == claude_home):
                untracked[path] = _fingerprint(root / path, deadline, content=False)
        elif entry[1] == "D":
            worktree[path] = "absent"
        elif entry[1] != " ":
            worktree[path] = _fingerprint(root / path, deadline, content=True)

    if root == claude_home and (root / "config").is_dir():
        # Keep config files in scope even when another Git ignore rule hides them.
        for path in _entries(_git(root, env, deadline, "ls-files", "--others", "-z", "--", "config")):
            if path not in untracked and not _known_untracked(path, claude_home=True):
                untracked[path] = _fingerprint(root / path, deadline, content=False)
    _ = _remaining(deadline)
    return {"index": index, "worktree": worktree, "untracked": untracked, "refs": refs}


def _checkouts(roots: list[Path], claude_home: Path, deadline: float) -> dict[str, CheckoutSnapshot]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return {str(root): _checkout(root, claude_home, env, deadline) for root in roots}


def _changes(before: CheckoutSnapshot, after: CheckoutSnapshot) -> dict[str, list[str]]:
    changes: dict[str, list[str]] = {}
    for name, old, new in (
        ("index", before["index"], after["index"]),
        ("worktree", before["worktree"], after["worktree"]),
        ("untracked", before["untracked"], after["untracked"]),
        ("refs", before["refs"], after["refs"]),
    ):
        paths = sorted(path for path in old.keys() | new.keys() if old.get(path) != new.get(path))
        if paths:
            changes[name] = paths
    return changes


def _current(folder: Path, fd: int) -> bool:
    try:
        return os.path.samestat(folder.stat(follow_symlinks=False), os.fstat(fd))
    except FileNotFoundError:
        return False


@contextmanager
def _owner_folder(staff_id: str) -> Generator[tuple[Path, int] | None]:
    folder = state_root() / staff_id
    try:
        fd = os.open(folder, _DIRECTORY_FLAGS)
    except FileNotFoundError:
        yield None
        return
    try:
        yield folder, fd
    except OSError:
        if _current(folder, fd):
            raise
    finally:
        os.close(fd)


def _save_snapshot(folder: Path, owner_fd: int, filename: str, snapshot: Snapshot, deadline: float) -> None:
    with suppress(FileExistsError):
        os.mkdir("session", mode=0o700, dir_fd=owner_fd)
    session_fd = os.open("session", _DIRECTORY_FLAGS, dir_fd=owner_fd)
    temporary = f".guard-snapshot-{uuid4().hex}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=session_fd)
        with os.fdopen(fd, "w", encoding="ascii") as target:
            _ = target.write(json.dumps(snapshot, separators=(",", ":")))
        _ = _remaining(deadline)
        if _current(folder, owner_fd):
            os.replace(temporary, filename, src_dir_fd=session_fd, dst_dir_fd=session_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=session_fd)
        os.close(session_fd)


def _load_snapshot(owner_fd: int, filename: str) -> Snapshot | None:
    try:
        session_fd = os.open("session", _DIRECTORY_FLAGS, dir_fd=owner_fd)
    except FileNotFoundError:
        return None
    try:
        try:
            fd = os.open(filename, _READ_FLAGS, dir_fd=session_fd)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "r", encoding="ascii") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("snapshot is not a regular file")
            return cast(Snapshot, json.load(source))
    finally:
        os.close(session_fd)


def _append(owner_fd: int, record: dict[str, object]) -> None:
    line = (json.dumps(record) + "\n").encode("ascii")
    fd = os.open("guard-writes.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o600, dir_fd=owner_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("write report is not a regular file")
        if os.write(fd, line) != len(line):
            raise OSError("incomplete write report")
    finally:
        os.close(fd)


def _tool_id(payload: dict[str, object]) -> str | None:
    value = payload.get("tool_use_id")
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def capture(payload: dict[str, object], session_id: str, staff_id: str, claude_home: Path,
            roots: Callable[[], list[Path]]) -> None:
    tool_id = _tool_id(payload)
    if not _ID.fullmatch(session_id) or tool_id is None:
        return
    try:
        with _owner_folder(staff_id) as owner:
            if owner is None:
                return
            folder, fd = owner
            began = time.monotonic()
            deadline = began + report_budget()
            snapshots = _checkouts(roots(), claude_home, deadline)
            if _current(folder, fd):
                _save_snapshot(folder, fd, f"guard-snapshot-{session_id}.json", {
                    "session_id": session_id, "tool_use_id": tool_id, "checkouts": snapshots,
                }, deadline)
    except (TimeoutError, subprocess.TimeoutExpired):
        # The post hook reports the missing snapshot once.
        return
    except Exception as error:
        report_fault(error)


def compare(payload: dict[str, object], session_id: str, staff_id: str, claude_home: Path) -> None:
    if not _ID.fullmatch(session_id):
        return
    tool_id = _tool_id(payload)
    try:
        with _owner_folder(staff_id) as owner:
            if owner is None:
                return
            folder, fd = owner
            began = time.monotonic()
            deadline = began + report_budget()
            entry: dict[str, object] = {"session_id": session_id, "tool_use_id": tool_id}
            try:
                snapshot = _load_snapshot(fd, f"guard-snapshot-{session_id}.json") if tool_id else None
                _ = _remaining(deadline)
                if snapshot is None or (snapshot["session_id"], snapshot["tool_use_id"]) != (session_id, tool_id):
                    entry.update(event="partial coverage", reason="no matching snapshot")
                else:
                    before = snapshot["checkouts"]
                    after = _checkouts([Path(path) for path in before], claude_home, deadline)
                    changes = {path: change for path in before if (change := _changes(before[path], after[path]))}
                    _ = _remaining(deadline)
                    if not changes:
                        return
                    entry.update(event="observed changes", checkouts=changes)
            except (TimeoutError, subprocess.TimeoutExpired):
                entry.update(event="partial coverage", reason="report budget expired")
            if _current(folder, fd):
                _append(fd, entry)
    except Exception as error:
        report_fault(error)
