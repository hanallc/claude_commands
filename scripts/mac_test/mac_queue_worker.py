"""Run the short worker processes that mac_queue_run starts: the caller watch and the Mac smoke steps.

Each worker starts as `mac_queue_run.py <action>`, so a natedev and a Mac of different versions keep one
command line. This module loads only what the workers need, not the queue client.
"""
from __future__ import annotations

import contextlib
from collections.abc import Generator, Mapping
import fcntl
from functools import partial
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Literal, TypedDict, cast
import uuid

from scripts.lib import conf, process_group
from scripts.lib.atomic_file import write_text_atomic

if TYPE_CHECKING:
    from scripts.lib import build_folders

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
    from scripts.lib import build_folders

    path = smoke_status_path(episode)
    try:
        with build_folders.authorized_removal_parent(path.parent) as parent:
            source = parent.canonical(path.parent)
            intent = f".{source.name}.smoke-status-removal.json"
            with hold_smoke_removal(source, parent, intent) as stage:
                _publish_and_remove_smoke_status(path, parent, stage)
    except FileNotFoundError:
        return 1
    except (OSError, ValueError) as error:
        print(f"mac queue: {error}", file=sys.stderr)
        return 1
    return 0


def _publish_smoke_status(status: bytes) -> None:
    _ = sys.stdout.buffer.write(b"mac_smoke_status=" + status)
    _ = sys.stdout.buffer.flush()


def _publish_and_remove_smoke_status(path: Path, parent: build_folders.AuthorizedRemovalParent,
                                     reserved_stage: Path) -> None:
    source = parent.canonical(path.parent)
    intent = f".{source.name}.smoke-status-removal.json"
    stage = None
    if parent.contains(intent):
        fields = _read_smoke_removal_intent(parent, intent)
        stage = _smoke_removal_stage(source, fields)
        result = fields.get("status_hex")
        if not isinstance(result, str):
            raise ValueError(f"{source}: invalid saved smoke status")
        status = bytes.fromhex(result)
        try:
            info = parent.check_entry(source.name)
        except FileNotFoundError:
            _publish_smoke_status(status)
            _recover_smoke_removal(source, parent, intent, stage)
            return
        if (info.st_dev, info.st_ino) != (stage.device, stage.inode):
            raise OSError(f"{source}: the saved smoke status directory changed")
    else:
        info = parent.check_entry(source.name)
    with parent.scan_child(source.name, info) as checked, checked.open_file(path.name) as descriptor:
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            status = stream.read()
    _publish_smoke_status(status)
    if stage is not None:
        _recover_smoke_removal(source, parent, intent, stage)
    if not _stage_smoke_removal(source, parent, intent, info, {"status_hex": status.hex()},
                                reserved_stage=reserved_stage):
        raise OSError(f"{source}: guarded smoke status removal refused")


def run_smoke_copy(command: list[str]) -> int:
    """Publish the copy command's exit code after the lease closes."""
    from scripts.lib import build_folders, scratch

    episode = os.environ["MAC_PLACEMENT"].partition("/")[0]
    status_file = smoke_status_path(episode)
    with build_folders.child_publication_descriptors((status_file.parent,)) as descriptors:
        status_file.unlink(missing_ok=True)
        result = subprocess.run(command, pass_fds=descriptors)
        status = result.returncode if result.returncode >= 0 else 128 - result.returncode
        status_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        now = time.time()
        # The sweep lists an expired status folder for manual removal.
        scratch.write_record(status_file.parent, scratch.task_or_default("", now), now, throwaway=True)
        retained = "retained\n" if smoke_folder_record(episode).exists() else ""
        write_text_atomic(status_file, f"{status}\n{retained}", new_file_mode=0o600)
    return 0


def read_caller_order(wait_seconds: float) -> str:
    """Read the next order. An empty order means that the input closed or the caller sent no sign of life."""
    from scripts.mac_test.eligibility import SERVER_ALIVE_INTERVAL_SECONDS, caller_wait_including_sleep
    from scripts.mac_test.offload_folder_record import CALLER_ALIVE

    descriptor = sys.stdin.fileno()
    clock_including_sleep = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
    total_wait = caller_wait_including_sleep(wait_seconds)
    while True:
        total_deadline = time.clock_gettime(clock_including_sleep) + total_wait
        awake_deadline = time.monotonic() + wait_seconds
        while True:
            remaining = min(awake_deadline - time.monotonic(),
                            total_deadline - time.clock_gettime(clock_including_sleep))
            timeout = max(0, min(remaining, SERVER_ALIVE_INTERVAL_SECONDS))
            if select.select([descriptor], [], [], timeout)[0]:
                break
            if remaining <= 0:
                return ""
        order = os.read(descriptor, 1)
        if order != CALLER_ALIVE:
            return order.decode("ascii", errors="replace")


def hold_offload_folder(machine: str, repository_request: str, unit: str, state: Path) -> int:
    """Hold the folder until the offload coordinator confirms clearance or its connection is gone.

    A lost network does not close the input. So a caller that names a wait sends signs of life.
    """
    from scripts.agents import remote
    from scripts.lib import build_folders
    from scripts.mac_test import offload_folder_record
    from scripts.mac_test.offload_folder_record import SavedOffloadFolder, clear_fixed_folder_record, hold_fixed_folder_changes

    wait = os.environ.get(offload_folder_record.CALLER_WAIT_ENVIRONMENT)
    if wait is None:
        # An old caller sends no sign of life.
        read_order, confirmation = partial(sys.stdin.read, 1), offload_folder_record.FOLDER_CONFIRMED
    else:
        read_order = partial(read_caller_order, float(wait))
        confirmation = offload_folder_record.FOLDER_CONFIRMED_WITH_CALLER_WAIT
    private_temp = (machine != "mac-linux" and wait is not None
                    and os.environ.get(offload_folder_record.TEMP_REQUEST) == "1")
    if "/" in repository_request:
        raise ValueError("the offload request must name only a repository")
    if state.is_absolute() or ".." in state.parts or state.suffix != ".folder":
        raise ValueError("the offload record must name a relative folder record")
    target = machine
    if machine != "mac-linux":
        machine = remote.this_machine()
    record = Path.home() / state
    if os.path.lexists(record):
        raise BlockingIOError(f"{record}: the attempt already has a saved build folder")
    name = build_folders.build_repository_name(repository_request)
    expected = build_folders.check_fixed_repository_placement(name, machine=machine)
    with contextlib.ExitStack() as setup, contextlib.ExitStack() as lease:
        _ = setup.enter_context(hold_fixed_folder_changes(expected, record))
        try:
            checkout = lease.enter_context(build_folders.fixed_repository_build_folder(name, machine=machine, unit=unit))
        except BlockingIOError:
            from scripts.mac_test.offload import recover_idle_fixed_offload_folder

            path = build_folders.check_fixed_repository_placement(name, machine=machine)
            try:
                recovered = recover_idle_fixed_offload_folder(path, target)
            except (OSError, ValueError) as error:
                raise BlockingIOError(str(error)) from error
            if not recovered:
                raise
            checkout = lease.enter_context(build_folders.fixed_repository_build_folder(name, machine=machine, unit=unit))
        if checkout != expected:
            raise OSError(f"{checkout}: the fixed checkout changed")
        if os.path.lexists(record):
            raise BlockingIOError(f"{record}: the attempt already has a saved build folder")
        _ = build_folders.fixed_cargo_folder(checkout)
        fence = record.with_suffix(".lock")
        fence.parent.mkdir(parents=True, exist_ok=True)
        marker = build_folders.copy_keep_file(checkout)
        with fence.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.samestat(fence.stat(), os.fstat(lock.fileno())):
                raise BlockingIOError(f"{fence}: the dispatch fence changed")
            print("build_folder=" + json.dumps(str(checkout)), flush=True)
            if read_order() != "+":
                fence.unlink()
                return 1
            write_text_atomic(record, str(checkout.resolve()) + "\n", new_file_mode=0o600)
            write_text_atomic(marker, str(record) + "\n", new_file_mode=0o600)
            if private_temp:
                confirmation = offload_folder_record.prepare_run_temp(checkout, record)
        # Keep the fixed build lease. The receiver and test take their own holds.
        # An early end keeps the record and the fence, so the next attempt first proves that the work ended.
        setup.close()
        clear = False
        try:
            print(confirmation.decode(), end="", flush=True)
            clear = read_order() == "\n"
        finally:
            lease.close()
            if private_temp and not clear:
                offload_folder_record.finish_disconnected_run(checkout, record)
        if not clear:
            return 1
        clear_fixed_folder_record(SavedOffloadFolder(record))
        print("build_folder_cleared", flush=True)
        return 0


class SavedSmokeFolder(TypedDict):
    checkout: str
    launch: str
    bundle: str
    upload_root_resolved: Literal[True]


def smoke_folder_record(episode: str) -> Path:
    """Name the recovery record on the Mac for this episode."""
    if uuid.UUID(hex=episode).hex != episode:
        raise ValueError("the Mac smoke run has an invalid episode")
    return Path.home() / ".local/state/mac-queue/smoke-folders" / (episode + ".json")


def smoke_launch_token(checkout: Path, episode: str) -> Path:
    return checkout / f".mac-smoke-launch-{episode}"


def _read_smoke_removal_intent(parent: build_folders.AuthorizedRemovalParent, intent: str) -> dict[str, object]:
    fields = cast(object, json.loads(parent.read_file(intent)))
    if not isinstance(fields, dict):
        raise ValueError(f"{parent.path / intent}: invalid smoke removal intent")
    return cast(dict[str, object], fields)


def _smoke_removal_stage(path: Path, fields: Mapping[str, object]) -> build_folders.StagedRemoval:
    from scripts.lib import build_folders

    stage = build_folders.StagedRemoval.read(fields)
    if stage is None:
        raise ValueError(f"{path}: invalid smoke removal intent")
    return stage


@contextlib.contextmanager
def hold_smoke_removal(path: Path, parent: build_folders.AuthorizedRemovalParent, intent: str) -> Generator[Path]:
    """Hold a smoke folder and both removal stages through record retirement."""
    from scripts.lib import build_folders

    def saved() -> build_folders.StagedRemoval | None:
        return _smoke_removal_stage(path, _read_smoke_removal_intent(parent, intent)) if parent.contains(intent) else None

    previous = saved()
    recovery = previous.path_for(path) if previous is not None else None
    stage = build_folders.removal_stage_path(path)
    names = (path.with_name(intent), stage) if recovery is None else (path.with_name(intent), stage, recovery)
    with build_folders.hold_removal_names(path, parent, *names):
        if saved() != previous:
            raise BlockingIOError(f"{path}: the saved smoke removal stage changed")
        yield stage


def _recover_smoke_removal(path: Path, parent: build_folders.AuthorizedRemovalParent,
                           intent: str, stage: build_folders.StagedRemoval) -> None:
    from scripts.lib import build_folders

    if not stage.recover(path, parent=parent):
        raise OSError(f"{path}: cannot recover the staged smoke folder")
    if not parent.contains(path.name):
        released = build_folders.release_removed_folder(path, parent=parent)
        if released not in (build_folders.FolderPairRelease.RELEASED, build_folders.FolderPairRelease.PAIR_ABSENT):
            raise OSError(f"{path}: {released.value}")
    parent.unlink(intent)


def _stage_smoke_removal(path: Path, parent: build_folders.AuthorizedRemovalParent,
                         intent: str, info: os.stat_result, record: Mapping[str, object], *,
                         reserved_stage: Path) -> bool:
    from scripts.lib import build_folders

    def save_stage(tree: build_folders.CheckedRemovalTree) -> None:
        tree.write_intent(intent, {**record, **build_folders.StagedRemoval.from_tree(tree).fields()})

    removed = build_folders.remove_build_folder(path, parent=parent, expected=info, wait=False,
                                                transient_lock=True, before_stage=save_stage,
                                                reserved_stage=reserved_stage)
    if removed:
        parent.unlink(intent)
    return removed


def _remove_smoke_upload(path: Path, parent: build_folders.AuthorizedRemovalParent) -> None:
    intent = f".{path.name}.smoke-removal.json"
    with hold_smoke_removal(path, parent, intent) as reserved_stage:
        if parent.contains(intent):
            stage = _smoke_removal_stage(path, _read_smoke_removal_intent(parent, intent))
            _recover_smoke_removal(path, parent, intent, stage)
        with contextlib.suppress(FileNotFoundError):
            info = parent.check_entry(path.name)
            if not _stage_smoke_removal(path, parent, intent, info, {}, reserved_stage=reserved_stage):
                raise OSError(f"{path}: guarded smoke bundle removal refused")


def _resolve_smoke_upload(bundle: Path, episode: str) -> Path:
    directory = bundle.parent
    if directory.name != f"{bundle.name}.{episode}":
        raise ValueError("the smoke bundle must use the episode upload directory")
    return directory.parent.resolve() / directory.name / bundle.name


def clear_smoke_bundle(bundle: Path, episode: str) -> None:
    """Remove the upload directory before a delayed SFTP open can use it."""
    from scripts.lib import build_folders

    if bundle.parent.name != f"{bundle.name}.{episode}":
        with (contextlib.suppress(FileNotFoundError),
              build_folders.authorized_removal_parent(bundle) as parent,
              build_folders.hold_removal_names(bundle, parent)):
            parent.unlink(bundle.name)
        return
    _clear_resolved_smoke_upload(_resolve_smoke_upload(bundle, episode), episode)


def _clear_resolved_smoke_upload(bundle: Path, episode: str) -> None:
    from scripts.lib import build_folders

    directory = bundle.parent
    if not directory.is_absolute() or directory.name != f"{bundle.name}.{episode}":
        raise ValueError("the smoke bundle must use the resolved episode upload directory")
    retired = directory.with_name(directory.name + ".retired")
    with contextlib.suppress(FileNotFoundError):
        with build_folders.authorized_removal_parent(directory) as parent:
            if parent.path != directory.parent:
                raise build_folders.RemovalTreeChanged(f"{directory.parent}: the smoke upload root changed")
            for path in (directory, retired):
                _remove_smoke_upload(path, parent.for_target(path))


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
    upload_root_resolved = values.get("upload_root_resolved", False)
    if (not isinstance(checkout_path, str) or not isinstance(launch, str) or not isinstance(bundle, str)
            or not isinstance(upload_root_resolved, bool)):
        raise ValueError(f"{record}: the smoke recovery record is invalid")
    checkout = Path(checkout_path)
    if not checkout.is_absolute() or checkout.resolve() != checkout:
        raise ValueError(f"{record}: the saved smoke folder is invalid")
    keep = build_folders.copy_keep_file(checkout)
    upload = Path(bundle)
    upload_names = (upload.parent, upload.parent.with_name(upload.parent.name + ".retired")) if (
        bundle and upload.parent.name == f"{upload.name}.{episode}") else (upload,) if bundle else ()
    with (build_folders.hold_path_changes((checkout, keep, record, *upload_names)),
          build_folders.fixed_folder_cleanup_lease(checkout, record) as lease):
        if bundle:
            if upload_root_resolved:
                _clear_resolved_smoke_upload(Path(bundle), episode)
            else:
                clear_smoke_bundle(Path(bundle), episode)
        if isinstance(lease, build_folders.HeldFixedFolderCleanup):
            environment = {**os.environ, "MAC_SMOKE_LAUNCH_TOKEN": str(smoke_launch_token(checkout, episode)),
                           build_folders.COPY_KEEP_ENV: str(keep)}
            script = Path(__file__).resolve().parents[1] / "production/mac_run.sh"
            with build_folders.child_publication_descriptors(
                (), build_folders.held_build_folder_descriptors(),
            ) as descriptors:
                result = subprocess.run([str(script), "cleanup-copy", str(checkout), launch],
                                        cwd=Path.home(), env=environment, stdin=subprocess.DEVNULL,
                                        pass_fds=descriptors)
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

    episode = os.environ["MAC_PLACEMENT"].partition("/")[0]
    record = smoke_folder_record(episode)
    if ref:
        bundle = str(_resolve_smoke_upload(Path(bundle), episode))
    machine = remote.this_machine()
    registration = build_folders.FixedCheckoutRegistration.MAC_SMOKE
    checkout_source = build_folders.FixedCheckoutSource(source, registration)
    repository = build_folders.repo_word(source)
    expected = build_folders.check_fixed_repository_placement(repository, machine=machine,
                                                               checkout_source=checkout_source)
    upload = Path(bundle).parent
    upload_names = (upload, upload.with_name(upload.name + ".retired")) if ref else ()
    with (build_folders.hold_path_changes((expected, build_folders.copy_keep_file(expected), record, *upload_names)),
          build_folders.fixed_repository_build_folder(repository, machine=machine,
                                                       unit=unit, checkout_source=checkout_source) as checkout,
          copies.local_mirror_lease(checkout, unit, create_tree=False)):
        if checkout != expected:
            raise OSError(f"{checkout}: the smoke checkout changed")
        locks = tuple(dict.fromkeys((*build_folders.held_build_folder_descriptors(), *copies.COMMAND_LOCKS.get(),
                                     *build_folders.held_publication_descriptors())))
        timeout = build_folders.repository_git_timeout()
        if os.path.lexists(record):
            raise ValueError(f"{record}: the smoke run already has a saved folder")
        saved_checkout = checkout.resolve(strict=True)
        marker = build_folders.copy_keep_file(saved_checkout)
        saved: SavedSmokeFolder = {"checkout": str(saved_checkout), "launch": launch,
                                   "bundle": bundle if ref else "", "upload_root_resolved": True}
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
            upload.parent.mkdir(mode=0o700)
            try:
                print(f"mac_smoke_upload={episode}", flush=True)
                if sys.stdin.read(1) != "\n":
                    return 4
                with build_folders.child_publication_descriptors((), locks) as descriptors:
                    _ = subprocess.run(["git", "-C", str(source), "fetch", "-q", "--no-tags", "--no-write-fetch-head",
                                        "--", bundle, ref], stdin=subprocess.DEVNULL,
                                       pass_fds=descriptors, timeout=timeout, check=True)
            finally:
                _clear_resolved_smoke_upload(upload, episode)
        target = build_folders.fixed_cargo_folder(checkout)
        environment = {**os.environ,
                       "CARGO_TARGET_DIR": str(target), "CARGO_BUILD_BUILD_DIR": str(target),
                       build_folders.COPY_KEEP_ENV: str(marker),
                       "MAC_SMOKE_SAVED_FOLDER": str(record),
                       "COPIES_COMMAND_LEASE_FDS": ",".join(map(str, locks))}

        reserved = ("target", build_folders.COPY_USE_STAMP, *floor_claims.MIRROR_METADATA,
                    *(path.name for path in sorted(checkout.glob(".mac-smoke-launch-*"))))
        with contextlib.ExitStack() as inherited:
            for descriptor in copies.COMMAND_LOCKS.get():
                _ = inherited.enter_context(build_folders.inherit_build_lock(descriptor))
            build_copies.prepare_fixed_checkout(source, checkout, commit, reserved=reserved,
                                               registration=registration)
        with build_folders.child_publication_descriptors((), locks) as descriptors:
            status = subprocess.run(command, cwd=checkout, env=environment, pass_fds=descriptors, check=False).returncode
        if os.path.lexists(marker):
            return status or 4
        record.unlink()
        return status


def run_smoke_work(work: str, cleanup: str) -> int:
    """Stop the smoke work on SSH EOF and settle the copy before its lease ends."""
    from scripts.lib.build_folders import COPY_KEEP_ENV, child_publication_descriptors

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
    with child_publication_descriptors((), locks) as descriptors:
        group = subprocess.Popen(["/bin/zsh", "-c", work], cwd=checkout, start_new_session=True,
                                 env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 pass_fds=descriptors)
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
        with child_publication_descriptors((), locks) as descriptors:
            cleared = subprocess.run(["/bin/zsh", "-c", cleanup, "cleanup-copy", str(checkout)], cwd=home,
                                     env=environment, stdin=subprocess.DEVNULL, pass_fds=descriptors)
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
        except BlockingIOError as error:
            print("build_folder_held=" + json.dumps(str(error)), flush=True)
            return os.EX_TEMPFAIL
        except (OSError, ValueError) as error:
            print(f"mac queue: {error}", file=sys.stderr)
            return 2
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
