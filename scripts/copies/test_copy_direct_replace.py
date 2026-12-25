"""A direct command of copies.py run takes the place of the waiting runs that --replace names."""
from __future__ import annotations

from textwrap import dedent
import os
import sys
import unittest
from unittest import mock

from scripts.build_queue import admission_protocol as wire, admission_records
from scripts.build_queue.test_place_take import REPLACED, run_number, run_since, unit_place, unit_request
from scripts.copies import copies
from scripts.copies.copy_order_test_support import CopyOrderFixture, Launcher
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_pressure_reading

UNIT = "copy-order"
REPOSITORY = "origin"
NO_EFFECT = "copies: --replace had no effect: this run took no place in the build queue"
# The Cargo wrapper starts each Cargo call as this program does. The second call has the run id of the first.
CARGO_CALLS = dedent("""\
    import os, sys
    sys.path.insert(0, os.environ['COPY_ORDER_CHECKOUT'])
    from scripts.build_queue import queue_place

    for _ in range(int(sys.argv[1])):
        status = queue_place.main(['--', 'cargo', 'check'])
        if status:
            raise SystemExit(status)
    """)


class DirectReplaceTests(CopyOrderFixture):
    def start_cargo_calls(self, replaced: wire.RunIdentity, calls: int) -> Launcher:
        tools = self.root / "tools"
        tools.mkdir()
        cargo = tools / "cargo"
        _ = cargo.write_text("#!/bin/sh\necho ran\n")
        cargo.chmod(0o700)
        os.environ.update(PATH=os.pathsep.join((str(tools), os.environ["PATH"])), BUILDLOG_SCOPE="0")
        return self.start((sys.executable, "-c", CARGO_CALLS, str(calls)),
                          "--replace", run_number(replaced).text)

    def first_requests(self) -> list[wire.AdmitRequest]:
        """The first request of each step, in order."""
        steps: dict[str, wire.AdmitRequest] = {}
        with self.queue.loop_turn():
            for request in self.requests:
                if isinstance(request, wire.AdmitRequest):
                    _ = steps.setdefault(request.episode, request)
        return list(steps.values())

    def test_the_first_step_takes_the_place_and_later_steps_send_no_numbers(self) -> None:
        self.queue.hold_starts()
        with self.queue.loop_turn():
            old_run = self.queue.run_owner()
            old = unit_request(self.queue, old_run, unit=UNIT, repository=REPOSITORY, since=self.queue.clock.now() - 60)
            self.assertIsInstance(self.queue.server.handle_request(old)[0], wire.Wait)
            self.requests.clear()
        self.waiting.clear()
        process = self.start_cargo_calls(old_run, 2)
        wait_until(lambda: self.waiting.is_set() or process.poll() is not None, self.root, processes=(process,))
        if process.poll() is not None:
            self.fail("".join(process.communicate(timeout=TEST_HANG_GUARD_SECS)))
        first, = self.first_requests()
        self.assertEqual(first.identity.replaces, (run_number(old_run),))
        assert isinstance(first.run, wire.RunIdentity)
        with self.queue.loop_turn():
            self.assertEqual(run_since(self.queue, first.run), old.since)
            self.assertEqual(unit_place(self.queue, old_run).replaced_by, first.run)
            self.assertEqual(self.queue.server.handle_request(old), [REPLACED])
            _ = self.requests.pop()
        write_pressure_reading(self.queue.readings.pressure_path)
        self.queue.server.wake_loop()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(output.splitlines(), ["ran"] * 2)
        self.assertNotIn(NO_EFFECT, errors)
        self.assertEqual([request.identity.replaces for request in self.first_requests()], [(run_number(old_run),), ()])

    def test_an_unknown_number_ends_the_run_with_the_refusal_before_the_line(self) -> None:
        unknown = wire.RunIdentity(os.getpid(), "1")
        process = self.start_cargo_calls(unknown, 1)
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 2, output + errors)
        refusal = (f"--replace {run_number(unknown).text} names no waiting run of unit {UNIT} in {REPOSITORY}; "
                   "this run did not enter the line")
        self.assertEqual(errors.count(refusal), 1, errors)
        self.assertNotIn(NO_EFFECT, errors)
        self.assertEqual(output, "")
        with self.queue.loop_turn():
            self.assertFalse(self.queue.server.waiters)

    def test_a_host_with_no_proc_refuses_the_numbers_before_the_copy(self) -> None:
        with (mock.patch.object(admission_records, "process_start_time", return_value=None),
              mock.patch.object(copies, "_command_copy", side_effect=AssertionError("a copy was made"))):
            process = self.start((sys.executable, "-c", "print('ran')"), "--replace", "20261225T082204-11-96dd")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((process.returncode, output), (copies.COPY_ERROR_STATUS, ""), errors)
        self.assertIn("--replace works only on Linux; this host has no /proc", errors)

    def test_a_command_that_takes_no_place_tells_that_replace_had_no_effect(self) -> None:
        process = self.start((sys.executable, "-c", "print('ran')"), "--replace", "20261225T082204-11-96dd")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(output, "ran\n")
        self.assertIn(NO_EFFECT, errors.splitlines())
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    _ = unittest.main()
