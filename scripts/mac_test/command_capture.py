"""Run a command with a deadline and a shared launch gate."""
from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
import signal
import subprocess
import sys
from threading import Event, Lock
from typing import override

from scripts.lib import build_folders, conf, process_group
from scripts.mac_test.claim_state import ClaimReleaseDeadline
from scripts.mac_test.mac_transport import CommandOutput

STALL_TIMEOUT_KEY = "stall_timeout_seconds"


@dataclass(frozen=True)
class CommandTimeLimit:
    """Maximum seconds allowed for one child command."""

    seconds: float


class NoCommandTimeLimit:
    """A child command allowed to run until it completes."""


NO_COMMAND_TIME_LIMIT = NoCommandTimeLimit()

class CommandTimedOut:
    """A command that exceeded its assigned time."""


class CommandCouldNotStart:
    """A command whose process could not be created."""


CapturedCommandResult = CommandOutput | CommandTimedOut | CommandCouldNotStart
COMMAND_TIMED_OUT = CommandTimedOut()
COMMAND_COULD_NOT_START = CommandCouldNotStart()


CommandDeadline = CommandTimeLimit | ClaimReleaseDeadline | NoCommandTimeLimit


class IdleProcess:
    """No child process is active."""


@dataclass(frozen=True)
class RunningProcess:
    """The child process currently owned by the runner."""

    process: subprocess.Popen[str] | subprocess.Popen[bytes]

    def kill(self) -> None:
        self.process.kill()


class RunningProcessGroup(RunningProcess):
    """The child leads its own process group."""

    @override
    def kill(self) -> None:
        with suppress(ProcessLookupError):
            process_group.send_process_group(self.process.pid, signal.SIGKILL)


IDLE_PROCESS = IdleProcess()


class CaptureStopped(RuntimeError):
    """The owner stopped the background command."""


class CaptureLaunchGate:
    """Allow controllers to share one boundary for process launch."""

    def __init__(self) -> None:
        self.closed: Event = Event()
        self._lock: Lock = Lock()

    @contextmanager
    def starting(self) -> Generator[None]:
        with self._lock:
            if self.closed.is_set():
                raise CaptureStopped("The service is closing.")
            yield

    def close(self) -> None:
        with self._lock:
            self.closed.set()


CAPTURE_OWNER: ContextVar[CommandCapture | None] = ContextVar("offload_capture_owner", default=None)


class FloorLockMode(Enum):
    WAIT = "wait"
    RETURN_SHORT = "return short"


class RsyncStallLimit(Enum):
    CONFIGURED = "configured"
    UNLIMITED = "unlimited"


class ClaimInProgress:
    """The controller must finish the local claim before it handles a signal."""


ActiveProcess = IdleProcess | RunningProcess | ClaimInProgress


class CommandCapture:
    """Own one child command and its process group."""

    def __init__(self, *, floor_lock_mode: FloorLockMode = FloorLockMode.WAIT,
                 launch_gate: CaptureLaunchGate | None = None,
                 rsync_stall_limit: RsyncStallLimit = RsyncStallLimit.CONFIGURED) -> None:
        self.active: ActiveProcess = IDLE_PROCESS
        self.floor_lock_mode: FloorLockMode = floor_lock_mode
        self.rsync_stall_limit: RsyncStallLimit = rsync_stall_limit
        self._capture_lock: Lock = Lock()
        self._capture_closed: bool = False
        self._launch_gate: CaptureLaunchGate | None = launch_gate

    @contextmanager
    def own_captures(self) -> Generator[None]:
        """Own commands started by the current background operation."""
        token = CAPTURE_OWNER.set(self)
        try:
            yield
        finally:
            CAPTURE_OWNER.reset(token)

    def close_captures(self) -> None:
        """Stop the active group and prevent another command from starting."""
        with self._capture_lock:
            self._capture_closed = True
            if isinstance(self.active, RunningProcessGroup):
                process_group.stop_process_group(self.active.process)

    def owns_capture(self, pid: int) -> bool:
        """Check the PID of the child that this controller started."""
        with self._capture_lock:
            return isinstance(self.active, RunningProcessGroup) and self.active.process.pid == pid

    def capture(
        self,
        arguments: Sequence[str],
        deadline: CommandDeadline = NO_COMMAND_TIME_LIMIT,
        *,
        stdin: int | None = None,
        environment: Mapping[str, str] | None = None,
        errors: str = "strict",
        pass_fds: tuple[int, ...] = (),
        directory_fd: int | None = None,
    ) -> CapturedCommandResult:
        """Run one child and capture its output.

        Known limit: a signal inside subprocess.Popen, or before its handle is assigned, can leave
        the child running. A second signal while the launch guard reaps the child can do the same.
        """
        if arguments[0] == "rsync":
            stall_option: tuple[str, ...] = ()
            if self.rsync_stall_limit is RsyncStallLimit.CONFIGURED:
                stall_seconds = conf.read("build_targets").whole(STALL_TIMEOUT_KEY)
                stall_option = (f"--timeout={stall_seconds}",)
            arguments = [*arguments[:2], "--stats", *arguments[2:-2], *stall_option, *arguments[-2:]]
        if directory_fd is not None:
            launcher = "import os, sys; os.fchdir(int(sys.argv[1])); os.execvp(sys.argv[2], sys.argv[2:])"
            arguments = [sys.executable, "-I", "-S", "-c", launcher, str(directory_fd), *arguments]
            pass_fds = (*pass_fds, directory_fd)
        if isinstance(deadline, ClaimReleaseDeadline) and deadline.remaining() <= 0:
            return COMMAND_TIMED_OUT
        background = CAPTURE_OWNER.get()
        owner = background if background is not None else self
        group = background is not None or isinstance(deadline, ClaimReleaseDeadline)
        with owner._capture_lock, owner._launch_gate.starting() if owner._launch_gate is not None else nullcontext():
            if owner._capture_closed:
                raise CaptureStopped
            process: subprocess.Popen[bytes] | None = None
            try:
                with build_folders.child_publication_descriptors((), pass_fds) as descriptors:
                    process = subprocess.Popen(
                        arguments,
                        stdin=stdin,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        start_new_session=group,
                        env=environment,
                        pass_fds=descriptors,
                    )
                active = RunningProcessGroup(process) if group else RunningProcess(process)
                owner.active = active
            except BaseException as error:
                if process is None:
                    if isinstance(error, OSError):
                        return COMMAND_COULD_NOT_START
                    raise
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        if group:
                            process_group.send_process_group(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                    _ = process.wait()
                owner.active = IDLE_PROCESS
                raise
        try:
            try:
                timeout = (deadline.remaining() if isinstance(deadline, ClaimReleaseDeadline)
                           else deadline.seconds if isinstance(deadline, CommandTimeLimit) else None)
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as error:
                active.kill()
                # A descendant may still hold a pipe open after the command ends.
                for pipe in (process.stdout, process.stderr):
                    if pipe is not None:
                        pipe.close()
                _ = process.wait()
                self.observe_command(arguments, error.stdout or b"", error.stderr or b"", complete=False)
                return COMMAND_TIMED_OUT
            self.observe_command(arguments, stdout, stderr)
            return CommandOutput(process.returncode, stdout.decode(errors=errors), stderr.decode(errors=errors))
        finally:
            with owner._capture_lock:
                owner.active = IDLE_PROCESS
                if owner._capture_closed:
                    raise CaptureStopped

    def observe_command(self, arguments: Sequence[str], stdout: bytes, stderr: bytes, *, complete: bool = True) -> None:
        """Only offload controllers record SSH and rsync traffic."""
        del arguments, stdout, stderr, complete
