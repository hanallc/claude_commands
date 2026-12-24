#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Write the pass-end removal list of a unit's idle numbered copies and its run's scratch folders.

    pass_end.py --session-dir <run> [--unit <unit>]

The list is advice for removal by hand and removes nothing. This module sits above scratch.py and the
copy modules, so scratch.py imports none of them.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import sys
from pathlib import Path
from typing import cast

from scripts.copies import copies  # noqa: E402
from scripts.direct import workers  # noqa: E402
from scripts.lib import build_copies, build_folders, checkout_safety, removal_guard, scratch  # noqa: E402


def scratch_in_use(path: Path, directories: checkout_safety.ProcessDirectoriesRead) -> bool:
    return checkout_safety.occupied(path, directories) or any(
        path.is_relative_to(folder) for folder in directories.sealed_folders)


def list_pass_end_folders(unit: str, run: Path) -> Path | None:
    """List the unit's idle numbered copies and the run's scratch folders for removal by hand; return the list.

    The list removes nothing: automatic removal waits for the bubblewrap proof. A copy that a live process
    or a waiting run holds stays off the list. When the process scan fails, no run scratch folder is listed.
    """
    plan = removal_guard.RemovalList(removal_guard.Tool.PASS_END)
    for folder in copies.unit_copy_folders(unit, None):
        try:
            numbers = build_folders.copy_numbers(folder)
        except FileNotFoundError:
            continue
        for number, present in sorted(numbers.items()):
            path = folder / str(number)
            if not present:
                continue
            try:
                # The claim proves that no lease owner, busy mark or borrower uses the copy. Nothing is removed.
                with build_copies.claim_unused_build_folder(path):
                    pass
            except (build_copies.BuildFolderInUse, build_copies.CopyGitFailure, OSError, ValueError):
                continue
            _ = plan.add_manual(removal_guard.Tool.PASS_END, path, folder, 0, "idle numbered copy at pass end")
    directories = checkout_safety.process_directories()
    if isinstance(directories, checkout_safety.ProcessDirectoriesRead):
        for path in scratch.run_scratch_folders(run, workers.protected_working_directories(run)):
            if not scratch_in_use(path.resolve(), directories):
                _ = plan.add_manual(removal_guard.Tool.PASS_END, path, run, 0, "scratch folder of a finished pass")
    if not plan.rows:
        return None
    plan.report()
    return cast(Path, plan.published)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="pass_end.py", description="Write the pass-end removal list.")
    _ = parser.add_argument("--session-dir", required=True)
    _ = parser.add_argument("--unit", default="", help="the unit; the caller's staff row when omitted")
    arguments = parser.parse_args(argv)
    try:
        unit = cast(str, arguments.unit) or copies.caller_owner_row().name
        if list_pass_end_folders(unit, Path(cast(str, arguments.session_dir))) is None:
            print("removal list: nothing to list")
    except (scratch.ScratchError, OSError) as error:
        print(f"pass_end: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
