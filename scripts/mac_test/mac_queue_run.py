"""Take a Mac queue placement, run through SSH, and return the placement.

It sets no signal handler. A signal ends it with its default action; its
children share its process group; the queue ends the placement when this
process ends; and the Mac work ends when the SSH input closes.
"""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as package_root:
        exec(package_root.read(), {"__file__": package_root.name})
except FileNotFoundError:
    pass

import sys

from scripts.mac_test import mac_queue_worker

if __name__ == "__main__" and mac_queue_worker.is_worker(sys.argv[1:]):
    # A worker start loads only the worker module, not the queue client.
    raise SystemExit(mac_queue_worker.main(sys.argv[1:]))

import argparse
from collections.abc import Callable, Generator
import contextlib
import fcntl
import json
import math
from dataclasses import dataclass
import os
import selectors
import signal
from pathlib import Path
import shlex
import subprocess
import threading
import time
from typing import BinaryIO, NoReturn, TypedDict, cast
import uuid

from scripts.build_hold import override_guard
from scripts.build_hold.owning_session import NoOwningSession, OwningSession, owning_session
from scripts.build_queue import admission_wire as wire, placement as queue_placement
from scripts.buildlog import store
from scripts.lib import build_folders, conf, process_group
from scripts.lib.atomic_file import write_text_atomic
from scripts.mac_test import claim_state, eligibility, mac_test
from scripts.mac_test.mac_transport import (MacPlacement, RemoteRun, RemoteState, placement_value,
                                            remote_command, stop_command, stop_remote, stream_remote)


def admission_command() -> list[str]:
    return [os.path.expanduser(word) for word in shlex.split(conf.read("mac_gate").text("admission_client_command"))]


def parse_placement(output: str) -> MacPlacement:
    for line in reversed(output.splitlines()):
        fields = line.split("\t")
        # An older queue client prints one more field before the episode.
        if len(fields) in (5, 6):
            return MacPlacement(fields[2], fields[-2], fields[-1])
    raise ValueError("the queue returned no placement")


def placement_arguments(episode: str, since: float, pid: int, worktree: Path, package: str,
                        kind: str, source_key: str, session: str, assignment_file: Path,
                        argv: list[str], *, wait_events: bool) -> list[str]:
    return ["place-step", "--once", *(("--wait-events",) if wait_events else ()),
        "--episode", episode, "--since", str(since),
        "--pid", str(pid), "--repo-root", str(worktree), "--package", package, "--kind", kind,
        "--source-key", source_key, "--session-id", session, "--needs", "macos",
        "--assignment-file", str(assignment_file), "--token", "none", "--", *argv]


@dataclass(frozen=True)
class NoMacPlacementRefusal:
    pass


@dataclass(frozen=True)
class MacPlacementRefusal:
    reason: str
    has_provider_diagnostic: bool


def mac_placement_refusal(output: str) -> MacPlacementRefusal | NoMacPlacementRefusal:
    reply = wire.parse_reply(output)
    if (isinstance(reply, wire.PlacementWait)
            and isinstance(reply.wait, wire.PlacementResourceWait)
            and reply.wait.resource == "mac" and reply.wait.reason in ("busy", "blocked")):
        return MacPlacementRefusal(reply.wait.reason, any(item.target == "mac" for item in reply.provider_diagnostics))
    return NoMacPlacementRefusal()


def capture_command(command: list[str], *, capture_stderr: bool) -> tuple[int, str, str]:
    with subprocess.Popen(command, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE if capture_stderr else None, text=True) as process:
        try:
            output, errors = process.communicate()
            return process.returncode, output, errors or ""
        finally:
            stop_command(process)


def run_callback(script: str, phase: str, argv_file: Path, arguments: list[str],
                 environment: dict[str, str], *, interrupt_prepare: bool = False) -> int:
    paths = [argv_file.parent]
    source = None
    if phase == "prepare" and Path(script).name == MAC_RUN_SCRIPT.name and arguments:
        source = Path(arguments[0]).resolve()
        paths.append(source)
    if phase in {"upload", "cleanup"} and Path(script).name == MAC_RUN_SCRIPT.name:
        try:
            bundle = argv_file.with_suffix(argv_file.suffix + ".bundle").read_text().rstrip("\n")
        except FileNotFoundError:
            pass
        else:
            if bundle:
                paths.append(Path(bundle))
    with contextlib.ExitStack() as child_scope:
        if source is None:
            descriptors = child_scope.enter_context(build_folders.child_publication_descriptors(paths))
        else:
            checkout, descriptors = child_scope.enter_context(build_folders.checked_git_child(source, paths))
            if checkout is not None:
                environment = {**environment, **checkout.environment(), "GIT_WORK_TREE": str(checkout.work_tree)}
        process = child_scope.enter_context(subprocess.Popen(
            [script, phase, str(argv_file), *arguments], env=environment, text=True, pass_fds=descriptors))
        try:
            return process.wait()
        except KeyboardInterrupt:
            if interrupt_prepare and process.poll() is None:
                # Let prepare stop its commands and remove its temporary refs.
                process.send_signal(signal.SIGINT)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    _ = process.wait(timeout=conf.read("mac_gate").number("terminate_grace_seconds"))
            raise
        finally:
            stop_command(process)


WAIT_SCRIPT = Path(__file__).resolve().parents[1] / "lib/wait.sh"
PLACE_STEP_SCRIPT = Path(__file__).resolve().parents[1] / "build_queue/queue_place_step.sh"
MAC_BUSY_STATUS = 78
MAC_RUN_REFUSED_STATUS = 9
# mac_run.sh status 4: setup or cleanup failed.
MAC_RUN_SETUP_FAILED_STATUS = 4
RUNS = ".local/state/mac-queue/runs"
RECEIPTS = ".local/state/mac-queue/receipts"
MAC_RUN_SCRIPT = Path("scripts/production/mac_run.sh")


class SavedRun(TypedDict):
    lifecycle_script: str
    arguments: list[str]
    host: str


def remove_run(directory: Path, made: os.stat_result) -> None:
    """Remove the run folder with this identity. An error keeps the folder and never stops the queue."""
    try:
        with build_folders.authorized_removal_parent(directory, root=directory.parent) as parent:
            # The next run finds a partial removal by its lock file.
            build_folders.CheckedRemovalTree(directory, parent, made).remove(repair_access=True, metadata_last=("lock",))
    except FileNotFoundError:
        pass
    except Exception as error:
        print(f"mac queue: kept {directory}: {error}", file=sys.stderr)


@contextlib.contextmanager
def run_directory(episode: str, *receipts: Path) -> Generator[Path]:
    """Hold this run's state folder. Its lock ends with the process, so a later run finds a run that a signal ended."""
    runs = Path.home() / RUNS
    starting = runs / (episode + ".new")
    directory = runs / episode
    with build_folders.hold_path_changes((starting, directory, *receipts)):
        runs.mkdir(parents=True, exist_ok=True, mode=0o700)
        starting.mkdir(mode=0o700)
        made = starting.lstat()
        descriptor = os.open(starting / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            _ = starting.rename(directory)
            try:
                yield directory
            finally:
                if not (directory / "run.json").exists():
                    remove_run(directory, made)
        finally:
            os.close(descriptor)


def clean_ended_runs(environment: dict[str, str]) -> None:
    """Finish the cleanup of each run that ended before its own, such as by a signal."""
    runs = Path.home() / RUNS
    for directory in sorted(runs.iterdir()) if runs.is_dir() else []:
        if directory.name.endswith(".new"):
            continue
        receipt = Path.home() / RECEIPTS / (directory.name + ".json")
        with contextlib.ExitStack() as held:
            try:
                _ = held.enter_context(build_folders.hold_path_changes((directory, receipt)))
                folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                _ = held.callback(os.close, folder)
                made = os.fstat(folder)
                descriptor = os.open("lock", os.O_RDWR, dir_fd=folder)
            except OSError:
                continue
            _ = held.callback(os.close, descriptor)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            try:
                with os.fdopen(os.open("run.json", os.O_RDONLY, dir_fd=folder), encoding="utf-8") as record:
                    saved = cast(SavedRun, json.load(record))
            except FileNotFoundError:
                pass
            else:
                try:
                    script = ended_run_callback(saved["lifecycle_script"])
                    argv_file = directory / "argv.json"
                    with lifecycle_mirror_lease(argv_file, saved["host"]):
                        status = run_callback(str(script), "cleanup", argv_file, saved["arguments"],
                                              {**environment, "MAC_QUEUE_HOST": saved["host"], "MAC_QUEUE_RECOVER_SMOKE": "1"})
                except OSError as error:
                    print(f"mac queue: cleanup of an ended run failed: {error}; kept {directory}", file=sys.stderr)
                    continue
                if status:
                    print(f"mac queue: cleanup of an ended run failed ({status}); kept {directory}", file=sys.stderr)
                    continue
            receipt.unlink(missing_ok=True)
            remove_run(directory, made)


def ended_run_callback(saved_script: str) -> Path:
    """Select the installed callback for a known script name."""
    if Path(saved_script).name == MAC_RUN_SCRIPT.name:
        return Path.home() / ".claude" / MAC_RUN_SCRIPT
    return Path(saved_script)


@contextlib.contextmanager
def lifecycle_mirror_lease(argv_file: Path, host: str) -> Generator[None]:
    """Keep the prepared mirror under the shared host lease through cleanup."""
    try:
        path = Path(argv_file.with_suffix(".json.lease").read_text().strip())
    except FileNotFoundError:
        yield
        return

    from scripts.copies import copies

    with contextlib.ExitStack() as lease:
        try:
            lease.enter_context(copies.remote_mirror_lease(host, path))
        except copies.CopyError as error:
            raise OSError(str(error)) from error
        yield


class Arguments(argparse.Namespace):
    what: str = ""
    kind: str = ""
    package: str = ""
    worktree: Path = Path()
    cwd: str = ""
    lifecycle_script: str = ""
    caller_fd: int = -1
    no_wait: bool = False
    owned_close: bool = False
    argv: list[str] = []

    @property
    def is_mac_run(self) -> bool:
        return self.kind == "run" and Path(self.lifecycle_script).name == MAC_RUN_SCRIPT.name


def queued_remote_command(placement: MacPlacement, args: Arguments, command: list[str], on_close: str) -> list[str]:
    """Resolve the working directory and take its lease on the Mac."""
    program = ("import sys; from scripts.mac_test.mac_queue_run import run_in_mac_cwd; "
               + "run_in_mac_cwd(sys.argv[1], sys.argv[2:])")
    launch = 'exec "$HOME/.claude/scripts/lib/py" ' + shlex.join(["-B", "-c", program, args.cwd, *command])
    return remote_command(placement, "", ["/bin/zsh", "-c", launch], on_close, owned_close=args.owned_close)


def run_in_mac_cwd(directory: str, argv: list[str]) -> NoReturn:
    """Hold the shared lease of the resolved mirror through exec."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    try:
        cwd = Path(directory).expanduser().resolve(strict=True)
        with build_folders.mac_mirror_hold(cwd, build_folders.MacMirrorHold.SHARED) as descriptor:
            if isinstance(descriptor, int):
                os.set_inheritable(descriptor, True)
                inherited = tuple(dict.fromkeys((*floor_claims.inherited_mirror_descriptors(), descriptor)))
                os.environ[floor_claims.MIRROR_LEASE_FDS] = ",".join(map(str, inherited))
            os.chdir(cwd)
            if Path.cwd() != cwd:
                raise OSError(f"{cwd}: the Mac working directory changed")
            os.execv("/bin/zsh", ["/bin/zsh", "-c", shlex.join(argv)])
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None


@dataclass(frozen=True)
class UnreadableMacBlock:
    """The block record cannot be read, so the run waits until it reads again."""

    path: Path


MacRunBlock = claim_state.PendingMacBlock | claim_state.ActiveMacBlock | UnreadableMacBlock


def blocking_run(
    args: Arguments, owner: OwningSession | NoOwningSession,
) -> claim_state.NoMacBlock | MacRunBlock | mac_test.ClaimDenied:
    """Check the Mac block for every run kind: shot, install, probe and run."""
    paths = claim_state.state_paths()
    try:
        block = mac_test.blocking_claim_block(paths, owner, claim_state.local_lineage(os.getpid()))
    except (OSError, claim_state.StateReadError):
        if args.is_mac_run:
            return mac_test.unreadable_claim(paths.block)
        return UnreadableMacBlock(paths.block)
    if not args.is_mac_run:
        return block
    if not isinstance(block, claim_state.NoMacBlock):
        return mac_test.blocked_claim(block)
    try:
        _ = mac_test.read_claims(paths)
    except mac_test.ClaimStateUnreadable as error:
        return mac_test.unreadable_claim(error.path)
    return block


def wait_to_retry() -> None:
    time.sleep(conf.read("build_admission").number("waiting_pass_seconds"))


def longest_wait() -> int:
    """Half of the refresh time keeps this client known to the queue service, as in queue_place.py."""
    return conf.read("build_admission").whole("estimate_refresh_seconds") // 2


def wait_for_change(step: str, *descriptors: int) -> None:
    """Wait in one shell until step sees a change. Between two checks, only shell builtins run (List 6283)."""
    process = subprocess.Popen(["bash", str(WAIT_SCRIPT), "--interval", conf.read("build_admission").text("waiting_pass_seconds"),
                                "--pid", str(os.getpid()), "--step", step], pass_fds=descriptors)
    try:
        _ = process.wait()
    finally:
        stop_command(process)


def wait_to_ask(episode: str) -> None:
    """Wait until a new ask to the queue can help. The first check reads the line that the last ask left."""
    line = shlex.quote(str(store.root() / "admission/episodes" / episode))
    seconds = longest_wait()
    wait_for_change(f'if [[ -n "${{place_ask_at:-}}" ]]; then source {shlex.quote(str(PLACE_STEP_SCRIPT))} {line} "" {seconds} false; '
                    + f'else {{ IFS= read -r place_asked_line < {line}; }} 2>/dev/null; place_ask_at=$((SECONDS + {seconds})); fi')


def wait_for_block(args: Arguments, owner: OwningSession | NoOwningSession,
                   block: claim_state.PendingMacBlock | claim_state.ActiveMacBlock) -> None:
    """Wait until the block record changes or the block expires. Each record is a new file."""
    record = claim_state.state_paths().block
    try:
        descriptor = os.open(record, os.O_RDONLY)
    except OSError:
        return
    try:
        # The block can change between its check and the open.
        if blocking_run(args, owner) == block:
            left = math.ceil((block.expires - mac_test.utc_now()).total_seconds())
            wait_for_change(f'(( ! stopped && SECONDS < {max(1, min(left, longest_wait()))} )) '
                            + f'&& [[ {shlex.quote(str(record))} -ef /dev/fd/{descriptor} ]]', descriptor)
    finally:
        os.close(descriptor)


def shell_session() -> OwningSession | NoOwningSession:
    session = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    return OwningSession(session) if session else NoOwningSession()


def smoke_session(placement: MacPlacement, command: list[str], ssh: contextlib.ExitStack) -> subprocess.Popen[bytes]:
    """Run the smoke checkout with the SSH input open."""
    work = f"MAC_PLACEMENT={shlex.quote(placement_value(placement))} {shlex.join(command)}"
    process = ssh.enter_context(subprocess.Popen(
        ["ssh", *eligibility.mac_ssh_options(), placement.host, "/bin/zsh -f -c " + shlex.quote(work)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE))
    _ = ssh.callback(stop_command, process)
    return process


@dataclass(frozen=True)
class SmokeNotReady:
    pass


@dataclass(frozen=True)
class SmokeUploadFailed:
    pass


@dataclass(frozen=True)
class SmokeConnectionLost:
    pass


@dataclass(frozen=True)
class SmokeFinalStatus:
    status: int
    retained_folder: bool = False


@dataclass(frozen=True)
class SmokeMissingStatus:
    pass


@dataclass(frozen=True)
class SmokeInvalidStatus:
    pass


@dataclass(frozen=True)
class SmokeStatusReadTimedOut:
    seconds: float


SmokeResult = (SmokeNotReady | SmokeUploadFailed | SmokeConnectionLost | SmokeFinalStatus | SmokeMissingStatus
               | SmokeInvalidStatus | SmokeStatusReadTimedOut)


def read_smoke_ready(output: BinaryIO, control: BinaryIO, episode: str, upload: Callable[[], bool]) -> bool:
    ready = f"mac_smoke_ready={episode}\n"
    register = f"mac_smoke_register={episode}\n"
    upload_ready = f"mac_smoke_upload={episode}\n"
    for raw in output:
        line = raw.decode(errors="replace").replace("\r\n", "\n")
        if line == ready:
            return True
        if line == register:
            _ = control.write(b"+")
            control.flush()
        elif line == upload_ready:
            if not upload():
                return False
            _ = control.write(b"\n")
            control.flush()
        else:
            print(line, end="", flush=True)
    return False


def read_smoke_result(placement: MacPlacement, ssh_status: int, *, ready: bool, upload_failed: bool) -> SmokeResult:
    """Read and remove the status file after the first SSH command ends."""
    if not ready:
        return SmokeUploadFailed() if upload_failed else SmokeNotReady()
    if ssh_status:
        return SmokeConnectionLost()
    command = ('exec "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/mac_test/mac_queue_run.py"'
               f' smoke-status {shlex.quote(placement.episode)}')
    timeout = conf.read("mac_test").number("probe_timeout_s")
    try:
        result = subprocess.run(
            ["ssh", *eligibility.mac_ssh_options(), placement.host, "/bin/zsh -f -c " + shlex.quote(command)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return SmokeStatusReadTimedOut(timeout)
    if result.returncode or not result.stdout:
        return SmokeMissingStatus()
    prefix = b"mac_smoke_status="
    if result.stdout.startswith(prefix) and result.stdout.endswith(b"\n"):
        status, separator, retained = result.stdout[len(prefix):-1].partition(b"\n")
        if ((not separator or retained == b"retained") and 1 <= len(status) <= 3
                and status.isdigit() and int(status) <= 255):
            return SmokeFinalStatus(int(status), bool(separator))
    return SmokeInvalidStatus()


def run(args: Arguments) -> int:
    since = time.time()
    # A block admits its holding unit's workers, so each kind checks the block as the unit's session.
    block_owner = owning_session()
    if isinstance(block_owner, NoOwningSession):
        block_owner = shell_session()
    placement_owner = block_owner if args.kind == "run" else shell_session()
    announced = False
    reported = ""
    # The call keeps one episode, so a block after the placement does not take its place in the queue.
    episode = uuid.uuid4().hex
    try:
        while True:
            block = blocking_run(args, block_owner)
            if isinstance(block, claim_state.NoMacBlock):
                if not announced:
                    print(f"Mac queue: {args.what}", file=sys.stderr)
                    announced = True
                result = run_attempt(args, episode, since, placement_owner, block_owner)
                if isinstance(result, int):
                    return result
                block = result
            if isinstance(block, mac_test.ClaimDenied):
                print(block.reason)
                return MAC_RUN_REFUSED_STATUS
            if isinstance(block, UnreadableMacBlock):
                message = ("Mac block record unreadable" if args.no_wait
                           else "Waiting for a readable Mac block record") + f": {block.path}"
            else:
                block = mac_test.lift_expired_claim_block(claim_state.state_paths(), block_owner, block)
                if isinstance(block, claim_state.NoMacBlock):
                    continue
                message = (f"Mac blocked held by {mac_test.holder_name(block.holder)}: {' '.join(block.reason.splitlines())}"
                           if args.no_wait else f"waiting for mac: {queue_placement.machine_wait_text('mac', 'blocked')}")
            if message != reported:
                print(message, flush=True)
                reported = message
            if args.no_wait:
                return MAC_BUSY_STATUS
            if isinstance(block, UnreadableMacBlock):
                wait_to_retry()
            else:
                wait_for_block(args, block_owner, block)
    except (OSError, ValueError) as error:
        print(f"mac queue: {error}", file=sys.stderr)
        return 2


def run_attempt(
    args: Arguments, episode: str, since: float, placement_owner: OwningSession | NoOwningSession,
    block_owner: OwningSession | NoOwningSession,
) -> int | MacRunBlock:
    pid = os.getpid()
    source = subprocess.run(["git", "-C", str(args.worktree), "rev-parse", "HEAD"],
                            capture_output=True, text=True)
    source_key = source.stdout.strip() if source.returncode == 0 else ""
    command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    original_command = command.copy()
    status = 1
    block: claim_state.NoMacBlock | MacRunBlock | mac_test.ClaimDenied = mac_test.NO_MAC_BLOCK
    remote = RemoteRun()
    placement = MacPlacement("", episode, "")
    receipts = Path.home() / RECEIPTS
    assignment_file = receipts / (episode + ".json")
    assignment_names = (assignment_file, *(receipts / (assignment_file.name + suffix)
                                           for suffix in (".wait", ".queued", ".claim-failure")))
    with (run_directory(episode, *assignment_names) as directory,
          contextlib.ExitStack() as mirror, contextlib.ExitStack() as ssh):
        receipts.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The Builds row uses the description from the placement receipt.
        _ = assignment_file.write_text(json.dumps({"episode": episode, "pid": pid, "what": args.what}))
        assignment_file.chmod(0o600)
        argv_file = directory / "argv.json"
        callback_environment = dict(os.environ)
        cleanup_leased = False
        mac_run = args.is_mac_run
        smoke: subprocess.Popen[bytes] | None = None
        smoke_ready = False
        upload_failed = False
        smoke_retained = False
        cleaned = False
        reported = ""
        try:
            while True:
                code, output, errors = capture_command(admission_command() + placement_arguments(episode, since, pid,
                    args.worktree, args.package, args.kind, source_key, claim_state.session_id(placement_owner),
                    assignment_file, command, wait_events=not mac_run), capture_stderr=mac_run)
                if code in (0, MAC_BUSY_STATUS):
                    block = blocking_run(args, block_owner)
                if errors and (code != MAC_BUSY_STATUS or isinstance(block, claim_state.NoMacBlock)):
                    print(errors, end="", file=sys.stderr, flush=True)
                refusal = (mac_placement_refusal(output)
                           if code == MAC_BUSY_STATUS and mac_run and isinstance(block, claim_state.NoMacBlock)
                           else NoMacPlacementRefusal())
                if (code != MAC_BUSY_STATUS or args.no_wait or isinstance(refusal, MacPlacementRefusal)
                        or not isinstance(block, claim_state.NoMacBlock)):
                    break
                if not mac_run and output != reported:
                    print(output, end="", flush=True)
                    reported = output
                wait_to_ask(episode)
            if not isinstance(block, claim_state.NoMacBlock):
                status = 0
                if code == 0:
                    placement = parse_placement(output)
            elif isinstance(refusal, MacPlacementRefusal):
                if not errors or not refusal.has_provider_diagnostic:
                    print(f"Mac is {refusal.reason}", file=sys.stderr, flush=True)
                status = MAC_RUN_REFUSED_STATUS
            elif code:
                if code != MAC_BUSY_STATUS or not mac_run:
                    print(output, end="", flush=True)
                status = MAC_RUN_REFUSED_STATUS if args.lifecycle_script and code in (10, 11, 12) else code
            else:
                placement = parse_placement(output)
                callback_environment["MAC_QUEUE_HOST"] = placement.host
                clean_ended_runs(callback_environment)
                block = blocking_run(args, block_owner)
                on_close = ""
                if isinstance(block, claim_state.NoMacBlock) and args.lifecycle_script:
                    saved: SavedRun = {"lifecycle_script": args.lifecycle_script, "arguments": original_command,
                                       "host": placement.host}
                    write_text_atomic(directory / "run.json", json.dumps(saved))
                    try:
                        status = run_callback(args.lifecycle_script, "prepare", argv_file, original_command,
                                              callback_environment, interrupt_prepare=args.owned_close)
                    finally:
                        interrupted = isinstance(sys.exception(), KeyboardInterrupt)
                        try:
                            mirror.enter_context(lifecycle_mirror_lease(argv_file, placement.host))
                        except (OSError, ValueError) as error:
                            if not interrupted:
                                raise
                            print(f"mac queue: lifecycle cleanup lease unavailable: {error}", file=sys.stderr)
                        else:
                            cleanup_leased = True
                    if status == 0:
                        command = cast(list[str], json.loads(argv_file.read_text()))
                        close_path = argv_file.with_suffix(".json.close")
                        on_close = close_path.read_text() if close_path.exists() else ""
                else:
                    status = 0
                if status == 0 and isinstance(block, claim_state.NoMacBlock):
                    block = blocking_run(args, block_owner)
                    if isinstance(block, claim_state.NoMacBlock):
                        # Record failure until the Mac reports an exit status.
                        status = 1
                        if args.owned_close and not on_close:
                            raise ValueError("the run needs a close hook")
                        if mac_run:
                            smoke = smoke_session(placement, command, ssh)
                            remote.state = RemoteState.LIVE
                            assert smoke.stdin is not None and smoke.stdout is not None
                            def upload() -> bool:
                                nonlocal upload_failed
                                upload_file = argv_file.with_suffix(".json.upload")
                                if not upload_file.exists():
                                    return False
                                if run_callback(args.lifecycle_script, "upload", argv_file, original_command,
                                                callback_environment, interrupt_prepare=args.owned_close):
                                    upload_failed = True
                                    return False
                                upload_file.unlink()
                                return True

                            smoke_ready = read_smoke_ready(cast(BinaryIO, smoke.stdout), cast(BinaryIO, smoke.stdin),
                                                           placement.episode, upload)
                            if smoke_ready:
                                status = 0
                        else:
                            status = stream_remote(queued_remote_command(placement, args, command, on_close), remote, ssh)
            if isinstance(block, mac_test.ClaimDenied):
                print(block.reason)
                status = MAC_RUN_REFUSED_STATUS
        except (OSError, ValueError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            status = 2
        finally:
            safe = remote.state != RemoteState.LIVE or smoke_ready
            if not safe and not args.owned_close and not mac_run:
                ssh.close()
                try:
                    safe = stop_remote(placement, remote)
                except OSError:
                    safe = False
            if cleanup_leased and (safe or args.owned_close):
                try:
                    cleanup_status = run_callback(args.lifecycle_script, "cleanup", argv_file, original_command, callback_environment)
                except OSError as error:
                    print(f"mac queue: lifecycle cleanup failed: {error}", file=sys.stderr)
                    cleanup_status = 2
                if cleanup_status:
                    print(f"mac queue: lifecycle cleanup failed ({cleanup_status})", file=sys.stderr)
                    status = status or cleanup_status
                    if args.owned_close and remote.state is not RemoteState.NOT_STARTED:
                        safe = False
                else:
                    safe = True
                    cleaned = True
            if smoke is not None:
                assert smoke.stdin is not None and smoke.stdout is not None
                try:
                    with contextlib.suppress(BrokenPipeError):
                        if smoke_ready and sys.exception() is None:
                            # Release the copy after local cleanup. EOF alone means the connection ended.
                            _ = smoke.stdin.write(b"\n")
                            smoke.stdin.flush()
                    with contextlib.suppress(BrokenPipeError):
                        smoke.stdin.close()
                    for raw in cast(BinaryIO, smoke.stdout):
                        print(raw.decode(errors="replace").replace("\r\n", "\n"), end="", flush=True)
                    smoke_result = read_smoke_result(placement, smoke.wait(), ready=smoke_ready,
                                                     upload_failed=upload_failed)
                    match smoke_result:
                        case SmokeFinalStatus(remote_status, retained_folder):
                            smoke_retained = retained_folder
                            remote.state = RemoteState.EXITED
                            status = remote_status or status
                            safe = True
                        case _:
                            failed_status = 255
                            match smoke_result:
                                case SmokeUploadFailed():
                                    detail = "the bundle upload to the Mac failed"
                                    failed_status = MAC_RUN_SETUP_FAILED_STATUS
                                case SmokeNotReady():
                                    detail = "the Mac returned no valid final status because the ready line is missing"
                                case SmokeConnectionLost():
                                    detail = "the SSH connection closed before the Mac run ended"
                                case SmokeStatusReadTimedOut(seconds):
                                    detail = f"the Mac status read timed out after {seconds:g} seconds"
                                case SmokeMissingStatus() | SmokeInvalidStatus():
                                    detail = "the Mac returned no valid final status"
                            print(f"mac queue: {detail}", file=sys.stderr)
                            status = failed_status
                            safe = False
                except (OSError, ValueError) as error:
                    print(f"mac queue: the Mac smoke session did not finish: {error}", file=sys.stderr)
                    status = status or 2
                    safe = False
            if cleaned and safe and not smoke_retained:
                (directory / "run.json").unlink()
            ssh.close()
            mirror.close()
            # A Mac placement has no local grant, so the run returns it with a cancel that names the result.
            reason = (f"the Mac run ended with status {status}" if remote.state != RemoteState.NOT_STARTED
                      else "the Mac run did not start")
            # A run that waits for a block returns only its placement and stays in the queue.
            waits = (status == 0 and not args.no_wait
                     and not isinstance(block, (claim_state.NoMacBlock, mac_test.ClaimDenied)))
            if waits and not placement.host:
                released = True
            elif safe:
                give_back = (["claim-failed", "--assignment-file", str(assignment_file), "--reason", "blocked"] if waits
                             else ["cancel-placement", "--episode", episode, "--pid", str(pid), "--reason", reason])
                try:
                    released = subprocess.run(admission_command() + give_back, stdout=subprocess.DEVNULL).returncode == 0
                except OSError:
                    released = False
            else:
                released = False
                print("mac queue: the Mac run may still be live; placement release is withheld", file=sys.stderr)
            # The queue ends the placement when this process ends, so the receipt has no later use.
            assignment_file.unlink(missing_ok=True)
            for receipt in receipts.glob(assignment_file.name + ".*"):
                receipt.unlink(missing_ok=True)
            if not released:
                print("mac queue: the placement was not returned; the queue ends it when this run ends", file=sys.stderr)
                status = status or 1
    if status == 0 and not isinstance(block, (claim_state.NoMacBlock, mac_test.ClaimDenied)):
        return block
    return status


def watcher_ready(output: int, timeout: float) -> bool:
    expected = b"ready\n"
    received = b""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as readiness:
        _ = readiness.register(output, selectors.EVENT_READ)
        while received != expected:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not readiness.select(remaining):
                return False
            chunk = os.read(output, len(expected) - len(received))
            received += chunk
            if not chunk or not expected.startswith(received):
                return False
    return True


@contextlib.contextmanager
def caller_watch(caller: int) -> Generator[None]:
    pid = os.getpid()
    if os.getpgrp() != pid:
        raise ValueError("the Mac queue must own its process group")
    queue_thread = threading.get_ident()
    reader, writer = os.pipe()
    closing = threading.Event()
    failed = threading.Event()
    try:
        try:
            watcher = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "watch-caller",
                                        str(caller), str(reader)],
                                       pass_fds=(caller, reader), start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        finally:
            os.close(reader)
            os.close(caller)
        with watcher:
            try:
                assert watcher.stdout is not None
                config = conf.read("mac_gate")
                startup_timeout = config.whole("placement_check_timeout_seconds")
                grace = config.number("terminate_grace_seconds")
                if not watcher_ready(watcher.stdout.fileno(), startup_timeout):
                    raise ValueError("the Mac queue caller watch did not start")

                def monitor() -> None:
                    status = watcher.wait()
                    if closing.is_set():
                        return
                    if status != mac_queue_worker.CALLER_EXITED:
                        print(f"mac queue: caller watch ended unexpectedly ({status})", file=sys.stderr, flush=True)
                        failed.set()
                    # Wake the queue thread if it is blocked reading SSH output.
                    signal.pthread_kill(queue_thread, signal.SIGINT)

                supervisor = threading.Thread(target=monitor, daemon=True)
                supervisor.start()
                try:
                    yield
                finally:
                    closing.set()
                    os.close(writer)
                    writer = -1
                # Detect a watcher that failed just as queue work finished.
                try:
                    status = watcher.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    status = 2
                if status:
                    if status != mac_queue_worker.CALLER_EXITED:
                        failed.set()
                    raise ValueError(f"the Mac queue caller watch ended with status {status}")
            finally:
                stop_command(watcher)
    finally:
        if writer >= 0:
            os.close(writer)
        if failed.is_set():
            process_group.terminate_owned_process_group()


def main(argv: list[str] | None = None) -> int:
    words = sys.argv[1:] if argv is None else argv
    if mac_queue_worker.is_worker(words):
        return mac_queue_worker.main(words)
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--what", required=True)
    _ = parser.add_argument("--kind", choices=("shot", "install", "probe", "run"), required=True)
    _ = parser.add_argument("--package", required=True)
    # The class default of Arguments keeps argparse from setting a default, so the absolute worktree goes in here (L3116).
    _ = parser.add_argument("--worktree", type=Path)
    _ = parser.add_argument("--cwd", default="")
    _ = parser.add_argument("--lifecycle-script", default="")
    _ = parser.add_argument("--caller-fd", type=int, help=argparse.SUPPRESS)
    _ = parser.add_argument("--owned-close", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--no-wait", action="store_true", help="exit with status 78 when the Mac is busy or blocked")
    _ = parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv, namespace=Arguments(worktree=Path.cwd()))
    if not args.argv or args.argv == ["--"]:
        parser.error("an argv is required")
    if args.kind == "run":
        override_guard.refuse_overrides(Path(__file__), "mac_test/mac_queue_run.py")
    if args.caller_fd < 0:
        return run(args)
    try:
        with caller_watch(args.caller_fd):
            return run(args)
    except (OSError, ValueError) as error:
        print(f"mac queue: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
