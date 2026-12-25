"""Stop each List operation for one change of the List data, with a way back.

A change tool runs its change in a `list_stop` block. When the change is switched, the List stays stopped until a person
reads the report. Then `list_stop.py release` starts the List, or `list_stop.py recover` gives back the old data.
Run `list_stop.py recover` also after a tool died. It acts by the saved state.
"""
from __future__ import annotations

import argparse
import secrets
import sys
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from scripts.lib import conf
from scripts.list_copy import manifest
from scripts.list_stop import admission, backup
from scripts.list_stop.admission import StopRecord, StopState

NOTHING_CHANGED = (StopState.STOPPED, StopState.BACKED_UP)


class StopRefused(ValueError):
    """The saved state does not permit this step."""


@dataclass(frozen=True)
class StopSettings:
    drain_limit: float
    backup_folder: Path
    stores: tuple[manifest.Store, ...]


def read_settings() -> StopSettings:
    settings = conf.read(admission.CONFIG)
    return StopSettings(settings.number("drain_limit_seconds"), Path(settings.text("backup_folder")).expanduser(),
                        manifest.read_stores(settings))


@dataclass
class ListStop:
    """One stop. Each method saves the next state before its work starts, or after its result is safe.

    The state in memory changes only after a confirmed write, so a failed write recovers from the state before it.
    """
    settings: StopSettings
    record: StopRecord

    def _save(self, state: StopState) -> None:
        record = replace(self.record, state=state)
        admission.write(record)
        self.record = record

    def back_up(self, files: Sequence[Path] = ()) -> None:
        """Back up the stores of the config, and each file of a shared folder that the change can write."""
        backup.back_up(self.settings.stores, self.record.backup, files)
        self._save(StopState.BACKED_UP)

    def start_change(self) -> None:
        if self.record.state is not StopState.BACKED_UP:
            raise StopRefused("Make the backup before the change.")
        self._save(StopState.CHANGING)

    def start_check(self) -> None:
        self._save(StopState.CHECKING)

    def switch(self) -> None:
        """The change passed its check. The List stays stopped until the release or the recovery."""
        self._save(StopState.SWITCHED)

    def files_to_restore(self) -> tuple[Path, ...]:
        """Give the named files that a recovery writes. There are none if the recovery restores nothing."""
        if self.record.state in (*NOTHING_CHANGED, StopState.RELEASED):
            return ()
        return backup.named_files(self.record.backup)

    def recover(self) -> None:
        """Go back by the saved state. Before the change starts there is nothing to restore."""
        if self.record.state is StopState.RELEASED:
            return
        if self.record.state not in NOTHING_CHANGED:
            self._save(StopState.RESTORING)
            backup.restore(self.settings.stores, self.record.backup)
        self._save(StopState.RELEASED)

    def release(self) -> None:
        if self.record.state is not StopState.SWITCHED:
            raise StopRefused(f"The change is not complete. The state is: {self.record.state}. Use recover.")
        self._save(StopState.RELEASED)


@contextmanager
def list_stop(name: str) -> Generator[ListStop]:
    """Stop the List for one change. A block that ends before the switch gives back the old data."""
    settings = read_settings()
    with admission.drained(settings.drain_limit):
        last = admission.read()
        if last is not None:
            if last.state is not StopState.RELEASED:
                raise StopRefused(f"The stop {last.name} did not end. Its state is: {last.state}. Use recover first.")
            if last.backup.exists():
                print(f"The backup of the last stop stays: {last.backup} ({backup.size(last.backup) / 1_000_000:.1f} MB). "
                      + "Remove it by hand.", file=sys.stderr, flush=True)
        stop = ListStop(settings, StopRecord(name, StopState.STOPPED, settings.backup_folder / secrets.token_hex(8)))
        try:
            admission.write(stop.record)
            yield stop
        finally:
            if stop.record.state is not StopState.SWITCHED:
                stop.recover()


@contextmanager
def saved_stop() -> Generator[ListStop]:
    """Take over the stop of a tool that ended."""
    settings = read_settings()
    with admission.drained(settings.drain_limit):
        record = admission.read()
        if record is None:
            raise StopRefused("The List has no stop.")
        yield ListStop(settings, record)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("status", help="show the state of the last stop")
    _ = commands.add_parser("release", help="start the List after a switched change")
    _ = commands.add_parser("recover", help="go back by the saved state, then start the List")
    command = cast(str, parser.parse_args(arguments).command)
    try:
        if command == "status":
            record = admission.read()
            print("no stop" if record is None else f"{record.name}: {record.state}")
            return 0
        with saved_stop() as stop:
            if command == "release":
                stop.release()
            else:
                stop.recover()
            print(f"{stop.record.name}: {stop.record.state}")
        return 0
    except (OSError, ValueError) as error:
        print(f"list_stop: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
