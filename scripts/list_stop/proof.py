"""The proof of the List stop on the real data of a sealed copy. It runs only in the box:

`list_copy.py run --new-base -- ~/.claude/scripts/lib/py ~/.claude/scripts/list_stop/proof.py`

It measures the drain, the backup and the restore, and ends the tool with SIGKILL in each state.
Exit 0 only when each check passes.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from scripts.lib import showrunner_state
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.list_copy.box import HOME, SEALED
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopState

CODE = Path(__file__).resolve().parents[2]
ISSUES = HOME / "rust/hanadocs/issues"
CHANGED_RECORDS = 500
IN_FLIGHT = """
from scripts.list_stop import admission
with admission.operation():
    print("held", flush=True)
    _ = input()
"""
DEATHS = (StopState.STOPPED, StopState.BACKED_UP, StopState.CHANGING, StopState.CHECKING, StopState.SWITCHED,
          StopState.RESTORING)


def end() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def records() -> list[Path]:
    return sorted(showrunner_state.state_root().glob("*/list/L*.md"))


def named_files() -> tuple[Path, Path]:
    """Give an issue that the change edits and one that it makes."""
    added = ISSUES / "list-stop-proof.md"
    return next(path for path in sorted(ISSUES.rglob("*.md")) if path != added), added


def change() -> None:
    """Edit many records, remove one and make one, and write the two named files."""
    found = records()
    for path in found[:CHANGED_RECORDS]:
        _ = path.write_text("changed", encoding="utf-8")
    found[CHANGED_RECORDS].unlink()
    _ = found[0].with_name("L999999.md").write_text("added", encoding="utf-8")
    for path in named_files():
        _ = path.write_text("changed", encoding="utf-8")


def die(state: StopState) -> None:
    """Run a change and end this process in one state."""
    with list_stop.list_stop("the proof") as stop:
        if state is StopState.STOPPED:
            end()
        stop.back_up(named_files())
        if state is StopState.BACKED_UP:
            end()
        stop.start_change()
        change()
        if state is StopState.CHANGING:
            end()
        stop.start_check()
        if state is StopState.CHECKING:
            end()
        if state is StopState.RESTORING:
            replace_file = write_bytes_atomic
            left = CHANGED_RECORDS // 2

            def stop_halfway(path: Path, data: bytes, *, mode: int | None = None) -> None:
                nonlocal left
                left -= 1
                if not left:
                    end()
                replace_file(path, data, mode=mode)

            with patch.object(backup, "write_bytes_atomic", stop_halfway):
                stop.recover()
        stop.switch()
    end()


def content() -> dict[str, backup.Entries]:
    """Read each store of the backup and the two named files."""
    named = {str(path): {"": backup.entry(path)} for path in named_files() if path.exists()}
    return {**{store.name: backup.scan(store) for store in list_stop.read_settings().stores}, **named}


class Proof:
    def __init__(self) -> None:
        self.passed: bool = True

    def check(self, name: str, passed: bool, seconds: float) -> None:
        self.passed = self.passed and passed
        print(f"{'PASS' if passed else 'FAIL'} {name}: {seconds:.1f} s", flush=True)

    def timed(self, name: str, action: Callable[[], bool]) -> None:
        started = time.monotonic()
        passed = action()
        self.check(name, passed, time.monotonic() - started)


def in_flight() -> subprocess.Popen[str]:
    process = subprocess.Popen([sys.executable, "-c", IN_FLIGHT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True, cwd=CODE)
    if process.stdout is None or process.stdout.readline() != "held\n":
        raise RuntimeError("the operation in flight did not start")
    return process


def drain_expires() -> bool:
    process = in_flight()
    try:
        with admission.drained(1):
            return False
    except admission.DrainExpired as error:
        return str(process.pid) in str(error) and not admission.is_stopped()
    finally:
        _ = process.communicate("\n")


def death(state: StopState, before: dict[str, backup.Entries], proof: Proof) -> None:
    process = subprocess.run([sys.executable, "-m", "scripts.list_stop.proof", "die", state], cwd=CODE, check=False)
    record = admission.read()
    saved = process.returncode == -signal.SIGKILL and record is not None and record.state is state
    proof.check(f"the tool dies in the state {state}, and the List stays stopped", saved and admission.is_stopped(), 0)
    proof.timed(f"recovery from the state {state}", lambda: list_stop.main(["recover"]) == 0)
    proof.timed(f"the data after the recovery from {state} is the old data",
                lambda: content() == before and not admission.is_stopped())


def release(proof: Proof) -> None:
    """A full change that is released. The new data stays."""
    with list_stop.list_stop("the proof") as stop:
        proof.timed("backup", lambda: stop.back_up(named_files()) is None)
        stop.start_change()
        change()
        stop.start_check()
        stop.switch()
    proof.check("the List stays stopped after the switch", admission.is_stopped(), 0)
    proof.timed("release", lambda: list_stop.main(["release"]) == 0 and not admission.is_stopped())
    proof.check("the new data stays after the release", records()[0].read_text(encoding="utf-8") == "changed", 0)


def main() -> int:
    if not SEALED.is_dir():
        print("proof: run this file on a sealed copy (list_copy.py run)", file=sys.stderr)
        return 2
    if sys.argv[1:2] == ["die"]:
        die(StopState(sys.argv[2]))
    admission.prepare()
    proof = Proof()
    before = content()
    print(f"{sum(len(entries) for entries in before.values())} paths in the backup, {len(records())} List records")
    proof.timed("the drain ends at its limit, and nothing is different", lambda: drain_expires() and content() == before)
    for state in DEATHS:
        death(state, before, proof)
    release(proof)
    return 0 if proof.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
