"""A user's urgent pushes now and reports the gate run on that pushed tip."""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import unittest
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast, final
from unittest import mock

from scripts.build_queue import placement
from scripts.direct.wait_for_test_state import wait_until
from scripts.production import checkpoint_gate, land_queue, merge_bisect, merge_checkpoint, merge_group_record, production_doc
from scripts.production.cli_fixture import process_boundary
from scripts.lib import build_folders
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.message import sessions
from scripts.production import staff
from scripts.production.checkpoint_run_test_support import GroupBatchFixture, fork_after_merge_gate, forked_after_merge_gate, use_forked_publisher
from scripts.production.merge_checkpoint_test_support import (
    AfterMergeGateObservation, DELIVERS, MergeCheckpointFixture, STARTED, STUB, TRIAL, configure_test_environment,
)


def setUpModule() -> None:
    configure_test_environment()
    use_forked_publisher()


class InterruptedBeforePush(BaseException):
    """Keep the real unpushed merge on disk, as a stopped command would."""


@final
class CheckpointUrgentTests(MergeCheckpointFixture):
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
        member = staff.local_snapshot().by_id(staff.StaffId(address.removeprefix("staff:")))
        if address.startswith("staff:") and member is not None:
            address = f"session:{member.current_session}"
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

    def finish_gate(self, run: AfterMergeGateObservation) -> None:
        cache = (run.checkout / "target").resolve()
        self.release_after_merge_gate()
        self.wait_after_merge_gate_exit(run)
        self.assertTrue(run.checkout.exists())
        self.assertEqual(build_folders.build_folder_state(run.checkout), "free")
        self.assertTrue(cache.is_dir(), "The cache must remain after its gate")

    def test_urgent_without_a_build_cache_delivers_the_result_and_removes_its_copy(self) -> None:
        self.prepare_after_merge_gate()
        _ = self.git("rm", "Cargo.toml", cwd=self.unit)
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        run, = self.wait_after_merge_gate_runs(1)
        self.assertNotEqual(run.checkout, self.checkout)
        self.assertTrue((run.checkout / ".git").is_file())
        self.assertEqual(run.head, tip)
        self.release_after_merge_gate()
        self.wait_after_merge_gate_exit(run)
        self.assertTrue(run.checkout.exists())
        self.assertEqual(build_folders.build_folder_state(run.checkout), "free")
        self.assertEqual(self.after_merge_gate_record(tip)["result"], "green")
        notice, = self.urgent_notices()
        self.assertEqual(self.notice_recipient(notice), "showrunner")
        self.assertIn(tip, self.notice_text(notice))
        self.assertNotIn(str(run.checkout), self.notice_text(notice))

    def test_red_gate_reports_both_recipients_after_the_merge_is_pushed(self) -> None:
        self.prepare_after_merge_gate(red=True)
        self.promotions = str(self.promote)
        self.production_doc()
        checkpoint = self.checkpoint()
        with forked_after_merge_gate(), LauncherHangGuard("urgent merge returns before its gate").protect():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        self.assertIn("pushed tip", result.process.stdout)
        self.assertRegex(self.log.read_text(), r"gate[^\n]*(?:after (?:the )?push|pushed tip)")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        run = self.wait_after_merge_gate_runs(1)[0]
        self.assertEqual(run.origin, tip, "the gate must begin after the origin push")
        self.finish_gate(run)
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn("merge test 1", text)
            self.assertIn("urgent_contract_failed", text)
            self.assertIn(tip, text)
            log = self.notice_log(text)
            self.assertIn("urgent_contract_failed", log.read_text())
            self.assertFalse(log.is_relative_to(run.checkout))
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_green_gate_uses_a_detached_clone_and_notifies_only_the_showrunner(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        with LauncherHangGuard("urgent merge returns before its gate").protect():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        run = self.wait_after_merge_gate_runs(1)[0]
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
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(self.notice_recipient(notices[0]), "showrunner")
        self.assertEqual(len(self.notice_text(notices[0]).splitlines()), 1)
        self.assertIn("green", self.notice_text(notices[0]).lower())
        self.assertIn(tip, self.notice_text(notices[0]))
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_urgent_refuses_shrink_as_built_and_child_handoff_before_merging(self) -> None:
        self.prepare_after_merge_gate(blocked=False)
        checkpoint = self.checkpoint()
        before = self.git("rev-parse", "HEAD")
        for option in ("--shrink", "--as-built", "--from-child"):
            with self.subTest(option=option):
                result = (self.run_handoff(checkpoint, "--tests-after-merge") if option == "--from-child"
                          else self.run_checkpoint(checkpoint, option, "--tests-after-merge", review=False).process)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("--tests-after-merge", result.stdout + result.stderr)
                self.assertEqual(self.git("rev-parse", "HEAD"), before)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), before)
                self.assertEqual(self.after_merge_gate_runs(), [])
                self.assertEqual(self.events("checkpoint-test"), [])

    def test_live_gate_is_not_started_twice_for_the_same_tip(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        with LauncherHangGuard("initial urgent merge").protect():
            first = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        tip = self.assert_pushed(checkpoint)
        record = self.after_merge_gate_record(tip)
        self.assertEqual(record["result"], "pending")
        self.assertEqual((record["pid"], record["proc_start"]), (run.gate_pid, run.gate_start))
        self.assertEqual(record["tip"], tip)
        self.assertTrue(record["started"])
        with LauncherHangGuard("same-tip urgent rerun").protect():
            repeated = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(repeated.process.returncode, 0, repeated.process.stdout + repeated.process.stderr)
        self.assertEqual(self.after_merge_gate_runs(), [run])
        self.assertEqual(self.after_merge_gate_record(tip), record)
        self.finish_gate(run)
        self.assertEqual(self.after_merge_gate_record(tip)["result"], "green")
        self.assertEqual(self.after_merge_gate_runs(), [run])
        self.assertEqual(len(self.urgent_notices()), 1)
        completed = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(completed.process.returncode, 0, completed.process.stdout + completed.process.stderr)
        self.assertEqual(self.after_merge_gate_runs(), [run])
        self.assertEqual(len(self.urgent_notices()), 1)

    def test_rerun_restarts_a_gate_that_died_without_a_result(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        with LauncherHangGuard("initial urgent merge").protect():
            first = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        dead = self.wait_after_merge_gate_runs(1)[0]
        self.assertEqual(self.after_merge_gate_record(dead.head)["result"], "pending")
        self.stop_after_merge_gate(dead)
        self.assertEqual(self.urgent_notices(), [])
        with LauncherHangGuard("restart a stopped background gate").protect():
            restarted = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(restarted.process.returncode, 0, restarted.process.stdout + restarted.process.stderr)
        runs = self.wait_after_merge_gate_runs(2)
        live = next(run for run in runs if run != dead)
        record = self.after_merge_gate_record(live.head)
        self.assertEqual(record["result"], "pending")
        self.assertEqual((record["pid"], record["proc_start"]), (live.gate_pid, live.gate_start))
        self.assertNotEqual(live.gate_pid, dead.gate_pid)
        self.assertEqual(live.head, dead.head)
        self.finish_gate(live)
        self.assertEqual(len(self.urgent_notices()), 1)
        self.assertEqual(self.notice_recipient(self.urgent_notices()[0]), "showrunner")

    def resume_after_merge_gate(self, tip: str) -> None:
        record = merge_checkpoint.checkpoint_step_record(self.checkout, tip, "bump-gate")
        log = self.state / "competing-gate.log"
        with log.open("w") as output:
            gate = fork_after_merge_gate(record, self.env, self.checkout, output)

        def cleanup() -> None:
            gate.send_group_signal(signal.SIGKILL)
            # wait_urgent_process_exit may have reaped the leader.
            with suppress(ChildProcessError):
                _ = os.waitpid(gate.pid, 0)

        self.addCleanup(cleanup)
        wait_until(lambda: gate.poll() is not None or len(self.after_merge_gate_runs()) > 1,
                   self.state / "gate-runs", processes=(gate,))
        if gate.returncode is not None:
            self.fail(f"Resumed gate exited with status {gate.returncode} before its tests started. {log.read_text()}")

    def test_a_pending_gate_runs_after_its_production_is_renamed(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        original, = self.wait_after_merge_gate_runs(1)
        self.stop_after_merge_gate(original)
        record = self.after_merge_gate_record(original.head)
        self.assertEqual(record["result"], "pending")
        owner = next(row for row in staff.local_snapshot().rows if row.kind == "showrunner" and row.name == "example")
        self.assertEqual(record["owner_id"], str(owner.id))
        _ = staff.rename(owner.id, "renamed-production")
        self.move_urgent_recipients()
        self.resume_after_merge_gate(original.head)
        runs = self.wait_after_merge_gate_runs(2)
        current = next(run for run in runs if run != original)
        self.assertEqual(current.head, original.head)
        self.finish_gate(current)
        self.assertEqual(self.after_merge_gate_record(original.head)["result"], "green")
        self.assertEqual(record["name"], "example")
        notice, = self.urgent_notices()
        self.assertEqual(self.notice_recipient(notice), "showrunner-moved")
        self.assertEqual(notice[notice.index("--from") + 1], "renamed-production")

    def assert_resumed_gate_delivery(self, renamed: Literal["unit", "showrunner"], *, red: bool) -> None:
        self.prepare_after_merge_gate(red=red)
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        original, = self.wait_after_merge_gate_runs(1)
        self.stop_after_merge_gate(original)
        record = self.after_merge_gate_record(original.head)
        self.assertEqual(record["result"], "pending")
        members = staff.local_snapshot().rows_by_id
        owner = members[staff.StaffId(cast(str, record["owner_id"]))]
        unit = next(row for row in members.values() if row.kind == "unit" and row.name == "alpha"
                    and row.reports_to(owner.id))
        self.assertEqual(record["unit_id"], str(unit.id))
        row = unit if renamed == "unit" else owner
        _ = staff.rename(row.id, "renamed-" + ("alpha" if renamed == "unit" else renamed))
        self.move_urgent_recipients()
        self.resume_after_merge_gate(original.head)
        current = next(run for run in self.wait_after_merge_gate_runs(2) if run != original)
        self.finish_gate(current)
        self.assertEqual(self.after_merge_gate_record(original.head)["result"], "red" if red else "green")
        notices = self.urgent_notices()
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
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        original, = self.wait_after_merge_gate_runs(1)
        self.stop_after_merge_gate(original)
        record = self.after_merge_gate_record(original.head)
        self.assertEqual(record["result"], "pending")
        owner = next(row for row in staff.local_snapshot().rows if row.kind == "showrunner" and row.name == "example")
        self.assertEqual(record["owner_id"], str(owner.id))
        moved = self.doc.with_name("moved-production.md")
        _ = self.doc.rename(moved)
        _ = staff.set_doc(owner.id, staff.LiveDoc("natedev", moved))
        self.resume_after_merge_gate(original.head)
        runs = self.wait_after_merge_gate_runs(2)
        current = next(run for run in runs if run != original)
        self.assertEqual(current.head, original.head)
        self.finish_gate(current)
        self.assertEqual(self.after_merge_gate_record(original.head)["result"], "green")
        self.assertEqual(record["production_doc"], str(self.doc))

    def test_urgent_resumes_an_unpushed_merge_without_running_tests_first(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        before = self.git("rev-parse", "production", cwd=self.origin)
        with mock.patch.object(merge_checkpoint, "push_git", side_effect=InterruptedBeforePush):
            with self.assertRaises(InterruptedBeforePush), LauncherHangGuard("urgent stops before push").protect():
                _ = self.run_checkpoint(checkpoint, "--tests-after-merge")
        merge = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
        parents = self.git("show", "-s", "--format=%P", merge)
        self.assertEqual(parents.split(), [before, checkpoint])
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), before)
        self.assertEqual(self.events("checkpoint-test"), [])
        with forked_after_merge_gate(), LauncherHangGuard("resume urgent merge without pre-push tests").protect():
            resumed = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(resumed.process.returncode, 0, resumed.process.stdout + resumed.process.stderr)
        pushed = self.assert_pushed(checkpoint)
        self.assertEqual(self.git("show", "-s", "--format=%P", pushed), parents)
        self.finish_gate(self.wait_after_merge_gate_runs(1)[0])
        self.assertEqual(len(self.after_merge_gate_runs()), 1)

    def test_failed_send_is_logged_and_retried_once(self) -> None:
        self.prepare_after_merge_gate(red=True)
        (self.state / "send-fail-once").touch()
        checkpoint = self.checkpoint()
        with forked_after_merge_gate(), LauncherHangGuard("urgent with a failed notification").protect():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        self.finish_gate(run)
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 2, notices)
        # One more event is the notice that the change is published.
        texts = [event[event.index("--text") + 1] for event in self.events("send.py")]
        self.assertEqual(len([text for text in texts if text.startswith("After-merge gate ")]), 3, texts)
        self.assertEqual(len([text for text in texts if text.startswith("Published to production ")]), 1, texts)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        log = self.notice_log(self.notice_text(notices[0]))
        self.assertIn("fixture send failed", log.read_text())

    def test_slot_failure_before_the_first_step_is_blocked_for_both_recipients(self) -> None:
        # L2915: a gate that ends before its first test step ran no test, so it is blocked and can run once more.
        self.prepare_after_merge_gate()
        self.refuse_urgent_slot()
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        record = self.wait_urgent_result(tip)
        self.assertEqual((record["result"], record.get("tests_started")), ("blocked", False))
        self.assertEqual(self.after_merge_gate_runs(), [])
        self.assertEqual(self.events("checkpoint-test"), [])
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn(tip, text)
            self.assertIn("slot", text)
            self.assertIn("fixture slot refused", self.notice_log(text).read_text())

    def test_after_merge_gate_saves_the_destination_separately_from_the_staff_parent(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        start = merge_checkpoint.start_gate

        def start_with_parent(request: merge_checkpoint.MergeRequest, paths: tuple[str, ...],
                              merge_head: str, tip: str) -> None:
            parent = replace(request.parent_production, name="staff-parent")
            with mock.patch.object(merge_checkpoint.MergeRequest, "parent_production", mock.PropertyMock(return_value=parent)):
                start(request, paths, merge_head, tip)

        with (self.refuse_after_merge_gate_launch(),
              mock.patch.object(merge_checkpoint, "start_gate", side_effect=start_with_parent)):
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        record = self.after_merge_gate_record(self.assert_pushed(checkpoint))
        self.assertEqual(record["name"], "staff-parent")
        self.assertEqual(record.get("destination"), "example")

    def test_launcher_failure_is_red_and_does_not_stop_promotion(self) -> None:
        self.prepare_after_merge_gate()
        self.promotions = str(self.promote)
        self.production_doc()
        checkpoint = self.checkpoint()
        with self.refuse_after_merge_gate_launch():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.after_merge_gate_record(tip)["result"], "red")
        self.assertEqual(self.after_merge_gate_runs(), [])
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn(tip, text)
            self.assertIn("fixture gate launch refused", text)
            self.assertIn("fixture gate launch refused", self.notice_log(text).read_text())

    def test_first_step_that_cannot_start_is_red_after_push(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        original_start = merge_checkpoint.start_gate

        def remove_gate_command(request: merge_checkpoint.MergeRequest, paths: tuple[str, ...],
                                merge_head: str, tip: str) -> None:
            (self.bin / "checkpoint-test").unlink()
            original_start(request, paths, merge_head, tip)

        with forked_after_merge_gate(), mock.patch.object(merge_checkpoint, "start_gate", side_effect=remove_gate_command):
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.assert_pushed(checkpoint)
        record = self.wait_urgent_result(tip)
        self.assertEqual(record["result"], "red")
        self.assertEqual(self.after_merge_gate_runs(), [])
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices}, {"alpha", "showrunner"})
        for notice in notices:
            text = self.notice_text(notice)
            self.assertIn("merge test 1", text)
            self.assertIn(tip, text)
            self.assertIn("checkpoint-test", self.notice_log(text).read_text())

    def test_known_named_flake_reruns_alone_and_type_footer_passes(self) -> None:
        self.prepare_after_merge_gate(red=True)
        self.known_flaky_tests = "`urgent_contract_failed`"
        self.executable(self.bin / "basedpyright", STUB)
        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`, `basedpyright scripts`")
        checkpoint = self.checkpoint()
        with forked_after_merge_gate(), LauncherHangGuard("urgent with a named flake and type check").protect():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        self.finish_gate(run)
        self.assertEqual(self.after_merge_gate_record(run.head)["result"], "green")
        self.assertEqual(self.events("checkpoint-test"), [[], ["-E", "test(=urgent_contract_failed)"]])
        self.assertEqual(self.events("basedpyright"), [["scripts"]])
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(self.notice_recipient(notices[0]), "showrunner")

    def test_after_merge_flag_requires_a_claim_before_any_change(self) -> None:
        commit = self.checkpoint()
        before = self.git("rev-parse", "HEAD")
        result = self.invoke(["--production", "example", "alpha", "2", commit, "--started", STARTED,
                              "--review-trial", TRIAL, "--delivers", DELIVERS, "--tests-after-merge"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--claim", result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), before)

    def ordered_checkpoint(self, checkpoint: str, kind: land_queue.OrderKind) -> list[str]:
        self.env["GATE_STATE_DIR"] = str(self.root / "line")
        self.enterContext(mock.patch.dict(os.environ, self.env))
        invocation = shlex.join(("alpha", "2", checkpoint, "--started", STARTED,
                                 "--review-trial", TRIAL, "--delivers", DELIVERS))
        with (mock.patch.object(land_queue, "wake_merge_units"),
              mock.patch.object(staff, "caller_identity", return_value="fixture"),
              mock.patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=("L1",)),
              mock.patch.object(merge_checkpoint, "fetch_queued_commit")):
            land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production", policy="full")
            land_queue.order("alpha 2", kind, "merge this now", "work", STARTED)
        return shlex.split(land_queue.take_urgent(kind))

    def test_only_a_merge_first_order_puts_its_tests_at_place_1_of_the_build_line(self) -> None:
        self.prepare_after_merge_gate()
        commit = self.checkpoint()
        for kind, expected in ((land_queue.OrderKind.FIRST, placement.MergeFirst("merge this now", "fixture")),
                               (land_queue.OrderKind.BYPASS, placement.NotMergeFirst())):
            with self.subTest(kind=kind):
                words = self.ordered_checkpoint(commit, kind)
                seen: list[placement.MergeTestRun] = []

                def read_order(*_args: object, **_kwargs: object) -> int:
                    seen.append(placement.merge_test_run(os.environ))
                    return 1

                with mock.patch.object(merge_checkpoint, "run_single", side_effect=read_order):
                    _ = self.invoke(words)
                self.assertEqual(seen, [placement.MergeTestRun(expected)])
                self.assertNotIn(placement.MERGE_FIRST_ENV, os.environ)
                land_queue.withdraw("alpha 2")

    def test_failed_first_order_returns_the_change_and_continues_the_group(self) -> None:
        self.prepare_after_merge_gate(red=True, blocked=False)
        commit = self.checkpoint()
        before = self.git("rev-parse", "HEAD")
        for cause in ("red", "conflict"):
            with (self.subTest(cause=cause),
                  mock.patch.object(land_queue, "order_producer", return_value="producer"),
                  mock.patch.object(land_queue, "send_merge_wake", return_value=True) as notice):
                if cause == "conflict":
                    _ = self.push_main_change("src/alpha.txt", "conflicting edit\n")
                words = self.ordered_checkpoint(commit, land_queue.OrderKind.FIRST)
                self.assertNotIn("--tests-after-merge", words)
                member = merge_group_record.Member(land_queue.BatchCommit("other", "1", "b" * 40),
                                                   "other 1 " + "b" * 40, "", "other", "", "")
                group = merge_group_record.create((member,), merge_group_record.Pinned(
                    "production", "example", "full", before, before))
                land_queue.request_rerun(group.group_id)
                with mock.patch.object(merge_checkpoint, "retained_green_tip", side_effect=AssertionError):
                    result = self.invoke(words)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("merge test 1" if cause == "red" else "conflict", output.lower())
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), before)
                self.assertEqual(land_queue.pending_urgents(), [])
                sent = [cast(tuple[str, str], call.args) for call in notice.call_args_list]
                ended = [(owner, text) for owner, text in sent if text.startswith("The order Merge first of alpha 2 ended: ")]
                self.assertEqual(len(ended), 3)
                self.assertEqual(len({owner for owner, _ in ended}), 3)
                self.assertIn("producer", {owner for owner, _ in ended})
                self.assertIn("new words from nate", ended[0][1])
                self.assertEqual(land_queue.take_next(), group.group_id)
                land_queue.clear_rerun(group.group_id)
                land_queue.withdraw("alpha 2")

    def test_a_stop_that_the_change_did_not_cause_keeps_the_order(self) -> None:
        self.prepare_after_merge_gate(blocked=False)
        commit = self.checkpoint()
        words = self.ordered_checkpoint(commit, land_queue.OrderKind.FIRST)
        causes = {
            "no place for the tests": checkpoint_gate.Stop("test", "blocked", "no place", "send it again"),
            "red on main without the change": checkpoint_gate.Stop("red", "held", "main fails", "repair main"),
            "machine fault": OSError("no space left on device"),
            "stop signal": merge_checkpoint.BatchStopped(),
        }
        for cause, error in causes.items():
            with (self.subTest(cause=cause), mock.patch.object(land_queue, "send_merge_wake") as notice,
                  mock.patch.object(merge_checkpoint, "run", side_effect=error)):
                with suppress(OSError):
                    self.assertNotEqual(self.invoke(words).returncode, 0)
                claimed, = land_queue.pending_urgents()
                self.assertTrue(claimed.get("order"))
                notice.assert_not_called()
                self.assertEqual(shlex.split(land_queue.take_urgent(land_queue.OrderKind.FIRST)), words)

    def test_a_fault_of_the_production_document_keeps_the_order(self) -> None:
        self.prepare_after_merge_gate(blocked=False)
        words = self.ordered_checkpoint(self.checkpoint(), land_queue.OrderKind.FIRST)
        missing = production_doc.PromoteTo((self.root / "missing",), production_doc.NoMac())
        with (mock.patch.object(land_queue, "send_merge_wake") as notice,
              mock.patch.object(production_doc, "promotion_from_doc", return_value=missing)):
            result = self.invoke(words)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("missing does not exist", output)
        self.assertIn("the change keeps its claim; send nothing", output)
        claimed, = land_queue.pending_urgents()
        self.assertTrue(claimed.get("order"))
        notice.assert_not_called()
        self.assertEqual(shlex.split(land_queue.take_urgent(land_queue.OrderKind.FIRST)), words)

    def test_an_order_for_documents_only_runs_no_merge_tests(self) -> None:
        self.prepare_after_merge_gate(blocked=False)
        for kind in (land_queue.OrderKind.BYPASS, land_queue.OrderKind.FIRST):
            with self.subTest(kind=kind):
                commit = self.checkpoint(f"docs/plans/{kind}.md", "# Plan\n")
                result = self.invoke(self.ordered_checkpoint(commit, kind))
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("test: skipped — docs-only (1 Markdown file)", output)
                self.assertEqual(self.events("checkpoint-test"), [])
                self.assertEqual(self.after_merge_gate_runs(), [])
                self.assertEqual(self.git("merge-base", commit, self.assert_pushed(commit)), commit)

    def test_bypass_pushes_before_the_red_gate_and_reverts_the_merge(self) -> None:
        self.prepare_after_merge_gate(red=True, blocked=False)
        commit = self.checkpoint()
        before = self.git("rev-parse", "HEAD")
        words = self.ordered_checkpoint(commit, land_queue.OrderKind.BYPASS)
        with (forked_after_merge_gate(), mock.patch.object(merge_checkpoint, "require_merge_test_programs",
                                                           side_effect=AssertionError)):
            result = self.invoke(words)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip = self.assert_pushed(commit)
        run, = self.wait_after_merge_gate_runs(1)
        self.assertEqual(run.origin, tip)
        self.assertEqual(self.wait_urgent_result(tip)["result"], "red")
        path = merge_checkpoint.checkpoint_step_record(self.checkout, tip, "bump-gate")
        bypass = checkpoint_gate.read_record(path).get("bypass")
        assert bypass is not None
        self.assertEqual(bypass["commit"], tip)
        work = self.root / "take-back"
        _ = self.git("clone", "-b", "production", str(self.origin), str(work), cwd=self.root)
        _ = self.git("config", "user.name", "Test", cwd=work)
        _ = self.git("config", "user.email", "test@example.invalid", cwd=work)
        home = self.root / "command-home"
        launcher = home / ".claude/scripts/lib/py"
        launcher.parent.mkdir(parents=True)
        _ = launcher.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
        launcher.chmod(0o755)
        queue = home / ".claude/scripts/production/land_queue.py"
        queue.parent.mkdir()
        _ = queue.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        env = dict(self.env, HOME=str(home), REVIEW_TRIAL=TRIAL, WORDS="take back", TAB="work", AT=STARTED)
        script = subprocess.run(["bash", "-ec", bypass["commands"]], cwd=work, env=env,
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(script.returncode, 0, script.stderr)
        add, order = [cast(list[str], json.loads(line)) for line in script.stdout.splitlines() if line.startswith('["')]
        with (mock.patch.object(land_queue, "wake_merge_units"),
              mock.patch.object(staff, "caller_identity", return_value="fixture")):
            self.assertEqual(land_queue.main(add), 0)
            self.assertEqual(land_queue.main(order), 0)
            taken = shlex.split(land_queue.take_urgent())
        revert = self.git("rev-parse", "HEAD", cwd=work)
        self.assertIn(revert, taken)
        self.assertIn("--tests-after-merge", taken)
        self.assertEqual(self.git("rev-parse", revert + "^{tree}"), self.git("rev-parse", before + "^{tree}"))

    def test_without_urgent_the_same_red_gate_stops_the_merge(self) -> None:
        self.prepare_after_merge_gate(red=True, blocked=False)
        checkpoint = self.checkpoint()
        result = self.run_checkpoint(checkpoint)
        self.assertNotEqual(result.process.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        self.assertIn("merge test 1", result.process.stdout)
        self.assertEqual(self.urgent_notices(), [])

    def test_gate_notices_follow_recipient_moves_during_the_run(self) -> None:
        self.prepare_after_merge_gate(red=True)
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        self.move_urgent_recipients()
        self.finish_gate(run)
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual({self.notice_recipient(notice) for notice in notices},
                         {"alpha-moved", "showrunner-moved"})

    def test_completed_gate_rerun_delivers_only_the_unsent_recipient(self) -> None:
        self.prepare_after_merge_gate(red=True)
        marker = self.state / "stop-before-showrunner-notice"
        marker.touch()
        checkpoint = self.checkpoint()
        first = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        self.release_after_merge_gate()
        self.wait_after_merge_gate_exit(run)
        self.assertEqual(self.after_merge_gate_record(run.head)["result"], "red")
        notices = self.urgent_notices()
        self.assertEqual([self.notice_recipient(notice) for notice in notices], ["alpha"])
        runs_before_delivery = self.after_merge_gate_runs()
        marker.unlink()
        repeated = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(repeated.process.returncode, 0, repeated.process.stdout + repeated.process.stderr)
        notices = self.urgent_notices()
        self.assertEqual(len(notices), 2, notices)
        self.assertEqual(sorted(self.notice_recipient(notice) for notice in notices), ["alpha", "showrunner"])
        self.assertEqual(self.after_merge_gate_runs(), runs_before_delivery, "delivery recovery must not rerun tests")

    def test_superseded_runner_cannot_replace_the_new_owner_or_send_a_result(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        replacement = self.after_merge_gate_record(run.head)
        replacement.update(tip=self.git("rev-parse", "HEAD^1"), pid=os.getpid(),
                           proc_start=sessions.process_start(os.getpid()))
        path = merge_checkpoint.checkpoint_step_record(self.checkout, run.head, "bump-gate")
        pending = path.with_suffix(".replacement")
        _ = pending.write_text(json.dumps(replacement))
        _ = pending.replace(path)
        self.finish_gate(run)
        self.assertEqual(self.after_merge_gate_record(run.head), replacement)
        self.assertEqual(self.urgent_notices(), [])
        self.assertIn("superseded", Path(cast(str, replacement["log"])).read_text().lower())

    def test_second_runner_cannot_claim_a_record_held_by_a_live_gate(self) -> None:
        self.prepare_after_merge_gate()
        checkpoint = self.checkpoint()
        result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        record = self.after_merge_gate_record(run.head)
        competing = self.launch_competing_after_merge_gate(run.head)
        self.wait_competing_after_merge_gate(competing)
        self.finish_gate(run)
        self.assertEqual(competing.wait(timeout=TEST_HANG_GUARD_SECS), 0)
        self.assertEqual(self.after_merge_gate_runs(), [run])
        final_record = self.after_merge_gate_record(run.head)
        self.assertEqual((final_record["pid"], final_record["proc_start"]),
                         (record["pid"], record["proc_start"]))
        self.assertEqual(len(self.urgent_notices()), 1)

    def test_known_flake_note_survives_clone_cleanup_in_the_production_log(self) -> None:
        self.prepare_after_merge_gate()
        (self.state / "gate-fail-once").touch()
        self.known_flakes = "`merge test 1`"
        self.production_doc()
        checkpoint = self.checkpoint()
        with forked_after_merge_gate():
            result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        run = self.wait_after_merge_gate_runs(1)[0]
        self.finish_gate(run)
        self.assertEqual(self.after_merge_gate_record(run.head)["result"], "green")
        self.assertIn("known flake merge test 1: red in batch, green alone", self.log.read_text())


class OrderRecoveryTests(GroupBatchFixture):
    @process_boundary
    def test_direct_batch_refuses_an_open_order_before_start(self) -> None:
        alpha = self.row("alpha", 2467)
        with (mock.patch.dict(os.environ, self.env), mock.patch.object(land_queue, "wake_merge_units"),
              mock.patch.object(staff, "caller_identity", return_value="fixture")):
            self.queue_rows(alpha)
            claim = land_queue.claim_group()
            assert claim is not None
            land_queue.order("alpha 2", land_queue.OrderKind.FIRST, "now", "test", STARTED)
            before = merge_group_record.load(claim.group_id)
            result = self.invoke(["--production", "example", "--batch", str(claim.batch)])
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("take-merge-first", result.stdout + result.stderr)
            self.assertEqual(merge_group_record.load(claim.group_id), before)

    def test_order_finishes_a_saved_test_return_with_its_receipt(self) -> None:
        alpha = self.row("alpha", 2467)
        beta = self.row("beta", 2468)
        with (mock.patch.dict(os.environ, self.env), mock.patch.object(land_queue, "send_merge_wake", return_value=True),
              mock.patch.object(staff, "caller_identity", return_value="fixture")):
            self.queue_rows(alpha, beta)
            claim = land_queue.claim_group()
            assert claim is not None
            group = merge_group_record.load(claim.group_id)
            command = merge_bisect.CommandId(".", ("test",))
            failure = frozenset({(command, "case")})
            gate = merge_bisect.GateResult("a" * 40, "b" * 40, (command,),
                {command: merge_bisect.Failed(frozenset({"case"}))})
            plan = merge_bisect.start((alpha.commit, beta.commit), {alpha.commit: frozenset(), beta.commit: frozenset()},
                                      self.start, frozenset(), gate, group_id=group.group_id)
            decision = merge_bisect.RowResult(beta.commit, merge_bisect.Outcome.SENT_BACK, frozenset({"case"}), evidence=failure)
            row = group.members[1].row
            entry = merge_group_record.ReturnEntry(row, beta.item, ("case",), "test.log", STARTED, receipt=beta.commit)
            _ = group.begin(merge_group_record.Step.RETURNING, row=row, returns=(entry,), plan=replace(plan, decided=(decision,)))
            land_queue.order("beta 2", land_queue.OrderKind.BYPASS, "now", "test", STARTED)
            with mock.patch.object(merge_checkpoint, "_group_land_receipt", side_effect=AssertionError):
                self.assertIn(beta.commit, land_queue.take_urgent())
            saved = merge_group_record.load(group.group_id)
            self.assertEqual(saved.returns, (entry,))
            self.assertEqual(saved.members[1].completion_receipt, beta.commit)
            self.assertEqual(saved.pending_rows, frozenset({group.members[0].row}))
            self.assertEqual(saved.step, merge_group_record.Step.PLANNING)

    def test_group_stops_for_a_failed_order_and_publishes_on_new_main(self) -> None:
        from scripts.agents.detached_run_record import read_detached_record
        from scripts.build_queue import scope_activity
        from scripts.lib.fork_test_support import ForkChildren
        from scripts.production import change_review, land_runs
        from scripts.production.cli_fixture import production_paths

        alpha = self.row("alpha", 2467)
        beta = self.row("beta", 2468)
        record = self.root / "group.json"
        with (mock.patch.dict(os.environ, self.env), production_paths(self.env),
              mock.patch.object(change_review, "lists_directory", return_value=self.review.parent),
              mock.patch.object(land_queue, "send_merge_wake", return_value=True),
              mock.patch.object(staff, "caller_identity", return_value="fixture"), ForkChildren() as children):
            self.queue_rows(alpha, beta)
            claim = land_queue.claim_group()
            assert claim is not None
            group_id = claim.group_id

            reader, writer = children.pipe()

            def pause_gate(_batch: object, _group: object) -> None:
                _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
                _ = os.write(writer, b"1")
                signal.pause()

            def run() -> int:
                with mock.patch.object(merge_checkpoint, "_run_group_gate", pause_gate):
                    return land_queue.run_claim(group_id)

            child = children.start(run, pass_fds=(writer,))
            with LauncherHangGuard("group reaches its gate").protect():
                ready = os.read(reader, 1)
            if not ready:
                result = child.result()
                self.fail(result.stdout + result.stderr)
            land, = land_runs.running_land_records()
            self.assertEqual(land["pid"], child.pid)
            _ = record.write_text(json.dumps(dict(run_id="group", status="running", session_dir=str(self.root),
                worker="fixture", staff_id="fixture", label="test", command=[], log="", started_at=1, pid=99999999,
                director_dir="", done_message_file="", command_group=child.pid, command_started=land["start"])))
            land_queue.order("beta 2", land_queue.OrderKind.FIRST, "now", "test", STARTED)
            with mock.patch.object(scope_activity, "environment_values", return_value={"UNIT_DETACHED_RECORD": str(record)}):
                try:
                    args = land_queue.take_urgent(land_queue.OrderKind.FIRST)
                except land_queue.Refusal as error:
                    self.assertRegex(str(error), "Cannot confirm|Another merge group")
                    args = ""
            self.assertEqual(read_detached_record(record).get("stop_reason"), "Merge first of beta 2")
            stopped = child.result()
            self.assertEqual(stopped.returncode, 1, stopped.stderr)
            words = shlex.split(args or land_queue.take_urgent(land_queue.OrderKind.FIRST))
            self.assertIn(beta.commit, words)
            with self.gate(lambda call: (1, "failed order") if "beta" in call.present else (0, "")):
                failed = self.invoke(words)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("merge test 1", failed.stdout + failed.stderr)
            self.assertFalse(land_queue.pending_urgents(), failed.stderr)
            main = self.push_main_change("new-main", "new base")
            recovery = land_queue.recover_group()
            assert recovery is not None
            self.assertEqual(recovery.group_id, group_id)
            with self.gate(lambda _: (0, "")):
                _ = land_queue.run_claim(group_id)
            tip = self.origin_tip("production")
            for commit in (alpha.commit, main):
                _ = self.git("merge-base", "--is-ancestor", commit, tip, cwd=self.origin)
            self.assertEqual(merge_group_record.load(group_id).step, merge_group_record.Step.DONE)

    def test_a_bypass_before_the_push_of_merge_first_publishes_only_its_own_change(self) -> None:
        alpha = self.row("alpha", 2467)
        beta = self.row("beta", 2468)
        with (mock.patch.dict(os.environ, self.env), mock.patch.object(land_queue, "send_merge_wake", return_value=True),
              mock.patch.object(staff, "caller_identity", return_value="fixture"),
              mock.patch.object(merge_checkpoint, "start_gate") as background, mock.patch.object(merge_checkpoint, "deliver_gate_result"),
              mock.patch.object(merge_checkpoint, "_notify_urgent_owner")):
            self.queue_rows(alpha, beta)
            land_queue.order("alpha 2", land_queue.OrderKind.FIRST, "now", "test", STARTED)
            first = shlex.split(land_queue.take_urgent(land_queue.OrderKind.FIRST))

            def order_a_bypass(_: object) -> tuple[int, str]:
                if "beta 2" in {row["label"] for row in cast(list[land_queue.LineItem], land_queue.read_items())}:
                    land_queue.order("beta 2", land_queue.OrderKind.BYPASS, "stop the group", "test", STARTED)
                return 0, ""

            with self.gate(order_a_bypass):
                stopped = self.invoke(first)
            output = stopped.stdout + stopped.stderr
            self.assertNotEqual(stopped.returncode, 0, output)
            self.assertIn("Merge first of alpha 2 stops for Bypass of beta 2.", output)
            self.assertIn("the change keeps its claim; send nothing", output)
            self.assertEqual(self.origin_tip("production"), self.start)
            bypass = self.invoke(shlex.split(land_queue.take_urgent()))
            self.assertEqual(bypass.returncode, 0, bypass.stdout + bypass.stderr)
            background.assert_called_once()
            published = self.origin_tip("production")
            _ = self.git("merge-base", "--is-ancestor", beta.commit, published, cwd=self.origin)
            self.assertNotIn(alpha.commit, self.git("rev-list", published, cwd=self.origin).split())
            with self.gate(lambda _: (0, "")):
                resumed = self.invoke(shlex.split(land_queue.take_urgent(land_queue.OrderKind.FIRST)))
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertIn(alpha.commit, self.git("rev-list", self.origin_tip("production"), cwd=self.origin).split())
            self.assertEqual(land_queue.pending_urgents(), [])


if __name__ == "__main__":
    _ = unittest.main()
