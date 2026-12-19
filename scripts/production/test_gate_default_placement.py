"""Route gate commands through the queue assignment."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from time import monotonic
from typing import cast
import unittest
from unittest import mock

from scripts.build_queue import admission_state
from scripts.aws_target import cloud_gate_run
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, OutsideDailyLimit, command_daily_limit
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_client, admission_records, admission_wire as wire, execution_identity, first_step, placement
from scripts.build_queue import admission_service as service
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.placement_test_support import gate_names
from scripts.build_targets import mac_linux
from scripts.buildlog import treekey
from scripts.copies import caller_env, copies
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import build_folders, conf, scratch
from scripts.lib.testing_folders import PreparedTestRunsParent
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.build_steps import CLAIM_FAILURE_SUFFIX, GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS, gate_job_for_command
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.mac_test.claim_state import WHOLE_MAC
from scripts.production import gate, nightly_run
from scripts.production.gate_modules import GateRefused
from scripts.production.gate_routes import GateResultUnknown, ModuleCoverage
from scripts.production.gate_test_support import (
    nightly_child_checkout, nightly_child_process, write_nightly_child_fixture, write_nightly_child_program,
)


REPOSITORY = Path(__file__).resolve().parents[2]


DIRECT_GATE_ARGUMENTS = (
    ('--tests-only',),
    ('--nightly', '--merge-branch', 'main', '--unit', 'fixture'),
    ('--merge-branch', 'main', '--unit-branch', 'fixture', '--checkpoint', 'tip',
     '--previous-checkpoint', 'base', '--unit', 'fixture', '--phase', '1'),
)


def placed(target: str) -> wire.Assignment:
    provider = 'scaler' if target in ('aws', 'claude-aws') else 'ssh' if target == 'mac-linux' else 'local'
    return wire.Assignment(placement.PlacementAssignment('episode', 'attempt',
        placement.PlacementDestination(provider, target, 'fixture-host', WHOLE_MAC),
        execution_identity.SourceKeyKnown('fixture-source'), placement.SubmittingOwner('fixture-host', 1, '1'),
        NoOwningSession(), 1.0))


def scaler_registry(root: Path) -> dict[str, str]:
    _ = write_config_fixture(root / "build_targets.conf",
        "targets=natedev,mac-linux,claude-aws\nkind.claude-aws=scaler\n"
        + "settings.claude-aws=cloud_gate.conf\nenabled.claude-aws=on\n")
    return {"CONF_DIR": str(root)}


def inherited_admission(grant: wire.Assignment) -> first_step.FirstStepAdmission:
    assignment = grant.assignment
    return first_step.FirstStepAdmission(CopyQueuePosition(assignment.episode, assignment.since),
        first_step.InheritedGatePlacement(grant), Path('/fixture/assignment.json'))


def run_aws_handoff_fixture(arguments: list[str], mode: gate.SuiteMode) -> None:
    """Check the prepared gate in the process that receives the pipe."""
    assert sys.argv[1:] == arguments
    assignment = placed("aws")
    with (mock.patch.object(gate, "current_gate_placement", return_value=assignment),
          mock.patch.object(gate, "test_run_folder", return_value=nullcontext()),
          mock.patch.object(first_step, "admitted_run") as admit,
          mock.patch.object(gate, "run_tests_only", return_value=0) as run):
        assert gate.main() == 0
    admit.assert_not_called()
    run.assert_called_once()
    args, actual_mode, target = cast(tuple[gate.GateArguments, gate.SuiteMode, gate.GateTarget], run.call_args.args)
    assert args.prepared_copy
    assert (args.repo, actual_mode, target) == (str(Path.cwd()), mode, gate.AwsGateAssignment(assignment.assignment))


def _skip_gate_signal_handlers(*, settle_sigint: bool = False) -> nullcontext[None]:
    del settle_sigint
    return nullcontext()


def run_held_direct_gate(ready: Path, arguments: list[str]) -> int:
    """Enter the direct placement and stop before the build or guest launch."""
    def hold(*args: object, **options: object) -> int:
        del args, options
        ready.touch()
        _ = sys.stdin.read()
        raise AssertionError("The parent did not terminate the gate")

    def hold_placed(args: gate.GateArguments, target: gate.GateTarget) -> int:
        with gate.gate_suite_target(args, Path(args.repo), target):
            return hold()

    source = Path(arguments[arguments.index("--repo") + 1])
    if "--nightly" in arguments:
        arguments.extend(("--nightly-copy-commit", gate.checked_git(source, "rev-parse", "HEAD")))

    # Test owner exit without the legacy SIGTERM handler.
    with (mock.patch.object(gate, 'unwind_gate_on_sigterm', _skip_gate_signal_handlers),
          mock.patch.object(gate, 'run_tests_only', side_effect=hold),
          mock.patch.object(gate, 'gate_production', return_value=ready.parent),
          mock.patch.object(gate, 'merge_checkpoint', side_effect=hold_placed),
          nightly_child_checkout(source),
          mock.patch.object(gate, 'run_gate_suites', side_effect=hold),
          mock.patch.object(gate, 'nightly_owner', return_value='fixture'),
          mock.patch.object(gate, '_sweep_nightly_build_folders'),
          mock.patch.object(nightly_run, 'tell_not_run'),
          mock.patch.object(gate, 'test_run_folder', return_value=nullcontext()),
          mock.patch.object(scratch, 'copy_lock', return_value=nullcontext()),
          mock.patch.object(gate, 'gate_recovery', return_value=nullcontext()),
          mock.patch.object(build_folders, 'tool_folder', return_value=nullcontext(ready.parent))):
        if "--tests-only" in arguments:
            args = gate.parse_gate_arguments(arguments, argparse.ArgumentParser(), repo_default=str(source))
            args.command = ("gate.py", *arguments)
            args.gate_job = gate_job_for_command(args.command)
            with (admission_client.declared_step(admission_records.StepPlan(1, 1)),
                  first_step.admitted_run(args.command, source) as admitted):
                admitted.handoff(source)
                return hold_placed(args, gate.checked_gate_target(args))
        return gate.main(arguments)


MEMORY_ROOT = '/dev/shm'


class GateDefaultPlacementTests(unittest.TestCase):
    def test_sigterm_releases_each_direct_placement_after_owner_exit(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        # Allow eight minimum pass gaps. The idle pass interval is five seconds.
        release_limit = 2.0
        cases = [(arguments, 'natedev') for arguments in DIRECT_GATE_ARGUMENTS]
        cases.append((('--tests-only',), 'mac-linux'))
        for arguments, target in cases:
            # A release writes the service state four times, each with fsync. The limit measures pass gaps, so the
            # state stays in memory: on a disk under write load, one fsync took up to 9 seconds.
            with (self.subTest(arguments=arguments, target=target), TemporaryDirectory(dir=MEMORY_ROOT) as memory,
                  AdmissionFixture(root=Path(memory)) as fixture):
                def available(key: placement.HostEvidenceKey) -> placement.FreshHostEvidence:
                    return placement.FreshHostEvidence(key, fixture.clock.now(),
                        key.configuration_generation, placement.AllowedHost())

                fixture.server.host_probe = available
                ready = fixture.root / 'gate-ready'
                source = fixture.root / 'checkout'
                source.mkdir()
                environment = fixture_git_environment(fixture.root)
                # The configuration names the gate targets; no caller word names them (L2602 part a).
                if '--nightly' in arguments or target == 'natedev':
                    _ = write_config_fixture(fixture.root / 'build_targets.conf', 'enabled.mac-linux=off\n')
                else:
                    _ = write_config_fixture(fixture.root / 'build_targets.conf', 'enabled.natedev=off\n')
                for name in ('BUILDLOG_PLACEMENT_FILE', 'BUILDLOG_PLACEMENT_EPISODE', 'BUILDLOG_PREPARED_COPY'):
                    _ = environment.pop(name, None)
                _ = subprocess.run(['git', 'init', '-q'], cwd=source, env=environment, check=True,
                                   capture_output=True, timeout=TEST_HANG_GUARD_SECS)
                _ = subprocess.run(['git', 'remote', 'add', 'origin', str(fixture.root / 'claude_commands.git')],
                                   cwd=source, env=environment, check=True, capture_output=True,
                                   timeout=TEST_HANG_GUARD_SECS)
                _ = commit_repository(source, 'Fixture checkout', allow_empty=True, env=environment)
                program = dedent('''\
                    from pathlib import Path
                    import sys
                    from scripts.production.test_gate_default_placement import run_held_direct_gate

                    raise SystemExit(run_held_direct_gate(Path(sys.argv[1]), sys.argv[2:]))
                    ''')
                command = [sys.executable, '-B', '-c', program, str(ready), *arguments, '--repo', str(source)]
                with (mock.patch.object(fixture.server, '_prune_places',
                                        wraps=getattr(fixture.server, '_prune_places')) as prune,
                      fixture.serving(), subprocess.Popen(command, cwd=repository, env=environment,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child):
                    try:
                        wait_until(lambda: ready.exists() or child.poll() is not None, fixture.root,
                                   processes=(child,))
                        if not ready.exists():
                            output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                            self.fail(output + errors)
                        assignment = wire.read_assignment(fixture.root / 'assignment.json').assignment
                        episode = assignment.episode
                        attempt = execution_identity.attempt_key(episode, assignment.attempt)
                        owner = wire.Owner(child.pid, assignment.owner.start_time)
                        watch = service.OwnerWatch(owner)
                        self.assertEqual(assignment.owner.pid, child.pid)
                        self.assertEqual(assignment.destination.target, target)
                        with fixture.loop_turn():
                            self.assertEqual(fixture.server.current_assignments[episode], attempt)
                            self.assertIn(watch, fixture.server.watchers.values())
                            self.assertEqual(episode in fixture.server.reservations, target == 'natedev')
                            permission = fixture.server.assignments[attempt].permission
                            expected = placement.PermissionAvailable if target == 'mac-linux' else placement.PermissionConsumed
                            self.assertIsInstance(permission, expected)

                        def released() -> bool:
                            state = admission_state.read_state(fixture.state_dir)
                            return (episode not in state.current_assignments
                                    and episode not in state.reservations
                                    and isinstance(state.assignments[attempt].state, placement.ClosedAssignment))

                        started = monotonic()
                        child.send_signal(signal.SIGTERM)
                        wait_until(released, fixture.state_dir, timeout=release_limit)
                        elapsed = monotonic() - started
                        self.assertLess(elapsed, release_limit)
                        print(f'{target} {arguments[0]} SIGTERM to release: {elapsed:.3f}s', flush=True)
                        output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(child.returncode, -signal.SIGTERM, output + errors)
                        with fixture.loop_turn():
                            prune.assert_any_call(watch)
                            self.assertNotIn(watch, fixture.server.watchers.values())
                    finally:
                        if child.poll() is None:
                            child.kill()
                            _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_incomplete_gate_releases_each_direct_placement(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        checkout = root / "nightly"
        environment = fixture_git_environment(root)
        _ = subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], env=environment, check=True,
                           timeout=TEST_HANG_GUARD_SECS)
        commit = commit_repository(checkout, "Nightly checkout", allow_empty=True, env=environment)
        # The nightly alert counts changes on origin/main.
        _ = gate.checked_git(checkout, "update-ref", "refs/remotes/origin/main", commit)
        for arguments in DIRECT_GATE_ARGUMENTS[1:]:
            with self.subTest(arguments=arguments):
                events: list[str] = []

                @contextmanager
                def admit(*_args: object, **_options: object) -> Generator[first_step.FirstStepAdmission]:
                    events.append('admit')
                    try:
                        yield inherited_admission(placed('natedev'))
                    finally:
                        events.append('release')

                def interrupt(*args: object, **options: object) -> int:
                    del args, options
                    events.append('interrupt')
                    raise GateResultUnknown('The fixture gate stopped')

                def interrupt_placed(args: gate.GateArguments, target: gate.GateTarget) -> int:
                    with gate.gate_suite_target(args, Path.cwd(), target):
                        return interrupt()

                private_env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root),
                               "UNIT_HISTORY_DIR": str(root / "history")}
                with (mock.patch.dict(os.environ, private_env, clear=True),
                      mock.patch.object(first_step, 'gate_targets', return_value=placement.GateTargets(('natedev',), ())),
                      mock.patch.object(first_step, 'admitted_run', side_effect=admit),
                      mock.patch.object(treekey, 'tree_key', return_value='fixture-source'),
                      mock.patch.object(gate, 'current_gate_placement',
                                        side_effect=[gate.NO_GATE_ASSIGNMENT, placed('natedev')]),
                      mock.patch.object(gate, 'run_tests_only', side_effect=interrupt),
                      mock.patch.object(gate, 'gate_production', return_value=Path.cwd()),
                      mock.patch.object(gate, 'merge_checkpoint', side_effect=interrupt_placed),
                      nightly_child_checkout(checkout),
                      mock.patch.object(gate, 'run_gate_suites', side_effect=interrupt),
                      mock.patch.object(gate, 'nightly_owner', return_value='fixture'),
                      mock.patch.object(nightly_run, 'tell_not_run'),
                      mock.patch.object(gate, '_sweep_nightly_build_folders'),
                      mock.patch.object(gate, 'test_run_folder', return_value=nullcontext()),
                      mock.patch.object(scratch, 'copy_lock', return_value=nullcontext()),
                      mock.patch.object(gate, 'gate_recovery', return_value=nullcontext()),
                      mock.patch.object(gate, 'unwind_gate_on_sigterm', _skip_gate_signal_handlers),
                      redirect_stderr(io.StringIO())):
                    command = arguments
                    if '--nightly' in arguments:
                        command = (*arguments, '--nightly-copy-commit', commit)
                    self.assertEqual(gate.main(command), GATE_UNSETTLED_LAUNCH_STATUS)
                    self.assertEqual(events, ['admit', 'interrupt', 'release'])

    def test_gate_step_preserves_incomplete_child_status_when_cancellation_fails(self) -> None:
        for status in (GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS):
            with self.subTest(status=status), TemporaryDirectory() as folder:
                source = Path(folder)
                command = ["gate.py", "--tests-only"]
                request = mock.Mock(spec=wire.PlacementRequest, local=wire.LocalAdmissionUnavailable("fixture"))
                with (mock.patch.dict(os.environ, clear=True),
                      mock.patch.object(first_step, "gate_targets", return_value=gate_names(("mac-linux",))),
                      mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(source)),
                      mock.patch.object(first_step, "_gate_request", return_value=request),
                      mock.patch.object(first_step, "_placement_grant", return_value=placed("mac-linux")),
                      mock.patch.object(admission_client, "cancel_placement", side_effect=wire.AdmissionUnavailable(
                          "fixture queue unavailable")) as cancel,
                      mock.patch.object(copies, "run_prepared_gate",
                                        return_value=subprocess.CompletedProcess(command, status)),
                      redirect_stderr(io.StringIO()) as errors):
                    result = copies.main(["gate-step", "--repo", folder, "--item", "L2467", "--", *command])
                self.assertEqual(result, status)
                self.assertEqual(errors.getvalue(), "Gate cleanup failed. fixture queue unavailable\n")
                cancel.assert_called_once()

    def test_gate_step_stops_after_a_mac_linux_claim_failure(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder)
            command = ["scripts/production/gate.py", "--tests-only"]
            request = mock.Mock(spec=wire.PlacementRequest, local=wire.LocalAdmissionUnavailable("fixture"))
            original = placed("mac-linux")
            replacement = wire.Assignment(replace(placed("natedev").assignment, attempt="replacement"))
            failure = wire.ClaimFailure("refusal", original.assignment, placement.MAC_LINUX_NO_ANSWER)
            settled = wire.DispatchStatus(original.assignment, placement.ClosedAssignment(failure.reason),
                                          placement.PermissionAvailable(), retry=placement.RetryAt(0))

            def launch(arguments: Sequence[str], *, cwd: Path, descriptors: tuple[int, ...],
                       environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
                self.assertEqual((arguments, cwd, descriptors), (command, source, ()))
                self.assertEqual(environment["BUILDLOG_PREPARED_COPY"], str(source))
                assignment_file = Path(environment["BUILDLOG_PLACEMENT_FILE"])
                if wire.read_assignment(assignment_file) == original:
                    report = assignment_file.with_name(assignment_file.name + CLAIM_FAILURE_SUFFIX)
                    _ = report.write_text(wire.encode_request(failure))
                    return subprocess.CompletedProcess(command, GATE_PRELAUNCH_REFUSED_STATUS)
                return subprocess.CompletedProcess(command, 0)

            with (mock.patch.dict(os.environ, clear=True),
                  mock.patch.object(first_step, "gate_targets", return_value=gate_names(("mac-linux", "natedev"))),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(source)),
                  mock.patch.object(first_step, "_gate_request", return_value=request),
                  mock.patch.object(first_step, "_placement_grant", side_effect=(original, replacement)) as place,
                  mock.patch.object(first_step, "assignment_matches_request", return_value=True),
                  mock.patch.object(admission_client, "claim_failure", return_value=settled) as claim,
                  mock.patch.object(admission_client, "cancel_placement", return_value=wire.Ok()) as cancel,
                  mock.patch.object(copies, "run_prepared_gate", side_effect=launch) as run):
                result = copies.main(["gate-step", "--repo", folder, "--", *command])
            self.assertEqual(result, GATE_PRELAUNCH_REFUSED_STATUS)
            place.assert_called_once_with(request)
            claim.assert_not_called()
            run.assert_called_once()
            cancel.assert_called_once()

    def test_gate_step_hands_off_its_aws_assignment(self) -> None:
        self.check_gate_step_aws_handoff("--tests-only", gate.SuiteMode.GATE)

    def test_gate_step_hands_off_its_aws_assignment_in_affected_mode(self) -> None:
        self.check_gate_step_aws_handoff("--affected", gate.SuiteMode.TARGETED)

    def check_gate_step_aws_handoff(self, flag: str, mode: gate.SuiteMode) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder).resolve()
            script = Path("scripts/production/gate.py")
            arguments = [flag, "--repo", str(source)]
            command = [sys.executable, "-B", str(script), *arguments]
            (source / script).parent.mkdir(parents=True)
            _ = (source / script).write_text(dedent(f"""\
                from scripts.production.gate import SuiteMode
                from scripts.production.test_gate_default_placement import run_aws_handoff_fixture

                run_aws_handoff_fixture({arguments!r}, SuiteMode.{mode.name})
                """))
            assignment = placed("aws")
            admitted = inherited_admission(assignment)
            targets = gate_names(("aws",))
            with (mock.patch.dict(os.environ, {"PYTHONPATH": str(REPOSITORY)}, clear=True),
                  mock.patch.object(first_step, "gate_targets", return_value=targets),
                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit):
                self.assertEqual(copies.main(["gate-step", "--repo", str(source), "--", *command]), 0)
            admit.assert_called_once_with(command, source, targets=targets, run_kind=placement.STANDARD_RUN)

    def test_gate_step_runs_an_affected_named_module_on_natedev(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder).resolve()
            module = "fixture/test_ok.py"
            script = Path("scripts/production/gate.py")
            arguments = ["--affected", "--module", module, "--repo"]
            command = [sys.executable, "-B", str(script), *arguments, "{tree}"]
            expanded = [*arguments, str(source)]
            test = source / "scripts" / module
            test.parent.mkdir(parents=True)
            test.touch()
            assignment = placed("natedev")
            (source / script).parent.mkdir(parents=True)
            _ = (source / "scripts/__init__.py").write_text('')
            _ = (source / script).write_text(dedent(f"""\
                from contextlib import nullcontext
                from pathlib import Path
                import sys
                from unittest import mock

                def check_prepared_gate_source(arguments, parser, source):
                    parser.add_argument("--affected", action="store_true", required=True)
                    parser.add_argument("--module", required=True)
                    parser.add_argument("--repo", required=True)
                    args = parser.parse_args(arguments)
                    assert args.repo == str(source)
                    assert (source / "scripts" / args.module).is_file()
                    (source / "validated").write_text(args.repo)

                if __name__ == "__main__":
                    from scripts.copies import copies
                    from scripts.production import gate
                    from scripts.production.test_gate_default_placement import placed

                    assert sys.argv[1:] == {expanded!r}
                    assert (Path.cwd() / "validated").read_text() == sys.argv[-1]
                    outcome = gate.GateRun((gate.GateJobResult("fixture", "test_ok.py", 0, 1, ""),), 1, 0)
                    with (mock.patch.object(gate, "current_gate_placement", return_value=placed("natedev")),
                          mock.patch.object(gate, "test_run_folder", return_value=nullcontext()),
                          mock.patch.object(gate.scratch, "copy_lock", return_value=nullcontext()),
                          mock.patch.object(gate, "gate_recovery", return_value=nullcontext()),
                          mock.patch.object(copies, "source_owner", return_value=""),
                          mock.patch.object(gate, "run_named_modules", return_value=outcome) as run):
                        assert gate.main() == 0
                    run.assert_called_once_with(Path.cwd(), [{module!r}], gate.SuiteMode.TARGETED)
                """))
            targets = gate_names(("natedev",))
            with (mock.patch.dict(os.environ, {"PYTHONPATH": str(REPOSITORY)}, clear=True),
                  mock.patch.object(first_step, "gate_targets", return_value=targets),
                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(
                      inherited_admission(assignment))) as admit):
                self.assertEqual(copies.main(["gate-step", "--repo", str(source), "--", *command]), 0)
            admit.assert_called_once_with([*command[:-1], str(source)], source, targets=targets,
                                          run_kind=placement.STANDARD_RUN)

    def test_gate_step_expands_the_checkout_path_once(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder).resolve() / "{tree}"
            script = "scripts/production/gate.py"
            module = "fixture/test_ok.py"
            test = source / "scripts" / module
            test.parent.mkdir(parents=True)
            test.touch()
            package = source / "scripts/__init__.py"
            _ = package.write_text(f"__path__.append({str(REPOSITORY / 'scripts')!r})\n")
            (source / script).parent.mkdir()
            _ = (source / script).write_bytes((REPOSITORY / script).read_bytes())
            command = [sys.executable, "-B", script, "--affected", "--module", module, "--repo"]
            expanded = [*command, str(source)]
            grant = placed("natedev")
            admitted = inherited_admission(grant)
            targets = gate_names(("natedev",))
            with (mock.patch.dict(os.environ, {}, clear=True),
                  mock.patch.object(first_step, "gate_targets", return_value=targets),
                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit,
                  mock.patch.object(copies, "run_prepared_gate",
                                    return_value=subprocess.CompletedProcess(expanded, 0)) as launch):
                result = copies.main(["gate-step", "--repo", str(source), "--", *command, "{tree}"])
            self.assertEqual(result, 0)
            admit.assert_called_once_with(expanded, source, targets=targets, run_kind=placement.STANDARD_RUN)
            launch.assert_called_once_with(expanded, cwd=source, descriptors=(), environment={
                "BUILDLOG_ITEM": "MISSING", "BUILDLOG_ITEM_SOURCE": "MISSING",
                "BUILDLOG_PREPARED_COPY": str(source),
                "BUILDLOG_PLACEMENT_FILE": str(admitted.assignment_file),
                "BUILDLOG_PLACEMENT_EPISODE": grant.assignment.episode,
            })

    def test_checkpoint_and_prepared_gate_keep_their_handoff_status_through_admission(self) -> None:
        checkpoint = ['--merge-branch', 'main', '--unit-branch', 'fixture', '--checkpoint', 'tip',
                      '--previous-checkpoint', 'base', '--unit', 'fixture', '--phase', '1']
        for arguments in (checkpoint, ['--affected']):
            with self.subTest(arguments=arguments), TemporaryDirectory() as registry:
                calls: list[str] = []
                prepared = arguments == ['--affected']
                environment = scaler_registry(Path(registry))
                if prepared:
                    environment['BUILDLOG_PREPARED_COPY'] = str(Path.cwd())

                @contextmanager
                def admit(command: Sequence[str], source: Path, *, targets: placement.GateTargets,
                          no_handoff: bool) -> Generator[first_step.FirstStepAdmission]:
                    self.assertEqual(list(command), ['gate.py', *arguments])
                    self.assertEqual(source, Path.cwd())
                    expected = (gate_names(('natedev', 'mac-linux', 'claude-aws')) if prepared
                                else placement.GateTargets(('natedev', 'mac-linux'),
                                    (('aws', gate.DIRECT_GATE_TARGETS_ONLY),)))
                    self.assertEqual(targets, expected)
                    self.assertEqual(no_handoff, not prepared)
                    calls.append('admit')
                    try:
                        yield inherited_admission(placed('natedev'))
                    finally:
                        calls.append('release')

                def run(_args: gate.GateArguments, _mode: gate.SuiteMode, target: gate.GateTarget) -> int:
                    self.assertEqual(target, 'natedev')
                    calls.append('run')
                    return 0

                def merge(args: gate.GateArguments, target: gate.GateTarget) -> int:
                    with gate.gate_suite_target(args, Path.cwd(), target) as assigned:
                        return gate.run_on_gate_target(assigned, lambda current: run(args, gate.SuiteMode.GATE, current))

                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.object(first_step, 'gate_targets',
                                        return_value=gate_names(('natedev', 'mac-linux', 'claude-aws'))),
                      mock.patch.object(caller_env, 'take_prepared_gate_handoff', return_value=prepared),
                      mock.patch.object(first_step, 'admitted_run', side_effect=admit),
                      mock.patch.object(treekey, 'tree_key', return_value='fixture-source'),
                      mock.patch.object(gate, 'current_gate_placement',
                                        side_effect=[gate.NO_GATE_ASSIGNMENT, placed('natedev')]),
                      mock.patch.object(gate, 'run_tests_only', side_effect=run),
                      mock.patch.object(gate, 'gate_production', return_value=Path.cwd()),
                      mock.patch.object(gate, 'merge_checkpoint', side_effect=merge),
                      mock.patch.object(gate, 'test_run_folder', return_value=nullcontext()),
                      mock.patch.object(scratch, 'copy_lock', return_value=nullcontext()),
                      mock.patch.object(gate, 'gate_recovery', return_value=nullcontext())):
                    self.assertEqual(gate.main(arguments), 0)
                self.assertEqual(calls, ['admit', 'run', 'release'])

    def test_aws_gate_exit_records_only_the_confirmed_prelaunch_decline(self) -> None:
        assignment = placed("aws")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "assignment.json"
            failure_path = path.with_name(path.name + CLAIM_FAILURE_SUFFIX)
            for error, status in ((gate.AwsGateLaunchPending("launch unknown"), GATE_UNSETTLED_LAUNCH_STATUS),
                                  (gate.AwsGateTookNoRun("capacity"), GATE_PRELAUNCH_REFUSED_STATUS)):
                with (self.subTest(status=status),
                      mock.patch.dict(os.environ, {"BUILDLOG_PLACEMENT_FILE": str(path), "BUILDLOG_PREPARED_COPY": str(Path.cwd())}),
                      mock.patch.object(gate, "current_gate_placement", return_value=assignment),
                      mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                      mock.patch.object(gate, "gate_recovery", return_value=nullcontext()),
                      mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(copies, "source_owner", return_value=""),
                      mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                      mock.patch.object(cloud_gate_run, "route", side_effect=error),
                      mock.patch.object(gate, "run_suites") as local):
                    self.assertEqual(gate.main(["--tests-only"]), status)
                local.assert_not_called()
                if status == GATE_UNSETTLED_LAUNCH_STATUS:
                    self.assertFalse(failure_path.exists())
                else:
                    failure = wire.parse_request(failure_path.read_bytes())
                    assert isinstance(failure, wire.ClaimFailure), failure
                    self.assertEqual(failure.assignment, assignment.assignment)
                    self.assertEqual(failure.claim, placement.assigned_claim_reference(assignment.assignment))
                    self.assertEqual(failure.reason, "capacity")

    def test_wrapped_gate_reuses_the_placement_file(self) -> None:
        assignment = placed('mac-linux')
        with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_FILE': '/fixture/assignment.json'}),
              mock.patch.object(gate, 'current_gate_placement', return_value=assignment),
              mock.patch.object(first_step, 'admitted_run') as admit,
              mock.patch.object(gate, 'run_tests_only', return_value=0) as run):
            self.assertEqual(gate.main(['--tests-only']), 0)
        admit.assert_not_called()
        self.assertEqual(run.call_args.args[-1], gate.MacLinuxAssignment(assignment.assignment))

    def run_copy_fixture_gate(self, tree: Path, script: str, program: str, *, targets: str = "claude-aws") -> int:
        """Run a copy gate; targets names the configured gate targets (L2602 part a: no caller word names them)."""
        path = tree / script
        path.parent.mkdir(parents=True, exist_ok=True)
        # The child gate reads its targets from the configuration, so the fixture names them there too.
        configured = dedent(f"""\
            from unittest import mock as configured_mock
            from scripts.build_queue import first_step as configured_step
            from scripts.build_queue.placement_test_support import gate_names as configured_names
            _ = configured_mock.patch.object(configured_step, "gate_targets",
                                             return_value=configured_names({tuple(targets.split(","))!r})).start()
            """)
        _ = path.write_text(configured + dedent(program))
        repository = Path(__file__).resolve().parents[2]
        with (mock.patch.dict(os.environ, {**scaler_registry(tree), "PYTHONPATH": str(repository)}, clear=True),
              mock.patch.object(first_step, "gate_targets", return_value=gate_names(tuple(targets.split(",")))),
              mock.patch.object(copies, "caller_owner", return_value="fixture"),
              mock.patch("scripts.copies.copies._command_copy",
                         return_value=nullcontext(copies.DirectCommandCopy(tree)))):
            return copies.main(["run", "--repo", str(tree), "--commit", "HEAD",
                                "--item", "L2467", "--", sys.executable, script, "--tests-only"])

    def test_copied_gate_reuses_its_aws_assignment(self) -> None:
        with TemporaryDirectory() as directory:
            status = self.run_copy_fixture_gate(Path(directory), "scripts/production/gate.py", """\
                from contextlib import nullcontext, redirect_stderr
                from dataclasses import replace
                from io import StringIO
                import os
                from pathlib import Path
                from unittest import mock

                from scripts.aws_target import cloud_gate_run
                from scripts.build_queue import admission_client, admission_records, admission_wire as wire, first_step, placement
                from scripts.buildlog import treekey
                from scripts.copies import copies
                from scripts.production import gate
                from scripts.production.test_gate_default_placement import placed

                pid = os.getpid()
                start = admission_records.process_start_time(pid)
                assert start is not None
                owner = placement.SubmittingOwner(gate.host_name(), pid, start)
                saved = replace(placed("claude-aws").assignment, owner=owner)
                path = Path.cwd() / "assignment.json"
                wire.write_assignment(path, wire.Assignment(saved))
                os.environ["BUILDLOG_PLACEMENT_FILE"] = str(path)
                os.environ["BUILDLOG_PLACEMENT_EPISODE"] = saved.episode
                status = wire.PlacementStatusReply(wire.KnownPlacementStatus(
                    saved, placement.CurrentAssignment(), placement.NoProviderClaim()))
                result = gate.GateRun((), 1, 0, tests_reused=True)
                with (mock.patch.object(admission_client, "placement_status", return_value=status) as check,
                      mock.patch.object(treekey, "tree_key", return_value="fixture-source") as source,
                      mock.patch.object(first_step, "admitted_run") as admit,
                      mock.patch.object(gate.scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(gate, "gate_recovery", return_value=nullcontext()),
                      mock.patch.object(copies, "source_owner", return_value=""),
                      mock.patch.object(gate, "run_suites") as local,
                      mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                      mock.patch.object(cloud_gate_run, "route", return_value=result) as aws,
                      redirect_stderr(StringIO()) as errors):
                    assert gate.main(["--tests-only"]) == 0, errors.getvalue()
                check.assert_called_once_with(saved.episode, saved.attempt)
                source.assert_called_once_with(str(Path.cwd()))
                admit.assert_not_called()
                local.assert_not_called()
                aws.assert_called_once()
                assert aws.call_args.kwargs["assignment"] == saved
                """)
        self.assertEqual(status, 0)

    def test_unassigned_copied_gate_uses_the_queue_assignment(self) -> None:
        with TemporaryDirectory() as directory:
            status = self.run_copy_fixture_gate(Path(directory), "scripts/production/gate.py", """\
                from contextlib import nullcontext
                from unittest import mock

                from scripts.aws_target import cloud_gate_run
                from scripts.build_queue import first_step
                from scripts.copies import copies
                from scripts.production import gate
                from scripts.production.test_gate_default_placement import inherited_admission, placed

                assignment = placed("claude-aws")
                result = gate.GateRun((), 1, 0, tests_reused=True)
                with (mock.patch.object(first_step, "admitted_run",
                                        return_value=nullcontext(inherited_admission(assignment))) as admit,
                      mock.patch.object(gate, "current_gate_placement",
                                        side_effect=[gate.NO_GATE_ASSIGNMENT, assignment]),
                      mock.patch.object(gate.scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(gate, "gate_recovery", return_value=nullcontext()),
                      mock.patch.object(copies, "source_owner", return_value=""),
                      mock.patch.object(gate, "run_suites", return_value=result) as local,
                      mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                      mock.patch.object(cloud_gate_run, "route", return_value=result) as aws):
                    assert gate.main(["--tests-only"]) == 0
                admit.assert_called_once()
                aws.assert_called_once()
                assert aws.call_args.kwargs["assignment"] == assignment.assignment
                local.assert_not_called()
                """)
        self.assertEqual(status, 0)

    def test_caller_made_handoff_refuses_without_a_queue_placement(self) -> None:
        with TemporaryDirectory() as directory:
            status = self.run_copy_fixture_gate(Path(directory), "scripts/production/gate.py", """\
                from contextlib import nullcontext, redirect_stderr
                from io import StringIO
                from unittest import mock

                from scripts.build_queue import first_step
                from scripts.copies import copies
                from scripts.production import gate
                from scripts.production.test_gate_default_placement import inherited_admission, placed

                admission = inherited_admission(placed("claude-aws"))
                with (mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admission)) as admit,
                      mock.patch.object(gate, "current_gate_placement", return_value=gate.NO_GATE_ASSIGNMENT),
                      mock.patch.object(gate, "run_suites") as suites,
                      redirect_stderr(StringIO()) as errors):
                    assert gate.main(["--tests-only"]) == 1
                assert "The queue returned no gate placement" in errors.getvalue(), errors.getvalue()
                admit.assert_called_once()
                suites.assert_not_called()
                """)
        self.assertEqual(status, 0)

    def test_a_child_of_the_copied_gate_cannot_take_the_handoff(self) -> None:
        with TemporaryDirectory() as directory:
            status = self.run_copy_fixture_gate(Path(directory), "scripts/production/gate.py", """\
                import os
                import subprocess
                import sys
                from pathlib import Path

                from scripts.copies import copies

                fd = int(os.environ[copies.PREPARED_GATE_FD])
                repository = Path(copies.__file__).resolve().parents[2]
                check = (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "from scripts.copies import copies; assert not copies.take_prepared_gate_handoff()"
                )
                subprocess.run([sys.executable, "-c", check, str(repository)], pass_fds=(fd,), check=True)
                assert not copies.take_prepared_gate_handoff()
                """)
        self.assertEqual(status, 0)

    def test_a_gate_script_outside_the_production_path_gets_no_handoff(self) -> None:
        for symlink in (False, True):
            with self.subTest(symlink=symlink), TemporaryDirectory() as directory:
                tree = Path(directory) / "copy"
                tree.mkdir()
                script = Path(directory) / "gate.py"
                if symlink:
                    canonical = tree / "scripts/production/gate.py"
                    canonical.parent.mkdir(parents=True)
                    script = tree / "gate-alias.py"
                    script.symlink_to(canonical)
                status = self.run_copy_fixture_gate(tree, str(script), """\
                    import os

                    from scripts.copies import copies

                    assert copies.PREPARED_GATE_FD not in os.environ
                    """, targets="natedev")
                self.assertEqual(status, 0)

    def test_each_assignment_runs_its_route(self) -> None:
        result = gate.GateRun((), 1, 0, selection_certified=True)
        for target in ('natedev', 'mac-linux', 'aws'):
            assignment = placed(target)
            with (self.subTest(target=target),
                  mock.patch.object(cloud_gate_run, 'working_tree', return_value=('tree', set())),
                  mock.patch.object(gate, 'checked_git', return_value='fixture-commit'),
                  mock.patch.object(conf, 'read', return_value=mock.Mock(value=mock.Mock(return_value=True))),
                  mock.patch.object(gate, 'run_suites', return_value=result) as local,
                  mock.patch.object(mac_linux, 'route', return_value=result) as guest,
                  mock.patch.object(cloud_gate_run, 'route', return_value=result) as aws):
                self.assertIs(gate.run_gate_suites(Path.cwd(), target=gate.placement_target(assignment)), result)
                self.assertEqual([local.call_count, guest.call_count, aws.call_count],
                                 [int(target == name) for name in ('natedev', 'mac-linux', 'aws')])

    def test_direct_gate_refuses_an_aws_assignment(self) -> None:
        with (mock.patch.dict(os.environ, {"BUILDLOG_PLACEMENT_FILE": "/fixture/assignment.json"}, clear=True),
              mock.patch.object(gate, 'current_gate_placement', return_value=placed('aws')),
              mock.patch.object(gate, 'run_tests_only') as run, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(gate.main(['--tests-only']), 1)
        self.assertIn('A direct gate cannot take an AWS assignment', errors.getvalue())
        run.assert_not_called()

    def test_aws_failure_exits_nonzero_without_local_tests(self) -> None:
        assignment = placed('aws')
        with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_FILE': '/fixture/assignment.json', 'BUILDLOG_PREPARED_COPY': str(Path.cwd())}),
              mock.patch.object(gate, 'current_gate_placement', return_value=assignment),
              mock.patch.object(caller_env, 'take_prepared_gate_handoff', return_value=True),
              mock.patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              mock.patch.object(scratch, 'copy_lock', return_value=nullcontext()),
              mock.patch.object(copies, 'source_owner', return_value=''),
              mock.patch.object(cloud_gate_run, 'working_tree', return_value=('tree', set())),
              mock.patch.object(cloud_gate_run, 'route', return_value='AWS fixture failed') as aws,
              mock.patch.object(gate, 'run_suites') as local):
            self.assertEqual(gate.main(['--tests-only']), 1)
        aws.assert_called_once()
        local.assert_not_called()

    def test_named_module_selection_uses_the_exact_tree_and_has_no_pass_certificate(self) -> None:
        for name, route in (('aws', cloud_gate_run), ('mac-linux', mac_linux)):
            assignment = placed(name)
            result = gate.GateRun((gate.GateJobResult('fixture', 'test_ok.py', 0, 1, ''),), 1, 0,
                                  selection_certified=True)
            with (self.subTest(name=name), mock.patch.object(cloud_gate_run, 'working_tree', return_value=('tree', set())),
                  mock.patch.object(gate, 'checked_git', return_value='fixture-commit'),
                  mock.patch.object(conf, 'read', return_value=mock.Mock(value=mock.Mock(return_value=True))),
                  mock.patch.object(route, 'route', return_value=result) as run):
                checked = gate.run_gate_suites(Path.cwd(), mode=gate.SuiteMode.TARGETED,
                    target=gate.placement_target(assignment), named=('fixture/test_ok.py',))
            self.assertEqual(run.call_args.kwargs['selected'], gate.TreeSelection(('scripts/fixture/test_ok.py',), 'tree'))
            self.assertFalse(checked.selection_certified)
            self.assertIs(checked.coverage, ModuleCoverage.SUBSET)
            self.assertTrue(checked.passed)

    def test_named_guest_modules_use_the_configured_run_limit(self) -> None:
        _checked, run = self.run_named_guest()
        run.assert_called_once()
        self.assertIsNone(cast(object, run.call_args.kwargs["module_time_limit_s"]))

    def run_named_guest(self) -> tuple[gate.GateRun, mock.Mock]:
        assignment = placed("mac-linux")
        result = gate.GateRun((gate.GateJobResult("fixture", "test_ok.py", 0, 1, ""),), 1, 0,
                              selection_certified=True)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "config"
            _ = write_config_fixture(settings / "build_targets.conf", "enabled.mac-linux=on\n")
            with (mock.patch.dict(os.environ, config_environment(settings)),
                  mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                  mock.patch.object(gate, "checked_git", return_value="fixture-commit"),
                  mock.patch.object(mac_linux, "route", return_value=result) as run):
                checked = gate.run_gate_suites(root, mode=gate.SuiteMode.TARGETED, module_time_limit_s=30,
                    target=gate.placement_target(assignment), named=("fixture/test_ok.py",))
        return checked, run

    def test_nightly_types_follow_tool_availability(self) -> None:
        result = gate.GateRun((), 1, 0, selection_certified=True)
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / 'scripts').mkdir()
            for target, tools in (('natedev', False), ('mac-linux', True), ('mac-linux', False), ('aws', False)):
                assignment = placed(target)
                with (self.subTest(target=target, tools=tools),
                      mock.patch.object(cloud_gate_run, 'working_tree', return_value=('tree', set())),
                      mock.patch.object(gate, 'checked_git', return_value='fixture-commit'),
                      mock.patch.object(conf, 'read', return_value=mock.Mock(value=mock.Mock(return_value=True))),
                      mock.patch.object(gate, 'guest_has_type_tools', return_value=tools),
                      mock.patch.object(mac_linux, 'route', return_value=result) as guest,
                      mock.patch.object(cloud_gate_run, 'route', return_value=result) as aws,
                      mock.patch.object(gate, 'run_suites', return_value=result) as local):
                    run = gate.run_gate_suites(repo, ('scripts',), full=True, nightly_types=True,
                                               target=gate.placement_target(assignment))
                self.assertTrue(run.passed)
                self.assertEqual(local.call_count, int(target != 'mac-linux' or not tools))
                if local.called:
                    self.assertEqual(local.call_args.args[1], ('scripts',))
                    if target != 'natedev':
                        self.assertEqual(local.call_args.kwargs['selected'], gate.SelectedModules(()))
                if target == 'mac-linux':
                    self.assertEqual(guest.call_args.kwargs['type_dirs'], ('scripts',) if tools else ())
                self.assertEqual(aws.call_count, int(target == 'aws'))

    def test_guest_type_tools_read_the_printed_word_not_the_exit_status(self) -> None:
        bash = shutil.which('bash')
        assert bash is not None

        class ExitZeroSettings:
            """Like the Mac SSH hop: the command always exits 0."""

            def command(self, shell: str) -> tuple[str, ...]:
                return (bash, '-c', f'{shell}\nexit 0')

        class FakeGuest:
            def new_run_settings(self) -> ExitZeroSettings:
                return ExitZeroSettings()

        with TemporaryDirectory() as directory:
            tools = Path(directory)
            launcher = tools / 'basedpyright'
            # The guest installs basedpyright for each run, so only uv is needed; a set GATE_BASEDPYRIGHT must exist.
            for name, given, present in (('none', {}, False), ('uv', {}, True),
                                         ('uv, missing tool named', {'GATE_BASEDPYRIGHT': str(launcher)}, False),
                                         ('uv, tool named', {'GATE_BASEDPYRIGHT': str(launcher)}, True)):
                if name == 'uv':
                    _ = (tools / 'uv').write_text('#!/bin/sh\n')
                    (tools / 'uv').chmod(0o755)
                if name == 'uv, tool named':
                    _ = launcher.write_text('#!/bin/sh\n')
                    launcher.chmod(0o755)
                environment = {key: value for key, value in os.environ.items()
                               if key not in ('GATE_BASEDPYRIGHT', 'GATE_UV')}
                with (self.subTest(name),
                      mock.patch.dict(os.environ, {**environment, **given, 'PATH': str(tools)}, clear=True)):
                    found = gate.guest_has_type_tools(cast(gate.MacLinuxGateRoute, cast(object, FakeGuest())))
                self.assertEqual(found, present, name)

    def test_types_only_runs_no_test_module_on_each_target(self) -> None:
        box_types = gate.GateJobResult('types', 'basedpyright', 0, 0, '', kind=gate.GateJobKind.TYPE_CHECK)
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / 'scripts').mkdir()
            for target, tools in (('natedev', False), ('mac-linux', True), ('mac-linux', False),
                                  ('aws', True), ('aws', False)):
                remote = gate.GateRun((box_types,) if tools else (), 1, 0, selection_certified=True)
                assignment = placed(target)
                with (self.subTest(target=target, tools=tools),
                      mock.patch.object(cloud_gate_run, 'working_tree', return_value=('tree', set())),
                      mock.patch.object(gate, 'checked_git', return_value='fixture-commit'),
                      mock.patch.object(conf, 'read', return_value=mock.Mock(value=mock.Mock(return_value=True))),
                      mock.patch.object(gate, 'guest_has_type_tools', return_value=tools),
                      mock.patch.object(mac_linux, 'route', return_value=remote) as guest,
                      mock.patch.object(cloud_gate_run, 'route', return_value=remote) as aws,
                      mock.patch.object(gate, 'run_suites',
                                        return_value=gate.GateRun((), 1, 0, selection_certified=True)) as local):
                    run = gate.run_gate_suites(repo, ('scripts',), full=True, nightly_types=True, types_only=True,
                                               target=gate.placement_target(assignment))
                self.assertTrue(run.passed)
                # natedev checks types when the target has no type tools; a target with them returns its own check.
                self.assertEqual(local.call_count, int(not tools))
                if local.called:
                    self.assertEqual(local.call_args.args[1], ('scripts',))
                    self.assertEqual(local.call_args.kwargs['selected'], gate.SelectedModules(()))
                for route, name in ((guest, 'mac-linux'), (aws, 'aws')):
                    self.assertEqual(route.call_count, int(target == name))
                    if route.called:
                        self.assertEqual(route.call_args.kwargs['selected'], gate.TreeSelection((), 'tree'))
                if target == 'aws':
                    self.assertEqual(aws.call_args.kwargs['type_dirs'], ('scripts',))

    def test_direct_type_check_uses_the_assigned_aws_route(self) -> None:
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "scripts").mkdir()
            args = gate.GateArguments(merge_branch="main")
            result = gate.GateRun((gate.GateJobResult("types", "basedpyright", 0, 0, "",
                                                     kind=gate.GateJobKind.TYPE_CHECK),), 0, 0)
            assignment = gate.AwsGateAssignment(placed("claude-aws").assignment)
            with (mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                  mock.patch.object(gate, "report_nightly_red") as report,
                  mock.patch.object(nightly_run, "send_push") as push,
                  mock.patch.object(cloud_gate_run, "route", autospec=True, return_value=result) as aws):
                self.assertEqual(gate.type_check(args, repo, lambda: assignment), 0)
            self.assertEqual(aws.call_args.kwargs["assignment"], assignment.assignment)
            report.assert_not_called()
            push.assert_not_called()

    def test_gate_refuses_removed_aws_machine_options(self) -> None:
        for flag, value in (("--box-type", "c7a.8xlarge"), ("--region", "us-east-2")):
            with self.subTest(flag=flag), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as error:
                    _ = gate.parse_gate_arguments(("--tests-only", flag, value), argparse.ArgumentParser(), repo_default=".")
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"unrecognized arguments: {flag} {value}", stderr.getvalue())

    def test_interrupt_during_nightly_type_placement_reports_the_completed_test_failure(self) -> None:
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "scripts").mkdir()
            args = gate.GateArguments(merge_branch="main", nightly_copy_commit="commit")
            failed = gate.GateJobResult("fixture", "test_red.py", 1, 1, "A test failed")
            result = gate.GateRun((failed,), 1, 0)

            def interrupt_wait(*_args: object, **_options: object) -> None:
                self.assertIn("fixture/test_red.py", (repo / "full-required").read_text())
                raise KeyboardInterrupt

            with (mock.patch.object(cloud_gate_run, "working_tree", return_value=("tree", set())),
                  mock.patch.object(gate, "checked_git", side_effect=["commit", "tree"]),
                  mock.patch.object(gate, "checked_gate_target", return_value=gate.placement_target(placed("claude-aws"))),
                  mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                  mock.patch.object(gate, "gate_state_dir", return_value=repo),
                  mock.patch("scripts.build_targets.gate_targets.is_claude_gate_source", return_value=True),
                  mock.patch.object(cloud_gate_run, "route", return_value=result),
                  mock.patch.object(first_step, "gate_targets", return_value=gate_names(("mac-linux",))),
                  mock.patch.object(first_step, "admitted_run", side_effect=interrupt_wait) as wait,
                  mock.patch.object(nightly_run, "tell_not_run") as not_run,
                  mock.patch.object(gate, "report_nightly_red") as red,
                  mock.patch.object(gate, "record_main_red") as record,
                  mock.patch.object(gate, "_sweep_nightly_build_folders") as sweep):
                with self.assertRaises(KeyboardInterrupt):
                    _ = gate.nightly(args, repo)
            wait.assert_called_once()
            red.assert_called_once_with(args, repo, "commit", "tree", result, "fixture")
            record.assert_called_once_with(repo, result, owner_told=True)
            self.assertIn("fixture/test_red.py", (repo / "full-required").read_text())
            not_run.assert_not_called()
            sweep.assert_called_once()

    def test_aws_gate_requests_the_type_check_for_nightly_and_types_only(self) -> None:
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / 'scripts').mkdir()
            environment = fixture_git_environment(repo)
            _ = subprocess.run(["git", "init", "-q", directory], check=True, env=environment)
            _ = subprocess.run(["git", "-C", directory, "remote", "add", "origin",
                                "https://example.invalid/claude_commands.git"], check=True, env=environment)
            registry_environment = scaler_registry(repo)
            _ = write_config_fixture(repo / "build_targets.conf", "enabled.natedev=off\n")
            _ = write_config_fixture(repo / "mac_linux.conf", "ssh.hops=fixture-mac fixture-guest\nguest.user=fixture\n")
            followup = placed('claude-aws')
            test = gate.GateJobResult('fixture', 'test_ok.py', 0, 1, '')
            for types_only, nightly in ((True, False), (False, False), (False, True), (True, True)):
                tests = (test,) if nightly and not types_only else ()
                daily_limit = OutsideDailyLimit("fixture exemption") if nightly and not types_only else COUNTED_IN_DAILY_LIMIT
                type_check = gate.GateJobResult('types', 'basedpyright', int(types_only), 0, '',
                                                kind=gate.GateJobKind.TYPE_CHECK)
                with (self.subTest(types_only=types_only, nightly=nightly),
                      mock.patch.dict(os.environ, registry_environment),
                      mock.patch.object(cloud_gate_run, 'working_tree', return_value=('tree', set())),
                      mock.patch.object(gate, 'checked_git', return_value='fixture-commit'),
                      mock.patch.object(cloud_gate_run, 'route', side_effect=(
                          gate.GateRun(tests, 1, 0, selection_certified=True),
                          gate.GateRun((type_check,), 1, 0))) as aws,
                      mock.patch.object(first_step, 'admitted_run',
                                        return_value=nullcontext(inherited_admission(followup))) as admit,
                      mock.patch.object(gate, 'current_gate_placement', return_value=followup),
                      mock.patch.object(gate, 'guest_has_type_tools', return_value=True),
                      mock.patch.object(mac_linux, 'route') as guest,
                      mock.patch.object(gate, 'run_suites',
                                        return_value=gate.GateRun((), 1, 0, selection_certified=True)) as local):
                    result = gate.run_gate_suites(repo, ('scripts',), full=True, types_only=types_only,
                                                  nightly_types=nightly, target=gate.placement_target(placed('aws')),
                                                  daily_limit=daily_limit)
                self.assertEqual(aws.call_args_list[0].kwargs['type_dirs'], ('scripts',) if types_only or nightly else ())
                if nightly:
                    local.assert_not_called()
                    admit.assert_called_once()
                    command = cast(Sequence[str], admit.call_args.args[0])
                    self.assertIn('--types-only', command)
                    self.assertEqual(command_daily_limit(command), daily_limit)
                    self.assertEqual(admit.call_args.args[1], repo)
                    candidates = cast(placement.GateTargets, admit.call_args.kwargs['targets'])
                    self.assertEqual(candidates.names, ('natedev', 'mac-linux', 'claude-aws'))
                    self.assertEqual(candidates.exclusions, ())
                    self.assertFalse(admit.call_args.kwargs['inherit_placement'])
                    guest.assert_not_called()
                    self.assertEqual(aws.call_count, 2)
                    self.assertEqual(aws.call_args.kwargs['assignment'], followup.assignment)
                    self.assertEqual(aws.call_args.kwargs['selected'], gate.TreeSelection((), 'tree'))
                    self.assertEqual(aws.call_args.kwargs['type_dirs'], ('scripts',))
                    self.assertEqual(result.jobs, (*tests, type_check))
                    self.assertEqual(result.passed, not types_only)
                else:
                    self.assertEqual(local.call_args.args[1], ('scripts',))
                    admit.assert_not_called()

    def test_box_installs_the_requested_type_checker_with_uv(self) -> None:
        start = subprocess.run
        for returncode, expected in ((0, ('scripts',)), (1, ())):
            with (self.subTest(returncode=returncode), TemporaryDirectory() as directory,
                  mock.patch.dict(os.environ, {'GATE_UV': 'fixture-uv', 'CONF_DIR': directory}),
                  mock.patch.object(gate, 'gate_state_dir', return_value=Path(directory))):
                # A gate run on a guest exports its own GATE_BASEDPYRIGHT; the test reads only the one it installs.
                _ = os.environ.pop('GATE_BASEDPYRIGHT', None)
                _ = write_config_fixture(Path(directory) / 'gate.conf', 'type_checker_heap_mib=7168\n')
                # The fixture node prints its arguments, so the launcher shows what it starts.
                node = Path(directory) / 'node'
                _ = node.write_text('#!/bin/sh\necho "$@"\n')
                node.chmod(0o755)
                with (mock.patch.object(shutil, 'which', side_effect={'node': str(node), 'sh': '/bin/sh'}.get),
                      mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                          [], returncode, '', 'fixture uv failure')) as run, redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(gate.box_type_dirs(['scripts'], 'basedpyright==1.39.10'), expected)
                packages = Path(directory) / 'type-checker' / 'packages'
                self.assertEqual([cast(tuple[list[str]], call.args)[0] for call in run.call_args_list],
                                 [['fixture-uv', 'pip', 'install', '--no-deps', '--target', str(packages),
                                   'basedpyright==1.39.10']])
                installed = os.environ.get('GATE_BASEDPYRIGHT')
                if returncode:
                    self.assertIsNone(installed)
                    self.assertIn('Type checker not installed: stderr: fixture uv failure. natedev runs the type check.',
                                  output.getvalue())
                    continue
                launcher = Path(directory) / 'type-checker' / 'basedpyright'
                self.assertEqual(installed, str(launcher))
                self.assertIn('Type checker installed: basedpyright==1.39.10 in ', output.getvalue())
                shown = start([str(installed), '--version'], capture_output=True, text=True, check=True).stdout
                self.assertEqual(shown, f'{packages / "basedpyright" / "index.js"} --version\n')

    def test_box_with_an_unusable_heap_limit_leaves_the_type_check_to_natedev(self) -> None:
        reason = 'type_checker_heap_mib has no usable value'
        settings = mock.Mock(whole=mock.Mock(side_effect=conf.Unusable(reason)))
        with (TemporaryDirectory() as directory, mock.patch.object(gate, 'gate_state_dir', return_value=Path(directory)),
              mock.patch.object(shutil, 'which', return_value='/fixture/tool'),
              mock.patch.object(conf, 'read', return_value=settings), mock.patch.object(shutil, 'rmtree') as remove,
              mock.patch.object(subprocess, 'run') as run, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(gate.box_type_dirs(['scripts'], 'basedpyright==1.39.10'), ())
        remove.assert_not_called()
        run.assert_not_called()
        self.assertIn(f'Type checker not installed: {reason}. natedev runs the type check.', output.getvalue())

    def test_box_without_node_leaves_the_type_check_to_natedev(self) -> None:
        with (mock.patch.object(shutil, 'which', return_value=None), mock.patch.object(subprocess, 'run') as run,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(gate.box_type_dirs(['scripts'], 'basedpyright==1.39.10'), ())
        run.assert_not_called()
        self.assertIn('Type checker not installed: node or sh is not on PATH. natedev runs the type check.',
                      output.getvalue())

    def test_box_installs_nothing_without_type_dirs_or_a_type_checker(self) -> None:
        with mock.patch.object(gate, 'install_type_checker') as install:
            self.assertEqual(gate.box_type_dirs([], 'basedpyright==1.39.10'), ())
            self.assertEqual(gate.box_type_dirs(['scripts'], ''), ())
        install.assert_not_called()

    def test_type_checker_requirement_names_the_natedev_version(self) -> None:
        shown = subprocess.CompletedProcess([], 0, 'basedpyright 1.39.10\nbased on pyright 1.1.412\n', '')
        for result, expected in ((shown, 'basedpyright==1.39.10'), (OSError('no basedpyright'), None),
                                 (subprocess.CompletedProcess([], 0, 'pyright 1.1.412\n', ''), None)):
            with (self.subTest(result=result),
                  mock.patch.object(subprocess, 'run', side_effect=[result]) as run):
                self.assertEqual(gate.type_checker_requirement(), expected)
            self.assertEqual(cast(tuple[list[str]], run.call_args.args)[0][1:], ['--version'])

    def test_nightly_runs_the_fetched_checkout_on_its_queue_placement(self) -> None:
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            clone = repo / 'nightly'
            environment = fixture_git_environment(repo)
            _ = subprocess.run(['git', 'init', '-q', str(clone)], check=True, env=environment)
            commit = commit_repository(clone, 'Nightly checkout', allow_empty=True, env=environment)
            command = ('gate.py', '--nightly', '--merge-branch', 'main', '--unit', 'fixture',
                       '--nightly-copy-commit', commit)
            args = gate.GateArguments(repo=str(repo), merge_branch='main', unit='fixture', command=command,
                                      nightly_copy_commit=commit, prepared_copy=True)
            for names, target in ((("claude-aws",), "claude-aws"),
                                  (("claude-aws", "natedev"), "claude-aws"),
                                  (("claude-aws", "natedev"), "natedev"),
                                  (("mac-linux", "natedev"), "mac-linux")):
                assignment = placed(target)
                admitted = inherited_admission(assignment)
                targets = placement.GateTargets(names, ())
                with (self.subTest(names=names, target=target),
                      mock.patch.object(gate, 'nightly_owner', return_value='fixture'),
                      mock.patch.object(gate, '_sweep_nightly_build_folders'),
                      mock.patch.object(gate, 'gate_state_dir', return_value=repo),
                      mock.patch.object(gate, 'push_nightly_result') as publish,
                      mock.patch.object(first_step, 'gate_targets',
                                        return_value=targets),
                      mock.patch.object(first_step, 'admitted_run', return_value=nullcontext(admitted)) as admit,
                      mock.patch.object(gate, 'current_gate_placement', side_effect=[gate.NO_GATE_ASSIGNMENT, assignment]),
                      mock.patch.object(gate, 'run_gate_suites', return_value=gate.GateRun((), 0, 0, tests_reused=True)) as run):
                    self.assertEqual(gate.nightly(args, clone), 0)
                    admit.assert_called_once_with(command, clone, targets=targets, no_handoff=False)
                    self.assertEqual(run.call_args.args[0], clone)
                    expected = {
                        "claude-aws": gate.AwsGateAssignment(assignment.assignment),
                        "mac-linux": gate.MacLinuxAssignment(assignment.assignment),
                        "natedev": "natedev",
                    }
                    self.assertEqual(run.call_args.kwargs['target'], expected[target])
                    publish.assert_not_called()
                    self.assertFalse((repo / 'nightly-red').exists())

    def test_nightly_keeps_placement_status_through_cleanup(self) -> None:
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            environment = fixture_git_environment(repo)
            _ = subprocess.run(['git', 'init', '-q', directory], check=True, env=environment)
            commit = commit_repository(repo, 'Nightly checkout', allow_empty=True, env=environment)
            _ = gate.checked_git(repo, 'update-ref', 'refs/remotes/origin/main', commit)
            write_nightly_child_fixture(repo)
            arguments = ['--nightly', '--merge-branch', 'main', '--unit', 'fixture', '--repo', directory]
            refused = gate.MacLinuxTookNoRun('fixture guest took no run')
            pending = gate.GateSettlementPending('fixture guest end remains unproven')
            cases = ((refused, GATE_PRELAUNCH_REFUSED_STATUS, ''),
                     (refused, GATE_PRELAUNCH_REFUSED_STATUS, 'copy'),
                     (pending, GATE_UNSETTLED_LAUNCH_STATUS, 'lock'))

            @contextmanager
            def scope(name: str, failed: str) -> Generator[Path]:
                try:
                    yield repo
                finally:
                    if name == failed:
                        raise OSError(f'fixture {name} cleanup failed')

            for error, status, failed in cases:
                with (self.subTest(status=status, failed=failed),
                      mock.patch.object(gate, 'checked_gate_target', return_value=gate.placement_target(placed('mac-linux'))),
                      mock.patch.object(gate, 'nightly_git'), nightly_child_process(),
                      mock.patch.object(gate, 'nightly_owner', return_value='fixture'),
                      mock.patch.object(copies, 'standing', return_value=scope('copy', failed)),
                      mock.patch.object(scratch, 'copy_lock', return_value=scope('lock', failed)),
                      mock.patch.object(gate, '_sweep_nightly_build_folders'),
                      mock.patch.object(gate, 'gate_state_dir', return_value=repo),
                      mock.patch.object(gate, 'nightly_red_lock', side_effect=AssertionError('unexpected nightly red')),
                      mock.patch.object(nightly_run, 'tell_not_run') as publish,
                      mock.patch.object(nightly_run, 'not_run_reason', wraps=nightly_run.not_run_reason) as reasons,
                      mock.patch.object(gate, 'run_gate_suites', side_effect=error),
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(gate.main(arguments), status, errors.getvalue())
                    self.assertIn(str(error), errors.getvalue())
                    if failed:
                        self.assertIn(f'fixture {failed} cleanup failed', errors.getvalue())
                    publish.assert_called_once()
                    published = cast(GateResultUnknown | gate.MacLinuxTookNoRun, reasons.call_args.args[0])
                    self.assertEqual(published.status, status)
                    self.assertIn(str(error), str(published))
                    self.assertEqual(publish.call_args.args[2], nightly_run.not_run_reason(published))
                    self.assertFalse((repo / 'full-required').exists())

    def test_timer_nightly_hands_the_aws_placement_to_the_fetched_gate(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / "main"
            clone = root / "fetched"
            environment = fixture_git_environment(root)
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True, env=environment)
            commit = commit_repository(repo, "Nightly checkout", allow_empty=True, env=environment)
            _ = subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", commit],
                               check=True, env=environment)
            _ = subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True, env=environment)
            write_nightly_child_fixture(clone)
            write_nightly_child_program(clone, dedent("""\
                import argparse
                import os
                from unittest import mock

                from scripts.build_queue import first_step
                from scripts.production import nightly_run
                from scripts.production.test_gate_default_placement import placed

                args = gate.parse_gate_arguments(sys.argv[1:], argparse.ArgumentParser(), repo_default=".")
                assert Path(args.repo) == entry.parents[2] == Path(os.environ["BUILDLOG_PREPARED_COPY"])
                assignment = placed("claude-aws")
                assert os.environ["BUILDLOG_PLACEMENT_EPISODE"] == assignment.assignment.episode
                result_path = entry.parents[2] / "nightly-result"
                with (mock.patch.object(gate, "current_gate_placement", return_value=assignment),
                      mock.patch.object(first_step, "admitted_run", side_effect=AssertionError("second admission")),
                      mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                      mock.patch.object(gate, "_sweep_nightly_build_folders"),
                      mock.patch.object(gate, "gate_state_dir", return_value=entry.parents[2]),
                      mock.patch.object(nightly_run, "send_push") as push,
                      mock.patch.object(gate, "record_main_red",
                                        side_effect=lambda *_: result_path.write_text("green")),
                      mock.patch.object(gate, "run_gate_suites",
                                        return_value=gate.GateRun((), 0, 0, tests_reused=True)) as run):
                    assert gate.main() == 0
                push.assert_not_called()
                assert run.call_args.args[0] == entry.parents[2]
                assert run.call_args.kwargs["target"] == gate.AwsGateAssignment(assignment.assignment)
                """))
            assignment = placed("claude-aws")
            targets = placement.GateTargets(("claude-aws",), (("natedev", "off"), ("mac-linux", "off")))
            arguments = ["--nightly", "--merge-branch", "main", "--unit", "fixture", "--repo", str(repo)]
            with (mock.patch.object(gate, "nightly_git"), mock.patch.object(nightly_run, "tell_not_run") as not_run,
                  mock.patch.object(gate, "_sweep_nightly_build_folders"),
                  mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                  mock.patch.object(copies, "standing", return_value=nullcontext(clone)),
                  mock.patch.object(first_step, "gate_targets", return_value=targets),
                  mock.patch.object(first_step, "admitted_run",
                                    return_value=nullcontext(inherited_admission(assignment))) as admit,
                  mock.patch.dict(os.environ, {**environment, "UNIT_DETACHED_RUN": ""},
                                  clear=True)):
                self.assertEqual(gate.main(arguments), 0)
                admit.assert_called_once_with(("gate.py", *arguments), clone, targets=targets, replaces=())
                self.assertEqual((clone / "nightly-result").read_text(), "green")
                not_run.assert_not_called()
                write_nightly_child_program(clone, "raise SystemExit(0)\n")
                self.assertEqual(gate.main(arguments), 1)
            not_run.assert_called_once()
            self.assertIn("The fetched gate did not confirm the placement handoff", cast(str, not_run.call_args.args[2]))

    def test_interrupt_during_nightly_replacement_reports_once(self) -> None:
        self.check_nightly_child_refusal(interrupt=True)

    def test_nightly_notice_keeps_the_guest_settlement_reason(self) -> None:
        self.check_nightly_child_refusal(interrupt=False)

    def check_nightly_child_refusal(self, *, interrupt: bool) -> None:
        with TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            environment = fixture_git_environment(repo)
            _ = subprocess.run(["git", "init", "-q", directory], check=True, env=environment)
            commit = commit_repository(repo, "Nightly checkout", allow_empty=True, env=environment)
            _ = subprocess.run(["git", "-C", directory, "update-ref", "refs/remotes/origin/main", commit],
                               check=True, env=environment)
            write_nightly_child_fixture(repo)
            error_type = "AwsGateTookNoRun" if interrupt else "GateSettlementPending"
            reason = "fixture decline" if interrupt else "The fixture guest did not confirm settlement"
            write_nightly_child_program(repo, dedent(f"""\
                from unittest import mock

                from scripts.production import nightly_run
                from scripts.production.test_gate_default_placement import placed

                with (mock.patch.object(gate, "checked_gate_target", return_value=gate.placement_target(placed("aws"))),
                      mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                      mock.patch.object(gate, "run_gate_suites", side_effect=gate.{error_type}({reason!r})),
                      mock.patch.object(nightly_run, "tell_not_run") as not_run,
                      mock.patch.object(gate, "_sweep_nightly_build_folders") as sweep):
                    status = gate.main()
                    not_run.assert_not_called()
                    sweep.assert_not_called()
                    raise SystemExit(status)
                """))
            admitted = inherited_admission(placed("aws"))

            def run_placement(run: Callable[[], subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
                result = run()
                if interrupt:
                    self.assertEqual(result.returncode, GATE_PRELAUNCH_REFUSED_STATUS)
                    raise KeyboardInterrupt
                return result

            args = ["--nightly", "--merge-branch", "main", "--unit", "fixture", "--repo", directory]
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(gate, "nightly_git"), mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                  mock.patch.object(copies, "standing", return_value=nullcontext(repo)),
                  mock.patch.object(first_step, "gate_targets", return_value=gate_names(("aws",))),
                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)),
                  mock.patch.object(admitted, "run_gate", side_effect=run_placement),
                  mock.patch.object(nightly_run, "tell_not_run") as not_run,
                  mock.patch.object(gate, "_sweep_nightly_build_folders") as sweep):
                self.assertEqual(gate.main(args), 128 + signal.SIGINT if interrupt else GATE_UNSETTLED_LAUNCH_STATUS)
            not_run.assert_called_once_with("main", "", "interrupted by SIGINT" if interrupt else reason)
            sweep.assert_called_once()

    def test_prepared_guest_no_run_ends_with_79_without_replacement(self) -> None:
        self.check_prepared_guest_refusal(mac_linux.GuestNotStarted('fixture no run'), GATE_PRELAUNCH_REFUSED_STATUS)

    def test_prepared_guest_unknown_result_ends_with_80_without_replacement(self) -> None:
        self.check_prepared_guest_refusal(GateResultUnknown('fixture unknown result'), GATE_UNSETTLED_LAUNCH_STATUS)

    def check_prepared_guest_refusal(self, outcome: mac_linux.GuestNotStarted | GateResultUnknown, status: int) -> None:
        assignment = placed('mac-linux')

        @contextmanager
        def recovery(_repo: Path) -> Generator[None]:
            try:
                yield
            finally:
                raise OSError('fixture recovery cleanup failed')

        with TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            environment = {'BUILDLOG_PREPARED_COPY': str(repo), 'BUILDLOG_PLACEMENT_FILE': str(repo / 'assignment')}
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(caller_env, 'take_prepared_gate_handoff', return_value=True),
                  mock.patch.object(first_step, 'admitted_run') as place,
                  mock.patch.object(gate, 'current_gate_placement', return_value=assignment),
                  mock.patch.object(treekey, 'tree_key', return_value='fixture-source'),
                  mock.patch.object(gate, 'gate_suite_parent', return_value=PreparedTestRunsParent(repo)),
                  mock.patch.object(gate, 'test_run_folder', return_value=nullcontext()),
                  mock.patch.object(gate, 'gate_recovery', side_effect=recovery),
                  mock.patch.object(scratch, 'copy_lock', return_value=nullcontext()),
                  mock.patch.object(copies, 'source_owner', return_value=''),
                  mock.patch.object(conf, 'read', return_value=mock.Mock(value=mock.Mock(return_value=True))),
                  mock.patch.object(cloud_gate_run, 'working_tree', return_value=('tree', set())),
                  mock.patch.object(mac_linux, 'route') as guest,
                  mock.patch.object(gate, 'run_suites') as local,
                  mock.patch.object(cloud_gate_run, 'route') as aws,
                  redirect_stderr(io.StringIO()) as errors):
                if isinstance(outcome, GateResultUnknown):
                    guest.side_effect = outcome
                else:
                    guest.return_value = outcome
                arguments = ['--affected', '--full', '--repo', str(repo)]
                self.assertEqual(gate.main(arguments), status)
            place.assert_not_called()
            self.assertIn('fixture recovery cleanup failed', errors.getvalue())
            guest.assert_called_once()
            local.assert_not_called()
            aws.assert_not_called()

    def test_promote_only_skips_placement(self) -> None:
        for name in ('natedev', 'fixture-home'):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                registry = Path(directory) / 'build_targets.conf'
                _ = registry.write_text(f'targets={name}\nkind.{name}=local\nplatform.{name}=linux\n')
                with (mock.patch.dict(os.environ, {'CONF_DIR': directory}, clear=True),
                      mock.patch.object(first_step, 'admitted_run') as admit,
                      mock.patch.object(gate, 'run_gate_command', return_value=0) as run):
                    self.assertEqual(gate.main(['--promote-only', '--merge-branch', 'main']), 0)
                self.assertEqual(run.call_args.args[-1], name)
                admit.assert_not_called()

    def test_unplaced_named_modules_ask_the_queue_through_gate_step(self) -> None:
        repo = Path("/fixture/repo")
        names = ["aws_target/test_ledger.py", "aws_target/test_cloud_gate.py"]
        expected = [str(repo / "scripts/lib/py"), str(repo / "scripts/copies/copies.py"), "gate-step", "--repo", str(repo),
                    "--", "./scripts/lib/py", "scripts/production/gate.py", "--tests-only", "--repo", "{tree}",
                    "--module", names[0], "--module", names[1]]
        with (mock.patch.dict(os.environ, clear=True),
              mock.patch.object(gate, "outer_reservation", return_value=admission_client.NoOuterReservation()),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(expected, 0)) as step,
              mock.patch.object(gate, "run_suites") as local):
            outcome = gate.run_named_modules(repo, names, gate.SuiteMode.GATE)
        step.assert_called_once_with(expected, cwd=repo, check=False)
        local.assert_not_called()
        self.assertEqual([job.returncode for job in outcome.jobs], [0])

    def test_named_modules_the_gate_put_on_natedev_do_not_ask_the_queue(self) -> None:
        token = gate.GATE_CHOSE_NATEDEV.set(True)
        try:
            with (mock.patch.dict(os.environ, clear=True),
                  mock.patch.object(gate, "outer_reservation", return_value=admission_client.NoOuterReservation()),
                  mock.patch.object(gate, "run_named_modules_in_queue_place") as step,
                  mock.patch.object(admission_records, "read_memory_config", side_effect=conf.Unusable("fixture")),
                  self.assertRaises(GateRefused)):
                # The local path reads the memory settings first; the fixture stops it there.
                _ = gate.run_named_modules(Path("/fixture/repo"), ["lib/test_x.py"], gate.SuiteMode.GATE)
        finally:
            gate.GATE_CHOSE_NATEDEV.reset(token)
        step.assert_not_called()
