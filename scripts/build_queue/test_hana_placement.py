"""Check boot failure settlement and queue read invalidation through private sockets."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import unittest
from unittest import mock

from scripts.aws_target import config as aws_config
from scripts.aws_target import gpu_trial_records
from scripts.build_queue import execution_identity
from scripts.build_queue import admission_client, admission_protocol as wire, placement
from scripts.build_queue.placement_test_support import PlacementFixture, placement_request, publish_candidate, assignment_for
from scripts.aws_target import hana_placement, hana_placement_adapter
from scripts.build_targets import target_config
from scripts.lib import process_start
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.mac_test import eligibility


class HanaGpuQueueTests(unittest.TestCase):
    def test_pinned_route_reports_settled_refusal_without_local_fallback(self) -> None:
        from contextlib import redirect_stderr
        from io import StringIO
        import os
        from pathlib import Path
        import subprocess

        from scripts.aws_target import cloud_gate, gpu_size_trial
        from scripts.build_targets import build_targets
        from scripts.buildlog import treekey
        from scripts.copies import copies
        from scripts.direct.runner_result import UsableRunnerResult, read_result
        from scripts.direct.step_selection import Pinned
        from scripts.lib.shell_test_support import shell_functions

        with (mock.patch.object(cloud_gate, 'start_reconcile_service',
                    side_effect=AssertionError('A settled claim does not need reconciliation')),
                PlacementFixture() as fixture):
            settings = fixture.root / 'cloud_gate.conf'
            repository = 'https://github.com/fixture/hana'
            _ = settings.write_text('execution_transport=hana-gpu\n'
                + f'hana_gpu_repository={repository}\ntest_machines=g6.2xlarge gpu 8\n'
                + 'machines=c7a.4xlarge cpu 16\n'
                + '# range: 1..60\napi_timeout_s=30\n')
            _ = write_config_fixture(fixture.root / 'build_targets.conf',
                'targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n'
                + 'pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\n'
                + 'settings.hana-gpu=cloud_gate.conf\n' + UNREACHABLE_WAIT_FIXTURE)
            account = target_config.ssh_target_state_directory('aws')
            account.mkdir(parents=True)
            _ = (account / 'gate-deployment.json').write_text('{"gpu_instance_types":["g6.2xlarge"]}')
            pid = os.getpid()
            start = process_start.process_start(pid)
            assert isinstance(start, process_start.Started)
            fixture.proc.register(wire.Owner(pid, start.start))
            initial = placement_request(fixture)
            package = 'hana_mimesis_tools'
            command = ('cargo', 'nextest', 'run', '--no-fail-fast', '--workspace', '--test', 'shader_variants',
                       '-E', 'package(hana_mimesis_tools)')
            source = execution_identity.SourceKeyKnown('source-a')
            reason = 'GPU result could not be collected'
            result_path = fixture.root / 'verify-result'

            with (mock.patch.object(eligibility, 'repository_identity',
                    return_value=eligibility.KnownRepository('hana', repository)),
                    mock.patch.object(treekey, 'tree_key', return_value=source.key),
                    mock.patch.object(copies, 'capture_source', return_value='captured')):
                constraints = build_targets.fixed_placement_constraints(
                    fixture.root, package, 'test', command, initial.constraints.session, source,
                    selection=Pinned('hana-gpu'))
                request = replace(initial, owner=placement.SubmittingOwner(fixture.server.host, pid, start.start),
                    run=wire.RunIdentity(pid, start.start), constraints=constraints, route=target_config.PinnedTarget('hana-gpu'))
                self.assertEqual(constraints.selection, placement.PinnedHost('hana-gpu'))
                candidate, = constraints.candidates
                self.assertEqual(candidate.eligibility, placement.AllowedHost())
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                self.assertEqual(assignment.destination.target, 'hana-gpu')
                key = fixture.server.host_evidence_key(request, assignment.destination)

                def publish_evidence(evidence: placement.HostEvidence) -> None:
                    fixture.provider_evidence[key] = evidence
                    fixture.server.publish_host_evidence(evidence)

                def fresh_evidence() -> placement.FreshHostEvidence:
                    evidence = fixture.read_host_evidence(key)
                    assert isinstance(evidence, placement.FreshHostEvidence)
                    return evidence

                evidence_expired = False

                def consume(message: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
                    nonlocal evidence_expired
                    if not evidence_expired:
                        evidence_expired = True
                        assert isinstance(message.holder, placement.ClaimHolderIdentity)
                        ineligible = replace(fresh_evidence(), eligibility=placement.FixedExclusion('fixture policy'))
                        self.assertIn(placement.AdoptedProviderClaim(message.claim, message.holder,
                            assignment.session, assignment.destination.host, ineligible.generation), ineligible.claims)
                        publish_evidence(ineligible)
                        denied = fixture.connect(replace(message, request_id='gpu-ineligible')).replies()[-1]
                        assert isinstance(denied, wire.DispatchStatus)
                        self.assertIsInstance(denied.permission, placement.PermissionAvailable)
                        self.assertEqual(denied.reason, 'The Hana GPU step is no longer eligible')

                        stale = placement.StaleHostEvidence(key, fixture.clock.now(), 'provider evidence expired')
                        publish_evidence(stale)
                        refused = fixture.connect(message).replies()[-1]
                        assert isinstance(refused, wire.DispatchStatus)
                        self.assertIsInstance(refused.permission, placement.PermissionAvailable)
                        self.assertEqual(refused.reason, 'adoption evidence is unavailable or stale')
                        return refused
                    publish_evidence(fresh_evidence())
                    answer = fixture.connect(message).replies()[-1]
                    self.assertIsInstance(answer, wire.FirstAuthorization)
                    assert isinstance(answer, wire.FirstAuthorization)
                    return answer

                def decline(_repo: Path, _commit: str, _request: gpu_size_trial.HanaGpuRequest, *,
                            launch: gpu_size_trial.AssignedHanaGpuLaunch) -> gpu_size_trial.HanaGpuNextestResult:
                    launch.before_service()
                    gpu_size_trial.confirm_assigned_gpu_service(launch.trial)
                    folder = aws_config.gpu_trial_root() / launch.trial
                    receipt = gpu_trial_records.cleanup_receipt(folder)
                    receipt.parent.mkdir(parents=True)
                    _ = receipt.write_text('{"trial":"' + launch.trial + '"}')
                    raise ValueError(reason)

                def report(message: wire.ExecutionReport) -> wire.DispatchStatus:
                    self.assertEqual(message.outcome, placement.AttemptDeclined(reason))
                    self.assertEqual(message.path, placement.DispatchPathSettled())
                    self.assertFalse(hana_placement_adapter.gpu_claim_pending('hana-gpu', message.claim.claim_id)
                                     if isinstance(message.claim, placement.ProviderClaimReference) else True)
                    publish_evidence(fresh_evidence())
                    answer = fixture.connect(message).replies()[-1]
                    assert isinstance(answer, wire.DispatchStatus)
                    return answer

                with (mock.patch.object(admission_client, 'consume_permission', new=consume),
                      mock.patch.object(admission_client, 'report_execution', new=report),
                      mock.patch.object(gpu_size_trial, 'run_nextest', new=decline),
                      redirect_stderr(StringIO())):
                    status = hana_placement.run_gpu_assignment(assignment, fixture.root, package, command, result_path)
                self.assertEqual(status, gpu_size_trial.NEXTEST_INFRASTRUCTURE_EXIT)
                result = read_result(result_path, status, False)
                assert isinstance(result, UsableRunnerResult)
                self.assertEqual((result.word, result.reason), ('declined', reason))
                reply = fixture.connect(request).replies()[-1]
                assert isinstance(reply, wire.DispatchStatus)
                self.assertEqual(reply.state, placement.ClosedAssignment(reason))

            shell = Path(__file__).resolve().parents[1] / 'direct/verify.sh'
            pinned_refusal = shell_functions(shell, 'finish_hana_gpu_cost', 'pinned_target_refuse') + (
                'note_event() { :; }\nPINNED_TARGET=hana-gpu\npinned_target_refuse "$1"')
            refused = subprocess.run(['bash', '-c', pinned_refusal, 'verify.sh', result.reason],
                                     capture_output=True, text=True, timeout=5)
            self.assertEqual((refused.returncode, refused.stderr), (2, f'verify.sh: target hana-gpu refused: {reason}\n'))


class RoutedHanaGpuTests(unittest.TestCase):
    """List 132: a Hana step with no machine pin can take the AWS place, last in the order."""

    REPOSITORY: str = 'https://github.com/fixture/hana'

    def candidates(self, kind: placement.CommandKind, command: tuple[str, ...], repository: str = REPOSITORY
                   ) -> list[tuple[str, placement.HostEligibility]]:
        from scripts.build_targets import build_targets

        with PlacementFixture() as fixture:
            _ = (fixture.root / 'cloud_gate.conf').write_text('execution_transport=hana-gpu\n'
                + f'hana_gpu_repository={self.REPOSITORY}\ntest_machines=g6.2xlarge gpu 8\n'
                + 'machines=c7a.4xlarge cpu 16\n# range: 1..60\napi_timeout_s=30\n')
            _ = write_config_fixture(fixture.root / 'build_targets.conf',
                'targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n'
                + 'pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\n'
                + 'settings.hana-gpu=cloud_gate.conf\n' + UNREACHABLE_WAIT_FIXTURE)
            account = target_config.ssh_target_state_directory('aws')
            account.mkdir(parents=True)
            _ = (account / 'gate-deployment.json').write_text(
                '{"gpu_instance_types":["g6.2xlarge"],"instance_types":["c7a.4xlarge"]}')
            with mock.patch.object(eligibility, 'repository_identity',
                                   return_value=eligibility.KnownRepository('hana', repository)):
                constraints = build_targets.fixed_placement_constraints(fixture.root, 'hana_core', kind, command,
                    placement_request(fixture).constraints.session, execution_identity.SourceKeyKnown('source-a'))
        self.assertEqual(constraints.selection, placement.ConfiguredOrder(), 'the run names no machine')
        return [(candidate.destination.target, candidate.eligibility) for candidate in constraints.candidates]

    def test_a_routed_hana_check_or_clippy_gets_the_aws_place_last(self) -> None:
        cases: tuple[tuple[placement.CommandKind, tuple[str, ...]], ...] = (
            ('check', ('cargo', 'check', '--workspace')),
            ('lint', ('cargo', 'clippy', '--workspace', '--', '-D', 'warnings')))
        for kind, command in cases:
            with self.subTest(kind=kind):
                self.assertEqual(self.candidates(kind, command),
                                 [('natedev', placement.AllowedHost()), ('hana-gpu', placement.AllowedHost())])

    def test_a_test_mend_a_tree_writing_clippy_and_other_kinds_get_no_routed_aws_place(self) -> None:
        """An excluded place would make the route local, and a producer's hana-gpu pin would then refuse the step."""
        cases: tuple[tuple[placement.CommandKind, tuple[str, ...]], ...] = (
            ('lint', ('env', 'RUSTC_WRAPPER=', 'cargo', 'mend', '--all-targets')),
            ('lint', (*hana_placement_adapter.GPU_CLIPPY_REPAIR_PREFIX, 'cargo', 'clippy', '--fix', '--workspace')),
            ('lint', ('cargo', 'fmt', '--check')),
            ('test', ('cargo', 'nextest', 'run', '--workspace')),
            ('doc', ('cargo', 'doc', '--workspace')),
            ('build', ('cargo', 'build', '--workspace')))
        for kind, command in cases:
            with self.subTest(command=command):
                self.assertEqual(self.candidates(kind, command), [('natedev', placement.AllowedHost())])

    def test_a_routed_step_of_another_repository_gets_no_aws_place(self) -> None:
        self.assertEqual(self.candidates('check', ('cargo', 'check', '--workspace'), 'https://github.com/fixture/other'),
                         [('natedev', placement.AllowedHost())])
