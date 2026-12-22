"""A placement wait has no Python process alive between checks (List 2710)."""
from __future__ import annotations

from contextlib import AbstractContextManager, redirect_stderr
import io
from pathlib import Path
import shlex
from typing import cast
import unittest
from unittest import mock

from scripts.build_queue import admission_client as client, admission_protocol as wire, placement, queue_place as queue
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.placement_test_support import placement_request

REASON = "the caller left before first-step admission"


class PlaceOnceTests(unittest.TestCase):
    def files(self, fixture: AdmissionFixture, request: wire.PlacementRequest) -> queue.PlaceOnceFiles:
        files = queue.PlaceOnceFiles(fixture.root / "request.json", fixture.root / "assignment.json")
        _ = files.request.write_text(wire.encode_request(request))
        return files

    def test_separate_checks_share_the_exclusion_line(self) -> None:
        with AdmissionFixture() as fixture:
            request = placement_request(fixture)
            files = self.files(fixture, request)
            candidate = placement.CandidateEligibility(request.constraints.candidates[0].destination,
                                                       placement.TemporaryExclusion("off"))
            wait = wire.PlacementWait(request.episode, request.since, 1, (candidate,))
            with (mock.patch.object(client, "acquire_placement", return_value=wait),
                  redirect_stderr(io.StringIO()) as log):
                self.assertEqual(queue.place_once(files, REASON), 0)
                self.assertEqual(queue.place_once(files, REASON), 0)
            self.assertEqual(log.getvalue().splitlines(), ["queue: all targets excluded · mac: the target is off"])

    def test_a_wait_returns_at_once_and_the_next_check_takes_the_grant(self) -> None:
        with AdmissionFixture() as fixture:
            request = placement_request(fixture)
            files = self.files(fixture, request)
            busy = wire.PlacementWait(request.episode, request.since, 1, (), wire.PlacementResourceWait("mac", "busy"))
            grant = wire.Assignment(placement.PlacementAssignment(request.episode, "attempt-a",
                request.constraints.candidates[0].destination, request.constraints.source_key, request.owner,
                request.constraints.session, request.since))
            with (mock.patch.object(client, "acquire_placement", side_effect=[busy, busy, grant]) as acquire,
                  mock.patch.object(client, "cancel_placement") as cancel,
                  mock.patch.dict("os.environ", {"BUILD_QUEUE_LOCAL_REASON": ""}),
                  redirect_stderr(io.StringIO()) as terminal):
                self.assertEqual(queue.place_once(files, REASON), 0)
                self.assertTrue(files.notice.exists())
                self.assertEqual(queue.place_once(files, REASON), 0)
                self.assertEqual(queue.place_once(files, REASON), queue.PLACE_ONCE_PLACED)
            self.assertEqual(acquire.call_count, 3)
            cancel.assert_not_called()
            # The second check continues the wait lines of the first, so the wait prints one line.
            self.assertEqual(terminal.getvalue().count("waiting for mac: busy"), 1)
            self.assertFalse(files.notice.exists())
            self.assertEqual(queue.read_placement_end(files, f"step {queue.PLACE_ONCE_PLACED}"), grant)

    def test_a_stop_cancels_the_placement_and_no_later_check_asks_for_a_place(self) -> None:
        with AdmissionFixture() as fixture:
            request = placement_request(fixture)
            files = self.files(fixture, request)
            with (mock.patch.object(client, "acquire_placement") as acquire,
                  mock.patch.object(client, "cancel_placement") as cancel):
                self.assertEqual(queue.place_once(files, REASON, stop=True), queue.PLACE_ONCE_LEFT)
                self.assertEqual(queue.place_once(files, REASON), queue.PLACE_ONCE_LEFT)
            acquire.assert_not_called()
            cancel.assert_called_once()
            self.assertEqual(cancel.call_args.args, (wire.CancelPlacement(
                cast(wire.CancelPlacement, cancel.call_args.args[0]).request_id, request.episode, request.owner, REASON),))
            self.assertIsInstance(queue.read_placement_end(files, "stopped TERM"), client.LeftQueue)

    def test_an_end_with_no_machine_cancels_and_keeps_its_reason(self) -> None:
        with AdmissionFixture() as fixture:
            request = placement_request(fixture)
            files = self.files(fixture, request)
            reason = "fixture dispatch refusal"
            refusal = wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""),
                placement.ClosedAssignment(reason), placement.NoLaunchPermission(reason), reason)
            with (mock.patch.object(client, "acquire_placement", return_value=refusal),
                  mock.patch.object(client, "cancel_placement") as cancel):
                self.assertEqual(queue.place_once(files, REASON), queue.PLACE_ONCE_REFUSED)
            cancel.assert_called_once()
            with self.assertRaisesRegex(wire.AdmissionUnavailable, reason):
                _ = queue.read_placement_end(files, f"step {queue.PLACE_ONCE_REFUSED}")

    def test_an_outage_waits_in_the_shell_and_the_next_check_continues_it(self) -> None:
        with AdmissionFixture() as fixture:
            request = placement_request(fixture)
            files = self.files(fixture, request)
            busy = wire.PlacementWait(request.episode, request.since, 1, (), wire.PlacementResourceWait("mac", "busy"))
            outages: list[tuple[float | None, float | None]] = []
            hand_off = client.outage_hand_off

            def record(since: float | None, noticed: float | None) -> AbstractContextManager[None]:
                outages.append((since, noticed))
                return hand_off(since, noticed)

            with (mock.patch.object(client, "acquire_placement",
                                    side_effect=[client.OutageHandOff(100.0, 3, 101.0), busy]),
                  mock.patch.object(client, "outage_hand_off", side_effect=record),
                  mock.patch.object(client, "cancel_placement") as cancel,
                  redirect_stderr(io.StringIO())):
                self.assertEqual(queue.place_once(files, REASON), 0)
                self.assertTrue(files.outage.exists())
                self.assertEqual(queue.place_once(files, REASON), 0)
            cancel.assert_not_called()
            self.assertEqual(outages, [(None, None), (100.0, 101.0)])
            self.assertFalse(files.outage.exists())

    def test_the_wait_command_saves_the_request_and_checks_with_a_short_program(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.configure(waiting_pass_seconds=2)
            request = placement_request(fixture)
            files = queue.PlaceOnceFiles(fixture.root / "request.json", fixture.root / "assignment.json")
            _ = files.stopped.write_text("")
            command = queue.placement_wait_command(files, request, REASON, "copies.py resume", team_hint=True)
            self.assertEqual(wire.parse_request(files.request.read_text()), request)
            self.assertFalse(files.stopped.exists())
            self.assertEqual(command[:4], ["bash", str(queue.WAIT_SCRIPT), "--interval", "2"])
            options = dict(zip(command[4::2], command[5::2]))
            self.assertEqual(options["--finish"], "copies.py resume")
            step = shlex.split(options["--step"])
            self.assertEqual(step[1:], [str(Path(queue.__file__).resolve()), "place-once", *files.words(),
                                        "--cancel-reason", REASON, "--team-hint"])
            self.assertEqual(shlex.split(options["--on-stop"])[-1], "--stop")


if __name__ == "__main__":
    _ = unittest.main()
