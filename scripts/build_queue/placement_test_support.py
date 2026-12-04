"""Give placement tests a private admission fixture and request helpers that other tests can import at low cost."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import time
from typing import cast, override
from unittest import mock

from scripts.aws_target import gate_dispatch, hana_placement as hana, ledger as aws_ledger
from scripts.aws_target.ledger_test_support import account_fixture_path, install_aws_fixture_settings, install_cost_settings
from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue import admission_protocol as wire, admission_records as records, admission_service as service
from scripts.build_queue import execution_identity, mac_run, placement
from scripts.build_queue.admission_test_support import AdmissionFixture, ObservedAdmissionServer
from scripts.build_queue.placement import MAC_LINUX_NO_ANSWER
from scripts.build_queue.queue_fixture import write_process
from scripts.build_targets import target_config
from scripts.build_targets.gate_targets import scaler_candidate
from scripts.build_targets.target_config import PinnedTarget, mac_linux_end_proof_journal
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.mac_test.claim_state import RepositoryScope, WholeMacScope


SUBMITTING_SESSION = OwningSession("submitting-session")
ALLOWED_HOST = placement.AllowedHost()
HANA_REPOSITORY = "https://github.com/hanallc/hana"
FIXTURE_MAC_SCOPE = RepositoryScope("hana")
SCALER_TARGET_NAME = "claude-aws"
FIXTURE_GUEST_ROUTE = service.GuestProbeRoute(("fixture-mac", "fixture-guest"), "fixture")


class PlacementFixture(AdmissionFixture):
    """Supply private provider evidence across each service restart."""

    read_host_evidence: Callable[[placement.HostEvidenceKey], placement.HostEvidence]

    def __init__(self, *, private_child_starts: bool = False) -> None:
        self.provider_evidence: dict[placement.HostEvidenceKey, placement.HostEvidence] = {}
        super().__init__(private_child_starts=private_child_starts)
        _ = write_config_fixture(self.root / "build_targets.conf", "lanes.mac.other=1\n")

    @override
    def read_provider(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        if key.destination.provider == "local" and key not in self.provider_evidence:
            return placement.FreshHostEvidence(key, self.clock.now(), "", placement.AllowedHost())
        return self.provider_evidence.get(key, placement.HostEvidenceUnavailable(key, self.clock.now(), "not read"))

    @override
    def new_server(self, *, start: bool = True) -> ObservedAdmissionServer:
        settings = conf.path("mac_test")
        if settings.parent != self.root:
            raise AssertionError(f"a placement test must not read the live settings: {settings}")
        server = super().new_server(start=False)
        self.read_host_evidence = server.read_provider_evidence
        server.host_probe = self.read_provider
        if start:
            server.start()
        return server


def placement_request(fixture: AdmissionFixture, *, session: placement.SubmittingSession = SUBMITTING_SESSION,
                      since: float | None = None, scope: claim_state.ClaimScope = FIXTURE_MAC_SCOPE) -> wire.PlacementRequest:
    local = fixture.request(since=since)
    local = replace(local, run=wire.RunIdentity(local.owner.pid, local.owner.start_time))
    destination = placement.PlacementDestination("mac", "mac", "fixture-mac", scope)
    constraints = placement.PlacementConstraints(execution_identity.SourceKeyKnown("source-a"), ("cargo", "nextest", "run"), "hana", "hana", session,
                                                 (placement.PlacementCandidate(destination),))
    owner = placement.SubmittingOwner(fixture.server.host, local.owner.pid, local.owner.start_time)
    return wire.PlacementRequest(local.episode, owner, local.since, local.profile, constraints,
                                 identity=local.identity, run=local.run,
                                 local=wire.LocalAdmissionContext(constraints.command, local.cwd, local.sidecar,
                                     local.call, local.test_width, local.fresh_test),
                                 code_version=local.code_version)


def mac_claim_request(fixture: AdmissionFixture) -> tuple[wire.PlacementRequest, Path]:
    """Give a provider claim a private checkout that matches its assignment."""
    worktree = fixture.root / "hana"
    _ = subprocess.run(["git", "init", "-q", str(worktree)],
                       capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
    _ = subprocess.run(["git", "-C", str(worktree), "remote", "add", "origin", HANA_REPOSITORY],
                       capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
    return placement_request(fixture, scope=RepositoryScope("hana", HANA_REPOSITORY)), worktree


def coordinator_holder(assignment: placement.PlacementAssignment) -> placement.ClaimHolderIdentity:
    return placement.ClaimHolderIdentity(assignment.owner.host, assignment.owner.pid, assignment.owner.start_time)


def consume_permission(request_id: str, assignment: placement.PlacementAssignment,
                       claim: placement.ProviderClaimReference) -> wire.ConsumePermission:
    return wire.ConsumePermission(request_id, assignment, claim, holder=coordinator_holder(assignment))


def local_candidate(fixture: AdmissionFixture) -> placement.PlacementCandidate:
    return placement.PlacementCandidate(placement.PlacementDestination(
        "local", "natedev", fixture.server.host, WholeMacScope()))


def mac_linux_fixture(fixture: AdmissionFixture, *, enabled: str = "on", registered: bool = True) -> Path:
    names = "mac-linux,natedev" if registered else "natedev"
    _ = write_config_fixture(fixture.root / "build_targets.conf",
        f"targets={names}\nkind.natedev=local\nplatform.natedev=linux\n"
        + "kind.mac-linux=ssh\nplatform.mac-linux=linux\nsettings.mac-linux=mac_linux.conf\n"
        + f"enabled.mac-linux={enabled}\nunreachable_wait_seconds=600\n"
        + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
    _ = (fixture.root / "mac_linux.conf").write_text(
        "ssh.hops=fixture-mac fixture-guest\nguest.user=fixture\ntest.jobs=8\n"
        + "run.time_limit_seconds=7200\n\n# whole: 1..\nssh.connect_attempts=3\n")
    backoff = fixture.root / ".local/state/build-targets/mac-linux/unreachable_until"
    backoff.parent.mkdir(parents=True, exist_ok=True)
    return backoff


def mac_linux_candidate() -> placement.PlacementCandidate:
    return placement.PlacementCandidate(placement.PlacementDestination(
        "ssh", "mac-linux", "fixture-guest", RepositoryScope("claude"), 1))


def publish_candidate(fixture: PlacementFixture, request: wire.PlacementRequest,
                      eligibility: placement.HostEligibility = ALLOWED_HOST,
                      claims: tuple[placement.AdoptedProviderClaim, ...] = ()) -> placement.FreshHostEvidence:
    destination = request.constraints.candidates[0].destination
    key = fixture.server.host_evidence_key(request, destination)
    values = (key, fixture.clock.now(), "host-generation-a", eligibility, claims)
    answered = isinstance(eligibility, placement.AllowedHost)
    evidence: placement.FreshHostEvidence
    if destination.target != "mac-linux":
        evidence = placement.FreshHostEvidence(*values, probe_answered=answered)
    elif eligibility == placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER):
        evidence = service.MacLinuxProbeFailureEvidence(*values, route=FIXTURE_GUEST_ROUTE)
    else:
        evidence = service.MacLinuxProbeEvidence(*values, route=FIXTURE_GUEST_ROUTE, probe_answered=answered)
    fixture.provider_evidence[key] = evidence
    fixture.server.publish_host_evidence(evidence)
    return evidence


def mac_linux_and_natedev_request(fixture: PlacementFixture, *, natedev: bool = True) -> wire.PlacementRequest:
    """Name the Mac Linux guest first and natedev second, as a named gate does."""
    _ = write_config_fixture(fixture.root / "build_targets.conf",
        "targets=mac-linux,natedev\nkind.mac-linux=ssh\nplatform.mac-linux=linux\nsettings.mac-linux=guest.conf\n"
        + "enabled.mac-linux=on\nkind.natedev=local\nplatform.natedev=linux\n" + UNREACHABLE_WAIT_FIXTURE)
    _ = write_config_fixture(fixture.root / "guest.conf", template="mac_test")
    guest = mac_linux_candidate()
    request = placement_request(fixture)
    candidates = (guest, local_candidate(fixture)) if natedev else (guest,)
    return replace(request, constraints=replace(request.constraints, candidates=candidates))


def register_scaler(fixture: PlacementFixture) -> placement.PlacementCandidate:
    """Add the proposed AWS scaler target to the private registry."""
    registry = fixture.root / "build_targets.conf"
    names = conf.read(registry).text("targets")
    _ = write_config_fixture(
        registry,
        f"targets={SCALER_TARGET_NAME},{names}\n"
        + f"kind.{SCALER_TARGET_NAME}=scaler\n"
        + f"enabled.{SCALER_TARGET_NAME}=on\n"
        + f"settings.{SCALER_TARGET_NAME}=cloud_gate.conf\n",
    )
    settings = fixture.root / "cloud_gate.conf"
    _ = write_config_fixture(settings)
    return placement.PlacementCandidate(
        placement.PlacementDestination("scaler", SCALER_TARGET_NAME, SCALER_TARGET_NAME, WholeMacScope()),
        settings=placement.ExplicitProviderSettings(settings))


def scaler_gate_request(fixture: PlacementFixture) -> wire.PlacementRequest:
    request = mac_linux_and_natedev_request(fixture)
    install_aws_fixture_settings(fixture.root)
    install_cost_settings(account_fixture_path(fixture.root))
    cloud = register_scaler(fixture)
    book = aws_ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
    book.record_inventory(aws_ledger.ResourceInventory(int(fixture.clock.now()), (), "fixture", builder_removed=True))
    local = request.local
    assert isinstance(local, wire.LocalAdmissionContext)
    sidecar = fixture.root / f"progress-{request.episode}"
    return replace(request, local=replace(local, sidecar=str(sidecar)),
        constraints=replace(request.constraints, command=("gate.py", "--tests-only"), command_kind="final",
                            candidates=(cloud, *request.constraints.candidates)))


def scaler_launch(fixture: PlacementFixture, request: wire.PlacementRequest,
                  assignment: placement.PlacementAssignment) -> tuple[gate_dispatch.GateDispatchBinding, Path]:
    """Record the caller and a worker whose launch remains unconfirmed."""
    local = request.local
    assert isinstance(local, wire.LocalAdmissionContext)
    binding = gate_dispatch.GateDispatchBinding.read(gate_dispatch.gate_dispatch_binding_path(Path(local.sidecar)))
    assert binding.claim == placement.assigned_claim_reference(assignment)
    holder = coordinator_holder(assignment)
    journal = gate_dispatch.GateDispatchJournal(binding.journal)
    journal.begin(binding, holder)
    folder = fixture.root / assignment.attempt
    folder.mkdir()
    journal.register(binding.claim, holder, folder)
    _ = (folder / "launch.json").write_text('{"arguments": {"ClientToken": "fixture"}}')
    now = int(fixture.clock.now())
    with aws_ledger.CostLedger(binding.directory).transaction() as state:
        state.gate_reservations.append(aws_ledger.GateReservation(
            folder.name, now - 120, now - 60, Decimal(0), Decimal(1), placement_claim=binding.claim.claim_id))
    return binding, folder


def confirm_scaler_absent(binding: gate_dispatch.GateDispatchBinding, folder: Path, now: float) -> None:
    aws_ledger.CostLedger(binding.directory).resolve_gate(folder.name, aws_ledger.GateAbsent(int(now)))


def dispatch_probe_pending(_worker: service.HostEvidenceWorker, probe: service.DispatchEvidenceProbe) -> bool:
    return isinstance(probe.read(), placement.DispatchPathPending)


def assignment_for(fixture: AdmissionFixture, request: wire.PlacementRequest) -> placement.PlacementAssignment:
    reply, = fixture.server.handle_request(request)
    if not isinstance(reply, wire.Assignment):
        raise AssertionError(f"placement did not assign the eligible destination: {reply!r}")
    return reply.assignment


def guest_gate(fixture: PlacementFixture, assignment: placement.PlacementAssignment) -> wire.Owner:
    """Start a fixture gate process as a child of the placement owner, as copies.py starts the gate."""
    process = fixture.proc.spawn(used=0)
    write_process(fixture.proc.path, process.pid, parent=assignment.owner.pid, start=process.start_time)
    return process


def consume_guest_permission(fixture: PlacementFixture, assignment: placement.PlacementAssignment,
                             gate_process: wire.Owner, *, held: bool | Exception = True,
                             proof_required: bool = False) -> list[wire.Reply]:
    """Send the guest gate's consume. The local Mac claim state gives `held` for the gate's claim."""
    destination = assignment.destination
    claim = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
        mac_test.MAC_LINUX_CLAIM_ID_PREFIX + "fixture", assignment.episode, assignment.attempt)
    holder = placement.ClaimHolderIdentity(assignment.owner.host, gate_process.pid, gate_process.start_time)
    with mock.patch.object(mac_run, "claim_held", return_value=held,
                           side_effect=held if isinstance(held, Exception) else None):
        return fixture.server.handle_request(wire.ConsumePermission("guest-launch", assignment, claim, holder,
            guest_proof_required=proof_required))


def write_guest_no_start_proof(fixture: PlacementFixture, claim: placement.ProviderClaimReference) -> None:
    write_guest_proof(fixture, claim, result="not started", detail="The guest confirmed no start")


def write_guest_proof(fixture: PlacementFixture, claim: placement.ProviderClaimReference, *,
                      result: str, detail: str, **fields: object) -> None:
    journal = mac_linux_end_proof_journal()
    row = {"attempt": execution_identity.attempt_key(claim.episode, claim.attempt), "claim": claim.claim_id,
           "result": result, "detail": detail, "written_at": fixture.clock.now(), **fields}
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("a") as stream:
        _ = stream.write(json.dumps(row) + "\n")


def write_guest_launch(fixture: PlacementFixture, claim: placement.ProviderClaimReference, holder: wire.Owner) -> None:
    mac, guest = FIXTURE_GUEST_ROUTE.ssh_hops
    write_guest_proof(fixture, claim, result="awaiting arm", detail="The gate prepared to request launch permission",
        mac_host=mac, guest_host=guest, guest_user=FIXTURE_GUEST_ROUTE.guest_user,
        guest_checkout={"machine_id": "guest-machine", "path": "/fixture"},
        holder={"pid": holder.pid, "start": holder.start_time})


def hana_policy_request(fixture: PlacementFixture) -> tuple[wire.PlacementRequest, hana.HanaControlTransport]:
    repository = fixture.root / "hana"
    repository.mkdir()
    settings = fixture.root / "hana_aws.conf"
    _ = write_config_fixture(settings, f"repository_identity={HANA_REPOSITORY}\n")
    _ = write_config_fixture(fixture.root / "build_targets.conf",
        "targets=hana-aws\nkind.hana-aws=ssh\nplatform.hana-aws=linux\nsettings.hana-aws=hana_aws.conf\n"
        + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
    scope = RepositoryScope("hana", HANA_REPOSITORY)
    destination = placement.PlacementDestination("ssh", "hana-aws", "aws-hana", scope, 1)
    request = placement_request(fixture)
    assert isinstance(request.profile, records.StepProfile)
    request = replace(request, profile=replace(request.profile, step="check"), constraints=replace(
        request.constraints, command=("cargo", "check"), command_kind="check", repository=str(repository),
        candidates=(placement.PlacementCandidate(destination),)))
    return request, hana.HanaControlTransport(settings, destination.host)


def report_hana_refusal(fixture: PlacementFixture, transport: hana.HanaControlTransport,
                        assignment: placement.PlacementAssignment, *, before_report: Callable[[], object],
                        detail: str = "off") -> None:
    controller = offload.ProcessController()
    request = offload.OffloadRequest(fixture.root / "hana", "hana", "call", offload.NO_RESULT_FILE, (),
        owner="fixture-adapter", holder_session=claim_state.session_id(assignment.session), verb="check",
        kind="check", target=assignment.destination.target, placement=offload.AssignedOffloadRequest(assignment))
    with mock.patch.object(eligibility, "repository_identity",
                           return_value=eligibility.KnownRepository("hana", HANA_REPOSITORY)):
        refused = offload.run_hana_offload(controller, transport, request, time.monotonic())
    assert isinstance(refused, offload.DeclinedMacRun) and (refused.reason, refused.detail) == ("off", detail), refused
    _ = before_report()
    with fixture.serving():
        offload.report_placement_result(controller, request, refused)


def adopt_assignment(fixture: PlacementFixture, request: wire.PlacementRequest,
                     assignment: placement.PlacementAssignment) -> placement.ProviderClaimReference:
    destination = assignment.destination
    reference = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
                                                  f"claim-{assignment.attempt}", assignment.episode, assignment.attempt)
    adopted = placement.AdoptedProviderClaim(reference, coordinator_holder(assignment), assignment.session,
                                             destination.host, "host-generation-a")
    _ = publish_candidate(fixture, request, claims=(adopted,))
    return reference


def authorize_mac(fixture: PlacementFixture, request: wire.PlacementRequest) -> wire.FirstAuthorization:
    _ = publish_candidate(fixture, request)
    assignment = assignment_for(fixture, request)
    claim = adopt_assignment(fixture, request, assignment)
    authorized, = fixture.server.handle_request(consume_permission("launch", assignment, claim))
    assert isinstance(authorized, wire.FirstAuthorization), authorized
    execution = execution_identity.ProcessExecution(assignment.destination.host, "host-generation-a", 700001, "start")
    _ = fixture.server.handle_request(wire.ExecutionReport("running", assignment, claim,
        execution_identity.ObservedExecution(execution)))
    _ = fixture.run_pass()
    return authorized


def mac_outage_report(authorized: wire.FirstAuthorization, since: float) -> wire.ExecutionReport:
    evidence = (placement.MacOutage.MAC_STATUS_MISSING if authorized.assignment.destination.provider == "mac"
                else placement.MacOutage.GUEST_END_UNPROVEN)
    return wire.ExecutionReport("lost", authorized.assignment, authorized.claim,
        execution_identity.ExecutionEvidenceUnavailable("no verdict", since), placement.AttemptLost(evidence, since),
        placement.DispatchPathPending("no remote end proof"))


def with_cargo_folder(request: wire.PlacementRequest, path: str) -> str:
    """Write a folder tag that the original service also accepts."""
    envelope = cast(dict[str, object], json.loads(wire.encode_request(request)))
    data = cast(dict[str, object], envelope["data"])
    constraints = cast(dict[str, object], data["constraints"])
    constraints["cargo_folder"] = {"kind": "CargoFolder", "path": path}
    return json.dumps(envelope) + "\n"


def local_cargo_request(fixture: PlacementFixture) -> wire.PlacementRequest:
    request = placement_request(fixture)
    return replace(request, constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))


def scoped_cargo_request(fixture: PlacementFixture, folder: placement.CargoFolder) -> wire.PlacementRequest:
    request = local_cargo_request(fixture)
    owner = wire.Owner(request.owner.pid, request.owner.start_time)
    member = fixture.request().owner
    sidecar = fixture.scope(owner, members=(member.pid,))
    assert isinstance(request.local, wire.LocalAdmissionContext)
    return replace(request, local=replace(request.local, sidecar=str(sidecar)),
                   constraints=replace(request.constraints, cargo_folder=folder))


def aws_gate_request(fixture: PlacementFixture, *, enabled: bool = True, daily_room: bool = True
                     ) -> wire.PlacementRequest:
    """Prepare an AWS request and read the scaler's local evidence."""
    # A spending limit refusal sends its notice at once; the fixture keeps the real sender from running.
    _ = fixture.enter_context(mock.patch.object(aws_ledger, "send_limit_event", return_value=True))
    install_aws_fixture_settings(fixture.root)
    _ = write_config_fixture(fixture.root / "build_targets.conf",
        "targets=natedev,claude-aws\nkind.claude-aws=scaler\nsettings.claude-aws=cloud_gate.conf\n"
        + f"enabled.claude-aws={'on' if enabled else 'off'}\n")
    _ = write_config_fixture(fixture.root / "cloud_gate.conf")
    account = account_fixture_path(fixture.root)
    install_cost_settings(account)
    _ = write_config_fixture(account, "# range: 0..\ndaily_limit_usd=35\n")
    book = aws_ledger.CostLedger(fixture.root / "queue-target-state" / "aws")
    now = int(fixture.clock.now())
    with book.transaction() as state:
        state.inventories.append(aws_ledger.ResourceInventory(now - 60, (), "fixture", builder_removed=True))
        if not daily_room:
            state.gate_reservations.append(aws_ledger.GateReservation(
                "full-day", now, now + 60, Decimal(0), Decimal(35)))
    request = placement_request(fixture)
    local = request.local
    assert isinstance(local, wire.LocalAdmissionContext)
    sidecar = fixture.root / f"progress-{request.episode}"
    registry = conf.read("build_targets")
    scaler, = target_config.read_registered_targets(selected="claude-aws",
        purpose=target_config.RegistryRead.PLACEMENT, configuration=registry)
    assert isinstance(scaler, target_config.ScalerTarget)
    candidate = scaler_candidate(registry, scaler)
    return replace(request, local=replace(local, sidecar=str(sidecar)), route=PinnedTarget("claude-aws"),
        constraints=replace(request.constraints, candidates=(replace(candidate, eligibility=ALLOWED_HOST),),
                            repository=str(fixture.root), command=("scripts/production/gate.py", "--tests-only"),
                            command_kind="final"))


def read_aws_gate_evidence(fixture: PlacementFixture, request: wire.PlacementRequest) -> placement.FreshHostEvidence:
    key = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
    with mock.patch.object(service, "scaler_availability", return_value=ALLOWED_HOST):
        evidence = fixture.read_host_evidence(key)
    assert isinstance(evidence, placement.FreshHostEvidence)
    fixture.provider_evidence[key] = evidence
    fixture.server.publish_host_evidence(evidence)
    return evidence


class ManualEvidenceWorker(service.HostEvidenceWorker):
    """Probe only when the test asks, so each reading has a known time."""

    @override
    def _read(self) -> None:
        return

    def probe_mac_cycle(self) -> None:
        if not self._probe_mac_cycle(self.key):
            raise AssertionError("the Mac probe stopped")

    def probe_next(self) -> placement.HostEvidenceKey:
        with self.lock:
            ready = self._next_ready(float("inf"))
        if not isinstance(ready, tuple):
            raise AssertionError("the worker has no key to probe")
        _ = self._probe(*ready)
        return ready[0]

    def probe_mac(self, key: placement.HostEvidenceKey) -> None:
        _ = self._probe_mac_cycle(key)
