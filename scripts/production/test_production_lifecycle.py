"""Exercise production lifecycle steps in disposable git repositories."""

from __future__ import annotations

from scripts.production.staff_test_support import foreign_hostname

from scripts.agents import remote

from scripts.production.staff_test_support import fixture_member, fixture_runtime_id

import contextlib
import fcntl
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Generator, Mapping, Sequence
import unittest
from pathlib import Path
from typing import cast, final, override
from unittest import mock
from uuid import uuid4


from scripts.production import fake_unit_host
from scripts.copies import copies
from scripts.production import investigation
from scripts.production import change_review, merge_checkpoint, production_lifecycle, promotion as publication
from scripts.production.change_review_test_support import fixture_list_items, registered_fixture_image
from scripts.production.checkpoint_run_test_support import forked_publisher
from scripts.production import showrunners, worker as worker_command
from scripts.herdr import herdr, worker_panes
from scripts.agents import stop_resume, unit_retirement
from scripts.production import showrunner_tree
from scripts.production.fake_unit_host import HostedUnit


from scripts.production import log_backup, production_admission, production_doc, staff, unit_config, update_registration
from scripts.production import tidy_wrapped
from scripts.production.production_doc import Production, Refusal, read_production
from scripts.production.production_names import (
    BACKUP_CHECKOUT, LEGACY_COPIES, LIVE_DOCUMENT_SUFFIX,
    MERGE_CHECKOUT_FIELD,
)
from scripts.usage import agents_log
from scripts.production.staff_test_support import StaffTestCase, unit_membership
from scripts.production.production_lifecycle_test_support import LifecycleFixture
from scripts.production.admission_test_support import finished_move_receipt, write_legacy_receipt
from scripts.production.merge_checkpoint_test_support import fixture_review_message, save_promotion_verdict
from scripts.production.cli_fixture import invoke_cli, production_paths
from scripts.lib import build_folders, conf, land_main, origin_deletion, output_sweep_request
from scripts.lib.atomic_file import prepared_replacement
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.socket_test_support import short_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.main_push_lock_test_support import publish_after_contender
from scripts.message import roster, session_records


def setUpModule() -> None:
    unittest.enterModuleContext(foreign_hostname())


class ProductionReaderTests(StaffTestCase):
    def test_reader_uses_the_staff_name_and_document_from_the_supplied_record(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        doc = self.root / "tool-based-ui-production.md"
        _ = doc.write_text("# Different title\n- **Merge branch:** main\n")
        row = fixture_member("showrunner", name="hana", doc=staff.LiveDoc(remote.local_machine(), doc))
        record = staff.snapshot()
        with mock.patch.object(staff, "snapshot", side_effect=AssertionError("second staff read")):
            production = read_production(row.name, record)
        self.assertEqual(production.name, row.name)
        self.assertEqual(production.doc, doc)
        self.assertEqual(production.checkout, self.root)
        with self.assertRaises(Refusal):
            _ = read_production("tool-based-ui", record)

    def test_reader_refuses_a_showrunner_without_a_document(self) -> None:
        row = fixture_member("showrunner", name="hana")
        with self.assertRaisesRegex(Refusal, "no production document"):
            _ = read_production(row.name, staff.snapshot())


@final
class LifecycleTests(LifecycleFixture):
    @classmethod
    @override
    def setUpClass(cls) -> None:
        directory = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        _ = cast(object, cls.enterClassContext(mock.patch.dict(os.environ, {
            **fixture_git_environment(directory), "GIT_CONFIG_SYSTEM": os.devnull,
        }, clear=True)))
        super().setUpClass()

    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        (self.state / "sessions").mkdir(exist_ok=True)

    @override
    def showrunner(self, production_name: str, *, live: bool = False) -> None:
        super().showrunner(production_name)
        if live:
            owner = next(row for row in staff.find(kind="showrunner") if row.name == production_name)
            pid = fake_unit_host.live_pid(self)
            self.write(self.state / "sessions" / f"{pid}.json", json.dumps({
                "pid": pid, "sessionId": owner.current_session, "name": f"{production_name}-name",
                "messagingSocketPath": str(self.root / f"{production_name}.sock"),
                "updatedAt": 1, "procStart": session_records.process_start(pid), "tmux": "", "formerNames": [],
            }))

    def test_wrap_preserves_each_units_standing_responsibilities_in_its_parked_file(self) -> None:
        runner, alpha, beta, child = self.staff_tree()
        original = unit_config.read(self.alpha)
        assert isinstance(original, unit_config.UnitConfig)
        expected = replace(original, responsibilities=("nightly", "build-check"))
        _ = unit_config.write(self.alpha, expected)
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with mock.patch.dict(os.environ, {"HOME": self.env["HOME"]}):
            parked = unit_config.read_parked(alpha.id)
        assert isinstance(parked, unit_config.UnitConfig)
        self.assertEqual(replace(parked, retired=unit_config.NoRetiredSession()), expected)
        self.assertIsNone(staff.by_id(alpha.id))
        self.assertIsNone(staff.by_id(beta.id))
        self.assertEqual(staff.by_id(runner.id), replace(runner, doc=staff.WrappedDoc(remote.local_machine(), self.doc)))
        self.assertEqual(staff.by_id(child.id), child)

    def enroll_document(self) -> tuple[Path, Path]:
        integration = self.root / "integration"
        legacy = self.doc.read_text()
        if self.git("branch", "--show-current") == "production":
            _ = self.git("switch", "main")
        _ = self.git("worktree", "add", "-B", "production", str(integration), "production"
                     if self.git("branch", "--list", "production") else "main")
        live = self.doc.with_name(self.doc.stem + LIVE_DOCUMENT_SUFFIX)
        self.write(live, legacy + f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n")
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as output:
            _ = output.write(f"\n/{live.relative_to(self.checkout).as_posix()}\n/{self.log.name}\n")
        with mock.patch.dict(os.environ, self.env):
            receipt = production_admission.admission_folder() / f"{self.owner_id()}.json"
        with finished_move_receipt(receipt, live) if receipt.exists() else contextlib.nullcontext():
            _ = staff.set_doc(self.owner_id(), staff.LiveDoc(remote.local_machine(), live))
        return live, integration

    def test_wrap_refuses_a_permanent_child_before_any_file_or_staff_change(self) -> None:
        runner, alpha, beta, child, permanent = self.permanent_staff_tree()
        before = self.doc.read_bytes(), self.staff.staff_file.read_bytes(), self.calls()
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("permanent child nightly: transfer it before wrapping", result.stdout)
        self.assertTrue(self.alpha.is_dir())
        self.assertTrue(self.beta.is_dir())
        self.assertEqual((self.doc.read_bytes(), self.staff.staff_file.read_bytes(), self.calls()), before)
        for row in (runner, alpha, beta, child, permanent):
            self.assertEqual(staff.by_id(row.id), row)

    def test_wrap_missing_config_refuses_before_parking_or_removing_any_unit(self) -> None:
        runner, alpha, beta, child = self.staff_tree()
        (self.beta / ".unit.toml").unlink()
        before = self.doc.read_bytes(), self.staff.staff_file.read_bytes()
        with mock.patch.object(unit_config, "park", side_effect=AssertionError("park before complete preparation")):
            result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(str(self.beta / ".unit.toml"), result.stdout)
        self.assertTrue(self.alpha.is_dir())
        self.assertTrue(self.beta.is_dir())
        self.assertEqual((self.doc.read_bytes(), self.staff.staff_file.read_bytes()), before)
        for row in (runner, alpha, beta, child):
            self.assertEqual(staff.by_id(row.id), row)

    def test_wrap_checks_duties_before_removing_any_worktree(self) -> None:
        runner, _, beta, _ = self.staff_tree()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        for holder in (beta, runner):
            with self.subTest(holder=holder.name):
                _ = staff.move_duty(duty, holder.id)
                record = staff.snapshot()
                member = record.by_id(holder.id)
                assert member is not None
                with self.assertRaises(staff.StaffRefused) as refusal:
                    _ = staff.hand_over_retirement_duties(record, member)
                before = self.doc.read_bytes(), self.staff.staff_file.read_bytes(), self.calls()
                with mock.patch.object(showrunners, "tell_others") as tell:
                    result = self.run_lifecycle("wrap", "--no-ci")
                tell.assert_not_called()
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"retire: held — {refusal.exception}", result.stdout)
                self.assertTrue(self.alpha.is_dir())
                self.assertTrue(self.beta.is_dir())
                self.assertEqual((self.doc.read_bytes(), self.staff.staff_file.read_bytes(), self.calls()), before)

    def test_wrap_checks_for_duties_assigned_during_ci_before_cleanup(self) -> None:
        _, _, beta, _ = self.staff_tree()

        def assign_duty(*_arguments: object) -> None:
            _ = staff.move_duty(staff.Duty.SCRATCH_FOLDER_CLEANER, beta.id)

        with (mock.patch.object(production_lifecycle, "ci_steps", side_effect=assign_duty),
              mock.patch.object(showrunners, "tell_others") as tell):
            result = self.run_lifecycle("wrap", "--no-ci")
        tell.assert_not_called()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(f"{beta.name} holds scratch-folder-cleaner.", result.stdout)
        self.assertTrue(self.alpha.is_dir())
        self.assertTrue(self.beta.is_dir())

    def test_open_excludes_the_log_once_and_rerun_keeps_the_shared_exclude_file(self) -> None:
        result = self.run_lifecycle("open", "--no-ci", "--session", "test-showrunner")
        self.assert_step(result, "ok")
        exclude = self.checkout / self.git("rev-parse", "--git-common-dir") / "info/exclude"
        before = exclude.read_bytes(), exclude.stat().st_mtime_ns, self.log.read_bytes()
        self.assertEqual(exclude.read_text().splitlines().count("production.log"), 1)
        self.assertEqual(self.git("check-ignore", "production.log"), "production.log")
        self.assertEqual(self.git("ls-files", "production.log"), "")
        again = self.run_lifecycle("open", "--no-ci", "--session", "test-showrunner")
        self.assert_step(again, "ok")
        self.assertEqual((exclude.read_bytes(), exclude.stat().st_mtime_ns, self.log.read_bytes()), before)

    def test_open_refuses_a_log_negated_by_gitignore_without_publishing_it(self) -> None:
        self.write(self.checkout / ".gitignore", "!production.log\n")
        _ = self.git("add", ".gitignore")
        _ = self.git("commit", "-m", "Negate log exclusion")
        result = self.run_lifecycle("open", "--no-ci", "--session", "test-showrunner")
        self.assert_step(result, "failed")
        self.assertIn("production.log", result.stdout)
        self.assertFalse(self.log.exists())

    @override
    def setUp(self) -> None:
        super().setUp()
        self.env["GATE_TEST_HOST"] = remote.local_machine()
        _ = self.enterContext(mock.patch.object(showrunners, "NOTIFIER_STATE_DIR", self.state / "notifier"))
        _ = cast(object, self.enterContext(mock.patch.dict(
            os.environ, {"SHOWRUNNER_STATE_DIR": self.env["SHOWRUNNER_STATE_DIR"]})))
        with mock.patch.dict(os.environ, self.env):
            write_legacy_receipt(self.owner_id())

    @override
    def reports_to(self, child: str, parent: str) -> Path:
        if "example" in (child, parent):
            self.write(self.state / "notifier" / f"showrunner-{self.owner_id()}" / "conf",
                       f"TARGET=session:{self.owner_id()}\nCHECK=zsh /x/production_check.sh {self.owner_id()}\n")
        rows = {row.name: row for row in staff.find(kind="showrunner")}
        parent_name = parent
        child_name = child
        above = rows.get(parent_name)
        if above is None:
            above = fixture_member("showrunner", name=parent_name)
        below = rows.get(child_name)
        if below is None:
            _ = fixture_member("showrunner", name=child_name, parent=above.id)
        elif below.parent != staff.ReportsTo(above.id):
            _ = staff.move(below.id, staff.ReportsTo(above.id))
        return super().reports_to(child, parent)

    def test_wrap_child_check_follows_staff_parent_despite_stale_parent_file(self) -> None:
        self.merged_units()
        self.showrunner("kid", live=True)
        _ = self.reports_to("kid", "example")
        child = next(row for row in staff.find(kind="showrunner") if row.name == "kid")
        _ = staff.move(child.id, staff.StaffRoot())
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertEqual((self.state / "showrunner" / self.owner_id("kid") / "parent").read_text(), "example\n")

    def staff_tree(self) -> tuple[staff.StaffRow, staff.StaffRow, staff.StaffRow, staff.StaffRow]:
        self.merged_units()
        top = fixture_member("showrunner", name="top")
        runner = next(row for row in staff.find(kind="showrunner") if row.name == "example")
        runner = staff.move(runner.id, staff.ReportsTo(top.id))
        alpha = fixture_member("unit", name="alpha", parent=runner.id)
        beta = fixture_member("unit", name="beta", parent=runner.id)
        child = fixture_member("showrunner", name="kid", parent=runner.id)
        for production_name in ("top", "kid"):
            self.showrunner(production_name, live=production_name == "top")
        _ = self.reports_to("example", "top")
        _ = self.reports_to("kid", "example")
        published_child = staff.by_id(child.id)
        assert published_child is not None
        return runner, alpha, beta, published_child

    def finish_interrupted_wrap(self, retire_showrunner: bool) -> None:
        runner, alpha, beta, child = self.staff_tree()
        target = runner.id if retire_showrunner else alpha.id
        original_doc, original_retire = staff.set_doc, staff.retire_unit
        def interrupted_doc(staff_id: staff.StaffId, value: staff.LiveDoc | staff.WrappedDoc, *,
                            expected: staff.LiveDoc) -> staff.StaffRow:
            row = original_doc(staff_id, value, expected=expected)
            if staff_id == target:
                raise OSError("stopped after staff retirement")
            return row

        def interrupted_retirement(expected: staff.StaffRow, *, expected_workers: tuple[staff.StaffRow, ...]) -> None:
            self.assertEqual(staff.by_id(expected.id), expected)
            original_retire(expected, expected_workers=expected_workers)
            if expected.id == target:
                raise OSError("stopped after staff retirement")

        with mock.patch.object(staff, "set_doc" if retire_showrunner else "retire_unit",
                               side_effect=interrupted_doc if retire_showrunner else interrupted_retirement):
            first = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        self.assertTrue((self.state / "showrunner" / self.owner_id("example") / "wrap_release.json").exists())
        if not retire_showrunner:
            self.assertIsNone(staff.by_id(alpha.id))
        with (mock.patch.object(showrunner_tree, "edges_to_release", side_effect=AssertionError("capture read twice")),
              mock.patch.object(investigation, "open_review_investigations",
                                wraps=investigation.open_review_investigations) as reviews,
              mock.patch.object(copies, "remove_trees", wraps=copies.remove_trees) as remove_trees):
            result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for unit in (alpha, beta):
            reviews.assert_any_call(unit.id)
            remove_trees.assert_any_call(unit.id)
        self.assertEqual(staff.by_id(runner.id), replace(runner, doc=staff.WrappedDoc(remote.local_machine(), self.doc)))
        for row in (alpha, beta):
            assert isinstance(row.worktree, staff.PresentWorktree)
            self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(len(self.sent()), 1)
        data, document = self.staff.staff_file.read_bytes(), self.doc.read_bytes()
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.staff.staff_file.read_bytes(), self.doc.read_bytes()), (data, document))
        self.assertEqual(len(self.sent()), 1)

    def test_wrap_rerun(self) -> None:
        self.finish_interrupted_wrap(False)

    def test_wrap_resumes_after_checkout_removal_before_record_removal(self) -> None:
        _, alpha, beta, _ = self.staff_tree()
        with mock.patch.object(staff, "retire_unit", side_effect=OSError("stopped before staff retirement")):
            failed = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        self.assertIn("stopped before staff retirement", failed.stdout)
        self.assertFalse(self.alpha.exists())
        self.assertEqual(staff.by_id(alpha.id), alpha)
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(staff.by_id(alpha.id))
        self.assertIsNone(staff.by_id(beta.id))

    def test_wrap_rerun_after_showrunner_retirement_keeps_the_release_capture(self) -> None:
        self.finish_interrupted_wrap(True)

    def test_wrap_keeps_stopped_worker_rows(self) -> None:
        runner, alpha, beta, child = self.staff_tree()
        worker = fixture_member("worker", name="impl1", parent=alpha.id)
        with (mock.patch.object(stop_resume, "stop_unit_workers", return_value=[]) as stops,
              mock.patch.object(worker_panes, "observe", return_value=[worker_panes.StoppedWorker(worker, "pane", "terminal")])):
            result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(any(call.args[0] == alpha.id for call in stops.call_args_list))
        self.assertIn(worker.id, result.stdout)
        self.assertEqual(staff.by_id(alpha.id), alpha)
        self.assertEqual(staff.by_id(worker.id), worker)
        self.assertIsNone(staff.by_id(beta.id))
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(staff.snapshot().pending_retire, (alpha.id,))
        self.assertIn("wrapped", self.doc.read_text())
        second = fixture_member("worker", name="impl2", parent=alpha.id)
        _ = staff.retire(worker.id)
        self.assertEqual(staff.by_id(alpha.id), alpha)
        self.assertIn(alpha.id, staff.snapshot().pending_retire)
        with (mock.patch.object(showrunners, "SHOWRUNNER_STATE_DIR", self.state / "showrunner"),
              mock.patch.object(worker_panes, "worker_run", return_value=self.root / "run"),
              mock.patch.object(worker_panes, "worker_pass", return_value={"status": "completed"}),
              mock.patch.object(worker_command, "_retained_cancellation_before_end", return_value=worker_panes.CloseAllowed()),
              mock.patch.object(worker_panes, "close", return_value=worker_panes.ClosedWorker(second)),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(worker_command.end(alpha.id, staff.WorkerName.parse(second.name)), 0, errors.getvalue())
        self.assertIsNone(staff.by_id(second.id))
        self.assertNotIn(alpha.id, staff.snapshot().pending_retire, errors.getvalue())
        self.assertIsNone(staff.by_id(alpha.id))
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(staff.by_id(alpha.id))
        self.assertEqual(staff.by_id(runner.id), replace(runner, doc=staff.WrappedDoc(remote.local_machine(), self.doc)))
        self.assertEqual(staff.snapshot().pending_retire, ())

    def test_worker_end_keeps_a_blocked_retirement_visible(self) -> None:
        _, alpha, _, _ = self.staff_tree()
        worker = fixture_member("worker", name="impl1", parent=alpha.id)
        staff.defer_retire((alpha.id,))
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            _ = staff.retire(worker.id)
        self.assertIn("the worktree still exists", errors.getvalue())
        self.assertIsNone(staff.by_id(worker.id))
        self.assertEqual(staff.by_id(alpha.id), alpha)
        self.assertIn(alpha.id, staff.snapshot().pending_retire)
        with (mock.patch.object(worker_command, "list_all_workers", return_value=[]),
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(worker_command.main(["list", "--all-parents"]), 0)
        self.assertIn(f"alpha ({alpha.id}) still waits for retirement.", output.getvalue().splitlines())

    def test_worker_end_leaves_a_unit_without_deferred_retirement_alone(self) -> None:
        _, alpha, beta, _ = self.staff_tree()
        worker = fixture_member("worker", name="impl1", parent=alpha.id)
        staff.defer_retire((beta.id,))
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            _ = staff.retire(worker.id)
        self.assertNotIn("the worktree still exists", errors.getvalue())
        self.assertIsNone(staff.by_id(worker.id))
        self.assertEqual(staff.by_id(alpha.id), alpha)
        self.assertEqual(staff.snapshot().pending_retire, (beta.id,))

    def permanent_staff_tree(self) -> tuple[staff.StaffRow, staff.StaffRow, staff.StaffRow, staff.StaffRow, staff.StaffRow]:
        runner, alpha, beta, child = self.staff_tree()
        folder = self.root / "nightly"
        self.write(folder / ".unit.toml", 'plan = "permanent"\nresponsibilities = []\n')
        permanent = fixture_member("unit", name="nightly", parent=runner.id,
                                   worktree=staff.PresentWorktree(remote.local_machine(), folder))
        return runner, alpha, beta, child, permanent

    def test_permanent_wrap_keeps_every_row_and_edge_until_its_child_is_transferred(self) -> None:
        runner, alpha, beta, child, permanent = self.permanent_staff_tree()
        before = self.staff.staff_file.read_bytes(), self.doc.read_bytes()
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("permanent child nightly: transfer it before wrapping", result.stdout)
        for row in (runner, alpha, beta, child, permanent):
            self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual((self.staff.staff_file.read_bytes(), self.doc.read_bytes()), before)
        self.assertEqual(staff.snapshot().pending_retire, ())

    def test_permanent_wrap_rerun_stays_held_without_removing_units_or_recapturing_edges(self) -> None:
        runner, alpha, beta, child, permanent = self.permanent_staff_tree()
        before = self.staff.staff_file.read_bytes(), self.doc.read_bytes()
        for attempt in range(2):
            with self.subTest(attempt=attempt), mock.patch.object(showrunner_tree, "edges_to_release", side_effect=AssertionError("capture before permanent transfer")):
                result = self.run_lifecycle("wrap", "--no-ci")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("permanent child nightly", result.stdout)
            self.assertEqual((self.staff.staff_file.read_bytes(), self.doc.read_bytes()), before)
        for row in (runner, alpha, beta, child, permanent):
            self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.sent(), [])

    def test_wrap_release_retry_does_not_repeat_a_persisted_notice(self) -> None:
        self.assert_release_notice_retry(reported_failure=False)

    def test_wrap_release_keeps_failed_delivery_out_of_the_capture(self) -> None:
        self.assert_release_notice_retry(reported_failure=True)

    def test_wrap_uses_delivery_status_even_when_the_line_has_no_failure_prefix(self) -> None:
        _ = self.staff_tree()
        with (mock.patch.dict(os.environ, self.env),
              mock.patch.object(showrunners, "SHOWRUNNER_STATE_DIR", self.state / "showrunner"),
              mock.patch.object(showrunners, "tell_others",
                                return_value=showrunners.NoticeDelivery(("delivery unavailable",), failed=("top",))),
              contextlib.redirect_stdout(io.StringIO())):
            _ = production_lifecycle.capture_release("example")
            with self.assertRaisesRegex(production_lifecycle.LifecycleStop, "delivery unavailable"):
                production_lifecycle.release_edges("example")
            self.assertEqual(production_lifecycle.capture_release("example").told, ())

    def assert_release_notice_retry(self, *, reported_failure: bool, rename_during_delivery: bool = False) -> None:
        _ = self.staff_tree()
        child_id = self.owner_id("kid")
        parent_id = self.owner_id("top")
        child_name = "renamed-kid" if rename_during_delivery else "kid"
        for child in ("example", "kid"):
            (self.state / "showrunner" / self.owner_id(child) / "parent").unlink()
        calls: list[str] = []
        def tell(texts: dict[str, str], key: str) -> showrunners.NoticeDelivery:
            target, = texts
            self.assertEqual(key, f"showrunner-tree:{'example' if target == 'top' else target}")
            calls.append(target)
            if rename_during_delivery:
                if target == "top":
                    _ = staff.rename(child_id, child_name)
                    _ = staff.rename(parent_id, "renamed-top")
                else:
                    self.assertEqual(target, child_name)
                    self.assertEqual(texts[target], f"example wrapped; {child_name} keeps its recorded parent for history.")
            if target == child_name and calls.count(child_name) == 1:
                if reported_failure:
                    return showrunners.NoticeDelivery(("could not tell kid: unavailable",), failed=("kid",))
                raise OSError("second notice failed")
            return showrunners.NoticeDelivery((f"told {target}",))
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(
                showrunners, "SHOWRUNNER_STATE_DIR", self.state / "showrunner"), mock.patch.object(
                showrunners, "tell_others", side_effect=tell), contextlib.redirect_stdout(output):
            _ = production_lifecycle.capture_release("example")
            error = production_lifecycle.LifecycleStop if reported_failure else OSError
            reason = "could not tell kid: unavailable" if reported_failure else "second notice failed"
            with self.assertRaisesRegex(error, reason):
                production_lifecycle.release_edges("example")
            self.assertEqual(production_lifecycle.capture_release("example").told, (parent_id,))
            production_lifecycle.release_edges("example")
            production_lifecycle.release_edges("example")
        if rename_during_delivery:
            self.assertEqual(calls, ["top", child_name, child_name])
            self.assertIn("retained parent renamed-top; retained children renamed-kid", output.getvalue())
        else:
            self.assertEqual(calls, ["top", "kid", "kid"])
        self.assertFalse((self.state / "showrunner" / self.owner_id("example") / "parent").exists())
        self.assertFalse((self.state / "showrunner" / child_id / "parent").exists())

    def test_wrap_release_retries_with_the_name_changed_during_an_earlier_notice(self) -> None:
        self.assert_release_notice_retry(reported_failure=False, rename_during_delivery=True)

    def test_wrap_release_delivers_to_the_current_session_after_a_recipient_rename(self) -> None:
        _ = self.staff_tree()
        parent = staff.by_id(self.owner_id("top"))
        child_id = self.owner_id("kid")
        assert parent is not None
        with (mock.patch.dict(os.environ, self.env),
              production_paths(self.env),
              contextlib.redirect_stdout(io.StringIO())):
            captured = production_lifecycle.capture_release("example")
            self.assertEqual(captured.former_parent, showrunner_tree.ReportedTo(parent.id))
            self.assertEqual(captured.former_children, (child_id,))
            saved = self.state / "showrunner" / self.owner_id("example") / "wrap_release.json"
            self.assertEqual(json.loads(saved.read_text()), {
                "former_parent": parent.id, "former_children": [child_id], "told": [],
            })
            current = staff.native_id(fixture_runtime_id("wrap-recipient-after-account-move"))
            _ = staff.update_current_session(parent.current_session, current)
            _ = staff.rename(parent.id, "renamed-top")
            self.showrunner("renamed-top", live=True)
            _ = fixture_member("showrunner", name="top", runtime_id=fixture_runtime_id("replacement-wrap-parent"))

            production_lifecycle.release_edges("example")
            production_lifecycle.release_edges("example")

            self.assertEqual(production_lifecycle.capture_release("example").told, (parent.id, child_id))
        [sent] = self.sent()
        self.assertEqual(sent[sent.index("--to") + 1], f"staff:{parent.id}")
        self.assertEqual(sent[sent.index("--text") + 1],
                         "example wrapped; its recorded parent is retained for history.")
        self.assertEqual(json.loads(saved.read_text()), {
            "former_parent": parent.id, "former_children": [child_id], "told": [parent.id, child_id],
        })

    def test_in_process_cli_matches_process_output_and_status(self) -> None:
        for arguments in (("load", "--no-ci", "--resume"), ("wrap", "--no-ci"),
                          ("promote-main", "--no-ci", "--ci-green", "abc")):
            with self.subTest(arguments=arguments):
                process = self.run_lifecycle_process(*arguments)
                direct = self.run_lifecycle(*arguments)
                self.assertEqual((direct.returncode, direct.stdout, direct.stderr),
                                 (process.returncode, process.stdout, process.stderr))

    def test_load_reads_the_current_branch_after_a_branch_change(self) -> None:
        self.running()
        _ = self.git("branch", "-m", "renamed-production")
        result = self.run_lifecycle("load", "--no-ci", "--resume")
        self.assert_step(result, "ok")
        self.assertIn("production doc read", result.stdout)

    def test_load_refuses_a_detached_showrunner_checkout(self) -> None:
        self.running()
        self.write(self.doc, self.doc.read_text().replace("- **Merge branch:** `production`\n", ""))
        _ = self.git("switch", "--detach")
        result = self.run_lifecycle("load", "--no-ci", "--resume")
        self.assert_step(result, "failed")
        self.assertIn(f"{self.checkout}: the Git checkout has a detached HEAD", result.stdout)

    def test_load_resume_reads_state_for_planned_production(self) -> None:
        common_dir = Path(self.git("rev-parse", "--git-common-dir"))
        with (self.checkout / common_dir / "info/exclude").open("a", encoding="utf-8") as output:
            _ = output.write("production.log\n")
        self.write(self.log, "# Production log — example\n\n### STATE\nNext: old next item\n")
        self.write(self.state / "showrunner" / self.owner_id() / "session" / "showrunner_state.json",
                   json.dumps({"next": ["merge alpha", "check beta"]}))

        ordinary = self.run_lifecycle("load", "--no-ci")
        self.assert_step(ordinary, "ok")
        self.assertNotIn("merge alpha", ordinary.stdout)
        resumed = self.run_lifecycle("load", "--no-ci", "--resume")
        self.assert_step(resumed, "ok")
        self.assertIn("state: ok — merge alpha; check beta", resumed.stdout)
        self.assertNotIn("old next item", resumed.stdout)
        self.assertIn("alpha: no code checkpoint", resumed.stdout)

    def test_load_copies_the_scratchpad_state_once_and_never_replaces_it(self) -> None:
        scratch = self.root / "scratch"
        self.write(scratch / "showrunner_state.json", '{"merges_held": ["old"]}\n')
        alpha_id = next(row.id for row in staff.find(kind="unit") if row.name == "alpha")
        self.write(scratch / "unit_status" / "decisions_seen", f"{alpha_id}|1\n")
        target = self.state / "showrunner" / self.owner_id() / "session"

        first = self.run_lifecycle("load", "--no-ci", "--scratch", str(scratch))
        self.assert_step(first, "ok")
        self.assertIn("copied unit_status, showrunner_state.json", first.stdout)
        self.assertEqual((target / "unit_status" / "decisions_seen").read_text(), f"{alpha_id}|1\n")

        self.write(target / "showrunner_state.json", '{"merges_held": ["new"]}\n')
        again = self.run_lifecycle("load", "--no-ci", "--scratch", str(scratch))
        self.assert_step(again, "ok")
        self.assertNotIn("copied", again.stdout)
        self.assertIn('"new"', (target / "showrunner_state.json").read_text())

    def record_checkpoint(self, worktree: Path, phase: str, commit: str) -> None:
        history = self.root / "history/runs/checkpoints.jsonl"
        history.parent.mkdir(parents=True, exist_ok=True)
        with history.open("a") as output:
            _ = output.write(json.dumps({"schema_version": 1, "event_type": "checkpoint", "phase_id": phase,
                                         "working_dir": str(worktree), "checkpoint_commit": commit}) + "\n")
        self.env["UNIT_HISTORY_DIR"] = str(history.parent.parent)

    def test_load_reports_code_checkpoints_after_a_parked_branch_is_deleted(self) -> None:
        Path(self.env["NOTIFIER_SESSIONS_DIR"]).mkdir(parents=True, exist_ok=True)
        self.running()
        alpha_tip, _ = self.side_commit(self.alpha, "alpha-branch", "alpha", "2")
        beta_tip, _ = self.side_commit(self.beta, "beta-branch", "beta", "1")
        _ = self.side_commit(self.alpha, "alpha-branch", "alpha", "2", shrink=True)
        self.record_checkpoint(self.alpha, "2", alpha_tip)
        self.record_checkpoint(self.beta, "1", beta_tip)
        self.park_fixture_unit("alpha", self.alpha, "alpha-branch")
        _ = self.git("worktree", "remove", "--force", str(self.alpha))
        _ = self.git("branch", "-D", "alpha-branch")
        _ = (self.state / "live-alpha").touch()
        result = self.run_lifecycle("load", "--no-ci", "--resume")
        self.assert_step(result, "ok")
        self.assertIn("state: ok — no next list", result.stdout)
        self.assertIn("alpha", result.stdout)
        self.assertIn("beta", result.stdout)
        self.assertIn(f"alpha: phase 2 ({alpha_tip[:7]})", result.stdout)
        self.assertIn(f"beta: phase 1 ({beta_tip[:7]})", result.stdout)
        self.assertIn("session: ok — alpha: gone", result.stdout)
        self.assertIn("session: ok — beta: gone", result.stdout)

    def test_wrap_reports_recorded_phase_counts_and_last_checkpoints(self) -> None:
        self.merged_units()
        alpha_tip = self.git("rev-parse", "alpha-branch")
        self.record_checkpoint(self.alpha, "2", alpha_tip)
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertIn(f"alpha: 1 phases merged, last {alpha_tip[:7]}", result.stdout)
        self.assertIn("beta: no phases merged", result.stdout)

    def test_load_finds_each_unit_session_by_its_mark_whatever_it_is_called(self) -> None:
        self.running()
        beta = unit_membership("example", "beta")
        fake_unit_host.write(self.env, [
            HostedUnit("alpha", "w1:p1", {}),
            HostedUnit("renamed-since-launch", "w2:p1", {"CODEX_THREAD_ID": beta.current_session}),
        ])
        pid = fake_unit_host.live_pid(self)
        address = Path(self.enterContext(short_socket_directory())) / "beta.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(address))
        listener.listen(128)
        self.addCleanup(listener.close)
        from scripts.message import sessions

        records = Path(self.env["NOTIFIER_SESSIONS_DIR"])
        records.mkdir(parents=True, exist_ok=True)
        _ = (records / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "procStart": sessions.process_start(pid),
            "sessionId": beta.current_session, "name": "renamed-since-launch",
            "messagingSocketPath": str(address), "updatedAt": 1, "tmux": "", "formerNames": [],
        }))
        fake_unit_host.place_process(self.env, pid, "w2:p1", exec_shell=True)
        result = self.run_lifecycle("load", "--no-ci", "--resume")
        self.assert_step(result, "ok")
        self.assertIn("alpha: gone", result.stdout)
        self.assertIn("beta: renamed-since-launch live", result.stdout)

    def test_load_reports_unknown_for_unproved_and_unlisted_units(self) -> None:
        from scripts.production import session_staff, unit_lookup

        self.running()
        production = read_production("example")
        pane = unit_lookup.LabeledSession("alpha", unit_lookup.ClaudeUnknown("owner unreadable"),
            unit_lookup.Place("agents", "w1:p1"), identity=session_staff.UnprovedPaneIdentity())
        every = unit_lookup.LabeledProductions({"example": {"alpha": pane}}, unreadable_pane_lists=(
            session_staff.UnreadablePaneList("agents", "pane list denied"),))
        output = io.StringIO()
        with (mock.patch.object(unit_lookup, "every_labeled_session", return_value=every),
              mock.patch.dict(os.environ, self.env),
              contextlib.redirect_stdout(output)):
            production_lifecycle.load(production, [], True, None)
        self.assertIn("alpha: unknown", output.getvalue())
        self.assertIn("beta: unknown", output.getvalue())

    def test_open_holds_when_production_is_wrapped(self) -> None:
        self.running()
        self.production_doc("wrapped")
        before = self.git("rev-parse", "HEAD")
        result = self.run_lifecycle("open", "--no-ci", "--session", "test-showrunner")
        self.assert_step(result, "held")
        self.assertEqual(self.git("rev-parse", "HEAD"), before)

    def test_open_resumes_at_push_after_rejection(self) -> None:
        _ = self.git("switch", "-c", "production")
        reject = self.origin / "hooks/pre-receive"
        self.write(reject, "#!/bin/sh\nexit 1\n")
        reject.chmod(0o755)
        failed = self.run_lifecycle("open", "--no-ci", "--session", "test-showrunner")
        self.assert_step(failed, "failed")
        self.assertIn("push", failed.stdout.lower())
        first_tip = self.git("rev-parse", "HEAD")
        self.assertIn("running", self.doc.read_text())
        reject.unlink()
        retried = self.run_lifecycle("open", "--no-ci", "--session", "test-showrunner")
        self.assert_step(retried, "ok")
        self.assertEqual(self.git("rev-parse", "HEAD"), first_tip)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), first_tip)
        # The showrunner's name is written nowhere: open leaves no name in the doc.
        self.assertNotIn("test-showrunner", self.doc.read_text())
        self.assertTrue(self.log.read_text().startswith("# Production log — example"))
        common_dir = Path(self.git("rev-parse", "--git-common-dir"))
        self.assertIn("production.log", (self.checkout / common_dir / "info/exclude").read_text())

    def test_legacy_open_and_wrap_submit_sweeps_after_main_pushes(self) -> None:
        submitted: list[str] = []

        def record_submission(source: Path, merged: output_sweep_request.MergedCommits | output_sweep_request.UnknownMerge) -> None:
            self.assertEqual(source, self.checkout)
            del merged
            submitted.append(self.git("rev-parse", "refs/heads/main", cwd=self.origin))

        with mock.patch.object(output_sweep_request, "submit_merged_worktree_sweep", side_effect=record_submission):
            with self.subTest(action="open"):
                self.write(self.doc, self.doc.read_text().replace("`production`", "`main`"))
                _ = self.git("commit", "-am", "Use main for the fixture production")
                result = self.run_lifecycle("open", "--no-ci", "--session", "test-showrunner")
                self.assert_step(result, "ok")
                self.assertEqual(submitted, [self.git("rev-parse", "HEAD")])
                self.assertEqual(self.git("rev-parse", "--abbrev-ref", "@{upstream}"), "origin/main")
            with self.subTest(action="wrap"):
                submitted.clear()
                self.running()
                _ = self.git("switch", "main")
                _ = self.git("merge", "--ff-only", "production")
                self.write(self.doc, self.doc.read_text().replace("`production`", "`main`"))
                _ = self.git("commit", "-am", "Wrap a production that uses main")
                before_wrap = self.git("rev-parse", "HEAD")
                result = self.run_lifecycle("wrap", "--no-ci")
                self.assert_step(result, "ok")
                self.assertEqual(submitted, [before_wrap, self.git("rev-parse", "HEAD")])

    def test_open_needs_no_session_name(self) -> None:
        snapshot = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture"
        _ = shutil.copytree(self.root, snapshot)
        staff_bytes = self.staff.staff_file.read_bytes()

        def assert_registration_refused(name: str, checkout: Path) -> None:
            with mock.patch.object(agents_log, "append") as usage:
                denied = invoke_cli(update_registration, update_registration.main,
                    ["register", "--production", name], self.env, checkout, production_state=True)
                self.assert_step(denied, "failed")
                self.assertIn("this showrunner has no admission receipt. New productions require Merge checkout.", denied.stdout)
                usage.assert_not_called()

        for form in ("unlisted legacy", "legacy", "enrolled"):
            with self.subTest(form=form):
                if form != "unlisted legacy":
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(snapshot, self.root)
                    _ = self.staff.staff_file.write_bytes(staff_bytes)
                if form == "unlisted legacy":
                    new_doc = self.doc.with_name("new-production.md")
                    self.write(new_doc, "\n".join(line for line in self.doc.read_text().splitlines()
                                                  if not line.startswith("> **Status:")) + "\n")
                    newcomer = fixture_member("showrunner", name="new", doc=staff.LiveDoc(remote.local_machine(), new_doc))
                    _ = self.git("add", str(new_doc))
                    _ = self.git("commit", "-m", "Add a legacy document without a status")
                    assert_registration_refused(newcomer.name, self.checkout)
                    timer = self.state / "notifier" / f"showrunner-{newcomer.id}"
                    self.assertFalse(timer.exists())
                    self.write(timer / "conf", f"TARGET=session:{newcomer.id}\n")
                    self.write(new_doc, "> **Status: PRODUCTION — planned.**\n\n" + new_doc.read_text())
                    _ = self.git("add", str(new_doc))
                    _ = self.git("commit", "-m", "Add planned status to the unlisted production")
                    before = new_doc.read_bytes(), self.git("rev-parse", "HEAD"), self.calls()
                    assert_registration_refused(newcomer.name, self.checkout)
                    for arguments in (("load",), ("load", "--resume"), ("open",)):
                        result = self.run_lifecycle(arguments[0], *arguments[1:], "--production", newcomer.name)
                        self.assert_step(result, "failed")
                        self.assertIn("this showrunner has no admission receipt. New productions require Merge checkout.", result.stdout)
                    self.assertEqual((new_doc.read_bytes(), self.git("rev-parse", "HEAD"), self.calls()), before)
                    self.assertFalse((self.state / "showrunner/admission" / f"{newcomer.id}.json").exists())
                    continue
                if form == "legacy":
                    timer = self.state / "notifier" / f"showrunner-{self.owner_id()}"
                    saved = timer.rename(timer.with_name("saved-fixture-timer"))
                    result = self.run_lifecycle("open")
                    _ = saved.rename(timer)
                    self.assert_step(result, "ok")
                    self.assertIn("doc: ok — running", result.stdout)
                    continue
                receipt = self.state / "showrunner/admission" / f"{self.owner_id()}.json"
                receipt.unlink()
                live, integration = self.enroll_document()
                for name, folder in (("alpha", self.alpha), ("beta", self.beta)):
                    self.write(folder / ".unit.toml", f'plan = "docs/plans/{name}.md"\nresponsibilities = []\n')
                _ = self.git("rm", "docs/plans/alpha.md", cwd=integration)
                _ = self.git("commit", "-m", "Prepare an untracked unit plan", cwd=integration)
                self.write(integration / "docs/plans/alpha.md", "# Alpha plan\n")
                main = self.git("symbolic-ref", "HEAD"), self.git("rev-parse", "HEAD"), self.git("ls-files", "--stage")
                result = self.run_lifecycle("open")
                self.assert_step(result, "ok")
                self.assertIn("doc: ok — running", result.stdout)
                self.assertEqual(self.git("ls-files", "--", str(live), str(self.log)), "")
                self.assertEqual(self.git("symbolic-ref", "HEAD"), main[0])
                self.assertEqual(self.git("rev-parse", "HEAD"), main[1])
                self.assertEqual(self.git("ls-files", "--stage"), main[2])
                self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD", cwd=integration),
                                 "docs/plans/alpha.md")
                self.assertIn('"basis": "guard and document"', receipt.read_text())
                with mock.patch.object(agents_log, "append"):
                    registered = invoke_cli(update_registration, update_registration.main,
                        ["register", "--production", "example"], self.env, integration, production_state=True)
                self.assertEqual(registered.returncode, 0, registered.stdout + registered.stderr)
                self.assertIn("registered", registered.stdout)

    def test_legacy_production_keeps_its_original_receipt(self) -> None:
        with mock.patch.dict(os.environ, self.env):
            production = read_production("example")
            receipt = production_admission.admission_folder() / f"{production.owner.id}.json"
            original = receipt.read_bytes()
            self.assertIn(b'"basis": "rollout inventory"', original)
            production_admission.require_admission(production)
            self.assertEqual(receipt.read_bytes(), original)

    def test_legacy_production_without_a_receipt_refuses_registration_and_resume(self) -> None:
        receipt = self.state / "showrunner/admission" / f"{self.owner_id()}.json"
        receipt.unlink()
        with mock.patch.object(agents_log, "append"):
            registered = invoke_cli(update_registration, update_registration.main,
                ["register", "--production", "example"], self.env, self.checkout, production_state=True)
        resumed = self.run_lifecycle("load", "--resume")
        for result in (registered, resumed):
            self.assert_step(result, "failed")
            self.assertTrue(result.stdout.strip().endswith(
                "this showrunner has no admission receipt. New productions require Merge checkout."), result.stdout)
        self.assertFalse(receipt.exists())

    def test_open_reports_an_outside_plan_without_committing_it(self) -> None:
        _ = self.git("switch", "-c", "production")
        plan = self.root / "outside.md"
        self.write(plan, "# Outside plan\n")
        self.write(self.alpha / ".unit.toml", f'plan = "{plan}"\nresponsibilities = []\n')
        result = self.run_lifecycle("open")
        self.assert_step(result, "ok")
        self.assertEqual(sum(str(plan) in line for line in result.stdout.splitlines()), 1, result.stdout)
        self.assertEqual(self.git("show", "--pretty=format:", "--name-only", "HEAD"),
                         "docs/plans/example-production.md")

    def test_open_skips_missing_plan_then_commits_it_on_rerun(self) -> None:
        _ = self.git("rm", "--cached", "docs/plans/alpha.md")
        _ = self.git("rm", "docs/plans/beta.md")
        _ = self.git("commit", "-m", "prepare units before their plans")
        _ = self.git("switch", "-c", "production")
        alpha = (self.checkout / "docs/plans/alpha.md").read_text()
        for name, folder in (("alpha", self.alpha), ("beta", self.beta)):
            self.write(folder / ".unit.toml", f'plan = "docs/plans/{name}.md"\nresponsibilities = []\n')

        first = self.run_lifecycle("open")

        self.assert_step(first, "ok")
        missing_reports = [line for line in first.stdout.splitlines() if "no plan yet" in line]
        self.assertEqual(len(missing_reports), 1, first.stdout)
        self.assertIn("beta", missing_reports[0])
        self.assertIn("docs/plans/beta.md", missing_reports[0])
        self.assertFalse((self.checkout / "docs/plans/beta.md").exists())
        self.assertEqual(set(self.git("show", "--pretty=format:", "--name-only", "HEAD").splitlines()),
                         {"docs/plans/example-production.md", "docs/plans/alpha.md"})
        self.assertIn("**Status: PRODUCTION — running.**",
                      self.git("show", "HEAD:docs/plans/example-production.md"))
        self.assertEqual(self.git("show", "HEAD:docs/plans/alpha.md"), alpha.strip())
        self.assertEqual(self.git("log", "-1", "--format=%s"),
                         "production(example): plans for 2 units")
        first_tip = self.git("rev-parse", "HEAD")
        beta = "# Beta plan\n\n## Phases\n\n1. Write the unit.\n"
        self.write(self.checkout / "docs/plans/beta.md", beta)
        self.write(self.checkout / "unrelated.txt", "leave this out\n")

        second = self.run_lifecycle("open")

        self.assert_step(second, "ok")
        self.assertNotIn("no plan yet", second.stdout)
        self.assertNotEqual(self.git("rev-parse", "HEAD"), first_tip)
        self.assertEqual(self.git("show", "HEAD:docs/plans/beta.md"), beta.strip())
        self.assertEqual(self.git("show", "--pretty=format:", "--name-only", "HEAD"), "docs/plans/beta.md")
        self.assertEqual(self.git("log", "-1", "--format=%s"),
                         "production(example): plans for 2 units")
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin),
                         self.git("rev-parse", "HEAD"))

    def test_open_rerun_does_not_commit_plans_twice_and_writes_no_session_name(self) -> None:
        _ = self.git("switch", "-c", "production")
        first = self.run_lifecycle("open", "--session", "first-showrunner")
        self.assert_step(first, "ok")
        tip = self.git("rev-parse", "HEAD")
        second = self.run_lifecycle("open", "--session", "other-showrunner")
        self.assert_step(second, "ok")
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), tip)
        self.assertEqual(self.git("log", "--format=%s", "--grep=^production(example): plans for 2 units$", "production"),
                         "production(example): plans for 2 units")
        self.assertNotIn("first-showrunner", self.doc.read_text())
        self.assertNotIn("other-showrunner", self.doc.read_text())

    def test_open_running_with_committed_plans_skips_commit_and_push(self) -> None:
        self.running()
        tip = self.git("rev-parse", "HEAD")
        result = self.run_lifecycle("open", "--session", "other-showrunner")
        self.assert_step(result, "ok")
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), tip)
        self.assertNotIn("other-showrunner", self.doc.read_text())

    def test_promote_main_holds_when_origin_main_is_ahead(self) -> None:
        self.running()
        self.write(self.checkout / "merge-only.txt", "merge\n")
        _ = self.git("add", "merge-only.txt")
        _ = self.git("commit", "-m", "merge work")
        _ = self.git("push", "origin", "production")
        writer = self.root / "main-writer"
        _ = self.git("clone", "-b", "main", str(self.origin), str(writer), cwd=self.root)
        _ = self.git("config", "user.name", "Lifecycle Test", cwd=writer)
        _ = self.git("config", "user.email", "lifecycle@example.invalid", cwd=writer)
        self.write(writer / "main-only.txt", "main\n")
        _ = self.git("add", "main-only.txt", cwd=writer)
        _ = self.git("commit", "-m", "main moved", cwd=writer)
        _ = self.git("push", "origin", "main", cwd=writer)
        result = self.run_lifecycle("promote-main", "--no-ci")
        self.assert_step(result, "held")
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin),
                         self.git("rev-parse", "main", cwd=writer))

    def test_promote_main_fails_when_origin_rejects_main_push(self) -> None:
        self.running()
        self.write(self.checkout / "merge-only.txt", "merge\n")
        _ = self.git("add", "merge-only.txt")
        _ = self.git("commit", "-m", "merge work")
        _ = self.git("push", "origin", "production")
        reject = self.origin / "hooks/pre-receive"
        self.write(reject, "#!/bin/sh\nexit 1\n")
        reject.chmod(0o755)
        result = self.run_lifecycle("promote-main", "--no-ci")
        self.assert_step(result, "failed")
        self.assertIn("push", result.stdout.lower())

    def test_promote_main_requires_ci_and_smoke_evidence_on_same_tip(self) -> None:
        self.running()
        other = self.git("rev-parse", "HEAD")
        tip = self.merge_tip()
        main_before = self.git("rev-parse", "main", cwd=self.origin)

        no_ci_record = self.run_lifecycle("promote-main")
        self.assert_step(no_ci_record, "held")
        self.assertIn("ci: held", no_ci_record.stdout)
        green_without_smoke = self.run_lifecycle("promote-main", "--ci-green", tip)
        self.assert_step(green_without_smoke, "held")
        self.assertIn("smoke-launch: held", green_without_smoke.stdout)
        wrong_ci = self.run_lifecycle("promote-main", "--ci-green", other, "--smoke-passed", tip)
        self.assert_step(wrong_ci, "held")
        self.assertIn("ci: held", wrong_ci.stdout)
        self.assertIn(other, wrong_ci.stdout)
        self.assertIn(tip, wrong_ci.stdout)
        wrong_smoke = self.run_lifecycle("promote-main", "--ci-green", tip, "--smoke-passed", other)
        self.assert_step(wrong_smoke, "held")
        self.assertIn("smoke-launch: held", wrong_smoke.stdout)
        self.assertIn(other, wrong_smoke.stdout)
        self.assertIn(tip, wrong_smoke.stdout)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), main_before)
        self.assertEqual(self.git("rev-parse", "main"), main_before)

        incompatible = self.run_lifecycle("promote-main", "--no-ci", "--ci-green", tip)
        self.assert_step(incompatible, "failed")
        self.assertIn("input: failed — --no-ci excludes the verdict flags", incompatible.stdout)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), main_before)

        passed = self.run_lifecycle("promote-main", "--ci-green", tip, "--smoke-passed", tip[:9])
        self.assert_step(passed, "ok")
        self.assertIn("ci: ok", passed.stdout)
        self.assertIn("smoke-launch: ok", passed.stdout)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)

    def test_showrunner_instructions_explain_session_lifecycle(self) -> None:
        commands = Path(__file__).parents[2] / "commands"
        for name in ("showrunner/produce.md", "agents.md"):
            with self.subTest(command=name):
                text = (commands / name).read_text(encoding="utf-8")
                for command in ("agents stop", "agents resume", "agents move"):
                    self.assertIn(command, text)
                self.assertIn("--why", text)
                self.assertNotIn("<PauseForMove>", text)

        docs = commands.parent / "docs"
        restart = (docs / "as-built/shutdown-and-restart.md").read_text(encoding="utf-8")
        self.assertNotIn("Retired unit recovery holds both locks", restart)
        self.assertNotIn("Retired recovery removes a row", restart)
        production = (docs / "production_format.md").read_text(encoding="utf-8")
        self.assertIn("Removing a retired unit record also removes its worker rows.", production)

    def test_produce_names_live_ci_and_smoke_steps(self) -> None:
        command = Path(__file__).parents[2] / "commands/showrunner/produce.md"
        text = command.read_text(encoding="utf-8")
        section = text.split("<PromoteMain>", 1)[-1].split("</PromoteMain>", 1)[0]
        for phrase in ("smoke_launch.sh", "gh run view", "--ci-green <sha>", "--smoke-passed <sha>"):
            self.assertIn(phrase, section)

    def test_promote_main_retries_a_failed_review_after_the_push(self) -> None:
        self.running()
        listing = self.root / "change-review - example.md"
        links = self.root / "links"
        self.env.update(CHANGE_REVIEW_DIR=str(self.root), REVIEW_LINKS_ROOT=str(links),
                        UNIT_HISTORY_DIR=str(self.root / "history"), NEXT_STATE_DIR=str(self.root / "next"))
        fixture_list_items(self.env, 1)
        image = registered_fixture_image(links)
        self.write(self.doc, self.doc.read_text() + f"\n- **Change review:** `{listing}`\n")
        _ = self.git("add", str(self.doc))
        _ = self.git("commit", "-m", "Declare the review list")
        _ = self.git("commit", "--allow-empty", "-m", "Panel\n\nChange-Review-Item: L1\n"
                     + f"Change-Review: Panel | Read | Ready | image {image}", cwd=self.alpha)
        _, first = self.side_commit(self.alpha, "alpha-branch", "alpha", "one")
        _, second = self.side_commit(self.beta, "beta-branch", "beta", "two")
        config = self.root / "config/merge_checkpoint.conf"
        original = config.read_text()
        hook = self.checkout / ".claude/config/post_push.sh"
        self.write(hook, f'echo review_publication_timeout_seconds=invalid > "{config}"\n')
        _ = self.git("add", str(hook))
        tip = self.merge_tip()
        with (forked_publisher(),
              mock.patch.object(merge_checkpoint, "publish_review_after_promotion",
                                wraps=merge_checkpoint.publish_review_after_promotion) as publisher):
            failed = self.run_lifecycle("promote-main", "--no-ci")
            self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip, failed.stdout + failed.stderr)
            self.assertNotEqual(failed.returncode, 0, failed.stdout)
            self.assertIn(f"change review: failed — main moved to {tip}", failed.stdout)
            self.assertIn("Run the same command again to repeat the scan", failed.stdout)
            self.assertEqual(change_review.pending(listing), [])
            self.write(config, original)
            retry = self.run_lifecycle("promote-main", "--no-ci")
            self.assert_step(retry, "ok")
            self.assertIn("change review: ok", retry.stdout)
            self.assertEqual([row["Change"] for row in change_review.pending(listing)], ["Panel"], retry.stdout)
            self.assertEqual([call.kwargs["published"] for call in publisher.call_args_list], [[first, second], []])

    def test_promote_main_pushes_local_tip_when_only_origin_is_behind(self) -> None:
        self.running()
        _ = self.merge_tip()
        destination = self.promotion_checkout("installed")
        hook = destination / ".claude/config/post_push.sh"
        self.write(hook, 'test "$(git rev-parse HEAD)" = "$LANDED_SHA" || exit 9\n'
                   + 'common=$(git rev-parse --git-common-dir)\n'
                   + 'test ! -f "$common/hold-hook" || exit 9\n'
                   + 'printf "%s\\n" "$LANDED_SHA" >> "$common/hook-runs"\n')
        self.production_doc("running", promote=f"`{destination}`")
        _ = self.git("add", str(self.doc))
        _ = self.git("commit", "-m", "declare promotion")
        _ = self.git("push", "origin", "production")
        tip = self.git("rev-parse", "HEAD")
        _ = self.git("fetch", "origin", "production", cwd=destination)
        _ = self.git("merge", "--ff-only", tip, cwd=destination)
        first = self.run_lifecycle("promote-main", "--no-ci")
        self.assert_step(first, "ok")
        self.assertIn(f"{destination}: pushed {tip}", first.stdout)
        self.assertIn("post-push hook: done", first.stdout)
        self.assertEqual((destination / ".git/hook-runs").read_text().splitlines(), [tip])
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        reject = self.origin / "hooks/pre-receive"
        self.write(reject, "#!/bin/sh\nexit 1\n")
        reject.chmod(0o755)
        second = self.run_lifecycle("promote-main", "--no-ci")
        self.assert_step(second, "ok")
        self.assertIn(f"{destination}: already at {tip}", second.stdout)
        self.assertIn("post-push hook: skipped", second.stdout)
        self.assertEqual((destination / ".git/hook-runs").read_text().splitlines(), [tip])

        with self.subTest(holder="another process"):
            reject.unlink()
            self.write(self.checkout / "second.txt", "another promotion\n")
            _ = self.git("add", "second.txt")
            _ = self.git("commit", "-m", "another promotion")
            _ = self.git("push", "origin", "production")
            command = [sys.executable, str(Path(production_lifecycle.__file__)), "promote-main",
                       "--production", "example", "--no-ci"]
            _ = publish_after_contender(self, self.checkout, self.origin, command, self.env, cwd=self.checkout)
            self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), self.git("rev-parse", "HEAD"))

        for hook_state in ("done", "equal pending", "newer pending", "newer completion", "intervening fetch",
                           "suffix match"):
            with self.subTest(installed="newer integration commit", hook=hook_state):
                base = self.git("rev-parse", "HEAD", cwd=destination)
                earlier = self.git("commit-tree", "HEAD^{tree}", "-p", base, "-m", "Requested promotion")
                later = self.git("commit-tree", "HEAD^{tree}", "-p", earlier, "-m", "Newer integration commit")
                _ = self.git("push", "origin", f"{later}:refs/heads/production")
                _ = self.git("fetch", "origin", "production", cwd=destination)
                _ = self.git("merge", "--ff-only", later, cwd=destination)
                hold = destination / ".git/hold-hook"
                if hook_state != "done":
                    hold.touch()
                destinations = production_doc.PromoteTo((destination,), production_doc.NoMac())
                with (mock.patch.dict(os.environ, self.env, clear=True), production_paths(self.env),
                      contextlib.redirect_stdout(io.StringIO()) as output):
                    _ = save_promotion_verdict(Path(self.env["SHOWRUNNER_STATE_DIR"]), self.doc, earlier)
                    _ = merge_checkpoint.promote_targets(destinations, "production", earlier, source=self.checkout,
                                                         approval=publication.CollectedCi(self.doc),
                                                         label="fixture checkpoint", local_only=True)
                self.assertIn(f"{destination} main at {earlier}; local main remains at {later}", output.getvalue())
                self.assertEqual(self.git("rev-parse", "main", cwd=destination), later)
                self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), earlier)
                runs = destination / ".git/hook-runs"
                if hook_state == "done":
                    self.assertIn("post-push hook: done", output.getvalue())
                    self.assertEqual(runs.read_text().splitlines()[-1], earlier)
                    continue
                failure, = [line for line in output.getvalue().splitlines() if "rerun: " in line]
                self.assertIn("post-push hook: failed (exit 9)", failure)
                retry_command = failure.split("rerun: ", 1)[1]
                self.assertIn(f"LANDED_SHA={earlier}", retry_command)
                retry_env = self.env

                def retry() -> subprocess.CompletedProcess[str]:
                    return subprocess.run(["bash", "-c", retry_command], cwd=self.checkout, env=retry_env,
                                          capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

                if hook_state in ("equal pending", "suffix match"):
                    if hook_state == "suffix match":
                        _ = self.git("push", "origin", f"{later}:refs/heads/archive/refs/heads/main")
                    hold.unlink()
                    result = retry()
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("post-push hook: done", result.stdout)
                    self.assertEqual(runs.read_text().splitlines()[-1], earlier)
                    completed = runs.read_bytes()
                    result = retry()
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("post-push hook: skipped", result.stdout)
                    self.assertEqual(runs.read_bytes(), completed)
                    continue

                record = destination / ".git/post-push-completed"
                if hook_state in ("newer pending", "intervening fetch"):
                    with mock.patch.dict(os.environ, self.env, clear=True):
                        landed = land_main.land(destination, later)
                    self.assertIsInstance(landed.hook, land_main.HookFailed)
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), later)
                    refusal = f"origin/main has a newer publication {later}"
                else:
                    # Simulate the completion record left by a remote rewind.
                    _ = record.write_text(later + "\n", encoding="utf-8")
                    refusal = f"the hook completion record has a newer commit {later}"

                fetch_marker = self.root / "intervening-fetch" / "fetched"
                if hook_state == "intervening fetch":
                    real_git = shutil.which("git", path=self.env["PATH"])
                    if real_git is None:
                        self.fail("Git is missing from the fixture PATH")
                    shim = fetch_marker.with_name("git")
                    # Fetch the earlier commit in the checkout after each origin read: the ls-remote and any SHA fetch.
                    self.write(shim, '''#!/bin/sh
"$FIXTURE_GIT" "$@" || exit $?
[ "$1" = -C ] && [ "$2" = "$FIXTURE_DESTINATION" ] || exit 0
shift 2
while [ "$1" = -c ]; do shift 2; done
case "$1" in
ls-remote|fetch)
    "$FIXTURE_GIT" -C "$FIXTURE_DESTINATION" fetch --quiet origin "$FIXTURE_EARLIER" || exit $?
    touch "$FIXTURE_FETCH_MARKER"
    ;;
esac
''')
                    shim.chmod(0o755)
                    retry_env = {
                        **self.env, "PATH": str(shim.parent) + os.pathsep + self.env["PATH"],
                        "FIXTURE_GIT": real_git, "FIXTURE_DESTINATION": str(destination),
                        "FIXTURE_EARLIER": earlier, "FIXTURE_FETCH_MARKER": str(fetch_marker),
                    }
                hold.unlink()
                before = runs.read_bytes(), record.read_bytes()
                refused = retry()
                if hook_state == "intervening fetch":
                    self.assertTrue(fetch_marker.exists())
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), later)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn(refusal, refused.stderr)
                self.assertEqual((runs.read_bytes(), record.read_bytes()), before)

    def test_promote_main_holds_foreign_local_main_commit_without_push(self) -> None:
        self.running()
        _ = self.merge_tip()
        destination = self.promotion_checkout("installed")
        self.production_doc("running", promote=f"`{destination}`")
        _ = self.git("add", str(self.doc))
        _ = self.git("commit", "-m", "declare promotion")
        _ = self.git("push", "origin", "production")
        tip = self.git("rev-parse", "HEAD")
        _ = self.git("fetch", "origin", "production", cwd=destination)
        _ = self.git("merge", "--ff-only", tip, cwd=destination)
        self.write(destination / "foreign.txt", "foreign\n")
        _ = self.git("add", "foreign.txt", cwd=destination)
        _ = self.git("commit", "-m", "foreign main", cwd=destination)
        old_main = self.git("rev-parse", "main", cwd=self.origin)
        result = self.run_lifecycle("promote-main", "--no-ci")
        self.assert_step(result, "held")
        self.assertIn("has main commits outside the merge branch", result.stdout)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), old_main)

    def test_promote_main_does_nothing_for_the_mac_with_and_without_ci(self) -> None:
        # nate, Dec 11: the Mac's own 15 minute claude-sync job pulls main, so promotion runs no Mac step.
        self.running()
        _ = self.merge_tip()
        destination = self.promotion_checkout("installed")
        mac = self.root / "mac-installed"
        self.production_doc("running", promote=f"`{destination}`, mac `{mac}`")
        _ = self.git("add", str(self.doc))
        _ = self.git("commit", "-m", "declare promotion")
        _ = self.git("push", "origin", "production")
        tip = self.git("rev-parse", "HEAD")
        _ = (self.state / "mac-rc").write_text("255\n")
        for options in (("--ci-green", tip, "--smoke-passed", tip), ("--no-ci",)):
            _ = (self.state / "calls").write_text("")
            result = self.run_lifecycle("promote-main", *options)
            self.assert_step(result, "ok")
            self.assertNotIn(str(mac), result.stdout)
            self.assertEqual([line for line in self.calls().splitlines() if line.startswith("ssh ")], [])

    def test_promote_main_skips_ci_smoke_mac_and_repairs_behind_destination(self) -> None:
        self.running()
        self.write(self.checkout / "merge-only.txt", "merge\n")
        _ = self.git("add", "merge-only.txt")
        _ = self.git("commit", "-m", "merge work")
        _ = self.git("push", "origin", "production")
        tip = self.git("rev-parse", "HEAD")
        at_tip = self.root / "at-tip"
        behind = self.root / "behind"
        for path in (at_tip, behind):
            _ = self.git("clone", "-b", "main", str(self.origin), str(path), cwd=self.root)
            _ = self.git("config", "user.name", "Lifecycle Test", cwd=path)
            _ = self.git("config", "user.email", "lifecycle@example.invalid", cwd=path)
        _ = self.git("fetch", "origin", "production", cwd=at_tip)
        _ = self.git("merge", "--ff-only", tip, cwd=at_tip)
        self.production_doc("running", promote=f"`{at_tip}`, `{behind}`")
        _ = self.git("add", str(self.doc))
        _ = self.git("commit", "-m", "set promotion destinations")
        _ = self.git("push", "origin", "production")
        tip = self.git("rev-parse", "HEAD")
        _ = self.git("fetch", "origin", "production", cwd=at_tip)
        _ = self.git("merge", "--ff-only", tip, cwd=at_tip)
        result = self.run_lifecycle("promote-main", "--no-ci")
        self.assert_step(result, "ok")
        self.assert_no_ci_skips(result.stdout)
        self.assertIn(f"{at_tip}: pushed {tip}", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=behind), tip)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        calls = (self.state / "calls").read_text() if (self.state / "calls").exists() else ""
        self.assertNotIn("ssh ", calls)
        self.assertNotIn("gh ", calls)

    def test_wrap_holds_unapproved_close_out(self) -> None:
        self.running()
        self.production_doc("running", close_out="- When done, delete the cache")
        before = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "held")
        self.assertIn('When done, delete the cache is not recorded done', result.stdout)
        self.assertTrue(self.alpha.exists())
        self.assertIn("running", self.doc.read_text())
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), before)

        near = self.run_lifecycle("wrap", "--no-ci", "--close-out-done", "When done delete the cache")
        self.assert_step(near, "held")
        self.assertIn("When done, delete the cache", near.stdout)
        self.assertTrue(self.alpha.exists())

    def test_wrap_holds_planned_production(self) -> None:
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "held")
        self.assertIn("wrap: held", result.stdout)

    def test_wrap_refuses_unknown_child_liveness(self) -> None:
        partial = showrunners.ShowrunnerDiscovery([], (
            showrunners.ShowrunnerLookupFailure("kid", "kid session registry unreadable"),))
        with (mock.patch.object(showrunner_tree, "stored_children", return_value=["kid"]),
              mock.patch.object(showrunners, "registered_showrunners", return_value=partial)):
            with self.assertRaises(production_lifecycle.LifecycleStop) as stopped:
                _ = production_lifecycle.refuse_running_children("example", staff.snapshot())
        self.assertEqual(stopped.exception.step, "children")
        self.assertEqual(stopped.exception.state, "failed")
        self.assertEqual(str(stopped.exception), "kid session registry unreadable")

    def test_wrap_held_at_close_out_keeps_its_style_child_attached_and_untold(self) -> None:
        self.running()
        self.production_doc("running", close_out="- Delete the cache")
        self.showrunner("kid", live=True)
        child_doc = self.showrunner_doc("kid")
        self.write(child_doc, "# Production — kid\n\n- **Kind:** style\n")
        parent = self.reports_to("kid", "example")
        child = showrunners.Showrunner(
            name="kid", session="kid-name", socket=str(self.root / "kid.sock"),
            zone="America/New_York", doc=str(child_doc),
        )
        production = read_production("example")
        with (mock.patch.object(showrunner_tree, "stored_children", return_value=("kid",)),
              mock.patch.object(showrunners, "registered_showrunners", return_value=showrunners.ShowrunnerDiscovery([child])),
              mock.patch.object(staff, "move") as move,
              mock.patch.object(showrunners, "tell_others", return_value=showrunners.NoticeDelivery()) as tell,
              contextlib.redirect_stdout(io.StringIO())):
            with self.assertRaises(production_lifecycle.LifecycleStop) as stopped:
                _ = production_lifecycle.wrap(production, self.doc.read_text().splitlines(), True,
                                          production_lifecycle.VerdictMissing(),
                                          production_lifecycle.VerdictMissing(), ())
            move.assert_not_called()
            tell.assert_not_called()
        self.assertEqual(stopped.exception.step, "close-out")
        self.assertEqual(stopped.exception.state, "held")
        self.assertEqual(parent.read_text(), "example\n")
        self.assertEqual(self.sent(), [])
        self.assertIn("**Status: PRODUCTION — running.**", self.doc.read_text())

    def test_wrap_rejects_verdict_for_other_tip_before_retirement(self) -> None:
        self.running()
        other = self.git("rev-parse", "HEAD")
        _ = self.side_commit(self.alpha, "alpha-branch", "alpha", "1")
        _ = self.side_commit(self.beta, "beta-branch", "beta", "1")
        tip = self.git("rev-parse", "HEAD")
        origin_before = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        result = self.run_lifecycle("wrap", "--ci-green", other, "--smoke-passed", tip)
        self.assert_step(result, "held")
        self.assertIn("ci: held", result.stdout)
        self.assertTrue(self.alpha.exists())
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), origin_before)

        main_before = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        check_ci = production_lifecycle.ci_steps

        def advance_after_ci(production: Production, tip: str, no_ci: bool,
                             ci: production_lifecycle.CommitVerdict | production_lifecycle.VerdictMissing,
                             smoke: production_lifecycle.CommitVerdict | production_lifecycle.VerdictMissing) -> None:
            check_ci(production, tip, no_ci, ci, smoke)
            _ = self.git("commit", "--allow-empty", "-m", "Advance integration after CI")

        with (self.subTest(verdict="tip changes after CI"),
              mock.patch.object(production_lifecycle, "ci_steps", side_effect=advance_after_ci)):
            changed = self.run_lifecycle("wrap", "--ci-green", tip, "--smoke-passed", tip)
            self.assert_step(changed, "held")
            self.assertIn("tip changed", changed.stdout)
            self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), main_before)
            self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), origin_before)
            self.assertTrue(self.alpha.exists())

        incompatible = self.run_lifecycle("wrap", "--no-ci", "--smoke-passed", tip)
        self.assert_step(incompatible, "failed")
        self.assertIn("input: failed — --no-ci excludes the verdict flags", incompatible.stdout)

    def test_wrap_accepts_exact_close_out_completion(self) -> None:
        _ = self.local_unit_merges()
        item = "Archive records to safe location."
        self.production_doc("running", close_out=f"- {item}")
        _ = self.git("add", str(self.doc))
        _ = self.git("commit", "-m", "record close-out item")
        _ = self.git("push", "origin", "production")

        result = self.run_lifecycle("wrap", "--no-ci", "--close-out-done", item)
        self.assert_step(result, "ok")
        self.assertIn(f"close-out: ok — {item} (recorded done)", result.stdout)
        self.assertIn("wrapped", self.doc.read_text())

    def test_wrap_requires_merged_remote_branch_when_worktree_is_gone(self) -> None:
        self.running()
        _ = self.side_commit(self.beta, "beta-branch", "beta", "1")
        self.write(self.alpha / "unmerged.txt", "unmerged\n")
        _ = self.git("add", "unmerged.txt", cwd=self.alpha)
        _ = self.git("commit", "-m", "unmerged", cwd=self.alpha)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.alpha)
        self.park_fixture_unit("alpha", self.alpha, "alpha-branch")
        row = unit_membership("example", "alpha")
        _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), self.alpha, staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        _ = self.git("worktree", "remove", str(self.alpha))
        _ = self.git("branch", "-D", "alpha-branch")
        wrap_record = Path(self.env["SHOWRUNNER_STATE_DIR"]) / self.owner_id() / "wrap_units" / f"{row.id}.json"
        self.write(wrap_record, json.dumps({**production_lifecycle.wrap_branch_facts(row), "branch": "absent"}))
        before = self.staff.staff_file.read_bytes()
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "held")
        self.assertIn("alpha-branch", result.stdout)
        self.assertEqual(self.git("ls-remote", "--heads", "origin", "alpha-branch").split()[1],
                         "refs/heads/alpha-branch")
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertTrue(self.beta.is_dir())

        published = self.promotion_checkout("published-merge")
        _ = self.git("switch", "-c", "production", "origin/alpha-branch", cwd=published)
        _ = self.git("commit", "--allow-empty", "-m", "Publish the merge tip", cwd=published)
        _ = self.git("push", "origin", "production", cwd=published)
        target = self.git("rev-parse", "HEAD", cwd=published)
        object_check = subprocess.run(["git", "cat-file", "-e", target], cwd=self.checkout, env=self.env,
                                      capture_output=True, check=False)
        self.assertNotEqual(object_check.returncode, 0)
        removed = unit_membership("example", "alpha")
        owner = staff.snapshot().by_id(self.owner_id())
        assert owner is not None
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(tidy_wrapped, "STATE_DIR", self.state / "showrunner")):
            with self.subTest(local_merge="absent"):
                _ = self.git("switch", "--detach")
                _ = self.git("branch", "-D", "production")
                with self.assertRaisesRegex(ValueError, "the Git checkout has a detached HEAD"):
                    production_lifecycle.require_deferred_branch(removed.to_json(), owner.to_json())
                self.assertEqual(self.staff.staff_file.read_bytes(), before)

            with self.subTest(local_merge="behind"):
                _ = self.git("switch", "-c", "production")
                local_tip = self.git("rev-parse", "HEAD")
                self.assertNotEqual(local_tip, target)
                production_lifecycle.require_deferred_branch(removed.to_json(), owner.to_json())
                self.assertEqual(self.git("cat-file", "-t", target), "commit")
                self.assertEqual(self.git("rev-parse", "HEAD"), local_tip)
                self.assertEqual(self.staff.staff_file.read_bytes(), before)

    def test_wrap_preserves_new_origin_work_at_each_deletion_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "snapshot"
            self.save_case_state(snapshot)
            staff_bytes = self.staff.staff_file.read_bytes()
            for change in ("local ref appears", "before check", "before lookup", "stale lease", "timeout", "absent",
                           "incorrect old value provided", "reference does not exist", "other ref rejected"):
                with self.subTest(change=change):
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(snapshot, self.root)
                    _ = self.staff.staff_file.write_bytes(staff_bytes)
                    alpha, beta = self.local_unit_merges()
                    ref = "refs/heads/alpha-branch"
                    advanced = self.git("commit-tree", "main^{tree}", "-p", alpha, "-m", "Unmerged origin work", cwd=self.origin)
                    retire = production_lifecycle.retire_wrap_branch
                    git = origin_deletion._git  # pyright: ignore[reportPrivateUsage]
                    if change == "local ref appears":
                        self.park_fixture_unit("alpha", self.alpha, "alpha-branch")
                        _ = self.git("worktree", "remove", str(self.alpha))
                        _ = self.git("update-ref", "-d", ref, alpha)
                        _ = self.git("fetch", "--no-tags", "origin", advanced)
                    if change in ("incorrect old value provided", "reference does not exist"):
                        move = f"update-ref {ref} {advanced} {alpha}"
                        if change == "reference does not exist":
                            move = f"update-ref -d {ref} {alpha}"
                        hook = self.origin / "hooks/pre-receive"
                        self.write(hook, "\n".join((
                            "#!/bin/sh",
                            "while read -r old new ref; do",
                            f'  if [ "$ref" = "{ref}" ]; then',
                            f'    [ "$old" = "{alpha}" ] || exit 1',
                            f"    git {move} || exit 1",
                            "  fi",
                            "done",
                            "",
                        )))
                        hook.chmod(0o755)

                    def before_deletion(production: Production, unit: production_lifecycle.UnitRow,
                                        branch: production_lifecycle.RetirementBranch,
                                        origin: unit_retirement.RetirementOrigin) -> None:
                        if branch.name == "alpha-branch":
                            if change == "before lookup":
                                _ = self.git("update-ref", ref, advanced, alpha, cwd=self.origin)
                            elif change == "local ref appears":
                                self.assertEqual(self.git("for-each-ref", "--format=%(objectname)", ref), "")
                                _ = self.git("update-ref", ref, advanced)
                            elif change == "absent":
                                _ = self.git("update-ref", "-d", ref, alpha, cwd=self.origin)
                        retire(production, unit, branch, origin)

                    def at_push(repository: Path, timeout: float, *args: str,
                                stable_locale: bool = False) -> subprocess.CompletedProcess[str]:
                        if "--delete" in args and args[-1] == ref:
                            self.assertIn(f"--force-with-lease={ref}:{alpha}", args)
                            if change in ("stale lease", "timeout"):
                                _ = self.git("update-ref", ref, advanced, alpha, cwd=self.origin)
                            if change == "timeout":
                                raise subprocess.TimeoutExpired(args, timeout)
                            if change == "other ref rejected":
                                return subprocess.CompletedProcess(
                                    args, 1, "!\t:refs/heads/other\t[remote rejected] (incorrect old value provided)\n",
                                    f"remote: reference does not exist: {ref}\n")
                        return git(repository, timeout, *args, stable_locale=stable_locale)

                    if change == "before check":
                        _ = self.git("update-ref", ref, advanced, alpha, cwd=self.origin)
                    with (mock.patch.object(production_lifecycle, "retire_wrap_branch", side_effect=before_deletion),
                          mock.patch.object(origin_deletion, "_git", side_effect=at_push)):
                        result = self.run_lifecycle("wrap", "--no-ci")
                    origin_tip = self.git("ls-remote", "--heads", "origin", ref)
                    if change in ("absent", "reference does not exist"):
                        self.assert_step(result, "ok")
                        self.assertEqual(origin_tip, "")
                        self.assertFalse(self.alpha.exists())
                        self.assertFalse(self.beta.exists())
                        self.assertIn("PRODUCTION — wrapped", self.doc.read_text())
                        continue
                    remote_commit = alpha if change in ("local ref appears", "other ref rejected") else advanced
                    self.assertEqual(origin_tip, f"{remote_commit}\t{ref}")
                    self.assertEqual(self.git("rev-parse", ref), advanced if change == "local ref appears" else alpha)
                    self.assertEqual(self.git("ls-remote", "--heads", "origin", "beta-branch"),
                                     f"{beta}\trefs/heads/beta-branch")
                    self.assertTrue(self.beta.is_dir())
                    self.assertIn("PRODUCTION — running", self.doc.read_text())
                    if change == "timeout":
                        self.assert_step(result, "failed")
                        self.assertIn("retire: failed", result.stdout)
                        self.assertIn("timed out", result.stdout)
                    elif change == "other ref rejected":
                        self.assert_step(result, "failed")
                        self.assertIn("retire: failed", result.stdout)
                    else:
                        self.assert_step(result, "held")
                        if change == "before check":
                            self.assertTrue(self.alpha.is_dir())
                            self.assertIn(f"alpha-branch: work has not reached production (origin): {advanced}", result.stdout)
                        elif change == "local ref appears":
                            self.assertIn("alpha-branch: the local tip changed during wrap", result.stdout)
                        else:
                            self.assertIn("retirement is pending", result.stdout)
                            if change == "stale lease":
                                self.assertIn("stale info", result.stdout)
                            if change == "incorrect old value provided":
                                self.assertIn(change, result.stdout)

    def test_wrap_completes_when_origin_ref_disappears_during_push(self) -> None:
        alpha, _ = self.local_unit_merges()
        ref = "refs/heads/alpha-branch"
        suffix = f"refs/heads/archive/{ref}"
        _ = self.git("update-ref", suffix, alpha, cwd=self.origin)
        hook = self.origin / "hooks/pre-receive"
        self.write(hook, "\n".join((
            "#!/bin/sh",
            "while read -r old new ref; do",
            f'  if [ "$ref" = "{ref}" ]; then',
            f'    [ "$old" = "{alpha}" ] || exit 1',
            '    git update-ref -d "$ref" "$old" || exit 1',
            "  fi",
            "done",
            "",
        )))
        hook.chmod(0o755)

        result = self.run_lifecycle("wrap", "--no-ci")

        self.assert_step(result, "ok")
        self.assertEqual(self.git("ls-remote", "--heads", "origin", ref), f"{alpha}\t{suffix}")
        self.assertFalse(self.alpha.exists())
        self.assertIn("PRODUCTION — wrapped", self.doc.read_text())

    def test_wrap_keeps_unmerged_protected_ref_and_ignores_suffix_match(self) -> None:
        alpha, beta = self.local_unit_merges()
        ref = "refs/heads/alpha-branch"
        advanced = self.git("commit-tree", "main^{tree}", "-p", alpha, "-m", "Unmerged origin work", cwd=self.origin)
        _ = self.git("update-ref", ref, advanced, alpha, cwd=self.origin)
        suffix = "refs/heads/archive/refs/heads/beta-branch"
        _ = self.git("update-ref", suffix, beta, cwd=self.origin)
        _ = self.git("update-ref", "-d", "refs/heads/beta-branch", beta, cwd=self.origin)
        peer = self.root / "peer"
        _ = self.git("clone", "-qb", "alpha-branch", str(self.origin), str(peer), cwd=self.root)
        document = peer / "peer-production.md"
        self.write(document, "- **Merge branch:** alpha-branch\n")
        _ = fixture_member("showrunner", name="peer", doc=staff.LiveDoc(remote.local_machine(), document))

        result = self.run_lifecycle("wrap", "--no-ci")

        self.assert_step(result, "held")
        held = [line for line in result.stdout.splitlines() if line.startswith("retire: held")]
        self.assertEqual(held, [f"retire: held — alpha-branch: work has not reached production (origin): {advanced}"])
        self.assertTrue(self.alpha.is_dir())
        self.assertTrue(self.beta.is_dir())
        self.assertEqual(self.git("rev-parse", ref), alpha)
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), advanced)

        _ = self.git("merge", "--no-ff", "-s", "ours", "-m", "Merge the protected branch", advanced)
        result = self.run_lifecycle("wrap", "--no-ci")

        self.assert_step(result, "ok")
        self.assertIn("peer uses this production merge branch", result.stdout)
        self.assertFalse(self.alpha.exists())
        self.assertFalse(self.beta.exists())
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), advanced)
        self.assertEqual(self.git("ls-remote", "--heads", "origin", "refs/heads/beta-branch"), f"{beta}\t{suffix}")
        self.assertIn("PRODUCTION — wrapped", self.doc.read_text())

    def test_wrap_origin_fetch_preserves_refs_tags_and_fetch_head(self) -> None:
        self.running()
        alpha, _ = self.side_commit(self.alpha, "alpha-branch", "alpha", "1")
        ref = "refs/heads/alpha-branch"
        writer = self.promotion_checkout("main-writer")
        _ = self.git("switch", "alpha-branch", cwd=writer)
        self.write(writer / "extra.txt", "Only the unit has this work.\n")
        _ = self.git("add", "extra.txt", cwd=writer)
        _ = self.git("commit", "-m", "Unmerged origin work", cwd=writer)
        advanced = self.git("rev-parse", "HEAD", cwd=writer)
        _ = self.git("push", "origin", ref, cwd=writer)
        _ = self.git("tag", "new-origin-tag", advanced, cwd=self.origin)
        _ = self.git("tag", "local-tag", alpha)
        _ = self.git("update-ref", "refs/remotes/origin/old-unit", alpha)
        for key, value in (("fetch.prune", "true"), ("fetch.pruneTags", "true"), ("remote.origin.tagOpt", "--tags")):
            _ = self.git("config", key, value)
        bundle = self.root / "origin.bundle"
        _ = self.git("bundle", "create", str(bundle), ref, cwd=self.origin)
        _ = self.git("config", "fetch.bundleURI", bundle.as_uri())
        fetch_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
        original = b"preserve original fetch record\n"
        _ = fetch_head.write_bytes(original)
        refs = self.git("show-ref")
        production = read_production("example", staff.snapshot())
        row = unit_membership("example", "alpha")
        unit = unit_retirement.RetiringUnit(production, "alpha", self.alpha, "alpha-branch", row)
        settings = conf.read("production")
        with mock.patch.object(unit_retirement, "retirement_git", wraps=unit_retirement.retirement_git) as commands:
            state = production_lifecycle.retirement_branch_state(unit, settings, protect_origin=True)
        self.assertIs(state.state, production_lifecycle.BranchMergeState.UNMERGED)
        self.assertIn("origin/alpha-branch has work absent", state.reason)
        commands.assert_any_call(unit, "-c", "fetch.bundleURI=", "fetch", "--no-tags", "--no-prune",
                                 "--no-prune-tags", "--no-write-fetch-head", "--refmap=", "--no-recurse-submodules",
                                 "--no-auto-gc", "-q", "--", str(self.origin), advanced, settings=settings)
        self.assertEqual(self.git("cat-file", "-t", advanced), "commit")
        integration = self.git("rev-parse", "production")
        proof = production_lifecycle.WrapBranchProof(integration)
        held = production_lifecycle.retirement_branch_state(unit, settings, protect_origin=True, wrap_proof=proof)
        self.assertIs(held.state, production_lifecycle.BranchMergeState.UNMERGED)
        self.assertEqual(held.reason, f"alpha-branch: work has not reached production (origin): {advanced}")
        self.assertTrue(self.alpha.is_dir())
        self.assertEqual(self.git("rev-parse", ref, cwd=self.origin), advanced)
        published = self.git("commit-tree", f"{advanced}^{{tree}}", "-p", advanced, "-m", "Publish alpha", cwd=self.origin)
        _ = self.git("update-ref", "refs/heads/main", published, cwd=self.origin)
        for check in (proof, None):
            with self.subTest(wrap_proof=check):
                state = production_lifecycle.retirement_branch_state(unit, settings, protect_origin=True, wrap_proof=check)
                self.assertIs(state.state, production_lifecycle.BranchMergeState.MERGED, state.reason)
        main_unit = replace(unit, production=replace(production, merge_branch="main"))
        with self.subTest(target="local main behind origin"):
            local_main = production_lifecycle.WrapBranchProof(self.git("rev-parse", "refs/heads/main"))
            state = production_lifecycle.retirement_branch_state(main_unit, settings, wrap_proof=local_main)
            self.assertIs(state.state, production_lifecycle.BranchMergeState.MERGED, state.reason)
        _ = self.git("switch", "--detach", alpha, cwd=writer)
        _ = self.git("cherry-pick", "-x", advanced, cwd=writer)
        picked = self.git("rev-parse", "HEAD", cwd=writer)
        with self.subTest(target="main is the merge branch and changed the file after the cherry-pick"):
            self.write(writer / "extra.txt", "Later work on main.\n")
            _ = self.git("commit", "-am", "Update the published file", cwd=writer)
            _ = self.git("push", "--force", str(self.origin), "HEAD:refs/heads/main", cwd=writer)
            state = production_lifecycle.retirement_branch_state(main_unit, settings)
            self.assertIs(state.state, production_lifecycle.BranchMergeState.MERGED, state.reason)
        with self.subTest(target="main reverted the cherry-pick"):
            _ = self.git("switch", "--detach", picked, cwd=writer)
            _ = self.git("revert", "--no-edit", "HEAD", cwd=writer)
            _ = self.git("push", "--force", str(self.origin), "HEAD:refs/heads/main", cwd=writer)
            state = production_lifecycle.retirement_branch_state(unit, settings)
            self.assertIs(state.state, production_lifecycle.BranchMergeState.UNMERGED, state.reason)
        with self.subTest(target="unreadable main"):
            _ = self.git("tag", "-a", "not-main", "-m", "Invalid head", alpha, cwd=self.origin)
            tag = self.git("rev-parse", "refs/tags/not-main", cwd=self.origin)
            self.write(self.origin / "refs/heads/main", tag + "\n")
            state = production_lifecycle.retirement_branch_state(unit, settings)
            self.assertIs(state.state, production_lifecycle.BranchMergeState.UNMERGED, state.reason)
            self.assertIn("unmerged commits on alpha-branch", state.reason)
            self.assertIn(f"{tag} is not a readable commit", state.reason)
        self.assertEqual(self.git("show-ref"), refs)
        self.assertEqual(fetch_head.read_bytes(), original)

    def test_wrap_refuses_an_origin_main_ref_that_points_to_a_tag(self) -> None:
        self.running()
        alpha, _ = self.side_commit(self.alpha, "alpha-branch", "alpha", "1")
        _ = self.git("tag", "-a", "not-main", "-m", "A tag that points to alpha", alpha, cwd=self.origin)
        tag = self.git("rev-parse", "refs/tags/not-main", cwd=self.origin)
        self.write(self.origin / "refs/heads/main", tag + "\n")
        production = read_production("example", staff.snapshot())
        row = unit_membership("example", "alpha")
        unit = unit_retirement.RetiringUnit(production, "alpha", self.alpha, "alpha-branch", row)

        state = production_lifecycle.retirement_branch_state(
            unit, conf.read("production"), protect_origin=True, wrap_proof=production_lifecycle.WrapBranchProof())

        self.assertIs(state.state, production_lifecycle.BranchMergeState.UNKNOWN)
        self.assertIn(f"{tag} is not a readable commit", state.reason)
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch"), alpha)
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch", cwd=self.origin), alpha)

    def test_wrap_reports_already_retired_unit_with_no_branches(self) -> None:
        self.merged_units()
        self.park_fixture_unit("alpha", self.alpha, "alpha-branch")
        row = unit_membership("example", "alpha")
        _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), self.alpha, staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        _ = self.git("worktree", "remove", str(self.alpha))
        _ = self.git("branch", "-d", "alpha-branch")
        _ = self.git("push", "origin", "--delete", "alpha-branch")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertIn("alpha", result.stdout)
        self.assertIn("already retired", result.stdout)

    def test_wrap_keeps_an_origin_tip_that_advances_after_promotion(self) -> None:
        alpha, _ = self.local_unit_merges()
        remote_tip = self.git("commit-tree", f"{alpha}^{{tree}}", "-p", alpha, "-m", "Extra origin commit")
        capture = production_lifecycle.capture_release

        def advance_origin(name: str, *, record: staff.StaffSnapshot | None = None) -> showrunner_tree.WrapRelease:
            _ = self.git("push", "origin", f"{remote_tip}:refs/heads/alpha-branch")
            return capture(name, record=record)

        with mock.patch.object(production_lifecycle, "capture_release", side_effect=advance_origin):
            result = self.run_lifecycle("wrap", "--no-ci")

        self.assert_step(result, "held")
        self.assertIn(f"retire: held — alpha-branch: work has not reached main (origin): {remote_tip}", result.stdout)
        self.assertTrue(self.alpha.is_dir())
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch"), alpha)
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch", cwd=self.origin), remote_tip)

    def test_wrap_releases_reservation_from_unit_worktree_through_python_wrapper(self) -> None:
        self.merged_units()
        berth = self.root / "bin/cargo-berth"
        receipt = json.dumps({"verb": "release", "status": "integrated", "reservations": ["alpha-reservation"],
                              "payload": {"kind": "release", "data": {"reservation_id": "alpha-reservation",
                                          "status": "released", "disposition": {"kind": "integrated"}}}})
        self.write(berth, berth.read_text().replace('if [ "$1" = board ]; then',
                   f"""if [ "$1" = release ]; then echo '{receipt}'; fi
    if [ "$1" = board ]; then"""))
        scopes = [{"kind": "file", "path": "alpha.txt"}]
        alpha = {"reservation_id": "alpha-reservation", "target": "refs/heads/production",
                 "holder": {"worktree_root": str(self.alpha), "branch": "alpha-branch"},
                 "source": {"kind": "explicit"}, "scopes": scopes,
                 "merge_extent": {"status": "not_derived", "protection": scopes},
                 "lifecycle": "active", "edit_blocking_status": "blocking"}
        unrelated = {**alpha, "reservation_id": "other-reservation",
                     "holder": {"worktree_root": str(self.root / "other"), "branch": "other"}}
        empty: dict[str, object] = {"journal_position": {}, "entries": []}
        board: dict[str, object] = {"output_contract_version": 1, "verb": "board", "status": "ok",
                 "reservations": ["alpha-reservation", "other-reservation"],
                 "payload": {"kind": "board", "data": {
                     "targets": [{"reservations": [alpha, unrelated]}],
                     "ready_now": {"journal_position": {}, "entries": [alpha]},
                     "waiting": empty, "unresolved_overlaps": empty,
                     "unconstrained_reservations": empty, "resolved": empty}}}
        self.write(self.state / "reservations.json", json.dumps(board))
        self.write(self.state / "board-exit", "0")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertIn(f"cargo-berth release alpha-reservation --json cwd={self.alpha}", self.calls())
        self.assertEqual(self.calls().count("cargo-berth release alpha-reservation"), 1)
        self.assertNotIn("cargo-berth release other-reservation", self.calls())
        self.assertIn(f"cargo-berth board --json cwd={self.alpha}", self.calls())
        self.assertNotIn("retire: skipped", result.stdout)
        # Removing the update timer is the whole of forgetting a showrunner: no registry is rewritten.
        self.assertNotIn("showrunners.py", self.calls())

    def test_wrap_reports_an_unavailable_board_and_releases_nothing(self) -> None:
        self.merged_units()
        self.write(self.state / "reservations.json", json.dumps({
            "output_contract_version": 1, "verb": "board", "status": "ledger_unreadable",
            "message": "journal is unreadable", "payload": {"kind": "no_facts"}}))
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "failed")
        self.assertEqual(self.git("branch", "--show-current", cwd=self.alpha), "alpha-branch")
        self.assertIn("retire: failed — board unavailable (journal is unreadable)", result.stdout)
        self.assertNotIn("cargo-berth release", self.calls())

    def test_wrap_reports_an_empty_board_and_releases_nothing(self) -> None:
        self.merged_units()
        self.write(self.state / "reservations.json", "")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "failed")
        self.assertEqual(self.git("branch", "--show-current", cwd=self.alpha), "alpha-branch")
        self.assertIn("retire: failed — board unavailable (cargo-berth returned no board (exit 4))", result.stdout)
        self.assertNotIn("cargo-berth release", self.calls())

    def test_wrap_reports_a_malformed_board_and_releases_nothing(self) -> None:
        self.merged_units()
        self.write(self.state / "reservations.json", "{not-json")
        self.write(self.state / "board-exit", "0")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "failed")
        self.assertEqual(self.git("branch", "--show-current", cwd=self.alpha), "alpha-branch")
        self.assertIn("retire: failed — board unavailable (", result.stdout)
        self.assertNotIn("cargo-berth release", self.calls())

    def test_wrap_an_unconfigured_repository_releases_nothing_without_a_skip(self) -> None:
        self.merged_units()
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertIn("cargo-berth board --json", self.calls())
        self.assertNotIn("cargo-berth release", self.calls())
        self.assertNotIn("retire: skipped", result.stdout)

    def test_wrap_resumes_after_final_push_rejection_without_second_commit(self) -> None:
        self.merged_units()
        marker = self.root / "reject-production"
        marker.touch()
        hook = self.origin / "hooks/pre-receive"
        self.write(hook, '#!/bin/sh\nwhile read old new ref; do\n'
                   + f'  if [ "$ref" = "refs/heads/production" ] && [ -e "{marker}" ]; then exit 1; fi\n'
                   + 'done\nexit 0\n')
        hook.chmod(0o755)
        failed = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(failed, "failed")
        self.assertIn("wrapped", self.doc.read_text())
        wrapped_tip = self.git("rev-parse", "HEAD")
        self.assertNotEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), wrapped_tip)
        self.assertFalse(self.alpha.exists())
        retired_calls = self.calls()
        marker.unlink()
        retried = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(retried, "ok")
        self.assertIn("| Next |", retried.stdout)
        self.assertIn("by the earlier run |", retried.stdout)
        self.assertNotIn("(0 commits)", retried.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), wrapped_tip)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), wrapped_tip)
        self.assertEqual(self.git("log", "--format=%s", "--grep=^production(example): wrapped$", "production"),
                         "production(example): wrapped")
        self.assertEqual(self.calls(), retired_calls)
        calls_after = self.calls()
        already_pushed = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(already_pushed, "ok")
        self.assertIn("| Next |", already_pushed.stdout)
        self.assertEqual(self.calls(), calls_after)

    def test_wrap_fails_on_dirty_unit_worktree(self) -> None:
        self.running()
        self.write(self.alpha / "dirty.txt", "unsaved\n")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "failed")
        self.assertIn("alpha", result.stdout)
        self.assertTrue(self.alpha.exists())

    def test_wrap_retains_checkouts_and_rows_when_publication_is_held(self) -> None:
        self.merged_units()
        before = self.staff.staff_file.read_bytes()
        with mock.patch.object(build_folders, "hold_checkout_publication",
                               side_effect=BlockingIOError("publication name is held")) as hold:
            result = self.run_lifecycle("wrap", "--no-ci")
        hold.assert_called_once()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("publication name is held", result.stdout + result.stderr)
        self.assertTrue(self.alpha.is_dir())
        self.assertTrue(self.beta.is_dir())
        self.assertEqual(self.staff.staff_file.read_bytes(), before)

    def test_wrap_without_ci_retires_units_removes_notifier_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "snapshot"
            self.save_case_state(snapshot)
            staff_bytes = self.staff.staff_file.read_bytes()
            for landed in ("ancestor", "equal-patch", "separate-promotion", "enrolled", "protected local branch",
                           "protected origin ref", "legacy branch from HEAD", "document edit at replace",
                           "integration ref moves at promotion", "other unit branch", "branch in use"):
                with self.subTest(landed=landed):
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(snapshot, self.root)
                    _ = self.staff.staff_file.write_bytes(staff_bytes)
                    if landed != "equal-patch":
                        alpha, _ = self.local_unit_merges()
                    else:
                        self.running()
                        self.write(self.alpha / "alpha-1.txt", "alpha work\n")
                        _ = self.git("add", "alpha-1.txt", cwd=self.alpha)
                        _ = self.git("commit", "-m", fixture_review_message("alpha work"), cwd=self.alpha)
                        alpha = self.git("rev-parse", "HEAD", cwd=self.alpha)
                        _ = self.git("push", "origin", "alpha-branch", cwd=self.alpha)
                        _ = self.git("cherry-pick", "--no-commit", alpha)
                        _ = self.git("commit", "-m", "Copy alpha patch")
                        _ = self.side_commit(self.beta, "beta-branch", "beta", "1")
                    if landed in ("equal-patch", "other unit branch", "branch in use"):
                        _ = self.git("push", "origin", "production", "production:main")
                        if landed == "equal-patch":
                            self.assertEqual(self.git("cherry", "origin/main", alpha).split()[0], "-")
                            reason = "work has not reached production (local, origin)"
                        elif landed == "other unit branch":
                            peer = fixture_member("showrunner", name="peer")
                            _ = fixture_member("unit", name="peer-unit", parent=peer.id,
                                worktree=staff.RemovedWorktree(remote.local_machine(), self.root / "retired-peer",
                                                               staff.ParkedBranch("alpha-branch")))
                            reason = "peer-unit uses this unit branch"
                        else:
                            peer_tree = self.root / "peer-tree"
                            _ = self.git("worktree", "add", "--force", str(peer_tree), "alpha-branch")
                            reason = f"worktree {peer_tree} uses this branch"
                        before = self.staff.staff_file.read_bytes()
                        with mock.patch.object(unit_config, "park", side_effect=AssertionError("park retained unit")):
                            result = self.run_lifecycle("wrap", "--no-ci")
                        self.assert_step(result, "held")
                        kept = [line for line in result.stdout.splitlines() if line.startswith("retire: held")]
                        self.assertEqual(len(kept), 1)
                        self.assertIn(f"alpha-branch: {reason}", kept[0])
                        self.assertEqual(self.staff.staff_file.read_bytes(), before)
                        self.assertTrue(self.alpha.is_dir())
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch"), alpha)
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch", cwd=self.origin), alpha)
                        continue
                    if landed == "protected local branch":
                        _ = self.git("push", "origin", "production")
                        peer = self.root / "peer"
                        _ = self.git("worktree", "add", "--force", str(peer), "alpha-branch")
                        document = peer / "peer-production.md"
                        self.write(document, "# Peer production\n")
                        _ = fixture_member("showrunner", name="peer", doc=staff.LiveDoc(remote.local_machine(), document))
                        paths = (self.doc, self.log, self.staff.staff_file,
                                 self.alpha / ".unit.toml", self.beta / ".unit.toml")
                        before = tuple(path.read_bytes() for path in paths)
                        local_refs = self.git("show-ref")
                        origin_refs = self.git("show-ref", cwd=self.origin)
                        with mock.patch.object(unit_config, "park", side_effect=AssertionError("park protected unit")):
                            result = self.run_lifecycle("wrap", "--no-ci")
                        self.assert_step(result, "held")
                        self.assertIn("protected production branch alpha-branch", result.stdout)
                        self.assertEqual(tuple(path.read_bytes() for path in paths), before)
                        self.assertEqual(self.git("show-ref"), local_refs)
                        self.assertEqual(self.git("show-ref", cwd=self.origin), origin_refs)
                        continue
                    if landed == "protected origin ref":
                        peer = self.root / "peer"
                        _ = self.git("clone", "-qb", "alpha-branch", str(self.origin), str(peer), cwd=self.root)
                        document = peer / "peer-production.md"
                        self.write(document, "# Peer production\n")
                        _ = fixture_member("showrunner", name="peer", doc=staff.LiveDoc(remote.local_machine(), document))
                    if landed == "legacy branch from HEAD":
                        _ = self.doc.write_text(self.doc.read_text().replace("- **Merge branch:** `production`\n", ""))
                        _ = self.git("add", str(self.doc))
                        _ = self.git("commit", "-m", "Use the legacy checkout branch")
                    if landed in ("enrolled", "document edit at replace"):
                        _ = self.git("push", "origin", "production")
                        live, integration = self.enroll_document()
                        runner = staff.by_id(self.owner_id())
                        assert runner is not None
                        if landed == "document edit at replace":
                            edited = live.read_bytes() + b"\r\nOwner edit before replace.\r\n"

                            @contextlib.contextmanager
                            def edit_before_replace(path: Path, content: str | bytes, *, mode: int) -> Generator[Path]:
                                with prepared_replacement(path, content, mode=mode) as temporary:
                                    if path == live:
                                        _ = path.write_bytes(edited)
                                    yield temporary

                            with mock.patch.object(production_lifecycle, "prepared_replacement", side_effect=edit_before_replace):
                                result = self.run_lifecycle("wrap", "--no-ci")
                            self.assert_step(result, "held")
                            self.assertIn("document changed during wrap", result.stdout)
                            self.assertEqual(live.read_bytes(), edited)
                            self.assertEqual(staff.by_id(runner.id), runner)
                            continue
                        staging = self.root / "merge-staging"
                        _ = self.git("worktree", "add", "-b", "merge-staging", str(staging), "production")
                        _ = self.git("push", "origin", "merge-staging")
                        merge_unit = staff.ensure("unit", name="merges", parent=staff.ReportsTo(runner.id),
                                                  worktree=staff.PresentWorktree(remote.local_machine(), staging), unit_type="merge",
                                                  runtime_id=fixture_runtime_id("example-merges"))
                        with mock.patch.dict(os.environ, self.env):
                            _ = unit_config.write(staging, unit_config.UnitConfig(
                                unit_config.PlanFile(Path("docs/plans/alpha.md")), unit_config.NoAppPort(), ()))
                        refs = self.git("rev-parse", "production", "origin/production")
                        state = self.state / "showrunner"
                        old_log = state / runner.id / LEGACY_COPIES / "old-log.md"
                        self.write(old_log, "")
                        old_bytes = b"Legacy LOG\r\n"
                        _ = old_log.write_bytes(old_bytes)
                        backups = self.root / "backups"
                        repository = backups / runner.id / BACKUP_CHECKOUT
                        mirror = self.root / "mac-backup.git"
                        document_bytes, log_bytes = live.read_bytes(), self.log.read_bytes()

                        backup_mirror = log_backup.MacPeer(lambda _identity: log_backup.BackupMirror(str(mirror), lambda: None),
                                                           lambda ready: log_backup.MirrorSetup(frozenset(ready), {}),
                                                           lambda _identities: "fixture")

                        def run_backup_command(command: Sequence[str], *, timeout: float,
                                               env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                            self.assertIn(command[0], ("git", "du"))
                            return subprocess.run(command, env=env, timeout=timeout, capture_output=True,
                                                  text=True, check=False)

                        with (mock.patch.dict(os.environ, self.env),
                              mock.patch.object(log_backup, "run_process_group", run_backup_command)):
                            # The Mac mirror is missing: the local backup is saved, and that failure alone sends no alert.
                            self.assertEqual(log_backup.backup_all(backups, state, staff.snapshot(), backup_mirror, 10), 0)
                        tip = self.git("rev-parse", "HEAD", cwd=repository)
                        self.assertFalse(mirror.exists())
                        edit = b"\r\nAdded during CI.\r\n"
                        check_ci = production_lifecycle.ci_steps

                        def append_during_ci(production: Production, tip: str, no_ci: bool,
                                             ci: production_lifecycle.CommitVerdict | production_lifecycle.VerdictMissing,
                                             smoke: production_lifecycle.CommitVerdict | production_lifecycle.VerdictMissing) -> None:
                            check_ci(production, tip, no_ci, ci, smoke)
                            with live.open("ab") as output:
                                _ = output.write(edit)

                        with mock.patch.object(production_lifecycle, "ci_steps", side_effect=append_during_ci):
                            result = self.run_lifecycle("wrap", "--no-ci")
                        self.assert_step(result, "ok")
                        self.assert_no_ci_skips(result.stdout)
                        self.assertEqual(live.read_bytes(), document_bytes.replace(
                            "**Status: PRODUCTION — running.**".encode(),
                            "**Status: PRODUCTION — wrapped.**".encode(), 1) + edit)
                        self.assertFalse(staging.exists())
                        self.assertIsNone(staff.by_id(merge_unit.id))
                        self.assertTrue(integration.is_dir())
                        self.assertEqual(self.git("rev-parse", "production", "origin/production"), refs)
                        self.assertEqual(staff.by_id(runner.id), replace(runner, doc=staff.WrappedDoc(remote.local_machine(), live)))
                        self.assertFalse(old_log.exists())
                        self.assertFalse((state / runner.id).exists())
                        _ = self.git("init", "--bare", "--initial-branch=main", str(mirror), cwd=self.root)
                        with (mock.patch.dict(os.environ, self.env),
                              mock.patch.object(log_backup, "run_process_group", run_backup_command)):
                            self.assertEqual(log_backup.backup_all(backups, state, staff.snapshot(), backup_mirror, 10), 0)
                        self.assertEqual(self.git("rev-parse", "HEAD", cwd=mirror), tip)
                        restored = self.root / "restored-backup"
                        _ = self.git("clone", "--quiet", str(mirror), str(restored), cwd=self.root)
                        self.assertEqual((restored / "document" / live.name).read_bytes(), document_bytes)
                        self.assertEqual((restored / "log" / self.log.name).read_bytes(), log_bytes)
                        self.assertEqual((backups / runner.id / LEGACY_COPIES / old_log.name).read_bytes(), old_bytes)
                        self.assertFalse(self.alpha.exists())
                        self.assertFalse(self.beta.exists())
                        continue
                    if landed in ("separate-promotion", "integration ref moves at promotion"):
                        destination = self.promotion_checkout("installed")
                        self.production_doc("running", promote=f"`{destination}`")
                        _ = self.git("add", str(self.doc))
                        _ = self.git("commit", "-m", "Declare promotion")
                        if landed == "integration ref moves at promotion":
                            verified = self.git("rev-parse", "HEAD")
                            later = self.git("commit-tree", "HEAD^{tree}", "-p", verified, "-m", "Later integration tip")
                            _ = self.git("fetch", str(self.checkout), later, cwd=destination)
                            _ = self.git("merge", "--ff-only", later, cwd=destination)
                            main = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
                            original_git = merge_checkpoint.git

                            def move_integration_after_check(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                                if checkout == self.checkout and args == (
                                        "fetch", "origin", "+refs/heads/production:refs/remotes/origin/production"):
                                    _ = self.git("update-ref", "refs/heads/production", later, verified)
                                    _ = self.git("push", "origin", "production")
                                return original_git(checkout, *args)

                            with mock.patch.object(production_lifecycle, "git", side_effect=move_integration_after_check):
                                result = self.run_lifecycle("wrap", "--ci-green", verified, "--smoke-passed", verified)
                            self.assert_step(result, "held")
                            self.assertIn("integration tip changed", result.stdout)
                            self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), main)
                            self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=destination), later)
                            self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), later)
                            self.assertTrue(self.alpha.exists())
                            self.assertTrue(self.beta.exists())
                            continue
                    _ = self.git("push", "origin", "production")
                    result = self.run_lifecycle("wrap", "--no-ci")
                    self.assert_step(result, "ok")
                    self.assert_no_ci_skips(result.stdout)
                    self.assertFalse(self.alpha.exists())
                    self.assertFalse(self.beta.exists())
                    refs = self.git("ls-remote", "--heads", "origin", "alpha-branch", "beta-branch")
                    if landed == "protected origin ref":
                        self.assertEqual(refs, f"{alpha}\trefs/heads/alpha-branch")
                        self.assertEqual(self.git("branch", "--list", "alpha-branch", "beta-branch"), "")
                        self.assertIn("retire: kept — refs/heads/alpha-branch on origin", result.stdout)
                    else:
                        self.assertEqual(refs, "")
                        self.assertEqual(self.git("branch", "--list", "alpha-branch", "beta-branch"), "")
                    if landed == "legacy branch from HEAD":
                        self.assertNotIn("- **Merge branch:**", self.doc.read_text())
                    self.assertIn("wrapped", self.doc.read_text())
                    for area in ("Units", "Merge branch", "CI", "Close-out", "Main", "Next"):
                        self.assertIn(f"| {area} |", result.stdout)
                    calls = (self.state / "calls").read_text()
                    self.assertIn("notifier.sh remove", calls)
                    self.assertNotIn("showrunners.py", calls)
                    self.assertNotIn("gh ", calls)
                    self.assertNotIn("ssh ", calls)
                    self.assertIn("tree: ok — no parent and no child showrunners", result.stdout)
                    self.assertEqual(self.sent(), [])

    def test_wrap_releases_only_the_free_worktree_pair(self) -> None:
        self.running()
        pairs: list[tuple[Path, Path]] = []
        for tree in (self.alpha, self.beta):
            _ = self.side_commit(tree, f"{tree.name}-branch", tree.name, "1")
            lease = tree.with_name(tree.name + ".lease.json")
            lock = tree.with_name(tree.name + ".lock")
            _ = lease.write_text("{}\n")
            lock.touch()
            pairs.append((lease, lock))
        _ = self.git("push", "origin", "production")
        (held_lease, held_lock), (free_lease, free_lock) = pairs

        with held_lock.open("r+") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            result = self.run_lifecycle("wrap", "--no-ci")

        self.assert_step(result, "ok")
        self.assertFalse(self.alpha.exists())
        self.assertFalse(self.beta.exists())
        self.assertEqual(held_lease.read_text(), "{}\n")
        self.assertTrue(held_lock.is_file())
        self.assertFalse(free_lease.exists())
        self.assertFalse(free_lock.exists())
        self.assertEqual(result.stderr.count("Worktree pair kept"), 1)
        self.assertEqual(self.git("ls-remote", "--heads", "origin", "alpha-branch", "beta-branch"), "")

    def move_fixture_document(self, destination: Path) -> None:
        owner = read_production(self.owner_id()).owner
        binding = staff.LiveDoc(remote.local_machine(), destination)
        with mock.patch.dict(os.environ, self.env):
            production_admission.prepare_document_rebind(owner, binding)
            _ = self.git("mv", str(self.doc), str(destination))
            _ = production_admission.complete_document_rebind(owner, binding)

    def test_wrap_moves_a_doc_out_of_productions_into_the_archive(self) -> None:
        _ = self.local_unit_merges()
        kept = self.checkout / "productions/example-production.md"
        kept.parent.mkdir()
        self.move_fixture_document(kept)
        _ = self.git("commit", "-m", "keep the doc in productions/")
        _ = self.git("push", "origin", "production")
        self.doc = kept

        runner = next(row for row in staff.find(kind="showrunner") if row.name == "example")
        self.write(self.state / "notifier" / f"showrunner-{self.owner_id()}" / "conf",
                   f"TARGET=session:{runner.current_session}\nCHECK=zsh /x/production_check.sh {kept}\n")

        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        relative = "archive/checkout/example/example-production.md"
        archived = self.checkout / relative
        self.assertIn(f"wrap: ok — moved the doc out of productions/ to {relative}", result.stdout)
        self.assertFalse(kept.exists())
        self.assertIn("wrapped", archived.read_text())
        self.assertEqual(self.git("status", "--short"), "")
        moved = self.git("show", "--name-status", "--format=%s", "HEAD")
        self.assertIn("production(example): wrapped", moved)
        self.assertIn(relative, moved)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/production"))

    def test_same_wrap_command_finishes_after_the_doc_was_moved(self) -> None:
        _ = self.local_unit_merges()
        kept = self.checkout / "productions/example-production.md"
        kept.parent.mkdir()
        self.move_fixture_document(kept)
        _ = self.git("commit", "-m", "keep the doc in productions/")
        _ = self.git("push", "origin", "production")
        self.doc = kept
        runner = next(row for row in staff.find(kind="showrunner") if row.name == "example")
        self.write(self.state / "notifier" / f"showrunner-{self.owner_id()}" / "conf",
                   f"TARGET=session:{runner.current_session}\nCHECK=zsh /x/production_check.sh {kept}\n")
        real_checked = production_lifecycle.checked

        def stop_at_commit(checkout: Path, step: str, *arguments: str) -> str:
            if step == "wrap" and arguments[:1] == ("add",):
                raise OSError("stopped after mv")
            return real_checked(checkout, step, *arguments)

        with mock.patch.object(production_lifecycle, "checked", stop_at_commit):
            stopped = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(stopped.returncode, 2, stopped.stdout)
        self.assertFalse(kept.exists())
        finished = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(finished, "ok")
        self.assertIn("| Next | close herdr sessions |", finished.stdout)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/production"))
        self.assertIn("wrapped", (self.checkout / "archive/checkout/example/example-production.md").read_text())

    def test_wrap_recovers_the_archive_move_before_staff_document_publication(self) -> None:
        _ = self.local_unit_merges()
        kept = self.checkout / "productions/different-production.md"
        kept.parent.mkdir()
        self.move_fixture_document(kept)
        _ = self.git("commit", "-m", "Move the production document")
        _ = self.git("push", "origin", "production")
        self.doc = kept
        runner = next(row for row in staff.find(kind="showrunner") if row.name == "example")
        self.write(self.state / "notifier" / f"showrunner-{self.owner_id()}" / "conf",
                   f"TARGET=session:{runner.current_session}\nCHECK=zsh /x/production_check.sh {kept}\n")
        real_checked = production_lifecycle.checked

        def stop_after_move(checkout: Path, step: str, *arguments: str) -> str:
            result = real_checked(checkout, step, *arguments)
            if step == "wrap" and arguments[:1] == ("mv",):
                raise OSError("Stopped before staff document publication")
            return result

        with mock.patch.object(production_lifecycle, "checked", stop_after_move):
            stopped = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(stopped.returncode, 2, stopped.stdout)
        self.assertFalse(kept.exists())
        retained = staff.by_id(runner.id)
        assert retained is not None
        self.assertEqual(retained.doc, staff.LiveDoc(remote.local_machine(), kept))
        with self.assertRaises(Refusal):
            _ = read_production("example")
        finished = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(finished, "ok")
        archived = self.checkout / "archive/checkout/example/different-production.md"
        wrapped = staff.by_id(runner.id)
        assert wrapped is not None
        self.assertEqual(wrapped.doc, staff.WrappedDoc(remote.local_machine(), archived))
        self.assertIn("wrapped", archived.read_text())
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/production"))

    def test_wrap_names_herdr_sessions_for_close_out(self) -> None:
        self.merged_units()
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertIn("| Next | close herdr sessions |", result.stdout)

    def test_wrap_preserves_staff_parents_and_tells_each_former_neighbor(self) -> None:
        self.merged_units()
        for production_name in ("top", "kid", "other"):
            self.showrunner(production_name, live=production_name == "top")
        _ = self.reports_to("example", "top")
        _ = self.reports_to("kid", "example")
        _ = self.reports_to("other", "top")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertRegex(result.stdout, r"(?m)^tree: ok — retained parent top; retained children kid; told top; "
                         + r"kid is not running: tell it when it starts$")
        [sent] = self.sent()
        self.assertEqual(sent[sent.index("--to") + 1], f"staff:{showrunners.owner_for('top').id}")
        self.assertEqual(sent[sent.index("--text") + 1], "example wrapped; its recorded parent is retained for history.")
        self.assertIn("wrapped", self.doc.read_text())

    def test_wrap_closes_document_owned_questions_after_its_timer_stops(self) -> None:
        self.merged_units()
        runner = next(row for row in staff.find(kind="showrunner") if row.name == "example")
        other_doc = self.doc.with_name("other-production.md")
        self.write(other_doc, "# Production — other\n")
        other = fixture_member("showrunner", name="other", doc=staff.LiveDoc(remote.local_machine(), other_doc))
        folder = self.root / "questions"
        self.write(self.doc, self.doc.read_text().replace(
            "## Close-out", f"- **Proposals:** `{folder}`\n\n## Close-out"))
        records: list[Path] = []
        for owner, title in ((runner, "Choose the layout"), (other, "Choose the release")):
            fields = {"since": "2026-10-06T08:00", "text": title,
                      "question": title + "?", "asked_by": owner.id}
            path = folder / f"question-{owner.id}.md"
            self.write(path, f"---\nrecord_type: question\ntags: [question]\nstatus: open\n"
                       + f"production_id: {owner.id}\nasked_by: {owner.id}\n"
                       + f"registration: {json.dumps(fields)}\n---\n# {title}\n")
            records.append(path)
        own, unrelated = records
        unrelated_before = unrelated.read_bytes(), unrelated.stat().st_mtime_ns
        _ = self.git("add", str(self.doc), str(other_doc))
        _ = self.git("commit", "-m", "Set the private question folder")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.state / "notifier" / f"showrunner-{self.owner_id()}").exists())
        self.assertIn("status: closed", own.read_text().splitlines())
        self.assertEqual((unrelated.read_bytes(), unrelated.stat().st_mtime_ns), unrelated_before)
        owner_after_wrap = staff.snapshot().by_doc(remote.local_machine(), self.doc)
        self.assertIsNotNone(owner_after_wrap)
        assert owner_after_wrap is not None
        self.assertEqual(owner_after_wrap.id, runner.id)

    def test_wrap_reuses_its_staff_context_for_question_cleanup(self) -> None:
        from scripts.production.update_registration import QuestionStaff

        with mock.patch.object(QuestionStaff, "read", side_effect=AssertionError("Reuse the wrap staff context")):
            self.test_wrap_closes_document_owned_questions_after_its_timer_stops()

    def test_wrap_deletes_its_own_state_files_and_keeps_other_productions(self) -> None:
        self.merged_units()
        state = self.state / "showrunner"
        owner = staff.snapshot().by_doc(remote.local_machine(), self.doc)
        assert owner is not None
        owner_id = owner.id
        own = (state / "footers-off" / owner_id,
               state / "outstanding" / f"{owner_id}.json", state / owner_id / "prompt.txt")
        other = (state / "footers-off/other", state / "outstanding/other.json", state / "other/prompt.txt")
        for path in (*own, *other):
            self.write(path, "[]\n")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "ok")
        self.assertRegex(result.stdout, rf"(?m)^tidy: ok — removed footers-off/{owner_id}, "
                         + rf"outstanding/{owner_id}\.lock, outstanding/{owner_id}\.json, {owner_id}/$")
        self.assertFalse(any(path.exists() for path in (*own, state / "outstanding" / f"{owner_id}.lock")))
        self.assertFalse((state / owner_id).exists())
        self.assertTrue(all(path.exists() for path in other))

    def test_wrap_holds_while_a_child_showrunner_runs(self) -> None:
        self.merged_units()
        self.showrunner("kid", live=True)
        self.showrunner("idle")
        kid = self.reports_to("kid", "example")
        idle = self.reports_to("idle", "example")
        result = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(result, "held")
        self.assertRegex(result.stdout, r"(?m)^children: held — kid still reports to example; wrap each first")
        self.assertNotIn("idle", result.stdout)
        self.assertTrue(kid.exists())
        self.assertTrue(idle.exists())
        self.assertTrue(self.alpha.exists())
        self.assertNotIn("notifier.sh", self.calls())
        self.assertIn("**Status: PRODUCTION — running.**", self.doc.read_text())

        self.write(self.showrunner_doc("kid"), "# Kid\n\n- **Kind:** product\n")
        explicit_product = self.run_lifecycle("wrap", "--no-ci")
        self.assert_step(explicit_product, "held")
        self.assertIn("children: held — kid still reports to example", explicit_product.stdout)
        self.assertTrue(kid.exists())
        self.assertEqual(self.sent(), [])

        codex_child = f"i1716-{uuid4().hex[:8]}-1-codex-child"
        self.showrunner(codex_child)
        owner = staff.by_id(self.owner_id(codex_child))
        assert owner is not None
        _ = staff.publish_owner(owner, owner.current_session, "codex", remote.local_machine(),
                                started_at=datetime.now(timezone.utc))
        membership = staff.snapshot()
        cases = ((herdr.LiveConversation("codex", (200,)), "kid still reports"),
                 (herdr.StoppedConversation(), "kid still reports"))
        for reach, reason in cases:
            with (self.subTest(reach=reach),
                  mock.patch.object(herdr, "read_conversation", return_value=reach),
                  self.assertRaises(production_lifecycle.LifecycleStop) as stopped):
                production_lifecycle.refuse_running_children("example", membership)
            self.assertEqual((stopped.exception.step, stopped.exception.state), ("children", "held"))
            self.assertTrue(str(stopped.exception).startswith(reason), str(stopped.exception))

        peer_child = f"i1716-{uuid4().hex[:8]}-1-claude-child"
        self.showrunner(peer_child)
        peer_owner = staff.by_id(self.owner_id(peer_child))
        assert peer_owner is not None
        peer_host = remote.other_machine()
        _ = staff.publish_owner(peer_owner, peer_owner.current_session, "claude", peer_host,
                                started_at=datetime.now(timezone.utc))
        membership = staff.snapshot()
        peer_entry = roster.RosterEntry(peer_host, "claude", "showrunner", peer_child, "idle",
            roster.Messageable(f"session:{peer_owner.current_session}"), str(self.root),
            roster.RunsProduction(peer_child), roster.NoDirector(), roster.NotAWorker(),
            session=roster.ClaudeSession(peer_owner.current_session))
        for entries in ([peer_entry], []):
            reason = "kid still reports"
            with (self.subTest(peer_entries=entries),
                  mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                  mock.patch.object(roster, "peer_roster", return_value=roster.Roster(entries, [])),
                  self.assertRaises(production_lifecycle.LifecycleStop) as stopped):
                production_lifecycle.refuse_running_children("example", membership)
            self.assertEqual((stopped.exception.step, stopped.exception.state), ("children", "held"))
            self.assertTrue(str(stopped.exception).startswith(reason), str(stopped.exception))

    def test_wrap_holds_while_a_child_showrunner_runs_on_codex(self) -> None:
        self.showrunner("kid")
        _ = self.reports_to("kid", "example")
        _ = staff.set_home(self.owner_id("kid"), staff.SessionHome(self.root / ".codex2"))
        membership = staff.snapshot()
        with (mock.patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (200,))),
              self.assertRaisesRegex(production_lifecycle.LifecycleStop, "kid still reports to example")):
            production_lifecycle.refuse_running_children("example", membership)
        with mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()):
            production_lifecycle.refuse_running_children("example", membership)

    def test_wrap_detaches_and_tells_a_style_child_without_retiring_its_work(self) -> None:
        self.merged_units()
        style = self.root / "checkout-style"
        unit = self.root / "checkout-style-names"
        _ = self.git("worktree", "add", "-b", "style/main", str(style), "main")
        _ = self.git("worktree", "add", "-b", "style-names", str(unit), "style/main")
        style_doc = style / "docs/kid-production.md"
        self.write(style_doc, "# Production — kid\n\n- **Kind:** style\n")
        plan = unit / "docs/style-production/names.md"
        pinned = unit / "docs/style-production/rules/names.md"
        ledger = self.state / "style/ledger.sqlite3"
        self.write(plan, "# Unit's own standing plan\n\n## Phases\n\n- active ticket\n")
        self.write(pinned, "# Pinned rule\n")
        self.write(ledger, "saved ledger and pending hand-offs\n")
        self.showrunner("kid", live=True)
        timer = self.state / "notifier" / f"showrunner-{self.owner_id('kid')}" / "conf"
        self.write(timer, f"TARGET=session:{self.owner_id("kid")}\nCHECK=zsh /x/production_check.sh {self.owner_id('kid')}\n")
        _ = staff.set_doc(self.owner_id("kid"), staff.LiveDoc(remote.local_machine(), style_doc))
        _ = self.reports_to("kid", "example")
        child_state = self.state / "showrunner" / self.owner_id("kid") / "prompt.txt"
        self.write(child_state, "standing work remains\n")
        preserved = {path: path.read_bytes() for path in (style_doc, plan, pinned, ledger, timer, child_state)}
        style_tip = self.git("rev-parse", "HEAD", cwd=style)
        unit_tip = self.git("rev-parse", "HEAD", cwd=unit)

        result = self.run_lifecycle("wrap", "--no-ci")

        self.assert_step(result, "ok")
        child = next(row for row in staff.find(kind="showrunner") if row.name == "kid")
        runner = next(row for row in staff.find(kind="showrunner") if row.name == "example")
        self.assertEqual(child.parent, staff.ReportsTo(runner.id))
        self.assertIsInstance(runner.doc, staff.WrappedDoc)
        self.assertIn("retained children kid", result.stdout)
        [sent] = self.sent()
        self.assertEqual(sent[sent.index("--to") + 1], f"staff:{child.id}")
        self.assertEqual(sent[sent.index("--text") + 1],
                         "example wrapped; kid keeps its recorded parent for history.")
        for path, content in preserved.items():
            self.assertEqual(path.read_bytes(), content, str(path))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=style), style_tip)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=unit), unit_tip)
        self.assertEqual(self.git("branch", "--show-current", cwd=style), "style/main")
        self.assertEqual(self.git("branch", "--show-current", cwd=unit), "style-names")
        self.assertIn("**Status: PRODUCTION — wrapped.**", self.doc.read_text())

    def test_wrap_archives_owned_phase_note_and_keeps_other_files(self) -> None:
        self.merged_units()
        owned = self.write_phase_note("alpha", "example", next(row.id for row in staff.find(kind="unit") if row.name == "alpha"))
        owned_bytes = owned.read_bytes()
        other = self.write_phase_note("other", "other", unit_membership("other", "alpha").id)
        other_bytes = other.read_bytes()
        handwritten = self.phase_table_vault / "showrunner" / "notes.md"
        self.write(handwritten, "kept by a person\n")

        result = self.run_lifecycle("wrap", "--no-ci")

        archived = (
            self.phase_table_vault.parent
            / "archive"
            / "showrunner"
            / "example"
            / "alpha.md"
        )
        self.assert_step(result, "ok")
        self.assertIn("phase-notes: ok — archived 1 phase note", result.stdout)
        self.assertFalse(owned.exists())
        self.assertEqual(archived.read_bytes(), owned_bytes)
        self.assertEqual(other.read_bytes(), other_bytes)
        self.assertEqual(handwritten.read_text(encoding="utf-8"), "kept by a person\n")

    def test_wrap_stays_running_when_phase_note_archive_fails(self) -> None:
        self.merged_units()
        alpha = unit_membership("example", "alpha")
        note = self.write_phase_note("alpha", "example", alpha.id)
        archive = self.phase_table_vault.parent / "archive"
        self.write(archive, "blocks the archive directory\n")

        result = self.run_lifecycle("wrap", "--no-ci")

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^phase-notes: failed — .+")
        self.assertIn("cannot archive phase note", result.stdout)
        self.assertTrue(note.is_file())
        self.assertIn("**Status: PRODUCTION — running.**", self.doc.read_text())
        self.assertNotIn("notifier.sh remove", self.calls())
        self.assertTrue((self.state / "notifier" / f"showrunner-{self.owner_id()}" / "conf").is_file())
        self.assertEqual(staff.by_id(alpha.id), alpha)
        self.assertFalse(self.alpha.exists())
        archive.unlink()

        result = self.run_lifecycle("wrap", "--no-ci")

        self.assert_step(result, "ok")
        self.assertIn("phase-notes: ok — archived 1 phase note", result.stdout)
        self.assertFalse(note.exists())
        self.assertIsNone(staff.by_id(alpha.id))


if __name__ == "__main__":
    _ = unittest.main()


class PermanentUnitTests(StaffTestCase):
    def test_wrap_neither_waits_on_nor_retires_a_permanent_unit(self) -> None:
        owner = fixture_member("showrunner", name="demo")
        for name, plan in (("alpha", "docs/plans/alpha.md"), ("nightly-review", "permanent")):
            _ = (self.root / name).mkdir()
            _ = (self.root / name / ".unit.toml").write_text(f'plan = "{plan}"\nresponsibilities = []\n')
            _ = fixture_member("unit", name=name, parent=owner.id,
                               worktree=staff.PresentWorktree(remote.local_machine(), self.root / name))
        with self.assertRaisesRegex(production_lifecycle.LifecycleStop, "permanent child nightly-review: transfer it before wrapping"):
            _ = production_lifecycle.units(owner, staff.snapshot())
