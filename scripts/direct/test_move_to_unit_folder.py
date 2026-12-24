"""Test the move of an open run to the tree with no run level."""
from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import cast, final, override
from unittest import main, mock

from scripts.direct import move_to_unit_folder, phase_paths, phase_reservation, progress_history, recorder_state, work_record
from scripts.direct.assign_launcher_test_support import AssignLauncherFixture, read_object
from scripts.lib import atomic_file, session_folder, unit_runs
from scripts.production import staff

CLAIM = '{"kind":"active","reservation_id":"R1"}\n'


class Stopped(Exception):
    pass


@final
class MoveToUnitFolderTests(AssignLauncherFixture):
    root: Path = Path()
    old: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.environ[session_folder.ROOT_ENV])
        self.old = self.root / "fixture" / session_folder.RUN / "run-1"
        self.old.mkdir(parents=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "UNIT_RUN_ROOT": str(self.old.parent), "ROSTER_RUN_ROOT": str(self.old.parent), "UNIT_RUN_DIR": str(self.old),
            "STYLE_LEDGER_STATE_DIR": str(self.home / "style")})))
        _ = staff.set_run(self.owner().id, staff.OpenRun(self.old))
        self.session_dir = self.old
        self.record("start-run", "--working-dir", str(self.project), "--plan-doc", "plan.md")
        for phase, title in (("6", "Done"), ("7", "Assignment core"), ("l2899", "Cards"), ("l2899b", "More cards")):
            self.record("start-phase", "--phase-id", phase, "--phase-title", title)
            _ = (self.phase(phase) / "note.md").write_text(phase)
        self.record("finish-phase", "--phase-id", "6", "--status", "completed")
        _ = (self.phase("7") / phase_reservation.STATE_FILE).write_text(CLAIM)
        _ = (self.old / "next_items_pending.md").write_text("- Keep this add-on\n")
        (self.old / session_folder.TEMP).mkdir()
        (self.root / "fixture" / session_folder.UNIT / session_folder.TEMP).mkdir(parents=True)

    def phase(self, name: str) -> Path:
        folder = phase_paths.phase_directory(self.session_dir, name)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def owner(self) -> staff.StaffRow:
        row = staff.by_id(self.native.fixture.parent.id)
        assert row is not None
        return row

    def move(self, *options: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(output):
            code = move_to_unit_folder.main([str(self.owner().id), *options])
        return code, output.getvalue()

    def files(self) -> dict[str, bytes]:
        return {str(path.relative_to(self.root)): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def assert_moved(self) -> None:
        unit = self.root / "fixture" / session_folder.UNIT
        self.assertEqual(self.owner().run, staff.OpenRun(unit))
        self.assertEqual(recorder_state.run_id(unit), "run-1")
        self.assertEqual(recorder_state.read_open_phase_ids(unit), ["7", "l2899", "l2899b"])
        for phase, name in (("7", "task-7"), ("l2899", "L2899"), ("l2899b", "L2899/b")):
            with self.subTest(phase=phase):
                folder = phase_paths.phase_directory(unit, phase)
                self.assertEqual(folder, unit.parent / name)
                self.assertEqual((folder / "note.md").read_text(), phase)
                record = work_record.read(folder)
                assert isinstance(record, work_record.WorkRecord)
                self.assertEqual((record.id, record.end), (phase, ""))
        self.assertEqual((unit.parent / "task-7" / phase_reservation.STATE_FILE).read_text(), CLAIM)
        self.assertEqual((unit / "next_items_pending.md").read_text(), "- Keep this add-on\n")
        self.assertFalse((unit / move_to_unit_folder.JOURNAL).exists())
        # Finished work and temporary files stay, and the old folder is no longer a run.
        self.assertEqual((self.old / phase_paths.PHASES_DIR / "6" / "note.md").read_text(), "6")
        self.assertFalse((self.old / unit_runs.STATE_FILE).exists())
        self.assertTrue((self.old / session_folder.TEMP).is_dir())

    def test_the_move_keeps_the_open_work_and_the_recorder_continues(self) -> None:
        history = recorder_state.run_events_path(self.old)
        link = progress_history._dispatch_state_link(staff.StaffId("worker-1"))  # pyright: ignore[reportPrivateUsage]
        progress_history.link_dispatch_state(staff.StaffId("worker-1"), self.old)
        code, output = self.move()
        self.assertEqual(code, 0, output)
        self.assert_moved()
        unit = self.root / "fixture" / session_folder.UNIT
        self.assertEqual(link.readlink(), unit / unit_runs.STATE_FILE)
        self.assertEqual(recorder_state.run_events_path(unit), history)
        self.session_dir = unit
        self.record("finish-phase", "--phase-id", "l2899", "--status", "completed")
        record = work_record.read(unit.parent / "L2899")
        assert isinstance(record, work_record.WorkRecord)
        self.assertTrue(record.end)
        self.assertEqual(self.move(), (0, f"fixture already uses {unit}\n"))

    def test_a_dry_run_changes_nothing(self) -> None:
        before = self.files()
        code, output = self.move("--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn(f"{self.old}/phases/l2899b -> {self.root}/fixture/L2899/b\n", output)
        self.assertIn(f"{self.old}/next_items_pending.md -> {self.root}/fixture/unit/next_items_pending.md\n", output)
        self.assertIn("1 finished work folders stay", output)
        self.assertEqual({name: text for name, text in self.files().items() if not name.endswith(".lock")},
                         {name: text for name, text in before.items() if not name.endswith(".lock")})
        self.assertEqual(self.owner().run, staff.OpenRun(self.old))

    def test_a_stop_after_each_step_lets_the_next_call_complete_the_move(self) -> None:
        remaining = steps = 0

        def stopping[**P, T](step: Callable[P, T]) -> Callable[P, T]:
            def run(*args: P.args, **kwargs: P.kwargs) -> T:
                nonlocal remaining
                result = step(*args, **kwargs)
                remaining -= 1
                if remaining == 0:
                    raise Stopped
                return result
            return run

        with (mock.patch.object(move_to_unit_folder, "_rename", stopping(move_to_unit_folder._rename)),  # pyright: ignore[reportPrivateUsage]
              mock.patch.object(move_to_unit_folder, "write_text_atomic", stopping(atomic_file.write_text_atomic)),
              mock.patch.object(staff, "set_run", stopping(staff.set_run)),
              mock.patch.object(progress_history, "move_dispatch_links", stopping(progress_history.move_dispatch_links)),
              mock.patch.object(Path, "unlink", stopping(Path.unlink))):
            for steps in itertools.count(1):
                remaining = steps
                try:
                    code, output = self.move()
                except Stopped:
                    continue
                self.assertEqual(code, 0, output)
                break
        self.assertGreater(steps, 8)
        self.assert_moved()

    def test_a_second_work_folder_never_takes_the_name_of_a_file_in_the_first_one(self) -> None:
        (self.phase("l2899") / "b").mkdir()
        _ = (self.phase("l2899") / "b" / "evidence.json").write_text("{}\n")
        code, output = self.move()
        self.assertEqual(code, 0, output)
        first = self.root / "fixture" / "L2899"
        self.assertEqual((first / "b" / "evidence.json").read_text(), "{}\n")
        unit = first.parent / session_folder.UNIT
        self.assertEqual(phase_paths.phase_directory(unit, "l2899b"), first / "l2899b")
        self.assertEqual((first / "l2899b" / "note.md").read_text(), "l2899b")

    def test_a_stopped_move_with_a_used_name_continues_with_a_free_name(self) -> None:
        # The report unit stopped here: the first folder moved, and it has a folder with the name of the second work.
        def stop(source: Path, target: Path) -> None:
            _ = source.rename(target)
            if target.name == "L2899":
                raise Stopped

        with mock.patch.object(move_to_unit_folder, "_rename", stop), self.assertRaises(Stopped):
            _ = self.move()
        first = self.root / "fixture" / "L2899"
        for name in ("b", "b-2"):
            (first / name).mkdir()
            _ = (first / name / "evidence.json").write_text(name)
        code, output = self.move()
        self.assertEqual(code, 0, output)
        unit = first.parent / session_folder.UNIT
        self.assertEqual([(first / name / "evidence.json").read_text() for name in ("b", "b-2")], ["b", "b-2"])
        self.assertEqual(phase_paths.phase_directory(unit, "l2899b"), first / "b-3")
        self.assertEqual((first / "b-3" / "note.md").read_text(), "l2899b")
        self.assertEqual(self.owner().run, staff.OpenRun(unit))
        self.assertEqual(self.move(), (0, f"fixture already uses {unit}\n"))

    def test_work_in_progress_refuses_and_names_each_worker_and_ticket(self) -> None:
        state = read_object(self.old / unit_runs.STATE_FILE)
        phase = recorder_state.open_phases(state)[0]
        state["pass"] = {"impl": {"instance_id": "P1", "phase": {"id": phase["id"]}, "status": "active"}}
        _ = (self.old / unit_runs.STATE_FILE).write_text(json.dumps(state))
        before = self.files()
        code, output = self.move()
        self.assertEqual((code, output), (2, "move_to_unit_folder: phase 7: pass impl is open\n"))
        self.assertEqual(self.files().keys() - before.keys(), {"fixture/run/run-1/detached_runs/.start.lock"} - before.keys())

        ledger = self.home / "style" / "project" / "ledger.sqlite"
        ledger.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(ledger)) as connection, connection:
            _ = connection.execute("CREATE TABLE tickets (id TEXT, reservation_session_dir TEXT)")
            _ = connection.execute("INSERT INTO tickets VALUES ('style-8', ?)", (str(self.old),))
        code, output = self.move()
        self.assertEqual((code, output), (2, "move_to_unit_folder: style tickets wait for a step in this run: style-8\n"))

    def test_a_copy_that_uses_the_git_objects_of_a_moved_folder_refuses(self) -> None:
        copy = self.root / "other" / "copy"
        copy.parent.mkdir()
        for name in ("phases/7", "bulk"):
            source = self.old / name / "repository"
            source.parent.mkdir(exist_ok=True)
            for command in (("init", "-q", str(source)), ("-C", str(source), "commit", "--allow-empty", "-qm", "source"),
                            ("clone", "-q", "--shared", str(source), str(copy))):
                _ = subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *command], check=True)
            refusal = f"{self.old / name}: borrowed: {copy} still uses its git objects"
            for options in ((), ("--dry-run",)):
                with self.subTest(name=name, options=options):
                    self.assertEqual(self.move(*options), (2, f"move_to_unit_folder: {refusal}\n"))
                    self.assertEqual(self.owner().run, staff.OpenRun(self.old))
                    self.assertTrue(source.is_dir())
            shutil.rmtree(copy)
        code, output = self.move()
        self.assertEqual(code, 0, output)
        self.assert_moved()

    def test_an_existing_unit_file_refuses(self) -> None:
        other = self.root / "fixture" / session_folder.UNIT / unit_runs.STATE_FILE
        _ = other.write_text("{}\n")
        code, output = self.move()
        self.assertEqual(code, 2)
        self.assertIn(f"already has {unit_runs.STATE_FILE}", output)
        self.assertEqual(other.read_text(), "{}\n")


if __name__ == "__main__":
    _ = main()
