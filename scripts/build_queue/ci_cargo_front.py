#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Hold admission while a CI cargo call and its descendants run."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Generator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
import ctypes
from dataclasses import dataclass, field
from functools import partial
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from typing import BinaryIO, cast
from urllib.parse import quote
import uuid


from scripts.build_queue import admission_client as client
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_records as records
from scripts.build_queue import progress_profile as progress
from scripts.build_queue import queue_place
from scripts.build_queue import step_estimator
from scripts.buildlog import parse
from scripts.lib import cancellation, process_start
from scripts.lib.descendants import adopt_descendants


PR_SET_PDEATHSIG = 1
LIBC = ctypes.CDLL(None, use_errno=True)
MAC_RUNNER_OWNERS = "CI_CARGO_RUNNER_OWNERS"
RUNNER_INTERRUPTS = {signal.SIGTERM, signal.SIGHUP}


@dataclass(frozen=True)
class JobTemporaryFolder:
    """Put counter files in the job's default temporary folder."""


def building_call(arguments: Sequence[str]) -> bool:
    index = parse.cargo_subcommand_index(arguments)
    if index is None:
        return False
    value = arguments[index]
    for argument in arguments[index + 1:]:
        if argument == "--":
            break
        if argument in ("-h", "--help") or (value != "install" and argument in ("-V", "--version")):
            return False
    return value in parse.CARGO_BUILD_VERBS


def cargo_path(explicit: str, front: Path) -> tuple[str, str]:
    """Keep job tools on PATH and remove folders that would call the front again."""
    front = front.resolve()
    entries: list[str] = []
    command = ""
    for entry in os.get_exec_path():
        folder = Path(entry or ".")
        if folder.resolve() == front.parent:
            continue
        candidate = folder / "cargo"
        executable = candidate.is_file() and os.access(candidate, os.X_OK)
        if executable and candidate.resolve() == front:
            continue
        entries.append(entry)
        if not command and executable:
            command = str(candidate.absolute())
    if explicit:
        command = str(Path(explicit).absolute())
        directory = str(Path(command).parent)
        entries = [directory, *(entry for entry in entries if entry != directory)]
    if command:
        return command, os.pathsep.join(entries)
    raise FileNotFoundError("cargo: no cargo executable after the admission front")


def capture_progress(stream: int, sidecar: Path) -> None:
    parser = progress.CounterParser()
    while data := os.read(stream, 65536):
        _ = os.write(sys.stderr.fileno(), data)
        counter = parser.consume(data.decode(errors="replace"), complete=False)
        if isinstance(counter, progress.ProgressCounter):
            progress.publish_counter(sidecar, counter)
            progress.progress_path(sidecar, "json").chmod(0o644)
        else:
            progress.progress_path(sidecar, "json").unlink(missing_ok=True)


@dataclass
class RunnerInterrupt:
    wake_signal: signal.Signals
    number: int = 0
    process: subprocess.Popen[bytes] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    ending: threading.Event = field(default_factory=threading.Event)
    waiter: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self.waiter = threading.Thread(target=self.forward, daemon=True)

    def cancel_locked(self, number: int) -> None:
        if not self.number:
            self.number = number
        process = self.process
        if process is None or process.returncode is not None:
            return
        try:
            # The main thread must detach this child before it reaps it.
            if not process_start.wait_for_child_exit(process.pid, block=False):
                os.kill(process.pid, signal.SIGKILL)
        except (ChildProcessError, ProcessLookupError):
            pass
        except OSError as error:
            print(f"cargo: cannot cancel child {process.pid}: {error}", file=sys.stderr)

    def receive_locked(self, signals: set[signal.Signals]) -> None:
        """Collect pending cancellation under the same lock as the status read."""
        while pending := signals.intersection(cast(set[signal.Signals], signal.sigpending())):
            self.cancel_locked(signal.sigwait(pending))

    def forward(self) -> None:
        watched = RUNNER_INTERRUPTS | {self.wake_signal}
        while True:
            number = signal.sigwait(watched)
            with self.lock:
                if number in RUNNER_INTERRUPTS:
                    self.cancel_locked(number)
                elif self.ending.is_set():
                    self.receive_locked(RUNNER_INTERRUPTS)
                    return

    def finish_waiting(self) -> None:
        """Join the waiter before the main thread checks for pending signals."""
        with self.lock:
            thread_id = self.waiter.ident
            if thread_id is None or not self.waiter.is_alive():
                return
            self.ending.set()
            signal.pthread_kill(thread_id, self.wake_signal)
        self.waiter.join()

    def attach(self, process: subprocess.Popen[bytes]) -> None:
        with self.lock:
            self.process = process
            if self.number:
                self.cancel_locked(self.number)

    def detach(self) -> None:
        with self.lock:
            self.process = None

    def exit_status(self, status: int, *, signals: set[signal.Signals] = RUNNER_INTERRUPTS) -> int:
        with self.lock:
            if not self.waiter.is_alive():
                self.receive_locked(signals)
            return 128 + self.number if self.number else status

    def release_status(self, status: int) -> int:
        """Collect cancellation while release blocks its signals."""
        signals = RUNNER_INTERRUPTS
        if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
            signals = signals | {signal.SIGINT}
        return self.exit_status(status, signals=signals)


@contextmanager
def watch_runner_interrupt() -> Generator[RunnerInterrupt]:
    wake_signal = signal.SIGCONT if signal.getsignal(signal.SIGUSR2) == signal.SIG_IGN else signal.SIGUSR2
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, RUNNER_INTERRUPTS | {wake_signal})
    interrupt = RunnerInterrupt(wake_signal)
    try:
        cancellation.start_masked_thread(interrupt.waiter)
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, blocked | RUNNER_INTERRUPTS)
        yield interrupt
    finally:
        try:
            interrupt.finish_waiting()
        finally:
            _ = signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def end_with_front(front_pid: int) -> None:
    if LIBC.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        os._exit(1)
    if os.getppid() != front_pid:
        os._exit(1)


@contextmanager
def watch_mac_runner(owner: str, timeout: float) -> Generator[BinaryIO]:
    """Stop the marked process tree if the front loses its writer."""
    floor = process_start.darwin_process_identity(os.getpid()).unique_id
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb") as writer:
        with os.fdopen(read_fd, "rb") as reader:
            watch = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                                      "--watch-runner", owner, str(timeout), str(floor)],
                                     stdin=reader, stdout=subprocess.DEVNULL, start_new_session=True)
        try:
            yield writer
        finally:
            try:
                writer.close()
            finally:
                try:
                    status = watch.wait(timeout=timeout + 10)
                except subprocess.TimeoutExpired:
                    try:
                        watch.kill()
                    finally:
                        _ = watch.wait(timeout=queue_place.TERMINATION_WAIT_SECONDS)
                    raise
                if status:
                    raise RuntimeError(f"the cargo owner watch exited with status {status}")


def remove_abandoned_folders(shared_folder: Path) -> None:
    """Remove this user's shared admission folders when their owners are not live."""
    uid = os.getuid()
    prefix = f"build-admission-ci-{uid}-"
    with os.scandir(shared_folder) as entries:
        for entry in entries:
            if not entry.name.startswith(prefix):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False) or entry.stat(follow_symlinks=False).st_uid != uid:
                    continue
                owner = entry.name[len(prefix):].split("-", 2)
                if len(owner) == 3 and owner[0].isdecimal():
                    identity = process_start.host_process_start(int(owner[0]))
                    if isinstance(identity, process_start.Unreadable):
                        continue
                    if isinstance(identity, process_start.Started) and owner[1] in (
                            identity.start, quote(identity.start, safe="")):
                        continue
                shutil.rmtree(entry.path)
            except FileNotFoundError:
                pass


def run_cargo(command: str, arguments: Sequence[str], child_path: str,
              shared_folder: Path | JobTemporaryFolder) -> int:
    pid = os.getpid()
    start = records.process_start_time(pid)
    if start is None:
        raise RuntimeError("cargo admission owner has no process identity")
    argv = [command, *arguments]
    repository, worktree = step_estimator.git_identity(argv, os.getcwd())
    width = records.test_threads(argv)
    test_width: records.TestWidth = records.RequestedTestWidth(width) if width else records.UnspecifiedTestWidth()
    prefix = f"build-admission-ci-{os.getuid()}-"
    if isinstance(shared_folder, Path):
        remove_abandoned_folders(shared_folder)
        start_component = quote(start, safe="")
        prefix += f"{pid}-{start_component}-"
    with tempfile.TemporaryDirectory(prefix=prefix,
                                     dir=shared_folder if isinstance(shared_folder, Path) else None) as folder:
        directory = Path(folder)
        directory.chmod(0o755)
        sidecar = directory / "cargo.cgroup"
        _ = sidecar.write_text("")
        sidecar.chmod(0o644)
        request = wire.ServiceEstimateRequest(client.request_id(), wire.Owner(pid, start), tuple(argv), os.getcwd(),
            client.CLOCK.now(), str(sidecar), repository, worktree,
            os.environ.get("RUNNER_NAME", ""), os.environ.get("GITHUB_JOB", ""), test_width,
            route=records.direct_cargo_route())
        with ExitStack() as signals, ExitStack() as reservation:
            try:
                held = reservation.enter_context(queue_place.held_reservation(request))
            except queue_place.QueuePlaceRefused as error:
                print(error, file=sys.stderr)
                return 1
            grant = held.grant
            if not isinstance(grant, wire.RunnerAdmitted):
                print("the service estimate grant has no runner timing", file=sys.stderr)
                return 1
            interrupt = signals.enter_context(watch_runner_interrupt())
            place = queue_place.QueuePlace(sidecar, sidecar, configuration=grant.execution,
                purpose=queue_place.ProgramPurpose.RUNNER, arguments=tuple(argv))
            environment = dict(os.environ, PATH=child_path, CARGO_TERM_PROGRESS_WHEN="always", CARGO_TERM_PROGRESS_WIDTH="80")
            status = 1
            progress_cleanup = ExitStack()
            owner_cleanup = ExitStack()
            place.before_reap = owner_cleanup.close
            owner_watch: AbstractContextManager[BinaryIO | None] = nullcontext()
            launch = queue_place.PopenArguments(env=environment, stderr=subprocess.PIPE)
            platform = sys.platform
            if platform == "darwin":
                owner = uuid.uuid4().hex
                inherited = environment.get(MAC_RUNNER_OWNERS, "")
                environment[MAC_RUNNER_OWNERS] = f"{inherited}:{owner}" if inherited else owner
                owner_watch = watch_mac_runner(owner, grant.execution.program_stop_seconds)
            elif platform == "linux":
                _ = adopt_descendants()
                # The kernel follows the thread that creates the child.
                launch["preexec_fn"] = partial(end_with_front, pid)
            try:
                ownership = owner_cleanup.enter_context(owner_watch)
                process = place.popen(argv, **launch)
                if ownership is not None:
                    try:
                        leader = process_start.darwin_process_identity(process.pid)
                    except ProcessLookupError:
                        pass
                    else:
                        _ = ownership.write(" ".join(map(str, leader)).encode() + b"\n")
                        ownership.flush()
                interrupt.attach(process)
                stream = process.stderr
                if stream is None:
                    raise RuntimeError("cargo progress pipe is unavailable")
                reader = threading.Thread(target=capture_progress, args=(stream.fileno(), sidecar), daemon=True)
                _ = progress_cleanup.callback(stream.close)
                cancellation.start_masked_thread(reader)
                def finish_progress() -> None:
                    reader.join(timeout=grant.execution.program_stop_seconds + 10)
                    if reader.is_alive():
                        raise TimeoutError("the cargo progress pipe remained open after cleanup")

                _ = progress_cleanup.callback(finish_progress)
                observed = process_start.observe_child_exit(process.pid)
                if not isinstance(observed, int):
                    raise RuntimeError("the cargo exit could not be observed")
                status = interrupt.exit_status(observed)
            except KeyboardInterrupt:
                status = 128 + signal.SIGINT
                raise
            finally:
                try:
                    with cancellation.defer_cleanup_signals():
                        interrupt.detach()
                        try:
                            place.finish(failed=status != 0)
                        finally:
                            try:
                                progress_cleanup.close()
                            finally:
                                try:
                                    while os.waitpid(-1, os.WNOHANG)[0]:
                                        pass
                                except ChildProcessError:
                                    pass
                except KeyboardInterrupt:
                    status = 128 + signal.SIGINT
                    raise
                except BaseException:
                    status = status or 1
                    raise
                finally:
                    try:
                        interrupt.finish_waiting()
                    except BaseException:
                        status = status or 1
                        raise
                    finally:
                        held.status = client.ReleaseStatusAtSend(status, interrupt.release_status)
            reservation.close()
            status = interrupt.exit_status(status)
        return status if status >= 0 else 128 - status


def main(argv: Sequence[str] | None = None) -> int:
    words = tuple(sys.argv[1:] if argv is None else argv)
    platform = sys.platform
    if platform == "darwin" and len(words) == 4 and words[0] == "--watch-runner":
        identity = sys.stdin.buffer.read().split()
        leader = (process_start.DarwinProcessIdentity(*map(int, identity)) if identity
                  else process_start.NoDarwinJobLeader(int(words[3])))
        process_start.stop_darwin_marked_processes(MAC_RUNNER_OWNERS, words[1], float(words[2]), leader=leader)
        return 0
    call = parse.cargo_front_call(words)
    arguments = list(call.arguments)
    explicit = call.cargo
    front = Path(call.front) if call.front else Path(__file__)
    # The admission service must read the counter files, and `nix develop` makes TMPDIR private.
    shared_folder: Path | JobTemporaryFolder = Path(call.shared_folder) if call.shared_folder else JobTemporaryFolder()
    command, child_path = cargo_path(explicit, front)
    if not building_call(arguments):
        os.execve(command, [command, *arguments], dict(os.environ, PATH=child_path))
    _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    try:
        return run_cargo(command, arguments, child_path, shared_folder)
    except KeyboardInterrupt:
        return 128 + signal.SIGINT


if __name__ == "__main__":
    raise SystemExit(main())
