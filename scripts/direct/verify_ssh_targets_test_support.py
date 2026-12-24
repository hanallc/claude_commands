"""Build private fixtures for the SSH target tests."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

import json
import os
from pathlib import Path
from dataclasses import dataclass
import subprocess
import time
from unittest import mock
from typing import Callable, TypedDict, cast, override

from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission, caller_provider_controls, fixture_candidates
from scripts.build_queue import admission_protocol as wire, admission_service as service, placement
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture, GIT_STUB, install_fixed_cargo
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, fake_memory_readings, write_config_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


REPOSITORY = Path(__file__).resolve().parents[2]
MAC_TEST_SCRIPT = REPOSITORY / "scripts/mac_test/mac_test.py"


class SshRunnerEvent(TypedDict):
    target: str
    owner: int
    slot: int
    reserved: bool
    same_path: bool
    queued_at: str
    memory_reservation: str
    actions: list[str]
    entry_claim_ids: list[str]
    adopted_claim_ids: list[str]
    remaining_claim_ids: list[str]
    mode: str
    result_type: str
    clock: str
    holder: str
    remote_output: str
    remote_status: int
    token_held: bool
    pinned: str


class CompletedMemoryHook(TypedDict):
    left: bool
    clock: str
    attempts: int


@dataclass(frozen=True)
class ReleaseMemoryAtWait:
    """Release local memory when a real queue wait occurs."""


RELEASE_MEMORY_AT_WAIT = ReleaseMemoryAtWait()


QUEUED_MEMORY_OBSERVER = r'''
import json
import os
from pathlib import Path
import sys
from unittest import mock

with open(Path(os.environ["TEST_SOURCE_REPO"]) / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.build_queue import admission_client, admission_protocol as wire, placement
from scripts.lib.atomic_file import write_text_atomic


def main(arguments):
    root = Path(os.environ["TEST_RUNNER_STATE"])
    request_placement = admission_client.request_placement

    def observe(request, **options):
        reply = request_placement(request, **options)
        events = root / "ssh-events.jsonl"
        attempts = len(events.read_text().splitlines()) if events.exists() else 0
        if attempts < int(os.environ.get("TEST_OBSERVE_AFTER_ATTEMPTS", "0")):
            return reply
        sequence = len(tuple(root.glob("memory-hook-[0-9]*")))
        if (isinstance(reply, wire.PlacementWait) and isinstance(reply.wait, wire.Wait)
                and reply.eligibility
                and not any(isinstance(candidate.eligibility, placement.EvidenceNeeded) for candidate in reply.eligibility)):
            left = False
        elif isinstance(reply, wire.Assignment) and sequence:
            left = True
        else:
            return reply
        clock = os.environ.get("TEST_ROUTING_CLOCK", "")
        event = {"left": left, "clock": Path(clock).read_text() if clock else "", "attempts": attempts,
                 "episode": request.episode,
                 "attempt": reply.assignment.attempt if isinstance(reply, wire.Assignment) else ""}
        if not left:
            with (root / "memory-polls.jsonl").open("a") as output:
                output.write(json.dumps(event) + "\n")
        write_text_atomic(root / f"memory-hook-{sequence + 1}", json.dumps(event))
        if not (root / "memory-hook-settled").exists():
            with (root / "memory-hook-ack").open() as acknowledgment:
                assert acknowledgment.read(len("continue")) == "continue"
        return reply

    with mock.patch.object(admission_client, "request_placement", side_effect=observe):
        return admission_client.main(arguments)
'''


SSH_RUNNER = r'''
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from contextlib import redirect_stdout
from dataclasses import replace
from unittest import mock

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.mac_test import command_capture, eligibility, offload, mac_test, claim_state
from scripts.build_queue import admission_client, admission_protocol as queue_wire, execution_identity, placement

args = offload.parser().parse_args(namespace=offload.CliArguments())
request = offload.request_from_arguments(args)
config = eligibility.read_config(Path(args.settings))
controller = offload.ProcessController()
root = Path(os.environ["TEST_RUNNER_STATE"])
mode = json.loads(os.environ.get("TEST_SSH_MODES", "{}" )).get(request.target, "passed")
if mode in ("disk-once", "lost-once"):
    mode = "passed" if (root / "ssh-events.jsonl").exists() else mode.removesuffix("-once")
if mode == "post-fetch-cleanup-timeout":
    request = replace(request, fetch=offload.FetchFolder("target/fixture"))
actions = []
adopted_claim_ids = []
initial = mac_test.read_claims(mac_test.state_paths(request.target))
before = {claim.path: claim.record for claim in initial}
reserved = bool(args.claim_owner_pid and any(claim.record["pid"] == args.claim_owner_pid for claim in initial))
same_path = False
remote_output = ""
remote_status = 0

def complete(arguments, attempt):
    global same_path
    parsed = mac_test.parser().parse_args(arguments[2:], namespace=mac_test.CliArguments())
    text = io.StringIO()
    with redirect_stdout(text):
        if isinstance(request.placement, offload.AssignedOffloadRequest):
            assigned = request.placement.assignment
            status = mac_test.command_claim(parsed, mac_test.state_paths(parsed.target), watch_claim=False,
                                            session=assigned.session, assignment=assigned)
        else:
            status = mac_test.command_claim(parsed, mac_test.state_paths(parsed.target), watch_claim=False)
    answer = offload.CommandOutput(status, text.getvalue(), "")
    attempt.answer = offload.read_claim_answer(answer)
    _ = controller.accept_claim_reply(answer)
    actions.append("claim:" + str(status))
    after = mac_test.read_claims(mac_test.state_paths(parsed.target))
    adopted_claim_ids.extend(claim.record["claim_id"] for claim in after if claim.record["pid"] == os.getpid())
    same_path = any(claim.path in before and claim.record["pid"] == os.getpid() for claim in after)

def capture(arguments, deadline=command_capture.NO_COMMAND_TIME_LIMIT):
    if len(arguments) > 2 and arguments[2] in ("release", "give-back"):
        parsed = mac_test.parser().parse_args(arguments[2:], namespace=mac_test.CliArguments())
        actions.append(arguments[2])
        command = mac_test.command_release if arguments[2] == "release" else mac_test.command_give_back
        return offload.CommandOutput(command(parsed, mac_test.state_paths(parsed.target)), "", "")
    versions = {("rustc", "-V"): "rustc fixture",
                ("cargo", "nextest", "--version"): "nextest fixture",
                ("cargo", "mend", "--version"): "mend fixture"}
    if tuple(arguments) in versions:
        return offload.CommandOutput(0, versions[tuple(arguments)] + "\n", "")
    if arguments[0] == "git" and arguments[-2:] == ["rev-parse", "HEAD"]:
        return offload.CommandOutput(0, "fixture-commit\n", "")
    assert arguments[0] == "ssh", arguments
    if arguments[-1] == "true":
        actions.append("reachability")
        return offload.CommandOutput(0, "", "")
    actions.append("probe")
    if mode == "probe-leftovers":
        return offload.CommandOutput(255, "", "host unavailable")
    if mode == "probe-refusal":
        (root / (request.target + ".marker")).touch()
        return offload.CommandOutput(75, "linux_startup=unresolved\n", "")
    wire = "free_gib=1000\nhost=linux-build\nnextest=nextest fixture\n"
    wire += "mend=mend fixture\nscripts_commit=fixture-commit\nrc=0\n"
    if mode == "disk":
        wire = wire.replace("free_gib=1000", "free_gib=0")
    if mode == "version-mismatch":
        wire = wire.replace("nextest=nextest fixture", "nextest=nextest other")
    if mode == "after-probe":
        wire += "mac_cleanup=unconfirmed\n"
        (root / (request.target + ".marker")).touch()
    return offload.CommandOutput(0, wire, "")

def copy_scripts(*arguments):
    actions.append("scripts-copy")
    return True

def copy_source(*arguments):
    actions.append("source-copy")
    if isinstance(request.placement, offload.AssignedOffloadRequest):
        source = request.placement.assignment.source_key
        return offload.CopiedTree(offload.KnownTreeKey(source.key) if isinstance(source, execution_identity.SourceKeyKnown)
                                  else offload.UNAVAILABLE_TREE_KEY)
    return offload.CopiedTree(offload.KnownTreeKey("sent-tree"))

def fetch(*arguments, fence_setup=""):
    if mode != "post-fetch-cleanup-timeout":
        return real_fetch(*arguments, fence_setup=fence_setup)
    assert fence_setup
    assert isinstance(controller.claim_identity, claim_state.ClaimIdentity)
    journal = offload.pending_start_path(request.target, controller.claim_identity, scope_key=controller.claim_scope_key)
    assert journal.is_file(), "The run settled the start fence before fetch"
    actions.append("fetch")
    return offload.Fetched(root / "fetched", 1)

def verdict_lines(verdict):
    channel = controller.native_verdict
    return (channel.prefix + verdict + "\n" if channel is not None else "") + verdict + "\n"

def stream(arguments, *limits):
    global remote_output, remote_status
    actions.append("run")
    if mode == "missing-result-after-authorization":
        (root / "mac-loss-ready").touch()
        os._exit(75)
    if mode in ("cleanup-stream-timeout", "setup-failure-cleanup-timeout") or (
            mode == "post-fetch-cleanup-timeout" and limits and isinstance(limits[0], offload.CleanupOnly)):
        (root / "mac-loss-ready").touch()
        verdict, remote_status = ((offload.MAC_NEXTTEST_SETUP_FAILURE, 101)
                                  if mode == "setup-failure-cleanup-timeout" else ("mac_exit=42", 42))
        remote_output = verdict_lines(verdict)
        program = f"import os, select; print({remote_output!r}, end='', flush=True); "
        if mode == "post-fetch-cleanup-timeout":
            program += "os.close(1); os.close(2); "
        program += "select.select([], [], [])"
        def start(*_args, **options):
            return real_popen([sys.executable, "-I", "-S", "-c", program], **options)
        with mock.patch.object(subprocess, "Popen", side_effect=start):
            return offload.ProcessController.stream_mac_run(controller, arguments, *limits)
    if mode in ("run-refusal", "after-probe"):
        wire, status = "linux_startup=unresolved\n", 75
        (root / (request.target + ".marker")).touch()
    elif mode == "runtime-version-mismatch":
        wire = (request.target + " version mismatch: rustc box=rustc other natedev=rustc fixture; "
                + "nextest box=nextest other natedev=nextest fixture; move the box pins in nixos hosts/linux-build.nix\n"
                + "mac_cleanup=kept\n")
        status = 75
    elif mode in ("lost", "lost-cleanup-timeout"):
        wire, status = "connection lost\n", 255
    else:
        statuses = {"completed-decline": 75, "failed": 42, "post-fetch-cleanup-timeout": 42, "no-tests": 4}
        status = statuses.get(mode, 0)
        cleanup = "kept" if mode == "post-fetch-cleanup-timeout" else "0"
        wire = verdict_lines(f"mac_exit={status}") + f"mac_cleanup={cleanup}\n"
        if isinstance(controller.claim_identity, claim_state.ClaimIdentity):
            command = offload.start_fence_command(controller.claim_identity, request.target,
                settle=True, scope_key=controller.claim_scope_key)
            if arguments[-1].endswith(command + '\nexit "$dispatch_status"'):
                settled = real_run(["bash", "-c", command], capture_output=True,
                                   text=True, check=False, timeout=5)
                assert settled.returncode == 0, settled.stderr
                wire += settled.stdout

    remote_output, remote_status = wire, status

    def start(*_args, **options):
        program = "import sys; sys.stdout.write(sys.argv[1]); sys.exit(int(sys.argv[2]))"
        return real_popen([sys.executable, "-I", "-S", "-c", program, wire, str(status)], **options)
    with mock.patch.object(subprocess, "Popen", side_effect=start):
        return offload.ProcessController.stream_mac_run(controller, arguments, *limits)

real_run = subprocess.run
real_popen = subprocess.Popen
real_fetch = offload.fetch_folder
def commands(arguments, **options):
    if arguments[0] == "ssh":
        actions.append("cleanup")
        if mode in ("cleanup-stream-timeout", "setup-failure-cleanup-timeout", "post-fetch-cleanup-timeout"):
            raise AssertionError("A timed-out stream must not start another cleanup")
        if mode in ("lost-cleanup-timeout", "lost-authorization-reply"):
            (root / "mac-loss-ready").touch()
            assert 0 < options["timeout"] <= 1, options
            raise subprocess.TimeoutExpired(arguments, options["timeout"])
        unresolved = mode in ("probe-refusal", "run-refusal", "after-probe")
        count = 2 if mode in ("probe-leftovers", "retained-leftovers") else 0
        fence = ""
        if not unresolved and count == 0 and isinstance(controller.claim_identity, claim_state.ClaimIdentity):
            fence = "dispatch_start_settled=" + offload.pending_start_key(controller.claim_identity) + "\n"
        return subprocess.CompletedProcess(arguments, 3 if unresolved else 0,
            "" if unresolved else fence + "leftovers=" + str(count) + "\nrc=0\n", "")
    return real_run(arguments, **options)

real_consume = admission_client.consume_permission
def consume(request):
    result = real_consume(request)
    if mode == "lost-authorization-reply" and isinstance(result, queue_wire.FirstAuthorization):
        (root / "mac-loss-ready").touch()
        raise queue_wire.AdmissionUnavailable("the authorization reply was lost")
    return result

started = time.monotonic()
with mock.patch.object(admission_client, "consume_permission", side_effect=consume), \
     mock.patch.object(controller, "complete_claim", side_effect=complete), \
     mock.patch.object(controller, "capture", side_effect=capture), \
     mock.patch.object(controller, "stream_mac_run", side_effect=stream), \
     mock.patch.object(offload, "copy_tracked_scripts", side_effect=copy_scripts), \
     mock.patch.object(offload, "copy_tree_with_key", side_effect=copy_source), \
     mock.patch.object(offload, "fetch_folder", side_effect=fetch), \
     mock.patch.object(offload, "trusted_linux_source", return_value=True), \
     mock.patch.object(subprocess, "run", side_effect=commands):
    result = offload.run_offload(controller, config, request, started)

configured_mode = json.loads(os.environ.get("TEST_SSH_MODES", "{}" )).get(request.target, "passed")
if not configured_mode.endswith("-once"):
    reason = ("unreachable" if isinstance(result, offload.LostMacRun) else
              "busy" if isinstance(result, offload.BusyMacDecline) and controller.attempt_evidence.cleanup != "confirmed" else
              result.reason if isinstance(result, offload.DeclinedMacRun) else "")
    outcome = root / ("provider-outcome-" + request.target + ".json")
    if reason:
        ready = outcome.with_suffix(".ready")
        ready.write_text(json.dumps({"target": request.target, "reason": reason}))
        os.replace(ready, outcome)
    else:
        outcome.unlink(missing_ok=True)

event = dict(target=request.target, owner=args.claim_owner_pid, slot=controller.attempt_evidence.slot,
             token_held=(Path(os.environ["TEST_TOKEN_RECORD"]).exists()
                         and Path(os.environ["TEST_TOKEN_RECORD"]).read_text().strip() == os.environ.get("BUILDLOG_HOLD_PID", "")),
             pinned=os.environ.get("BUILDLOG_PINNED_TARGET", ""),
             reserved=reserved, same_path=same_path, queued_at=os.environ.get("BUILDLOG_MEM_WAIT_SINCE", ""),
             memory_reservation=os.environ.get("BUILDLOG_MEM_RESERVATION", ""), actions=actions, mode=mode,
             entry_claim_ids=[claim.record["claim_id"] for claim in initial],
             adopted_claim_ids=adopted_claim_ids,
             remaining_claim_ids=[claim.record["claim_id"] for claim in mac_test.read_claims(mac_test.state_paths(request.target))],
             result_type=type(result).__name__,
             remote_output=remote_output, remote_status=remote_status,
             holder=type(result.holder).__name__ if isinstance(result, offload.BusyMacDecline) else "",
             clock=Path(os.environ["TEST_ROUTING_CLOCK"]).read_text() if os.environ.get("TEST_ROUTING_CLOCK") else "")
with (root / "ssh-events.jsonl").open("a") as output:
    output.write(json.dumps(event) + "\n")
try:
    status = offload.write_result(result, request.result, request.last_decline, request.verb,
                                  request.target, controller.attempt_evidence)
finally:
    try:
        offload.report_placement_result(controller, request, result)
    except (queue_wire.AdmissionUnavailable, OSError, ValueError, ConnectionError) as error:
        print(f"offload: cannot report placement: {error}", file=sys.stderr)
    try:
        offload.persist_attempt(request, result, controller.attempt_evidence, started)
    except (OSError, ValueError) as error:
        print(f"offload: cannot record the attempt: {error}", file=sys.stderr)
raise SystemExit(status)
'''



class VerifySshTargetsFixture(VerifyMacOffloadFixture):
    admission: AdmissionFixture  # pyright: ignore[reportUninitializedInstanceVariable]
    memory_events_enabled: bool = False
    memory_hook_observer: Callable[[CompletedMemoryHook], bool] | ReleaseMemoryAtWait = RELEASE_MEMORY_AT_WAIT

    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        self.environment.update(fake_memory_readings(self.root))
        self.environment["TEST_SOURCE_REPO"] = str(REPOSITORY)
        # Restore the private wait identity after the gate removes inherited values.
        reader = Path(self.environment["LINT_CONFIG_READER"])
        with reader.open("a") as stream:
            _ = stream.write(r'''
fixture_wait_since=${BUILDLOG_MEM_WAIT_SINCE-}
fixture_wait_first_file=${BUILDLOG_MEM_WAIT_FIRST_FILE-}
source() {
    builtin source "$@"
    local status=$?
    if [[ "$1" == */memory_gate.sh ]]; then
        export BUILDLOG_MEM_WAIT_SINCE=$fixture_wait_since
        export BUILDLOG_MEM_WAIT_FIRST_FILE=$fixture_wait_first_file
        buildlog_memory_python() { "$HOME/.claude/scripts/lib/py" "$@"; }
        if [ -n "${TEST_ADMISSION_CLIENT:-}" ]; then BUILDLOG_MEM_ADMIT_SCRIPT=$TEST_ADMISSION_CLIENT; fi
        unset -f source
    fi
    return "$status"
}
''')
        self.write_executable(self.runner, SSH_RUNNER)
        self.write_executable(self.bin_directory / "git", GIT_STUB.replace(
            "wanted=ls-files", 'wanted=remote\nif has "$@"; then printf "https://example.com/team/hana.git\\n"; exit 0; fi\nwanted=ls-files'))
        _ = (self.root / ".git/config").write_text('[remote "origin"]\nurl=https://example.com/team/hana.git\n')
        self.configure("mac,natedev,linux")
        install_fixed_cargo(self.bin_directory / "cargo")

    def queue_candidates(self, request: wire.PlacementRequest, pin: str) -> tuple[placement.PlacementCandidate, ...] | str:
        with mock.patch.dict(os.environ, self.environment):
            return fixture_candidates(request, pin)

    @override
    def setUp(self) -> None:
        super().setUp()
        self.admission = caller_admission(self, self.root, self.environment)
        # The interval also bounds admission socket reads. Keep room for scheduling delay at high load.
        self.admission.configure(waiting_pass_seconds=1, running_pass_seconds=0.25)
        # No caller names a machine, so the queue builds a pinned step's candidates (L2602 part a). It reads them in
        # the caller's environment: the Git stub, the configuration and the target state of the test.
        self.admission.step_candidates = self.queue_candidates
        self.memory_events_enabled = False
        self.memory_hook_observer = RELEASE_MEMORY_AT_WAIT
        previous = self.admission.server.handle_request

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            replies = previous(request, connection)
            if isinstance(request, (wire.PlacementRequest, wire.ConsumePermission, wire.ExecutionReport, wire.ClaimFailure)):
                targets = ({candidate.destination.target for candidate in request.constraints.candidates
                            if candidate.destination.provider != "local"} if isinstance(request, wire.PlacementRequest)
                           else {request.assignment.destination.target})
                event = {"request": json.loads(wire.encode_request(request)),
                         "replies": [json.loads(wire.encode_reply(reply)) for reply in replies],
                         "claims": {target: [held.record for held in caller_provider_controls(self, self.admission).claims(target)]
                                    for target in targets}}
                with (self.runner_state / "queue-events.jsonl").open("a") as output:
                    _ = output.write(json.dumps(event) + "\n")
            return replies

        _ = self.enterContext(mock.patch.object(self.admission.server, "handle_request", side_effect=observe))

    @contextmanager
    def spare_after_linux_refusal(self) -> Generator[None]:
        """Make the spare available after the first provider refuses the step."""
        controls = caller_provider_controls(self, self.admission)
        controls.set_host("spare", placement.TemporaryExclusion("starting"))
        previous = self.admission.server.handle_request

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            replies = previous(request, connection)
            if (isinstance(request, wire.ClaimFailure)
                    or isinstance(request, wire.ExecutionReport)
                    and isinstance(request.outcome, placement.PrelaunchRefused)):
                if request.assignment.destination.target == "linux":
                    controls.set_host("spare", placement.AllowedHost())
            return replies

        with mock.patch.object(self.admission.server, "handle_request", side_effect=observe):
            yield

    def assign_mac_before_other_readings(self) -> None:
        """Hold the mac2 and natedev readings until the step is assigned to mac.

        The placement pass reads each candidate in turn, and a later allowed candidate takes the step from an
        unread one. A mac reading and a mac2 reading that both land while the pass reads natedev let mac2 take
        the step, so mac2 reads only after mac has the step. A late mac reading lets natedev take the step.
        The natedev reading runs on the loop thread and cannot wait, so it reads as not read until then.
        """
        server = self.admission.server
        probe = server.host_probe
        assigned: list[str] = []
        late: list[str] = []

        def mac_assigned() -> bool:
            if not assigned and any(saved.assignment.destination.target == "mac"
                                    for saved in tuple(server.assignments.values())):
                assigned.append("mac")
            return bool(assigned)

        def ordered(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.target == "natedev" and not mac_assigned():
                return placement.HostEvidenceUnavailable(key, server.clock.now(), "not read")
            if key.destination.target == "mac2" and not late:
                deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                while not mac_assigned():
                    if time.monotonic() > deadline:
                        late.append("the step was not assigned to mac before the mac2 reading")
                        break
                    time.sleep(0.01)
            return probe(key)

        server.host_probe = ordered
        self.addCleanup(lambda: self.assertEqual(late, []))

    def configure(self, order: str) -> None:
        _ = write_config_fixture(self.root / "build_targets.conf",
            "enabled.mac=off\nenabled.linux=on\nenabled.spare=on\n"
            + f"targets={order}\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n"
            + "kind.linux=ssh\nplatform.linux=linux\nsettings.linux=linux_target.conf\n"
            + "kind.spare=ssh\nplatform.spare=linux\nsettings.spare=spare.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        for name in ("linux_target", "spare"):
            _ = write_config_fixture(self.root / f"{name}.conf",
                "host=fake-linux\nci_repo=\nkinds=test,check,doc\n"
                + "devshell=default\nshell_cache=fixture-shells\nshell_timeout_s=2\n"
                + "build_budget_gib=32\ntarget_budget_gib=24\nversion_pin_file=nixos hosts/linux-build.nix\n"
                + "parity.rustc=rustc fixture\nparity.nextest=nextest fixture\n"
                + "parity.mend=mend fixture\nparity.scripts_commit=fixture-commit\n", template="mac_test")
        for target in ("linux", "spare"):
            self.target_state(target).mkdir(parents=True, exist_ok=True)

    def ssh_events(self) -> list[SshRunnerEvent]:
        path = self.runner_state / "ssh-events.jsonl"
        return [cast(SshRunnerEvent, json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def attempts(self) -> list[dict[str, object]]:
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()
                if cast(dict[str, object], json.loads(line)).get("kind") == "ssh_attempt"]
        return sorted(rows, key=lambda row: cast(str, row["at"]))

    def enable_mac(self) -> None:
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\n")
        _ = write_config_fixture(self.root / "mac_test.conf", "linux_only.hana=\nlinux_only.case=\n")

    def release_memory_after_hook(self, observe: Callable[[CompletedMemoryHook], bool] | ReleaseMemoryAtWait = RELEASE_MEMORY_AT_WAIT,
                                  *, after_attempts: int = 0) -> None:
        _ = self.hold_memory()
        self.memory_events_enabled = True
        self.memory_hook_observer = observe
        directory = self.root / "observed-client"
        directory.mkdir(exist_ok=True)
        client = directory / "admission_client.py"
        self.write_executable(client, QUEUED_MEMORY_OBSERVER)
        self.environment.update(TEST_ADMISSION_CLIENT=str(client), TEST_OBSERVE_AFTER_ATTEMPTS=str(after_attempts))
        os.mkfifo(self.runner_state / "memory-hook-ack")

    @override
    def verify(self, *arguments: str, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        if not self.memory_events_enabled:
            return super().verify(*arguments, extra=extra)
        acknowledgment = os.open(self.runner_state / "memory-hook-ack", os.O_RDWR)
        try:
            process = self.start_verify(*arguments, extra=extra)
            try:
                sequence = 0
                while True:
                    sequence += 1
                    event_path = self.runner_state / f"memory-hook-{sequence}"
                    self.wait_until(lambda: event_path.exists() or process.poll() is not None,
                                    str(event_path), (process,))
                    if not event_path.exists():
                        with self.admission.loop_turn():
                            authorized = any(isinstance(saved.permission, placement.PermissionConsumed)
                                             and saved.assignment.destination.provider != "local"
                                             for saved in self.admission.server.assignments.values())
                        if authorized and isinstance(self.memory_hook_observer, ReleaseMemoryAtWait):
                            return self.finish_verify(process)
                        self.wait_for_path(event_path, (process,))
                    event = cast(CompletedMemoryHook, json.loads(event_path.read_text()))
                    release = (True if isinstance(self.memory_hook_observer, ReleaseMemoryAtWait)
                               else self.memory_hook_observer(event))
                    if release and not event["left"]:
                        _ = Path(self.environment["BUILDLOG_MEMINFO"]).write_text("MemAvailable: 268435456 kB\n")
                    settled = release or event["left"]
                    if settled:
                        # Admission can wait after memory is free. Its later hooks do not wait for this test.
                        (self.runner_state / "memory-hook-settled").touch()
                    _ = os.write(acknowledgment, b"continue")
                    if settled:
                        break
                output, errors = process.communicate()
                return subprocess.CompletedProcess(process.args, process.wait(), output, errors)
            except BaseException:
                try:
                    self.capture_queue_state()
                finally:
                    self.stop_verify(process)
                raise
        finally:
            os.close(acknowledgment)

    def target_state(self, target: str) -> Path:
        return self.home / ".local/state/build-targets" / target


    def first_wait(self) -> tuple[Path, dict[str, str]]:
        path = self.root / "first-wait"
        _ = path.write_text("100.25\n")
        return path, {"BUILDLOG_MEM_WAIT_SINCE": "100.25", "BUILDLOG_MEM_WAIT_FIRST_FILE": str(path)}


# A wrapper with a top-level main runs inside the verify helper, as build_targets.py does.
# Then the real build_targets.py loads once for each helper.
BUILD_TARGETS_STATUS = r'''
import importlib.util
from types import ModuleType

REAL_BUILD_TARGETS: dict[Path, ModuleType] = {}


def build_targets_status() -> object:
    path = source / "scripts/build_targets/build_targets.py"
    if path not in REAL_BUILD_TARGETS:
        specification = importlib.util.spec_from_file_location("fixture_build_targets", path)
        assert specification is not None and specification.loader is not None
        module = importlib.util.module_from_spec(specification)
        sys.modules[specification.name] = module
        specification.loader.exec_module(module)
        REAL_BUILD_TARGETS[path] = module
    try:
        return REAL_BUILD_TARGETS[path].main() or 0
    except SystemExit as result:
        return result.code or 0
'''
