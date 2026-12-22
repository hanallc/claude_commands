"""Check admission, the drain, the backup, the restore and the recovery from each state."""
from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date
from pathlib import Path, PurePosixPath
from typing import IO, cast, override
from unittest.mock import patch

from scripts.lib import atomic_file, conf, file_lock
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_copy import manifest
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import Admission, StopState
from scripts.production import list_settings
from scripts.production.list_settings import Family, Route

ROOT = Path(__file__).resolve().parents[2]
IN_FLIGHT = """
from scripts.list_stop import admission
with admission.operation():
    print("held", flush=True)
    _ = input()
"""
WAITS = """
from scripts.list_stop import admission
print("start", flush=True)
with admission.operation():
    print("admitted", flush=True)
"""
ADMITTED = """
from scripts.list_stop.admission import admitted
@admitted
def change() -> None:
    print("changed", flush=True)
print("start", flush=True)
change()
"""
KILLED = """
import os, signal, sys
from pathlib import Path
from scripts.list_stop import backup, list_stop
state, item = sys.argv[1], Path(sys.argv[2])
def end(): os.kill(os.getpid(), signal.SIGKILL)
with list_stop.list_stop("test") as stop:
    if state == "stopped": end()
    stop.back_up()
    if state == "backed up": end()
    stop.start_change()
    item.write_text("new")
    item.with_name("L2.md").write_text("added")
    if state == "changing": end()
    stop.start_check()
    if state == "checking": end()
    if state == "restoring":
        backup._restore_store = lambda *_: end()
        stop.recover()
    stop.switch()
end()
"""


class ListStopTest(unittest.TestCase):
    root: Path = Path()
    item: Path = Path()

    @override
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, configs = folder / "state", folder / "config"
        self.item = self.root / "owner/list/L1.md"
        self.item.parent.mkdir(parents=True)
        _ = self.item.write_text("old", encoding="utf-8")
        _ = write_config_fixture(configs / "list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={folder / 'backups'}\n"
            f"store.list={self.root}\nleave_out.list=*.lock list-stop.json\n"))
        values = {"SHOWRUNNER_STATE_DIR": str(self.root), "CONF_DIR": str(configs)}
        self.enterContext(patch.dict("os.environ", values))
        admission.prepare()

    def start(self, code: str, *arguments: str) -> subprocess.Popen[str]:
        process = subprocess.Popen([sys.executable, "-c", code, *arguments], cwd=ROOT, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(self.end, process)
        return process

    @staticmethod
    def end(process: subprocess.Popen[str]) -> None:
        process.kill()
        _ = process.communicate()

    @contextmanager
    def in_flight(self) -> Generator[subprocess.Popen[str]]:
        process = self.start(IN_FLIGHT)
        self.assertEqual(cast(IO[str], process.stdout).readline(), "held\n")
        yield process

    def test_an_operation_in_flight_that_does_not_end_stops_the_stop(self) -> None:
        with self.in_flight() as process:
            with self.assertRaisesRegex(admission.DrainExpired, str(process.pid)):
                with list_stop.list_stop("test"):
                    self.fail("the stop started")
        self.assertIsNone(admission.read())
        with admission.operation(wait=False) as answer:
            self.assertIs(answer, Admission.ADMITTED)

    def test_the_stop_waits_for_the_operation_in_flight(self) -> None:
        with self.in_flight() as process:
            stream = cast(IO[str], process.stdin)
            _ = stream.write("end\n")
            stream.flush()
            with list_stop.list_stop("test"):
                self.assertEqual(process.wait(timeout=10), 0)

    def test_the_work_of_the_stop_is_admitted_and_other_work_waits(self) -> None:
        with list_stop.list_stop("test") as stop:
            with admission.operation(wait=False) as own:
                self.assertIs(own, Admission.ADMITTED)
            shown = subprocess.run([sys.executable, "-c", WAITS], cwd=ROOT, capture_output=True, text=True, check=True)
            self.assertEqual(shown.stdout, "start\nadmitted\n")
            stop.back_up()
            stop.start_change()
            stop.start_check()
            stop.switch()
        with admission.operation(wait=False) as other:
            self.assertIs(other, Admission.STOPPED)
        waiting = self.start(WAITS)
        self.assertEqual(cast(IO[str], waiting.stdout).readline(), "start\n")
        self.assertEqual(list_stop.main(["release"]), 0)
        self.assertEqual(waiting.communicate(timeout=20)[0], "admitted\n")

    def test_an_admitted_command_waits_in_a_stop_and_runs_one_time_after_the_release(self) -> None:
        with list_stop.list_stop("test") as stop:
            stop.back_up()
            stop.start_change()
            stop.start_check()
            stop.switch()
        waiting = subprocess.Popen([sys.executable, "-c", ADMITTED], cwd=ROOT, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.end, waiting)
        self.assertEqual(cast(IO[str], waiting.stdout).readline(), "start\n")
        self.assertIn("The List is stopped.", cast(IO[str], waiting.stderr).readline())
        self.assertIsNone(waiting.poll())
        self.assertEqual(list_stop.main(["release"]), 0)
        self.assertEqual(waiting.communicate(timeout=20)[0], "changed\n")
        self.assertEqual(waiting.returncode, 0)

    def test_an_admitted_function_runs_without_admission_where_it_cannot_write_the_state(self) -> None:
        read_only = self.root.parent / "read-only"
        read_only.mkdir()
        read_only.chmod(0o555)
        self.addCleanup(read_only.chmod, 0o755)

        @admission.admitted
        def change(value: int) -> int:
            return value + 1

        with patch.dict("os.environ", {"SHOWRUNNER_STATE_DIR": str(read_only)}):
            self.assertEqual(change(1), 2)
        self.assertEqual(list(read_only.iterdir()), [])

    def test_list_writers_wait_before_the_first_record_read(self) -> None:
        from scripts.production import proposal_issue, staff, the_list
        from scripts.review_links import move_question_history

        class AdmissionWait(Exception):
            pass

        class WaitNotice(io.StringIO):
            @override
            def write(self, text: str, /) -> int:
                if "The List is stopped." in text:
                    raise AdmissionWait
                return super().write(text)

        home = self.root.parent / "home"
        home.mkdir()
        admission.write(admission.StopRecord("test", StopState.SWITCHED, self.root.parent / "backup"))
        keeper, unit = staff.StaffId("keeper"), staff.StaffId("unit")
        issue, today = home / "proposal.md", date.today()
        writers: dict[str, Callable[[], object]] = {
            "goal": lambda: the_list.goal_main(["card"]),
            "producer": lambda: the_list.move_open_producer(keeper, "L2", keeper, unit, source="test"),
            "rename": lambda: the_list.rename_unit_references(unit, "old", "new", unique=True),
            "history": move_question_history.main,
            "approval": lambda: proposal_issue.approve(issue, {}, "user", "owner", today),
            "review": lambda: proposal_issue.approve_from_review(issue, unit, today, ()),
            "unanswered": lambda: proposal_issue.approve_unanswered(issue, {}, "user", "owner", today),
        }
        argv = ["move_question_history", "--live", "--root", str(home), "--output", str(home.parent / "output")]
        with (patch.dict(os.environ, {"HOME": str(home), "STAFF_FILE": str(home / "staff.json")}),
              patch.object(sys, "argv", argv), redirect_stderr(WaitNotice())):
            for name, writer in writers.items():
                with self.subTest(writer=name), self.assertRaises(AdmissionWait):
                    _ = writer()

    def test_fire_scheduled_skips_the_drain_and_the_stop(self) -> None:
        command = [sys.executable, "-m", "scripts.production.the_list", "fire-scheduled", "--interval-seconds", "60"]
        environment = dict(os.environ, HOME=str(self.root.parent), STAFF_FILE=str(self.root.parent / "staff.json"))
        with file_lock.exclusive(self.root / admission.GATE_LOCK):
            drain = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=10)
        admission.write(admission.StopRecord("test", StopState.SWITCHED, self.root.parent / "backup"))
        stopped = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=10)
        for phase, result in (("drain", drain), ("stop", stopped)):
            with self.subTest(phase=phase):
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_recovery_from_each_state_after_the_tool_dies(self) -> None:
        for state in StopState:
            if state is StopState.RELEASED:
                continue
            with self.subTest(state=state):
                process = self.start(KILLED, state, str(self.item))
                self.assertEqual(process.wait(timeout=30), -signal.SIGKILL)
                record = admission.read()
                self.assertIsNotNone(record)
                self.assertEqual(record.state if record else None, state)
                with self.assertRaisesRegex(list_stop.StopRefused, "Use recover first"):
                    with list_stop.list_stop("next"):
                        self.fail("a second stop started")
                self.assertEqual(list_stop.main(["recover"]), 0)
                self.assertEqual(self.item.read_text(encoding="utf-8"), "old")
                self.assertFalse(self.item.with_name("L2.md").exists())
                self.assertFalse(admission.is_stopped())

    def test_a_new_stop_keeps_the_backup_of_the_last_stop_and_names_its_path_and_size(self) -> None:
        with list_stop.list_stop("first") as stop:
            stop.back_up()
        kept = stop.record.backup
        before = {path: path.lstat().st_mode for path in kept.rglob("*")}
        shown = io.StringIO()
        with redirect_stdout(shown), list_stop.list_stop("second") as stop:
            stop.back_up()
        self.assertEqual({path: path.lstat().st_mode for path in kept.rglob("*")}, before)
        self.assertEqual((kept / "list/owner/list/L1.md").read_text(encoding="utf-8"), "old")
        self.assertRegex(shown.getvalue(), rf"^The backup of the last stop stays: {kept} \(0\.0 MB\)\. Remove it by hand\.\n$")

    def test_a_change_that_fails_gives_back_the_old_data(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "the change failed"):
            with list_stop.list_stop("test") as stop:
                stop.back_up()
                stop.start_change()
                _ = self.item.write_text("new", encoding="utf-8")
                raise RuntimeError("the change failed")
        self.assertEqual(self.item.read_text(encoding="utf-8"), "old")
        self.assertFalse(admission.is_stopped())

    def check_recovery(self) -> None:
        self.assertEqual(self.item.read_text(encoding="utf-8"), "old")
        self.assertFalse(self.item.with_name("L2.md").exists())
        saved = admission.read()
        self.assertIs(saved.state if saved else None, StopState.RELEASED)
        self.assertFalse(admission.is_stopped())

    @contextmanager
    def fail_folder_sync(self, state: StopState) -> Generator[None]:
        sync = atomic_file.sync_folder

        def fail_sync(folder: Path) -> None:
            saved = admission.read()
            if folder == self.root and saved and saved.state is state:
                raise OSError(f"folder sync failed for {state}")
            sync(folder)

        with patch.object(atomic_file, "sync_folder", fail_sync):
            yield

    @contextmanager
    def failed_switch(self, error: type[OSError]) -> Generator[list_stop.ListStop]:
        with self.assertRaises(error):
            with list_stop.list_stop("test") as stop:
                stop.back_up()
                stop.start_change()
                _ = self.item.write_text("new", encoding="utf-8")
                _ = self.item.with_name("L2.md").write_text("added", encoding="utf-8")
                stop.start_check()
                yield stop
        self.check_recovery()

    def test_switch_recovers_when_replace_fails(self) -> None:
        with self.failed_switch(atomic_file.AtomicPublicationFailed) as stop:
            with patch.object(os, "replace", side_effect=OSError("replace failed")):
                stop.switch()

    def test_switch_recovers_when_folder_sync_fails_after_replace(self) -> None:
        with self.failed_switch(atomic_file.AtomicDurabilityUnconfirmed) as stop:
            with self.fail_folder_sync(StopState.SWITCHED):
                stop.switch()

    def test_first_write_recovers_when_folder_sync_fails_after_replace(self) -> None:
        with self.fail_folder_sync(StopState.STOPPED):
            with self.assertRaises(atomic_file.AtomicDurabilityUnconfirmed):
                with list_stop.list_stop("test"):
                    self.fail("The change started after the first write failed.")
        self.check_recovery()

    def test_a_release_before_the_switch_is_refused(self) -> None:
        process = self.start(KILLED, "changing", str(self.item))
        _ = process.wait(timeout=30)
        self.assertEqual(list_stop.main(["release"]), 1)
        self.assertTrue(admission.is_stopped())

    def test_a_restore_gives_back_files_links_folders_and_modes(self) -> None:
        folder = self.item.parent
        (folder / "link").symlink_to("L1.md")
        (folder / "private").mkdir(mode=0o700)
        self.item.chmod(0o640)
        stores = list_stop.read_settings().stores
        before = backup.scan(stores[0])
        saved = self.root.parent / "saved"
        self.addCleanup(backup.remove, saved)
        backup.back_up(stores, saved)
        self.assertFalse(os.access(saved / "list/owner/list/L1.md", os.W_OK))
        self.item.unlink()
        self.item.mkdir()
        _ = (self.item / "note").write_text("one", encoding="utf-8")
        (folder / "link").unlink()
        (folder / "private").rmdir()
        _ = (folder / "private").write_text("two", encoding="utf-8")
        backup.restore(stores, saved)
        self.assertEqual(backup.scan(stores[0]), before)

    def test_a_store_with_patterns_restores_only_the_paths_that_match(self) -> None:
        note = self.item.with_name("note")
        _ = note.write_text("one", encoding="utf-8")
        store = manifest.Store("list", self.root, ("*.lock",), ("*/list/L*.md",))
        saved = self.root.parent / "saved"
        self.addCleanup(backup.remove, saved)
        backup.back_up((store,), saved)
        self.assertFalse((saved / "list/owner/list/note").exists())
        old = self.item.read_text(encoding="utf-8")
        self.item.unlink()
        added = self.item.with_name("L99.md")
        _ = added.write_text("new", encoding="utf-8")
        _ = note.write_text("two", encoding="utf-8")
        backup.restore((store,), saved)
        self.assertEqual(self.item.read_text(encoding="utf-8"), old)
        self.assertFalse(added.exists())
        self.assertEqual(note.read_text(encoding="utf-8"), "two")

    def test_the_list_store_holds_the_settings_of_each_keeper_and_leaves_out_the_handoff_caches(self) -> None:
        settings = conf.read(Path(__file__).resolve().parents[2] / "config/list_stop.conf")
        store = next(store for store in manifest.read_stores(settings) if store.name == "list")
        for path in ("keeper/list/.routes.json", "keeper/list/.model.json", "keeper/list/.sources/owner.json"):
            with self.subTest(path=path):
                self.assertTrue(store.holds(PurePosixPath(path)))
        for path in (".routes.json", ".model.json", ".list-handoffs.json", ".list-handoffs.stamps"):
            with self.subTest(path=path):
                self.assertFalse(store.holds(PurePosixPath(path)))

        stores = (replace(store, path=self.root),)
        folder = self.item.parent
        saved = self.root.parent / "saved"
        self.addCleanup(backup.remove, saved)
        list_settings.write_routes(folder, {Family.QUESTIONS: Route.MOVED})
        backup.back_up(stores, saved)
        list_settings.write_routes(folder, {Family.QUESTIONS: Route.SOURCE, Family.CHANGES: Route.MOVED})
        self.assertIs(list_settings.read_routes(folder)[Family.QUESTIONS], Route.SOURCE)
        backup.restore(stores, saved)
        restored = list_settings.read_routes(folder)
        self.assertIs(restored[Family.QUESTIONS], Route.MOVED)
        self.assertIs(restored[Family.CHANGES], Route.SOURCE)

    def test_a_restore_of_a_shared_folder_changes_only_the_named_files(self) -> None:
        shared = self.root.parent / "shared"
        shared.mkdir()
        named, added, other = shared / "named", shared / "added", shared / "other"
        for path in (named, other):
            _ = path.write_text("one", encoding="utf-8")
        saved = self.root.parent / "saved"
        self.addCleanup(backup.remove, saved)
        stores = list_stop.read_settings().stores
        backup.back_up(stores, saved, (named, added))
        for path in (named, added, other):
            _ = path.write_text("two", encoding="utf-8")
        backup.restore(stores, saved)
        self.assertEqual(named.read_text(encoding="utf-8"), "one")
        self.assertFalse(added.exists())
        self.assertEqual(other.read_text(encoding="utf-8"), "two")

    def test_recovery_names_only_temporary_files_for_selected_targets(self) -> None:
        store = manifest.Store("list", self.root, ("*.lock",), ("*/list/L*.md", ".list-exchanges"))
        named = self.root.parent / "plan.json"
        saved = self.root.parent / "saved"
        self.addCleanup(backup.remove, saved)
        receipts = self.root / ".list-exchanges"
        receipts.mkdir()
        backup.back_up((store,), saved, (named,))
        receipt = receipts / ".one.saved.123.example.tmp"
        targets = (self.item, named, self.root / admission.STATE_FILE)
        paths = [target.with_name(f".{target.name}.123.example.tmp") for target in targets]
        for path in (*paths, receipt, self.item.with_name(".note.123.example.tmp"), named.with_name(".other.123.example.tmp")):
            _ = path.write_text("pending")
        output = io.StringIO()
        with redirect_stdout(output):
            backup.restore((store,), saved)
        self.assertFalse(receipt.exists())
        self.assertCountEqual(output.getvalue().splitlines(), [f"Temporary file: {path}" for path in paths])
        for path in paths:
            self.assertEqual(path.read_text(), "pending")

    def test_a_changed_backup_is_not_restored(self) -> None:
        stores, saved = list_stop.read_settings().stores, self.root.parent / "saved"
        self.addCleanup(backup.remove, saved)
        backup.back_up(stores, saved)
        copy = saved / "list/owner/list/L1.md"
        copy.chmod(0o600)
        _ = copy.write_text("bad", encoding="utf-8")
        _ = self.item.write_text("new", encoding="utf-8")
        with self.assertRaisesRegex(backup.BackupFault, "store list is different at 1 paths"):
            backup.restore(stores, saved)
        self.assertEqual(self.item.read_text(encoding="utf-8"), "new")


if __name__ == "__main__":
    _ = unittest.main()
