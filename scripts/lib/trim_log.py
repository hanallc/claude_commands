#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Trim a log file to its newest whole lines when it is larger than the limit in config/watcher_logs.conf.

Usage: trim_log.py LOG
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Sequence
import os
from pathlib import Path
import sys

from scripts.lib import conf
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.sizes import MIB


def trim(path: Path, limit: int) -> None:
    """Keep at most half of the limit, so that the log can grow again before the next trim."""
    kept = limit // 2
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return
    with stream:
        size = os.fstat(stream.fileno()).st_size
        if size <= limit:
            return
        # Start one byte early. A line end there shows that the kept part starts with a whole line.
        _ = stream.seek(size - kept - 1)
        _, _, newest = stream.read(kept + 1).partition(b"\n")
    write_bytes_atomic(path, newest)


def main(arguments: Sequence[str] | None = None) -> int:
    paths = sys.argv[1:] if arguments is None else arguments
    if len(paths) != 1:
        print("usage: trim_log.py LOG", file=sys.stderr)
        return 2
    try:
        trim(Path(paths[0]), conf.read("watcher_logs").whole("events_log_max_mib") * MIB)
    except (conf.Unusable, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
