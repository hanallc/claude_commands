"""List 2681: the queue reads a lint step's result from its transient unit."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
import json
import subprocess
import unittest
from unittest import mock

from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_records as records
from scripts.build_queue import step_unit
from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate, placement_request

UNIT = "build-step-fixture.service"
UNIT_PATH = "/org/freedesktop/systemd1/unit/build_2dstep_2dfixture_2eservice"
COMMAND = ("cargo", "clippy", "--workspace")
WRAPPED = ["/bin/sh", "-c", "wrapper", "peak", *COMMAND]


class FakeBus:
    """The user manager as busctl and systemctl answer for one unit."""

    def __init__(self, exec_start: list[object] | None) -> None:
        self.exec_start: list[object] | None = exec_start
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(tuple(argv))
        if argv[0] == "systemctl":
            return subprocess.CompletedProcess(list(argv), 0, "", "")
        if self.exec_start is None:
            return subprocess.CompletedProcess(list(argv), 1, "", f"Unit {UNIT} not loaded.")
        if "GetUnit" in argv:
            return subprocess.CompletedProcess(list(argv), 0, json.dumps({"type": "o", "data": [UNIT_PATH]}), "")
        return subprocess.CompletedProcess(list(argv), 0, json.dumps({"type": "a(sasbttttuii)", "data": [self.exec_start]}), "")


def exec_start(argv: list[str], *, exited_at: int = 2, code: int = step_unit.EXITED_CODE, status: int = 1) -> list[object]:
    """One ExecStart entry: path, argv, ignore errors, start and exit times, pid, exit code, status."""
    return ["/bin/sh", argv, False, 1, 1, exited_at, exited_at, 4242, code, status]


class ReadTests(unittest.TestCase):
    def test_an_exited_unit_gives_its_argv_and_status(self) -> None:
        self.assertEqual(step_unit.read(UNIT, FakeBus(exec_start(WRAPPED, status=3))),
                         step_unit.UnitExit(tuple(WRAPPED), 3))

    def test_a_unit_that_has_not_proved_an_exit_is_unread(self) -> None:
        cases = {
            "no unit": None,
            "still running": exec_start(WRAPPED, exited_at=0),
            "a signal": exec_start(WRAPPED, code=2),
        }
        for name, entry in cases.items():
            with self.subTest(name):
                self.assertIsInstance(step_unit.read(UNIT, FakeBus(entry)), step_unit.UnitUnread)

    def test_the_status_counts_only_for_the_granted_command_in_the_wrapper(self) -> None:
        self.assertEqual(step_unit.granted_status(UNIT, COMMAND, FakeBus(exec_start(WRAPPED, status=0))), 0)
        self.assertIsNone(step_unit.granted_status(UNIT, ("cargo", "build"), FakeBus(exec_start(WRAPPED))))
        self.assertIsNone(step_unit.granted_status(UNIT, COMMAND, FakeBus(exec_start(list(COMMAND)))))

    def test_remove_stops_the_unit_and_clears_its_failed_state(self) -> None:
        bus = FakeBus(None)
        step_unit.remove(UNIT, bus)
        self.assertEqual(bus.calls, [("systemctl", "--user", "stop", "--", UNIT),
                                     ("systemctl", "--user", "reset-failed", "--", UNIT)])

    def test_each_attempt_has_its_own_unit_name(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            granted, = fixture.connect(replace(request, constraints=replace(
                request.constraints, candidates=(local_candidate(fixture),)))).replies()
            assert isinstance(granted, wire.LocalPlacementGranted), granted
            name = step_unit.unit_name(granted.assignment)
            self.assertTrue(name.startswith(step_unit.UNIT_PREFIX) and name.endswith(".service"))
            self.assertNotEqual(name, step_unit.unit_name(replace(granted.assignment, attempt="another")))


class EndedOwnerTests(unittest.TestCase):
    def test_the_queue_removes_the_unit_of_a_lint_step_whose_owner_ended_with_no_report(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, command=COMMAND,
                                                           candidates=(local_candidate(fixture),)))
            granted, = fixture.connect(request).replies()
            assert isinstance(granted, wire.LocalPlacementGranted), granted
            fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            _ = fixture.run_pass()
            config = fixture.server.last_usable_configuration
            assert isinstance(config, records.MemoryConfig)
            fixture.clock.advance(config.ended_placement_seconds + 1)
            with mock.patch.object(step_unit, "remove") as remove:
                _ = fixture.run_pass()
            self.assertNotIn(request.episode, fixture.server.placement_requests)
            remove.assert_called_once_with(step_unit.unit_name(granted.assignment))
