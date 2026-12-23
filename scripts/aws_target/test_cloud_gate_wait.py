"""Check that a gate waits for its AWS controller in wait.sh and resumes from its saved files."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import NoReturn, cast, override
import unittest
from unittest import mock
from uuid import uuid4

from scripts.aws_target import cloud_gate_run
from scripts.build_queue import admission_client, admission_protocol as wire, admission_records, placement, queue_place
from scripts.copies import caller_env
from scripts.lib import file_lock, process_stop, waits


INVOCATION = "a" * 32


class Execed(Exception):
    """The fixture exec: it records the wait instead of a replacement of the test process."""

    def __init__(self, arguments: Sequence[str], finish: Sequence[str], environment: Mapping[str, str]) -> None:
        super().__init__("exec")
        self.arguments: list[str] = list(arguments)
        self.finish: list[str] = list(finish)
        self.environment: dict[str, str] = dict(environment)


def fixture_exec(arguments: Sequence[str], finish: Sequence[str], environment: Mapping[str, str]) -> NoReturn:
    raise Execed(arguments, finish, environment)


class GateWaitTests(unittest.TestCase):
    folder: Path = Path()
    unit: str = ""

    @override
    def setUp(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {})))
        # A test in a detached run must not add gate controllers to the live run slice index.
        _ = os.environ.pop(process_stop.DETACHED_SLICE_ENV, None)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve() / uuid4().hex
        self.folder.mkdir()
        self.unit = cloud_gate_run.gate_unit(self.folder)

    def submitted(self, *, receipt: bool) -> process_stop.GateController:
        controller = process_stop.GateController.register(self.unit, 10, self.folder)
        _ = controller.record.with_suffix(".started").write_text(INVOCATION + "\n")
        if receipt:
            _ = controller.record.with_suffix(".clean").write_text(INVOCATION + "\n")
        return controller

    def test_the_gate_starts_its_controller_without_a_wait_and_waits_in_the_shell(self) -> None:
        command = ["systemd-run", "--user", "--wait", "--pipe", "--collect", f"--unit={self.unit}", "worker"]
        started: list[list[str]] = []

        def start(argv: Sequence[str]) -> int:
            started.append(list(argv))
            return 0

        gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, "", "")
        with (mock.patch.object(cloud_gate_run, "run_user_service", side_effect=start) as service,
              mock.patch.object(waits, "exec_wait", side_effect=fixture_exec),
              mock.patch.object(process_stop, "read_user_unit", return_value=gone),
              mock.patch.object(caller_env, "_handed_off", True),
              mock.patch.dict(os.environ, {}),
              self.assertRaises(Execed) as waited):
            _ = cloud_gate_run.run_gate_controller(command, self.unit, self.folder, 10, cast(object, service),  # pyright: ignore[reportArgumentType]
                                                   resume_after_wait=True)

        launch, = started
        record = Path(waited.exception.environment[waits.WAIT_RESUME_ENV])
        self.assertEqual(record.parent, self.folder)
        self.assertIn("--no-block", launch)
        self.assertNotIn("--wait", launch)
        self.assertNotIn("--pipe", launch)
        self.assertIn(f"--property=StandardOutput=append:{record.with_suffix('.log')}", launch)
        self.assertIn(f"--setenv={process_stop.GATE_CONTROLLER_ENV}={record}", launch)
        arguments = waited.exception.arguments
        self.assertEqual(arguments[arguments.index("--unit") + 1], self.unit)
        self.assertEqual(arguments[arguments.index("--follow") + 1], str(record.with_suffix(".log")))
        self.assertEqual(waited.exception.finish, [sys.executable, *sys.orig_argv[1:]])
        # The submission lock goes to the resumed gate, so no stop can take it during the wait.
        lock = process_stop.gate_controller_lock(self.folder)
        held = waited.exception.environment[file_lock.HELD_FDS_ENV].split()
        self.assertTrue(any(entry.endswith(":" + str(lock.resolve())) for entry in held), held)
        # The resumed gate gets a new copies.py token, so it runs in its prepared copy again.
        reader = int(waited.exception.environment[caller_env.PREPARED_GATE_FD])
        with os.fdopen(reader, "rb", buffering=0) as pipe:
            self.assertEqual(pipe.read(32), f"{os.getpid()}\n".encode("ascii"))

    def test_a_controller_without_a_resume_waits_in_its_service(self) -> None:
        command = ["systemd-run", "--user", "--wait", "--pipe", "--collect", f"--unit={self.unit}", "worker"]
        started: list[list[str]] = []

        def start(argv: Sequence[str]) -> int:
            started.append(list(argv))
            return 0

        with (mock.patch.object(cloud_gate_run, "run_user_service", side_effect=start) as service,
              mock.patch.object(waits, "exec_wait", side_effect=AssertionError("a wait in wait.sh"))):
            status = cloud_gate_run.run_gate_controller(command, self.unit, self.folder, 10, cast(object, service))  # pyright: ignore[reportArgumentType]

        self.assertEqual(status, 0)
        launch, = started
        self.assertIn("--wait", launch)
        self.assertNotIn("--pipe", launch)
        prefix = f"--setenv={process_stop.GATE_CONTROLLER_ENV}="
        record, = (Path(word.removeprefix(prefix)) for word in launch if word.startswith(prefix))
        log = record.with_suffix(".log")
        self.assertIn(f"--property=StandardOutput=append:{log}", launch)
        self.assertIn(f"--property=StandardError=append:{log}", launch)

    def test_a_resumed_gate_forgets_a_submission_with_its_receipt(self) -> None:
        controller = self.submitted(receipt=True)
        with mock.patch.dict(os.environ, {waits.WAIT_RESUME_ENV: str(controller.record), waits.WAIT_END_ENV: "ended"}):
            self.assertEqual(cloud_gate_run.finish_resumed_controller(self.folder), "remove")
            self.assertNotIn(waits.WAIT_RESUME_ENV, os.environ)
        self.assertFalse(controller.record.exists())
        self.assertFalse(controller.record.with_suffix(".clean").exists())

    def test_a_stopped_wait_ends_the_resumed_gate_with_the_signal_status(self) -> None:
        controller = self.submitted(receipt=True)
        with (mock.patch.dict(os.environ, {waits.WAIT_RESUME_ENV: str(controller.record),
                                           waits.WAIT_END_ENV: "stopped TERM"}),
              self.assertRaises(SystemExit) as ended):
            _ = cloud_gate_run.finish_resumed_controller(self.folder)
        self.assertEqual(ended.exception.code, 143)
        self.assertFalse(controller.record.exists())

    def test_a_resume_of_another_attempt_keeps_this_submission(self) -> None:
        controller = self.submitted(receipt=True)
        other = self.folder.parent / "other"
        with mock.patch.dict(os.environ, {waits.WAIT_RESUME_ENV: str(controller.record)}):
            self.assertEqual(cloud_gate_run.finish_resumed_controller(other), "keep")
            self.assertEqual(os.environ[waits.WAIT_RESUME_ENV], str(controller.record))
        self.assertTrue(controller.record.exists())


class GateWaitIsolationTests(unittest.TestCase):
    def test_controller_stays_out_of_the_detached_run_index(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        run_slice = root / "builds.slice/builds-detached.slice/builds-detached-fixture.slice"
        index = root / "claude-gate-controllers" / run_slice.name
        index.mkdir(parents=True)
        environment = {"XDG_RUNTIME_DIR": str(root), process_stop.DETACHED_SLICE_ENV: run_slice.name}
        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(process_stop, "cgroup_path", return_value=run_slice / "step.scope")):
            fixture = GateWaitTests()
            try:
                fixture.setUp()
                controller = fixture.submitted(receipt=False)
                self.assertTrue(controller.record.is_file())
                self.assertEqual(list(index.iterdir()), [])
            finally:
                _ = fixture.doCleanups()


class ResumedAuthorizationTests(unittest.TestCase):
    def test_a_resumed_gate_keeps_its_launch_permission_and_asks_no_second_time(self) -> None:
        dispatch = cast(cloud_gate_run.AssignedCloudGate, mock.Mock())
        environment = {waits.WAIT_RESUME_ENV: "/fixture/attempt/record.controller",
                       cloud_gate_run.AUTHORIZED_ITEM_ENV: '{"item": "L2710", "source": "SUBMITTED"}'}
        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(admission_client, "consume_permission",
                                side_effect=AssertionError("a second permission request")) as consume):
            cloud_gate_run.authorize_assigned_gate(cast(placement.PlacementAssignment, object()), dispatch)
            self.assertNotIn(cloud_gate_run.AUTHORIZED_ITEM_ENV, os.environ)
        consume.assert_not_called()
        self.assertEqual(dispatch.item, admission_records.ItemRecord("L2710", "SUBMITTED"))


class HeldGrantTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        queue_place._inherited_grants = None  # pyright: ignore[reportPrivateUsage]
        self.addCleanup(setattr, queue_place, "_inherited_grants", None)

    def test_a_resumed_reservation_uses_its_inherited_grant(self) -> None:
        grant = wire.Admitted("fixture-reservation", 1, "fixture", "/fixture/max", "/fixture/wave", {})
        inherited = queue_place.HELD_GRANTS_ENV
        with (mock.patch.dict(os.environ, {inherited: f"slot\t{wire.encode_reply(grant)}"}),
              mock.patch.object(queue_place, "request_place", side_effect=AssertionError("a second request")),
              mock.patch.object(queue_place, "release_place") as release):
            request = cast(queue_place.QueueRequest, object())
            with queue_place.held_reservation(request, resume_key="slot") as held:
                self.assertEqual(held.grant, grant)
                held.status = 0
                self.assertTrue(queue_place.held_grants_value().startswith("slot\t"))
            self.assertEqual(queue_place.held_grants_value(), "")
        release.assert_called_once_with("fixture-reservation", 0, grant.cleanup_timing)


class WaitEndTests(unittest.TestCase):
    def test_only_a_stop_gives_a_status(self) -> None:
        self.assertEqual(waits.stop_status("stopped INT"), 130)
        self.assertEqual(waits.stop_status("stopped HUP"), 129)
        self.assertIsNone(waits.stop_status("ended"))
        self.assertIsNone(waits.stop_status(""))


if __name__ == "__main__":
    _ = unittest.main()
