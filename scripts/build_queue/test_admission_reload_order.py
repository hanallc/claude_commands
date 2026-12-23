"""Verify keeps a repository-limit waiter's place across a service restart."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import ExitStack, chdir, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
from typing import cast
import unittest
from unittest import mock

from scripts.build_queue import admission_client as client, admission_protocol as wire, admission_records as records
from scripts.build_queue import admission_service as service, approved_moves, placement
from scripts.build_queue.placement_test_support import (
    ManualEvidenceWorker, PlacementFixture, assignment_for, authorize_mac, local_cargo_request, mac_outage_report,
    placement_request, publish_candidate,
)
from scripts.lib import conf
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, UNREACHABLE_WAIT_FIXTURE_SECONDS, write_config_fixture
from scripts.message.session_send_test_support import forbid_real_sender


CHECKOUT = Path(__file__).resolve().parents[2]


def setUpModule() -> None:
    forbid_real_sender()


@dataclass(frozen=True)
class VerifyRun:
    unit: str
    owner: wire.RunIdentity
    since: float

    def assignment_file(self, checkout: Path) -> Path:
        return checkout / f"{self.unit}.json"

    def admission_command(self, checkout: Path, *, preflight: bool) -> list[str]:
        if preflight:
            return ["verify-run-slot", "--pid", str(self.owner.pid), "--episode", ""]
        return [
            "place-step", "--once", "--wait-events", "--episode", self.unit, "--since", str(self.since),
            "--pid", str(self.owner.pid), "--run", f"{self.owner.pid}:{self.owner.start_time}",
            "--repo-root", str(checkout), "--kind", "check", "--source-key", "fixture-source",
            "--assignment-file", str(self.assignment_file(checkout)), "--needs", "linux-only", "--token", "none",
            "--", "cargo", "check",
        ]


def verify_environment(unit: str) -> dict[str, str]:
    return {"BUILDLOG_UNIT": unit, "BUILDLOG_VERIFY_VERB": "check", "BUILDLOG_VERIFY_CALL": "verify check",
            "BUILDLOG_VERIFY_POSITION": "1", "BUILDLOG_VERIFY_TOTAL": "1"}


@contextmanager
def verify_client(checkout: Path, unit: str, args: list[str]) -> Generator[subprocess.Popen[str]]:
    environment = {**os.environ, "PYTHONPATH": str(CHECKOUT), **verify_environment(unit)}
    with subprocess.Popen([sys.executable, "-m", "scripts.build_queue.admission_client", *args],
                          cwd=checkout, env=environment, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            yield process
        finally:
            if process.returncode is None:
                process.kill()
                _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)


class AdmissionReloadOrderTests(unittest.TestCase):
    maxDiff: int | None = None

    def test_restart_keeps_a_lost_mac_run_at_the_head_until_a_fresh_answer(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            fixture.hold_starts()
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, selection=placement.MacOnlyHost()))
            authorized = authorize_mac(fixture, request)
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.clock.advance(UNREACHABLE_WAIT_FIXTURE_SECONDS)
            older = replace(local_cargo_request(fixture), since=request.since - 1)
            self.assertIsInstance(fixture.server.handle_request(older)[0], wire.PlacementWait)
            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus)
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            stale = publish_candidate(fixture, request)
            waiting, = fixture.server.handle_request(request)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual((waiting.position, waiting.since), (1, request.since))
            self.assertEqual(waiting.wait, wire.PlacementResourceWait("mac", placement.MAC_OUTAGE_WAIT,
                                                                   placement.ResourceHolderUnknown()))
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            line = view.reading.view.move_line
            assert isinstance(line, records.QueueMoveLine)

            fixture.restart()
            fixture.server.publish_host_evidence(stale)
            waiting, = fixture.server.handle_request(request)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual((waiting.position, waiting.since), (1, request.since))
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            self.assertEqual([row.pid for row in view.reading.view.waiting], [request.owner.pid, older.owner.pid])
            reloaded = view.reading.view.move_line
            assert isinstance(reloaded, records.QueueMoveLine)
            self.assertEqual(reloaded.members, line.members)
            self.assertEqual(fixture.server.reservations, {})

            fixture.clock.advance(1)
            _ = publish_candidate(fixture, request)
            replacement = assignment_for(fixture, request)
            self.assertEqual(replacement.destination, authorized.assignment.destination)
            self.assertNotEqual(replacement.attempt, authorized.assignment.attempt)

    def assert_client_exit(self, process: subprocess.Popen[str], expected: int) -> None:
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, expected, output + errors)

    def assert_client_call(self, checkout: Path, unit: str, args: list[str], expected: int, *, real: bool) -> None:
        """Start a real client for each exit status once; call main in this process for the rest."""
        if real:
            with verify_client(checkout, unit, args) as process:
                self.assert_client_exit(process, expected)
            return
        output, errors = StringIO(), StringIO()
        with (mock.patch.dict(os.environ, verify_environment(unit)), chdir(checkout),
              redirect_stdout(output), redirect_stderr(errors)):
            status = client.main(args)
        self.assertEqual(status, expected, output.getvalue() + errors.getvalue())

    def submit_waiter(self, callers: ExitStack, checkout: Path, run: VerifyRun,
                      reason: records.RunLimitWait, *, preflight: bool, real: bool) -> None:
        if not preflight:
            self.assert_client_call(checkout, run.unit, run.admission_command(checkout, preflight=False), 78, real=real)
            return
        process = callers.enter_context(verify_client(checkout, run.unit,
                                                       run.admission_command(checkout, preflight=preflight)))
        assert process.stderr is not None
        message = records.run_limit_text(reason)
        with LauncherHangGuard(f"{run.unit} reaches the repository limit").protect():
            while line := cast(str, process.stderr.readline()):
                if message in line:
                    return
        self.fail(f"{run.unit} left Verify before it reported {message!r}")

    def repository_queue(self, reason: records.RunLimitWait,
                         waiters: tuple[VerifyRun, VerifyRun]) -> dict[str, float]:
        by_pid = {run.owner.pid: run.unit for run in waiters}
        rows = [step for step in client.view().view.waiting if step.pid in by_pid]
        self.assertEqual(set(step.pid for step in rows), set(by_pid))
        head_reason = rows[0].reason
        self.assertEqual(head_reason.cause if isinstance(head_reason, records.HeadAdmissionStatus)
                         else head_reason, reason)
        return {by_pid[step.pid]: step.since for step in rows}

    def test_restart_keeps_a_repository_limit_waiter_arrival_and_order(self) -> None:
        # Use the first admission command that this checkout's Verify uses.
        verify = (CHECKOUT / "scripts/direct/verify.sh").read_text()
        preflight = "verify-run-slot --pid" in verify
        for moved in (False, True):
            with self.subTest(moved=moved), PlacementFixture() as fixture:
                fixture.configure()
                _ = write_config_fixture(conf.path("build_targets"), "targets=natedev\nlanes.natedev.fixture=1\n")
                checkout = fixture.root / "fixture"
                _ = subprocess.run(["git", "init", "--quiet", str(checkout)], check=True,
                                   timeout=TEST_HANG_GUARD_SECS)
                _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                                    "https://example.invalid/team/fixture.git"], check=True,
                                   timeout=TEST_HANG_GUARD_SECS)
                _ = (checkout / "Cargo.toml").write_text('[package]\nname = "fixture"\nversion = "0.1.0"\n')
                reason = records.RunLimitWait(1, 1, "fixture", fixture.server.host)
                holder = VerifyRun("holder", fixture.run_owner(), fixture.clock.now())
                with fixture.serving():
                    self.assert_client_call(checkout, holder.unit, holder.admission_command(checkout, preflight=preflight),
                                            0, real=not moved)
                    if not preflight:
                        self.assert_client_call(checkout, holder.unit, ["finish-step", "--assignment-file",
                                                str(holder.assignment_file(checkout)), "--status", "0"], 0, real=False)
                self.assertEqual([slot.owner.pid for slot in fixture.server.verify_run_slots.values()],
                                 [holder.owner.pid])
                fixture.allow_next_start()
                now = fixture.clock.now()
                older = VerifyRun("older", fixture.run_owner(), now - 2)
                younger = VerifyRun("younger", fixture.run_owner(), now - 1)
                waiters = (older, younger)
                preferred = (younger, older) if moved else waiters
                arrived = {run.unit: run.since for run in waiters}
                with ExitStack() as callers:
                    with fixture.serving():
                        for run in waiters:
                            self.submit_waiter(callers, checkout, run, reason, preflight=preflight,
                                               real=not moved and run is older)
                        first = self.repository_queue(reason, waiters)
                        if moved:
                            # List 408: an approved move of the younger run puts the younger run first.
                            key = next(waiting.row.get("move_id", "") for waiting in fixture.server.waiters.values()
                                       if waiting.row["pid"] == younger.owner.pid)
                            approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction(
                                "reload-move", approved_moves.MoveRun(key, 2, approved_moves.WordsApproval(), 1),
                                younger.unit, "natemerge", "", fixture.clock.now(), "reload order fixture"))
                            _ = fixture.run_pass()
                        before = list(self.repository_queue(reason, waiters))
                    fixture.server.close()
                fixture.clock.advance(1)
                fixture.restart()
                with ExitStack() as callers:
                    with fixture.serving():
                        for run in reversed(waiters):
                            self.submit_waiter(callers, checkout, run, reason, preflight=preflight, real=False)
                        after = self.repository_queue(reason, waiters)
                    fixture.end_run(holder.owner)
                    fixture.allow_next_start()
                    _ = fixture.run_pass()
                    pids = {slot.owner.pid for slot in fixture.server.verify_run_slots.values()}
                winner = [run.unit for run in waiters if run.owner.pid in pids]
                order = [run.unit for run in preferred]
                self.assertEqual({
                    "preserved the client arrival": first == arrived,
                    "preserved the arrival across restart": after == first,
                    "order before move": list(first),
                    "order before restart": before,
                    "order after reverse reconnect": list(after),
                    "winner after holder exits": winner,
                    "slots used": len(pids),
                }, {
                    "preserved the client arrival": True,
                    "preserved the arrival across restart": True,
                    "order before move": list(arrived),
                    "order before restart": order,
                    "order after reverse reconnect": order,
                    "winner after holder exits": order[:1],
                    "slots used": 1,
                })
