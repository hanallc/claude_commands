"""A placement wait has no Python process alive between checks (List 2710)."""
from __future__ import annotations

from contextlib import AbstractContextManager, redirect_stderr
from dataclasses import replace
import io
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time
from typing import Final, cast
import unittest
from unittest import mock

from scripts.build_queue import admission_client as client, admission_protocol as wire, admission_records as records
from scripts.build_queue import placement, queue_place as queue
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.placement_test_support import placement_request
from scripts.buildlog import store
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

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
            refresh = records.read_memory_config().policy.timing.estimate_refresh_seconds
            self.assertEqual(shlex.split(options["--step"]), [
                "source", str(queue.PLACE_STEP_SCRIPT), str(store.root() / "admission/episodes" / request.episode),
                str(files.outage), str(refresh // 2), sys.executable, str(Path(queue.__file__).resolve()), "place-once",
                *files.words(), "--cancel-reason", REASON, "--team-hint"])
            self.assertEqual(shlex.split(options["--on-stop"])[-1], "--stop")

    def waiting_build(self, fixture: AdmissionFixture, generation: int) -> tuple[wire.PlacementRequest, wire.PlacementWait]:
        """Give a build step with an estimate of this build history, and its answer behind the head."""
        request = placement_request(fixture)
        assert isinstance(request.profile, records.StepProfile)
        request = replace(request, profile=replace(request.profile, step="build",
                                                   build_history_generation=records.BuildHistoryGeneration(generation)))
        behind = mock.Mock(spec=wire.Wait, reason=records.BehindHead("another run", 0.0, ""))
        return request, wire.PlacementWait(request.episode, request.since, 2, (), cast(wire.Wait, behind))

    def test_an_outage_at_the_build_history_call_waits_in_the_shell(self) -> None:
        with AdmissionFixture() as fixture:
            request, answer = self.waiting_build(fixture, 1)
            files = self.files(fixture, request)
            with (mock.patch.object(client, "acquire_placement", return_value=answer),
                  mock.patch.object(client, "_connect", side_effect=FileNotFoundError()) as connect,
                  mock.patch.object(client.CLOCK, "sleep", side_effect=AssertionError("the program waits out the outage")),
                  mock.patch.object(client, "cancel_placement") as cancel, redirect_stderr(io.StringIO())):
                self.assertEqual(queue.place_once(files, REASON), 0)
            connect.assert_called_once()
            cancel.assert_not_called()
            self.assertEqual(len(files.outage.read_text().split()), 2)

    def test_a_leave_at_the_build_history_call_cancels_the_placement(self) -> None:
        with AdmissionFixture() as fixture:
            request, answer = self.waiting_build(fixture, 1)
            files = self.files(fixture, request)
            with (mock.patch.object(client, "acquire_placement", return_value=answer),
                  mock.patch.object(client, "_call", return_value=client.LeftQueue()) as call,
                  mock.patch.object(client, "cancel_placement") as cancel):
                self.assertEqual(queue.place_once(files, REASON), queue.PLACE_ONCE_LEFT)
            call.assert_called_once()
            cancel.assert_called_once()

    def test_a_request_with_no_local_part_does_not_read_the_build_history(self) -> None:
        with AdmissionFixture() as fixture:
            request, answer = self.waiting_build(fixture, 1)
            files = self.files(fixture, replace(request, local=wire.LocalAdmissionUnavailable("not supplied")))
            with (mock.patch.object(client, "acquire_placement", return_value=answer),
                  mock.patch.object(client, "build_history_generation",
                                    return_value=records.BuildHistoryGeneration(2)) as history,
                  mock.patch.object(client.WaitOutput, "__call__"), mock.patch.object(client, "save_wait_notice")):
                self.assertEqual(queue.place_once(files, REASON), 0)
            history.assert_not_called()

    def test_an_ask_renews_a_build_estimate_that_is_older_than_the_build_history(self) -> None:
        with AdmissionFixture() as fixture:
            (old, answer), (renewed, _) = (self.waiting_build(fixture, generation) for generation in (1, 2))
            files = self.files(fixture, old)
            with (mock.patch.object(client, "acquire_placement", return_value=answer) as acquire,
                  mock.patch.object(client, "build_history_generation", return_value=records.BuildHistoryGeneration(2)),
                  mock.patch.object(queue, "refreshed_placement", return_value=renewed) as refresh,
                  mock.patch.object(client.WaitOutput, "__call__"), mock.patch.object(client, "save_wait_notice")):
                self.assertEqual(queue.place_once(files, REASON), 0)
                self.assertEqual(queue.place_once(files, REASON), 0)
            refresh.assert_called_once()
            self.assertEqual([call.args[0] for call in acquire.call_args_list], [old, renewed, renewed])
            self.assertEqual(wire.parse_request(files.request.read_text()), renewed)


# A stand-in for place-once: it logs the second of each ask, and gives the grant when the line of the run says so.
PLACE_ONCE_STAND_IN: Final = """#!/usr/bin/env bash
if [[ " $* " == *" --stop "* ]]; then touch "$PLACE_ROOT/stopped"; exit 75; fi
printf '%s\\n' "${TICK:-0}" >> "$PLACE_ROOT/asks"
[[ ! -e "$PLACE_ROOT/stopped" ]] || exit 75
{ read -r line < "$PLACE_LINE"; } 2>/dev/null
[[ "${line:-}" != "available "* ]] || exit 10
"""


class PlacementStepTests(unittest.TestCase):
    """The --step command of placement_wait_command, with a stand-in for the place-once program."""

    def wait_command(self, fixture: AdmissionFixture, episode: str = "one", finish: str = "true"
                     ) -> tuple[list[str], dict[str, str], Path]:
        """Give the wait command, its environment and the episode file, which says "waiting memory"."""
        program = fixture.root / "place-once"
        _ = program.write_text(PLACE_ONCE_STAND_IN)
        program.chmod(0o700)
        line = store.root() / "admission/episodes" / episode
        line.parent.mkdir(parents=True, exist_ok=True)
        _ = line.write_text("waiting memory\n")
        files = queue.PlaceOnceFiles(fixture.root / "request.json", fixture.root / "assignment.json")
        request = replace(placement_request(fixture), episode=episode)
        with mock.patch.object(sys, "executable", str(program)):
            command = queue.placement_wait_command(files, request, REASON, finish)
        return command, {**os.environ, "PLACE_ROOT": str(fixture.root), "PLACE_LINE": str(line)}, line

    def asks(self, on_tick: str = ":", *, seconds: int = 90, episode: str = "one") -> tuple[list[int], str]:
        """Run one check for each second of a private clock; give the second of each ask, and the end of the wait.

        on_tick is shell text that runs before each check. publish LINE [EPISODE] writes a line as the service does.
        """
        with AdmissionFixture() as fixture:
            command, environment, line = self.wait_command(fixture, episode)
            step = command[command.index("--step") + 1]
            script = "\n".join((
                "set -u",
                # Without its special meaning, SECONDS is the private clock.
                "unset SECONDS; SECONDS=0",
                "publish() {",
                '    local file="${PLACE_LINE%/*}/${2:-${PLACE_LINE##*/}}"',
                '    printf "%s\\n" "$1" > "$file.new"; mv -f "$file.new" "$file"',
                "}",
                f"on_tick() {{ {on_tick}; }}",
                f"for (( TICK = 0; TICK < {seconds}; TICK++ )); do",
                "    export TICK; SECONDS=$TICK",
                "    on_tick",
                '    eval "$STEP" || { echo "step $? at $TICK"; exit; }',
                "done",
            ))
            environment |= {"STEP": step, "OUTAGE": str(fixture.root / "assignment.json.outage")}
            result = subprocess.run(["bash", "-c", script], env=environment, cwd=line.parent, capture_output=True, text=True,
                                    check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            return [int(tick) for tick in (fixture.root / "asks").read_text().split()], result.stdout.strip()

    def test_changes_of_the_queue_for_other_runs_start_no_program(self) -> None:
        # The service also writes the same line again, in a new file.
        self.assertEqual(self.asks("""
            publish "waiting memory" "other-$TICK"; rm -f "other-$((TICK - 2))"
            if (( TICK == 40 )); then publish 'available local natedev' head; fi
            if (( TICK == 45 )); then rm head; fi
            publish 'waiting memory'"""), ([0], ""))

    def test_the_check_after_a_change_of_the_line_asks(self) -> None:
        self.assertEqual(self.asks("if (( TICK == 40 )); then publish 'available local natedev'; fi"),
                         ([0, 40], "step 10 at 40"))
        for name, change in (("the kind", "publish 'waiting mac'"), ("the run left the queue", "rm \"$PLACE_LINE\"")):
            with self.subTest(name):
                asked, _ = self.asks(f"if (( TICK == 40 )); then {change}; fi", seconds=41)
                self.assertEqual(asked, [0, 40])

    def test_a_wait_with_no_change_asks_again_after_half_of_the_refresh_time(self) -> None:
        with AdmissionFixture():
            half = records.read_memory_config().policy.timing.estimate_refresh_seconds // 2
        self.assertEqual(self.asks(seconds=2 * half + 1), ([0, half, 2 * half], ""))

    def test_a_clock_that_goes_back_starts_an_ask_at_once(self) -> None:
        self.assertEqual(self.asks("if (( TICK >= 3 )); then SECONDS=$((TICK - 1000)); fi", seconds=6), ([0, 3], ""))

    def test_a_wait_that_only_an_ask_moves_asks_at_each_check(self) -> None:
        each = list(range(5))
        for name, first in (("a bare line", "publish waiting"), ("an assignment", "publish 'assigned mac mac'"),
                            ("an empty line", "publish ''"), ("an outage", ': > "$OUTAGE"')):
            with self.subTest(name):
                self.assertEqual(self.asks(first, seconds=5), (each, ""))
        with self.subTest("an episode with no safe file name"):
            self.assertEqual(self.asks(seconds=5, episode=".one"), (each, ""))

    def test_a_stop_ends_a_wait_whose_line_does_not_change(self) -> None:
        for name in ("TERM", "INT", "HUP"):
            with self.subTest(signal=name), AdmissionFixture() as fixture:
                fixture.configure(waiting_pass_seconds=0.05)
                end, asks = fixture.root / "end", fixture.root / "asks"
                command, environment, _ = self.wait_command(
                    fixture, finish=shlex.join(["sh", "-c", f'printf %s "$WAIT_END" > {shlex.quote(str(end))}']))
                with subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL) as waiter:
                    try:
                        limit = time.monotonic() + TEST_HANG_GUARD_SECS
                        while not asks.exists() and time.monotonic() < limit:
                            time.sleep(0.02)
                        # Some checks pass with no ask before the stop.
                        time.sleep(0.3)
                        self.assertEqual(asks.read_text(), "0\n")
                        waiter.send_signal(signal.Signals[f"SIG{name}"])
                        _ = waiter.wait(timeout=TEST_HANG_GUARD_SECS)
                    finally:
                        waiter.kill()
                self.assertEqual(end.read_text(), f"stopped {name}")
                self.assertEqual(asks.read_text(), "0\n0\n")


if __name__ == "__main__":
    _ = unittest.main()
