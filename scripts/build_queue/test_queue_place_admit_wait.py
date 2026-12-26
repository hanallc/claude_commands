"""The scoped cargo route waits for its grant in Bash, not Python (List 2710 phase 5)."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr
from dataclasses import replace
import io
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from typing import cast
from unittest import mock

from scripts.build_queue import admission_client as client, admission_protocol as wire, placement
from scripts.build_queue import queue_place as queue, step_estimator
from scripts.build_queue.admission_test_support import AdmissionFixture, admitted_reply
from scripts.build_queue.placement_test_support import local_candidate, placement_request
from scripts.lib import build_folders
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.waiter_memory_test_support import assert_waiter_memory, sampled
from scripts.lint.memory_test_support import admission_configuration_fixture

QUEUE_PLACE = str(Path(queue.__file__).resolve())


def local_grant(fixture: AdmissionFixture) -> tuple[wire.PlacementRequest, wire.LocalPlacementGranted]:
    initial = placement_request(fixture)
    candidate = local_candidate(fixture)
    request = replace(initial, constraints=replace(initial.constraints, candidates=(candidate,)))
    assignment = placement.PlacementAssignment(request.episode, "local-attempt", candidate.destination,
        request.constraints.source_key, request.owner, request.constraints.session, request.since)
    return request, wire.LocalPlacementGranted(assignment, admitted_reply())


class WaitForGrantTests(unittest.TestCase):
    def test_a_scoped_cargo_step_replaces_itself_with_the_bash_wait(self) -> None:
        with AdmissionFixture() as fixture, TemporaryDirectory() as folder:
            root = Path(folder)
            request, _ = local_grant(fixture)

            @contextmanager
            def setup(_program: object, _repo: Path) -> Generator[queue.PlaceSetup]:
                yield queue.PlaceSetup(root, root / "program.cgroup", admission_configuration_fixture(),
                                       queue.ProgramPurpose.BATCH, ("cargo", "build"), fixture.request)

            with (mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1"}),
                  mock.patch.object(queue, "probe_scope_prefix", return_value=["systemd-run", "--scope", "--"]),
                  mock.patch.object(queue, "place_setup", setup),
                  mock.patch.object(queue, "local_placement_request", return_value=request),
                  mock.patch.object(os, "execvpe", side_effect=SystemExit(0)) as execvpe,
                  self.assertRaises(SystemExit)):
                queue.wait_for_grant_in_shell(["cargo", "build"], root, ())
            program, arguments, environment = cast(tuple[str, list[str], dict[str, str]], execvpe.call_args.args)
            self.assertEqual(program, "bash")
            # The waiter keeps the queue_place.py command line, so the Kill route still finds it.
            self.assertEqual(arguments, ["bash", "-s", "--", QUEUE_PLACE, "--", "cargo", "build"])
            self.assertEqual(environment["BASH_ENV"], str(queue.ADMIT_WAIT_SCRIPT))
            self.assertEqual(environment["QUEUE_PLACE_WAIT_SH"], str(queue.WAIT_SCRIPT))
            words = (root / queue.ADMIT_WAIT_ARGUMENTS).read_bytes().split(b"\0")[:-1]
            options = dict(zip(words[::2], words[1::2]))
            self.assertIn("place-once", shlex.split(options[b"--step"].decode()))
            self.assertIn("--stop", shlex.split(options[b"--on-stop"].decode()))
            self.assertEqual(shlex.split(options[b"--finish"].decode()),
                             [sys.executable, QUEUE_PLACE, queue.ADMIT_WAIT_RESUME, str(root), "--", "cargo", "build"])
            self.assertEqual(wire.parse_request((root / queue.ADMIT_WAIT_REQUEST).read_text()), request)

    def test_an_unscoped_step_waits_in_python(self) -> None:
        with (mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              mock.patch.object(os, "execvpe", side_effect=AssertionError("the waiter left Python"))):
            queue.wait_for_grant_in_shell(["cargo", "build"], Path.cwd(), ())

    def test_the_request_keeps_only_the_local_target(self) -> None:
        with AdmissionFixture() as fixture:
            request = placement_request(fixture)
            local = local_candidate(fixture)
            constraints = replace(request.constraints, candidates=(*request.constraints.candidates, local))
            with mock.patch("scripts.build_targets.build_targets.fixed_placement_constraints",
                            return_value=constraints) as build:
                placed = queue.local_placement_request(fixture.request(), fixture.root)
            self.assertEqual(placed.constraints.candidates, (local,))
            # The request is the check-once form of an admit, so the queue keeps it on this machine (L5641).
            self.assertTrue(isinstance(placed.local, wire.LocalAdmissionContext) and placed.local.admit_only)
            # The fixture step is a nextest run, which the placement takes as a test.
            self.assertEqual(build.call_args.args[2], "test")
            with (mock.patch("scripts.build_targets.build_targets.fixed_placement_constraints",
                             return_value=request.constraints),
                  self.assertRaisesRegex(queue.QueuePlaceRefused, "no local target")):
                _ = queue.local_placement_request(fixture.request(), fixture.root)


class ResumeTests(unittest.TestCase):
    def test_a_refusal_ends_with_its_reason_and_removes_the_folder(self) -> None:
        with TemporaryDirectory() as folder:
            place = Path(folder) / "place"
            place.mkdir()
            _ = queue.admit_wait_files(place).refusal.write_text("the queue is closed\n")
            output = io.StringIO()
            with (mock.patch.dict(os.environ, {"WAIT_END": f"step {queue.PLACE_ONCE_REFUSED}"}),
                  redirect_stderr(output)):
                status = queue.main([queue.ADMIT_WAIT_RESUME, str(place), "--", "cargo", "build"])
            self.assertEqual(status, 1)
            self.assertEqual(output.getvalue(), "queue place: the queue is closed\n")
            self.assertFalse(place.exists())

    def test_a_refused_replace_ends_with_status_2_and_no_second_line(self) -> None:
        with AdmissionFixture() as fixture, TemporaryDirectory() as folder:
            place = Path(folder) / "place"
            place.mkdir()
            files = queue.admit_wait_files(place)
            request, _ = local_grant(fixture)
            _ = queue.placement_wait_command(files, request, "the step left", "finish")
            # The client prints the reason of the service, and the service has no request to cancel.
            refusal = client.ReplacementRefused("--replace 20261225T082204-11-96dd names no waiting run of unit queue")
            with (mock.patch.object(client, "acquire_placement", side_effect=refusal),
                  mock.patch.object(client, "cancel_placement", side_effect=AssertionError("no placement to cancel"))):
                self.assertEqual(queue.place_once(files, "the step left"), queue.PLACE_ONCE_REFUSED)
            with (mock.patch.dict(os.environ, {"WAIT_END": f"step {queue.PLACE_ONCE_REFUSED}"}),
                  redirect_stderr(io.StringIO()) as output):
                status = queue.main([queue.ADMIT_WAIT_RESUME, str(place), "--", "cargo", "build"])
            self.assertEqual((status, output.getvalue()), (2, ""))

    def test_a_grant_runs_the_program_and_closes_the_grant_with_its_status(self) -> None:
        with AdmissionFixture() as fixture, TemporaryDirectory() as folder:
            place = Path(folder) / "place"
            place.mkdir()
            _, granted = local_grant(fixture)
            client.write_assignment(queue.admit_wait_files(place).assignment, granted)
            program = mock.Mock(wait=mock.Mock(return_value=3))

            def popen(place: queue.QueuePlace, _argv: list[str], *, pass_fds: tuple[int, ...]) -> mock.Mock:
                # QueuePlace.finish reads the status of a started program; here the stand-in program sets it.
                self.assertEqual(pass_fds, ())
                place.status = 3
                return program

            with (mock.patch.dict(os.environ, {"WAIT_END": f"step {queue.PLACE_ONCE_PLACED}"}),
                  mock.patch.object(step_estimator, "memory_config", return_value=admission_configuration_fixture()),
                  mock.patch.object(queue.QueuePlace, "wait_in_shell") as shell,
                  mock.patch.object(queue.QueuePlace, "popen", popen),
                  mock.patch.object(client, "finish_local") as finish,
                  mock.patch.object(build_folders, "remove_build_folder", return_value=True) as remove):
                status = queue.main([queue.ADMIT_WAIT_RESUME, str(place), "--", "cargo", "build"])
            self.assertEqual(status, 3)
            shell.assert_called_once_with(["cargo", "build"], ())
            finish.assert_called_once_with(granted, 3)
            remove.assert_called_once_with(place)

    def test_a_stop_ends_the_waiter_with_the_same_signal(self) -> None:
        for name in ("TERM", "INT", "HUP"):
            with self.subTest(signal=name), TemporaryDirectory() as folder:
                place = Path(folder) / "place"
                place.mkdir()
                environment = {**os.environ, "WAIT_END": f"stopped {name}"}
                result = subprocess.run([sys.executable, QUEUE_PLACE, queue.ADMIT_WAIT_RESUME, str(place), "--",
                                         "cargo", "build"], env=environment, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, -signal.Signals[f"SIG{name}"])
                self.assertFalse(place.exists())


class ShellEndTests(unittest.TestCase):
    def test_the_end_of_a_placed_program_closes_its_local_grant(self) -> None:
        with AdmissionFixture() as fixture, TemporaryDirectory() as folder:
            place = Path(folder) / "place"
            place.mkdir()
            _, granted = local_grant(fixture)
            record = Path(folder) / "record.json"
            _ = record.write_text("{}")
            _ = (place / "program.cgroup").write_text("\n")
            _ = (place / queue.SHELL_WAIT_STATE).write_text(f"record={record}\nsidecar={place / 'program.cgroup'}\n")
            _ = (place / queue.SHELL_WAIT_GRANT).write_text(wire.encode_reply(granted.grant))
            client.write_assignment(place / queue.ADMIT_WAIT_ASSIGNMENT, granted)
            with (mock.patch.object(step_estimator, "memory_config", return_value=admission_configuration_fixture()),
                  mock.patch.object(queue, "close_local_grant") as close,
                  mock.patch.object(queue, "release_place") as release,
                  mock.patch.object(build_folders, "remove_build_folder", return_value=True)):
                self.assertEqual(queue.main([queue.SHELL_WAIT_END, str(place), "0", "status", "4"]), 4)
            close.assert_called_once_with(granted, 4)
            release.assert_not_called()


@unittest.skipUnless(sys.platform == "linux", "requires Linux memory accounting")
class BashWaitTests(unittest.TestCase):
    def test_the_bash_waiter_keeps_to_the_wait_memory_limit_and_ends_at_a_stop(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            end = root / "end.txt"
            arguments = root / queue.ADMIT_WAIT_ARGUMENTS
            finish = shlex.join(["sh", "-c", f'printf "%s\\n" "$WAIT_END" > {shlex.quote(str(end))}'])
            # As with place-once, the stop check marks the place, and the next check ends the wait.
            stopped = shlex.quote(str(root / "stopped"))
            words = ["--interval", "0.05", "--step", f"test ! -e {stopped}", "--on-stop", f"touch {stopped}",
                     "--finish", finish]
            _ = arguments.write_bytes(b"".join(word.encode() + b"\0" for word in words))
            environment = {**os.environ, "BASH_ENV": str(queue.ADMIT_WAIT_SCRIPT), "QUEUE_PLACE_ADMIT": str(arguments),
                           "QUEUE_PLACE_WAIT_SH": str(queue.WAIT_SCRIPT)}
            with subprocess.Popen(["bash", "-s", "--", QUEUE_PLACE, "--", "cargo", "build"], env=environment,
                                  stdin=subprocess.DEVNULL) as waiter:
                time.sleep(0.3)
                command = Path(f"/proc/{waiter.pid}/cmdline").read_bytes().split(b"\0")
                self.assertIn(QUEUE_PLACE.encode(), command)
                with sampled(waiter.pid) as peak:
                    time.sleep(0.5)
                waiter.send_signal(signal.SIGTERM)
                _ = waiter.wait(timeout=TEST_HANG_GUARD_SECS)
            assert_waiter_memory(self, peak, "Queue grant waiter")
            self.assertEqual(end.read_text(), "stopped TERM\n")


if __name__ == "__main__":
    _ = unittest.main()
