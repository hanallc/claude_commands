"""Run hand gates through the prepared copy and a private admission service."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import Future
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from textwrap import dedent
from typing import cast
import unittest
from unittest import mock

from scripts.aws_target import gate_dispatch
from scripts.aws_target.cloud_gate_test_support import fixture_pack
from scripts.aws_target.daily_limit import DailyLimitScope
from scripts.aws_target.ledger_test_support import install_aws_fixture_settings
from scripts.build_queue import admission_service, admission_wire, placement
from scripts.build_queue.admission_client import RESERVED_STEP_ENV
from scripts.build_queue.placement_test_support import PlacementFixture, register_scaler
from scripts.copies import copies
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES
from scripts.lib.checkout_test_support import copy_startup
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.python_startup.sitecustomize import GATE_PARENT_SOURCE_FD
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate
from scripts.production.gate_modules import discover_test_modules

REPOSITORY = Path(__file__).resolve().parents[2]
AWS_TARGET = "claude-aws"

FIXTURE_BOX = """\
import json, os, sys
from pathlib import Path

target, commit, mode, types, modules, result_path = sys.argv[1:]
row = dict(target=target, commit=commit, mode=mode, cwd=os.getcwd(),
           types=json.loads(types), modules=json.loads(modules))
Path(result_path).write_text(json.dumps(row))
"""


def fixture_box(repo: Path, *, mode: gate.SuiteMode, type_dirs: Sequence[str],
                assignment: placement.PlacementAssignment, selected: gate.AllModules | gate.TreeSelection,
                **_options: object) -> gate.GateRun:
    """Replace the remote box with a process and preserve the real caller handoff."""
    assert Path(os.environ["BUILDLOG_PREPARED_COPY"]) == repo
    assert copies.PREPARED_GATE_FD not in os.environ
    saved = admission_wire.read_assignment(Path(os.environ["BUILDLOG_PLACEMENT_FILE"]))
    assert saved.assignment == assignment
    modules = (selected.paths if isinstance(selected, gate.TreeSelection)
               else tuple(str(path.relative_to(repo)) for _, path in discover_test_modules(repo)))
    _ = subprocess.run(
        [sys.executable, "-IB", "-c", FIXTURE_BOX, assignment.destination.target,
         gate.checked_git(repo, "rev-parse", "HEAD"), mode.value, json.dumps(list(type_dirs)),
         json.dumps(modules), os.environ["GATE_BOX_FIXTURE_RESULT"]],
        cwd=repo, check=True, timeout=TEST_HANG_GUARD_SECS,
    )
    types = ((gate.GateJobResult("types", "basedpyright", 0, 0, "", kind=gate.GateJobKind.TYPE_CHECK),)
             if type_dirs else ())
    jobs = tuple(gate.GateJobResult(Path(module).parent.name, Path(module).name, 0, 0, "") for module in modules)
    return gate.GateRun((*jobs, *types), 0, 0)


def spending_allowed(_bindings: tuple[gate_dispatch.GateDispatchBinding, ...], _now: int,
                     _wake: Callable[[], None], _daily_limit: DailyLimitScope,
                     _run: placement.SpendingRun) -> Future[admission_service.ScalerEligibility]:
    answer: Future[admission_service.ScalerEligibility] = Future()
    answer.set_result(placement.AllowedHost())
    return answer


class HandGatePlacementTests(unittest.TestCase):
    def fixture_source(self, root: Path, environment: dict[str, str]) -> Path:
        repo = root / ".claude"
        script = repo / copies.GATE_SCRIPT
        script.parent.mkdir(parents=True)
        package = repo / "scripts/__init__.py"
        _ = package.write_text(f"__path__.append({str(REPOSITORY / 'scripts')!r})\n")
        production = repo / "scripts/production/__init__.py"
        _ = production.write_text(f"__path__.append({str(REPOSITORY / 'scripts/production')!r})\n")
        source = (REPOSITORY / copies.GATE_SCRIPT).read_text()
        ending = 'if __name__ == "__main__":\n    raise SystemExit(main())'
        self.assertIn(ending, source)
        entry = dedent('''\
            if __name__ == "__main__":
                from scripts.aws_target import cloud_gate_run as fixture_cloud
                from scripts.copies.test_copies_run import fixture_box
                from scripts.production import nightly_run
                from scripts.production.nightly_test_support import nightly_cgroup
                from unittest import mock

                fixture_cloud.route = fixture_box
                controller = sys.modules[__name__]
                with (nightly_cgroup(), mock.patch.object(controller, "is_gate_guest", return_value=False),
                      mock.patch.object(controller, "nightly_owner", return_value="fixture"),
                      mock.patch.object(nightly_run, "tell_not_run")):
                    raise SystemExit(main())
            ''')
        _ = script.write_text(source.replace(ending, entry))
        shim = repo / "scripts/lib/py"
        copy_startup(repo)
        _ = shim.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B "$@"\n')
        shim.chmod(0o700)
        (repo / "scripts/lib/test_fixture.py").touch()
        _ = subprocess.run(["git", "init", "-q", str(repo)], env=environment,
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                            str(root / "claude_commands.git")], env=environment,
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        return repo

    def check_aws_placement(self, arguments: Sequence[str], *, modules: Sequence[str] = ("scripts/lib/test_fixture.py",),
                            types: Sequence[str] = (), external: bool = False, nightly: bool = False) -> None:
        with PlacementFixture() as fixture:
            _ = register_scaler(fixture)
            install_aws_fixture_settings(fixture.root)
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                                     f"targets={AWS_TARGET}\nlanes.{AWS_TARGET}.claude_commands=1\n")
            environment = fixture_git_environment(fixture.root)
            for name in (*CALLER_RUN_VARIABLES, copies.PREPARED_GATE_FD, RESERVED_STEP_ENV,
                         "GATE_PARENT_PID", GATE_PARENT_SOURCE_FD, "COPIES_STEP_OWNER", "BUILDLOG_JOB_ITEM"):
                _ = environment.pop(name, None)
            staff = Path(environment["STAFF_FILE"])
            _ = staff.write_text('{"schema": 2, "rows": []}\n')
            observed = fixture.root / "box.json"
            environment["GATE_BOX_FIXTURE_RESULT"] = str(observed)
            repo = self.fixture_source(fixture.root, environment)
            _ = fixture_pack(fixture.root / ".local/state/build-targets/aws", repo=repo)
            commit = commit_repository(repo, "Fixture gate", env=environment)
            launcher = str(REPOSITORY / copies.GATE_SCRIPT)
            if types and not nightly:
                environment["COPIES_RUN_PID"] = str(os.getpid())
                launcher = str(repo / copies.GATE_SCRIPT)
            if nightly:
                _ = environment.pop("COPIES_RUN_PID", None)
                origin = str(fixture.root / "claude_commands.git")
                for words in (["init", "--bare", origin],
                              ["-C", origin, "fetch", str(repo), "HEAD:refs/heads/main"]):
                    _ = subprocess.run(["git", *words], cwd=repo, env=environment, check=True,
                                       capture_output=True, timeout=TEST_HANG_GUARD_SECS)
                # The gate reads the owner command from /proc to verify the placement.
                supervisor = fixture.root / "copies.py"
                _ = supervisor.write_text(dedent(f"""\
                    import sys
                    sys.path.insert(0, {str(REPOSITORY)!r})
                    from scripts.copies import copies
                    from scripts.production import nightly_run
                    from unittest import mock
                    from scripts.production.nightly_test_support import nightly_cgroup
                    with nightly_cgroup(), mock.patch.object(nightly_run, "tell_not_run"):
                        raise SystemExit(copies.main())
                    """))
                command = [str(supervisor), "basedpyright", "--repo", str(repo), "--production", "fixture",
                           "--owner", "fixture", "--item", "L3148"]
            elif external:
                command = [str(REPOSITORY / "scripts/copies/copies.py"), "run", "--repo", str(repo),
                           "--commit", commit, "--item", "L2676", "--owner", "fixture", "--", "./scripts/lib/py", launcher, *arguments]
            else:
                command = [launcher, *arguments, f"--checkout={repo}"]

            def provider(key: placement.HostEvidenceKey) -> placement.FreshHostEvidence:
                self.assertEqual(key.destination.target, AWS_TARGET)
                return placement.FreshHostEvidence(key, fixture.clock.now(),
                                                   key.configuration_generation, placement.AllowedHost())

            fixture.server.host_probe = provider
            with (mock.patch.object(admission_service, "scaler_availability", return_value=placement.AllowedHost()),
                  mock.patch.object(fixture.server.scaler_reader, "spending", side_effect=spending_allowed),
                  fixture.serving()):
                result = subprocess.run([sys.executable, "-B", *command], cwd=repo, env=environment,
                                        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            row = cast(dict[str, object], json.loads(observed.read_text()))
            self.assertEqual(row["target"], AWS_TARGET)
            self.assertEqual(row["commit"], commit)
            self.assertEqual(row["modules"], list(modules))
            self.assertEqual(row["types"], list(types))
            self.assertEqual(row["mode"], gate.SuiteMode.TARGETED.value if "--affected" in arguments else gate.SuiteMode.GATE.value)
            tree = Path(cast(str, row["cwd"]))
            self.assertTrue(tree.is_relative_to(fixture.root / "build"), tree)
            self.assertNotEqual(tree, repo)

    def test_hand_tests_only_runs_the_prepared_copy(self) -> None:
        self.check_aws_placement(("--tests-only",))

    def test_hand_named_module_runs_the_prepared_copy(self) -> None:
        self.check_aws_placement(("--tests-only", "--module", "lib/test_fixture.py"))

    def test_hand_types_only_runs_the_prepared_copy(self) -> None:
        self.check_aws_placement(("--types-only", "--merge-branch", "main"), modules=(), types=("scripts",))

    def test_nightly_basedpyright_routes_the_fetched_commit_to_the_cloud(self) -> None:
        self.check_aws_placement((), modules=(), types=("scripts",), nightly=True)

    def test_hand_affected_runs_the_prepared_copy(self) -> None:
        self.check_aws_placement(("--affected", "--full"))

    def test_copies_run_uses_the_prepared_gate_for_an_installed_launcher(self) -> None:
        self.check_aws_placement(("--affected", "--full"), external=True)

    def test_hand_gate_refuses_uncommitted_changes_before_placement(self) -> None:
        with PlacementFixture() as fixture:
            environment = fixture_git_environment(fixture.root)
            repo = self.fixture_source(fixture.root, environment)
            _ = commit_repository(repo, "Fixture gate", env=environment)
            (repo / "scripts/lib/test_fixture.py").unlink()
            for name in (*CALLER_RUN_VARIABLES, RESERVED_STEP_ENV, "GATE_PARENT_PID", GATE_PARENT_SOURCE_FD):
                _ = environment.pop(name, None)
            result = subprocess.run([sys.executable, "-B", str(REPOSITORY / copies.GATE_SCRIPT),
                                     "--tests-only", "--module", "lib/test_fixture.py", "--repo", str(repo)],
                                    env=environment, cwd=repo,
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(result.stderr, "REFUSED: Commit your changes first. The build queue runs a commit.\n")

    def test_gate_parent_identity_without_a_reservation_refuses(self) -> None:
        with PlacementFixture() as fixture:
            environment = fixture_git_environment(fixture.root)
            repo = self.fixture_source(fixture.root, environment)
            for name in (*CALLER_RUN_VARIABLES, RESERVED_STEP_ENV, copies.PREPARED_GATE_FD):
                _ = environment.pop(name, None)
            program = ("import os; from scripts.production import gate; "
                       + "os.environ.update(GATE_PARENT_PID=str(os.getppid()), BUILDLOG_CALLER='gate'); "
                       + "raise SystemExit(gate.main())")
            result = subprocess.run([sys.executable, "-B", "-c", program,
                                     "--tests-only", "--module", "lib/test_fixture.py", "--repo", str(repo)],
                                    env=environment, cwd=REPOSITORY, capture_output=True, text=True,
                                    check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(result.stderr, "REFUSED: The gate parent has no queue reservation\n")
