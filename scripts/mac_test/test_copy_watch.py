#!/usr/bin/env python3
"""Exercise the Mac copy watcher with a stand-in natedev step and runner."""

from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process

import argparse
from datetime import datetime, timezone
from dataclasses import replace
from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from collections.abc import Callable
from typing import TypedDict, cast, final, override

from scripts.build_queue import execution_identity
from scripts.lib import process_start as process_identity


from scripts.mac_test import eligibility, copy_watch
from scripts.direct import step_record
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lib import test_hang_guard
from scripts.build_queue.admission_test_support import caller_admission, private_provider_evidence
from scripts.build_queue import admission_records, admission_service, placement, admission_protocol as wire
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue.placement_test_support import placement_request
from scripts.mac_test import claim_state, mac_test
from scripts.direct.verify_mac_offload_test_support import ASSIGNED_RUNNER_SETUP
from scripts.lib.python_startup.sitecustomize import startup_environment


SCRIPT = Path(__file__).with_name("copy_watch.py")
# Ticks of the watcher at BUILD_TARGETS_POLL_S=0.05, enough for it to act on a
# change it would act on at all.
SETTLE_S = 0.5
COPY_FIXTURE_WAIT_SECONDS = 20


class ClaimRecord(TypedDict):
    claim_id: str
    episode: str
    attempt: str
    submitting_session: str
    pid: int
    proc_start: str
    what: str
    worktree: str
    since: str


# The natedev step: prints the run line, then a cargo line once
# `compile` exists, a nextest Starting line once `tests` exists, and ends with
# 0 once `finish` exists. SIGTERM ends it with 143 after writing `terminated`.
STEP_STUB = r'''
import os
import signal
signal.alarm(int(os.environ["TEST_HANG_GUARD_SECS"]))
from pathlib import Path
import sys
import time

root = Path(sys.argv[1])
log = Path(sys.argv[2])

def stop(signal_number, frame):
    (root / "terminated").write_text("terminated\n")
    raise SystemExit(143)

signal.signal(signal.SIGTERM, stop)
with log.open("a") as output:
    output.write("+ cargo nextest run --workspace\n")
    output.flush()
    compiled = tested = False
    while not (root / "finish").exists():
        if not compiled and (root / "compile").exists():
            output.write("\x1b[1m\x1b[32m   Compiling\x1b[0m sample v0.1.0\n")
            output.flush()
            compiled = True
        if not tested and (root / "tests").exists():
            output.write("\x1b[1m\x1b[32m    Starting\x1b[0m 1 test across 1 binary\n")
            output.flush()
            tested = True
        time.sleep(0.01)
'''


# offload.py run as the watcher starts it. Each start appends its arguments to
# runner-events.jsonl and takes the next word of TEST_COPY_MODES (the last one
# repeats): failed, passed, lost, declined:<reason>, gave_way (exit 143 with no
# result), hold (wait for SIGTERM, then exit 143 after writing runner-stopped)
# wait_failed (fail when `release-runner` exists), or wait_declined (decline after the release pipe sends a byte).
# A `+busy` suffix installs TEST_BUSY_CLAIM before the result and prevents another copy.
RUNNER_STUB = r'''
import os
import signal
signal.alarm(int(os.environ["TEST_HANG_GUARD_SECS"]))
import json
from pathlib import Path
import sys
import time

root = Path(os.environ["TEST_ROOT"])
arguments = sys.argv[1:]
result = Path(arguments[arguments.index("--result") + 1])
(root / "runner-pid").write_text(str(os.getpid()))
''' + ASSIGNED_RUNNER_SETUP + r'''
events = root / "runner-events.jsonl"
with events.open("a") as output:
    output.write(json.dumps(arguments) + "\n")
attempt = len(events.read_text().splitlines())
modes = os.environ["TEST_COPY_MODES"].split(",")
mode = modes[min(attempt, len(modes)) - 1]
fixture_cleanup_confirmed = True
fixture_evidence = execution_identity.ExecutionEvidenceUnavailable("the private copy has ended", time.time())
fixture_outcome = placement.AttemptDeclined("busy")
if mode.endswith("+busy"):
    mode = mode.removesuffix("+busy")
    claims = Path(os.environ["MAC_TEST_STATE_DIR"]) / "claims"
    claims.mkdir(parents=True, exist_ok=True)
    (claims / "repo.json").write_text(os.environ["TEST_BUSY_CLAIM"])

def write(mac, reason=""):
    global fixture_outcome
    fixture_outcome = (placement.AttemptCompleted(0) if mac == "passed" else
                       placement.AttemptCompleted(42) if mac == "failed" else
                       placement.AttemptDeclined(reason or "lost"))
    result.write_text("mac=" + mac + "\nreason=" + reason + "\nseconds=4.5\n")

if mode == "hold":
    def stop(signal_number, frame):
        (root / "runner-stopped").write_text("stopped\n")
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, stop)
    (root / "runner-ready").write_text("ready\n")
    while True:
        signal.pause()
if mode == "wait_failed":
    (root / "runner-ready").write_text("ready\n")
    while not (root / "release-runner").exists():
        time.sleep(0.01)
    mode = "failed"
if mode == "wait_declined":
    with (root / "decline-release").open("rb", buffering=0) as release:
        assert release.read(1) == b"x"
    mode = "declined:no_tests"
if mode == "failed":
    write("failed")
    raise SystemExit(42)
if mode == "passed":
    write("passed")
    raise SystemExit(0)
if mode == "lost":
    write("lost")
    raise SystemExit(75)
if mode.startswith("declined:"):
    write("declined", mode.removeprefix("declined:"))
    raise SystemExit(75)
if mode == "gave_way":
    raise SystemExit(143)
raise SystemExit(99)
'''


class LineKindTests(unittest.TestCase):
    def test_cargo_and_nextest_lines_are_read_through_ansi_colour(self) -> None:
        cases = {
            "\x1b[1m\x1b[32m   Compiling\x1b[0m sample v0.1.0": "cargo",
            "    Blocking waiting for file lock on build directory": "cargo",
            "    Finished `test` profile [unoptimized] target(s) in 3.2s": "cargo",
            "  Downloaded serde v1.0.0": "cargo",
            "\x1b[32m    Starting\x1b[0m 12 tests across 3 binaries": "tests",
            "    Starting 1 test across 1 binary": "tests",
            "+ cargo nextest run --workspace": "other",
            "Compilingly wrong": "other",
            "    Starting the build": "other",
        }
        for line, kind in cases.items():
            with self.subTest(line=line):
                self.assertEqual(copy_watch.line_kind(line), kind)


class WakeupTests(unittest.TestCase):
    def test_unknown_repository_checks_parent_within_one_second(self) -> None:
        with mock.patch.object(os, "getppid", return_value=100) as parent:
            wakeup = copy_watch.Wakeup(7, 100)

            def parent_exits(readers: list[int], writers: list[int], errors: list[int],
                             timeout: float) -> tuple[list[int], list[int], list[int]]:
                self.assertEqual((readers, writers, errors), ([7], [], []))
                self.assertLessEqual(timeout, 1.0)
                parent.return_value = 200
                return ([], [], [])

            with mock.patch.object(select, "select", side_effect=parent_exits) as sleep:
                report = copy_watch.wait_for_stop(wakeup)
            self.assertEqual(sleep.call_count, 1)
            self.assertEqual(report, copy_watch.WatchReport("", 0.0, 0, ""))


class StepProgressTests(unittest.TestCase):
    def test_darwin_leader_uses_one_start_and_rejects_zombies_and_pid_reuse(self) -> None:
        start = "Tue Nov  3 23:00:00 2026"
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, start + " S\n", "")) as read, \
                mock.patch.object(os, "getpgid", return_value=42):
            progress = copy_watch.StepProgress(copy_watch.StepInfo(42, Path("unused")))
            read.assert_called_once()
            self.assertTrue(progress.leader_alive())
            for output in (start + " Z\n", "Wed Nov  4 00:00:00 2026 S\n"):
                read.return_value = subprocess.CompletedProcess([], 0, output, "")
                self.assertFalse(progress.leader_alive())


    def test_linux_only_and_selected_linux_records_never_become_mac_copy_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = config_environment(root)
            process = root / "proc/42"
            process.mkdir(parents=True)
            _ = (process / "stat").write_text("42 (verify) S " + "0 " * 18 + "123 0\n")
            log = root / "step.log"
            _ = log.write_text("   Compiling sample v0.1.0\n")
            request = copy_watch.WatchRequest(
                info=root / "info", result=root / "result", runner=root / "runner.py",
                settings=root / "mac_test.conf", repo_root=root, package="sample", call_id="linux",
                call_started=100.0, filter_run=False, nextest_words=())
            with mock.patch.dict(os.environ, {
                **environment, "MAC_TEST_STATE_DIR": str(root / "mac-state"),
                "VERIFY_STEPS_DIR": str(root / "steps"), "VERIFY_PROC_ROOT": str(root / "proc"),
            }):
                cases = (
                    (step_record.AnyTarget(("linux",)), step_record.StepState.WAITING_HOLD, ""),
                    (step_record.AnyTarget(("mac", "linux"), ("mac",)), step_record.StepState.ON_SSH, "linux"),
                )
                for permission, state, selected in cases:
                    with self.subTest(state=state):
                        step_record.write(step_record.StepRecord(
                            "linux", 42, "123", root, "test", step_record.NamedPackage("sample"),
                            permission, state, "now", selected_target=selected))
                        self.assertIsInstance(step_record.read("linux"), step_record.StepRecord)
                        watch = copy_watch.Watch(request, eligibility.KnownRepository("repo"), root)
                        watch.step = copy_watch.StepProgress(copy_watch.StepInfo(42, log))
                        watch.step.read()
                        self.assertTrue(watch.step.compiling)
                        with mock.patch.object(copy_watch, "start_copy", side_effect=AssertionError("No Mac copy for Linux work")) as start:
                            candidate = watch.update_candidate()
                            if candidate:
                                watch.try_copy()
                        self.assertFalse(candidate)
                        self.assertIsInstance(watch.placement, copy_watch.NoCopyPlacement)
                        start.assert_not_called()

    def test_still_compiling_spans_the_first_cargo_line_to_the_starting_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "step.log"
            _ = log.write_text("+ cargo nextest run\n")
            progress = copy_watch.StepProgress(copy_watch.StepInfo(os.getpid(), log))
            progress.read()
            self.assertFalse(progress.compiling)
            with log.open("a") as output:
                _ = output.write("\x1b[32m   Compil")
            progress.read()
            self.assertFalse(progress.compiling, "a partial line is not read yet")
            with log.open("a") as output:
                _ = output.write("ing\x1b[0m sample\n")
            progress.read()
            self.assertTrue(progress.compiling)
            with log.open("a") as output:
                _ = output.write("\x1b[32m    Starting\x1b[0m 2 tests across 1 binary\n")
            progress.read()
            self.assertFalse(progress.compiling)


class CopyResultTests(unittest.TestCase):
    def test_only_the_exact_mac_history_refusal_ends_the_copy(self) -> None:
        for reason, status in (("busy", 1), ("busy", 11), ("busy", 15), ("history_key_unavailable", 1)):
            with self.subTest(reason=reason, status=status):
                words = copy_watch.MacWords("prelaunch_failed", reason, "0")
                self.assertEqual(copy_watch.copy_result(words, status), copy_watch.CopyEnded("lost", final=False))
        words = copy_watch.MacWords("prelaunch_failed", "history_key_unavailable", "0")
        self.assertEqual(copy_watch.copy_result(words, 15), copy_watch.CopyEnded("declined", final=True))

    def test_each_runner_ending_maps_to_one_outcome(self) -> None:
        words = copy_watch.MacWords
        failed, passed = words("failed", "", "1.0"), words("passed", "", "1.0")
        self.assertIsInstance(copy_watch.copy_result(failed, 42), copy_watch.CopyWin)
        self.assertIsInstance(copy_watch.copy_result(passed, 0), copy_watch.CopyWin)
        ended = {
            "stopped by a new test": (copy_watch.copy_result(None, 143), ("gave_way", False)),
            "no result": (copy_watch.copy_result(None, 75), ("lost", False)),
            "pass with a failing status": (copy_watch.copy_result(passed, 1), ("lost", False)),
            "failure with status 0": (copy_watch.copy_result(failed, 0), ("lost", False)),
            "lost": (copy_watch.copy_result(words("lost", "", "1"), 75), ("lost", False)),
            "busy": (copy_watch.copy_result(words("declined", "busy", "0"), 75), ("declined", False)),
            "no tests": (copy_watch.copy_result(words("declined", "no_tests", "0"), 75),
                         ("declined", True)),
            "linux only": (copy_watch.copy_result(words("declined", "linux_only", "0"), 75),
                           ("declined", True)),
        }
        for name, (result, expected) in ended.items():
            with self.subTest(name):
                assert isinstance(result, copy_watch.CopyEnded)
                self.assertEqual((result.outcome, result.final), expected)


class StopTests(unittest.TestCase):
    def test_a_copy_that_ended_before_verifys_term_keeps_its_outcome_unless_it_won(self) -> None:
        cases = {
            "pass that stopped nothing": ("passed", 0, "natedev_won"),
            "busy decline": ("declined", 75, "declined"),
            "failure that stopped nothing": ("failed", 42, "natedev_won"),
        }
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": directory}):
            root = Path(directory)
            request = copy_watch.WatchRequest(
                info=root / "info", result=root / "result", runner=root / "runner.py",
                settings=root / "mac.conf", repo_root=root, package="sample", call_id="v-call",
                call_started=1.0, filter_run=False, nextest_words=(),
            )
            for name, (mac, status, outcome) in cases.items():
                with self.subTest(name):
                    watch = copy_watch.Watch(request, eligibility.KnownRepository("repo"), root)
                    result = root / "copy.result"
                    _ = result.write_text(f"mac={mac}\nreason=busy\nseconds=1.0\n")
                    process = subprocess.Popen([sys.executable, "-c", f"raise SystemExit({status})"])
                    _ = process.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                    watch.copy = copy_watch.RunningCopy(process, result, time.monotonic(), root / "copy.assignment.json")
                    watch.copy_count = 1
                    report = watch.stop()
                    self.assertEqual((report.outcome, report.copy_count), (outcome, 1))
                    self.assertIsInstance(report.win, copy_watch.NoWin)
                    self.assertIsInstance(watch.copy, copy_watch.NoCopy)


class StoppedCopyReleaseTests(unittest.TestCase):
    def test_a_copy_stopped_by_a_new_test_releases_once(self) -> None:
        for unlink_fails in (False, True):
            with self.subTest(unlink_fails=unlink_fails), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                request = copy_watch.WatchRequest(
                    info=root / "info", result=root / "result", runner=root / "runner.py",
                    settings=root / "mac.conf", repo_root=root, package="sample", call_id="v-call",
                    call_started=1.0, filter_run=False, nextest_words=(),
                )
                repository = eligibility.KnownRepository("repo")
                watch = copy_watch.Watch(request, repository, root)
                process = subprocess.Popen([sys.executable, "-c", "raise SystemExit(143)"])
                _ = process.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                copy = copy_watch.RunningCopy(process, root / "copy.result", time.monotonic(), root / "assignment.json")
                watch.copy = copy
                with mock.patch.object(copy_watch, "release_stopped_copy") as release, ExitStack() as result_file:
                    if unlink_fails:
                        _ = result_file.enter_context(
                            mock.patch.object(Path, "unlink", side_effect=PermissionError("result fixture")))
                        _ = result_file.enter_context(self.assertRaisesRegex(PermissionError, "result fixture"))
                    try:
                        self.assertIsNone(watch.finish_copy(copy))
                    finally:
                        watch.close()
                release.assert_called_once_with(copy, request, repository)
                if not unlink_fails:
                    self.assertEqual(watch.outcome, "gave_way")

    def test_watcher_stop_releases_once_when_result_removal_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request = copy_watch.WatchRequest(
                info=root / "info", result=root / "result", runner=root / "runner.py",
                settings=root / "mac.conf", repo_root=root, package="sample", call_id="v-call",
                call_started=1.0, filter_run=False, nextest_words=(),
            )
            repository = eligibility.KnownRepository("repo")
            watch = copy_watch.Watch(request, repository, root)
            process = mock.Mock(spec=subprocess.Popen)
            copy = copy_watch.RunningCopy(cast(subprocess.Popen[bytes], process), root / "copy.result",
                                          time.monotonic(), root / "assignment.json")
            watch.copy = copy
            with mock.patch.object(process, "poll", side_effect=[None, None, 143]), \
                 mock.patch.object(copy_watch, "release_stopped_copy") as release, \
                 mock.patch.object(Path, "unlink", side_effect=PermissionError("result fixture")):
                with self.assertRaisesRegex(PermissionError, "result fixture"):
                    try:
                        _ = watch.stop()
                    finally:
                        watch.close()
            release.assert_called_once_with(copy, request, repository)

    @staticmethod
    def reap_copy_process(process: subprocess.Popen[bytes]) -> None:
        try:
            process.kill()
            _ = process.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        finally:
            if process.stdin is not None:
                process.stdin.close()

    def test_a_stopped_copy_releases_its_kept_claim_and_settles_its_assignment(self) -> None:
        from scripts.build_queue import admission_client

        cases = {
            "kept claim released": (mac_test.ClaimsReleased(1, ()), 1),
            "claim already released": (mac_test.ClaimsReleased(0, ()), 0),
            "remote work remains": (mac_test.ClaimReleaseRefused("the remote work of the claim has not ended"), 0),
        }
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": directory}):
            root = Path(directory)
            request = copy_watch.WatchRequest(
                info=root / "info", result=root / "result", runner=root / "runner.py",
                settings=root / "mac.conf", repo_root=root, package="sample", call_id="v-call",
                call_started=1.0, filter_run=False, nextest_words=(),
            )
            repository = eligibility.KnownRepository("repo")
            destination = placement.PlacementDestination("mac", "mac", "mac", claim_state.RepositoryScope("repo"))
            assignment = placement.PlacementAssignment("v-call-copy-1", "attempt-1", destination,
                execution_identity.SourceKeyKnown("source"), placement.SubmittingOwner("natedev", os.getpid(), "start"),
                NoOwningSession(), 1.0)
            assignment_file = root / "copy.assignment.json"
            admission_client.write_assignment(assignment_file, wire.Assignment(assignment))
            for name, (released, reports) in cases.items():
                with self.subTest(name):
                    # The pipe closes if the test process exits.
                    process = subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"], stdin=subprocess.PIPE,
                    )
                    self.addCleanup(self.reap_copy_process, process)
                    copy = copy_watch.RunningCopy(process, root / "copy.result", time.monotonic(), assignment_file)
                    with mock.patch.object(mac_test, "release_exact_claims", return_value=released) as release, \
                         mock.patch.object(admission_client, "report_execution") as report, \
                         redirect_stderr(io.StringIO()):
                        copy_watch.stop_copy(copy, request, repository)
                    self.assertIsNotNone(process.poll())
                    paths, pid, identity, settings = cast(tuple[claim_state.StatePaths, int, claim_state.ClaimIdentity, str],
                                                          release.call_args.args)
                    self.assertEqual((paths.directory, pid, settings), (Path(directory), process.pid, str(request.settings)))
                    self.assertEqual(identity, claim_state.ClaimIdentity(
                        execution_identity.assigned_claim_id("v-call-copy-1", "attempt-1"), "v-call-copy-1", "attempt-1"))
                    self.assertEqual(release.call_args.kwargs, {"remote_work": mac_test.EndStoppedWork(repository)})
                    self.assertEqual(report.call_count, reports)
                    if reports:
                        sent = cast(wire.ExecutionReport, report.call_args.args[0])
                        self.assertEqual((sent.assignment, sent.outcome, sent.path),
                                         (assignment, placement.AttemptDeclined("lost"), placement.DispatchPathSettled()))
                        self.assertEqual(sent.claim, placement.ProviderClaimReference(
                            "mac", "mac", claim_state.RepositoryScope("repo"), identity.claim_id, "v-call-copy-1", "attempt-1"))


@final
class CopyWatchProcessTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.repository = Path()
        self.state = Path()
        self.info = Path()
        self.result = Path()
        self.runner = Path()
        self.environment: dict[str, str] = {}
        self.watcher: ManagedProcess[str] | None = None

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = self.root / "repo"
        (self.repository / ".git").mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(self.repository)], check=True, capture_output=True)
        _ = (self.repository / "Cargo.toml").write_text('[package]\nname="sample"\nversion="0.1.0"\n')
        _ = subprocess.run(["git", "-C", str(self.repository), "add", "Cargo.toml"], check=True, capture_output=True)
        # A Mac claim needs a history key; a repository without an origin takes it from its root commit.
        _ = subprocess.run(["git", "-C", str(self.repository), "-c", "user.name=fixture",
                            "-c", "user.email=fixture@example.invalid", "commit", "-q", "--no-gpg-sign", "-m", "root"],
                           check=True, capture_output=True)
        self.state = self.root / "state"
        self.info = self.root / "step-info"
        self.result = self.root / "watch-result"
        self.runner = self.root / "runner.py"
        _ = self.runner.write_text(RUNNER_STUB)
        _ = (self.root / "step.py").write_text(STEP_STUB)
        _ = write_config_fixture(self.root / "mac_test.conf", "linux_only.repo=\n")
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\nlanes.mac.repo=1\n")
        busy: ClaimRecord = {
            "claim_id": "busy-claim", "episode": "busy-episode", "attempt": "busy-attempt", "submitting_session": "",
            "pid": os.getpid(),
            "proc_start": (identity.start if isinstance(identity := process_identity.process_start(os.getpid()), process_identity.Started) else ""),
            "what": "nextest other",
            "worktree": str(self.repository),
            "since": datetime.now(timezone.utc).isoformat(),
        }
        # The startup hook gives the watcher, step and runner starts the dataclass code cache, as scripts/lib/py does.
        # The fixture queue knows no live staff row, so the watcher names a fixture owner, not the caller's.
        caller = {name: value for name, value in os.environ.items() if name not in admission_records.OWNER_VARIABLES}
        self.environment = startup_environment({
            **caller,
            "CLAUDE_SESSION_NAME": "copy-watch-fixture",
            "TEST_ROOT": str(self.root),
            "MAC_TEST_STATE_DIR": str(self.state),
            "MAC_TEST_CONFIG": str(self.root / "mac_test.conf"), **config_environment(self.root),
            "BUILD_TARGETS_POLL_S": "0.05",
            "TEST_BUSY_CLAIM": json.dumps(busy),
            "TEST_COPY_MODES": "failed",
            "TEST_HANG_GUARD_SECS": str(test_hang_guard.TEST_HANG_GUARD_SECS),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "TEST_REAL_RECORD": str(SCRIPT.parents[1] / "buildlog/record.py"),
        })
        admission = caller_admission(self, self.root, self.environment)
        admission.configure(waiting_pass_seconds=0.05)

        def provider(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            paths = claim_state.StatePaths(self.state)
            allowed = placement.TemporaryExclusion("busy") if mac_test.live_claims(paths) else placement.AllowedHost()
            return private_provider_evidence(admission, key, paths, allowed)

        admission.server.host_probe = provider
        self.watcher = None

    def start_step(self) -> ManagedProcess[bytes]:
        log = self.root / "step.log"
        step = self.enterContext(launch_process(
            [sys.executable, str(self.root / "step.py"), str(self.root), str(log)], env=self.environment,
        ))
        _ = self.info.write_text(f"pgid={step.pid}\nlog={log}\n")
        return step

    def start_watcher(self, modes: str, *, filter_run: bool = False, call_started: str = "1000.5") -> None:
        arguments = self.watcher_arguments(filter_run=filter_run, call_started=call_started)
        # Read the guardian's PID in the child before it executes the watcher.
        self.watcher = self.enterContext(launch_process([
            sys.executable, "-c",
            "import os, sys\n"
            + "python, script, *args = sys.argv[1:]\n"
            + "os.execv(python, [python, script, '--parent-pid', str(os.getppid()), *args])\n",
            *arguments,
        ], env={**self.environment, "TEST_COPY_MODES": modes},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))

    def watcher_arguments(self, *, filter_run: bool = False, call_started: str = "1000.5") -> list[str]:
        arguments = [
            sys.executable, str(SCRIPT),
            "--info", str(self.info), "--result", str(self.result), "--runner", str(self.runner),
            "--settings", str(self.root / "mac_test.conf"), "--repo-root", str(self.repository),
            "--package", "sample", "--call-id", "v-call", "--call-started", call_started,
        ]
        if filter_run:
            arguments.append("--filter-run")
        arguments += ["--", "--no-fail-fast", "--workspace"]
        return arguments

    def wait_until(self, condition: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + COPY_FIXTURE_WAIT_SECONDS
        while time.monotonic() < deadline:
            if condition():
                return
            if self.watcher is not None and self.watcher.poll() is not None:
                output, _ = self.watcher.communicate(timeout=COPY_FIXTURE_WAIT_SECONDS)
                self.fail(f"The watcher exited {self.watcher.returncode} before {what}: {output}")
            time.sleep(0.01)
        self.fail(f"timed out waiting for {what}")

    def finish_watcher(self, *, terminate: bool) -> dict[str, str]:
        watcher = self.watcher
        assert watcher is not None
        if terminate:
            watcher.terminate()
        output, _ = watcher.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(watcher.returncode, 0, output)
        lines = self.result.read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)

    def runner_events(self) -> list[list[str]]:
        path = self.root / "runner-events.jsonl"
        if not path.exists():
            return []
        return [cast(list[str], json.loads(line)) for line in path.read_text().splitlines()]

    def candidate_active(self) -> bool:
        pid_file = self.root / "runner-pid"
        if pid_file.exists() and Path("/proc", pid_file.read_text()).exists():
            return False
        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            requests = [request for request in admission.server.placement_requests.values()
                        if request.episode.startswith("v-call-copy-")]
            return any(isinstance(reply, wire.PlacementWait) for request in requests
                       for reply in admission.server.handle_request(request))

    def compile_and_wait_for_copies(self, count: int) -> None:
        _ = (self.root / "compile").write_text("go\n")
        self.wait_until(lambda: len(self.runner_events()) >= count, f"{count} copies")

    def test_copy_failure_first_stops_the_natedev_group_and_wins(self) -> None:
        step = self.start_step()
        self.start_watcher("failed")
        self.compile_and_wait_for_copies(1)
        values = self.finish_watcher(terminate=False)
        self.assertEqual(step.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS), 143)
        self.assertTrue((self.root / "terminated").exists())
        self.assertTrue(Path(f"{self.info}.stopped").exists())
        self.assertEqual((values["copy"], values["copy_count"], values["mac"], values["runner_status"],
                          values["stopped_natedev"], values["seconds"]), ("won", "1", "failed", "42", "1", "4.5"))
        self.assertGreater(float(values["natedev_s_at_end"]), 0.0)
        self.assertGreaterEqual(float(values["copy_s"]), 0.0)
        arguments = self.runner_events()[0]
        self.assertEqual(arguments[:2], ["run", "--copy"])
        self.assertEqual(arguments[arguments.index("--package") + 1], "sample")
        self.assertEqual(arguments[arguments.index("--call-id") + 1], "v-call")
        self.assertEqual(arguments[arguments.index("--") + 1:], ["--no-fail-fast", "--workspace"])
        self.assertNotIn("--filter-run", arguments)
        self.assertFalse(self.candidate_active())

    def test_filtered_copy_pass_first_wins(self) -> None:
        step = self.start_step()
        self.start_watcher("passed", filter_run=True)
        self.compile_and_wait_for_copies(1)
        values = self.finish_watcher(terminate=False)
        self.assertEqual(step.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS), 143)
        self.assertEqual((values["copy"], values["mac"], values["runner_status"], values["stopped_natedev"]),
                         ("won", "passed", "0", "1"))
        self.assertIn("--filter-run", self.runner_events()[0])

    def test_full_copy_pass_first_wins(self) -> None:
        step = self.start_step()
        self.start_watcher("passed")
        self.compile_and_wait_for_copies(1)
        values = self.finish_watcher(terminate=False)
        self.assertEqual(step.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS), 143)
        self.assertEqual((values["copy"], values["mac"], values["runner_status"], values["stopped_natedev"]),
                         ("won", "passed", "0", "1"))
        self.assertNotIn("--filter-run", self.runner_events()[0])

    def test_natedev_first_stops_the_running_copy(self) -> None:
        step = self.start_step()
        self.start_watcher("hold")
        self.compile_and_wait_for_copies(1)
        self.wait_until((self.root / "runner-ready").exists, "the copy to run")
        values = self.finish_watcher(terminate=True)
        self.assertTrue((self.root / "runner-stopped").exists())
        self.assertEqual((values["copy"], values["copy_count"]), ("natedev_won", "1"))
        self.assertNotIn("mac", values)
        self.assertIsNone(step.poll())

    def test_cancel_unavailable_preserves_the_settled_report(self) -> None:
        from scripts.build_queue import admission_client

        fixture = caller_admission(self, self.root, self.environment)
        submitted = placement_request(fixture)
        request = copy_watch.WatchRequest(
            info=self.info, result=self.result, runner=self.runner,
            settings=self.root / "mac_test.conf", repo_root=self.repository,
            package="sample", call_id="settled-copy", call_started=1.0,
            filter_run=False, nextest_words=(),
        )
        report = copy_watch.WatchReport("natedev_won", 4.5, 1, "6.0")
        arguments = copy_watch.CliArguments()
        arguments.parent_pid = os.getpid()

        def settled(watch: copy_watch.Watch, _wakeup: copy_watch.Wakeup) -> copy_watch.WatchReport:
            watch.placement = copy_watch.QueuedCopyPlacement(submitted)
            return report

        errors = io.StringIO()
        with (mock.patch.object(argparse.ArgumentParser, "parse_args", return_value=arguments),
              mock.patch.object(copy_watch, "request_from_arguments", return_value=request),
              mock.patch.object(eligibility, "repository_identity", return_value=eligibility.KnownRepository("repo")),
              mock.patch.object(copy_watch.Watch, "run", settled),
              mock.patch.object(admission_client, "cancel_placement",
                                side_effect=wire.AdmissionUnavailable("fixture cancellation unavailable")) as cancel,
              mock.patch("sys.stderr", errors)):
            self.assertEqual(copy_watch.main(), 0)
        self.assertEqual(self.result.read_text(), copy_watch.result_text(report))
        cancel.assert_called_once()
        cancellation = cast(wire.CancelPlacement, cancel.call_args.args[0])
        self.assertEqual((cancellation.episode, cancellation.owner, cancellation.reason),
                         (submitted.episode, submitted.owner, "copy watcher ended"))
        self.assertEqual(errors.getvalue(),
                         "copy_watch: cannot cancel placement: fixture cancellation unavailable\n")

    def test_a_copy_that_gives_way_may_become_a_copy_again(self) -> None:
        _ = self.start_step()
        self.start_watcher("gave_way,hold")
        self.compile_and_wait_for_copies(2)
        self.wait_until((self.root / "runner-ready").exists, "the second copy to run")
        values = self.finish_watcher(terminate=True)
        self.assertEqual((values["copy"], values["copy_count"]), ("natedev_won", "2"))

    def test_gave_way_is_the_outcome_when_no_copy_follows(self) -> None:
        _ = self.start_step()
        self.start_watcher("gave_way+busy")
        self.compile_and_wait_for_copies(1)
        self.wait_until(self.candidate_active, "the call to be a candidate again")
        values = self.finish_watcher(terminate=True)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual((values["copy"], values["copy_count"]), ("gave_way", "1"))

    def test_a_final_decline_ends_copies_and_a_busy_decline_does_not(self) -> None:
        release = self.root / "decline-release"
        os.mkfifo(release)
        admission = caller_admission(self, self.root, self.environment)
        handle = admission.server.handle_request
        candidate_ended = threading.Event()

        def observe(request: wire.Request,
                    connection: admission_service.Connection | admission_service.NoConnection = admission_service.NO_CONNECTION
                    ) -> list[wire.Reply]:
            replies = handle(request, connection)
            if (isinstance(request, wire.CancelPlacement) and request.episode.startswith("v-call-copy-")
                    and request.reason == "copy candidate ended" and replies == [wire.Ok()]):
                candidate_ended.set()
            return replies

        _ = self.start_step()
        with mock.patch.object(admission.server, "handle_request", side_effect=observe):
            self.start_watcher("wait_declined")
            self.compile_and_wait_for_copies(1)
            with release.open("rb+", buffering=0) as pipe:
                self.assertEqual(pipe.write(b"x"), 1)
                self.assertTrue(candidate_ended.wait(COPY_FIXTURE_WAIT_SECONDS), "the copy candidate did not end")
        self.wait_until(lambda: not self.candidate_active(), "candidacy to end")
        values = self.finish_watcher(terminate=True)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual((values["copy"], values["copy_count"]), ("declined", "1"))

        (self.root / "runner-events.jsonl").unlink()
        self.start_watcher("declined:busy,hold")
        self.compile_and_wait_for_copies(2)
        self.wait_until((self.root / "runner-ready").exists, "the second copy to run")
        values = self.finish_watcher(terminate=True)
        self.assertEqual((values["copy"], values["copy_count"]), ("natedev_won", "2"))

    def test_lost_copy_is_recorded_lost(self) -> None:
        _ = self.start_step()
        self.start_watcher("lost+busy")
        self.compile_and_wait_for_copies(1)
        self.wait_until(self.candidate_active, "the call to be a candidate again")
        values = self.finish_watcher(terminate=True)
        self.assertEqual((values["copy"], values["copy_count"]), ("lost", "1"))

    def test_copy_failure_after_natedev_ended_leaves_natedev_result(self) -> None:
        step = self.start_step()
        self.start_watcher("wait_failed")
        self.compile_and_wait_for_copies(1)
        self.wait_until((self.root / "runner-ready").exists, "the copy to run")
        _ = (self.root / "finish").write_text("go\n")
        self.assertEqual(step.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS), 0)
        _ = (self.root / "release-runner").write_text("go\n")
        values = self.finish_watcher(terminate=False)
        self.assertEqual((values["copy"], values["copy_count"]), ("natedev_won", "1"))
        self.assertNotIn("stopped_natedev", values)
        self.assertFalse(Path(f"{self.info}.stopped").exists())

    def test_tests_started_ends_candidacy_before_the_mac_frees(self) -> None:
        claims = self.state / "claims"
        claims.mkdir(parents=True)
        _ = (claims / "repo.json").write_text(self.environment["TEST_BUSY_CLAIM"])
        _ = self.start_step()
        self.start_watcher("failed")
        _ = (self.root / "compile").write_text("go\n")
        self.wait_until(self.candidate_active, "the call to be a candidate")
        _ = (self.root / "tests").write_text("go\n")
        self.wait_until(lambda: not self.candidate_active(), "candidacy to end")
        (claims / "repo.json").unlink()
        time.sleep(SETTLE_S)
        values = self.finish_watcher(terminate=True)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(values, {"copy": "", "copy_s": "", "copy_count": "", "natedev_s_at_end": ""})

    def test_a_newer_live_candidate_takes_the_copy(self) -> None:
        for poll_s in ("0.05", "3600"):
            with self.subTest(poll_s=poll_s):
                self.environment["BUILD_TARGETS_POLL_S"] = poll_s
                for name in ("compile", "runner-events.jsonl", "runner-ready", "runner-stopped", "runner-pid", "step.log"):
                    (self.root / name).unlink(missing_ok=True)
                admission = caller_admission(self, self.root, self.environment)
                with admission.loop_turn():
                    newer = placement_request(admission)
                    # The newer copy competes only for the exact destination of the call, repository key included.
                    mirror = claim_state.mac_repository_identity(str(self.repository))
                    assert isinstance(mirror, claim_state.ResolvedMacMirror)
                    scope = claim_state.RepositoryScope(mirror.mirror_name, mirror.key)
                    destination = placement.PlacementDestination("mac", "mac", "mac", scope)
                    newer = replace(newer, episode=f"v-newer-{poll_s}", purpose=placement.SpeculativeCopy("newer-parent", 2000.0),
                        constraints=replace(newer.constraints, candidates=(placement.PlacementCandidate(destination),)))
                    _ = admission.server.handle_request(newer)
                step = self.start_step()
                self.start_watcher("hold", call_started="1000,5")
                _ = (self.root / "compile").write_text("go\n")
                self.wait_until(self.candidate_active, "the call to be a candidate")
                time.sleep(SETTLE_S)
                self.assertEqual(self.runner_events(), [])
                _ = admission.completed_queue_change(wire.CancelPlacement("cancel-newer", newer.episode, newer.owner, "ended"))
                self.wait_until(lambda: len(self.runner_events()) == 1, "the copy")
                self.wait_until((self.root / "runner-ready").exists, "the copy to run")
                values = self.finish_watcher(terminate=True)
                self.assertEqual(values["copy"], "natedev_won")
                step.close()

    def test_a_running_copy_blocks_copies_of_other_calls(self) -> None:
        # A copy claim holds the Mac against other copies: free-now --copy says busy.
        claims = self.state / "claims"
        claims.mkdir(parents=True)
        busy = cast(dict[str, object], json.loads(self.environment["TEST_BUSY_CLAIM"]))
        busy["copy"] = True
        _ = (claims / "repo.json").write_text(json.dumps(busy))
        _ = self.start_step()
        self.start_watcher("failed")
        _ = (self.root / "compile").write_text("go\n")
        self.wait_until(self.candidate_active, "the call to be a candidate")
        time.sleep(SETTLE_S)
        values = self.finish_watcher(terminate=True)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(values["copy"], "")

    def test_signal_ends_the_watcher_at_once(self) -> None:
        # A busy Mac keeps the copy from starting; candidacy shows the handlers are set.
        claims = self.state / "claims"
        claims.mkdir(parents=True)
        _ = (claims / "repo.json").write_text(self.environment["TEST_BUSY_CLAIM"])
        _ = self.start_step()
        self.start_watcher("failed")
        _ = (self.root / "compile").write_text("go\n")
        self.wait_until(self.candidate_active, "the call to be a candidate")
        started = time.monotonic()
        watcher = self.watcher
        assert watcher is not None
        watcher.send_signal(signal.SIGHUP)
        _ = watcher.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(self.result.read_text(), "copy=\ncopy_s=\ncopy_count=\nnatedev_s_at_end=\n")

    def assert_parent_loss_stops_watcher(self, *, running_copy: bool, before_start: bool = False) -> None:
        if not running_copy:
            claims = self.state / "claims"
            claims.mkdir(parents=True)
            _ = (claims / "repo.json").write_text(self.environment["TEST_BUSY_CLAIM"])
        _ = self.start_step()
        self.result = self.root / "removed-results" / "result"
        self.result.parent.mkdir()
        if before_start:
            self.result.parent.rmdir()
        # The watcher and its runner inherit this parent's output pipe.
        # EOF shows that both processes closed the pipe.
        # The delayed wrapper starts the watcher after its parent exits.
        with launch_process([
            sys.executable, "-c",
            "import os, signal\n"
            + 'signal.alarm(int(os.environ["TEST_HANG_GUARD_SECS"]))\n'
            + "import subprocess, sys\n"
            + "sys.argv[3:3] = ['--parent-pid', str(os.getpid())]\n"
            + ("child = subprocess.Popen([sys.executable, '-c', "
               + repr("import os, signal\n"
                      + 'signal.alarm(int(os.environ["TEST_HANG_GUARD_SECS"]))\n'
                      + "import sys, time\n"
                      + "parent = int(sys.argv[1])\n"
                      + "while os.getppid() == parent: time.sleep(0.01)\n"
                      + "os.execv(sys.executable, [sys.executable, *sys.argv[3:]])\n")
               + ", str(os.getpid()), *sys.argv[1:]])\n"
               if before_start else "child = subprocess.Popen(sys.argv[1:])\n")
            + "print(child.pid, flush=True)\n"
            + ("" if before_start else "signal.pause()\n"),
            *self.watcher_arguments(),
        ], env={**self.environment, "TEST_COPY_MODES": "hold"},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as parent:
            assert parent.stdout is not None
            watcher_pid = int(cast(str, parent.stdout.readline()))
            if not before_start:
                _ = (self.root / "compile").write_text("go\n")
                if running_copy:
                    self.wait_until((self.root / "runner-ready").exists, "the copy to run")
                else:
                    self.wait_until(self.candidate_active, "the watcher to be ready")
                self.result.parent.rmdir()
            started = time.monotonic()
            if not before_start:
                parent.kill()
            output, _ = parent.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertLess(time.monotonic() - started, 4.0)
            self.assertNotIn("Traceback", output)
            self.assertTrue(self.result.exists())
            self.assertFalse(self.candidate_active(), f"watcher {watcher_pid} left its candidate")
            if running_copy:
                self.assertTrue((self.root / "runner-stopped").exists())

    def test_parent_killed_ends_the_watcher_at_once(self) -> None:
        self.assert_parent_loss_stops_watcher(running_copy=False)

    def test_parent_killed_stops_a_running_copy(self) -> None:
        self.assert_parent_loss_stops_watcher(running_copy=True)

    def test_parent_already_exited_before_watcher_initializes(self) -> None:
        self.assert_parent_loss_stops_watcher(running_copy=False, before_start=True)

    def test_missing_parent_pid_is_an_argument_error(self) -> None:
        arguments = self.watcher_arguments()
        errors = io.StringIO()
        with mock.patch("sys.stderr", errors), self.assertRaises(SystemExit) as failure:
            _ = copy_watch.parser().parse_args(arguments[2:])
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("--parent-pid", errors.getvalue())
        self.assertFalse(self.result.exists())


if __name__ == "__main__":
    _ = unittest.main()
