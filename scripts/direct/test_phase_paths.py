"""Test the folder of a phase and the history file of its run."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.direct import findings, phase_paths, recorder_state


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


if __name__ == "__main__":
    _ = unittest.main()
