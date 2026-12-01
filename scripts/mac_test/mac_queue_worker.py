"""Run the short worker processes that mac_queue_run starts: the caller watch and the Mac smoke steps.

Each worker starts as `mac_queue_run.py <action>`, so a natedev and a Mac of different versions keep one
command line. This module loads only what the workers need, not the queue client.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import TypedDict, cast
import uuid

from scripts.lib import conf, process_group
from scripts.lib.atomic_file import sync_folder, write_text_atomic

# The first word of a worker command line, and the number of words after it.
ACTIONS = {"watch-caller": 2, "smoke-work": 2, "smoke-status": 1, "hold-offload-folder": 4,
           "smoke-recover": 1}
SMOKE_COPY = "smoke-copy"
SMOKE_FOLDER = "smoke-folder"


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
    from scripts.mac_test import claim_state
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


def is_worker(words: list[str]) -> bool:
    """Tell if a command line names a worker action with its words."""
    if not words:
        return False
    if words[0] == SMOKE_COPY:
        return len(words) > 1
    if words[0] == SMOKE_FOLDER:
        return len(words) > 8 and words[7] == "--"
    return ACTIONS.get(words[0]) == len(words) - 1


def main(words: list[str]) -> int:
    """Run the worker action that `is_worker` accepted."""
    action, arguments = words[0], words[1:]
    if action == "watch-caller":
        return watch_caller(int(arguments[0]), int(arguments[1]))
    if action == "smoke-work":
        return run_smoke_work(arguments[0], arguments[1])
    if action == SMOKE_COPY:
        return run_smoke_copy(arguments)
    if action == "hold-offload-folder":
        machine, repository, unit, state = arguments
        try:
            return hold_offload_folder(machine, repository, unit, Path(state))
        except (OSError, ValueError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            return os.EX_TEMPFAIL if isinstance(error, BlockingIOError) else 2
    if action == "smoke-recover":
        try:
            return recover_smoke_folder(arguments[0])
        except (OSError, ValueError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            return 4
    if action == SMOKE_FOLDER:
        source, unit, commit, bundle, ref, launch = arguments[:6]
        try:
            return run_smoke_folder(Path(source).expanduser(), unit, commit, bundle, ref, launch, arguments[7:])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            return 4
    return take_smoke_status(arguments[0])
