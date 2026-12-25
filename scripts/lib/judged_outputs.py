"""Remember the outputs whose last part judgment listed nothing, so the two-hour cleanup skips them (List 2901).

A record can only skip an output. It names no part and permits no removal.
An output is skipped only while its folder times are the ones of the judgment and no waiting part is old enough now.
A missing, damaged or older record means a full judgment. The daily cleanup starts with no records and writes them new,
so a change that the folder times do not show waits for the daily cleanup at most.

A second record names the unused output that the last cleanup assessed. It only sets the order of the next cleanup.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import cast

from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.cargo_output import sweep_state_dir

# Give this a new number when a rule of target_leftovers or target_units, or the form of folder_times, changes.
RULE_VERSION = 1
NANOSECONDS = 1_000_000_000


@dataclass(frozen=True)
class Record:
    """One judgment that listed nothing.

    folders is the digest of the folder times before the judgment. waiting is the newest change time, in nanoseconds,
    of the part that becomes old enough first, or None.
    """

    folders: str
    waiting: int | None


def record_path() -> Path:
    return sweep_state_dir() / "judged-outputs.json"


def turn_path() -> Path:
    return sweep_state_dir() / "last-unused-output"


def in_turn(outputs: Iterable[Path]) -> list[Path]:
    """Sort the outputs, and start after the saved one. Without a usable record, start at the first path."""
    ordered = sorted(outputs)
    try:
        last = Path(os.fsdecode(turn_path().read_bytes()))
    except OSError:
        return ordered
    return sorted(ordered, key=lambda path: path <= last)


def save_turn(last: Path) -> None:
    write_bytes_atomic(turn_path(), os.fsencode(last), mode=0o600)


@dataclass
class JudgedOutputs:
    """The records of one sweep. An empty one makes each judgment a full one."""

    records: dict[Path, Record] = field(default_factory=dict)
    skipped: int = 0
    # The outputs with no Cargo profile folder. They have no folder times, so they get no record.
    no_cargo: int = 0

    @staticmethod
    def read() -> JudgedOutputs:
        """Read the saved records. A file or an entry in another form gives no record."""
        try:
            saved = cast(object, json.loads(record_path().read_bytes()))
        except (OSError, ValueError, RecursionError):
            return JudgedOutputs()
        fields = cast(dict[str, object], saved) if isinstance(saved, dict) else {}
        outputs = fields.get("outputs")
        if fields.get("version") != RULE_VERSION or not isinstance(outputs, dict):
            return JudgedOutputs()
        found: dict[Path, Record] = {}
        for path, entry in cast(dict[str, object], outputs).items():
            match entry:
                case [str() as folders, None]:
                    found[Path(path)] = Record(folders, None)
                case [str() as folders, int() as waiting] if type(waiting) is int:
                    found[Path(path)] = Record(folders, waiting)
                case _:
                    continue
        return JudgedOutputs(found)

    def skips(self, output: Path, folders: str, cutoff: float) -> bool:
        """Tell whether the last judgment of an output still holds, and remove a record that does not."""
        record = self.records.get(output)
        if (record is not None and folders and record.folders == folders
                and (record.waiting is None or record.waiting >= int(cutoff * NANOSECONDS))):
            self.skipped += 1
            return True
        _ = self.records.pop(output, None)
        return False

    def save(self, output: Path, folders: str, waiting: int | None) -> None:
        """Keep one judgment that listed nothing. Folder times that no read gave make no record."""
        if folders:
            self.records[output] = Record(folders, waiting)

    def publish(self, outputs: Collection[Path] | None) -> None:
        """Write the records, only of the given outputs when the sweep judged each output."""
        kept = {str(path): [record.folders, record.waiting] for path, record in sorted(self.records.items())
                if outputs is None or path in outputs}
        write_bytes_atomic(record_path(), json.dumps({"version": RULE_VERSION, "outputs": kept}).encode(), mode=0o600)
