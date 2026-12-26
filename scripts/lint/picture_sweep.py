"""List and remove old change pictures that no List item or review row names."""
from __future__ import annotations

import time
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager

from scripts.lib import conf, file_lock, finished_output, removal_approval, removal_guard, removal_proof

KIND = removal_approval.RemovalKind.UNUSED_PICTURE
REASON = "old change picture that no List item or review row names"
CAUSE = removal_approval.SweepCause.UNUSED_PICTURE
RULE = removal_proof.RemovalProof(KIND.value, f"{KIND.value}-removal-proof.json", frozenset({REASON}))


@contextmanager
def report_read_error() -> Generator[None]:
    from scripts.production import change_review, staff

    # ListError and Unusable derive from ValueError. StaffUnreadable derives from OSError.
    try:
        yield
    except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound, change_review.ChangeReviewError) as error:
        print(f"picture sweep: {removal_guard.single_line(error)}")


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
    except (OSError, ValueError) as error:
        print(f"picture sweep: {removal_guard.single_line(error)}")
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


def remove_picture_rows(rows: Sequence[removal_guard.ListedEntry], stop_requested: Callable[[], bool]) -> int:
    if not rows or stop_requested():
        return 0
    if not RULE.proved():
        print("picture sweep: report only. The picture proof record is missing or invalid.")
        return 0
    if removal_stops(stop_requested):
        return 0

    from scripts.production import change_review
    from scripts.review_links import images, review_link

    removed: list[tuple[removal_guard.ListedEntry, float]] = []
    with report_read_error():
        root = review_link.review_root().resolve()
        limit = conf.read("lint").whole("disk_cleanup.lock_wait_seconds")
        with file_lock.wait_limit(limit), change_review.image_reference_lock():
            unused = set(images.unclaimed_change_images(root, time.time()).folders)
            for row in rows:
                if removal_stops(stop_requested):
                    break
                if row.path not in unused:
                    print(f"kept {str(row.path)!r}: the picture no longer meets the removal rule")
                    continue
                try:
                    with removal_guard.check_picture(row.path) as (checked, found, approval):
                        if found.fingerprint != row.fingerprint:
                            raise removal_guard.ChangedEntry("the picture changed since the list was written")
                        removal_guard.remove_cleanup(checked, approval)
                        removed.append((row, time.time()))
                except (OSError, ValueError, removal_guard.Refused) as error:
                    print(f"kept {str(row.path)!r}: {removal_guard.single_line(error)}")

    status = 0
    for row, at in removed:
        print(f"removed {CAUSE} {str(row.path)!r}")
        if not finished_output.record_sweep_removal(str(row.path), CAUSE, row.size, "whole", at):
            status = 1
    return status
