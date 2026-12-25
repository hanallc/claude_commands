"""The --replace run ids of a direct copies.py command wait in a file until the queue takes them (List 590).

copies.py writes the file before the command starts. Each request of the same run carries the ids while the file
exists. The service ignores the ids of a run that has its place. The first grant of the run removes the file, so a
later step sends no ids. A refusal keeps the file, so a later step of the refused run gets the same refusal. A file
that stays after a passed command shows that the ids had no effect.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path

from scripts.build_queue import admission_wire as wire
from scripts.lib.atomic_file import write_text_atomic

PENDING_REPLACEMENT_ENV = "BUILDLOG_PENDING_REPLACEMENT"


@dataclass(frozen=True)
class PendingReplacement:
    """The run that starts, and the waiting runs whose place it takes."""
    run: wire.RunIdentity
    replaces: tuple[wire.RunIdentity, ...]


def save(file: Path, pending: PendingReplacement) -> dict[str, str]:
    """Write the file, and give the environment of the command: the file and the run that the ids belong to."""
    write_text_atomic(file, wire.encode_record(pending), new_file_mode=0o600)
    return {PENDING_REPLACEMENT_ENV: str(file), "BUILDLOG_RUN": f"{pending.run.pid}:{pending.run.start_time}"}


def is_pending(environment: Mapping[str, str]) -> bool:
    """True when no step of this command got a grant with the ids."""
    file = environment.get(PENDING_REPLACEMENT_ENV)
    return bool(file) and Path(file).exists()


def runs_to_replace(run: wire.RunIdentity | wire.NoRun) -> tuple[wire.RunIdentity, ...]:
    """The runs that the next request of this run replaces. Another run in the same process tree replaces none."""
    file = os.environ.get(PENDING_REPLACEMENT_ENV)
    if not file:
        return ()
    try:
        pending = wire.parse_record(Path(file).read_text(), PendingReplacement)
    except FileNotFoundError:
        return ()
    return pending.replaces if pending.run == run else ()


def end_pending(run: wire.RunIdentity | wire.NoRun) -> None:
    """The run got a grant, so no later request carries the ids."""
    if runs_to_replace(run):
        Path(os.environ[PENDING_REPLACEMENT_ENV]).unlink(missing_ok=True)
