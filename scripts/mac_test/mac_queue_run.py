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

import argparse
from collections.abc import Callable, Generator
import contextlib
import fcntl
import json
from dataclasses import dataclass
import os
import select
import selectors
import signal
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import NoReturn, TextIO, TypedDict, cast
import uuid

from scripts.build_hold import override_guard
from scripts.build_hold.owning_session import NoOwningSession, OwningSession, owning_session
from scripts.build_queue import admission_wire as wire
from scripts.lib import conf, process_group
from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.mac_test import claim_state, mac_test
from scripts.mac_test.mac_transport import (BATCH_MODE, MacPlacement, RemoteRun, RemoteState, placement_value,
                                            remote_command, stop_command, stop_remote, stream_remote)


def admission_command() -> list[str]:
    return [os.path.expanduser(word) for word in shlex.split(conf.read("mac_gate").text("admission_client_command"))]


def parse_placement(output: str) -> MacPlacement:
    for line in reversed(output.splitlines()):
        fields = line.split("\t")
        if len(fields) == 6:
            return MacPlacement(fields[2], fields[4], fields[5])
    raise ValueError("the queue returned no placement")


def placement_arguments(episode: str, since: float, pid: int, worktree: Path, package: str,
                        kind: str, source_key: str, session: str, assignment_file: Path,
                        argv: list[str], *, wait_events: bool) -> list[str]:
    return ["place-step", "--once", *(("--wait-events",) if wait_events else ()),
        "--episode", episode, "--since", str(since),
        "--pid", str(pid), "--repo-root", str(worktree), "--package", package, "--kind", kind,
        "--source-key", source_key, "--session-id", session, "--target", "mac",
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
    with subprocess.Popen([script, phase, str(argv_file), *arguments], env=environment, text=True) as process:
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


MAC_BUSY_STATUS = 78
MAC_RUN_REFUSED_STATUS = 9
RUNS = ".local/state/mac-queue/runs"
RECEIPTS = ".local/state/mac-queue/receipts"
MAC_GATE_SCRIPT = Path("scripts/mac_test/mac_gate.py")
MAC_RUN_SCRIPT = Path("scripts/production/mac_run.sh")


class SavedRun(TypedDict):
    lifecycle_script: str
    arguments: list[str]
    host: str


@contextlib.contextmanager
def run_directory(episode: str) -> Generator[Path]:
    """Hold this run's state folder. Its lock ends with the process, so a later run finds a run that a signal ended."""
    runs = Path.home() / RUNS
    runs.mkdir(parents=True, exist_ok=True, mode=0o700)
    starting = runs / (episode + ".new")
    starting.mkdir(mode=0o700)
    descriptor = os.open(starting / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        directory = runs / episode
        _ = starting.rename(directory)
        try:
            yield directory
        finally:
            if not (directory / "run.json").exists():
                shutil.rmtree(directory, ignore_errors=True)
    finally:
        os.close(descriptor)


def clean_ended_runs(environment: dict[str, str]) -> None:
    """Finish the cleanup of each run that ended before its own, such as by a signal."""
    runs = Path.home() / RUNS
    for directory in sorted(runs.iterdir()) if runs.is_dir() else []:
        if directory.name.endswith(".new"):
            continue
        try:
            descriptor = os.open(directory / "lock", os.O_RDWR)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            record = directory / "run.json"
            if record.exists():
                saved = cast(SavedRun, json.loads(record.read_text()))
                try:
                    script, phase = ended_run_callback(saved["lifecycle_script"])
                    argv_file = directory / "argv.json"
                    with lifecycle_mirror_lease(argv_file, saved["host"]):
                        status = run_callback(str(script), phase, argv_file, saved["arguments"],
                                              {**environment, "MAC_QUEUE_HOST": saved["host"], "MAC_QUEUE_RECOVER_SMOKE": "1"})
                except OSError as error:
                    print(f"mac queue: cleanup of an ended run failed: {error}; kept {directory}", file=sys.stderr)
                    continue
                if status:
                    print(f"mac queue: cleanup of an ended run failed ({status}); kept {directory}", file=sys.stderr)
                    continue
            (Path.home() / RECEIPTS / (directory.name + ".json")).unlink(missing_ok=True)
            shutil.rmtree(directory, ignore_errors=True)
        finally:
            os.close(descriptor)


def ended_run_callback(saved_script: str) -> tuple[Path, str]:
    """Select an installed callback for a known script name."""
    installed = Path.home() / ".claude"
    name = Path(saved_script).name
    if name == MAC_GATE_SCRIPT.name:
        return installed / MAC_GATE_SCRIPT, "cleanup-ended"
    if name == MAC_RUN_SCRIPT.name:
        return installed / MAC_RUN_SCRIPT, "cleanup"
    return Path(saved_script), "cleanup"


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

    try:
        cwd = Path(directory).expanduser().resolve(strict=True)
        with build_folders.mac_mirror_hold(cwd, build_folders.MacMirrorHold.SHARED) as descriptor:
            if isinstance(descriptor, int):
                os.set_inheritable(descriptor, True)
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
        block = mac_test.blocking_claim_block(paths, owner)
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


def shell_session() -> OwningSession | NoOwningSession:
    session = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    return OwningSession(session) if session else NoOwningSession()


def smoke_session(placement: MacPlacement, command: list[str], ssh: contextlib.ExitStack) -> subprocess.Popen[str]:
    """Run the smoke checkout with the SSH input open."""
    work = f"MAC_PLACEMENT={shlex.quote(placement_value(placement))} {shlex.join(command)}"
    process = ssh.enter_context(subprocess.Popen(
        ["ssh", *BATCH_MODE, placement.host, "/bin/zsh -f -c " + shlex.quote(work)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace"))
    _ = ssh.callback(stop_command, process)
    return process


@dataclass(frozen=True)
class SmokeNotReady:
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


SmokeResult = (SmokeNotReady | SmokeConnectionLost | SmokeFinalStatus | SmokeMissingStatus
               | SmokeInvalidStatus | SmokeStatusReadTimedOut)


def smoke_status_path(episode: str) -> Path:
    """Name the status file inside this run's Mac scratch folder."""
    from scripts.lib import copy_record

    if uuid.UUID(hex=episode).hex != episode:
        raise ValueError("the Mac smoke run has an invalid episode")
    return copy_record.root() / f"mac-smoke-{episode}" / "status"


def take_smoke_status(episode: str) -> int:
    """Return the status and remove its scratch folder."""
    path = smoke_status_path(episode)
    try:
        status = path.read_bytes()
    except FileNotFoundError:
        return 1
    shutil.rmtree(path.parent)
    _ = sys.stdout.buffer.write(b"mac_smoke_status=" + status)
    return 0


def read_smoke_ready(output: TextIO, control: TextIO, episode: str, upload: Callable[[], bool]) -> bool:
    ready = f"mac_smoke_ready={episode}\n"
    register = f"mac_smoke_register={episode}\n"
    upload_ready = f"mac_smoke_upload={episode}\n"
    for line in output:
        if line == ready:
            return True
        if line == register:
            _ = control.write("+")
            control.flush()
        elif line == upload_ready:
            if not upload():
                return False
            _ = control.write("\n")
            control.flush()
        else:
            print(line, end="", flush=True)
    return False


def read_smoke_result(placement: MacPlacement, ssh_status: int, *, ready: bool) -> SmokeResult:
    """Read and remove the status file after the first SSH command ends."""
    if not ready:
        return SmokeNotReady()
    if ssh_status:
        return SmokeConnectionLost()
    command = ('exec "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/mac_test/mac_queue_run.py"'
               f' smoke-status {shlex.quote(placement.episode)}')
    timeout = conf.read("mac_test").number("probe_timeout_s")
    try:
        result = subprocess.run(
            ["ssh", *BATCH_MODE, placement.host, "/bin/zsh -f -c " + shlex.quote(command)],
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


def run_smoke_copy(command: list[str]) -> int:
    """Publish the copy command's exit code after the lease closes."""
    from scripts.lib import scratch

    episode = os.environ["MAC_PLACEMENT"].partition("/")[0]
    status_file = smoke_status_path(episode)
    status_file.unlink(missing_ok=True)
    result = subprocess.run(command)
    status = result.returncode if result.returncode >= 0 else 128 - result.returncode
    status_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = time.time()
    # The hourly sweep lists an orphaned status folder for manual removal after it expires.
    scratch.write_record(status_file.parent, scratch.task_or_default("", now), now, throwaway=True)
    retained = "retained\n" if smoke_folder_record(episode).exists() else ""
    write_text_atomic(status_file, f"{status}\n{retained}", new_file_mode=0o600)
    return 0


@dataclass(frozen=True)
class NoLegacyMacTargetMove:
    """The holder has no populated mirror target to move."""


@dataclass(frozen=True)
class PopulatedLegacyMacTarget:
    """The mirror and its nonempty target are open."""

    mirror_fd: int
    target_fd: int


@dataclass(frozen=True)
class PinnedLegacyMacTargetMove:
    """The holder has checked the source and destination under their leases."""

    source: PopulatedLegacyMacTarget
    checkout_fd: int

    def rename(self) -> None:
        """Move the checked target and return any replacement to the mirror."""
        from scripts.lib import build_folders

        try:
            os.rename("target", "target", src_dir_fd=self.source.mirror_fd, dst_dir_fd=self.checkout_fd)
        except OSError as error:
            raise build_folders.LegacyTargetMoveRefused from error
        moved = os.stat("target", dir_fd=self.checkout_fd, follow_symlinks=False)
        if not os.path.samestat(moved, os.fstat(self.source.target_fd)):
            os.rename("target", "target", src_dir_fd=self.checkout_fd, dst_dir_fd=self.source.mirror_fd)
            raise build_folders.LegacyTargetMoveRefused


def _open_populated_legacy_target(
    mirror: Path, opened: contextlib.ExitStack,
) -> PopulatedLegacyMacTarget | NoLegacyMacTargetMove:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        mirror_fd = os.open(mirror, flags)
        _ = opened.callback(os.close, mirror_fd)
        target_fd = os.open("target", flags, dir_fd=mirror_fd)
    except FileNotFoundError:
        return NoLegacyMacTargetMove()
    _ = opened.callback(os.close, target_fd)
    with os.scandir(target_fd) as entries:
        if next(entries, None) is None:
            return NoLegacyMacTargetMove()
    return PopulatedLegacyMacTarget(mirror_fd, target_fd)


def _prepare_legacy_mac_target_move(
    legacy_mirror: str, checkout: Path, opened: contextlib.ExitStack,
) -> PinnedLegacyMacTargetMove | NoLegacyMacTargetMove:
    """Keep the mirror lease and checked directories open for the rename."""
    from scripts.lib import build_folders
    from scripts.mac_test.mirror_root import MacMirrorRoot

    relative_root, _, mirror_name = legacy_mirror.rpartition("/")
    if not claim_state.valid_mac_path_component(mirror_name):
        raise build_folders.LegacyTargetMoveRefused
    root = MacMirrorRoot(relative_root).local_path()
    mirror = root / mirror_name
    if mirror.resolve() != mirror:
        raise build_folders.LegacyTargetMoveRefused
    with contextlib.ExitStack() as probe:
        candidate = _open_populated_legacy_target(mirror, probe)
        if isinstance(candidate, NoLegacyMacTargetMove):
            return candidate
    lease = opened.enter_context(build_folders.mac_mirror_hold(mirror, build_folders.MacMirrorHold.EXCLUSIVE, root=root))
    if isinstance(lease, build_folders.NotInMacMirror) or mirror.resolve() != mirror:
        raise build_folders.LegacyTargetMoveRefused

    source = _open_populated_legacy_target(mirror, opened)
    if isinstance(source, NoLegacyMacTargetMove):
        return source
    if not build_folders.has_mac_mirror_mark(source.mirror_fd):
        raise build_folders.LegacyTargetMoveRefused

    checkout_fd = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    _ = opened.callback(os.close, checkout_fd)
    checkout_device = os.fstat(checkout_fd).st_dev
    if (os.fstat(source.target_fd).st_dev != checkout_device
            or os.fstat(source.mirror_fd).st_dev != checkout_device):
        raise build_folders.LegacyTargetMoveRefused
    try:
        _ = os.stat("target", dir_fd=checkout_fd, follow_symlinks=False)
    except FileNotFoundError:
        return PinnedLegacyMacTargetMove(source, checkout_fd)
    raise build_folders.LegacyTargetMoveRefused


def hold_offload_folder(machine: str, repository_request: str, unit: str, state: Path) -> int:
    """Hold the folder until the offload coordinator confirms clearance."""
    from scripts.agents import remote
    from scripts.lib import build_folders
    from scripts.mac_test.offload import retire_fixed_offload_fence

    if machine != "mac-linux":
        machine = remote.this_machine()
    if state.is_absolute() or ".." in state.parts or state.suffix != ".folder":
        raise ValueError("the offload record must name a relative folder record")
    record = Path.home() / state
    if record.exists() or record.is_symlink():
        raise BlockingIOError(f"{record}: the attempt already has a saved build folder")
    # The first component names the fixed repository. The rest names its native mirror.
    repository, separator, legacy_mirror = repository_request.partition("/")
    name = build_folders.build_repository_name(repository)
    with build_folders.fixed_repository_build_folder(name, machine=machine, unit=unit) as checkout:
        if not separator:
            _ = build_folders.fixed_cargo_folder(checkout)
        fence = record.with_suffix(".lock")
        fence.parent.mkdir(parents=True, exist_ok=True)
        marker = build_folders.copy_keep_file(checkout)
        move_refused = False
        with fence.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.samestat(fence.stat(), os.fstat(lock.fileno())):
                return os.EX_TEMPFAIL
            print("build_folder=" + json.dumps(str(checkout)), flush=True)
            if sys.stdin.read(1) != "+":
                fence.unlink()
                return 1
            with contextlib.ExitStack() as opened:
                try:
                    move = (_prepare_legacy_mac_target_move(legacy_mirror, checkout, opened)
                            if separator else NoLegacyMacTargetMove())
                except (conf.Unusable, build_folders.LegacyTargetMoveRefused, OSError):
                    fence.unlink()
                    return build_folders.LEGACY_TARGET_MOVE_REFUSED_STATUS
                write_text_atomic(record, str(checkout.resolve()) + "\n", new_file_mode=0o600)
                write_text_atomic(marker, str(record) + "\n", new_file_mode=0o600)
                if isinstance(move, PinnedLegacyMacTargetMove):
                    try:
                        move.rename()
                    except build_folders.LegacyTargetMoveRefused:
                        move_refused = True
            if separator and not move_refused:
                _ = build_folders.fixed_cargo_folder(checkout)
        # Release the dispatch fence before the receiver or test can start.
        if not move_refused:
            print("build_folder_confirmed", flush=True)
            if sys.stdin.read(1) != "\n":
                return 1
        with retire_fixed_offload_fence(fence):
            marker.unlink()
            sync_folder(marker.parent)
            record.unlink()
            sync_folder(record.parent)
        return build_folders.LEGACY_TARGET_MOVE_REFUSED_STATUS if move_refused else 0


class SavedSmokeFolder(TypedDict):
    checkout: str
    launch: str
    bundle: str


def smoke_folder_record(episode: str) -> Path:
    """Name the recovery record on the Mac for this episode."""
    if uuid.UUID(hex=episode).hex != episode:
        raise ValueError("the Mac smoke run has an invalid episode")
    return Path.home() / ".local/state/mac-queue/smoke-folders" / (episode + ".json")


def smoke_launch_token(checkout: Path, episode: str) -> Path:
    return checkout / f".mac-smoke-launch-{episode}"


def clear_smoke_bundle(bundle: Path, episode: str) -> None:
    """Remove the upload directory before a delayed SFTP open can use it."""
    directory = bundle.parent
    if directory.name != f"{bundle.name}.{episode}":
        bundle.unlink(missing_ok=True)
        return
    retired = directory.with_name(directory.name + ".retired")
    with contextlib.suppress(FileNotFoundError):
        _ = directory.rename(retired)
    with contextlib.suppress(FileNotFoundError):
        shutil.rmtree(retired)


def recover_smoke_folder(episode: str) -> int:
    """Clear the saved smoke checkout under its original folder lock."""
    from scripts.lib import build_folders

    record = smoke_folder_record(episode)
    try:
        fields = cast(object, json.loads(record.read_text()))
    except FileNotFoundError:
        # The coordinator can permit a keep file only after the worker saves this record.
        return 0
    if not isinstance(fields, dict):
        raise ValueError(f"{record}: the smoke recovery record is invalid")
    values = cast(dict[str, object], fields)
    checkout_path, launch, bundle = values.get("checkout"), values.get("launch"), values.get("bundle")
    if not isinstance(checkout_path, str) or not isinstance(launch, str) or not isinstance(bundle, str):
        raise ValueError(f"{record}: the smoke recovery record is invalid")
    checkout = Path(checkout_path)
    if not checkout.is_absolute() or checkout.resolve() != checkout:
        raise ValueError(f"{record}: the saved smoke folder is invalid")
    keep = build_folders.copy_keep_file(checkout)
    with build_folders.fixed_folder_cleanup_lease(checkout, record) as lease:
        if bundle:
            clear_smoke_bundle(Path(bundle), episode)
        if isinstance(lease, build_folders.HeldFixedFolderCleanup):
            environment = {**os.environ, "MAC_SMOKE_LAUNCH_TOKEN": str(smoke_launch_token(checkout, episode)),
                           build_folders.COPY_KEEP_ENV: str(keep)}
            script = Path(__file__).resolve().parents[1] / "production/mac_run.sh"
            result = subprocess.run([str(script), "cleanup-copy", str(checkout), launch],
                                    cwd=Path.home(), env=environment, stdin=subprocess.DEVNULL,
                                    pass_fds=build_folders.held_build_folder_descriptors())
            if result.returncode or os.path.lexists(keep):
                return 4
        record.unlink(missing_ok=True)
    return 0


def run_smoke_folder(source: Path, unit: str, commit: str, bundle: str, ref: str, launch: str, command: list[str]) -> int:
    """Prepare and run a smoke checkout under the Mac folder lease."""
    from scripts.agents import remote
    from scripts.copies import copies
    from scripts.lib import build_copies, build_folders
    from scripts.mac_test import floor_claims

    machine = remote.this_machine()
    registration = build_folders.FixedCheckoutRegistration.MAC_SMOKE
    checkout_source = build_folders.FixedCheckoutSource(source, registration)
    with (build_folders.fixed_repository_build_folder(build_folders.repo_word(source), machine=machine,
                                                       unit=unit, checkout_source=checkout_source) as checkout,
          copies.local_mirror_lease(checkout, unit, create_tree=False)):
        locks = tuple(dict.fromkeys((*build_folders.held_build_folder_descriptors(), *copies.COMMAND_LOCKS.get())))
        timeout = build_folders.repository_git_timeout()
        episode = os.environ["MAC_PLACEMENT"].partition("/")[0]
        record = smoke_folder_record(episode)
        if os.path.lexists(record):
            raise ValueError(f"{record}: the smoke run already has a saved folder")
        marker = build_folders.copy_keep_file(checkout)
        saved: SavedSmokeFolder = {"checkout": str(checkout.resolve()), "launch": launch,
                                   "bundle": bundle if ref else ""}
        write_text_atomic(record, json.dumps(saved), new_file_mode=0o600)
        registration_permitted = False
        try:
            print(f"mac_smoke_register={episode}", flush=True)
            registration_permitted = sys.stdin.read(1) == "+"
        finally:
            if not registration_permitted:
                record.unlink(missing_ok=True)
        if not registration_permitted:
            return 4
        write_text_atomic(marker, str(record) + "\n", new_file_mode=0o600)
        if ref:
            upload = Path(bundle)
            if upload.parent.name != f"{upload.name}.{episode}":
                raise ValueError("the smoke bundle must use the episode upload directory")
            upload.parent.mkdir(mode=0o700)
            try:
                print(f"mac_smoke_upload={episode}", flush=True)
                if sys.stdin.read(1) != "\n":
                    return 4
                _ = subprocess.run(["git", "-C", str(source), "fetch", "-q", "--no-tags", "--no-write-fetch-head",
                                    "--", bundle, ref], stdin=subprocess.DEVNULL,
                                   pass_fds=locks, timeout=timeout, check=True)
            finally:
                clear_smoke_bundle(upload, episode)
        target = build_folders.fixed_cargo_folder(checkout)
        environment = {**os.environ,
                       "CARGO_TARGET_DIR": str(target), "CARGO_BUILD_BUILD_DIR": str(target),
                       build_folders.COPY_KEEP_ENV: str(build_folders.copy_keep_file(checkout)),
                       "MAC_SMOKE_SAVED_FOLDER": str(record),
                       "COPIES_COMMAND_LEASE_FDS": ",".join(map(str, locks))}

        reserved = ("target", build_folders.COPY_USE_STAMP, *floor_claims.MIRROR_METADATA,
                    *(path.name for path in sorted(checkout.glob(".mac-smoke-launch-*"))))
        with contextlib.ExitStack() as inherited:
            for descriptor in copies.COMMAND_LOCKS.get():
                _ = inherited.enter_context(build_folders.inherit_build_lock(descriptor))
            build_copies.prepare_fixed_checkout(source, checkout, commit, reserved=reserved,
                                               registration=registration)
        status = subprocess.run(command, cwd=checkout, env=environment, pass_fds=locks, check=False).returncode
        if os.path.lexists(marker):
            return status or 4
        record.unlink()
        return status


def run_smoke_work(work: str, cleanup: str) -> int:
    """Stop the smoke work on SSH EOF and settle the copy before its lease ends."""
    from scripts.lib.build_folders import COPY_KEEP_ENV

    episode = os.environ["MAC_PLACEMENT"].partition("/")[0]
    home = Path.home()
    incoming = sys.stdin.fileno()
    if select.select([incoming], [], [], 0)[0]:
        return 1
    environment = dict(os.environ)
    checkout = Path.cwd()
    keep_file = Path(os.environ[COPY_KEEP_ENV])
    if environment.get("MAC_SMOKE_SAVED_FOLDER"):
        token = smoke_launch_token(checkout, episode)
        token.touch(exist_ok=False, mode=0o600)
        environment["MAC_SMOKE_LAUNCH_TOKEN"] = str(token)
    else:
        _ = keep_file.write_text("Mac smoke checkout clearance is unconfirmed.\n")
        descriptor, token_name = tempfile.mkstemp(prefix=".mac-smoke-launch-", dir=checkout)
        os.close(descriptor)
        environment["MAC_SMOKE_LAUNCH_TOKEN"] = token_name
    os.chdir(home)
    locks = tuple(int(number) for number in os.environ.get("COPIES_COMMAND_LEASE_FDS", "").split(",") if number)
    group = subprocess.Popen(["/bin/zsh", "-c", work], cwd=checkout, start_new_session=True,
                             env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, pass_fds=locks)
    assert group.stdout is not None
    output = group.stdout.fileno()
    disconnected = False
    try:
        while True:
            ready, _, _ = select.select([incoming, output], [], [])
            if incoming in ready:
                disconnected = True
                break
            chunk = os.read(output, 65536)
            if not chunk:
                _ = group.wait()
                break
            _ = sys.stdout.buffer.write(chunk)
            _ = sys.stdout.buffer.flush()
    finally:
        if group.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process_group.send_process_group(group.pid, signal.SIGKILL)
            _ = group.wait()
        _ = group.stdout.close()
        cleared = subprocess.run(["/bin/zsh", "-c", cleanup, "cleanup-copy", str(checkout)], cwd=home,
                                 env=environment, stdin=subprocess.DEVNULL, pass_fds=locks)
    if disconnected:
        return 1
    status = group.wait()
    if status < 0:
        status = 128 - status
    status = status or (cleared.returncode if cleared.returncode >= 0 else 128 - cleared.returncode)
    release_timeout = conf.read("production").whole("mac_run_status_grace_seconds")
    print(f"\nmac_smoke_ready={episode}", flush=True)
    if not select.select([incoming], [], [], release_timeout)[0]:
        print(f"mac queue: the copy release timed out after {release_timeout}s", file=sys.stderr)
        return status or 1
    return status if os.read(incoming, 1) == b"\n" else status or 1


def run(args: Arguments) -> int:
    since = time.time()
    # A block admits its holding unit's workers, so each kind checks the block as the unit's session.
    block_owner = owning_session()
    if isinstance(block_owner, NoOwningSession):
        block_owner = shell_session()
    placement_owner = block_owner if args.kind == "run" else shell_session()
    announced = False
    reported = ""
    try:
        while True:
            block = blocking_run(args, block_owner)
            if isinstance(block, claim_state.NoMacBlock):
                if not announced:
                    print(f"Mac queue: {args.what}", file=sys.stderr)
                    announced = True
                result = run_attempt(args, since, placement_owner, block_owner)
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
                holder = mac_test.holder_name(block.holder)
                reason = " ".join(block.reason.splitlines())
                message = ("Mac blocked" if args.no_wait else "Waiting for the Mac block") + f" held by {holder}: {reason}"
            if message != reported:
                print(message, flush=True)
                reported = message
            if args.no_wait:
                return MAC_BUSY_STATUS
            wait_to_retry()
    except (OSError, ValueError) as error:
        print(f"mac queue: {error}", file=sys.stderr)
        return 2


def run_attempt(
    args: Arguments, since: float, placement_owner: OwningSession | NoOwningSession,
    block_owner: OwningSession | NoOwningSession,
) -> int | MacRunBlock:
    episode, pid = uuid.uuid4().hex, os.getpid()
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
    receipts.mkdir(parents=True, exist_ok=True, mode=0o700)
    assignment_file = receipts / (episode + ".json")
    # place-step reads `what` from this file, so the Builds row shows `<owner>: <what>`.
    _ = assignment_file.write_text(json.dumps({"episode": episode, "pid": pid, "what": args.what}))
    assignment_file.chmod(0o600)
    with run_directory(episode) as directory, contextlib.ExitStack() as mirror, contextlib.ExitStack() as ssh:
        argv_file = directory / "argv.json"
        callback_environment = dict(os.environ)
        cleanup_leased = False
        mac_run = args.is_mac_run
        smoke: subprocess.Popen[str] | None = None
        smoke_ready = False
        smoke_retained = False
        cleaned = False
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
                if not mac_run:
                    print(output, end="", flush=True)
                wait_to_retry()
            if not isinstance(block, claim_state.NoMacBlock):
                status = 0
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
                                upload_file = argv_file.with_suffix(".json.upload")
                                if not upload_file.exists():
                                    return False
                                if run_callback(args.lifecycle_script, "upload", argv_file, original_command,
                                                callback_environment, interrupt_prepare=args.owned_close):
                                    return False
                                upload_file.unlink()
                                return True

                            smoke_ready = read_smoke_ready(cast(TextIO, smoke.stdout), cast(TextIO, smoke.stdin),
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
                            _ = smoke.stdin.write("\n")
                            smoke.stdin.flush()
                    with contextlib.suppress(BrokenPipeError):
                        smoke.stdin.close()
                    for line in cast(TextIO, smoke.stdout):
                        print(line, end="", flush=True)
                    smoke_result = read_smoke_result(placement, smoke.wait(), ready=smoke_ready)
                    match smoke_result:
                        case SmokeFinalStatus(remote_status, retained_folder):
                            smoke_retained = retained_folder
                            remote.state = RemoteState.EXITED
                            status = remote_status or status
                            safe = True
                        case _:
                            match smoke_result:
                                case SmokeNotReady():
                                    detail = "the Mac returned no valid final status because the ready line is missing"
                                case SmokeConnectionLost():
                                    detail = "the SSH connection closed before the Mac run ended"
                                case SmokeStatusReadTimedOut(seconds):
                                    detail = f"the Mac status read timed out after {seconds:g} seconds"
                                case SmokeMissingStatus() | SmokeInvalidStatus():
                                    detail = "the Mac returned no valid final status"
                            print(f"mac queue: {detail}", file=sys.stderr)
                            status = 255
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
            if safe:
                try:
                    result = subprocess.run(admission_command() + ["cancel-placement", "--episode", episode,
                        "--pid", str(pid), "--reason", reason], stdout=subprocess.DEVNULL)
                    released = result.returncode == 0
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


CALLER_EXITED = 3


def watch_caller(caller: int, queue: int) -> int:
    """Report readiness and wait for a caller or queue exit."""
    watch = select.poll()
    try:
        watch.register(queue, select.POLLIN)
        watch.register(caller, select.POLLIN)
        if watch.poll(0):
            return 2
        print("ready", flush=True)
        events = dict(watch.poll())
        if queue in events:
            return 0
        if events.get(caller, 0) & (select.POLLIN | select.POLLHUP):
            return CALLER_EXITED
    except OSError as error:
        print(f"mac queue: caller watch failed: {error}", file=sys.stderr)
    return 2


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
                    if status != CALLER_EXITED:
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
                    if status != CALLER_EXITED:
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
    if len(words) == 3 and words[0] == "watch-caller":
        return watch_caller(int(words[1]), int(words[2]))
    if len(words) == 3 and words[0] == "smoke-work":
        return run_smoke_work(words[1], words[2])
    if len(words) > 1 and words[0] == "smoke-copy":
        return run_smoke_copy(words[1:])
    if len(words) == 5 and words[0] == "hold-offload-folder":
        machine, repository, unit, state = words[1:]
        try:
            return hold_offload_folder(machine, repository, unit, Path(state))
        except (OSError, ValueError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            return os.EX_TEMPFAIL if isinstance(error, BlockingIOError) else 2
    if len(words) == 2 and words[0] == "smoke-recover":
        try:
            return recover_smoke_folder(words[1])
        except (OSError, ValueError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            return 4
    if len(words) > 8 and words[0] == "smoke-folder" and words[7] == "--":
        source, unit, commit, bundle, ref, launch = words[1:7]
        try:
            return run_smoke_folder(Path(source).expanduser(), unit, commit, bundle, ref, launch, words[8:])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            return 4
    if len(words) == 2 and words[0] == "smoke-status":
        return take_smoke_status(words[1])
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--what", required=True)
    _ = parser.add_argument("--kind", choices=("shot", "install", "probe", "run"), required=True)
    _ = parser.add_argument("--package", required=True)
    _ = parser.add_argument("--worktree", type=Path, default=Path.cwd())
    _ = parser.add_argument("--cwd", default="")
    _ = parser.add_argument("--lifecycle-script", default="")
    _ = parser.add_argument("--caller-fd", type=int, help=argparse.SUPPRESS)
    _ = parser.add_argument("--owned-close", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--no-wait", action="store_true", help="exit with status 78 when the Mac is busy or blocked")
    _ = parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv, namespace=Arguments())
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
