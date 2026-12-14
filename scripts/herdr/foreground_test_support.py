"""Write argv and start times for fake Linux foreground processes."""

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast


def write_argv(root: Path, pid: int, argv: Sequence[str], *, parent: int = 1,
               only_missing: bool = False) -> None:
    process = root / str(pid)
    process.mkdir(parents=True, exist_ok=True)
    stat = process / "stat"
    if not stat.exists():
        _ = stat.write_text(f"{pid} (fixture) S {parent} " + "0 " * 17 + "1\n")
    cmdline = process / "cmdline"
    if not only_missing or not cmdline.exists():
        _ = cmdline.write_bytes(b"\0".join(map(os.fsencode, argv)) + b"\0")


def write_reply_argv(root: Path, reply: Mapping[str, object], *, only_missing: bool = False) -> None:
    """Use the scripted process facts to populate the fixture's process table."""
    info = reply.get("process_info", reply)
    if not isinstance(info, Mapping):
        return
    rows = cast(Mapping[str, object], info).get("foreground_processes")
    if not isinstance(rows, list):
        return
    for value in cast(list[object], rows):
        if not isinstance(value, Mapping):
            continue
        row = cast(Mapping[str, object], value)
        pid, argv = row.get("pid"), row.get("argv")
        if type(pid) is not int or pid <= 0 or not isinstance(argv, list):
            continue
        arguments = cast(list[object], argv)
        if all(isinstance(argument, str) for argument in arguments):
            write_argv(root, pid, cast(list[str], arguments), only_missing=only_missing)
