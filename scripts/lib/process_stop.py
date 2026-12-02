"""Stop an exact Linux process lifetime or its dedicated command tree."""
from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from enum import Enum, auto
from hashlib import sha256
import fcntl
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time
from typing import TypeGuard, TypedDict, Unpack, cast
from uuid import uuid4

from scripts.lib import atomic_file, cancellation, file_lock, process_start, run_folder_state


PROC = Path("/proc")
SYSTEM_CGROUP_ROOT = Path("/sys/fs/cgroup")
CGROUP_ROOT = SYSTEM_CGROUP_ROOT


@dataclass(frozen=True)
class ProcessLifetime:
    pid: int
    start: str


@dataclass(frozen=True)
class ScopeUnit:
    """A systemd scope name and its parent slice."""

    slice: str
    unit: str


class RunSliceIdentity(TypedDict):
    """The directory identity of one detached run slice."""

    unit: str
    path: str
    device: int
    inode: int


class ControllerCleanup(TypedDict, total=False):
    """The private controller registry saved for a detached run."""

    test_registry: Path


_TEST_REGISTRY_FIELD = "test_controller_registry"


def is_slice_identity(value: object) -> TypeGuard[RunSliceIdentity]:
    match value:
        case {"unit": str(), "path": str(), "device": int(device), "inode": int(inode)}:
            return type(device) is int and type(inode) is int
        case _:
            return False


def slice_identity(value: object) -> RunSliceIdentity | None:
    if not is_slice_identity(value):
        return None
    return {"unit": value["unit"], "path": value["path"], "device": value["device"], "inode": value["inode"]}


def saved_controller_cleanup(record: Mapping[str, object]) -> ControllerCleanup:
    registry = record.get(_TEST_REGISTRY_FIELD)
    if _TEST_REGISTRY_FIELD not in record and isinstance(identity := record.get("command_slice"), dict):
        # Earlier records saved the registry inside the slice identity.
        registry = cast(dict[str, object], identity).get(_TEST_REGISTRY_FIELD)
    if registry is None:
        return {}
    if not _absolute_path(registry):
        raise SliceStopFailed("the saved test controller registry is invalid")
    return {"test_registry": Path(registry)}


class SliceStopFailed(OSError):
    """The stop could not confirm an empty run slice."""


class GateControllerRegistrationFailed(OSError):
    """Registration failed before the service could start."""


class GateControllerStopFailed(SliceStopFailed):
    """The stop could not confirm the end of a gate controller."""


class GateControllerBusy(GateControllerStopFailed):
    """Another caller holds the controller submission lock."""


class GateControllerCleanupUnconfirmed(GateControllerStopFailed):
    """The invocation ended without a matching cleanup receipt."""


class SliceRelease(Enum):
    COMPLETE = auto()
    POPULATED = auto()


class _SliceRemoved(FileNotFoundError):
    """The kernel removed the empty run slice."""


class _SliceIdentityChanged(SliceStopFailed):
    """The path now belongs to a different slice."""


def supported() -> bool:
    return sys.platform == "linux" and hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")


def _require_live(process: ProcessLifetime) -> None:
    if process_start.proc_table_start(process.pid, PROC) != process_start.Started(process.start):
        raise ProcessLookupError(f"the lifetime of pid {process.pid} changed")


@contextmanager
def pin_process(process: ProcessLifetime) -> Generator[int]:
    """Open a pidfd and then confirm the exact live process."""
    if not supported():
        raise OSError("this system does not support pidfd stop")
    if process.pid <= 1:
        raise ProcessLookupError("the command PID is invalid")
    descriptor = os.pidfd_open(process.pid)
    try:
        _require_live(process)
        yield descriptor
    finally:
        os.close(descriptor)


def _members(leader_pid: int) -> list[ProcessLifetime]:
    """Read the IDs and start identities in one stat read per process."""
    members: list[ProcessLifetime] = []
    for entry in PROC.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
            if (int(fields[2]) == int(fields[3]) == leader_pid and fields[19].isdigit()
                    and fields[0] not in (b"Z", b"X", b"x")):
                members.append(ProcessLifetime(int(entry.name), fields[19].decode("ascii")))
        except (OSError, ValueError, IndexError):
            continue
    return members


def _cgroup_path(pid: int) -> Path:
    for line in (PROC / str(pid) / "cgroup").read_bytes().splitlines():
        if line.startswith(b"0::"):
            return Path(os.fsdecode(line[3:]))
    raise FileNotFoundError("the process has no cgroup v2 entry")


def _directory_identity(unit: str, path: Path, directory: int) -> RunSliceIdentity:
    stat = os.fstat(directory)
    return {"unit": unit, "path": str(path), "device": stat.st_dev, "inode": stat.st_ino}


def _open_directory(path: Path | str, *, parent: int | None = None) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def _read_cgroup_file(directory: int, name: str) -> bytes:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        return stream.read()


DETACHED_SLICE_ENV = "DETACHED_RUN_SLICE"
DETACHED_TEST_CONTROLLER_REGISTRY_ENV = "DETACHED_TEST_CONTROLLER_REGISTRY"
RUN_SLICE_RECORD_SUFFIX = ".run-slice"
GATE_CONTROLLER_ENV = "AWS_GATE_CONTROLLER_RECORD"
_GATE_UNIT = re.compile(r"cloud-(?:gate|paired-trial)-[0-9a-f]{32}")
_INVOCATION_ID = re.compile(r"[0-9a-f]{32}")


class UserUnitState(Enum):
    GONE = auto()
    ENDED = auto()
    LIVE = auto()


@dataclass(frozen=True)
class UserUnitReading:
    state: UserUnitState
    invocation: str
    description: str


def _user_runtime_directory() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def user_systemd_environment() -> dict[str, str]:
    """Reach the user manager from callers without a session environment."""
    return {**os.environ, "XDG_RUNTIME_DIR": _user_runtime_directory(), "LC_ALL": "C"}


def read_user_unit(unit: str, timeout: float) -> UserUnitReading:
    reply = subprocess.run(["systemctl", "--user", "show", "--all",
        "--property=LoadState,ActiveState,ControlGroup,Job,InvocationID,Description", unit],
        env=user_systemd_environment(), check=False, capture_output=True, text=True, timeout=timeout)
    fields = dict(line.split("=", 1) for line in reply.stdout.splitlines() if "=" in line)
    ended = (fields.get("ActiveState") in ("inactive", "failed") and fields.get("ControlGroup") == ""
             and fields.get("Job") in ("", "0"))
    if ended and fields.get("LoadState") == "not-found":
        return UserUnitReading(UserUnitState.GONE, "", "")
    if reply.returncode or not fields.get("LoadState") or not fields.get("ActiveState"):
        raise OSError(f"cannot read the unit state. {reply.stderr.strip()}")
    state = UserUnitState.ENDED if ended else UserUnitState.LIVE
    invocation = fields.get("InvocationID", "")
    if invocation == "0" * 32:
        invocation = ""
    if invocation and not _INVOCATION_ID.fullmatch(invocation):
        raise OSError("the unit has an invalid invocation ID")
    return UserUnitReading(state, invocation, fields.get("Description", ""))


def _absolute_path(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and "\x00" not in value and Path(value).is_absolute()


def _gate_controllers(root: Path, slice_name: str) -> Path:
    if not _is_run_slice_name(slice_name):
        raise SliceStopFailed(f"invalid run slice {slice_name!r}")
    return root / "claude-gate-controllers" / slice_name


def _test_controller_registry(slice_name: str) -> Path | None:
    test_root = run_folder_state.controller_test_root()
    if test_root is None:
        return None
    if (registry := _inherited_test_controller_registry(slice_name)) is not None:
        return registry
    runtime = Path(_user_runtime_directory())
    root = runtime if runtime.resolve().is_relative_to(test_root.resolve()) else test_root
    return _gate_controllers(root, slice_name)


def _inherited_test_controller_registry(slice_name: str) -> Path | None:
    inherited = run_folder_state.process_environment_value(DETACHED_TEST_CONTROLLER_REGISTRY_ENV)
    if _absolute_path(inherited) and (registry := Path(inherited)).name == slice_name:
        return registry
    return None


def _live_controller_registry(slice_name: str) -> Path:
    return _gate_controllers(Path(_user_runtime_directory()), slice_name)


def _gate_controller_registries(run_slice: RunSliceIdentity, *, test_registry: Path | None = None) -> tuple[Path, ...]:
    name = run_slice["unit"]
    if test_registry is not None:
        # A real gate can share its slice with tests that start separate controllers.
        return (_live_controller_registry(name), test_registry)
    return (_test_controller_registry(name) or _live_controller_registry(name),)


def _gate_controller_records(run_slice: RunSliceIdentity, **cleanup: Unpack[ControllerCleanup]) -> list[Path]:
    return [path for registry in _gate_controller_registries(run_slice, **cleanup)
            for path in _registry_entries(registry, ".controller") if not path.with_suffix(".unconfirmed").is_file()]


def _registry_entries(registry: Path, suffix: str) -> Generator[Path]:
    with suppress(FileNotFoundError):
        for path in registry.iterdir():
            if path.suffix == suffix:
                yield path


@dataclass(frozen=True)
class UnreadableGateControllerRecord:
    path: Path
    reason: str


@dataclass(frozen=True)
class UnconfirmedGateControllers:
    """Units without cleanup receipts and unreadable records for other marked units."""

    units: tuple[str, ...]
    unreadable_records: tuple[UnreadableGateControllerRecord, ...]


def unconfirmed_gate_controllers(run_slice: RunSliceIdentity,
                                 **cleanup: Unpack[ControllerCleanup]) -> UnconfirmedGateControllers:
    """Read the cleanup markers for a run slice."""
    records = sorted(path.with_suffix(".controller") for registry in _gate_controller_registries(run_slice, **cleanup)
                     for path in _registry_entries(registry, ".unconfirmed"))
    units: set[str] = set()
    unreadable_records: list[UnreadableGateControllerRecord] = []
    for record in records:
        try:
            units.add(GateController.read(record).unit)
        except (OSError, ValueError, RecursionError) as error:
            unreadable_records.append(UnreadableGateControllerRecord(record, str(error)))
    return UnconfirmedGateControllers(tuple(sorted(units)), tuple(unreadable_records))


def _saved_invocation(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""


def gate_controller_lock(folder: Path) -> Path:
    return folder / "controller-submission.lock"


def _controller_storage(folder: Path, slice_name: str, private_registry: Path | None) -> Path:
    if private_registry is not None and private_registry == _inherited_test_controller_registry(slice_name):
        # Keep the record, its receipts and its lock after the module removes the attempt folder.
        return private_registry / "records" / sha256(os.fsencode(folder)).hexdigest()
    return folder


@dataclass(frozen=True)
class GateController:
    unit: str
    timeout: float
    record: Path
    folder: Path
    slice_name: str = ""
    test_registry: str = ""

    @classmethod
    def register(cls, unit: str, timeout: float, folder: Path) -> GateController:
        folder = folder.resolve()
        slice_name = os.environ.get(DETACHED_SLICE_ENV, "")
        if slice_name:
            if not any(parent.name == slice_name and _is_run_slice_path(parent)
                       for parent in _cgroup_path(os.getpid()).parents):
                raise GateControllerStopFailed(f"{unit}: the caller is outside its run slice")
        private_registry = _test_controller_registry(slice_name) if slice_name else None
        test_registry = str(private_registry) if private_registry is not None else ""
        storage = _controller_storage(folder, slice_name, private_registry)
        controller = cls(unit, timeout, storage / (uuid4().hex + ".controller"), folder, slice_name, test_registry)
        fields = {
            "unit": unit, "timeout": timeout, "folder": str(folder), "slice": slice_name,
        }
        if test_registry:
            fields["test_registry"] = test_registry
        atomic_file.write_text_atomic(controller.record, json.dumps(fields), new_file_mode=0o600)
        if storage != folder:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / controller.record.name).symlink_to(controller.record)
            atomic_file.sync_folder(folder)
        if slice_name:
            registry = private_registry or _live_controller_registry(slice_name)
            registry.mkdir(parents=True, exist_ok=True)
            (registry / controller.record.name).symlink_to(controller.record)
            atomic_file.sync_folder(registry)
        return controller

    @classmethod
    def read(cls, record: Path) -> GateController:
        record = record.resolve(strict=True)
        value = cast(object, json.loads(record.read_text()))
        if isinstance(value, dict):
            fields = cast(dict[object, object], value)
            slice_name = fields.get("slice", "")
            test_registry = fields.get("test_registry", "")
            match fields:
                case {"unit": str(unit), "timeout": int(timeout) | float(timeout), "folder": str(folder)} if (
                        _GATE_UNIT.fullmatch(unit) and type(timeout) is not bool and 0 < timeout < float("inf")
                        and Path(folder).is_absolute() and "\x00" not in folder
                        and isinstance(test_registry, str) and (not test_registry or _absolute_path(test_registry))
                        and isinstance(slice_name, str) and (not slice_name or _is_run_slice_name(slice_name))):
                    return cls(unit, timeout, record, Path(folder), slice_name, test_registry)
                case _:
                    pass
        raise ValueError(f"{record}: invalid gate controller record")

    @property
    def description(self) -> str:
        return f"Gate controller {self.record.stem}"

    def _forget_index(self) -> None:
        if self.slice_name:
            registry = Path(self.test_registry) if self.test_registry else _live_controller_registry(self.slice_name)
            index = registry / self.record.name
            index.unlink(missing_ok=True)

    def _forget(self) -> None:
        self._forget_index()
        if self.record.parent != self.folder:
            (self.folder / self.record.name).unlink(missing_ok=True)
        self.record.unlink(missing_ok=True)
        for suffix in (".stop", ".started", ".clean", ".ended"):
            self.record.with_suffix(suffix).unlink(missing_ok=True)

    def _has_receipt(self, invocation: str) -> bool:
        with suppress(UnicodeError):
            return bool(_INVOCATION_ID.fullmatch(invocation) and
                        _saved_invocation(self.record.with_suffix(".clean")) == invocation)
        return False

    def _has_end(self, invocation: str) -> bool:
        if invocation and not _INVOCATION_ID.fullmatch(invocation):
            return False
        with suppress(FileNotFoundError, UnicodeError):
            return self.record.with_suffix(".ended").read_text(encoding="ascii") == invocation + "\n"
        return False

    @classmethod
    def pending_in(cls, folder: Path) -> Generator[GateController]:
        """Read controller records whose invocation has no receipt or end record."""
        try:
            records = [path for path in folder.iterdir() if path.suffix == ".controller"]
        except FileNotFoundError:
            return
        for record in records:
            controller = cls.read(record)
            if controller.folder != folder.resolve():
                raise ValueError(f"{record}: the gate controller names a different folder")
            invocation = (_saved_invocation(controller.record.with_suffix(".started"))
                          or _saved_invocation(controller.record.with_suffix(".stop")))
            if not (controller._has_receipt(invocation) or controller._has_end(invocation)):
                yield controller

    @classmethod
    def submit(cls, unit: str, timeout: float, folder: Path, start: Callable[[GateController], int], *,
               registration: AbstractContextManager[None]) -> int:
        """Submit and check the unit under the same lock as a stop."""
        folder = folder.resolve()
        folder.mkdir(parents=True, exist_ok=True)
        slice_name = os.environ.get(DETACHED_SLICE_ENV, "")
        private_registry = _test_controller_registry(slice_name) if slice_name else None
        storage = _controller_storage(folder, slice_name, private_registry)
        storage.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(gate_controller_lock(storage), wait=False) as access:
            if access is file_lock.LockResult.BUSY:
                raise GateControllerBusy(f"{unit}: the controller submission is busy")
            with registration:
                try:
                    controller = cls.register(unit, timeout, folder)
                except GateControllerStopFailed:
                    raise
                except OSError as error:
                    raise GateControllerRegistrationFailed(f"{unit}: {error}") from error
            try:
                status = start(controller)
            except BaseException as interrupted:
                with cancellation.defer_cleanup_signals():
                    try:
                        controller._stop_locked()
                    except GateControllerStopFailed as error:
                        print(f"Gate controller stop failed. {error}", file=sys.stderr, flush=True)
                        raise interrupted from error
                raise
            with cancellation.defer_cleanup_signals():
                invocation = _saved_invocation(controller.record.with_suffix(".started"))
                if controller._has_receipt(invocation):
                    controller._forget()
                else:
                    controller._stop_locked()
            return status

    def stop(self, *, wait_for_submission: bool = False) -> None:
        """Stop the recorded invocation while submissions are excluded.

        With `wait_for_submission`, a submission that is stopping its own unit holds the lock for up to
        the controller stop limit; the call waits for that stop instead of reporting busy.
        """
        timeout = self.timeout if wait_for_submission else 0.0
        with file_lock.exclusive_within(gate_controller_lock(self.record.parent), timeout) as access:
            if access is file_lock.LockResult.BUSY:
                raise GateControllerBusy(f"{self.unit}: the controller submission is busy")
            if self.record.is_file():
                self._stop_locked()

    def _stop_locked(self) -> None:
        deadline = time.monotonic() + self.timeout

        def remaining() -> float:
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise OSError("the stop deadline expired")
            return seconds

        try:
            intent = self.record.with_suffix(".stop")
            _ = atomic_file.create_text_atomic(intent, "")
            started = _saved_invocation(self.record.with_suffix(".started"))
            invocation = started or _saved_invocation(intent)
            if invocation and not _INVOCATION_ID.fullmatch(invocation):
                raise OSError("the saved invocation ID is invalid")
            end = self.record.with_suffix(".ended")
            if not self._has_end(invocation):
                unit = read_user_unit(self.unit, remaining())
                # A delayed worker may not have written its start record yet.
                if not invocation and unit.description == self.description:
                    invocation = unit.invocation
                if unit.state is UserUnitState.LIVE and not unit.invocation:
                    raise OSError("the unit has not reported its invocation ID")
                if unit.state is UserUnitState.LIVE and unit.invocation == invocation:
                    atomic_file.write_text_atomic(intent, invocation + "\n")
                    reply = subprocess.run(["systemctl", "--user", "stop", self.unit],
                                           env=user_systemd_environment(), check=False, capture_output=True,
                                           text=True, timeout=remaining())
                    after = read_user_unit(self.unit, remaining())
                    if after.state is UserUnitState.LIVE and (not after.invocation or after.invocation == invocation):
                        raise OSError(f"the unit did not end. {reply.stderr.strip()}")
                if not self._has_receipt(invocation):
                    if invocation and not started:
                        atomic_file.write_text_atomic(intent, invocation + "\n")
                    atomic_file.write_text_atomic(end, invocation + "\n", new_file_mode=0o600)
            if self._has_receipt(invocation):
                self._forget()
                return
            if not invocation:
                self._forget_index()
                return
        except (OSError, subprocess.SubprocessError) as error:
            raise GateControllerStopFailed(f"{self.unit}: {error}") from error
        raise GateControllerCleanupUnconfirmed(
            f"{self.unit}: AWS cleanup is not confirmed. No cleanup receipt for {invocation}.")


def start_gate_controller() -> bool:
    """Save the worker's invocation before it can use AWS."""
    value = os.environ.get(GATE_CONTROLLER_ENV)
    if not value:
        return True
    record = Path(value)
    fence = record.with_suffix(".stop")
    invocation = os.environ.get("INVOCATION_ID", "")
    if not _INVOCATION_ID.fullmatch(invocation) or fence.exists() or not record.is_file():
        return False
    started = record.with_suffix(".started")
    saved = atomic_file.create_text_atomic(started, invocation + "\n")
    return (saved or _saved_invocation(started) == invocation) and not fence.exists() and record.is_file()


def record_gate_controller_cleanup() -> None:
    value = os.environ.get(GATE_CONTROLLER_ENV)
    if value and (record := Path(value)).is_file():
        invocation = os.environ.get("INVOCATION_ID", "")
        if not _INVOCATION_ID.fullmatch(invocation):
            raise OSError("ExecStopPost has no invocation ID")
        atomic_file.write_text_atomic(record.with_suffix(".clean"), invocation + "\n", new_file_mode=0o600)


def stop_gate_controllers(run_slice: RunSliceIdentity, **cleanup: Unpack[ControllerCleanup]) -> None:
    """Stop the registered AWS controllers after the local processes end."""
    failures: list[str] = []
    for path in _gate_controller_records(run_slice, **cleanup):
        try:
            try:
                controller = GateController.read(path)
            except FileNotFoundError:
                # The holder's stop removes the registry link before the record: a removed link ended.
                if not path.is_symlink():
                    continue
                raise
            controller.stop(wait_for_submission=True)
        except GateControllerCleanupUnconfirmed as error:
            print(str(error), file=sys.stderr, flush=True)
            atomic_file.write_text_atomic(path.with_suffix(".unconfirmed"), str(error) + "\n", new_file_mode=0o600)
        except (OSError, ValueError, RecursionError) as error:
            failures.append(str(error))
    if failures:
        raise GateControllerStopFailed("\n".join(failures))


def scope_slice_args(default: str = "", *, environment: Mapping[str, str] = os.environ) -> list[str]:
    """Use the detached run slice or the caller's usual slice."""
    name = environment.get(DETACHED_SLICE_ENV) or default
    return [f"--slice={name}"] if name else []


def _is_run_slice_name(name: str) -> bool:
    prefix = "builds-detached-"
    suffix = name.removeprefix(prefix).removesuffix(".slice")
    return name.startswith(prefix) and name.endswith(".slice") and suffix.isascii() and suffix.isalnum()


def _is_run_slice_path(path: Path) -> bool:
    return (path.anchor == "/" and ".." not in path.parts and "\x00" not in str(path) and path.suffix == ".slice"
            and _is_run_slice_name(path.name)
            and path.parent.name == "builds-detached.slice" and path.parent.parent.name == "builds.slice")


def command_slice(pid: int, scope: ScopeUnit) -> RunSliceIdentity:
    """Identify the run slice while the launcher is in its command scope."""
    if sys.platform != "linux":
        raise SliceStopFailed("run slices require Linux")
    path = _cgroup_path(pid)
    if (path.name != scope.unit or path.suffix != ".scope" or path.parent.name != scope.slice
            or not _is_run_slice_path(path.parent)):
        raise ValueError("the command did not enter its dedicated slice")
    directory = _open_directory(CGROUP_ROOT / path.parent.relative_to("/"))
    try:
        child = _open_directory(path.name, parent=directory)
        try:
            if pid not in _cgroup_pids(child):
                raise ProcessLookupError("the launcher is outside its command scope")
        finally:
            os.close(child)
        return _directory_identity(scope.slice, path.parent, directory)
    finally:
        os.close(directory)


def _unlink_held_run_lock(lock_path: Path, identity: os.stat_result) -> None:
    """Unlink the path if it names the inode that the caller holds."""
    with suppress(FileNotFoundError):
        if os.path.samestat(identity, lock_path.lstat()):
            lock_path.unlink()


def remove_idle_run_lock(lock_path: Path) -> None:
    """Remove a lock for a pruned run if no other holder has it."""
    try:
        lock = lock_path.open("r")
    except FileNotFoundError:
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        _unlink_held_run_lock(lock_path, os.fstat(lock.fileno()))


@contextmanager
def run_file_lock(record: Path, lock_path: Path, *, blocking: bool = True, create: bool = True) -> Generator[bool]:
    """Lock the current file for a run. Clean it up if the record is gone."""
    while True:
        try:
            lock = lock_path.open("a" if create else "r")
        except FileNotFoundError:
            if blocking and create:
                raise
            yield False
            return
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                if blocking:
                    raise
                yield False
                return
            identity = os.fstat(lock.fileno())
            # Pruning can unlink the file while an opener waits for flock.
            try:
                current = lock_path.stat()
            except FileNotFoundError:
                continue
            if not os.path.samestat(identity, current):
                continue
            try:
                yield True
            finally:
                if not record.exists():
                    _unlink_held_run_lock(lock_path, identity)
                else:
                    # Prune can skip this lock after the record check and before close.
                    lock.close()
                    if not record.exists():
                        remove_idle_run_lock(lock_path)
            return


def detached_test_registry(record: Path, slice_name: str) -> Path:
    return _gate_controllers(record.resolve().parent, slice_name)


def publish_run_slice(record: Path, scope: ScopeUnit) -> None:
    """Save the run slice before it execs the command."""
    with run_file_lock(record, record.with_suffix(".record.lock")):
        fields = cast(dict[str, object], json.loads(record.read_text()))
        if fields.get("run_id") != record.stem or fields.get("status") != "running" or fields.get("stop_reason"):
            raise ValueError("the run is no longer starting")
        identity = command_slice(os.getpid(), scope)
        fields["command_slice"] = identity
        fields[_TEST_REGISTRY_FIELD] = str(detached_test_registry(record, scope.slice))
        # Index the record before the command can start.
        _ = atomic_file.create_text_atomic(record.with_suffix(RUN_SLICE_RECORD_SUFFIX), "")
        atomic_file.write_text_atomic(record, json.dumps(fields, indent=2, sort_keys=True))


def launch_in_slice(record: Path, scope: ScopeUnit, command: list[str]) -> int:
    try:
        publish_run_slice(record, scope)
    except (OSError, ValueError) as error:
        print(f"detached_runs: command scope did not start: {error}", file=sys.stderr)
        return 125
    try:
        os.environ[DETACHED_SLICE_ENV] = scope.slice
        os.environ[DETACHED_TEST_CONTROLLER_REGISTRY_ENV] = str(detached_test_registry(record, scope.slice))
        os.execvp(command[0], command)
    except OSError as error:
        print(f"detached_runs: command did not start: {error}", file=sys.stderr)
        return 127


def _open_saved_slice(scope: RunSliceIdentity) -> int:
    if sys.platform != "linux":
        raise SliceStopFailed("run slices require Linux")
    path = Path(scope["path"])
    if path.name != scope["unit"] or not _is_run_slice_path(path):
        raise SliceStopFailed("cannot open run slice: invalid run slice path")
    try:
        directory = _open_directory(CGROUP_ROOT / path.relative_to("/"))
    except FileNotFoundError as error:
        raise _SliceRemoved from error
    except OSError as error:
        raise SliceStopFailed(f"cannot open run slice: {error}") from error
    identity = _directory_identity(scope["unit"], path, directory)
    if (identity["device"], identity["inode"]) != (scope["device"], scope["inode"]):
        os.close(directory)
        raise _SliceIdentityChanged("cannot open run slice: the directory identity changed")
    return directory


def _check_saved_slice(scope: RunSliceIdentity) -> None:
    os.close(_open_saved_slice(scope))


def slice_has_ended(scope: RunSliceIdentity, **cleanup: Unpack[ControllerCleanup]) -> bool:
    """Use the kernel event for the full run slice."""
    with suppress(_SliceRemoved), _slice_events(scope) as (_, descriptor):
        if not _slice_is_empty(scope, descriptor):
            return False
    return not _gate_controller_records(scope, **cleanup)


@contextmanager
def _slice_events(scope: RunSliceIdentity) -> Generator[tuple[int, int]]:
    directory = _open_saved_slice(scope)
    try:
        try:
            descriptor = os.open("cgroup.events", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        except OSError as error:
            _check_saved_slice(scope)
            raise SliceStopFailed(f"cannot read cgroup.events: {error}") from error
        try:
            yield directory, descriptor
        finally:
            os.close(descriptor)
    finally:
        os.close(directory)


def _slice_is_empty(scope: RunSliceIdentity, descriptor: int) -> bool:
    try:
        lines = os.pread(descriptor, 4096, 0).splitlines()
        if b"populated 0" in lines:
            return True
        if b"populated 1" in lines:
            return False
        raise ValueError("no populated field in cgroup.events")
    except (OSError, ValueError) as error:
        _check_saved_slice(scope)
        raise SliceStopFailed(f"cannot read cgroup.events: {error}") from error


def _cgroup_pids(directory: int) -> set[int]:
    return {int(pid) for pid in _read_cgroup_file(directory, "cgroup.procs").split()}


def _cgroup_processes(directory: int) -> set[ProcessLifetime]:
    processes: set[ProcessLifetime] = set()
    for pid in _cgroup_pids(directory):
        started = process_start.proc_table_start(pid, PROC)
        if isinstance(started, process_start.Started):
            processes.add(ProcessLifetime(pid, started.start))
    with os.scandir(directory) as entries:
        children = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
    for name in children:
        try:
            child = _open_directory(name, parent=directory)
        except (FileNotFoundError, NotADirectoryError):
            continue
        try:
            processes.update(_cgroup_processes(child))
        except FileNotFoundError:
            pass
        finally:
            os.close(child)
    return processes


def _in_slice(process: ProcessLifetime, scope: RunSliceIdentity) -> bool:
    with suppress(FileNotFoundError, ProcessLookupError):
        path = _cgroup_path(process.pid)
        return path.is_relative_to(scope["path"])
    return False


def _term_slice(directory: int, scope: RunSliceIdentity) -> None:
    try:
        members = _cgroup_processes(directory)
    except (OSError, ValueError):
        # The event file still controls escalation when the member scan fails.
        _check_saved_slice(scope)
        return
    for process in members:
        try:
            with pin_process(process) as descriptor:
                if _in_slice(process, scope):
                    signal.pidfd_send_signal(descriptor, signal.SIGTERM)
        except OSError:
            continue


def slice_processes_end_by(scope: RunSliceIdentity, deadline: float) -> bool:
    """Wait for the kernel to report that the run slice has no processes."""
    with suppress(_SliceRemoved), _slice_events(scope) as (_, descriptor):
        return _slice_ends_on(scope, descriptor, deadline)
    return True


def slice_ends_by(scope: RunSliceIdentity, deadline: float, **cleanup: Unpack[ControllerCleanup]) -> bool:
    return slice_processes_end_by(scope, deadline) and not _gate_controller_records(scope, **cleanup)


def _wait_slice_event(descriptor: int, seconds: float) -> None:
    events = select.poll()
    events.register(descriptor, select.POLLPRI)
    _ = events.poll(seconds * 1000)


def _slice_ends_on(scope: RunSliceIdentity, descriptor: int, deadline: float) -> bool:
    while not _slice_is_empty(scope, descriptor):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        _wait_slice_event(descriptor, remaining)
    return True


def stop_slice(run_slice: RunSliceIdentity, grace: float, kill_grace: float,
               **cleanup: Unpack[ControllerCleanup]) -> None:
    """Send TERM, then kill the slice if it stays populated through the grace period."""
    _stop_slice_processes(run_slice, grace, kill_grace, **cleanup)
    stop_gate_controllers(run_slice, **cleanup)


def _controller_stop_seconds(run_slice: RunSliceIdentity, **cleanup: Unpack[ControllerCleanup]) -> float:
    """The longest stop limit of the slice's registered AWS gate controllers, or zero."""
    limits = [0.0]
    for path in _gate_controller_records(run_slice, **cleanup):
        with suppress(OSError, ValueError, RecursionError):
            limits.append(GateController.read(path).timeout)
    return max(limits)


def _term_grace(run_slice: RunSliceIdentity, grace: float, **cleanup: Unpack[ControllerCleanup]) -> float:
    """A slice process that stops an AWS gate controller after TERM gets that controller's stop limit."""
    controller_seconds = _controller_stop_seconds(run_slice, **cleanup)
    if controller_seconds:
        print(f"{run_slice['unit']}: waiting up to {grace + controller_seconds:.0f} s for the AWS gate "
              + "controller stop before KILL", file=sys.stderr, flush=True)
    return grace + controller_seconds


def _stop_slice_processes(run_slice: RunSliceIdentity, grace: float, kill_grace: float,
                          **cleanup: Unpack[ControllerCleanup]) -> None:
    if not supported():
        raise SliceStopFailed("this system does not support pidfd stop")
    with suppress(_SliceRemoved), _slice_events(run_slice) as (directory, events):
        if _slice_is_empty(run_slice, events):
            return
        _term_slice(directory, run_slice)
        if _slice_ends_on(run_slice, events, time.monotonic() + _term_grace(run_slice, grace, **cleanup)):
            return
        try:
            descriptor = os.open("cgroup.kill", os.O_WRONLY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                _ = os.write(descriptor, b"1\n")
            finally:
                os.close(descriptor)
        except OSError as error:
            if _slice_is_empty(run_slice, events):
                return
            raise SliceStopFailed(f"cgroup.kill failed: {error}") from error
        if not _slice_ends_on(run_slice, events, time.monotonic() + kill_grace):
            raise SliceStopFailed("the slice remains populated after KILL")


def release_slice(run_slice: RunSliceIdentity) -> SliceRelease:
    """Stop the unit of an empty run slice, so that systemd removes it.

    systemd keeps an implicit slice unit active after its last scope ends.
    On 2026-11-29 natedev held 4862 empty run slices.
    A slice that still holds a process keeps its unit.
    """
    if sys.platform != "linux" or os.stat(SYSTEM_CGROUP_ROOT).st_dev != run_slice["device"]:
        # systemd has a unit only for a slice in the system cgroup tree.
        return SliceRelease.COMPLETE
    try:
        with _slice_events(run_slice) as (_, events):
            if not _slice_is_empty(run_slice, events):
                return SliceRelease.POPULATED
    except (_SliceRemoved, _SliceIdentityChanged):
        return SliceRelease.COMPLETE
    if _gate_controller_records(run_slice):
        # A gate controller still holds the slice. The retry index keeps it.
        return SliceRelease.POPULATED
    for records in _gate_controller_registries(run_slice):
        with suppress(FileNotFoundError):
            if not any(records.iterdir()):
                records.rmdir()
    try:
        stopped = subprocess.run(["systemctl", "--user", "--no-block", "stop", "--", run_slice["unit"]],
                                 capture_output=True, text=True, check=False, env=user_systemd_environment())
    except OSError as error:
        raise SliceStopFailed(f"cannot stop the slice unit: {error}") from error
    if stopped.returncode != 0:
        raise SliceStopFailed(f"systemctl stop exited {stopped.returncode}: {stopped.stderr.strip()}")
    return SliceRelease.COMPLETE


def stop_group(leader: ProcessLifetime, number: int) -> None:
    """Signal the original group while the leader identity matches."""
    reached = False
    with pin_process(leader) as leader_fd:
        members = _members(leader.pid)
        _require_live(leader)
        for member in members:
            if member.pid == leader.pid:
                continue
            with suppress(ProcessLookupError, PermissionError):
                with pin_process(member) as descriptor:
                    signal.pidfd_send_signal(descriptor, number)
                    reached = True
        try:
            signal.pidfd_send_signal(leader_fd, number)
        except (ProcessLookupError, PermissionError):
            if not reached:
                raise
