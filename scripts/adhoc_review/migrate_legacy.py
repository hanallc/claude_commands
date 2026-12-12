#!/usr/bin/env python3
"""Move local review files from session IDs to staff IDs."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import stat
from contextlib import ExitStack
from enum import Enum, auto
from pathlib import Path
from typing import cast

from scripts.lib import file_lock
from scripts.message import review_hold
from scripts.production import staff
from scripts.statusline import adhoc_items


class LegacyFileKind(Enum):
    COUNT = auto()
    BATCH = auto()
    PENDING_HOLD = auto()
    PROMPT = auto()


def _modified(path: Path) -> int:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    return info.st_mtime_ns


def _validate_file(path: Path, kind: LegacyFileKind) -> None:
    if kind is LegacyFileKind.COUNT:
        _ = adhoc_items.read_row(path)
    elif kind in (LegacyFileKind.BATCH, LegacyFileKind.PENDING_HOLD):
        review_hold.validate_batch_file(path)


def _validate_session_pair(batch: Path, hold: Path) -> None:
    try:
        _ = _modified(hold)
    except FileNotFoundError:
        return
    review_hold.validate_batch_file(hold)
    review_hold.validate_batch_file(batch)


def _pending_hold_owner(record: staff.StaffSnapshot, session: str) -> staff.StaffId:
    member = record.by_member_reference(session)
    if member is not None:
        return member.id
    owners = review_hold.legacy_hold_owners(session)
    if not owners:
        return staff.StaffId(session)
    if len(owners) != 1:
        raise ValueError("more than one staff marker names this hold")
    owner, = owners
    member = record.by_id(staff.StaffId(owner))
    if member is None:
        raise ValueError(f"the hold marker names missing staff ID {owner}")
    return member.id


def _move(source: Path, target: Path, locks: set[Path], kind: LegacyFileKind,
          preview: dict[Path, int] | None) -> None:
    with ExitStack() as scope:
        if preview is None:
            for lock in sorted(locks):
                lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if scope.enter_context(file_lock.exclusive(lock, wait=False)) is file_lock.LockResult.BUSY:
                    raise OSError("file in use")
        written = _modified(source)
        planned = preview is not None and target in preview
        if preview is not None and planned:
            saved = preview[target]
        else:
            try:
                saved = _modified(target)
            except FileNotFoundError:
                saved = None
        if kind is LegacyFileKind.PENDING_HOLD and saved is not None:
            print(f"Skipped {source}: {target} exists")
            return
        if kind is LegacyFileKind.BATCH and saved is not None:
            try:
                review_hold.merge_legacy_hold(source, target, dry_run=preview is not None)
            except review_hold.SeparateBatchReservations:
                target = review_hold.migrated_batch_key(target.stem, source.stem).state_path
                try:
                    _ = _modified(target)
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError(f"the separate batch {target} already exists") from None
                if preview is None:
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    _ = source.replace(target)
                action = "Moved" if preview is None else "Would move"
            else:
                if preview is None:
                    source.unlink()
                action = "Merged" if preview is None else "Would merge"
            print(f"{action} {source} -> {target}")
            return

        _validate_file(source, kind)
        if saved is not None and not planned:
            _validate_file(target, kind)
        if saved is not None and saved >= written:
            if preview is None:
                source.unlink()
            print(f"Skipped {source}: kept {target}")
        else:
            if preview is None:
                _ = source.replace(target)
            else:
                preview[target] = written
            action = "Moved" if preview is None else "Would move"
            print(f"{action} {source} -> {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--dry-run", action="store_true")
    preview: dict[Path, int] | None = {} if cast(bool, parser.parse_args().dry_run) else None
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        record = staff.StaffSnapshot(())
    except (OSError, ValueError, staff.StaffRefused) as error:
        parser.exit(1, f"Staff record: {error}\n")

    root = Path.home() / ".local/state/adhoc_review"
    batches, holds = root / ".batches", root / ".holds"
    skipped_session_pairs: set[str] = set()
    layouts = (
        (root, root, "", LegacyFileKind.COUNT),
        (batches, batches, ".json", LegacyFileKind.BATCH),
        (holds, batches, ".json", LegacyFileKind.PENDING_HOLD),
        (holds, holds, ".prompt", LegacyFileKind.PROMPT),
    )
    for directory, destination, suffix, kind in layouts:
        for source in sorted(directory.glob(f"[!.]*{suffix}")):
            if directory == root and source.is_dir():
                continue
            identity = source.name.removesuffix(suffix)
            if directory == holds and identity in skipped_session_pairs:
                continue
            if directory == holds and identity.startswith(review_hold.MIGRATED_BATCH_PREFIX):
                continue
            if directory == batches and identity.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
                continue
            try:
                if kind is LegacyFileKind.PENDING_HOLD:
                    owner = _pending_hold_owner(record, identity)
                else:
                    if identity in record.rows_by_id:
                        continue
                    member = record.by_current_session(identity)
                    if member is None:
                        print(f"Skipped {source}: no matching legacy session")
                        continue
                    owner = member.id
                target = destination / (owner + suffix)
                locks = ({root / ".counts.lock"} if directory == root else
                         {directory / (identity + ".lock"), destination / (owner + ".lock")})
                if kind is LegacyFileKind.BATCH:
                    try:
                        _validate_session_pair(source, holds / source.name)
                    except review_hold.BATCH_READ_ERRORS:
                        skipped_session_pairs.add(identity)
                        raise
                with ExitStack() as scope:
                    if preview is None and kind in (LegacyFileKind.BATCH, LegacyFileKind.PENDING_HOLD):
                        for recipient in sorted({staff.StaffId(identity), owner}):
                            _ = scope.enter_context(review_hold.pause_lock(recipient))
                    _move(source, target, locks, kind, preview)
            except review_hold.BATCH_READ_ERRORS as error:
                reason = " ".join(str(error).splitlines())
                print(f"Skipped {source}: {reason}")


if __name__ == "__main__":
    main()
