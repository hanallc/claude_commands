"""Real operation-lock contention with bounded flock waits."""
from __future__ import annotations

from pathlib import Path
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import cast

import io
import json
import os
import subprocess
import sys
import time
import fcntl
import math
from unittest import mock

from scripts.lib import file_lock
from scripts.production import staff
from scripts.agents import worker_lifecycle
from scripts.mac_test.mac_ssh_test_support import answer, hidden_exit_codes
from scripts.production.staff_test_support import CHECKOUT, StaffTestCase, fixture_member, fixture_runtime_id


class StaffOperationTests(StaffTestCase):
    def test_switch_owner_retries_lost_peer_replies_without_changing_the_generation_twice(self) -> None:
        parent = fixture_member("test_showrunner", name="i1716-gomez-2-parent")
        source = fixture_member("test_unit", name="i1716-gomez-2-owner", parent=parent.id)
        at = datetime.now(timezone.utc)
        source = staff.publish_owner(source, source.current_session, "claude", "natedev", started_at=at)
        original = staff.resolve_owner(staff.snapshot(), source.id)
        assert isinstance(original, staff.StaffOwner)
        accepted = staff.reserve_delivery(original, "fixture-accepted-work")
        pending = staff.reserve_delivery(original, "fixture-pending-work")
        assert isinstance(accepted, staff.DeliveryReservation)
        assert isinstance(pending, staff.DeliveryReservation)
        self.assertTrue(staff.start_delivery(accepted))
        self.assertTrue(staff.mark_delivery_proof(accepted, "accepted"))
        self.assertTrue(staff.confirm_delivery(accepted))
        self.assertTrue(staff.start_delivery(pending))
        target = staff.native_id(fixture_runtime_id("i1716-gomez-2-owner-codex"))
        proof = staff.NativeOwnerStart("codex", "mac", at + timedelta(seconds=1))
        home = staff.SessionHome(self.root / ".codex2")
        forward = cast(Callable[..., object], vars(staff)["_remote"])
        lost: set[str] = set()

        def lose_reply(arguments: list[str], *, input_text: str | None = None) -> object:
            result = forward(arguments, input_text=input_text)
            if arguments in (["owner-write", "fence-switch"], ["owner-write", "publish-switch"]):
                operation = arguments[1]
                if operation not in lost:
                    lost.add(operation)
                    raise OSError("Fixture lost the owner write reply.")
            return result

        with self.machine("mac"), mock.patch.object(staff, "_remote", side_effect=lose_reply):
            with self.assertRaisesRegex(OSError, "lost the owner write reply"):
                _ = staff.fence_switch_owner(source)
            with self.assertRaisesRegex(staff.StaffRefused, "active owner changed"):
                staff.require_current_owner(original)
            fenced = staff.fence_switch_owner(source)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), source.id), staff.OwnerFenced)
            with self.assertRaisesRegex(OSError, "lost the owner write reply"):
                _ = staff.publish_switch_owner(fenced, target, proof, home=home)
            published = staff.publish_switch_owner(fenced, target, proof, home=home)
            with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
                _ = staff.fence_switch_owner(source)
            with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
                _ = staff.publish_switch_owner(fenced, target, proof, home=staff.SessionHome(self.root / ".codex3"))

        self.assertEqual(staff.by_id(source.id), published)
        self.assertEqual((published.id, published.parent, published.home), (source.id, source.parent, home))
        self.assertEqual(published.ownership, staff.RecordedOwnership(original.generation + 1, "codex", "mac"))
        self.assertEqual(published.owner_receipts, (staff.OwnerReceipt(source.id, target, "codex", "mac", proof.started_at),))
        self.assertIsNone(staff.by_current_session(source.current_session))
        successor = staff.resolve_owner(staff.snapshot(), source.id)
        assert isinstance(successor, staff.StaffOwner)
        self.assertIsInstance(staff.reserve_delivery(successor, "fixture-accepted-work"), staff.DeliveryRecorded)
        self.assertIsInstance(staff.reserve_delivery(successor, "fixture-pending-work"), staff.DeliveryPending)

    def test_switch_rollback_publishes_the_original_native_id_with_a_new_generation(self) -> None:
        parent = fixture_member("test_showrunner", name="i1716-gomez-2-rollback-parent")
        source = fixture_member("test_unit", name="i1716-gomez-2-rollback-unit", parent=parent.id)
        at = datetime.now(timezone.utc)
        source = staff.publish_owner(source, source.current_session, "claude", "natedev", started_at=at)
        home = staff.SessionHome(self.root / ".claude3")
        proof = staff.NativeOwnerStart("claude", "natedev", at + timedelta(seconds=1))
        before = self.staff_file.read_bytes()
        with self.assertRaisesRegex(staff.StaffRefused, "source is not fenced"):
            _ = staff.publish_switch_owner(source, source.current_session, proof, home=home)
        self.assertEqual(self.staff_file.read_bytes(), before)

        fenced = staff.fence_switch_owner(source)
        restored = staff.publish_switch_owner(fenced, source.current_session, proof, home=home)
        self.assertEqual(staff.by_current_session(source.current_session), restored)
        self.assertEqual(restored.ownership, staff.RecordedOwnership(2, "claude", "natedev"))
        self.assertEqual(restored.owner_receipts, (
            staff.OwnerReceipt(source.id, source.current_session, "claude", "natedev", proof.started_at),
        ))

    def live_member(self, kind: staff.Kind) -> staff.StaffRow:
        """Publish one live fixture member with an account and an open run."""
        parent = fixture_member("showrunner", name=f"live-{kind}-parent").id if kind == "unit" else None
        row = fixture_member(kind, name=f"live-{kind}", parent=parent)
        _ = staff.set_run(row.id, staff.OpenRun(self.root / f"run-{kind}"))
        return staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))

    def fenced_live_member(self, kind: staff.Kind) -> staff.StaffRow:
        source = self.live_member(kind)
        return staff.fence_switch_owner(staff.record_switch_source(
            source, "claude", "natedev", started_at=datetime.now(timezone.utc)))

    def saved_row(self, row: staff.StaffRow) -> dict[str, object]:
        document = cast(dict[str, list[dict[str, object]]], json.loads(self.staff_file.read_text()))
        return next(fields for fields in document["rows"] if fields["id"] == row.id)

    def test_live_roles_repeat_each_switch_step_and_return_to_the_existing_route(self) -> None:
        at = datetime.now(timezone.utc)
        home = staff.SessionHome(self.root / ".codex2")
        kinds: tuple[staff.Kind, ...] = ("producer", "showrunner", "unit")
        for kind in kinds:
            with self.subTest(kind=kind):
                source = self.live_member(kind)
                target = staff.native_id(fixture_runtime_id(f"live-{kind}-codex"))
                proof = staff.NativeOwnerStart("codex", "natedev", at)
                recorded = staff.record_switch_source(source, "claude", "natedev", started_at=at)
                self.assertEqual(recorded, replace(source, ownership=staff.RecordedOwnership(1, "claude", "natedev")))
                self.assertEqual(staff.resolve_owner(staff.snapshot(), source.id), staff.LegacyOwner(recorded))
                for expected in (source, recorded):
                    self.assertEqual(staff.record_switch_source(expected, "claude", "natedev", started_at=at), recorded)

                fenced = staff.fence_switch_owner(recorded)
                self.assertEqual(staff.StaffRow.from_json(fenced.to_json()), fenced)
                self.assertEqual(staff.fence_switch_owner(recorded), fenced)
                self.assertIsInstance(staff.resolve_owner(staff.snapshot(), source.id), staff.OwnerFenced)

                published = staff.publish_switch_owner(fenced, target, proof, home=home)
                self.assertEqual(staff.publish_switch_owner(fenced, target, proof, home=home), published)
                self.assertEqual(published, replace(source, current_session=target, home=home,
                                                    ownership=staff.RecordedOwnership(2, "codex", "natedev")))
                self.assertEqual(staff.resolve_owner(staff.snapshot(), source.id), staff.LegacyOwner(published))

                ended = staff.end_live_switch(published)
                self.assertEqual(ended, replace(source, current_session=target, home=home))
                for expected in (published, ended):
                    self.assertEqual(staff.end_live_switch(expected), ended)
                self.assertFalse(set(staff.OWNERSHIP_FIELDS) & self.saved_row(source).keys())
                following = staff.native_id(fixture_runtime_id(f"live-{kind}-next"))
                self.assertEqual(staff.update_current_session(target, following), replace(ended, current_session=following))

    def test_live_switch_steps_refuse_a_changed_row_and_an_unproved_source(self) -> None:
        source = self.live_member("unit")
        at = datetime.now(timezone.utc)
        other = replace(source, current_session=staff.native_id(fixture_runtime_id("live-unit-other")))
        with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            _ = staff.record_switch_source(other, "claude", "natedev", started_at=at)
        with self.assertRaisesRegex(staff.StaffRefused, "no native owner proof"):
            _ = staff.fence_switch_owner(source)
        recorded = staff.record_switch_source(source, "claude", "natedev", started_at=at)
        with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            _ = staff.fence_switch_owner(replace(recorded, current_session=other.current_session))
        fenced = staff.fence_switch_owner(recorded)
        with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            _ = staff.publish_switch_owner(replace(fenced, home=staff.SessionHome(self.root / ".claude5")),
                                           other.current_session, staff.NativeOwnerStart("codex", "natedev", at),
                                           home=staff.SessionHome(self.root / ".codex2"))
        with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            _ = staff.end_live_switch(recorded)
        self.assertEqual(staff.by_id(source.id), fenced)
        worker = fixture_member("worker", name="live-worker", parent=source.id)
        document_worker = staff.set_worker_role(worker.id, staff.KnownWorkerRole("astra-reviewer"))
        with self.assertRaisesRegex(staff.StaffRefused, "outside the profile switch"):
            _ = staff.record_switch_source(document_worker, "claude", "natedev", started_at=at)

    def test_no_session_takes_a_fenced_live_owner(self) -> None:
        start = staff.NativeOwnerStart("claude", "natedev", datetime.now(timezone.utc))
        fenced = self.fenced_live_member("producer")
        intruder = staff.native_id(fixture_runtime_id("live-intruder"))
        folder = staff.PresentWorktree("natedev", self.root / "launch")
        attempts: tuple[Callable[[], object], ...] = (
            lambda: staff.update_current_session(fenced.current_session, intruder),
            lambda: staff.update_current_session(fenced.current_session, intruder, expected_owner=fenced, owner_start=start),
            lambda: staff.ensure("producer", name=fenced.name, runtime_id=intruder),
            lambda: staff.transfer_producer(fenced.id, intruder, staff.SessionHome(self.root / ".claude5"), folder),
            lambda: staff.record_switch_source(fenced, "claude", "natedev", started_at=start.started_at),
        )
        for number, attempt in enumerate(attempts):
            with self.subTest(attempt=number):
                with self.assertRaisesRegex(staff.StaffRefused, "owner (transfer is fenced|observation|changed)"):
                    _ = attempt()
                self.assertEqual(staff.by_id(fenced.id), fenced)

    def test_a_new_conversation_ends_the_recorded_form_before_the_fence(self) -> None:
        source = self.live_member("showrunner")
        recorded = staff.record_switch_source(source, "claude", "natedev", started_at=datetime.now(timezone.utc))
        following = staff.native_id(fixture_runtime_id("live-showrunner-clear"))
        moved = staff.update_current_session(source.current_session, following)
        self.assertEqual(moved, replace(source, current_session=following))
        with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            _ = staff.fence_switch_owner(recorded)

    def test_switch_writes_the_code_mode_mark_with_the_new_session(self) -> None:
        at = datetime.now(timezone.utc)
        home = staff.SessionHome(self.root / ".codex2")
        fenced = self.fenced_live_member("unit")
        proof = staff.NativeOwnerStart("codex", "natedev", at)
        with self.machine("mac"):
            marked = staff.publish_switch_owner(fenced, staff.native_id(fixture_runtime_id("live-unit-marked")), proof,
                                                home=home, code_mode=staff.CodeMode())
            self.assertEqual(marked.code_mode, staff.CodeMode())
            ended = staff.end_live_switch(marked)
            back = staff.fence_switch_owner(staff.record_switch_source(ended, "codex", "natedev", started_at=at))
            kept = staff.publish_switch_owner(back, fenced.current_session, proof, home=home)
            self.assertEqual(kept.code_mode, staff.CodeMode())
            cleared = staff.publish_switch_owner(staff.fence_switch_owner(kept), ended.current_session, proof,
                                                 home=home, code_mode=staff.NoCodeMode())
        self.assertEqual(cleared.code_mode, staff.NoCodeMode())
        self.assertEqual(staff.by_id(fenced.id), cleared)

    def test_a_test_row_keeps_its_recorded_form_at_the_end_of_a_switch(self) -> None:
        parent = fixture_member("test_showrunner", name="i1716-gomez-2-end-parent")
        source = fixture_member("test_unit", name="i1716-gomez-2-end-unit", parent=parent.id)
        at = datetime.now(timezone.utc)
        recorded = staff.record_switch_source(source, "claude", "natedev", started_at=at)
        self.assertEqual(recorded.ownership, staff.RecordedOwnership(1, "claude", "natedev"))
        before = self.staff_file.read_bytes()
        self.assertEqual(staff.end_live_switch(recorded), recorded)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_apply_seed_consumes_stdin_before_the_operation_lock(self) -> None:
        _ = self.tree()
        before = staff.snapshot()
        seed_text = '{"members": [], "retire": []}'
        operation = staff.operation
        with io.StringIO(seed_text) as input_stream:
            def begin_operation() -> AbstractContextManager[None]:
                self.assertEqual(input_stream.tell(), len(seed_text))
                return operation()

            with (mock.patch.object(sys, "stdin", input_stream),
                  mock.patch.object(staff, "operation", side_effect=begin_operation) as begin):
                self.assertEqual(staff.main(["apply-seed", "--json"]), 0)
            begin.assert_called_once_with()
        self.assertEqual(staff.snapshot(), before)

    def test_holder_text_reads_the_lock_table_again_when_one_read_omits_the_holder(self) -> None:
        lock = self.staff_file.parent / "operation.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        # The first table read omits every line, as a read can while other locks change (L2887).
        tables: list[dict[str, int]] = [{}, {file_lock.device_key(lock): 4242}]

        def table(_locks: str = file_lock.PROC_LOCKS) -> dict[str, int]:
            return tables.pop(0)

        with mock.patch.object(file_lock, "held_flock_keys", side_effect=table) as read:
            text = staff._operation_lock_holder(lock)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(text, "pid 4242")
        self.assertEqual(read.call_count, 2)

    def test_foreign_holder_refuses_by_lock_pid_and_elapsed_wait(self) -> None:
        lock = self.staff_file.parent / "operation.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        program = ("import fcntl, sys; "
                   "lock = open(sys.argv[1], 'a'); fcntl.flock(lock, fcntl.LOCK_EX); "
                   "print('locked', flush=True); sys.stdin.read()")
        with subprocess.Popen([sys.executable, "-c", program, str(lock)], cwd=CHECKOUT,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as holder:
            assert holder.stdout is not None
            self.assertEqual(holder.stdout.readline(), "locked\n")
            try:
                limit = 0.2
                _ = self.staff_config(lock_seconds=limit)
                # A subprocess hang guard also makes this fail on the unbounded implementation.
                contender = ("from scripts.production import staff; "
                             "raise SystemExit(staff.cli_result(lambda: "
                             "staff.operation().__enter__()))")
                started = time.monotonic()
                refused = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", contender], cwd=CHECKOUT,
                                         capture_output=True, text=True, check=False, timeout=3)
                elapsed = time.monotonic() - started
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
                self.assertIn(str(lock), refused.stderr)
                self.assertIn(f"limit {limit:.2f}s", refused.stderr)
                self.assertRegex(refused.stderr, r"refused after \d+\.\d{2}s")
                if sys.platform == "linux":
                    self.assertIn(f"pid {holder.pid}", refused.stderr)
                self.assertGreaterEqual(elapsed, limit)
                self.assertLess(elapsed, 3)
            finally:
                _ = holder.communicate(timeout=3)
        with staff.operation():
            self.assertTrue(staff.operation_fds())

        with self.subTest(lock="row"):
            contender = ("from scripts.production import staff; "
                         "raise SystemExit(staff.cli_result(lambda: "
                         "staff.slot_operation('busy', 'busy').__enter__()))")
            with mock.patch.object(sys, "argv", ["staff.py", "move", "busy worker"]), staff.slot_operation("busy", "busy"):
                refused = subprocess.run([str(CHECKOUT / "scripts/lib/py"), "-c", contender], cwd=CHECKOUT,
                                         env=staff.child_environment(os.environ), capture_output=True,
                                         text=True, check=False, timeout=30)
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            self.assertIn(f"busy: another operation holds this row (pid {os.getpid()}: staff.py move 'busy worker')",
                          refused.stderr)

    def test_writes_to_the_same_row_exclude_each_other(self) -> None:
        owner, _, _ = self.tree()
        contender = """
import sys
from scripts.production import staff

def write():
    identity = staff.StaffId(sys.argv[1])
    with staff.row_operation(identity):
        staff.rename(identity, 'second')

raise SystemExit(staff.cli_result(write))
"""
        command = [sys.executable, "-c", contender, owner.id]
        env = staff.child_environment(os.environ)
        with staff.row_operation(owner.id):
            first = staff.rename(owner.id, "first")
            refused = subprocess.run(command, cwd=CHECKOUT, env=env, capture_output=True,
                                     text=True, check=False, timeout=6)
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            self.assertIn("first: another operation holds this row", refused.stderr)
            self.assertEqual(staff.by_id(owner.id), first)
        accepted = subprocess.run(command, cwd=CHECKOUT, env=env, capture_output=True,
                                  text=True, check=False, timeout=6)
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        current = staff.by_id(owner.id)
        assert current is not None
        self.assertEqual(current.name, "second")


    def test_row_transaction_stops_at_the_operation_deadline_without_a_write(self) -> None:
        owner, _, _ = self.tree()
        before = self.staff_file.read_bytes()
        lock = self.staff_file.with_name("staff.json.lock")
        program = (
            "from scripts.production import staff; "
            "from scripts.agents import worker_lifecycle; "
            "import sys; "
            "scope = worker_lifecycle.operation_deadline(timeout=0.15); scope.__enter__(); "
            "staff.rename(staff.StaffId(sys.argv[1]), 'blocked')"
        )
        with lock.open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            result = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", program, owner.id], cwd=CHECKOUT,
                                    capture_output=True, text=True, check=False, timeout=3)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OperationDeadlineExpired", result.stderr)
        self.assertIn(str(lock), result.stderr)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_remote_timeout_at_a_shorter_operation_deadline_keeps_its_exception_type(self) -> None:
        _ = self.staff_config(remote_seconds=2)
        run = subprocess.run

        def blocked_remote(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments[0], "ssh")
            timeout = options["timeout"]
            assert isinstance(timeout, (int, float))
            return run([sys.executable, "-c", "import signal; signal.pause()"],
                       capture_output=True, text=True, check=False, timeout=timeout)

        with (mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(subprocess, "run", side_effect=blocked_remote),
              worker_lifecycle.operation_deadline(timeout=0.1)):
            with self.assertRaises(worker_lifecycle.OperationDeadlineExpired):
                _ = staff.snapshot()

    def test_remote_error_on_the_mac_behind_an_ssh_exit_of_zero_keeps_its_exception_type(self) -> None:
        forward = cast(Callable[..., object], vars(staff)["_remote"])
        cases = ((answer(2, stderr="StaffRefused: owner changed\n"), staff.StaffRefused, "^owner changed$"),
                 (answer(2, stderr="StaffAbsent: gone\n"), staff.StaffAbsent, "^gone$"),
                 (answer(1, stderr="staff member not found: missing\n"), staff.StaffNotFound, "missing"),
                 (answer(1, stderr="the program failed\n"), staff.StaffUnreadable, "^the program failed$"),
                 (subprocess.CompletedProcess(["ssh"], 0, "true\n", ""), staff.StaffUnreachable, "^mac not reached$"),
                 (subprocess.CompletedProcess(["ssh"], 255, "", "link lost\n"), staff.StaffUnreachable, "^mac not reached$"))
        for result, kind, reason in cases:
            with self.subTest(kind=kind, output=result.stdout), mock.patch.object(subprocess, "run", return_value=result):
                with self.assertRaisesRegex(kind, reason) as raised:
                    _ = forward(["show"], machine="mac")
                self.assertIs(type(raised.exception), kind)
        with mock.patch.object(subprocess, "run", return_value=answer(0, "true\n")):
            self.assertIs(forward(["show"], machine="mac"), True)

    def check_switch_step(self, action: str, step: Callable[[], staff.StaffRow], row: staff.StaffRow) -> None:
        """Run one step from the Mac against each reply of an SSH that ends with 0."""
        with (mock.patch.object(staff, "is_owner", return_value=False), hidden_exit_codes(),
              mock.patch.object(subprocess, "run") as ssh):
            ssh.return_value = answer(0, json.dumps(row.to_json()))
            self.assertEqual(step(), row)
            work = cast(list[str], ssh.call_args.args[0])[-1]
            self.assertIn(f"staff.py owner-write {action} --json", work)
            ssh.return_value = answer(2, stderr="StaffRefused: owner changed\n")
            with self.assertRaisesRegex(staff.StaffRefused, "^owner changed$"):
                _ = step()
            ssh.return_value = subprocess.CompletedProcess(["ssh"], 0, json.dumps(row.to_json()), "")
            with self.assertRaises(staff.StaffUnreachable):
                _ = step()

    def test_record_switch_on_the_other_machine_reports_the_printed_exit_code(self) -> None:
        source = self.live_member("unit")
        recorded = replace(source, ownership=staff.RecordedOwnership(1, "claude", "natedev"))
        self.check_switch_step("record-switch", lambda: staff.record_switch_source(
            source, "claude", "natedev", started_at=datetime.now(timezone.utc)), recorded)

    def test_end_switch_on_the_other_machine_reports_the_printed_exit_code(self) -> None:
        source = self.live_member("unit")
        published = replace(source, ownership=staff.RecordedOwnership(2, "codex", "natedev"))
        self.check_switch_step("end-switch", lambda: staff.end_live_switch(published), source)

    def test_remote_limit_refreshes_and_an_operation_deadline_only_shortens_it(self) -> None:
        _ = self.tree()
        for configured in (1.25, 2.5):
            _ = self.staff_config(remote_seconds=configured)
            for budget in (math.inf, 0.2, configured + 10):
                with self.subTest(configured=configured, budget=budget), self.machine("mac"):
                    observed: list[tuple[list[str], float]] = []

                    def remote_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                        observed.append((command, float(str(kwargs["timeout"]))))
                        raise subprocess.TimeoutExpired(command, float(str(kwargs["timeout"])))

                    started = time.monotonic()
                    with (mock.patch.object(subprocess, "run", side_effect=remote_run),
                          worker_lifecycle.operation_deadline(timeout=budget)):
                        with self.assertRaises((staff.StaffUnreadable, worker_lifecycle.OperationDeadlineExpired)):
                            _ = staff.snapshot()
                    self.assertEqual(len(observed), 1)
                    timeout = observed[0][1]
                    expected = min(configured, budget)
                    self.assertLessEqual(timeout, expected)
                    self.assertGreater(timeout, expected - (time.monotonic() - started) - 0.01)
