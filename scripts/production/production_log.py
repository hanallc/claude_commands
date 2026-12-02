"""Publish events and the final STATE block under one lock."""
from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from io import StringIO
from pathlib import Path

from scripts.lib.atomic_file import create_text_atomic, write_locked_atomic


_LOG_EVENT = re.compile(r"^- \d\d:\d\d \S+: ")
_STATE_FIELDS = ("Merges accepted but held", "Open for the user", "Next")
_LEGACY_UNIT = re.compile(r"[^:]+: .*; last merged .*; waits on .*")


def format_state(heading: str, fields: Iterable[str]) -> str:
    lines = [f"{name}: {' '.join(value.splitlines()) or 'none'}"
             for name, value in zip(_STATE_FIELDS, fields, strict=True)]
    return "\n".join([heading, *lines, ""])


def split_log(text: str) -> tuple[str, str]:
    """Keep every line outside generated STATE fields and unit rows."""
    history: list[str] = []
    heading = ""
    in_state = False
    fields: dict[str, str] = {}
    for raw in StringIO(text, newline=""):
        line = raw.rstrip("\r\n")
        if line == "### STATE" or line.startswith("### STATE "):
            heading, in_state = line, True
            fields.clear()
            continue
        if in_state and not line.startswith("- "):
            name, _, value = line.partition(": ")
            if name in _STATE_FIELDS:
                fields[name] = value
                continue
            if _LEGACY_UNIT.fullmatch(line):
                continue
        in_state = False
        history.append(raw)
    block = format_state(heading, (fields.get(name, "") for name in _STATE_FIELDS)) if heading else ""
    return "".join(history), block


def join_log(history: str, tail: str) -> str:
    separator = "\n" if history and tail and not history.endswith(("\n", "\r")) else ""
    return history + separator + tail


@contextmanager
def log_lock(path: Path) -> Generator[None]:
    """Lock the directory because replacing the log changes its inode.

    Make no folder: a missing folder means the production moved, and a write must not make the old folder again.
    """
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _backup_path(log: Path) -> Path:
    return log.with_name(log.name + ".before-764")


def append_lines(log: Path, lines: Iterable[str], *,
                 refresh_state: Callable[[int], str] | None = None) -> tuple[int, bool]:
    """Append lines before STATE. Give the event count to the state builder."""
    added = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    with log_lock(log):
        original = log.read_text(encoding="utf-8", newline="") if log.exists() else ""
        history, block = split_log(original)
        count = sum(bool(_LOG_EVENT.match(line)) for line in StringIO(join_log(history, added), newline=""))
        replacement = refresh_state(count) if refresh_state is not None else ""
        if block and original != join_log(history, block):
            _ = create_text_atomic(_backup_path(log), original)
        write_locked_atomic(log, join_log(history, added + (replacement or block)))
    return count, bool(replacement)


def compact(log: Path) -> Path:
    """Save the first backup and keep only the latest STATE block."""
    backup = _backup_path(log)
    with log_lock(log):
        original = log.read_text(encoding="utf-8", newline="")
        compacted = join_log(*split_log(original))
        if not create_text_atomic(backup, original) and compacted != original:
            if backup.read_text(encoding="utf-8", newline="") != original:
                raise ValueError(f"{backup} already contains a different log.")
        if compacted != original:
            write_locked_atomic(log, compacted)
    return backup
