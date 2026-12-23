"""Read the trial files and claims for Hana GPU runs."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from inspect import currentframe
from pathlib import Path
from types import CodeType
from typing import cast

from scripts.aws_target import config as aws_config, ledger
from scripts.build_targets import target_config
from scripts.lib import process_start, process_stop
from scripts.mac_test import claim_state


CLOSURE_CACHE = '.closure-cache'


def imported_module_code() -> CodeType:
    frame = currentframe()
    try:
        assert frame is not None and frame.f_back is not None
        return frame.f_back.f_code
    finally:
        del frame


IMPORTED_RECORD_CODE = imported_module_code()


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError('Expected an object with text keys')
    if any(not isinstance(key, str) for key in cast(dict[object, object], value)):
        raise ValueError('Expected an object with text keys')
    return cast(dict[str, object], value)


@contextmanager
def open_regular_input(path: Path) -> Generator[int]:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f'{path}: expected a regular file without links')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        after = os.fstat(descriptor)
        if not stat.S_ISREG(after.st_mode) or not os.path.samestat(before, after):
            raise ValueError(f'{path}: input changed before it could be read')
        yield descriptor
    finally:
        os.close(descriptor)


def read_json(path: Path) -> dict[str, object]:
    with open_regular_input(path) as descriptor, os.fdopen(descriptor, encoding='utf-8', closefd=False) as record:
        return mapping(cast(object, json.load(record)))


def string_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in cast(list[object], value)):
        raise ValueError('The Hana GPU request needs a list of strings')
    return tuple(cast(list[str], value))


def host_trial_folder(folder: Path) -> Path:
    """Require a canonical direct child of the host trial root."""
    root = aws_config.gpu_trial_root().absolute()
    if any(part.is_symlink() for part in (root, *root.parents)) or root.resolve() != root:
        raise ValueError('The GPU trial root must be canonical and contain no directory links')
    path = folder.expanduser().absolute()
    resolved = path.resolve()
    if path != resolved or resolved.parent != root or resolved.name in ('.locks', CLOSURE_CACHE):
        raise ValueError('The host trial folder must be a canonical direct child of the trial root without directory links')
    return resolved


def trial_lock_directory(folder: Path) -> Path:
    folder = host_trial_folder(folder)
    key = hashlib.sha256(str(folder).encode()).hexdigest()
    return folder.parent / '.locks' / key


def cleanup_receipt(folder: Path) -> Path:
    """Keep cleanup evidence when the prepared trial is pruned."""
    return trial_lock_directory(folder) / 'cleanup-confirmed.json'


def gpu_execution_lock(directory: Path, trial: str) -> Path:
    return trial_lock_directory(aws_config.gpu_trial_root() / trial) / 'execution' if re.fullmatch(r'[0-9a-f]{32}', trial) else directory


def gpu_attempt_id(trial_id: str, size: str, region: str = '', zone: str = '') -> str:
    parts = (trial_id, size, region) if region else (trial_id, size)
    if zone:
        parts += (zone,)
    return hashlib.sha256(':'.join(parts).encode()).hexdigest()


def online_gpu_attempt_id(online: dict[str, object], size: str) -> str:
    if 'selected_attempt' in online:
        return ledger.text(online, 'selected_attempt')
    # Older quota retries use the region alone in the attempt ID.
    region = ledger.text(online, 'region') if online.get('quota_refused_regions') else ''
    return gpu_attempt_id(ledger.text(online, 'trial'), size, region)


def gpu_box(folder: Path, trial_id: str, size: str, attempt: str) -> Path:
    box = folder / 'boxes' / size
    if attempt == gpu_attempt_id(trial_id, size):
        return box
    if not re.fullmatch(r'[a-f0-9]{64}', attempt):
        raise ValueError('The GPU attempt ID is invalid')
    return box / attempt


def gpu_claim_paths() -> claim_state.StatePaths:
    return claim_state.StatePaths(target_config.ssh_target_state_directory('hana-gpu'), 'hana-gpu', platform='linux')


def retain_cargo_claim(claim: str, folder: Path) -> None:
    """Keep the live claim until the worker releases its lock and the ledger confirms cleanup."""
    from scripts.lib.atomic_file import write_text_atomic

    if folder != aws_config.gpu_trial_root() / claim or not re.fullmatch(r'[0-9a-f]{32}', claim):
        raise ValueError('The Cargo worker has a different claim folder')
    paths = claim_state.state_paths('cargo-aws')
    with claim_state.locked(paths.lock):
        for held in claim_state.read_claims(paths):
            record = held.record
            if (record['claim_id'] == claim and 'remote_host' in record and not record.get('cleanup_pending')
                    and process_start.process_start(record['pid']) == process_start.Started(record['proc_start'])):
                write_text_atomic(held.path, json.dumps(dict(record, cleanup_pending=True)) + '\n')
                return
    raise ValueError('The Cargo worker has no live claim')


def gpu_claim_owner_ended(record: claim_state.RunRecord) -> bool:
    running = process_start.process_start(record['pid'])
    return not isinstance(running, process_start.Unreadable) and running != process_start.Started(record['proc_start'])


def _gpu_claim_needs_slot(record: claim_state.RunRecord) -> bool:
    """Keep the slot until the owner ends and any pending cleanup has proof."""
    return (not gpu_claim_owner_ended(record) or (bool(record.get('cleanup_pending'))
            and not assigned_gpu_cleanup_confirmed(record['claim_id'], holder_ended=True)))


def live_gpu_claims(paths: claim_state.StatePaths, *, remove_ended: bool = True) -> tuple[claim_state.HeldClaim, ...]:
    """Read claims that hold slots. Hold the claim lock during this check."""
    live: list[claim_state.HeldClaim] = []
    for held in claim_state.read_claims(paths):
        if _gpu_claim_needs_slot(held.record):
            live.append(held)
        elif remove_ended:
            held.path.unlink()
    return tuple(live)


def read_live_gpu_claims(paths: claim_state.StatePaths) -> tuple[claim_state.HeldClaim, ...]:
    """Read GPU claims without creating or changing provider state."""
    try:
        _ = paths.directory.stat()
    except FileNotFoundError:
        return ()
    with claim_state.shared_lock(paths.lock):
        return live_gpu_claims(paths, remove_ended=False)


def assigned_gpu_controller_lock(directory: Path, trial: str) -> Path:
    cargo = aws_config.gpu_trial_root() / trial / 'controller.lock'
    if cargo.is_file():
        return cargo
    controller = directory / 'gpu-size-trial'
    path = gpu_execution_lock(controller, trial) / 'controller.lock'
    return path if path.is_file() else controller / 'controller.lock'


@contextmanager
def idle_gpu_worker(lock_path: Path) -> Generator[None]:
    with ExitStack() as worker:
        try:
            lock = worker.enter_context(lock_path.open('rb'))
        except FileNotFoundError:
            pass
        else:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield


def stop_box_unit(unit: str, *, timeout: float = 5, on_absent: Callable[[], None] = lambda: None) -> int:
    stopped = subprocess.run(['systemctl', '--user', '--no-block', 'stop', unit + '.service'],
                             env=process_stop.user_systemd_environment(), check=False, timeout=timeout)
    if stopped.returncode == 5:
        on_absent()
        return 0
    return stopped.returncode


def stop_active_controller(trial: str, unit: str) -> None:
    """Ask the worker to stop before reconciliation needs its lock."""
    directory = target_config.ssh_target_state_directory('aws')
    try:
        with idle_gpu_worker(assigned_gpu_controller_lock(directory, trial)):
            return
    except BlockingIOError:
        try:
            if stop_box_unit(unit):
                print(f'Cannot stop {unit}', file=sys.stderr)
        except (OSError, subprocess.SubprocessError) as error:
            print(f'Cannot stop {unit}: {error}', file=sys.stderr)


def read_assigned_gpu_bookings(directory: Path, trial: str) -> tuple[ledger.GateReservation, ...]:
    book = ledger.CostLedger(directory)
    if (aws_config.gpu_trial_root() / trial / 'controller.lock').is_file():
        try:
            return book.gate_claim_reservations(trial)
        except FileNotFoundError:
            return ()
    return book.read_trial_bookings(trial)


def assigned_gpu_cleanup_confirmed(trial: str, *, holder_ended: bool = False,
                                  require_cleanup_record: bool = False) -> bool:
    """Read the exact trial's cleanup evidence without waiting for the worker."""
    if not re.fullmatch(r'[0-9a-f]{32}', trial):
        return False
    directory = target_config.ssh_target_state_directory('aws')
    try:
        lock_path = assigned_gpu_controller_lock(directory, trial)
        with idle_gpu_worker(lock_path):
            try:
                if read_json(cleanup_receipt(aws_config.gpu_trial_root() / trial)) == {'trial': trial}:
                    return True
            except (OSError, ValueError):
                pass
            rows = read_assigned_gpu_bookings(directory, trial)
            # The worker marks cleanup pending under its execution lock before it books a box.
            regional = lock_path.parent != directory / 'gpu-size-trial'
            has_evidence = bool(rows) or (not require_cleanup_record and (holder_ended or regional))
            return has_evidence and all(not ledger.gate_is_open(row) for row in rows)
    except (OSError, ValueError):
        return False


def settled_gpu_attempt_never_booked(trial: str, target: str = 'hana-gpu') -> bool:
    """Check the provider records after the queue confirms the exact attempt closed."""
    paths = gpu_claim_paths() if target == 'hana-gpu' else claim_state.state_paths(target)
    directory = target_config.ssh_target_state_directory('aws')
    with claim_state.shared_lock(paths.lock):
        # The worker must mark the claim under this lock before it can book a box.
        if any(held.record['claim_id'] == trial for held in claim_state.read_claims(paths)):
            return False
        try:
            return not read_assigned_gpu_bookings(directory, trial)
        except ledger.LedgerUnavailable:
            # A closed attempt can precede the first booking in the ledger.
            try:
                _ = ledger.CostLedger(directory).path.lstat()
            except FileNotFoundError:
                return True
            return False
