"""Prove build recovery after the operator restarts the Mac."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Literal, Protocol, override
from uuid import uuid4

from scripts.build_queue import admission_client, admission_records, admission_wire, execution_identity, named_machines
from scripts.build_queue.placement import Pending, Settled
from scripts.build_queue.scope_activity import LiveBuildRun
from scripts.build_targets import mac_linux
from scripts.buildlog import mac_idle, mac_idle_alert, machine_watch
from scripts.lib import conf, process_group
from scripts.lib.build_steps import GATE_RESULT_UNKNOWN_STATUS
from scripts.mac_test import claim_state, eligibility, mac_test, offload

SCRIPTS = Path(__file__).resolve().parents[1]
# Verify returns this status when the Mac run is lost and cleanup is unconfirmed.
NATIVE_MAC_LOST_STATUS = 2
type ProofTarget = Literal["mac", "mac-linux"]


@dataclass(frozen=True)
class MacBoot:
    hardware_uuid: str
    boot_uuid: str


@dataclass(frozen=True)
class TestCommand:
    target: ProofTarget
    repo: Path
    argv: tuple[str, ...]


@dataclass(frozen=True)
class TestPlan:
    native: TestCommand
    guest: TestCommand


@dataclass(frozen=True)
class ProofLimits:
    start: float
    restart: float
    recovery: float
    poll: float


class TestProcess(Protocol):
    def poll(self) -> int | None: ...


@dataclass(frozen=True)
class NativeVerifyCall:
    text: str


@dataclass(frozen=True)
class SubmittedTest:
    target: ProofTarget
    identity: NativeVerifyCall | execution_identity.RunIdentity
    process: TestProcess


@dataclass(frozen=True)
class StartedAttempt:
    episode: str
    attempt: str


class ProofClock(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float, /) -> None: ...


class ProofFailure(RuntimeError):
    def __init__(self, check: str, evidence: str) -> None:
        super().__init__(f"{check}: {evidence}")


class ProofHost(Protocol):
    def mac_boot(self, budget: float) -> MacBoot | Pending: ...

    def guest_answer(self, budget: float) -> Settled | Pending: ...

    def claims_clear(self) -> Settled | Pending: ...

    def alarms_clear(self) -> Settled | Pending: ...

    def submit(self, command: TestCommand, cleanup: ExitStack) -> SubmittedTest: ...

    def running(self) -> tuple[admission_records.RunningStep, ...]: ...

    def native_claims(self) -> tuple[claim_state.HeldClaim, ...]: ...

    def guest_end(self, attempt: StartedAttempt) -> Settled | Pending: ...


def _verified_boot(reply: subprocess.CompletedProcess[str]) -> MacBoot | Pending:
    if reply.returncode:
        return Pending(reply.stderr.strip() or f"SSH exited {reply.returncode}")
    fields = reply.stdout.split()
    if len(fields) == 2:
        hardware, boot = map(claim_state.mac_machine_id, fields)
        if hardware is not None and boot is not None:
            return MacBoot(hardware, boot)
    return Pending("the Mac did not return two valid UUIDs")


def machine_notice(path: Path) -> Settled | Pending:
    saved = machine_watch.read_notice(path)
    if isinstance(saved, machine_watch.NoSavedNotice):
        try:
            _ = path.stat()
        except FileNotFoundError:
            return Settled()
        except OSError as error:
            return Pending(f"cannot read the notice at {path}: {error}")
        return Pending(f"cannot read the notice at {path}")
    return Pending(f"{path} has a {saved['kind']} notice since {saved['since']}")


class LiveProofHost(ProofHost):
    def __init__(self) -> None:
        registry = conf.read("build_targets")
        target = eligibility.configured_ssh_target("mac")
        self.native: eligibility.SshProbeSettings = eligibility.probe_settings(conf.read(target.settings), registry)
        self.guest: mac_linux.GuestSettings = mac_linux.read_settings(registry)
        if self.guest.ssh_hops[0] != self.native.host:
            raise ValueError(f"the guest uses {self.guest.ssh_hops[0]}, but the Mac probe uses {self.native.host}")

    @override
    def mac_boot(self, budget: float) -> MacBoot | Pending:
        timeout = min(budget, self.native.probe_timeout_s)
        if timeout <= 0:
            return Pending("the Mac probe deadline passed")
        program = offload.MAC_MACHINE_ID_PROGRAM + """
import sys
timeout = float(sys.argv[1])
hardware = mac_machine_id(timeout)
boot = subprocess.check_output(
    ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], text=True, timeout=timeout)
print(hardware, boot.strip())
"""
        command = shlex.join(("python3", "-c", program, str(timeout)))
        ssh = offload.ssh_prefix(self.native)
        ssh[1:1] = ["-o", "StrictHostKeyChecking=yes", "-o", "ControlPath=none"]
        try:
            return _verified_boot(offload.run_probe_ssh([*ssh, command], timeout, errors="replace"))
        except (OSError, subprocess.SubprocessError) as error:
            return Pending(str(error))

    @override
    def guest_answer(self, budget: float) -> Settled | Pending:
        command = self.guest.command("true", diagnose_connect=False)
        try:
            reply = mac_linux.run_guest_ssh(command, min(budget, self.native.probe_timeout_s))
        except (OSError, subprocess.SubprocessError) as error:
            return Pending(str(error))
        if reply.returncode:
            return Pending(reply.stderr.strip() or f"guest SSH exited {reply.returncode}")
        return Settled()

    @override
    def claims_clear(self) -> Settled | Pending:
        for target in ("mac", "mac-linux"):
            paths = mac_test.state_paths(target)
            try:
                for claim in claim_state.read_claims(paths):
                    if mac_test.run_is_kept(claim.record):
                        return Pending(f"{claim.path} keeps {claim.record['what']}")
                if fences := claim_state.read_lost_mac_fences(paths):
                    return Pending(f"{fences[0].path} holds an unresolved dispatch fence")
            except claim_state.StateReadError as error:
                return Pending(f"{target}: {error}")
        return Settled()

    @override
    def alarms_clear(self) -> Settled | Pending:
        paths = machine_watch.watch_paths()
        alert = mac_idle_alert.read_alert(paths.mac.state / "alert.json")
        if isinstance(alert, mac_idle_alert.UnreadableAlert):
            return Pending(f"Mac idle alert: {alert.reason}")
        if isinstance(alert, dict):
            if alert["state"] == "unreadable":
                return Pending(f"Mac idle alert: {alert['detail']}")
            if not mac_idle.push_retired(alert, False):
                return Pending(f"the Mac idle alert has {alert['waiting']} waiting steps since {alert['since']}")
        for target in ("mac", "mac-linux"):
            notice = machine_notice(paths.state / f"{target}.json")
            if isinstance(notice, Pending):
                return notice
        return Settled()

    @override
    def submit(self, command: TestCommand, cleanup: ExitStack) -> SubmittedTest:
        environment = os.environ.copy()
        # Each command must own its queue request and report its own exit status.
        inherited = ("BUILDLOG_RUN", "BUILDLOG_GATE_TARGETS", "BUILDLOG_PREPARED_COPY",
                     "BUILDLOG_SELECTED_LOCAL_GRANT", admission_client.RESERVED_STEP_ENV)
        for name in os.environ:
            if name in inherited or name.startswith(("BUILDLOG_FIRST_STEP_", "BUILDLOG_PLACEMENT_")):
                del environment[name]
        environment["UNIT_DETACHED_RUN"] = "1"
        argv = command.argv
        if command.target == "mac-linux":
            environment["BUILDLOG_GATE_TARGETS"] = command.target
        else:
            argv = (*argv, "--mac", f"Mac restart proof {uuid4().hex}")
        process = subprocess.Popen(argv, cwd=command.repo, env=environment, start_new_session=True,
                                   stdin=subprocess.DEVNULL)
        _ = cleanup.callback(process_group.stop_process_group, process)
        if command.target == "mac":
            return SubmittedTest(command.target, NativeVerifyCall(shlex.join(("verify", *argv[1:]))), process)
        start = admission_records.process_start_time(process.pid)
        if start is None:
            raise OSError(f"the {command.target} test has no live queue identity")
        return SubmittedTest(command.target, execution_identity.RunIdentity(process.pid, start), process)

    @override
    def running(self) -> tuple[admission_records.RunningStep, ...]:
        return admission_client.view().view.running

    @override
    def native_claims(self) -> tuple[claim_state.HeldClaim, ...]:
        return claim_state.read_claims(mac_test.state_paths("mac"))

    @override
    def guest_end(self, attempt: StartedAttempt) -> Settled | Pending:
        return mac_linux.settlement(attempt.episode, int(attempt.attempt, 16))


def _check[T](name: str, read: Callable[[], T]) -> T:
    try:
        return read()
    except (OSError, ValueError, subprocess.SubprocessError, admission_wire.AdmissionUnavailable,
            mac_linux.GuestUnavailable) as error:
        raise ProofFailure(name, str(error)) from error


def _required[T](name: str, evidence: T | Pending) -> T:
    if isinstance(evidence, Pending):
        raise ProofFailure(name, evidence.reason)
    return evidence


def _await[T](clock: ProofClock, poll: float, seconds: float, name: str,
              read: Callable[[], T | Pending]) -> T:
    deadline = clock.monotonic() + seconds
    last = "no reading"
    while clock.monotonic() < deadline:
        result = _check(name, read)
        if not isinstance(result, Pending):
            if clock.monotonic() <= deadline:
                return result
            last = "the answer arrived after the deadline"
            break
        last = result.reason
        clock.sleep(max(0, min(poll, deadline - clock.monotonic())))
    raise ProofFailure(name, f"timed out after {seconds:g} s. {last}")


def _belongs_to(step: admission_records.RunningStep, test: SubmittedTest) -> bool:
    if step.assignment_target != test.target:
        return False
    identity = test.identity
    if isinstance(identity, NativeVerifyCall):
        return isinstance(step.verify, admission_records.VerifyCall) and step.verify.call == identity.text
    owner = step.owner_run
    return isinstance(owner, LiveBuildRun) and (owner.pid, owner.start_time) == (identity.pid, identity.start_time)


def _running_attempts(
    test: SubmittedTest, running: Sequence[admission_records.RunningStep],
) -> Iterator[tuple[admission_records.RunningStep, StartedAttempt]]:
    for step in running:
        if not _belongs_to(step, test) or step.started_at <= 0 or not step.mac_placement:
            continue
        episode, _, attempt = step.mac_placement.partition("/")
        if episode and attempt:
            yield step, StartedAttempt(episode, attempt)


def _observe_start(host: ProofHost, test: SubmittedTest,
                   running: Sequence[admission_records.RunningStep]) -> StartedAttempt | Pending:
    for step, attempt in _running_attempts(test, running):
        if test.target == "mac-linux" and step.confirmed_guest is None:
            continue
        if test.target == "mac":
            identity = claim_state.ClaimIdentity(execution_identity.assigned_claim_id(attempt.episode, attempt.attempt),
                                                 attempt.episode, attempt.attempt)
            if not any("remote_host" in claim.record and not mac_test.run_is_kept(claim.record)
                       and claim_state.claim_identity(claim.record) == identity for claim in host.native_claims()):
                continue
        return attempt
    return Pending(f"{test.target} test has no confirmed start")


def _require_running(test: SubmittedTest, check: str) -> None:
    status = test.process.poll()
    if status is not None:
        raise ProofFailure(check, f"{test.target} test exited {status} before the restart")


def _both_started(host: ProofHost, native: SubmittedTest,
                  guest: SubmittedTest) -> tuple[StartedAttempt, StartedAttempt] | Pending:
    running = host.running()
    for test in (native, guest):
        _require_running(test, "initial tests")
    mac_start = _observe_start(host, native, running)
    guest_start = _observe_start(host, guest, running)
    if isinstance(mac_start, Pending):
        return mac_start
    if isinstance(guest_start, Pending):
        return guest_start
    return mac_start, guest_start


def _new_boot(initial: MacBoot, reading: MacBoot | Pending, native: SubmittedTest,
              guest: SubmittedTest) -> MacBoot | Pending:
    if isinstance(reading, Pending):
        return reading
    if reading.hardware_uuid != initial.hardware_uuid:
        raise ProofFailure("new Mac boot", f"expected hardware {initial.hardware_uuid}, got {reading.hardware_uuid}")
    if reading.boot_uuid == initial.boot_uuid:
        for test in (native, guest):
            _require_running(test, "new Mac boot")
        return Pending(f"the Mac still reports boot {initial.boot_uuid}")
    return reading


def _ended(test: SubmittedTest, check: str) -> Settled | Pending:
    status = test.process.poll()
    if status is None:
        return Pending(f"{test.target} test still runs")
    if status != 0:
        raise ProofFailure(check, f"the {test.target} command exited {status}")
    return Settled()


def _settled_tests(host: ProofHost, native: SubmittedTest, guest: SubmittedTest,
                   mac_start: StartedAttempt, guest_start: StartedAttempt,
                   restarted_tests: set[ProofTarget]) -> Settled | Pending:
    check = "original tests after restart"
    running = host.running()
    pending: list[str] = []
    for test, initial, lost_status in ((native, mac_start, NATIVE_MAC_LOST_STATUS),
                                       (guest, guest_start, GATE_RESULT_UNKNOWN_STATUS)):
        if any(attempt != initial for _, attempt in _running_attempts(test, running)):
            restarted_tests.add(test.target)
        status = test.process.poll()
        if status is None:
            pending.append(f"{test.target} test still runs")
        elif status == 0:
            if test.target not in restarted_tests:
                raise ProofFailure(check, f"the {test.target} test exited 0 without a new attempt")
        elif status != lost_status:
            raise ProofFailure(check, f"the {test.target} command exited {status}")
    if pending:
        return Pending(pending[0])
    result = host.guest_end(guest_start)
    if isinstance(result, Pending):
        return Pending(f"mac-linux attempt {guest_start.attempt}: {result.reason}")
    for step in running:
        if _belongs_to(step, native) or _belongs_to(step, guest):
            return Pending(f"{step.assignment_target} still holds queue work for the original test")
    return Settled()


def _submit(host: ProofHost, command: TestCommand, cleanup: ExitStack) -> SubmittedTest:
    return _check(f"{command.target} test submission", lambda: host.submit(command, cleanup))


def run_proof(host: ProofHost, tests: TestPlan, limits: ProofLimits, *, clock: ProofClock = time) -> int:
    try:
        initial = _required("start Mac answer", _check("start Mac answer", lambda: host.mac_boot(limits.start)))
        _ = _required("start mac-linux answer", _check("start mac-linux answer", lambda: host.guest_answer(limits.start)))
        _ = _required("start kept claims", _check("start kept claims", host.claims_clear))
        _ = _required("start machine alarms", _check("start machine alarms", host.alarms_clear))
        with ExitStack() as cleanup:
            native = _submit(host, tests.native, cleanup)
            guest = _submit(host, tests.guest, cleanup)
            mac_start, guest_start = _await(clock, limits.poll, limits.start, "initial tests",
                                            lambda: _both_started(host, native, guest))
            current = _required("Mac boot before restart", _check("Mac boot before restart",
                                                                  lambda: host.mac_boot(limits.start)))
            if initial != current:
                raise ProofFailure("Mac boot before restart", f"expected {initial}, got {current}")
            for test in (native, guest):
                _require_running(test, "initial tests")
            print(f"Mac attempt {mac_start.attempt}. mac-linux attempt {guest_start.attempt}.", flush=True)
            print("restart the Mac now", flush=True)
            restart_deadline = clock.monotonic() + limits.restart
            _ = _await(clock, limits.poll, limits.restart, "new Mac boot",
                       lambda: _new_boot(initial, host.mac_boot(restart_deadline - clock.monotonic()), native, guest))
            restarted_tests: set[ProofTarget] = set()
            _ = _await(clock, limits.poll, limits.recovery, "original tests after restart",
                       lambda: _settled_tests(host, native, guest, mac_start, guest_start, restarted_tests))
            _ = _await(clock, limits.poll, limits.recovery, "kept claims after restart",
                       host.claims_clear)
            native_fresh = _submit(host, tests.native, cleanup)
            guest_fresh = _submit(host, tests.guest, cleanup)
            _ = _await(clock, limits.poll, limits.recovery, "new Mac test",
                       lambda: _ended(native_fresh, "new Mac test"))
            _ = _await(clock, limits.poll, limits.recovery, "new mac-linux test",
                       lambda: _ended(guest_fresh, "new mac-linux test"))
            _ = _await(clock, limits.poll, limits.recovery, "kept claims after new tests",
                       host.claims_clear)
            _ = _await(clock, limits.poll, limits.recovery, "machine alarms after restart",
                       host.alarms_clear)
    except ProofFailure as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("FAIL restart proof interrupted", file=sys.stderr)
        return 1
    print("PASS")
    return 0


def _seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("use a positive finite number of seconds")
    return seconds


class ProofArguments(argparse.Namespace):
    def __init__(self) -> None:
        super().__init__()
        self.mac_repo: Path = Path()
        self.mac_package: str = ""
        self.guest_repo: Path = Path()
        self.guest_module: str = ""
        self.start_seconds: float = 0
        self.restart_seconds: float = 0
        self.recovery_seconds: float = 0
        self.poll_seconds: float = 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    _ = parser.add_argument("--mac-repo", type=Path, required=True)
    _ = parser.add_argument("--mac-package", required=True)
    _ = parser.add_argument("--guest-repo", type=Path, required=True)
    _ = parser.add_argument("--guest-module", required=True)
    _ = parser.add_argument("--start-seconds", type=_seconds, required=True)
    _ = parser.add_argument("--restart-seconds", type=_seconds, required=True)
    _ = parser.add_argument("--recovery-seconds", type=_seconds, required=True)
    _ = parser.add_argument("--poll-seconds", type=_seconds, required=True)
    args = ProofArguments()
    _ = parser.parse_args(argv, namespace=args)
    role = named_machines.local_caller_role(os.getpid(), Path("/proc"))
    if isinstance(role, named_machines.NotShowrunner):
        print(f"FAIL start queue authority: {named_machines.refusal(('mac-linux',), role)}", file=sys.stderr)
        return 1
    try:
        host = _check("start target settings", LiveProofHost)
    except ProofFailure as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    tests = TestPlan(
        TestCommand("mac", args.mac_repo.expanduser(),
                    (str(SCRIPTS / "direct/verify.sh"), "test", args.mac_package, "--no-cache")),
        TestCommand("mac-linux", args.guest_repo.expanduser(),
                    (str(SCRIPTS / "lib/py"), str(SCRIPTS / "production/gate.py"), "--tests-only",
                     "--module", args.guest_module)),
    )
    return run_proof(host, tests, ProofLimits(args.start_seconds, args.restart_seconds,
                                            args.recovery_seconds, args.poll_seconds))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
