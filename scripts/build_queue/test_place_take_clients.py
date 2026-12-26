"""The clients of a replaced run show one line, and the Builds page shows held places and taken places."""
from __future__ import annotations

import argparse
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
import io
import os
from pathlib import Path
from typing import override
import unittest
from unittest import mock

from scripts.build_queue import admission_client as client, admission_protocol as wire, admission_records as records
from scripts.build_queue import first_step, memory_feed, pending_replacement, placement, queue_place, test_memory_feed
from scripts.build_queue import admission_service as service
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED
from scripts.build_queue.admission_test_support import (
    AdmissionFixture, Exchange, FixedSystemReader, GIB, ScriptedTransport, admitted_reply, publish_fixture_view, reply_bytes, wait_reply,
)
from scripts.build_queue.admission_wire import NAMED_MACHINES_RULE, REPLACED_REASON, WITHDRAWN_REASON, NotReplaced
from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate, placement_request
from scripts.build_queue.test_place_take import (
    first_step as first_grant, mac_step, place_rules, run_number, show_number, unit_place, unit_request, wait_in_line,
)
from scripts.lib import build_folders
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.run_number import RunNumber
from scripts.message.session_send_test_support import forbid_real_sender

UNIT_LINE = "Replaced: a newer run of queue took the place of this run."
WITHDRAWN_LINE = "Withdrawn: queue removed this waiting run with queue_place.py withdraw."
NUMBER = RunNumber("20261225T082204-11-96dd")
NO_UNIT_LINE = "Replaced: a newer run of this unit took the place of this run."
OTHER_REASON = "fixture refusal"
NAMED_REASON = NAMED_MACHINES_RULE + " This run asks for natedev, and the caller is the unit verify."


def setUpModule() -> None:
    forbid_real_sender()


def answer_with(fixture: AdmissionFixture, *exchanges: Exchange) -> None:
    """Answer each client connection with the next scripted exchange until the fixture closes."""
    transport = ScriptedTransport(fixture.clock, *exchanges)
    _ = fixture.enter_context(mock.patch.object(client, "CLOCK", fixture.clock))
    _ = fixture.enter_context(mock.patch("scripts.build_queue.admission_client.socket.socket", side_effect=transport.socket))
    _ = fixture.enter_context(mock.patch.object(client, "DefaultSelector", side_effect=transport.selector))


def queue_request(fixture: AdmissionFixture) -> wire.AdmitRequest:
    request = fixture.request()
    return replace(request, identity=replace(request.identity, unit="queue"))


class ReplacedClientTests(unittest.TestCase):
    def test_verify_client_prints_the_replaced_line_once_and_exits_with_its_refusal_status(self) -> None:
        for reason, shown, gate_reason in (
                (REPLACED_REASON, UNIT_LINE, f"'{UNIT_LINE}'"),
                (WITHDRAWN_REASON, WITHDRAWN_LINE, f"'{WITHDRAWN_LINE}'"),
                (OTHER_REASON, f"memory admission check failed ({OTHER_REASON}); step refused", "''")):
            with self.subTest(reason=reason), AdmissionFixture() as fixture:
                request = queue_request(fixture)
                shell_state = fixture.root / "grant.sh"
                answer_with(fixture, Exchange(reply_bytes(wire.Refused(reason))))
                with mock.patch.object(client, "step_request", return_value=request), \
                     mock.patch.object(records, "process_start_time", return_value=request.owner.start_time), \
                     redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output:
                    status = queue_place.main(["admit", "--pid", str(request.owner.pid),
                                               "--shell-state", str(shell_state), "--", "cargo", "check"])
                self.assertEqual(status, 2)
                self.assertEqual(errors.getvalue(), shown + "\n")
                self.assertEqual(output.getvalue(), "")
                self.assertIn("BUILDLOG_MEM_OUTCOME=Refused", shell_state.read_text())
                # The gate records this line as the reason the step did not run.
                self.assertIn(f"BUILDLOG_MEM_REPLACED={gate_reason}\n", shell_state.read_text())

    def test_a_withdrawn_cargo_step_ends_with_one_line_and_no_second_request(self) -> None:
        for shell in (False, True):
            with self.subTest(shell=shell), AdmissionFixture() as fixture, redirect_stderr(io.StringIO()) as errors:
                answer_with(fixture, Exchange(reply_bytes(wire.Refused(WITHDRAWN_REASON))))
                request = queue_request(fixture)
                if shell:
                    template = placement_request(fixture)
                    placed = replace(template, identity=request.identity, run=wire.NO_RUN,
                                     constraints=replace(template.constraints, candidates=(local_candidate(fixture),)),
                                     local=replace(queue_place.local_context(request), admit_only=True))
                    files = queue_place.admit_wait_files(fixture.root)
                    _ = queue_place.placement_wait_command(files, placed, "the step left", "finish")
                    status = queue_place.place_once(files, "the step left")
                    self.assertEqual(status, 2)
                    with self.assertRaises(wire.AdmissionUnavailable) as ended:
                        _ = queue_place.read_placement_end(files, f"step {status}")
                    status = queue_place.refused_status(ended.exception)
                else:
                    with self.assertRaises(queue_place.QueuePlaceRefused) as refused:
                        with queue_place.held_reservation(queue_place.RefreshedRequest(lambda: request)):
                            self.fail("the withdrawn step started")
                    status = queue_place.refused_status(refused.exception)
                self.assertEqual(status, 2)
                self.assertEqual(errors.getvalue(), WITHDRAWN_LINE + "\n")

    def test_gate_copy_client_refuses_with_the_replaced_line_and_makes_no_copy(self) -> None:
        for reason, shown, printed in ((REPLACED_REASON, UNIT_LINE, ""), (OTHER_REASON, OTHER_REASON, OTHER_REASON + "\n")):
            with self.subTest(reason=reason), AdmissionFixture() as fixture:
                request = placement_request(fixture)
                request = replace(request, identity=replace(request.identity, unit="queue"))
                folder = fixture.root / "copies-admission"
                folder.mkdir()
                # A replaced run cancels nothing: a cancel would need a second connection.
                exchanges = [Exchange(reply_bytes(wire.Refused(reason)))]
                if reason == OTHER_REASON:
                    exchanges.append(Exchange(reply_bytes(wire.Ok())))
                answer_with(fixture, *exchanges)
                with mock.patch.object(first_step, "_verify_request", return_value=request), \
                     mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(folder)), \
                     redirect_stderr(io.StringIO()) as errors:
                    with self.assertRaises(first_step.FirstStepRefused) as refused:
                        with first_step.admitted_run(["verify.sh", "check"], fixture.root):
                            self.fail("the refused run made its copy")
                self.assertEqual(str(refused.exception), shown)
                self.assertEqual(refused.exception.exit_code, 2)
                self.assertEqual(errors.getvalue(), printed)

    def test_mac_placement_client_prints_the_replaced_line_once_and_exits_with_its_refusal_status(self) -> None:
        for reason, error, shown in ((REPLACED_REASON, client.RunReplaced, NO_UNIT_LINE),
                                     (OTHER_REASON, wire.AdmissionUnavailable, OTHER_REASON)):
            with self.subTest(reason=reason), AdmissionFixture() as fixture:
                answer_with(fixture, Exchange(reply_bytes(wire.Refused(reason))))
                with redirect_stderr(io.StringIO()) as errors, self.assertRaises(wire.AdmissionUnavailable) as refused:
                    _ = client.request_placement(placement_request(fixture))
                self.assertIs(type(refused.exception), error)
                self.assertEqual(refused.exception.reason, shown)
                self.assertEqual(errors.getvalue(), "" if error is client.RunReplaced else OTHER_REASON + "\n")
        arguments = ["place-step", "--since", "1", "--assignment-file", "/nonexistent/assignment.json"]
        for raised, pinned, errors_text, output_text in (
                (client.RunReplaced(UNIT_LINE), False, UNIT_LINE + "\n", ""),
                (client.RunReplaced(UNIT_LINE), True, "", f"refused\t{UNIT_LINE}\n"),
                (wire.AdmissionUnavailable(OTHER_REASON), False,
                 f"admission service unavailable: {OTHER_REASON}; step refused\n", "")):
            with self.subTest(raised=raised.reason, pinned=pinned), \
                 mock.patch.dict(os.environ, {client.RESERVED_STEP_ENV: ""}), \
                 mock.patch.object(client, "_place_step", side_effect=raised), \
                 redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output:
                status = client.main([*arguments, *(["--pinned-refusals"] if pinned else [])])
            self.assertEqual(status, 2)
            self.assertEqual(errors.getvalue(), errors_text)
            self.assertEqual(output.getvalue(), output_text)

    def test_replace_refusal_prints_once_with_or_without_a_pin(self) -> None:
        reason = f"--replace {NUMBER.text} names no waiting run of unit queue in fixture; this run did not enter the line"
        # A step that needs macos gets no mark for this refusal, so a held lint cannot hide it.
        for flags in ([], ["--needs", "macos"], ["--pinned-refusals"]):
            pinned = "--pinned-refusals" in flags
            with self.subTest(flags=flags), AdmissionFixture() as fixture:
                answer_with(fixture, Exchange(reply_bytes(wire.Refused(reason))))
                request = placement_request(fixture)

                def place(*_args: object) -> None:
                    _ = client.request_placement(request, report_refusal=not pinned)

                with mock.patch.object(client, "_place_step", side_effect=place), redirect_stderr(io.StringIO()) as errors, \
                     redirect_stdout(io.StringIO()) as output:
                    status = client.main(["place-step", "--since", "1", "--assignment-file", "/nonexistent/a", *flags])
                self.assertEqual(status, 2)
                self.assertEqual(errors.getvalue(), "" if pinned else reason + "\n")
                self.assertEqual(output.getvalue(), f"refused\t{reason}\n" if pinned else "")

    def test_a_named_machine_refusal_reads_as_the_rule_not_an_outage(self) -> None:
        with AdmissionFixture() as fixture:
            answer_with(fixture, Exchange(reply_bytes(wire.Refused(NAMED_REASON))))
            with redirect_stderr(io.StringIO()) as errors, self.assertRaises(client.NamedMachinesRefused) as refused:
                _ = client.request_placement(placement_request(fixture))
            self.assertEqual(refused.exception.reason, NAMED_REASON)
            self.assertEqual(errors.getvalue(), NAMED_REASON + "\n")
        arguments = ["place-step", "--since", "1", "--assignment-file", "/nonexistent/assignment.json"]
        # A step that needs macos gets the reason as a mark, so its caller can tell it from a refused replacement.
        for flags, output_text in (([], ""), (["--needs", "linux-only"], ""),
                                   (["--needs", "macos"], f"refused\t{NAMED_REASON}\n"),
                                   (["--pinned-refusals"], f"refused\t{NAMED_REASON}\n")):
            with self.subTest(flags=flags), \
                 mock.patch.dict(os.environ, {client.RESERVED_STEP_ENV: ""}), \
                 mock.patch.object(client, "_place_step", side_effect=client.NamedMachinesRefused(NAMED_REASON)), \
                 redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output:
                status = client.main([*arguments, *flags])
            self.assertEqual(status, 2)
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(output.getvalue(), output_text)

    def test_step_job_client_refuses_with_the_replaced_line_not_the_failure_text(self) -> None:
        for reason, shown, printed in ((REPLACED_REASON, UNIT_LINE, ""),
                                       (OTHER_REASON, OTHER_REASON,
                                        f"memory admission check failed ({OTHER_REASON}); step refused\n")):
            with self.subTest(reason=reason), AdmissionFixture() as fixture:
                request = queue_request(fixture)
                configuration = replace(records.read_memory_config(), program_first_peaks={"gate": GIB})
                answer_with(fixture, Exchange(reply_bytes(wire.Refused(reason))))
                with mock.patch.object(client, "step_request", return_value=request), \
                     mock.patch.object(records, "read_memory_config", return_value=configuration), \
                     redirect_stderr(io.StringIO()) as errors:
                    with self.assertRaises(first_step.FirstStepRefused) as refused:
                        _ = first_step._program_grant(  # pyright: ignore[reportPrivateUsage]
                            ["python3", "gate.py", "--tests-only"], fixture.root, request.owner,
                            CopyQueuePosition(request.episode, request.since),
                            wire.RunIdentity(request.owner.pid, request.owner.start_time))
                self.assertEqual(str(refused.exception), shown)
                self.assertEqual(refused.exception.exit_code, 2)
                self.assertEqual(errors.getvalue(), printed)


    def test_a_first_step_carries_its_replaced_runs_to_the_queue(self) -> None:
        with AdmissionFixture() as fixture:
            request = queue_request(fixture)
            configuration = replace(records.read_memory_config(), program_first_peaks={"gate": GIB})
            replaced = (NUMBER,)
            with mock.patch.object(client, "step_request", return_value=request), \
                 mock.patch.object(records, "read_memory_config", return_value=configuration):
                program = first_step._program_request(  # pyright: ignore[reportPrivateUsage]
                    ["python3", "gate.py", "--tests-only"], fixture.root, request.owner,
                    CopyQueuePosition(request.episode, request.since),
                    wire.RunIdentity(request.owner.pid, request.owner.start_time), replaces=replaced)
                self.assertEqual(program.refresh().identity.replaces, replaced)

    def test_a_grant_ends_the_pending_numbers_and_a_wait_or_a_refusal_keeps_them(self) -> None:
        run, replaced = wire.RunIdentity(4242, "99"), (NUMBER,)
        refusal = f"--replace {NUMBER.text} names no waiting run of unit queue in fixture; this run did not enter the line"
        for kind in ("refusal", "wait", "grant"):
            with self.subTest(kind), AdmissionFixture() as fixture:
                request = placement_request(fixture)
                request = replace(request, run=run, identity=replace(request.identity, replaces=replaced))
                answer = (wire.Refused(refusal) if kind == "refusal"
                          else wire.PlacementWait(request.episode, request.since, 1, (), wire.PlacementResourceWait("mac", "busy"))
                          if kind == "wait"
                          else wire.Assignment(placement.PlacementAssignment(request.episode, "attempt",
                              request.constraints.candidates[0].destination, request.constraints.source_key, request.owner,
                              request.constraints.session, request.since)))
                answer_with(fixture, Exchange(reply_bytes(answer)))
                environment = pending_replacement.save(fixture.root / "pending.json",
                                                       pending_replacement.PendingReplacement(run, replaced))
                with mock.patch.dict(os.environ, environment), redirect_stderr(io.StringIO()):
                    # A program that starts its own run in the same process tree does not get the numbers.
                    self.assertEqual(pending_replacement.runs_to_replace(wire.RunIdentity(4243, "99")), ())
                    self.assertEqual(pending_replacement.runs_to_replace(run), replaced)
                    if kind == "refusal":
                        with self.assertRaises(client.ReplacementRefused):
                            _ = client.request_placement(request)
                    else:
                        self.assertEqual(client.request_placement(request), answer)
                    self.assertEqual(pending_replacement.runs_to_replace(run), () if kind == "grant" else replaced)
                    self.assertEqual(pending_replacement.is_pending(os.environ), kind != "grant")

    def test_a_wait_before_the_queue_knows_the_run_keeps_the_numbers_for_the_next_request(self) -> None:
        with PlacementFixture() as fixture:
            old_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, old_run))
            _ = fixture.run_pass()
            reading = fixture.server.system_evidence
            assert isinstance(reading, service.SystemEvidence)
            answer_with(fixture, *(Exchange(answer=lambda item: fixture.server.handle_request(item)[0]) for _ in range(2)))
            reader = fixture.server.system_reader
            # The process reading of the queue is older than the new run.
            fixture.server.system_reader = FixedSystemReader(reading)
            new_run = fixture.run_owner()
            environment = pending_replacement.save(fixture.root / "pending.json",
                                                   pending_replacement.PendingReplacement(new_run, (run_number(old_run),)))

            def next_request() -> wire.PlacementRequest:
                request = mac_step(fixture, new_run)
                return replace(request, identity=replace(request.identity, job=GATE_JOB_NOT_RECORDED,
                                                         replaces=pending_replacement.runs_to_replace(new_run)))

            with mock.patch.dict(os.environ, environment):
                first = next_request()
                self.assertEqual(client.request_placement(first), wire.PlacementWait(first.episode, first.since, 0, ()))
                self.assertIsInstance(unit_place(fixture, old_run).replaced_by, NotReplaced)
                fixture.server.system_reader = reader
                second = next_request()
                self.assertEqual(second.identity.replaces, (run_number(old_run),))
                self.assertIsInstance(client.request_placement(second), wire.PlacementWait)
            self.assertEqual(unit_place(fixture, old_run).replaced_by, new_run)


class TeamRunsTests(unittest.TestCase):
    """List 590: the first wait names the other waiting runs of the unit, and a unit withdraws its own run."""

    def test_the_first_wait_names_the_other_waiting_runs_of_the_unit_once(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            fixture.free(0)
            fixture.hold_starts()
            old_run, new_run = fixture.run_owner(), fixture.run_owner()
            old = unit_request(fixture, old_run)
            self.assertIsInstance(fixture.server.handle_request(old)[0], wire.Wait)
            other = replace(unit_request(fixture, fixture.run_owner()), identity=replace(old.identity, unit="other"))
            self.assertIsInstance(fixture.server.handle_request(other)[0], wire.Wait)
            fixture.clock.advance(10)
            reply, = fixture.server.handle_request(unit_request(fixture, new_run))
            assert isinstance(reply, wire.Wait)
            viewed, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(viewed, wire.ViewReply)
            name = run_number(old_run).text
            expected = ("queue has 1 other waiting run; the line holds 3 waiting steps.\n"
                        f"  Run {name}: test-affected, place 1. Submit with --replace {name} to keep place 1.\n"
                        "Remove a waiting run with: queue_place.py withdraw <run number>.\n")
            output = client.WaitOutput(team_hint=client.TeamRunsHint(new_run, fixture.proc.path))
            with mock.patch.object(client, "CLOCK", fixture.clock), \
                 mock.patch.object(client, "view", return_value=viewed.reading), \
                 redirect_stderr(io.StringIO()) as errors:
                output(reply)
                fixture.clock.advance(120)
                output(reply)
            self.assertEqual(errors.getvalue().count(expected), 1)
            new_name = run_number(new_run).text
            self.assertEqual(client.team_runs_lines(viewed.reading.view, old_run, fixture.proc.path)[1:2],
                             [f"  Run {new_name}: test-affected, place 3. " +
                              f"Submit with --replace {new_name} to keep place 1."])
            # The service refuses a number that two waiting runs have, so the hint does not offer it.
            show_number(fixture, new_run, run_number(old_run))
            self.assertEqual(client.team_runs_lines(viewed.reading.view, old_run, fixture.proc.path)[1:2],
                             [f"  Run {name}: test-affected, place 3."])
            # A run in an open shell has no start message.
            _ = (fixture.proc.path / str(new_run.pid) / "cgroup").write_text("0::/user.slice/terminal.scope\n")
            self.assertEqual(client.team_runs_lines(viewed.reading.view, old_run, fixture.proc.path)[1:2],
                             ["  Run with no number: test-affected, place 3."])
            self.assertEqual(client.team_runs_lines(viewed.reading.view, wire.RunIdentity(old_run.pid + 1000, "1"),
                                                    fixture.proc.path), [])

    def test_a_wait_with_no_hint_or_no_service_prints_no_team_lines(self) -> None:
        reply = wait_reply(records.NeedsMemory())
        for name, hint in (("no hint", client.NO_TEAM_RUNS_HINT), ("no service", client.TeamRunsHint(wire.RunIdentity(1, "1")))):
            with self.subTest(name), \
                 mock.patch.object(client, "view", side_effect=wire.AdmissionUnavailable("fixture")), \
                 redirect_stderr(io.StringIO()) as errors:
                client.WaitOutput(team_hint=hint)(reply)
            self.assertNotIn("Submit with --replace", errors.getvalue())

    def test_a_waiting_run_with_no_start_message_shows_no_name_and_no_command_reaches_a_run(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            shell_run, numbered_run, new_run = fixture.run_owner(), fixture.run_owner(), fixture.run_owner()
            shell_step = unit_request(fixture, shell_run)
            _ = (fixture.proc.path / str(shell_run.pid) / "cgroup").write_text("0::/user.slice/terminal.scope\n")
            wait_in_line(fixture, shell_step)
            wait_in_line(fixture, unit_request(fixture, numbered_run))
            viewed, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(viewed, wire.ViewReply)
            lines = client.team_runs_lines(viewed.reading.view, numbered_run, fixture.proc.path)
            self.assertEqual(lines[1:], ["  Run with no number: test-affected, place 1."])
            self.assertNotIn(str(shell_run.pid), "\n".join(lines))

            places, pids = fixture.server.run_places, fixture.queue_pids()
            before = dict(places)
            identity = wire.Identity("session", "queue", "withdraw", "/tree", "queue")

            def withdraw(run: RunNumber, unit: str) -> wire.Reply:
                reply, = fixture.server.handle_request(wire.RunWithdrawRequest("withdraw", run, unit))
                return reply

            def typed_withdraw(name: str) -> str:
                with mock.patch.object(client, "step_identity", return_value=identity), \
                     mock.patch.object(client, "withdraw_run", side_effect=withdraw), \
                     redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(queue_place.main(["withdraw", name]), 2)
                return errors.getvalue()

            for name in (f"{shell_run.pid}:{shell_run.start_time}", str(shell_run.pid), "with no number"):
                with self.subTest(name=name):
                    refusal = f"{name} is not a run number. .* A run with no start message has no number"
                    self.assertRegex(typed_withdraw(name), refusal)
                    with self.assertRaisesRegex(argparse.ArgumentTypeError, "--replace " + refusal):
                        _ = client.replacement_run(name)
            # A number in the right form that holds the pid of the run names no run.
            made = run_number(shell_run)
            self.assertEqual(typed_withdraw(made.text), f"Refused: run {made.text} is not a run of unit queue in the line.\n")
            new = unit_request(fixture, new_run)
            new = replace(new, identity=replace(new.identity, replaces=(client.replacement_run(made.text),)))
            self.assertEqual(fixture.server.handle_request(new), [wire.Refused(
                f"--replace {made.text} names no waiting run of unit queue in fixture; this run did not enter the line")])
            self.assertEqual((fixture.server.run_places, fixture.queue_pids()), (before, pids))

    def test_a_run_that_waits_for_a_later_step_can_leave_but_gives_no_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run, new_run = fixture.run_owner(), fixture.run_owner()
            _ = first_grant(fixture, unit_request(fixture, run, step="gate", episode="first"), 0)
            fixture.restart()
            wait_in_line(fixture, unit_request(fixture, run, step="gate", episode="second"))
            number, pids = run_number(run), fixture.queue_pids()
            new = unit_request(fixture, new_run)
            new = replace(new, identity=replace(new.identity, replaces=(number,)))
            self.assertEqual(fixture.server.handle_request(new), [wire.Refused(
                f"--replace {number.text} names a command that has a grant; this run did not enter the line")])
            self.assertEqual(fixture.queue_pids(), pids)
            self.assertEqual(fixture.server.handle_request(wire.RunWithdrawRequest("later", number, "queue")), [wire.Ok()])
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [])

    def test_withdraw_sends_the_unit_and_prints_its_answer(self) -> None:
        identity = wire.Identity("session", "queue", "withdraw", "/tree", "queue")
        cases = ((wire.Ok(), 0, f"Withdrawn: run {NUMBER.text} of queue left the line.\n", ""),
                 (wire.Refused("fixture refusal"), 2, "", "Refused: fixture refusal.\n"))
        for answer, status, shown, refused in cases:
            with self.subTest(answer=answer), \
                 mock.patch.object(client, "step_identity", return_value=identity), \
                 mock.patch.object(client, "withdraw_run", return_value=answer) as sent, \
                 redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(queue_place.main(["withdraw", NUMBER.text]), status)
            sent.assert_called_once_with(NUMBER, "queue")
            self.assertEqual((output.getvalue(), errors.getvalue()), (shown, refused))
        usage = queue_place.WITHDRAW_USAGE + "\n"
        wrong_form = ("Refused: 4242:99 is not a run number. Use the number in the start message of the run, "
                      "for example 20261225T082204-1464073-96dd. A run with no start message has no number.\n")
        for arguments, message in ((["withdraw"], usage), (["withdraw", NUMBER.text, "extra"], usage),
                                   (["withdraw", "4242:99"], wrong_form)):
            with self.subTest(arguments=arguments), mock.patch.object(client, "withdraw_run") as sent, \
                 redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(queue_place.main(arguments), 2)
            sent.assert_not_called()
            self.assertEqual(errors.getvalue(), message)


def clock_time(hour: int, minute: int) -> float:
    return datetime(2026, 11, 22, hour, minute, tzinfo=UTC).timestamp()


HELD = records.HeldPlace("queue", "claude", "gate", 85, clock_time(16, 40), clock_time(17, 10), "4242-99", ("mac",), 0,
                         "failed")


class PlaceTakePageTests(unittest.TestCase):
    view_directory: Path = Path()

    @override
    def setUp(self) -> None:
        feed = test_memory_feed.MemoryFeedTests()
        self.addCleanup(feed.doCleanups)
        feed.setUp()
        self.view_directory = feed.root / "buildlog" / "admission"

    def page(self, reading: records.QueueRead) -> memory_feed.MemoryPage:
        publish_fixture_view(self.view_directory, reading, reading.explanation.now)
        return memory_feed.reading()

    def held_page(self, *places: records.HeldPlace) -> memory_feed.MemoryPage:
        reading = test_memory_feed.queued_reading(test_memory_feed.reservation_reading())
        return self.page(replace(reading, held_places=places))

    def test_a_held_place_shows_one_row_in_arrival_order_with_no_machine_and_no_memory(self) -> None:
        later = replace(HELD, since=95, failed_run="4343-99")
        page = self.held_page(later, HELD)
        self.assertEqual([(row["since"], row["key"], row["failed_run"]) for row in page["held_places"]],
                         [(85, "4242-99", "4242-99"), (95, "4343-99", "4343-99")])
        row = page["held_places"][0]
        self.assertEqual(row["unit"], "queue")
        self.assertEqual(row["targets"], ("mac",))
        self.assertFalse({"machine", "need", "used", "reserved"} & row.keys())
        self.assertEqual(len(page["waiters"]), 4)

    def test_a_held_place_whose_run_failed_says_so(self) -> None:
        row = self.held_page(HELD)["held_places"][0]
        self.assertEqual(row["ended"], "failed")
        self.assertEqual(row["failed_at"], "16:40 UTC")
        self.assertEqual(row["kept_until"], "17:10 UTC")

    def test_a_held_place_whose_owner_ended_with_no_result_says_so(self) -> None:
        row = self.held_page(replace(HELD, ended="no_result"))["held_places"][0]
        self.assertEqual(row["ended"], "no_result")
        self.assertEqual(row["failed_at"], "16:40 UTC")
        self.assertEqual(row["kept_until"], "17:10 UTC")

    def test_a_run_that_took_a_place_shows_its_order_note(self) -> None:
        reading = test_memory_feed.queued_reading(test_memory_feed.reservation_reading())
        waiting = reading.view.waiting
        took = (replace(waiting[0], took_place="failed"), replace(waiting[1], took_place="waiting"), *waiting[2:])
        reading = replace(reading, view=replace(reading.view, waiting=took))
        page = self.page(reading)
        notes = {row["pid"]: row.get("order_note", "") for row in page["waiters"]}
        self.assertEqual(notes, {200: "Took the place of its failed run.", 201: "Took the place of its waiting run.",
                                 202: "", 203: ""})


class HandoffClientTests(unittest.TestCase):
    def test_a_handoff_gives_each_local_grant_back_as_handed_off_and_a_failed_preparation_as_a_result(self) -> None:
        with AdmissionFixture() as fixture:
            initial = placement_request(fixture)
            candidate = local_candidate(fixture)
            request = replace(initial, constraints=replace(initial.constraints, candidates=(candidate,)))
            assignment = placement.PlacementAssignment(request.episode, "local-attempt", candidate.destination,
                request.constraints.source_key, request.owner, request.constraints.session, request.since)
            granted = admitted_reply()
            path = fixture.root / "assignment.json"
            client.write_assignment(path, wire.LocalPlacementGranted(assignment, granted))
            closed = mock.Mock(assignment=assignment, state=placement.ClosedAssignment("completed"))
            position = CopyQueuePosition(request.episode, request.since)
            local = wire.LocalPlacementGranted(assignment, granted)
            grants: tuple[tuple[wire.Admitted | wire.LocalPlacementGranted, bool,
                                tuple[int, wire.ReleaseEnding]], ...] = (
                (granted, True, (0, "handed_off")),
                (local, True, (0, "handed_off")),
                (granted, False, (1, "result")))
            for grant, handoff, expected in grants:
                with (self.subTest(grant=type(grant).__name__, expected=expected),
                      mock.patch.dict(os.environ),
                      mock.patch.object(client, "release", return_value=wire.Ok()) as released,
                      mock.patch.object(client, "report_execution", return_value=closed)):
                    admitted = first_step.FirstStepAdmission(position, grant, path)
                    if handoff:
                        admitted.handoff(fixture.root)
                    else:
                        # A failed preparation releases its grant as the failed result of the first step.
                        admitted.close()
                    status, ending = expected
                    released.assert_called_once_with(granted.reservation, status, granted.cleanup_timing, ending)
            with (mock.patch.dict(os.environ),
                  mock.patch.object(client, "release", return_value=wire.Ok()) as released):
                # A gate keeps the grant through the handoff; gate.py ends it after its assignment check.
                first_step.FirstStepAdmission(position, first_step.OwnedGatePlacement(local, request), path).handoff(fixture.root)
                released.assert_not_called()

    def test_a_release_carries_its_ending_and_an_older_release_reads_as_a_result(self) -> None:
        handed_off = wire.ReleaseRequest("handoff", "stem", 0, "handed_off")
        self.assertEqual(wire.parse_request(wire.encode_request(handed_off)), handed_off)
        older = wire.encode_request(wire.ReleaseRequest("older", "stem", 1)).replace(',"ending":"result"', "")
        self.assertNotIn("ending", older)
        self.assertEqual(wire.parse_request(older), wire.ReleaseRequest("older", "stem", 1, "result"))


if __name__ == "__main__":
    _ = unittest.main()
