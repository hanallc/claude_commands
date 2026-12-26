"""Test the folder of a phase and the history file of its run."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.direct import findings, phase_paths, phase_reservation, recorder_state, remove_run_scratch, worker_state
from scripts.lib import session_folder, unit_runs
from scripts.message import unit_labels
from scripts.production import proposals_table, staff
from scripts.usage import agents_log


class PhasePathTest(unittest.TestCase):
    root: Path = Path()
    run_folder: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_folder = self.root / "folder"
        self.run_folder.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.root / "history")}))

    def write_state(self, text: str) -> None:
        _ = (self.run_folder / recorder_state.STATE_FILENAME).write_text(text, encoding="utf-8")

    def test_a_phase_folder_names_its_run(self) -> None:
        self.assertEqual(phase_paths.run_directory(phase_paths.phase_directory(self.run_folder, "48")), self.run_folder)

    def test_the_saved_run_id_names_the_history_file(self) -> None:
        runs = self.root / "history/runs"
        self.assertEqual(recorder_state.run_events_path(self.run_folder), runs / "folder.jsonl")
        self.write_state(json.dumps({"run_id": "first"}))
        self.assertEqual(recorder_state.run_events_path(self.run_folder), runs / "first.jsonl")
        self.write_state(json.dumps({"run_id": "second"}))
        self.assertEqual(recorder_state.run_events_path(self.run_folder), runs / "second.jsonl")

    def test_an_unreadable_state_gives_no_run_id(self) -> None:
        self.write_state("{")
        with self.assertRaises(ValueError):
            _ = recorder_state.run_id(self.run_folder)

    def test_phase_passes_come_from_the_saved_run(self) -> None:
        self.write_state(json.dumps({"run_id": "saved"}))
        path = recorder_state.run_events_path(self.run_folder)
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps({
            "event_type": "pass_started", "phase_instance_id": "one", "pass_instance_id": "pass", "pass_kind": "impl",
            "timestamp_epoch": 1}) + "\n", encoding="utf-8")
        read = cast(Callable[[Path, str], list[object]], vars(findings)["_phase_passes"])
        self.assertEqual(len(read(self.run_folder, "one")), 1)


class WorkFolderTest(unittest.TestCase):
    """A unit with no run level keeps its work folders beside its run folder."""

    unit: Path = Path()
    run_folder: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)}))
        self.unit = root / "demo"
        self.run_folder = self.unit / session_folder.UNIT
        self.run_folder.mkdir(parents=True)
        names = {"48": "L2899", "49": "L2899/reviewer", "50": "L2900"}
        _ = (self.run_folder / recorder_state.STATE_FILENAME).write_text(
            json.dumps({"run_id": "saved", recorder_state.WORK_NAMES_KEY: names}), encoding="utf-8")
        for name in ("L2899/reviewer", "tool"):
            (self.unit / name).mkdir(parents=True)

    def test_a_phase_uses_its_saved_work_folder(self) -> None:
        edit = phase_paths.EDIT_WORK_PREFIX + "1a2b"
        for phase, folder in (("48", "L2899"), ("49", "L2899/reviewer"), (edit, f"unit/edits/{edit}")):
            with self.subTest(phase=phase):
                directory = phase_paths.phase_directory(self.run_folder, phase)
                self.assertEqual(directory, self.unit / folder)
                self.assertEqual(phase_paths.run_directory(directory), self.run_folder)
                self.assertEqual(phase_paths.phase_name(directory), phase)
        for phase, folder in (("new", "task-new"), ("l3061-docs", "L3061"), ("l2899-docs", "L2899/docs")):
            self.assertEqual(phase_paths.phase_directory(self.run_folder, phase), self.unit / folder)
        with self.assertRaises(ValueError):
            _ = phase_paths.phase_directory(self.run_folder, "/")

    def test_the_run_folder_gives_itself(self) -> None:
        self.assertEqual(phase_paths.run_directory(self.run_folder), self.run_folder)

    def test_a_unit_named_phases_has_its_own_run_folder(self) -> None:
        unit = self.unit.with_name(phase_paths.PHASES_DIR)
        for name in ("L2899", "L2899/reviewer"):
            self.assertEqual(phase_paths.run_directory(unit / name), unit / session_folder.UNIT)
        for run in (self.unit, unit, unit / session_folder.RUN / "old"):
            self.assertEqual(phase_paths.run_directory(run / phase_paths.PHASES_DIR / "48"), run)

    def test_a_saved_path_from_before_a_move_names_the_present_file(self) -> None:
        for saved, present in (("/session/phases/run/saved/phases/48/reply.md", f"{self.unit}/L2899/reply.md"),
                               ("/tmp/claude/unit/saved/phases/49/prompts/a.txt", f"{self.unit}/L2899/reviewer/prompts/a.txt")):
            self.assertEqual(phase_paths.current_path(self.run_folder, saved), present)
        # Finished work stayed in the old folder. Another run and a present path do not change.
        for saved in ("/session/demo/run/saved/phases/6/reply.md", "/session/demo/run/other/phases/48/reply.md",
                      f"{self.unit}/L2899/reply.md", ""):
            self.assertEqual(phase_paths.current_path(self.run_folder, saved), saved)
        old = self.unit / session_folder.RUN / "saved"
        self.assertEqual(phase_paths.current_path(old, f"{old}/phases/48/reply.md"), f"{old}/phases/48/reply.md")

    def test_a_run_lists_only_its_work_folders(self) -> None:
        self.assertEqual(phase_paths.work_directories(self.run_folder), (self.unit / "L2899", self.unit / "L2899/reviewer"))
        status = self.unit / "L2899/impl_status_0"
        _ = status.write_text("running\n", encoding="utf-8")
        _ = (self.unit / "tool/impl_status_0").write_text("running\n", encoding="utf-8")
        self.assertEqual(phase_paths.phase_files(self.run_folder, "impl_status_*"), [status])
        self.assertEqual(worker_state.worker_status_path(self.run_folder, "0"), status)

    def test_the_reservation_reader_names_a_held_phase(self) -> None:
        folder = self.unit / "L2899/reviewer"
        _ = (folder / phase_reservation.STATE_FILE).write_text("{}", encoding="utf-8")
        with mock.patch.object(phase_reservation, "phase_worktree"):
            self.assertEqual([(phase.phase, phase.directory) for phase in phase_reservation.held_phases(self.run_folder)],
                             [("49", folder)])

    def test_the_review_lens_comes_from_the_work_folder(self) -> None:
        _ = (self.unit / "L2899/review_agent_craft.log").write_text("worker demo-review\n", encoding="utf-8")
        read = cast(Callable[[Path, str], str | None], vars(agents_log)["_review_lens"])
        self.assertEqual(read(self.run_folder, "demo-review"), "craft")

    def test_the_run_end_removes_the_prompts_of_a_work_folder(self) -> None:
        prompt = self.unit / "L2899/prompts" / f"{'a' * 64}.txt"
        prompt.parent.mkdir()
        _ = prompt.write_text("prompt", encoding="utf-8")
        remove_run_scratch.remove_assignment_prompts(self.run_folder)
        self.assertFalse(prompt.exists())

    def test_the_add_on_list_of_a_unit_folder_has_rows(self) -> None:
        _ = (self.run_folder / proposals_table.PENDING_NAME).write_text("- First add-on\n", encoding="utf-8")
        plan = self.unit / "plan.md"
        self.assertEqual(len(proposals_table.unit_add_on_rows("demo", plan)), 1)
        self.assertEqual(proposals_table.unit_add_on_rows("other", plan), [])

    def test_a_heartbeat_in_a_unit_folder_shows_a_live_run(self) -> None:
        _ = (self.run_folder / unit_runs.HEARTBEAT).write_text("", encoding="utf-8")
        with mock.patch.object(staff, "local_snapshot", return_value=mock.Mock(rows=())):
            runs = unit_labels.live_runs((), set(), [], unit_folders=unit_runs.unit_folders())
        self.assertEqual([run.path for run in runs], [self.run_folder.resolve()])

    def test_an_old_run_in_the_same_session_folder_keeps_its_phases(self) -> None:
        run = self.unit / session_folder.RUN / "old"
        directory = phase_paths.phase_directory(run, "48")
        directory.mkdir(parents=True)
        self.assertEqual(directory, run / "phases/48")
        self.assertEqual(phase_paths.run_directory(directory), run)
        self.assertEqual(phase_paths.phase_name(directory), "48")
        self.assertEqual(phase_paths.work_directories(run), (directory,))

    def test_the_command_prints_the_phase_folder(self) -> None:
        def call(phase: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, str(Path(phase_paths.__file__)), str(self.run_folder), phase],
                                  capture_output=True, text=True, check=False)

        self.assertEqual(call("49").stdout, f"{self.unit / 'L2899/reviewer'}\n")
        self.assertEqual(call("/").returncode, 2)


if __name__ == "__main__":
    _ = unittest.main()
