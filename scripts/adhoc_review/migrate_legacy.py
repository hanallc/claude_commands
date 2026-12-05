#!/usr/bin/env python3
"""Move local review files from current session IDs to staff IDs."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import stat
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import cast

from scripts.lib import file_lock
from scripts.message import review_hold
from scripts.production import staff
from scripts.statusline import adhoc_items


def _modified(path: Path) -> int:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    return info.st_mtime_ns


def _move(source: Path, target: Path, locks: set[Path], validate: Callable[[Path], object] | None,
          preview: dict[Path, int] | None) -> None:
    with ExitStack() as scope:
        if preview is None:
            for lock in sorted(locks):
                lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if scope.enter_context(file_lock.exclusive(lock, wait=False)) is file_lock.LockResult.BUSY:
                    raise OSError("file in use")
        written = _modified(source)
        if validate is not None:
            _ = validate(source)
        planned = preview is not None and target in preview
        if preview is not None and planned:
            saved = preview[target]
        else:
            try:
                saved = _modified(target)
            except FileNotFoundError:
                saved = None
        if saved is not None and saved >= written:
            if validate is not None and not planned:
                _ = validate(target)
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
    layouts: tuple[tuple[Path, Path, str, Callable[[Path], object] | None], ...] = (
        (root, root, "", adhoc_items.read_row),
        (batches, batches, ".json", review_hold.validate_batch_file),
        (holds, batches, ".json", review_hold.validate_batch_file),
        (holds, holds, ".prompt", None),
        (holds, holds, ".held.md", None),
    )
    for directory, destination, suffix, validate in layouts:
        for source in sorted(directory.glob(f"[!.]*{suffix}")):
            if directory == root and source.is_dir():
                continue
            identity = source.name.removesuffix(suffix)
            if directory == batches and identity.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
                continue
            member = record.by_current_session(identity)
            if identity in record.rows_by_id and (directory != holds or suffix != ".json"):
                continue
            if member is None or (member.id != identity and identity in record.rows_by_id):
                print(f"Skipped {source}: no matching legacy session")
                continue
            target = destination / (member.id + suffix)
            locks = ({root / ".counts.lock"} if directory == root else
                     {directory / (identity + ".lock"), destination / (member.id + ".lock")})
            try:
                _move(source, target, locks, validate, preview)
            except review_hold.BATCH_READ_ERRORS as error:
                reason = " ".join(str(error).splitlines())
                print(f"Skipped {source}: {reason}")


if __name__ == "__main__":
    main()
