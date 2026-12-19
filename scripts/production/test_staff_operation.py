"""Real operation-lock contention with bounded flock waits."""
from __future__ import annotations

from pathlib import Path
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from typing import cast

import io
import os
import subprocess
import sys
import time
import fcntl
import math
from unittest import mock

from scripts.production import staff
from scripts.agents import worker_lifecycle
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
        table = Path("/proc/locks")
        if not table.exists():
            self.skipTest("the kernel lock table is a Linux file")
        real_open, real_read = open, Path.read_text
        reads: list[str] = []

        # The first table read omits every line, as a read can while other locks change (L2887).
        def opened(file: object, *args: object, **kwargs: object) -> object:
            if str(file) == str(table):
                reads.append("open")
                if len(reads) == 1:
                    return io.StringIO("")
            return cast(Callable[..., object], real_open)(file, *args, **kwargs)

        def read_text(path: Path, *args: object, **kwargs: object) -> str:
            if path == table:
                reads.append("read_text")
                if len(reads) == 1:
                    return ""
            return cast(Callable[..., str], real_read)(path, *args, **kwargs)

        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with (mock.patch("builtins.open", opened),
                  mock.patch.object(Path, "read_text", autospec=True, side_effect=read_text)):
                text = staff._operation_lock_holder(lock)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(text, f"pid {os.getpid()}")
        self.assertGreaterEqual(len(reads), 2)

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
