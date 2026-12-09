"""Exercise the restart proof with a simulated boot and queue."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from typing import final, override

from scripts.build_queue import admission_records, execution_identity
from scripts.build_queue.placement import Pending, Settled
from scripts.build_queue.scope_activity import LiveBuildRun
from scripts.lib.build_steps import GATE_RESULT_UNKNOWN_STATUS
from scripts.mac_test import claim_state
from scripts.mac_test.restart_proof import (
    MacBoot, NativeVerifyCall, ProofClock, ProofHost, ProofLimits, ProofTarget, StartedAttempt, SubmittedTest,
    TestCommand, TestPlan, machine_notice, run_proof,
)


@dataclass(frozen=True)
class ProofCase:
    failure: str
    check: str
    submissions: tuple[ProofTarget, ...]
    evidence: str = ""


@dataclass(frozen=True)
class TestLifetime:
    status: Callable[[], int | None]

    def poll(self) -> int | None:
        return self.status()


START_BOOT = MacBoot("mac-fixture", "original-boot")
NEW_BOOT = MacBoot("mac-fixture", "new-boot")
NATIVE_EPISODE = "native-episode"
NATIVE_ATTEMPT = "a" * 32
GUEST_ATTEMPT = "b" * 32


@final
class RestartFixture(ProofHost, ProofClock):
    def __init__(self, failure: str, root: Path) -> None:
        self.failure = failure
        self.now = 0.0
        self.tests: list[SubmittedTest] = []
        self.ended_guest_attempts: list[StartedAttempt] = []
        self.restarted = False
        self.notice = root / "mac.json"
        if failure == "unsent-alarm":
            _ = self.notice.write_text('{"kind":"push","since":1,"sent":false}\n')
        self.claims = claim_state.StatePaths(root)
        attempt = "c" * 32 if failure == "other-claim-attempt" else NATIVE_ATTEMPT
        pid = os.getpid()
        start = admission_records.process_start_time(pid)
        assert start is not None
        _ = self.claims.run.write_text(json.dumps({
            "claim_id": execution_identity.assigned_claim_id(NATIVE_EPISODE, attempt),
            "episode": NATIVE_EPISODE, "attempt": attempt,
            "submitting_session": "", "what": "native test", "worktree": str(root),
            "pid": pid, "proc_start": start, "since": "2026-01-01T00:00:00+00:00", "remote_host": "mac-fixture",
        }))

    @override
    def monotonic(self) -> float:
        return self.now

    @override
    def sleep(self, seconds: float) -> None:
        self.now += seconds

    @override
    def mac_boot(self, budget: float) -> MacBoot | Pending:
        if self.failure == "start-mac":
            return Pending("Mac SSH refused")
        if self.now == 0 or self.failure == "no-restart":
            return START_BOOT
        if self.now < 2:
            return Pending("the link is down")
        if self.failure == "different-mac":
            return MacBoot("different-fixture", "new-boot")
        self.restarted = True
        return NEW_BOOT

    @override
    def guest_answer(self, budget: float) -> Settled | Pending:
        return Pending("guest SSH refused") if self.failure == "start-guest" else Settled()

    @override
    def claims_clear(self) -> Settled | Pending:
        if self.failure == "start-claim" or (self.failure == "kept-claim" and self.now >= 2):
            return Pending("the native claim stayed kept")
        if self.failure == "new-claim" and len(self.tests) == 4:
            return Pending("a new claim stayed kept")
        return Settled()

    @override
    def alarms_clear(self) -> Settled | Pending:
        if self.failure == "start-alarm" or (self.failure == "kept-alarm" and self.now >= 2):
            return Pending("mac-linux still has a sent notice")
        return machine_notice(self.notice)

    @override
    def submit(self, command: TestCommand, cleanup: ExitStack) -> SubmittedTest:
        number = len(self.tests)
        if number >= 2 and not self.restarted:
            raise AssertionError("the proof submitted a new test before the restart")
        identity = (NativeVerifyCall(f"verify test --macos 'Mac restart proof {number}'")
                    if command.target == "mac" else execution_identity.RunIdentity(number + 1, str(number)))
        result = SubmittedTest(command.target, identity, TestLifetime(lambda: self.status(number)))
        self.tests.append(result)
        return result

    def status(self, number: int) -> int | None:
        if number < 2 and self.failure == "ended-before-restart" and self.now >= 1:
            return 0
        if number < 2 and not self.restarted:
            return None
        if number == 0:
            if self.failure == "native-stalled":
                return None
            if self.failure == "zero-without-retry":
                return 0
            if self.failure == "zero-after-retry":
                return 0 if self.now > 2 else None
            return 2
        return {1: GATE_RESULT_UNKNOWN_STATUS,
                2: 2 if self.failure == "new-mac" else 0,
                3: 1 if self.failure == "new-guest" else 0}.get(number, 0)

    @override
    def running(self) -> tuple[admission_records.RunningStep, ...]:
        native, guest = self.tests[:2]
        if self.restarted:
            if self.failure == "zero-after-retry" and self.now == 2:
                return (self.step(native, NATIVE_EPISODE, "d" * 32, execution_identity.ExecutionNotStarted()),)
            return ()
        native_evidence = (execution_identity.ExecutionNotStarted() if self.failure == "fixed-folder"
                           else execution_identity.ObservedExecution(
                               execution_identity.ProcessExecution("Mac", "", 88, "1")))
        return (
            self.step(native, NATIVE_EPISODE, NATIVE_ATTEMPT, native_evidence),
            self.step(guest, "guest-episode", GUEST_ATTEMPT,
                      execution_identity.ObservedExecution(
                          execution_identity.GuestExecution("mac-linux", GUEST_ATTEMPT, "/run", "/home"))),
        )

    def step(
        self, test: SubmittedTest, episode: str, attempt: str, evidence: execution_identity.ExecutionEvidence,
    ) -> admission_records.RunningStep:
        start = admission_records.ConfirmedGuest(attempt) if test.target == "mac-linux" else None
        row = admission_records.RunningStep(
            "", "", "test", "", 0, admission_records.RemoteMemoryUnavailable("fixture"),
            pid=admission_records.PidNotRecorded(), started_at=1, assignment_target=test.target,
            execution=evidence, mac_placement=f"{episode}/{attempt}", confirmed_guest=start,
        )
        owner = test.identity
        if isinstance(owner, NativeVerifyCall):
            call = "verify test --macos 'Another request'" if self.failure == "unrelated-native" else owner.text
            return replace(row, verify=admission_records.VerifyCall("test", call, 1, 1))
        start_time = "different-start" if self.failure == "unrelated-guest" else owner.start_time
        return replace(row, owner_run=LiveBuildRun(owner.pid, start_time, 0))

    @override
    def native_claims(self) -> tuple[claim_state.HeldClaim, ...]:
        return claim_state.read_claims(self.claims)

    @override
    def guest_end(self, attempt: StartedAttempt) -> Settled | Pending:
        self.ended_guest_attempts.append(attempt)
        return Pending("the guest attempt remains unproven") if self.failure == "guest-stalled" else Settled()


class RestartProofTests(unittest.TestCase):
    def test_proof_names_a_failed_check_and_only_passes_after_recovery(self) -> None:
        original: tuple[ProofTarget, ...] = ("mac", "mac-linux")
        all_tests = original + original
        rows = (
            ProofCase("", "", all_tests),
            ProofCase("start-mac", "start Mac answer", (), "SSH refused"),
            ProofCase("start-guest", "start mac-linux answer", (), "SSH refused"),
            ProofCase("start-claim", "start kept claims", (), "native claim"),
            ProofCase("start-alarm", "start machine alarms", (), "sent notice"),
            ProofCase("unrelated-guest", "initial tests", original, "mac-linux test has no confirmed start"),
            ProofCase("no-restart", "new Mac boot", original, "timed out after 4 s"),
            ProofCase("different-mac", "new Mac boot", original, "expected hardware mac-fixture"),
            ProofCase("native-stalled", "original tests after restart", original, "mac test still runs"),
            ProofCase("guest-stalled", "original tests after restart", original, "guest attempt remains unproven"),
            ProofCase("kept-claim", "kept claims after restart", original, "native claim stayed kept"),
            ProofCase("new-mac", "new Mac test", all_tests, "mac command exited 2"),
            ProofCase("new-guest", "new mac-linux test", all_tests, "mac-linux command exited 1"),
            ProofCase("new-claim", "kept claims after new tests", all_tests, "new claim stayed kept"),
            ProofCase("kept-alarm", "machine alarms after restart", all_tests, "sent notice"),
            ProofCase("unrelated-native", "initial tests", original, "mac test has no confirmed start"),
            ProofCase("fixed-folder", "", all_tests),
            ProofCase("other-claim-attempt", "initial tests", original, "mac test has no confirmed start"),
            ProofCase("ended-before-restart", "original tests after restart", original, "exited 0 without a new attempt"),
            ProofCase("zero-after-retry", "", all_tests),
            ProofCase("zero-without-retry", "original tests after restart", original, "exited 0 without a new attempt"),
            ProofCase("unsent-alarm", "start machine alarms", (), "has a push notice"),
        )
        plan = TestPlan(TestCommand("mac", Path("."), ("fixture-native",)),
                        TestCommand("mac-linux", Path("."), ("fixture-guest",)))
        for case in rows:
            with self.subTest(case=case.failure or "pass"), TemporaryDirectory() as directory:
                host = RestartFixture(case.failure, Path(directory))
                stdout, stderr = StringIO(), StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    status = run_proof(host, plan, ProofLimits(4, 4, 4, 1), clock=host)
                self.assertEqual(tuple(test.target for test in host.tests), case.submissions, stderr.getvalue())
                if case.check:
                    self.assertEqual(status, 1)
                    self.assertTrue(stderr.getvalue().startswith(f"FAIL {case.check}: "), stderr.getvalue())
                    self.assertIn(case.evidence, stderr.getvalue())
                    self.assertNotIn("PASS", stdout.getvalue().splitlines())
                else:
                    self.assertEqual(status, 0, stderr.getvalue())
                    self.assertEqual(stdout.getvalue().splitlines()[-2:], ["restart the Mac now", "PASS"])
                    self.assertEqual(host.ended_guest_attempts, [StartedAttempt("guest-episode", GUEST_ATTEMPT)])
                if not case.submissions or case.failure in ("unrelated-guest", "unrelated-native", "other-claim-attempt"):
                    self.assertNotIn("restart the Mac now", stdout.getvalue())
