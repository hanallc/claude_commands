"""List and remove bases that no List copy uses."""
import os
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Literal

from scripts.lib import conf, finished_output, removal_approval, removal_guard, removal_proof
from scripts.list_copy import base, manifest

KIND = removal_approval.RemovalKind.LEFT_LIST_BASE
CAUSE = removal_approval.SweepCause.LEFT_LIST_BASE
REASON = "The test copy of the List made this folder. No run uses it now."
RULE = removal_proof.RemovalProof(KIND.value, f"{KIND.value}-removal-proof.json", frozenset({REASON}))


def survey_base(path: Path) -> removal_guard.Survey:
    found = removal_guard.survey(path)
    descriptor = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if found.mounts != frozenset({(os.fstat(descriptor).st_dev, removal_guard.mount_id(descriptor))}):
            raise removal_guard.ChangedEntry("the base contains a mount or is a mount")
    finally:
        os.close(descriptor)
    return found


def sweep_settings() -> tuple[manifest.BaseSettings | manifest.PrivateStores, int]:
    try:
        copy_settings = conf.read(manifest.CONFIG)
        if copy_settings.effective_key("shared_copy.folder") not in copy_settings.keys():
            return manifest.PrivateStores.ALL, 0
        settings = manifest.read().base
        if isinstance(settings, manifest.BaseSettings) and removal_guard.is_real_directory(settings.folder):
            return settings, conf.read("lint").whole("disk_cleanup.lock_wait_seconds")
    except (OSError, ValueError, RuntimeError) as error:
        print(f"base sweep: {removal_guard.single_line(error)}", file=sys.stderr)
    return manifest.PrivateStores.ALL, 0


def base_rows(plan: removal_guard.RemovalList | removal_guard.ListMode,
              stop_requested: Callable[[], bool]) -> list[removal_guard.ListedEntry]:
    rows: list[removal_guard.ListedEntry] = []
    settings, limit = sweep_settings()
    if not isinstance(settings, manifest.BaseSettings):
        return rows
    for path in sorted(settings.folder.glob("base-*")):
        if stop_requested():
            break
        try:
            if not base.is_base(path):
                continue
            with base.lock_free_base(path, limit):
                pass
            found = survey_base(path)
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_reviewed(path, found.size, REASON, found.fingerprint)
                rows.append(plan.rows[path])
            else:
                print(f"kept for a manual removal list: {path} (sweep, {REASON})")
        except (OSError, ValueError, RecursionError, removal_guard.Refused) as error:
            print(f"kept {str(path)!r}: {removal_guard.single_line(error)}")
    return rows


def remaining_size(row: removal_guard.ListedEntry) -> int:
    try:
        return removal_guard.survey(row.path).size
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, RecursionError, removal_guard.Refused):
        return row.size


def permitted() -> bool:
    if not RULE.proved():
        print("base sweep: report only. The base proof record is missing or invalid.")
        return False
    if fault := removal_approval.approval_fault(KIND):
        print(f"base sweep: report only. {fault}.")
        return False
    return True


def remove_base_rows(rows: Sequence[removal_guard.ListedEntry], stop_requested: Callable[[], bool]) -> int:
    status = 0
    settings, limit = sweep_settings()
    if not isinstance(settings, manifest.BaseSettings):
        return 0
    for row in rows:
        if stop_requested():
            break
        if row.path.parent != settings.folder or row.reason != REASON:
            continue
        if not permitted():
            break
        extent: Literal["whole", "partial"] = "whole"
        size = row.size
        message = f"removed {CAUSE} {str(row.path)!r}"
        try:
            with base.lock_free_base(row.path, limit):
                if survey_base(row.path).fingerprint != row.fingerprint:
                    raise removal_guard.ChangedEntry("the base changed since the sweep listed it")
                if stop_requested() or not permitted():
                    break
                try:
                    base.remove_locked(row.path)
                except OSError as error:
                    extent = "partial"
                    size = max(0, row.size - remaining_size(row))
                    message = f"removed part of {str(row.path)!r}: {removal_guard.single_line(error)}"
                    status = 1
        except (OSError, ValueError, RecursionError, removal_guard.Refused) as error:
            print(f"kept {str(row.path)!r}: {removal_guard.single_line(error)}")
            continue
        if not finished_output.record_sweep_removal(str(row.path), CAUSE, size, extent, time.time()):
            status = 1
        try:
            print(message, flush=True)
        except (OSError, ValueError) as error:
            status = 1
            with suppress(OSError, ValueError):
                print(f"base sweep: {removal_guard.single_line(error)}", file=sys.stderr)
    return status
