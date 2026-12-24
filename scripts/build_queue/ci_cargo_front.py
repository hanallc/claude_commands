#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Hold admission while a CI cargo call and its descendants run."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Sequence
from contextlib import ExitStack, suppress
import ctypes
from dataclasses import dataclass
from functools import partial
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time


from scripts.build_queue import admission_client as client
from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_records as records
from scripts.build_queue.ci_job_start import job_start, queue_job_start
from scripts.build_queue import progress_profile as progress
from scripts.build_queue import queue_place
from scripts.build_queue import step_estimator
from scripts.buildlog import parse
from scripts.buildlog.step_context import git_directory
from scripts.copies import copies
from scripts.lib import cancellation, process_stat
from scripts.lib.descendants import adopt_descendants, reap_exited_children


PR_SET_PDEATHSIG = 1
LIBC = ctypes.CDLL(None, use_errno=True)
PROC_ROOT = process_stat.PROC_ROOT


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


def cancel(number: int, frame: object) -> None:
    del frame
    cancellation.stop(SystemExit(128 + number))


def end_with_front(front_pid: int) -> None:
    if LIBC.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        os._exit(1)
    if os.getppid() != front_pid:
        os._exit(1)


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
                if (len(owner) == 3 and owner[0].isdecimal() and owner[1].isdecimal()
                        and records.process_start_time(int(owner[0])) == owner[1]):
                    continue
                shutil.rmtree(entry.path)
            except FileNotFoundError:
                pass


def ci_job_item(argv: list[str], cwd: str) -> records.ItemRecord | None:
    inherited = copies.inherited_job_item()
    if inherited is not None and inherited.item:
        return inherited
    revision = os.environ.get("GITHUB_SHA", "")
    if revision:
        committed_item = None
        directory = git_directory(argv, cwd)
        with suppress(OSError, subprocess.TimeoutExpired):
            result = subprocess.run(["git", "show", "-s", "--format=%B", "--end-of-options", revision, "--"],
                                    cwd=directory, capture_output=True, check=False, timeout=5)
            if result.returncode == 0:
                committed_item = copies.commit_job_item(result.stdout.decode(errors="replace"))
        if committed_item is not None and committed_item.source == "SUBMITTED":
            return committed_item
        with suppress(OSError):
            if item := copies.delivery_job_item(revision):
                return item
        if committed_item is not None:
            return committed_item
    if revision or os.environ.get("GITHUB_ACTIONS") == "true":
        return copies.unresolved_job_item(warn=inherited is None)
    return inherited


def run_cargo(command: str, arguments: Sequence[str], child_path: str, shared_folder: Path | JobTemporaryFolder) -> int:
    pid = os.getpid()
    start = records.process_start_time(pid)
    if start is None:
        raise RuntimeError("cargo admission owner has no process identity")
    boot_start = job_start(pid, PROC_ROOT)
    if os.environ.get("GITHUB_ACTIONS") == "true" and boot_start is None:
        print("::warning::build queue: no readable Runner.Worker ancestor, so this step has no job start", file=sys.stderr)
    argv = [command, *arguments]
    cwd = os.getcwd()
    try:
        item = ci_job_item(argv, cwd)
    except copies.CopyError as error:
        print(f"cargo: {error}", file=sys.stderr)
        return 1
    repository, worktree = step_estimator.git_identity(argv, cwd)
    width = records.test_threads(argv)
    test_width: records.TestWidth = records.RequestedTestWidth(width) if width else records.UnspecifiedTestWidth()
    prefix = f"build-admission-ci-{os.getuid()}-"
    if isinstance(shared_folder, Path):
        remove_abandoned_folders(shared_folder)
        prefix += f"{pid}-{start}-"
    with tempfile.TemporaryDirectory(prefix=prefix,
                                     dir=shared_folder if isinstance(shared_folder, Path) else None) as folder:
        directory = Path(folder)
        directory.chmod(0o755)
        sidecar = directory / "cargo.cgroup"
        _ = sidecar.write_text("")
        sidecar.chmod(0o644)
        now = client.CLOCK.now()
        request = wire.ServiceEstimateRequest(client.request_id(), wire.Owner(pid, start), tuple(argv), cwd,
            now, str(sidecar), repository, worktree,
            os.environ.get("RUNNER_NAME", ""), os.environ.get("GITHUB_JOB", ""), test_width,
            route=records.direct_cargo_route(),
            job_start=queue_job_start(boot_start, now=now, boot_now=time.clock_gettime(time.CLOCK_BOOTTIME)), item=item,
            github_run=records.parse_github_run(os.environ.get("GITHUB_REPOSITORY", ""),
                os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")))
        with ExitStack() as reservation:
            try:
                held = reservation.enter_context(queue_place.held_reservation(request))
            except queue_place.QueuePlaceRefused as error:
                print(error, file=sys.stderr)
                return 1
            grant = held.grant
            if not isinstance(grant, wire.RunnerAdmitted):
                print("the service estimate grant has no runner timing", file=sys.stderr)
                return 1
            place = queue_place.QueuePlace(sidecar, sidecar, configuration=grant.execution,
                purpose=queue_place.ProgramPurpose.RUNNER, arguments=tuple(argv))
            environment = dict(os.environ, PATH=child_path, CARGO_TERM_PROGRESS_WHEN="always", CARGO_TERM_PROGRESS_WIDTH="80")
            if item is not None:
                environment.update(copies.item_environment(item))
            status = 1
            cleanup = ExitStack()
            try:
                _ = adopt_descendants()
                # The main thread forks because the death signal follows the thread that forks.
                process = place.popen(argv, env=environment, stderr=subprocess.PIPE,
                                      preexec_fn=partial(end_with_front, pid))
                stream = process.stderr
                if stream is None:
                    raise RuntimeError("cargo progress pipe is unavailable")
                reader = threading.Thread(target=capture_progress, args=(stream.fileno(), sidecar), daemon=True)
                cancellation.start_masked_thread(reader)
                _ = cleanup.callback(stream.close)
                _ = cleanup.callback(reader.join, grant.execution.program_stop_seconds)
                # Popen owns Cargo's exit status. All other children at this point are adopted.
                with cancellation.deferred_stops():
                    while process.returncode is None:
                        cancellation.check()
                        exited = cancellation.interruptible(partial(os.waitid, os.P_ALL, 0, os.WEXITED | os.WNOWAIT))
                        assert exited is not None
                        if exited.si_pid == process.pid:
                            break
                        _ = cancellation.interruptible(partial(os.waitpid, exited.si_pid, 0))
                status = process.wait()
            except SystemExit as error:
                status = error.code if isinstance(error.code, int) else 1
                raise
            finally:
                with cancellation.defer_cleanup_signals():
                    try:
                        place.finish(failed=status != 0)
                    finally:
                        try:
                            cleanup.close()
                        finally:
                            try:
                                reap_exited_children()
                            finally:
                                held.status = status
        return status if status >= 0 else 128 - status


def main(argv: Sequence[str] | None = None) -> int:
    call = parse.cargo_front_call(sys.argv[1:] if argv is None else argv)
    arguments = list(call.arguments)
    explicit = call.cargo
    front = Path(call.front) if call.front else Path(__file__)
    # The admission service must read the counter files, and `nix develop` makes TMPDIR private.
    shared_folder: Path | JobTemporaryFolder = Path(call.shared_folder) if call.shared_folder else JobTemporaryFolder()
    command, child_path = cargo_path(explicit, front)
    if not building_call(arguments):
        os.execve(command, [command, *arguments], dict(os.environ, PATH=child_path))
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        _ = signal.signal(number, cancel)
    return run_cargo(command, arguments, child_path, shared_folder)


if __name__ == "__main__":
    raise SystemExit(main())
