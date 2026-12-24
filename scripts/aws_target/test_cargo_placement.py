"""Check placement and the caller's result without an AWS account."""
from __future__ import annotations

from contextlib import nullcontext, redirect_stderr
from dataclasses import replace
from decimal import Decimal
from io import StringIO
from os import environ, getpid
from os.path import relpath
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from typing import cast

from scripts.aws_target import cargo_box, cargo_placement, cloud_gate, cloud_gate_run, config, gpu_trial_records, key_refusal, ledger
from scripts.aws_target.controller_lock import control_lock
from scripts.aws_target.ledger_test_support import CostFixture
from scripts.aws_target.hana_placement_adapter import gpu_command_generation
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import placement
from scripts.build_queue.admission_test_support import caller_provider_controls, private_provider_evidence
from scripts.build_targets import build_targets, target_config
from scripts.direct import verify_ssh_targets_test_support as support
from scripts.direct.step_selection import Pinned, ROUTED
from scripts.direct.verify_routing_test_support import VerifySshRoutingFixture
from scripts.lib import conf, process_stop
from scripts.lib.helper_tree_test_support import copy_helpers
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state, eligibility


COMMAND = ('cargo', 'nextest', 'run', '--workspace')
REGISTRY = 'targets=cargo-aws,natedev\nenabled.cargo-aws=on\nlanes.cargo-aws.cargo-liner=4\n'


class CargoPlacementTests(unittest.TestCase):
    def test_merge_accepts_the_verify_package_list(self) -> None:
        command = ('cargo', 'nextest', 'run', '--no-fail-fast', '--workspace', '--lib', '-E',
                   '(package(=tui_pane) | package(=cargo-tile) | package(=cargo-port))', '--no-tests=warn')
        with TemporaryDirectory() as directory, mock.patch.dict(environ, CONF_DIR=directory, BUILD_TARGETS_STATE_DIR=directory):
            _ = write_config_fixture(Path(directory) / 'build_targets.conf', REGISTRY)
            self.assertEqual(cargo_placement.cargo_policy(eligibility.KnownRepository('cargo-liner'), 'test',
                                                         command), placement.AllowedHost())

    def test_candidates(self) -> None:
        with TemporaryDirectory() as directory, mock.patch.dict(environ, CONF_DIR=directory, BUILD_TARGETS_STATE_DIR=directory):
            root = Path(directory)
            registry = root / 'build_targets.conf'
            _ = write_config_fixture(root / 'cloud_gate.conf', 'execution_transport=hana-gpu\n')
            for row in ('merge', 'off', 'closed', 'worker', 'write', 'local', 'mac', 'check', 'wrapper',
                        'arguments', 'hana', 'claude_commands', 'pin-worker'):
                with self.subTest(row=row):
                    _ = write_config_fixture(registry, REGISTRY.replace('=on', '=off') if row == 'off'
                                             else REGISTRY.replace('=4', '=0') if row == 'closed' else REGISTRY)
                    repo = row if row in ('hana', 'claude_commands') else 'cargo-liner'
                    command = (('env', *COMMAND) if row == 'wrapper' else
                               (*COMMAND, '--fix') if row == 'arguments' else COMMAND)
                    with (mock.patch.dict(environ, {placement.MERGE_TEST_RUN_ENV: '1' if row == 'merge' else '0'}),
                          mock.patch.object(eligibility, 'repository_identity', return_value=eligibility.KnownRepository(repo))):
                        constraints = build_targets.fixed_placement_constraints(root, 'sample',
                            'check' if row == 'check' else 'test', command, NoOwningSession(), 'source',
                            target_config.LocalRequired('local') if row == 'local' else target_config.ANY_ELIGIBLE_TARGET,
                            Pinned('cargo-aws') if row == 'pin-worker' else Pinned('mac') if row == 'mac' else ROUTED,
                            writes_tree=row == 'write')
                    cargo = [item.eligibility for item in constraints.candidates if item.destination.target == 'cargo-aws']
                    if row in ('off', 'mac'):
                        self.assertEqual(cargo, [])
                    elif row in ('merge', 'worker', 'pin-worker'):
                        self.assertEqual(cargo, [placement.AllowedHost()])
                    else:
                        self.assertIsInstance(cargo[0], placement.FixedExclusion)
            state = root / 'aws'
            state.mkdir(exist_ok=True)
            key_refusal.write(state, key_refusal.KeyRefused('refused', 1, False))
            self.assertEqual(cargo_placement.cargo_policy(eligibility.KnownRepository('cargo-liner'), 'test',
                COMMAND), placement.FixedExclusion(key_refusal.REFUSED_REASON))
            key_refusal.clear(state)
            _ = write_config_fixture(registry, 'enabled.cargo-aws=off\n')
            for repo in ('cargo-liner', 'hana', 'claude_commands'):
                with self.subTest(repo=repo), mock.patch.object(eligibility, 'repository_identity',
                                                               return_value=eligibility.KnownRepository(repo)):
                    answer = build_targets.fixed_placement_constraints(root, 'sample', 'test', COMMAND,
                        NoOwningSession(), 'source')
                    self.assertEqual([c.destination.target for c in answer.candidates], ['natedev'])

    def test_macos_fact_selects_only_the_mac_with_the_cargo_lane_open(self) -> None:
        from collections.abc import Callable
        from scripts.build_queue import admission_protocol as wire, admission_service as service
        from scripts.build_queue.placement_test_support import PlacementFixture, placement_request

        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / 'build_targets.conf', REGISTRY.replace(',natedev', ',mac,natedev'))
            _ = write_config_fixture(fixture.root / 'cloud_gate.conf', 'execution_transport=hana-gpu\n')
            candidates = cast(service.StepCandidates, getattr(service, '_configured_candidates'))
            fixture.step_candidates = candidates
            make = cast(Callable[[wire.PlacementRequest, int], wire.PlacementRequest | wire.Refused],
                        getattr(fixture.server, '_queue_made'))
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, repository=str(fixture.root),
                                                          command=COMMAND, candidates=()))
            with mock.patch.object(eligibility, 'repository_identity', return_value=eligibility.KnownRepository('cargo-liner')):
                for kind in (placement.STANDARD_RUN, placement.MERGE_TEST_RUN):
                    with self.subTest(kind=kind):
                        identity = replace(request.identity, run_kind=kind, facts=('macos',))
                        made = make(replace(request, identity=identity), request.owner.pid)
                        assert isinstance(made, wire.PlacementRequest), made
                        self.assertEqual([c.destination.target for c in made.constraints.candidates], ['mac'])
                        pinned = candidates(made, 'cargo-aws')
                        assert isinstance(pinned, tuple), pinned
                        self.assertEqual([(c.destination.target, c.eligibility) for c in pinned],
                                         [('cargo-aws', placement.FixedExclusion('macOS tests run on the Mac'))])

    def test_macos_fact_excludes_waiting_and_saved_cargo_candidates(self) -> None:
        from collections.abc import Callable
        from scripts.build_queue import admission_protocol as wire, admission_service as service
        from scripts.build_queue.placement_test_support import PlacementFixture, placement_request

        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / 'build_targets.conf', REGISTRY)
            _ = write_config_fixture(fixture.root / 'cloud_gate.conf', 'execution_transport=hana-gpu\n')
            current = cast(Callable[[wire.PlacementRequest], dict[str, placement.AllowedHost | placement.FixedExclusion]],
                           getattr(fixture.server, '_current_fixed_eligibility'))
            request = placement_request(fixture)
            with mock.patch.object(eligibility, 'repository_identity', return_value=eligibility.KnownRepository('cargo-liner')):
                for saved in (False, True):
                    with self.subTest(saved=saved), mock.patch.object(service, '_provider_configuration',
                                                                     return_value=service.ProviderConfiguration()):
                        constraints = build_targets.fixed_placement_constraints(fixture.root, 'sample', 'test',
                            COMMAND, request.constraints.session, 'source', selection=Pinned('cargo-aws') if saved else ROUTED)
                        first = replace(request, constraints=constraints)
                        if not saved:
                            self.assertEqual(current(first)['cargo-aws'], placement.AllowedHost())
                        later = replace(first, identity=replace(first.identity, facts=('macos',)),
                            constraints=service.episode_constraints(constraints, request.constraints))
                        exclusion = placement.FixedExclusion('macOS tests run on the Mac')
                        self.assertEqual(current(later)['cargo-aws'], exclusion)
                        self.assertEqual(current(first)['cargo-aws'], placement.AllowedHost())
                        destination = next(c.destination for c in constraints.candidates if c.destination.target == 'cargo-aws')
                        key = placement.HostEvidenceKey(destination, constraints.session, COMMAND, 'generation')
                        shared = placement.FreshHostEvidence(key, fixture.clock.now(), 'generation', placement.AllowedHost())
                        evidence = cast(Callable[[wire.PlacementRequest, placement.PlacementDestination],
                                                 placement.HostEvidence | placement.EvidenceNeeded],
                                        getattr(fixture.server, '_request_host_evidence'))
                        with (mock.patch.object(fixture.server, 'host_evidence_key', return_value=key),
                              mock.patch.object(fixture.server, 'host_evidence', return_value=shared)):
                            self.assertEqual(evidence(later, destination), replace(shared, eligibility=exclusion))
                            self.assertEqual(evidence(first, destination), shared)

    def test_macos_cargo_pin_ends_without_a_registered_mac(self) -> None:
        import socket
        from scripts.build_queue import admission_protocol as wire, admission_service as service, named_machines
        from scripts.build_queue.placement_test_support import PlacementFixture, placement_request

        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / 'build_targets.conf', REGISTRY)
            _ = write_config_fixture(fixture.root / 'cloud_gate.conf', 'execution_transport=hana-gpu\n')
            fixture.step_candidates = cast(service.StepCandidates, getattr(service, '_configured_candidates'))
            fixture.caller_role = lambda _: named_machines.NotProducer('the unit verify', 'unit-id')
            request = placement_request(fixture)
            request = replace(request, identity=replace(request.identity, facts=('macos',)),
                constraints=replace(request.constraints, repository=str(fixture.root), command=COMMAND, candidates=()))
            fixture.server.machine_permissions['unit-id'] = wire.MachinePermission(
                'unit-id', 'verify', 'bob', 'cargo-aws', 'proof', fixture.clock.now() + 60, request.run)
            peer, other = socket.socketpair()
            with (peer, other, mock.patch.object(fixture.server, '_unproved_macos', return_value=''),
                  mock.patch.object(eligibility, 'repository_identity', return_value=eligibility.KnownRepository('cargo-liner'))):
                replies = fixture.server.handle_request(request, service.Connection(peer))
            self.assertEqual(len(replies), 1)
            reply = replies[0]
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.state, placement.ClosedAssignment('macOS tests run on the Mac'))
            self.assertEqual(reply.retry, placement.DoNotRetry('macOS tests run on the Mac'))

    def test_lane_and_retry(self) -> None:
        with TemporaryDirectory() as directory:
            registry = Path(directory) / 'build_targets.conf'
            _ = write_config_fixture(registry, REGISTRY + 'cap.cargo-aws.cargo-liner=0.157\n')
            self.assertEqual(cargo_placement.cargo_slots(conf.read(registry)), 4)
            self.assertEqual(config.lane_spot_limits(conf.read(registry), 'cargo-aws.cargo-liner'), ('cpu', Decimal('0.157')))
        target = placement.PlacementDestination('ssh', 'cargo-aws', 'cargo-aws', claim_state.WHOLE_MAC)
        for reason in ('busy', 'price', 'timeout', 'off', 'lost'):
            with self.subTest(reason=reason):
                self.assertEqual(placement.retry_decision(target, reason, 1, 1), placement.DoNotRetry(reason))

    def test_stop_and_kill_use_the_assigned_box(self) -> None:
        from scripts.aws_target import gpu_size_trial
        from scripts.build_queue import admission_wire, execution_identity, kill_action

        destination = placement.PlacementDestination('ssh', 'cargo-aws', 'cargo-aws',
                                                    claim_state.RepositoryScope('cargo-liner'), 1)
        assignment = placement.PlacementAssignment('episode', 'attempt', destination,
            execution_identity.SourceKeyKnown('source'), placement.SubmittingOwner('local', getpid(), 'start'),
            NoOwningSession(), 0)
        claim = placement.assigned_claim_reference(assignment)
        with TemporaryDirectory() as directory, mock.patch.dict(environ, HOME=directory, BUILD_TARGETS_STATE_DIR=directory):
            path = Path(directory) / 'assignment'
            for target in ('hana-gpu', 'cargo-aws'):
                with self.subTest(target=target):
                    current = replace(assignment, destination=replace(destination, target=target, host=target))
                    admission_wire.write_assignment(path, admission_wire.Assignment(current))
                    unit = gpu_size_trial.gpu_service_name(claim.claim_id) if target == 'hana-gpu' else 'cloud-gate-' + claim.claim_id
                    with (mock.patch('sys.argv', ['targets', 'stop-hana-gpu', '--assignment-file', str(path)]),
                          mock.patch('subprocess.run', return_value=subprocess.CompletedProcess(['systemctl'], 0, stderr='')) as stop):
                        self.assertEqual(build_targets.main(), 0)
                        self.assertEqual(stop.call_args.args[0], ['systemctl', '--user', '--no-block', 'stop', unit + '.service'])
            receipt = gpu_trial_records.cleanup_receipt(config.gpu_trial_root() / claim.claim_id)
            receipt.parent.mkdir(parents=True, exist_ok=True)
            cloud_gate.save(receipt, {'trial': claim.claim_id})
            with mock.patch.object(gpu_trial_records, 'assigned_gpu_cleanup_confirmed',
                                   wraps=gpu_trial_records.assigned_gpu_cleanup_confirmed) as ended:
                self.assertTrue(kill_action.remote_claim_ended(claim))
                ended.assert_called_once_with(claim.claim_id, require_cleanup_record=True)

    def test_dead_caller_releases_only_after_cleanup(self) -> None:
        from scripts.aws_target import gpu_size_trial, hana_placement_adapter
        from scripts.build_queue import admission_protocol as wire, admission_records as records, execution_identity
        from scripts.build_targets.execution_transport import CargoNextestTransport
        from scripts.mac_test import mac_test
        import json

        with TemporaryDirectory() as directory, mock.patch.dict(environ, HOME=directory, BUILD_TARGETS_STATE_DIR=directory):
            environ['CONF_DIR'] = directory
            _ = write_config_fixture(Path(directory) / 'build_targets.conf', REGISTRY)
            _ = write_config_fixture(Path(directory) / 'cloud_gate.conf', 'execution_transport=hana-gpu\n')
            paths = claim_state.state_paths('cargo-aws')
            path = mac_test.claim_path(paths, claim_state.RepositoryScope('cargo-liner', 'cargo-liner'))
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(json.dumps(dict(claim_id='a' * 32, episode='episode', attempt='attempt',
                submitting_session='', pid=getpid(), proc_start='other', what='Cargo test', worktree=directory,
                since='2026-12-21T00:00:00+00:00', repo_name='cargo-liner', repo_key='cargo-liner', slot=1,
                remote_host='cargo-aws', instance_generation='source', gpu_region='', gpu_region_pin='',
                cleanup_pending=True)))
            destination = placement.PlacementDestination('ssh', 'cargo-aws', 'cargo-aws',
                claim_state.RepositoryScope('cargo-liner', 'cargo-liner'), 1)
            constraints = placement.PlacementConstraints(execution_identity.SourceKeyKnown('source'), COMMAND,
                directory, 'sample', NoOwningSession(), (placement.PlacementCandidate(destination),), command_kind='test')
            profile = records.StepProfile('cargo-liner', 'nextest', 'fixture', records.ExpectedPeak(1024, 'fallback', 0))
            request = wire.PlacementRequest('episode', placement.SubmittingOwner('local', getpid(), 'other'),
                                            0, profile, constraints)
            key = placement.HostEvidenceKey(destination, constraints.session, COMMAND, 'fixture',
                                            directory, 'sample', command_kind='test')
            transport = CargoNextestTransport(paths.lock.parent / 'cloud_gate.conf', 'cargo-aws')
            folder = config.gpu_trial_root() / ('a' * 32)
            with (mock.patch.object(eligibility, 'repository_identity', return_value=eligibility.KnownRepository('cargo-liner')),
                  mock.patch.object(gpu_size_trial, "request_assigned_gpu_cleanup",
                                    wraps=gpu_size_trial.request_assigned_gpu_cleanup) as cleanup,
                  mock.patch('subprocess.run', return_value=subprocess.CompletedProcess(['systemctl'], 0)) as stop):
                with control_lock(folder):
                    pending = hana_placement_adapter.read_gpu_evidence(transport, key, request)
                    self.assertEqual(len(pending.cleanup_claims), 1)
                    self.assertEqual(stop.call_args.args[0], ['systemctl', '--user', '--no-block', 'stop',
                                     'cloud-gate-' + 'a' * 32 + '.service'])
                    stop.assert_called_once()
                    cleanup.assert_called_once_with("a" * 32)
                released = hana_placement_adapter.read_gpu_evidence(transport, key, request)
                self.assertEqual(released.cleanup_claims, ())
                self.assertFalse(path.exists())


class CargoControllerTests(CostFixture):
    def test_unit_box_request_packs_the_worktree(self) -> None:
        from scripts.aws_target import gate_source, hana_placement_adapter
        from scripts.build_queue import admission_client, admission_protocol as wire, execution_identity
        from scripts.buildlog import treekey

        self.configure_targets(REGISTRY)
        self.configure_gate('execution_transport=hana-gpu')
        environ['BUILD_TARGETS_STATE_DIR'] = str(self.root)
        _ = environ.pop(placement.MERGE_TEST_RUN_ENV, None)
        directory = self.root / 'aws'
        directory.mkdir(exist_ok=True)
        cloud_gate.save(directory / 'gate-deployment.json', {'regions': [],
            'source_tool_paths': ['/nix/store/' + 'a' * 32 + '-fixture']})
        tool = self.root / 'cargo-nextest'
        _ = tool.write_text('#!/bin/sh\necho cargo-nextest 0.9.143\n')
        tool.chmod(0o700)
        environ['PATH'] = str(self.root) + ':' + environ['PATH']
        repo = self.root / 'cargo-liner'
        repo.mkdir()
        git = gate_source.git
        _ = git(repo, 'init', '-q')
        _ = (repo / 'changed').write_text('old')
        _ = (repo / 'removed').write_text('old')
        _ = git(repo, 'add', '.')
        _ = git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'base')
        _ = (repo / 'changed').write_text('edited')
        _ = (repo / 'new').write_text('untracked')
        (repo / 'removed').unlink()
        identity = eligibility.repository_identity(repo)
        assert isinstance(identity, eligibility.KnownRepository)
        source = treekey.tree_key(str(repo))
        assert source
        destination = placement.PlacementDestination('ssh', 'cargo-aws', 'cargo-aws',
            claim_state.RepositoryScope(identity.name, identity.key), 1)
        assignment = placement.PlacementAssignment('episode', 'attempt', destination,
            execution_identity.SourceKeyKnown(source), placement.SubmittingOwner('local', getpid(), 'start'),
            NoOwningSession(), 0)
        claim = placement.assigned_claim_reference(assignment)
        folder = config.gpu_trial_root() / claim.claim_id

        class RequestReady(Exception):
            pass

        with (mock.patch.object(admission_client, 'consume_permission', return_value=wire.FirstAuthorization(assignment, claim)),
              mock.patch.object(admission_client, 'report_execution'),
              mock.patch.object(cloud_gate_run, 'run_gate_controller', side_effect=RequestReady),
              self.assertRaises(RequestReady)):
            _ = hana_placement_adapter.run_gpu_assignment(assignment, repo, 'sample', COMMAND, self.root / 'result')
        commit = ledger.text(cloud_gate.read(folder / 'request.json'), 'cargo_commit')
        box = self.root / 'box'
        box.mkdir()
        _ = git(box, 'init', '-q')
        with (folder / 'cargo' / gate_source.SOURCE_ARCHIVE).open('rb') as pack:
            _ = subprocess.run(['git', 'unpack-objects'], cwd=box, stdin=pack, check=True)
        self.assertEqual(git(box, 'show', commit + ':changed'), 'edited')
        self.assertEqual(git(box, 'show', commit + ':new'), 'untracked')
        self.assertNotIn('removed', git(box, 'ls-tree', '--name-only', commit).splitlines())

    def test_saved_verdict_survives_missing_cleanup_receipt(self) -> None:
        environ['BUILD_TARGETS_STATE_DIR'] = str(self.root)
        directory = self.root / 'aws'
        directory.mkdir(exist_ok=True)
        cloud_gate.save(directory / 'gate-deployment.json', {'regions': [],
            'source_tool_paths': ['/nix/store/' + 'a' * 32 + '-fixture']})
        rows = ((0, 'missing'), (100, 'missing'), (100, 'timeout'), (100, 'denied'))
        for index, (code, fault) in enumerate(rows, 1):
            timeout = fault == 'timeout'
            if timeout:
                environ['BUILD_TARGETS_STATE_DIR'] = relpath(self.root)
            claim = f'{index:032x}'
            folder = config.gpu_trial_root() / claim
            task: dict[str, object] = dict(task='cargo', attempt=claim, commit='guest', tree='tree',
                cargo_commit='local', cargo_tree='source', arguments=['--workspace'], nextest_version='0.9.143')

            def service(command: list[str]) -> int:
                self.assertIn('--setenv=BUILD_TARGETS_STATE_DIR=' + str(target_config.build_targets_state_root()), command)
                controller = process_stop.GateController.read(next(folder.glob('*.controller')))
                self.assertEqual(controller.unit, 'cloud-gate-' + claim)
                _ = controller.record.with_suffix('.started').write_text('b' * 32 + '\n')
                counts = dict(passed=int(not code), failed=int(bool(code)), skipped=0)
                cloud_gate.save(folder / cloud_gate.RESULT_FILE, dict(task, **counts, crates={'one': counts},
                    verdict='fail' if code else 'pass', exit_code=code, memory_peak_bytes=1, gate_s=3,
                    preparation_s=1, build_s=1, test_s=1, log_error='failed'))
                cloud_gate.save(folder / 'outcome.json', {'status': 'complete', 'result_file': cloud_gate.RESULT_FILE})
                return 0

            gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, '', '')
            with (self.subTest(code=code, fault=fault),
                  mock.patch.object(process_stop.GateController, '_has_receipt',
                                    side_effect=PermissionError('receipt denied')) if fault == 'denied' else nullcontext(),
                  mock.patch.object(cargo_box, 'request', return_value=task),
                  mock.patch.object(cloud_gate_run, 'run_user_service', side_effect=service),
                  mock.patch.object(process_stop, 'read_user_unit', return_value=gone,
                                    side_effect=subprocess.TimeoutExpired('systemctl', 1) if timeout else None),
                  redirect_stderr(StringIO()) as errors):
                self.assertEqual(cargo_placement.run(self.root, 'local', COMMAND[3:], {}, claim, ''), code)
                self.assertIn('cleanup warning', errors.getvalue())
                self.assertIn('log upload failed', errors.getvalue())
                if timeout:
                    self.assertIn('systemctl', errors.getvalue())
                if fault == 'denied':
                    self.assertIn('receipt denied', errors.getvalue())
                    report = cloud_gate.read(folder / cloud_gate.RESULT_FILE)
                    self.assertEqual((report['verdict'], report['exit_code'], report['failed']), ('fail', 100, 1))

    def test_uncertain_launch_cost(self) -> None:
        from scripts.aws_target.hana_placement_adapter import assigned_gpu_cost

        environ['BUILD_TARGETS_STATE_DIR'] = str(self.root)
        book = ledger.CostLedger(self.root / 'aws')
        for layout in ('cargo', 'hana'):
            with self.subTest(layout=layout):
                folder = config.gpu_trial_root() / layout
                if layout == 'hana':
                    folder /= 'boxes/fixture'
                folder.mkdir(parents=True)
                cloud_gate.save(folder / 'request.json', {'attempt': layout})
                cloud_gate.save(folder / 'launch.json', {'arguments': {'InstanceType': 'm7a.4xlarge'}})
                with book.transaction() as state:
                    state.gate_reservations.append(ledger.GateReservation(layout, 100, 200,
                        Decimal('0.157'), Decimal('0.001'), instance_type='c7a.4xlarge', region='us-east-1',
                        placement_claim=layout))
                self.assertIn('(estimate)', assigned_gpu_cost([layout]))
                if layout == 'cargo':
                    self.assertIn('m7a.4xlarge in us-east-1', assigned_gpu_cost([layout]))
                    cloud_gate.save(folder / 'launch.json', {'variants': []})
                    book.resolve_gate(layout, ledger.GateAbsent(150))
                    self.assertEqual(assigned_gpu_cost([layout]), '0 USD, no box launched')


class CargoVerifyTests(VerifySshRoutingFixture):
    def test_merge_test_runs_once(self) -> None:
        self.configure_hana_gpu()
        _ = write_config_fixture(self.root / 'build_targets.conf', REGISTRY)
        git = self.bin_directory / 'git'
        self.write_executable(git, git.read_text().replace('team/hana.git', 'team/cargo-liner.git').replace(
            "    wanted='HEAD^{tree}'",
            """    if [[ "$*" == 'rev-parse HEAD' ]]; then echo "$TEST_ROOT_COMMIT"; exit 0; fi
    wanted=--show-toplevel
    if has "$@"; then
        wanted='HEAD^{tree}'
        if has "$@"; then echo "$PACKAGE_ROOT"; echo fixed-tree; exit 0; fi
    fi
    wanted='HEAD^{tree}'"""))
        _ = (self.root / '.git/config').write_text('[remote "origin"]\nurl=https://example.com/team/cargo-liner.git\n')
        _ = copy_helpers(self.home, 'scripts/for_you', 'scripts/style')
        state = str(self.target_state('cargo-aws').parent)
        self.environment.update(BUILD_TARGETS_STATE_DIR=state, BUILDLOG_MERGE_TEST_RUN='1')
        _ = cast(object, self.enterContext(mock.patch.dict(environ, {'BUILD_TARGETS_STATE_DIR': state})))
        helper = self.root / 'targets.py'
        self.write_executable(helper, r'''
from io import StringIO
from os import environ
from pathlib import Path
import sys
from unittest import mock

source = Path(environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
''' + support.BUILD_TARGETS_STATUS + r'''
def main():
    from scripts.aws_target import cargo_placement
    from scripts.copies import copies
    def run(repo, commit, args, environment, claim, sidecar):
        with (Path(environ["TEST_RUNNER_STATE"]) / "boxes").open("a") as proof:
            print(commit, file=proof)
        if environ["TEST_BOX"] == "holder-dies":
            import os
            from scripts.aws_target import config, cloud_gate
            folder = config.gpu_trial_root() / claim
            folder.mkdir(parents=True)
            task = dict(task="cargo", placement_claim=claim, attempt=claim, commit="guest", tree="tree",
                        cargo_commit=commit, cargo_tree="source", arguments=list(args), nextest_version="0.9.143")
            counts = dict(passed=0, failed=1, skipped=0)
            cloud_gate.save(folder / "request.json", task)
            cloud_gate.save(folder / cloud_gate.RESULT_FILE, dict(task, **counts, crates={"one": counts},
                verdict="fail", exit_code=100, memory_peak_bytes=1, gate_s=3, preparation_s=1, build_s=1, test_s=1))
            os._exit(1)
        if environ["TEST_BOX"] == "verify-dies":
            import signal
            state = Path(environ["TEST_RUNNER_STATE"])
            def stopped(*args):
                (state / "stopped").touch()
                raise SystemExit(143)
            signal.signal(signal.SIGTERM, stopped)
            (state / "ready").touch()
            signal.pause()
        if environ["TEST_BOX"] == "decline":
            raise ValueError("The Spot price exceeds the cap")
        return int(environ["TEST_BOX"])
    with mock.patch.object(copies, "capture_source", return_value="captured"), mock.patch.object(cargo_placement, "run", new=run):
        return build_targets_status()

if __name__ == "__main__":
    raise SystemExit(main())
''')
        providers = caller_provider_controls(self, self.admission)
        provider = self.admission.server.host_probe

        def read_host(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.target != 'cargo-aws':
                return provider(key)
            evidence = private_provider_evidence(self.admission, key, providers.claim_paths('cargo-aws'))
            if verdict == 'full':
                claims = tuple(placement.RetainedCleanupClaim(placement.ProviderClaimReference(
                    'ssh', 'cargo-aws', key.destination.scope, str(i), 'episode', str(i)), 'pending') for i in range(4))
                evidence = replace(evidence, cleanup_claims=claims)
            return replace(evidence, generation=gpu_command_generation(key.command), eligibility=placement.AllowedHost())

        proof = self.runner_state / 'boxes'
        repository = eligibility.KnownRepository(self.root.name, 'https://example.com/team/cargo-liner')
        with (mock.patch.dict(environ, {'CONF_DIR': str(self.root), 'HOME': str(self.home)}),
              mock.patch.object(self.admission.server.repository_identities, 'identity', return_value=repository),
              mock.patch.object(self.admission.server, 'host_probe', side_effect=read_host)):
            for verdict, status in (('0', 0), ('100', 100), ('decline', 0), ('full', 0), ('holder-dies', 100), ('verify-dies', -9)):
                with self.subTest(verdict=verdict):
                    local = len(self.local_runs())
                    proof.unlink(missing_ok=True)
                    if verdict == 'verify-dies':
                        process = self.start_verify('test', 'sample', '--test', 'shader_variants', '--no-cache',
                            extra={'BUILD_TARGETS_SCRIPT': str(helper), 'TEST_BOX': verdict})
                        self.wait_for_path(self.runner_state / 'ready', (process,))
                        process.kill()
                        self.wait_for_path(self.runner_state / 'stopped', ())
                        self.assertEqual(process.wait(), status)
                        self.assertEqual(len(self.local_runs()), local)
                        continue
                    result = self.verify('test', 'sample', '--test', 'shader_variants', '--no-cache',
                                         extra={'BUILD_TARGETS_SCRIPT': str(helper), 'TEST_BOX': verdict})
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, status, output)
                    self.assertEqual(len(self.local_runs()) - local, int(verdict in ('decline', 'full')), output)
                    if verdict == 'full':
                        self.assertFalse(proof.exists(), output)
                        continue
                    self.assertTrue(proof.exists(), output)
                    self.assertEqual(proof.read_text().splitlines(), ['captured'])
                    self.assertIn('cargo-aws cost:', output)
                    self.assertEqual(providers.claims('cargo-aws'), ())
