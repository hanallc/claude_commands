"""A user's bump pushes now and reports the gate run on that pushed tip."""

from __future__ import annotations

import json
import os
import re
import signal
import unittest
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast, final
from unittest import mock

from scripts.direct.wait_for_test_state import wait_until
from scripts.production import merge_checkpoint
from scripts.lib import build_folders
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.message import sessions
from scripts.production import staff
from scripts.production.checkpoint_run_test_support import fork_bump_gate, forked_bump_gate, use_forked_publisher
from scripts.production.merge_checkpoint_test_support import (
    BumpGateObservation, MergeCheckpointFixture, STUB, configure_test_environment,
)


def setUpModule() -> None:
    configure_test_environment()
    use_forked_publisher()


class InterruptedBeforePush(BaseException):
    """Keep the real unpushed merge on disk, as a stopped command would."""


@final
class CheckpointBumpTests(MergeCheckpointFixture):
    def assert_pushed(self, checkpoint: str) -> str:
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), checkpoint)
        self.assertEqual(self.git("status", "--porcelain"), "")
        return tip

    def notice_text(self, notice: list[str]) -> str:
        return notice[notice.index("--text") + 1]

    def notice_recipient(self, notice: list[str]) -> str:
        address = notice[notice.index("--to") + 1]
        for path in (self.root / "sessions").glob("*.json"):
            row = cast(dict[str, object], json.loads(path.read_text()))
            session_id, socket = cast(str, row["sessionId"]), cast(str, row["messagingSocketPath"])
            if address in ("session:" + session_id, "uds:" + socket):
                return cast(str, row["name"])
        self.fail(f"notification did not address a fixture recipient: {address}")

    def notice_log(self, text: str) -> Path:
        match = re.search(r"/[^\s;,]+\.log", text)
        self.assertIsNotNone(match, text)
        assert match is not None
        path = Path(match[0])
        self.assertTrue(path.is_file(), text)
        return path

    def finish_gate(self, run: BumpGateObservation) -> None:
        cache = (run.checkout / "target").resolve()
        self.release_bump_gate()
        self.wait_bump_gate_exit(run)
        self.assertTrue(run.checkout.exists())
        self.assertEqual(build_folders.build_folder_state(run.checkout), "free")
        self.assertTrue(cache.is_dir(), "The cache must remain after its gate")

    def test_bump_without_a_build_cache_delivers_the_result_and_removes_its_copy(self) -> None:
        self.prepare_bump_gate()
        _ = self.git("rm", "Cargo.toml", cwd=self.unit)
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        run, = self.wait_bump_gate_runs(1)
        self.assertNotEqual(run.checkout, self.checkout)
        self.assertTrue((run.checkout / ".git").is_file())
        self.assertEqual(run.head, tip)
        self.release_bump_gate()
        self.wait_bump_gate_exit(run)
        self.assertTrue(run.checkout.exists())
        self.assertEqual(build_folders.build_folder_state(run.checkout), "free")
        self.assertEqual(self.bump_gate_record(tip)["result"], "green")
        notice, = self.bump_notices()
        self.assertEqual(self.notice_recipient(notice), "showrunner")
        self.assertIn(tip, self.notice_text(notice))
        self.assertNotIn(str(run.checkout), self.notice_text(notice))

    def test_red_gate_reports_both_recipients_after_the_merge_is_pushed(self) -> None:
        self.prepare_bump_gate(red=True)
        self.promotions = str(self.promote)
        self.production_doc()
        checkpoint = self.checkpoint()
        with forked_bump_gate(), LauncherHangGuard("bumped merge returns before its gate").protect():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        self.assertIn("pushed tip", result.process.stdout)
        self.assertRegex(self.log.read_text(), r"gate[^\n]*(?:after (?:the )?push|pushed tip)")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        run = self.wait_bump_gate_runs(1)[0]
        self.assertEqual(run.origin, tip, "the gate must begin after the origin push")
        self.finish_gate(run)
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn("merge test 1", text)
            self.assertIn("bump_contract_failed", text)
            self.assertIn(tip, text)
            log = self.notice_log(text)
            self.assertIn("bump_contract_failed", log.read_text())
            self.assertFalse(log.is_relative_to(run.checkout))
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_green_gate_uses_a_detached_clone_and_notifies_only_the_showrunner(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        with LauncherHangGuard("bumped merge returns before its gate").protect():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        run = self.wait_bump_gate_runs(1)[0]
        self.assertEqual((run.head, run.origin), (tip, tip))
        self.assertNotEqual(run.checkout, self.checkout)
        self.assertTrue((run.checkout / ".git").is_file())
        self.assertEqual(self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=run.checkout),
                         self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.assertEqual(run.branch, "", "the clone must have a detached HEAD")
        self.assertEqual(run.session, run.gate_pid, "the gate must run in its own session")
        self.assertTrue(run.stdin_closed)
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.finish_gate(run)
        notices = self.bump_notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(self.notice_recipient(notices[0]), "showrunner")
        self.assertEqual(len(self.notice_text(notices[0]).splitlines()), 1)
        self.assertIn("green", self.notice_text(notices[0]).lower())
        self.assertIn(tip, self.notice_text(notices[0]))
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_bump_refuses_shrink_as_built_and_child_handoff_before_merging(self) -> None:
        self.prepare_bump_gate(blocked=False)
        checkpoint = self.checkpoint()
        before = self.git("rev-parse", "HEAD")
        for option in ("--shrink", "--as-built", "--from-child"):
            with self.subTest(option=option):
                result = (self.run_handoff(checkpoint, "--bump") if option == "--from-child"
                          else self.run_checkpoint(checkpoint, option, "--bump", review=False).process)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("--bump", result.stdout + result.stderr)
                self.assertEqual(self.git("rev-parse", "HEAD"), before)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), before)
                self.assertEqual(self.bump_gate_runs(), [])
                self.assertEqual(self.events("checkpoint-test"), [])

    def test_live_gate_is_not_started_twice_for_the_same_tip(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        with LauncherHangGuard("initial bumped merge").protect():
            first = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        tip = self.assert_pushed(checkpoint)
        record = self.bump_gate_record(tip)
        self.assertEqual(record["result"], "pending")
        self.assertEqual((record["pid"], record["proc_start"]), (run.gate_pid, run.gate_start))
        self.assertEqual(record["tip"], tip)
        self.assertTrue(record["started"])
        with LauncherHangGuard("same-tip bumped rerun").protect():
            repeated = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(repeated.process.returncode, 0, repeated.process.stdout + repeated.process.stderr)
        self.assertEqual(self.bump_gate_runs(), [run])
        self.assertEqual(self.bump_gate_record(tip), record)
        self.finish_gate(run)
        self.assertEqual(self.bump_gate_record(tip)["result"], "green")
        self.assertEqual(self.bump_gate_runs(), [run])
        self.assertEqual(len(self.bump_notices()), 1)
        completed = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(completed.process.returncode, 0, completed.process.stdout + completed.process.stderr)
        self.assertEqual(self.bump_gate_runs(), [run])
        self.assertEqual(len(self.bump_notices()), 1)

    def test_rerun_restarts_a_gate_that_died_without_a_result(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        with LauncherHangGuard("initial bumped merge").protect():
            first = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        dead = self.wait_bump_gate_runs(1)[0]
        self.assertEqual(self.bump_gate_record(dead.head)["result"], "pending")
        self.stop_bump_gate(dead)
        self.assertEqual(self.bump_notices(), [])
        with LauncherHangGuard("restart a stopped background gate").protect():
            restarted = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(restarted.process.returncode, 0, restarted.process.stdout + restarted.process.stderr)
        runs = self.wait_bump_gate_runs(2)
        live = next(run for run in runs if run != dead)
        record = self.bump_gate_record(live.head)
        self.assertEqual(record["result"], "pending")
        self.assertEqual((record["pid"], record["proc_start"]), (live.gate_pid, live.gate_start))
        self.assertNotEqual(live.gate_pid, dead.gate_pid)
        self.assertEqual(live.head, dead.head)
        self.finish_gate(live)
        self.assertEqual(len(self.bump_notices()), 1)
        self.assertEqual(self.notice_recipient(self.bump_notices()[0]), "showrunner")

    def resume_bump_gate(self, tip: str) -> None:
        record = merge_checkpoint.checkpoint_step_record(self.checkout, tip, "bump-gate")
        log = self.state / "competing-gate.log"
        with log.open("w") as output:
            gate = fork_bump_gate(record, self.env, self.checkout, output)

        def cleanup() -> None:
            gate.send_group_signal(signal.SIGKILL)
            # wait_bump_process_exit may have reaped the leader.
            with suppress(ChildProcessError):
                _ = os.waitpid(gate.pid, 0)

        self.addCleanup(cleanup)
        wait_until(lambda: gate.poll() is not None or len(self.bump_gate_runs()) > 1,
                   self.state / "gate-runs", processes=(gate,))
        if gate.returncode is not None:
            self.fail(f"Resumed gate exited with status {gate.returncode} before its tests started. {log.read_text()}")

    def test_a_pending_gate_runs_after_its_production_is_renamed(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        original, = self.wait_bump_gate_runs(1)
        self.stop_bump_gate(original)
        record = self.bump_gate_record(original.head)
        self.assertEqual(record["result"], "pending")
        owner = next(row for row in staff.local_snapshot().rows if row.kind == "showrunner" and row.name == "example")
        self.assertEqual(record["owner_id"], str(owner.id))
        _ = staff.rename(owner.id, "renamed-production")
        self.move_bump_recipients()
        self.resume_bump_gate(original.head)
        runs = self.wait_bump_gate_runs(2)
        current = next(run for run in runs if run != original)
        self.assertEqual(current.head, original.head)
        self.finish_gate(current)
        self.assertEqual(self.bump_gate_record(original.head)["result"], "green")
        self.assertEqual(record["name"], "example")
        notice, = self.bump_notices()
        self.assertEqual(self.notice_recipient(notice), "showrunner-moved")
        self.assertEqual(notice[notice.index("--from") + 1], "renamed-production")

    def assert_resumed_gate_delivery(self, renamed: Literal["unit", "showrunner"], *, red: bool) -> None:
        self.prepare_bump_gate(red=red)
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        original, = self.wait_bump_gate_runs(1)
        self.stop_bump_gate(original)
        record = self.bump_gate_record(original.head)
        self.assertEqual(record["result"], "pending")
        members = staff.local_snapshot().rows_by_id
        owner = members[staff.StaffId(cast(str, record["owner_id"]))]
        unit = next(row for row in members.values() if row.kind == "unit" and row.name == "alpha"
                    and row.reports_to(owner.id))
        self.assertEqual(record["unit_id"], str(unit.id))
        row = unit if renamed == "unit" else owner
        _ = staff.rename(row.id, "renamed-" + ("alpha" if renamed == "unit" else renamed))
        self.move_bump_recipients()
        self.resume_bump_gate(original.head)
        current = next(run for run in self.wait_bump_gate_runs(2) if run != original)
        self.finish_gate(current)
        self.assertEqual(self.bump_gate_record(original.head)["result"], "red" if red else "green")
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2 if red else 1, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices},
                         {"alpha-moved", "showrunner-moved"} if red else {"showrunner-moved"})
        for notice in notices:
            self.assertEqual(notice[notice.index("--from") + 1],
                             "renamed-showrunner" if renamed == "showrunner" else "example")

    def test_a_resumed_red_gate_notifies_current_sessions_after_a_production_rename(self) -> None:
        self.assert_resumed_gate_delivery("showrunner", red=True)

    def test_a_resumed_red_gate_notifies_current_sessions_after_a_unit_rename(self) -> None:
        self.assert_resumed_gate_delivery("unit", red=True)

    def test_a_resumed_green_gate_notifies_the_showrunner_after_a_unit_rename(self) -> None:
        self.assert_resumed_gate_delivery("unit", red=False)

    def test_a_pending_gate_runs_after_its_production_document_moves(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        original, = self.wait_bump_gate_runs(1)
        self.stop_bump_gate(original)
        record = self.bump_gate_record(original.head)
        self.assertEqual(record["result"], "pending")
        owner = next(row for row in staff.local_snapshot().rows if row.kind == "showrunner" and row.name == "example")
        self.assertEqual(record["owner_id"], str(owner.id))
        moved = self.doc.with_name("moved-production.md")
        _ = self.doc.rename(moved)
        _ = staff.set_doc(owner.id, staff.LiveDoc("natedev", moved))
        self.resume_bump_gate(original.head)
        runs = self.wait_bump_gate_runs(2)
        current = next(run for run in runs if run != original)
        self.assertEqual(current.head, original.head)
        self.finish_gate(current)
        self.assertEqual(self.bump_gate_record(original.head)["result"], "green")
        self.assertEqual(record["production_doc"], str(self.doc))

    def test_bump_resumes_an_unpushed_merge_without_running_tests_first(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        before = self.git("rev-parse", "production", cwd=self.origin)
        with mock.patch.object(merge_checkpoint, "push_git", side_effect=InterruptedBeforePush):
            with self.assertRaises(InterruptedBeforePush), LauncherHangGuard("bump stops before push").protect():
                _ = self.run_checkpoint(checkpoint, "--bump")
        merge = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
        parents = self.git("show", "-s", "--format=%P", merge)
        self.assertEqual(parents.split(), [before, checkpoint])
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), before)
        self.assertEqual(self.events("checkpoint-test"), [])
        with forked_bump_gate(), LauncherHangGuard("resume bumped merge without pre-push tests").protect():
            resumed = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(resumed.process.returncode, 0, resumed.process.stdout + resumed.process.stderr)
        pushed = self.assert_pushed(checkpoint)
        self.assertEqual(self.git("show", "-s", "--format=%P", pushed), parents)
        self.finish_gate(self.wait_bump_gate_runs(1)[0])
        self.assertEqual(len(self.bump_gate_runs()), 1)

    def test_failed_send_is_logged_and_retried_once(self) -> None:
        self.prepare_bump_gate(red=True)
        (self.state / "send-fail-once").touch()
        checkpoint = self.checkpoint()
        with forked_bump_gate(), LauncherHangGuard("bump with a failed notification").protect():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        self.finish_gate(run)
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual(len(self.events("send.py")), 3)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        log = self.notice_log(self.notice_text(notices[0]))
        self.assertIn("fixture send failed", log.read_text())

    def test_slot_failure_before_the_first_step_is_blocked_for_both_recipients(self) -> None:
        # L2915: a gate that ends before its first test step ran no test, so it is blocked and can run once more.
        self.prepare_bump_gate()
        self.refuse_bump_slot()
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        record = self.wait_bump_result(tip)
        self.assertEqual((record["result"], record.get("tests_started")), ("blocked", False))
        self.assertEqual(self.bump_gate_runs(), [])
        self.assertEqual(self.events("checkpoint-test"), [])
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn(tip, text)
            self.assertIn("slot", text)
            self.assertIn("fixture slot refused", self.notice_log(text).read_text())

    def test_bump_gate_saves_the_destination_separately_from_the_staff_parent(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        start = merge_checkpoint.start_gate

        def start_with_parent(request: merge_checkpoint.MergeRequest, paths: tuple[str, ...],
                              merge_head: str, tip: str) -> None:
            parent = replace(request.parent_production, name="staff-parent")
            with mock.patch.object(merge_checkpoint.MergeRequest, "parent_production", mock.PropertyMock(return_value=parent)):
                start(request, paths, merge_head, tip)

        with (self.refuse_bump_gate_launch(),
              mock.patch.object(merge_checkpoint, "start_gate", side_effect=start_with_parent)):
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        record = self.bump_gate_record(self.assert_pushed(checkpoint))
        self.assertEqual(record["name"], "staff-parent")
        self.assertEqual(record.get("destination"), "example")

    def test_launcher_failure_is_red_and_does_not_stop_promotion(self) -> None:
        self.prepare_bump_gate()
        self.promotions = str(self.promote)
        self.production_doc()
        checkpoint = self.checkpoint()
        with self.refuse_bump_gate_launch():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.bump_gate_record(tip)["result"], "red")
        self.assertEqual(self.bump_gate_runs(), [])
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn(tip, text)
            self.assertIn("fixture gate launch refused", text)
            self.assertIn("fixture gate launch refused", self.notice_log(text).read_text())

    def test_first_step_that_cannot_start_is_red_after_push(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        original_start = merge_checkpoint.start_gate

        def remove_gate_command(request: merge_checkpoint.MergeRequest, paths: tuple[str, ...],
                                merge_head: str, tip: str) -> None:
            (self.bin / "checkpoint-test").unlink()
            original_start(request, paths, merge_head, tip)

        with forked_bump_gate(), mock.patch.object(merge_checkpoint, "start_gate", side_effect=remove_gate_command):
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        record = self.wait_bump_result(tip)
        self.assertEqual(record["result"], "red")
        self.assertEqual(self.bump_gate_runs(), [])
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn("merge test 1", text)
            self.assertIn(tip, text)
            self.assertIn("checkpoint-test", self.notice_log(text).read_text())

    def test_known_named_flake_reruns_alone_and_type_footer_passes(self) -> None:
        self.prepare_bump_gate(red=True)
        self.known_flaky_tests = "`bump_contract_failed`"
        self.executable(self.bin / "basedpyright", STUB)
        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`, `basedpyright scripts`")
        checkpoint = self.checkpoint()
        with forked_bump_gate(), LauncherHangGuard("bump with a named flake and type check").protect():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        self.finish_gate(run)
        self.assertEqual(self.bump_gate_record(run.head)["result"], "green")
        self.assertEqual(self.events("checkpoint-test"), [[], ["-E", "test(=bump_contract_failed)"]])
        self.assertEqual(self.events("basedpyright"), [["scripts"]])
        notices = self.bump_notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(self.notice_recipient(notices[0]), "showrunner")

    def test_without_bump_the_same_red_gate_stops_the_merge(self) -> None:
        self.prepare_bump_gate(red=True, blocked=False)
        checkpoint = self.checkpoint()
        result = self.run_checkpoint(checkpoint)
        self.assertNotEqual(result.process.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        self.assertIn("merge test 1", result.process.stdout)
        self.assertEqual(self.bump_notices(), [])

    def test_gate_notices_follow_recipient_moves_during_the_run(self) -> None:
        self.prepare_bump_gate(red=True)
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        self.move_bump_recipients()
        self.finish_gate(run)
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices},
                         {"alpha-moved", "showrunner-moved"})

    def test_completed_gate_rerun_delivers_only_the_unsent_recipient(self) -> None:
        self.prepare_bump_gate(red=True)
        marker = self.state / "stop-before-showrunner-notice"
        marker.touch()
        checkpoint = self.checkpoint()
        first = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        self.release_bump_gate()
        self.wait_bump_gate_exit(run)
        self.assertEqual(self.bump_gate_record(run.head)["result"], "red")
        notices = self.bump_notices()
        self.assertEqual([self.notice_recipient(notice) for notice in notices], ["alpha"])
        runs_before_delivery = self.bump_gate_runs()
        marker.unlink()
        repeated = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(repeated.process.returncode, 0, repeated.process.stdout + repeated.process.stderr)
        notices = self.bump_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual(sorted(self.notice_recipient(notice) for notice in notices), ["alpha", "showrunner"])
        self.assertEqual(self.bump_gate_runs(), runs_before_delivery, "delivery recovery must not rerun tests")

    def test_superseded_runner_cannot_replace_the_new_owner_or_send_a_result(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        replacement = self.bump_gate_record(run.head)
        replacement.update(tip=self.git("rev-parse", "HEAD^1"), pid=os.getpid(),
                           proc_start=sessions.process_start(os.getpid()))
        path = merge_checkpoint.checkpoint_step_record(self.checkout, run.head, "bump-gate")
        pending = path.with_suffix(".replacement")
        _ = pending.write_text(json.dumps(replacement))
        _ = pending.replace(path)
        self.finish_gate(run)
        self.assertEqual(self.bump_gate_record(run.head), replacement)
        self.assertEqual(self.bump_notices(), [])
        self.assertIn("superseded", Path(cast(str, replacement["log"])).read_text().lower())

    def test_second_runner_cannot_claim_a_record_held_by_a_live_gate(self) -> None:
        self.prepare_bump_gate()
        checkpoint = self.checkpoint()
        result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        record = self.bump_gate_record(run.head)
        competing = self.launch_competing_bump_gate(run.head)
        self.wait_competing_bump_gate(competing)
        self.finish_gate(run)
        self.assertEqual(competing.wait(timeout=TEST_HANG_GUARD_SECS), 0)
        self.assertEqual(self.bump_gate_runs(), [run])
        final_record = self.bump_gate_record(run.head)
        self.assertEqual((final_record["pid"], final_record["proc_start"]),
                         (record["pid"], record["proc_start"]))
        self.assertEqual(len(self.bump_notices()), 1)

    def test_known_flake_note_survives_clone_cleanup_in_the_production_log(self) -> None:
        self.prepare_bump_gate()
        (self.state / "gate-fail-once").touch()
        self.known_flakes = "`merge test 1`"
        self.production_doc()
        checkpoint = self.checkpoint()
        with forked_bump_gate():
            result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_bump_gate_runs(1)[0]
        self.finish_gate(run)
        self.assertEqual(self.bump_gate_record(run.head)["result"], "green")
        self.assertIn("known flake merge test 1: red in batch, green alone", self.log.read_text())


if __name__ == "__main__":
    _ = unittest.main()
