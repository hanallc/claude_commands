"""A clear proves one exact process and changes only its current native session."""
from __future__ import annotations

from functools import cached_property
from dataclasses import dataclass

from contextlib import redirect_stderr
from dataclasses import replace
import io
import json
import os
import runpy
from pathlib import Path
from typing import Callable, cast, override
from unittest import mock

from scripts.hooks import staff_session_identity
from scripts.lib import atomic_file, file_lock
from scripts.message import review_hold, sessions
from scripts.message.test_review_hold import write_legacy_hold
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_runtime_id
from scripts.statusline import adhoc_items
from scripts.herdr import herdr, pane_launch
from scripts.herdr.test_herdr import ClaudeForegroundSocket
from scripts.agents import pane_record


@dataclass
class ClearWorkerFixture:
    runner: staff.StaffRow
    unit: staff.StaffRow
    worker: staff.StaffRow
    sibling: staff.StaffRow
    new_id: str
    environment: dict[str, str]
    payload: dict[str, object]
    launch: dict[str, object]
    panes: Path
    parked: Path


class StaffSessionIdentityTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.fixture

    @cached_property
    def fixture(self) -> ClearWorkerFixture:
        runner, unit, worker = self.tree()
        sibling = staff.ensure_worker(staff.native_id(fixture_runtime_id("sibling")), "test", unit.id)
        new_id = fixture_runtime_id("after-clear")
        environment = {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p1",
                       "CLAUDE_CONFIG_DIR": os.environ["CLAUDE_CONFIG_DIR"]}
        payload: dict[str, object] = {
            "hook_event_name": "SessionStart", "source": "clear", "session_id": new_id,
            "cwd": str(self.root),
        }
        launch: dict[str, object] = dict(pane_launch.retained_launch(pane_record.launch(
            "w1:p1", worker.id, str(self.root), environment, ["claude"],
        ), staff.initial_snapshot()))
        worker = replace(worker, home=staff.SessionHome(Path(environment["CLAUDE_CONFIG_DIR"])))
        launch.update({"pid": os.getpid(), "proc_start": sessions.process_start(os.getpid())})
        panes = pane_record.record_path("agents")
        self.write_json(panes, {"w1:p1": launch})
        parked = self.root / "parked.toml"
        _ = parked.write_text('plan = "plan.md"\n')

        return ClearWorkerFixture(runner, unit, worker, sibling, new_id, environment, payload, launch, panes, parked)

    def handle(self) -> None:
        with (mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=self.fixture.new_id)):
            _ = staff_session_identity.handle(self.fixture.payload, self.fixture.environment)

    def record_start(self) -> None:
        hook = Path(staff_session_identity.__file__).with_name("session-start-pane-record.py")
        namespace = runpy.run_path(str(hook))
        record_start = cast(Callable[[], None], namespace["main"])
        pid = os.getpid()
        proof = ClaudeForegroundSocket(self.fixture.environment["HERDR_SESSION"],
                                      self.fixture.environment["HERDR_PANE_ID"], pid)
        with (mock.patch.dict(os.environ, self.fixture.environment),
              mock.patch.object(herdr, "session_socket_request", side_effect=proof.request),
              mock.patch("sys.stdin", io.StringIO(json.dumps(self.fixture.payload))),
              mock.patch.object(pane_record, "process_arguments", return_value=["claude"]),
              mock.patch.object(os, "getppid", return_value=pid),
              mock.patch.object(staff, "runtime_id", return_value=self.fixture.new_id)):
            record_start()

    def test_outer_staffed_clear_changes_only_staff_and_keeps_retained_launch_bytes(self) -> None:
        before = self.staff_file.read_bytes()
        launch = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        parked = self.fixture.parked.read_bytes()
        with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
            self.record_start()
        write.assert_not_called()
        self.assertEqual(self.staff_file.read_bytes(), before.replace(
            f'"current_session": "{self.fixture.worker.current_session}"'.encode(),
            f'"current_session": "{self.fixture.new_id}"'.encode(), 1))
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), launch)
        self.assertEqual(self.fixture.parked.read_bytes(), parked)
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(
            self.fixture.worker, current_session=staff.native_id(self.fixture.new_id)))

        with self.subTest(pane_key="another process"):
            case = StaffSessionIdentityTests()
            case.setUp()
            try:
                retained = case.fixture.launch.copy()
                retained["pane_id"] = "w1:old"
                foreign = retained.copy()
                foreign.update(pane_id="w1:p1", staff_id=case.fixture.sibling.id,
                               pid=os.getpid() + 1, proc_start="another process")
                case.write_json(case.fixture.panes, {"w1:old": retained, "w1:p1": foreign})
                before = case.staff_file.read_bytes()
                launch = case.fixture.panes.read_bytes(), case.fixture.panes.stat().st_mtime_ns
                parked = case.fixture.parked.read_bytes()
                with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
                    case.record_start()
                write.assert_not_called()
                self.assertEqual(case.staff_file.read_bytes(), before.replace(
                    f'"current_session": "{case.fixture.worker.current_session}"'.encode(),
                    f'"current_session": "{case.fixture.new_id}"'.encode(), 1))
                self.assertEqual((case.fixture.panes.read_bytes(), case.fixture.panes.stat().st_mtime_ns), launch)
                self.assertEqual(case.fixture.parked.read_bytes(), parked)
                self.assertEqual(staff.by_id(case.fixture.worker.id), replace(
                    case.fixture.worker, current_session=staff.native_id(case.fixture.new_id)))
                self.assertEqual(staff.by_id(case.fixture.sibling.id), case.fixture.sibling)
            finally:
                case.doCleanups()

        with self.subTest(ancestor="nearer stale generation"):
            case = StaffSessionIdentityTests()
            case.setUp()
            try:
                hook_pid = os.getpid()
                claude_pid = hook_pid + 1
                retained = {**case.fixture.launch, "pid": claude_pid}
                stale = {**case.fixture.launch, "pid": hook_pid, "proc_start": "a previous hook process"}
                case.write_json(case.fixture.panes, {"w1:claude": retained, "w1:hook": stale})
                before = case.staff_file.read_bytes(), case.fixture.panes.read_bytes()
                started = sessions.process_start

                def process_start(pid: int) -> str | None:
                    return started(hook_pid) if pid == claude_pid else started(pid)

                with (mock.patch.object(pane_record, "process_parent", return_value=claude_pid),
                      mock.patch.object(sessions, "process_start", side_effect=process_start),
                      mock.patch.object(pane_record, "write", wraps=pane_record.write) as write):
                    case.record_start()
                write.assert_not_called()
                self.assertEqual(case.staff_file.read_bytes(), before[0].replace(
                    f'"current_session": "{case.fixture.worker.current_session}"'.encode(),
                    f'"current_session": "{case.fixture.new_id}"'.encode(), 1))
                self.assertEqual(case.fixture.panes.read_bytes(), before[1])
                self.assertEqual(staff.by_id(case.fixture.sibling.id), case.fixture.sibling)
            finally:
                case.doCleanups()

    def test_outer_clear_without_staff_row_records_new_native_launch_for_restart(self) -> None:
        self.forget_rows(self.fixture.worker.id)
        before = self.staff_file.read_bytes()
        self.record_start()
        launch = pane_record.read("agents")["w1:p1"]
        self.assertEqual(cast(pane_launch.NativePaneLaunch, launch)["session_id"], self.fixture.new_id)
        self.assertEqual(launch.get("pid"), os.getpid())
        self.assertEqual(launch.get("proc_start"), sessions.process_start(os.getpid()))
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertIsNone(staff.by_current_session(self.fixture.new_id))
        self.assertEqual(pane_record.resume_launch(launch)["session_id"], self.fixture.new_id)

        with self.subTest(ancestor="stale generation without a staff row"):
            case = StaffSessionIdentityTests()
            case.setUp()
            try:
                case.forget_rows(case.fixture.worker.id)
                stale = {**case.fixture.launch, "proc_start": "a previous process with the same pid"}
                case.write_json(case.fixture.panes, {"w1:p1": stale})
                before = case.staff_file.read_bytes(), case.fixture.panes.read_bytes()
                with mock.patch.object(os, "getppid", return_value=os.getpid()):
                    self.assertIs(staff_session_identity.handle(case.fixture.payload, case.fixture.environment),
                                  staff_session_identity.ClearIdentityResult.UNSTAFFED)
                self.assertEqual((case.staff_file.read_bytes(), case.fixture.panes.read_bytes()), before)
            finally:
                case.doCleanups()

    def test_outer_owned_clear_io_failure_preserves_staff_and_old_launch(self) -> None:
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with (mock.patch.object(staff, "update_current_session", side_effect=OSError("owner unreachable")),
              mock.patch.object(pane_record, "write", wraps=pane_record.write) as write):
            with self.assertRaisesRegex(OSError, "owner unreachable"):
                self.record_start()
        write.assert_not_called()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_clear_row_removed_during_publication_records_new_launch_without_adopting_another_row(self) -> None:
        remaining: list[bytes] = []

        def removed(old: staff.StaffId, new: staff.StaffId, *, previous: staff.StaffRow | None) -> staff.StaffRow:
            self.assertEqual((old, new), (self.fixture.worker.current_session, self.fixture.new_id))
            self.assertEqual(previous, self.fixture.worker)
            self.forget_rows(self.fixture.worker.id)
            remaining.append(self.staff_file.read_bytes())
            raise staff.StaffNotFound(old)

        with mock.patch.object(staff, "update_current_session", side_effect=removed):
            self.record_start()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(self.staff_file.read_bytes(), remaining[0])
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertIsNone(staff.by_current_session(self.fixture.new_id))
        launch = pane_record.read("agents")["w1:p1"]
        self.assertEqual(cast(pane_launch.NativePaneLaunch, launch)["session_id"], self.fixture.new_id)
        self.assertEqual(launch.get("pid"), os.getpid())
        self.assertEqual(launch.get("proc_start"), sessions.process_start(os.getpid()))
        self.assertEqual(pane_record.resume_launch(launch)["session_id"], self.fixture.new_id)

    def test_not_found_with_an_existing_owner_preserves_retry_evidence_instead_of_recording_a_new_launch(self) -> None:
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with (mock.patch.object(staff, "update_current_session", side_effect=staff.StaffNotFound(self.fixture.worker.current_session)),
              mock.patch.object(pane_record, "write", wraps=pane_record.write) as write):
            with self.assertRaisesRegex(staff.StaffNotFound, "staff member not found: " + self.fixture.worker.current_session):
                self.record_start()
        write.assert_not_called()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
        self.record_start()
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(
            self.fixture.worker, current_session=staff.native_id(self.fixture.new_id)))
        self.assertEqual(self.fixture.panes.read_bytes(), before[1])

    def test_session_end_clear_outside_herdr_or_without_row_is_silent_success(self) -> None:
        ending: dict[str, object] = {"hook_event_name": "SessionEnd", "reason": "clear",
                                     "session_id": self.fixture.worker.current_session}
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        for staffed in (True, False):
            if not staffed:
                self.forget_rows(self.fixture.worker.id)
                before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
            environment = {**self.fixture.environment, "HERDR_ENV": "0"} if staffed else self.fixture.environment
            with (self.subTest(staffed=staffed), mock.patch.dict(os.environ, environment),
                  mock.patch("sys.stdin", io.StringIO(json.dumps(ending))),
                  mock.patch.object(staff, "runtime_id", side_effect=AssertionError("unassigned clear read process")),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(staff_session_identity.main(), 0)
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_clear_keeps_the_review_count_and_hold_under_the_staff_id(self) -> None:
        owner = self.fixture.worker.id
        previous = staff.native_id(fixture_runtime_id("before-review-clear"))
        _ = staff.update_current_session(owner, previous)
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": previous}),
              mock.patch("sys.argv", ["adhoc_items.py", "67"])):
            adhoc_items.main()
        key = review_hold.BatchRecipientKey(owner)
        report = review_hold.ReviewMessage("test", 10.0, "Report before clear.")
        with mock.patch.object(review_hold, "_run_timer", return_value=False):
            _ = review_hold.keep_producer_message(key, report, urgent=False)

        with mock.patch.object(review_hold, "import_legacy_review") as migrate:
            self.record_start()
        migrate.assert_not_called()

        current = staff.local_by_current_session(self.fixture.new_id)
        assert current is not None
        self.assertEqual(current.id, owner)
        self.assertEqual(adhoc_items.row(current.current_session), "67 adhoc items")
        with review_hold.pause_lock(current.id):
            batch = review_hold.reserve_producer_batch(
                review_hold.BatchRecipientKey(current.id), 15.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(batch.messages, (report,))

    def test_clear_moves_legacy_files_before_it_publishes_the_new_session(self) -> None:
        owner = self.fixture.worker.id
        previous = staff.native_id(fixture_runtime_id("before-legacy-review-clear"))
        _ = staff.update_current_session(owner, previous)
        count = adhoc_items.count_file(previous)
        count.parent.mkdir(parents=True)
        _ = count.write_text("67", encoding="utf-8")
        reports = write_legacy_hold(Path.home(), previous, 10.0)
        key = review_hold.BatchRecipientKey(owner)
        publish = atomic_file.write_text_atomic

        def check_migration(path: Path, text: str, *, new_file_mode: int | None = None,
                            before_replace: Callable[[], None] | None = None) -> None:
            if path == self.staff_file:
                self.assertFalse(count.exists())
                self.assertEqual(adhoc_items.count_file(owner).read_text(encoding="utf-8"), "67")
                self.assertTrue(key.state_path.exists())
            publish(path, text, new_file_mode=new_file_mode, before_replace=before_replace)

        with mock.patch.object(atomic_file, "write_text_atomic", side_effect=check_migration):
            self.record_start()

        with review_hold.pause_lock(owner):
            batch = review_hold.reserve_producer_batch(key, 15.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(tuple(item.text for item in batch.messages), reports)

    def test_first_reader_sweeps_legacy_files_after_a_clear_with_busy_locks(self) -> None:
        owner = self.fixture.worker.id
        previous = staff.native_id(fixture_runtime_id("before-deferred-review-clear"))
        _ = staff.update_current_session(owner, previous)
        count = adhoc_items.count_file(previous)
        count.parent.mkdir(parents=True)
        _ = count.write_text("67", encoding="utf-8")
        reports = write_legacy_hold(Path.home(), previous, 10.0)
        key = review_hold.BatchRecipientKey(owner)
        key.state_path.parent.mkdir(parents=True)
        sibling = self.fixture.sibling
        sibling_session = staff.native_id(fixture_runtime_id("another-review-session"))
        _ = staff.update_current_session(sibling.id, sibling_session)
        other_count = adhoc_items.count_file(sibling_session)
        _ = other_count.write_text("5", encoding="utf-8")
        prior_fixed_hold = write_legacy_hold(Path.home(), sibling.id, 10.0)

        with (file_lock.exclusive(count.parent / ".counts.lock"),
              file_lock.exclusive(key.state_path.with_suffix(".lock"))):
            self.record_start()
            current = staff.by_current_session(self.fixture.new_id)
            assert current is not None
            self.assertEqual(current.id, owner)
            self.assertTrue(count.exists())
            self.assertFalse(key.state_path.exists())

        self.assertEqual(adhoc_items.row(self.fixture.new_id), "67 adhoc items")
        self.assertFalse(count.exists())
        self.assertFalse(other_count.exists())
        self.assertEqual(adhoc_items.count_file(sibling.id).read_text(encoding="utf-8"), "5")
        self.assertTrue(review_hold.sweep_legacy_reviews(staff.local_snapshot))
        for identity, expected in ((owner, reports), (sibling.id, prior_fixed_hold)):
            with review_hold.pause_lock(identity):
                batch = review_hold.reserve_producer_batch(
                    review_hold.BatchRecipientKey(identity), 15.0, force=True, schedule=False)
            assert isinstance(batch, review_hold.ReservedMessageBatch)
            self.assertEqual(tuple(item.text for item in batch.messages), expected)

    def test_deferred_clear_does_not_restore_an_old_count_after_the_review_ends(self) -> None:
        owner = self.fixture.worker.id
        previous = staff.native_id(fixture_runtime_id("before-review-ends"))
        _ = staff.update_current_session(owner, previous)
        count = adhoc_items.count_file(previous)
        count.parent.mkdir(parents=True)
        _ = count.write_text("67", encoding="utf-8")
        os.utime(count, ns=(1, 1))
        with file_lock.exclusive(count.parent / ".counts.lock"):
            self.record_start()
            self.assertTrue(count.exists())
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": self.fixture.new_id}),
              mock.patch("sys.argv", ["adhoc_items.py", "0"])):
            adhoc_items.main()

        self.assertEqual(adhoc_items.row(self.fixture.new_id), "")
        self.assertFalse(count.exists())
        self.assertEqual(adhoc_items.count_file(owner).read_text(encoding="utf-8"), "0")

    def test_clearing_a_worker_keeps_its_unit_and_same_folder_siblings_and_other_stores(self) -> None:
        staff_before = self.staff_file.read_bytes()
        before = self.fixture.panes.read_bytes(), self.fixture.parked.read_bytes()
        self.handle()
        self.assertIsNone(staff.by_current_session(self.fixture.worker.current_session))
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(self.fixture.worker, current_session=staff.StaffId(self.fixture.new_id)))
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.runner.id), self.fixture.runner)
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.parked.read_bytes()), before)
        self.assertEqual(self.staff_file.read_bytes(), staff_before.replace(
            f'"current_session": "{self.fixture.worker.current_session}"'.encode(),
            f'"current_session": "{self.fixture.new_id}"'.encode(), 1))


    def test_repeated_clear_publication_is_a_noop_and_does_not_rewrite_the_launch(self) -> None:
        self.handle()
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns, self.fixture.panes.read_bytes()
        self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns, self.fixture.panes.read_bytes()), before)

    def test_ordinary_clear_recording_runs_only_after_the_staff_handoff(self) -> None:
        before = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
            self.record_start()
        expected = replace(self.fixture.worker, current_session=staff.StaffId(self.fixture.new_id))
        write.assert_not_called()
        self.assertEqual(staff.by_id(self.fixture.worker.id), expected)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), before)
        recorded = pane_record.read("agents")["w1:p1"]
        self.assertEqual(recorded.get("staff_id"), self.fixture.worker.id)
        self.assertEqual(recorded.get("pid"), os.getpid())
        self.assertEqual(recorded.get("proc_start"), sessions.process_start(os.getpid()))

    def test_refused_clear_handoff_keeps_the_old_launch_observation_and_staff_graph(self) -> None:
        self.fixture.payload["session_id"] = fixture_runtime_id("unproved-hook-id")
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
            with self.assertRaisesRegex(staff.StaffRefused, "registry identities differ"):
                self.record_start()
        write.assert_not_called()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
        self.assertEqual(staff.by_id(self.fixture.worker.id), self.fixture.worker)

    def test_a_second_clear_uses_the_current_row_instead_of_reusing_the_original_launch_id(self) -> None:
        before = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        self.handle()
        previous = self.fixture.new_id
        self.record_start()
        recorded = pane_record.read("agents")["w1:p1"]
        self.assertEqual(recorded.get("staff_id"), self.fixture.worker.id)
        self.assertEqual(recorded.get("pid"), os.getpid())
        self.fixture.new_id = fixture_runtime_id("second-clear")
        # The SessionEnd observation identifies the actual old id of this process.
        ending: dict[str, object] = {
            "hook_event_name": "SessionEnd", "reason": "clear", "session_id": previous,
        }
        with (mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=previous)):
            _ = staff_session_identity.handle(ending, self.fixture.environment)
        self.fixture.payload["session_id"] = self.fixture.new_id
        self.handle()
        self.assertIsNone(staff.by_current_session(previous))
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.runner.id), self.fixture.runner)
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(self.fixture.worker, current_session=staff.StaffId(self.fixture.new_id)))
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), before)

    def test_clear_refuses_a_different_process_start_without_touching_staff_or_panes(self) -> None:
        self.fixture.launch["proc_start"] = "a previous process with the same pid"
        self.write_json(self.fixture.panes, {"w1:p1": self.fixture.launch})
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with self.assertRaisesRegex(staff.StaffRefused, "process start"):
            self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_clear_refuses_an_unproved_registry_id_and_keeps_the_old_row(self) -> None:
        self.fixture.payload["session_id"] = fixture_runtime_id("unrelated-session")
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with self.assertRaisesRegex(staff.StaffRefused, "registry identities differ"):
            self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
        self.assertEqual(staff.by_id(self.fixture.worker.id), self.fixture.worker)

    def test_failed_clear_hook_reports_one_reason_and_keeps_the_old_graph(self) -> None:
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(self.fixture.payload))),
              mock.patch.dict(os.environ, self.fixture.environment),
              mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=self.fixture.new_id),
              mock.patch.object(staff, "update_current_session", side_effect=staff.StaffRefused("write denied")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(staff_session_identity.main(), 2)
        self.assertEqual(errors.getvalue().splitlines(), ["staff identity: write denied"])
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_compaction_between_clears_keeps_fixed_launch_owner_and_allows_the_next_handoff(self) -> None:
        self.record_start()
        previous = self.fixture.new_id
        after_first = self.staff_file.read_bytes()
        self.fixture.payload["source"] = "compact"
        self.record_start()
        self.assertEqual(self.staff_file.read_bytes(), after_first)
        launch = pane_record.read("agents")["w1:p1"]
        self.assertEqual(launch.get("staff_id"), self.fixture.worker.id)
        self.assertEqual(launch.get("pid"), os.getpid())
        self.assertEqual(launch.get("proc_start"), sessions.process_start(os.getpid()))
        retained = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        ending: dict[str, object] = {"hook_event_name": "SessionEnd", "reason": "clear", "session_id": previous}
        with (mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=previous)):
            self.assertEqual(staff_session_identity.handle(ending, self.fixture.environment),
                             staff_session_identity.ClearIdentityResult.STAFFED)
        self.fixture.new_id = fixture_runtime_id("clear-after-compaction")
        self.fixture.payload.update(source="clear", session_id=self.fixture.new_id)
        self.record_start()
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(
            self.fixture.worker, current_session=staff.native_id(self.fixture.new_id)))
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), retained)
        self.assertEqual(self.staff_file.read_bytes(), after_first.replace(
            f'"current_session": "{previous}"'.encode(),
            f'"current_session": "{self.fixture.new_id}"'.encode(), 1))

    def test_compaction_does_not_change_any_staff_or_launch_record(self) -> None:
        self.fixture.payload["source"] = "compact"
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
