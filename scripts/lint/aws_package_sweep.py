"""List and remove AWS test packages after their last use."""
from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
import re
import sys
import time

from scripts.lib import build_folder_lock, build_folders, conf, file_lock, removal_approval, removal_guard, removal_proof
from scripts.lint import picture_sweep

KIND = removal_approval.RemovalKind.AWS_TEST_PACKAGE
CAUSE = removal_approval.SweepCause.AWS_TEST_PACKAGE
LABEL = "AWS package"
REASON = "AWS test package that no run used since the cutoff"
RULE = removal_proof.RemovalProof(KIND.value, f"{KIND.value}-removal-proof.json", frozenset({REASON}))
KEY = re.compile("[0-9a-f]{64}")


def cache_folder() -> Path:
    from scripts.aws_target.config import gpu_trial_target

    return build_folders.build_folder_path(gpu_trial_target("closure-cache"))


@contextmanager
def check_package(path: Path, cache: Path, cutoff: float) -> Generator[
        tuple[removal_guard.SingleLinkFileFolder, removal_guard.Survey, removal_guard.ApprovedCleanup]]:
    if sys.platform != "linux" or path.parent != cache or not KEY.fullmatch(path.name):
        raise removal_guard.Refused(removal_guard.RefusalReason.UNMATCHED_FORM, str(path))
    with removal_guard.check_file_folder(path, LABEL) as (checked, found, approval):
        if (checked.info.st_uid != os.getuid() or approval.entries[path].children != ("closure.export", "sha256")
                or approval.newest_ctime_ns() >= cutoff * 1_000_000_000):
            raise removal_guard.ChangedEntry("the package does not meet the removal rule")
        yield checked, found, approval


def package_rows(plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float,
                 stop_requested: Callable[[], bool], timing: AbstractContextManager[None],
                 ) -> list[removal_guard.ListedEntry]:
    rows: list[removal_guard.ListedEntry] = []
    try:
        cache = cache_folder()
        with build_folder_lock.open_folder_parent(cache / "entry", Path("/"), create=False) as directory:
            names = os.listdir(directory)
    except FileNotFoundError:
        return rows
    except (OSError, ValueError) as error:
        picture_sweep.print_error(removal_guard.single_line(error), LABEL)
        return rows
    with timing:
        for name in names:
            if stop_requested():
                break
            if not KEY.fullmatch(name):
                continue
            path = cache / name
            try:
                with check_package(path, cache, cutoff) as (_, found, _):
                    if isinstance(plan, removal_guard.RemovalList):
                        _ = plan.add_reviewed(path, found.size, REASON, found.fingerprint)
                        rows.append(plan.rows[path])
                    else:
                        print(f"kept for a manual removal list: {path} (sweep, {REASON})")
            except (removal_guard.ChangedEntry, removal_guard.Refused):
                continue
            except (OSError, ValueError) as error:
                print(f"kept {str(path)!r}: {removal_guard.single_line(error)}")
    return rows


class PackageLockWaitExpired(BlockingIOError):
    """The controller or cache lock stayed busy until the deadline."""


@contextmanager
def package_locks(cache: Path, limit: int) -> Generator[Callable[[], None]]:
    from scripts.aws_target import config, gpu_trial_records

    control = config.gpu_trial_root() / gpu_trial_records.CLOSURE_CACHE / "controller"
    deadline = time.monotonic() + limit
    descriptors: dict[Path, int] = {}

    def remaining() -> build_folder_lock.ProbeTiming:
        return build_folder_lock.ProbeTiming(max(0, deadline - time.monotonic()), file_lock.LOCK_RETRY_SECONDS)

    def check_locks() -> None:
        for path, descriptor in descriptors.items():
            with build_folder_lock.open_folder_parent(path, Path("/"), create=False) as directory:
                if not build_folder_lock.lock_current(path, directory, descriptor):
                    raise removal_guard.ChangedEntry(f"{path}.lock changed")

    # hold_named_lock adds .lock. Neither lock needs a new lease record or a use stamp.
    with ExitStack() as locks:
        for path in (control, cache):
            held = locks.enter_context(build_folder_lock.hold_named_lock(
                path, Path("/"), mode=fcntl.LOCK_EX, create=False, timing=remaining,
                allocation_check=build_folder_lock.parent_current,
                busy=PackageLockWaitExpired(f"the wait for {path}.lock expired"),
                changed=removal_guard.ChangedEntry(f"{path}.lock changed")))
            if held is None:
                raise FileNotFoundError(f"{path}.lock is missing")
            descriptors[path] = held
        yield check_locks


class PackageSweepStopped(Exception):
    """The sweep lost permission to remove packages."""


def remove_package_rows(rows: Sequence[removal_guard.ListedEntry], cutoff: float,
                        stop_requested: Callable[[], bool]) -> int:
    if not rows:
        return 0

    def check_permission() -> None:
        if stop_requested():
            raise PackageSweepStopped("stop requested")
        if not RULE.proved():
            raise PackageSweepStopped("report only. The package proof record is missing or invalid")
        if fault := removal_approval.approval_fault(KIND):
            raise PackageSweepStopped(f"report only. {fault}")

    def check_before_delete() -> None:
        check_permission()
        check_locks()

    status = 0
    cache = cache_folder()
    limit = conf.read("lint").whole("disk_cleanup.lock_wait_seconds")
    for row in rows:
        try:
            check_permission()
            with (package_locks(cache, limit) as check_locks,
                  check_package(row.path, cache, cutoff) as (checked, found, approval)):
                if found.fingerprint != row.fingerprint:
                    raise removal_guard.ChangedEntry("the package changed after publication")
                removal_guard.remove_cleanup(checked, approval, before_delete=check_before_delete)
        except PackageSweepStopped as error:
            print(f"{LABEL} sweep: {removal_guard.single_line(error)}.")
            break
        except PackageLockWaitExpired as error:
            print(f"{LABEL} sweep: kept the remaining packages. {removal_guard.single_line(error)}")
            break
        except removal_guard.PartialCleanup as error:
            message = f"removed part of {str(row.path)!r}: {removal_guard.single_line(error)}"
            status |= picture_sweep.report_removal(row.path, error.bytes_freed, "partial", message, CAUSE, LABEL)
        except (OSError, ValueError, removal_guard.Refused) as error:
            print(f"kept {str(row.path)!r}: {removal_guard.single_line(error)}")
        else:
            message = f"removed {CAUSE} {str(row.path)!r}"
            status |= picture_sweep.report_removal(row.path, row.size, "whole", message, CAUSE, LABEL)
    return status
