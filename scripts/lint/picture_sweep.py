"""List and remove old change pictures that no List item or review row names."""
from __future__ import annotations

import sys
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Literal

from scripts.lib import conf, file_lock, finished_output, removal_approval, removal_guard, removal_proof

KIND = removal_approval.RemovalKind.UNUSED_PICTURE
REASON = "old change picture that no List item or review row names"
CAUSE = removal_approval.SweepCause.UNUSED_PICTURE
RULE = removal_proof.RemovalProof(KIND.value, f"{KIND.value}-removal-proof.json", frozenset({REASON}))


def print_error(message: str, label: str = "picture") -> None:
    """A closed error output must not end the sweep."""
    with suppress(OSError, ValueError):
        print(f"{label} sweep: {message}", file=sys.stderr)


@contextmanager
def report_read_error() -> Generator[None]:
    from scripts.production import change_review, staff

    # ListError and Unusable derive from ValueError. StaffUnreadable derives from OSError.
    try:
        yield
    except (OSError, ValueError, RuntimeError, staff.StaffRefused, staff.StaffNotFound, change_review.ChangeReviewError) as error:
        print_error(removal_guard.single_line(error))


def picture_rows(plan: removal_guard.RemovalList | removal_guard.ListMode,
                 stop_requested: Callable[[], bool], timing: AbstractContextManager[None]) -> list[removal_guard.ListedEntry]:
    from scripts.review_links import image_store, review_link

    rows: list[removal_guard.ListedEntry] = []
    try:
        root = review_link.review_root().resolve()
        try:
            _ = (root / image_store.CHANGE_FOLDER).lstat()
        except FileNotFoundError:
            return rows
    except (OSError, ValueError, RuntimeError) as error:
        print_error(removal_guard.single_line(error))
        return rows

    from scripts.review_links import images

    with timing, report_read_error():
        for path in images.unclaimed_change_images(root, time.time()).folders:
            if stop_requested():
                break
            try:
                with removal_guard.check_picture(path) as (_, found, _):
                    if isinstance(plan, removal_guard.RemovalList):
                        _ = plan.add_reviewed(path, found.size, REASON, found.fingerprint)
                        rows.append(plan.rows[path])
                    else:
                        print(f"kept for a manual removal list: {path} (sweep, {REASON})")
            except (OSError, ValueError, removal_guard.Refused) as error:
                print(f"kept {str(path)!r}: {removal_guard.single_line(error)}")
    return rows


def removal_stops(stop_requested: Callable[[], bool]) -> bool:
    if stop_requested():
        return True
    if fault := removal_approval.approval_fault(KIND):
        print(f"picture sweep: report only. {fault}.")
        return True
    return False


class PictureSweepStopped(Exception):
    """The stop request or the approval ends the batch."""


def check_before_delete(name: str, stop_requested: Callable[[], bool]) -> None:
    from scripts.production import list_records

    # A List writer can take the picture lock under the List lock. Never reverse that order.
    named = list_records.scan_list_records(require_root=True, naming=(name,))
    if removal_stops(stop_requested):
        raise PictureSweepStopped
    if named:
        raise removal_guard.ChangedEntry("a List item names the picture")


def report_removal(path: Path, size: int, extent: Literal["whole", "partial"], message: str,
                   cause: removal_approval.SweepCause = CAUSE, label: str = "picture") -> int:
    recorded = finished_output.record_sweep_removal(str(path), cause, size, extent, time.time())
    try:
        print(message, flush=True)
    except (OSError, ValueError) as error:
        print_error(f"could not print the removal of {str(path)!r}: {removal_guard.single_line(error)}", label)
        return 1
    return int(not recorded or extent == "partial")


def remove_picture_rows(rows: Sequence[removal_guard.ListedEntry], stop_requested: Callable[[], bool]) -> int:
    if not rows or stop_requested():
        return 0
    if not RULE.proved():
        print("picture sweep: report only. The picture proof record is missing or invalid.")
        return 0
    if removal_stops(stop_requested):
        return 0

    from scripts.production import change_review, list_records
    from scripts.review_links import images, review_link

    status = 0
    with report_read_error():
        root = review_link.review_root().resolve()
        limit = conf.read("lint").whole("disk_cleanup.lock_wait_seconds")
        # A search for one name skips other damaged items. This full search without the lock stops at each of them.
        _ = images.unclaimed_change_images(root, time.time())
        for row in rows:
            if removal_stops(stop_requested):
                break
            with file_lock.wait_limit(limit), change_review.image_reference_lock():
                unused = images.unclaimed_change_images(root, time.time(), folder_names=(row.path.name,))
                if row.path not in unused.folders:
                    print(f"kept {str(row.path)!r}: the picture no longer meets the removal rule")
                    continue
                try:
                    with removal_guard.check_picture(row.path) as (checked, found, approval):
                        if found.fingerprint != row.fingerprint:
                            raise removal_guard.ChangedEntry("the picture changed since the list was written")
                        removal_guard.remove_cleanup(
                            checked, approval, before_delete=partial(check_before_delete, row.path.name, stop_requested))
                except PictureSweepStopped:
                    break
                except (list_records.IncompleteListScan, file_lock.LockWaitExpired) as error:
                    print(f"kept {str(row.path)!r}: {removal_guard.single_line(error)}")
                    break
                except removal_guard.PartialCleanup as error:
                    message = f"removed part of {str(row.path)!r}: {removal_guard.single_line(error)}"
                    status |= report_removal(row.path, error.bytes_freed, "partial", message)
                except (OSError, ValueError, removal_guard.Refused) as error:
                    print(f"kept {str(row.path)!r}: {removal_guard.single_line(error)}")
                else:
                    status |= report_removal(row.path, row.size, "whole", f"removed {CAUSE} {str(row.path)!r}")
    return status
