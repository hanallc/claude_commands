"""Test the run folder of a unit across its starts and ends."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import final, override
from unittest import main, mock

from scripts.direct import phase_paths, prepare_run, progress_history, recorder_state, work_record
from scripts.direct.assign_launcher_test_support import ROOT, AssignLauncherFixture
from scripts.lib import session_folder, unit_runs
from scripts.production import staff


@final
class PrepareRunTests(AssignLauncherFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        Path(os.environ[session_folder.ROOT_ENV]).mkdir(exist_ok=True)

    def script(self, name: str) -> str:
        result = self.run_command(["bash", str(ROOT / "scripts/direct" / name)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def prepare(self) -> Path:
        return Path(self.script("prepare_session.sh").split("Session ready at ")[-1].strip())

    def new_unit_folder(self) -> Path:
        _ = self.script("end_session.sh")
        self.session_dir = self.prepare()
        return self.session_dir

    def work_folder(self, *arguments: str) -> Path:
        result = self.run_command(["bash", "-c", 'exec "$0" "$@"', str(ROOT / "scripts/lib/py"),
                                   str(ROOT / "scripts/direct/progress_history.py"), "work-folder",
                                   "--session-dir", str(self.session_dir), *arguments])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return Path(result.stdout.strip())

    def start_run(self) -> str:
        self.record("start-run", "--working-dir", str(self.project))
        return recorder_state.run_id(self.session_dir)

    def test_an_open_run_continues(self) -> None:
        self.assertEqual(self.prepare(), self.session_dir)

    def test_each_start_has_its_own_history_file_and_keeps_the_work_names(self) -> None:
        run = self.new_unit_folder()
        self.assertTrue(session_folder.is_unit_folder(run))
        first = self.start_run()
        folder = self.work_folder("--phase-id", "48", "--item", "L2899")
        self.assertEqual(folder, run.parent / "L2899")
        self.assertTrue(folder.is_dir())
        add_ons = run / "next_items_pending.md"
        _ = add_ons.write_text("- Keep this add-on\n")
        self.record("start-phase", "--phase-id", "48", "--phase-title", "Cards", "--item", "L2899")
        self.assertIsInstance(work_record.read(folder), work_record.WorkRecord)
        self.record("finish-phase", "--phase-id", "48", "--status", "completed")

        self.assertEqual(self.new_unit_folder(), run)
        self.assertFalse((run / unit_runs.STATE_FILE).exists())
        self.assertTrue((run / recorder_state.ENDED_RUNS_DIR / f"{first}.json").is_file())
        self.assertEqual(phase_paths.phase_directory(run, "48"), folder)
        first_history = recorder_state.run_events_path(run)
        before = first_history.read_bytes()
        second = self.start_run()
        self.assertNotEqual(second, first)
        self.assertEqual(first_history.read_bytes(), before)
        self.assertTrue(recorder_state.run_events_path(run).is_file())
        self.assertNotEqual(recorder_state.run_events_path(run), first_history)
        self.assertEqual(phase_paths.phase_directory(run, "48"), folder)
        self.assertEqual(self.work_folder("--phase-id", "49", "--item", "L2899"), folder / "49")
        self.assertEqual(add_ons.read_text(), "- Keep this add-on\n")
        # A stop before start-run: the same folder is ready again.
        self.assertEqual(self.prepare(), run)

    def test_a_folder_with_the_open_run_of_another_member_is_refused(self) -> None:
        run = self.new_unit_folder()
        parent = self.owner().parent
        assert isinstance(parent, staff.ReportsTo)
        other = staff.by_id(parent.id)
        assert other is not None
        _ = staff.clear_run(self.owner().id, run)
        _ = staff.set_run(other.id, staff.OpenRun(run))
        result = self.run_command(["bash", str(ROOT / "scripts/direct/prepare_session.sh")])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(f"{other.name} has an open run in this folder", result.stderr)

    def test_the_state_of_a_former_member_goes_aside(self) -> None:
        run = self.new_unit_folder()
        _ = staff.clear_run(self.owner().id, run)
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({"run_id": "former", unit_runs.OWNER_FIELD: "former-member"}))
        self.assertEqual(self.prepare(), run)
        self.assertTrue((run / recorder_state.ENDED_RUNS_DIR / "former.json").is_file())

    def test_a_pending_run_end_refuses_a_new_start(self) -> None:
        run = self.new_unit_folder()
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({
            "status": "stopped", "finished_at": 1.0, unit_runs.OWNER_FIELD: self.owner().id}))
        with (mock.patch.object(progress_history, "end_run",
                                return_value=unit_runs.RunExecutionBlocker("a command runs")),
              self.assertRaisesRegex(prepare_run.PrepareRefused, "a command runs")):
            _ = prepare_run.prepare(self.owner().current_session)

    def owner(self) -> staff.StaffRow:
        row = staff.by_id(self.native.fixture.parent.id)
        assert row is not None
        return row


if __name__ == "__main__":
    _ = main()
