"""Check that the cutover proof finds each fault of a List stop."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_copy.manifest import Store
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopState
from scripts.production import cutover_proof


class CutoverProofTests(unittest.TestCase):
    def test_each_fault_in_the_stop_fails(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = folder / "state"
        path = root / "owner/list/L1.md"
        path.parent.mkdir(parents=True)
        _ = write_config_fixture(folder / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={folder / 'backups'}\n"
            f"store.list={root}\nonly.list=*/list/L*.md\n"))
        self.enterContext(patch.dict("os.environ", {
            "SHOWRUNNER_STATE_DIR": str(root), "CONF_DIR": str(folder / "config")}))
        admission.prepare()
        restore = backup.restore

        def stop_with_write(place: str, change: str = "new\n") -> Path:
            """Run one stop and its recovery. Another program writes at the place."""
            def write_at(current: str) -> None:
                if place == current:
                    _ = path.write_text("late\n")

            def restore_then_write(stores: tuple[Store, ...], saved: Path, /) -> None:
                restore(stores, saved)
                write_at("in the restore")

            _ = path.write_text("old\n")
            readings = folder / place
            readings.mkdir()
            cutover_proof.save_reading(readings / cutover_proof.BEFORE_STOP)
            with (patch.object(backup, "restore", restore_then_write), cutover_proof.readings_in_stop(readings),
                  list_stop.list_stop(place) as stop):
                stop.back_up()
                stop.start_change()
                _ = path.write_text(change)
                stop.switch()
                write_at("while the List was stopped, before the restore")
                stop.recover()
            write_at("outside the stop, after it")
            cutover_proof.save_reading(readings / cutover_proof.AFTER_STOP)
            return readings

        for place, same in (("while the List was stopped, before the restore", False), ("in the restore", False),
                            ("outside the stop, after it", True)):
            with self.subTest(place), redirect_stdout(io.StringIO()) as output:
                self.assertIs(cutover_proof.same_data(stop_with_write(place), StopState.RESTORING), same)
                self.assertIn(f"{place}: list owner/list/L1.md changed: content", output.getvalue())
                self.assertIn("new: 'late\\n'", output.getvalue())

        with self.subTest("a recovery with no restore"):
            # The change made no write yet, so the data alone does not show the fault.
            with patch.object(list_stop, "NOTHING_CHANGED", (StopState.SWITCHED,)):
                readings = stop_with_write("no restore", "old\n")
            with self.assertRaisesRegex(FileNotFoundError, StopState.RESTORING.name):
                _ = cutover_proof.same_data(readings, StopState.RESTORING)

        readings = stop_with_write("no write")
        self.assertTrue(cutover_proof.same_data(readings, StopState.RESTORING))
        for name in (StopState.STOPPED.name, cutover_proof.CHANGE_END, StopState.RELEASED.name):
            with self.subTest(missing=name):
                away = (readings / name).rename(readings / "away")
                with self.assertRaisesRegex(FileNotFoundError, name):
                    _ = cutover_proof.same_data(readings, StopState.RESTORING)
                _ = away.rename(readings / name)


if __name__ == "__main__":
    _ = unittest.main()
