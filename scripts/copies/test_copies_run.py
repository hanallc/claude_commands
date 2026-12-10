"""Check that hand gates use the copy's queue request."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext, redirect_stderr
import io
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from scripts.build_queue import admission_records, admission_wire, first_step, placement, queue_place
from scripts.copies import copies
from scripts.lib import build_folders
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import gate


class HandGatePlacementTests(unittest.TestCase):
    def check_aws_placement(self, arguments: Sequence[str], *, external: bool = False) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / "unit's worktree"
            environment = {name: value for name, value in fixture_git_environment(root).items()
                           if name == "PATH" or name.startswith("GIT_")}
            environment.update(config_environment(root / "config"), HOME=str(root), CLAUDE_SESSION_NAME="fixture")
            registry = root / "config/build_targets.conf"
            _ = write_config_fixture(registry, "targets=claude-aws\nkind.claude-aws=scaler\n"
                                     + "settings.claude-aws=cloud_gate.conf\nenabled.claude-aws=on\n")
            script = repo / copies.GATE_SCRIPT
            script.parent.mkdir(parents=True)
            script.touch()
            _ = subprocess.run(["git", "init", "-q", str(repo)], env=environment, check=True)
            _ = subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                                str(root / "claude_commands.git")], env=environment, check=True)
            commit = commit_repository(repo, "Gate fixture", env=environment)
            prepared_arguments = (*arguments, "--repo", "{tree}")

            def place(request: admission_wire.PlacementRequest, _reason: str, **_options: object) -> None:
                candidate, = request.constraints.candidates
                self.assertEqual(candidate.destination.target, "claude-aws")
                self.assertEqual(candidate.destination.provider, "scaler")
                self.assertIsInstance(candidate.eligibility, placement.AllowedHost)
                self.assertEqual(request.constraints.command,
                                 ("./scripts/lib/py", copies.GATE_SCRIPT, *prepared_arguments))
                self.assertEqual(request.constraints.repository, str(repo))
                raise first_step.FirstStepRefused("Fixture reached AWS placement", 37)

            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(copies, "caller_owner", return_value="fixture"),
                  mock.patch.object(copies, "resolve_item", return_value=admission_records.ItemRecord("L2676", "SUBMITTED")),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(repo)) as snapshot,
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(root)),
                  mock.patch.object(queue_place, "wait_for_placement", side_effect=place) as queue,
                  mock.patch.object(gate, "run_tests_only") as local,
                  redirect_stderr(io.StringIO()) as errors):
                if external:
                    launcher = Path(copies.__file__).resolve().parents[2] / copies.GATE_SCRIPT
                    status = copies.main(["run", "--repo", str(repo), "--commit", commit, "--",
                                          "./scripts/lib/py", str(launcher), *prepared_arguments])
                else:
                    status = gate.main([*arguments, f"--checkout={script.parent}"])
            self.assertEqual(status, 37, errors.getvalue())
            queue.assert_called_once()
            local.assert_not_called()
            snapshot.assert_called_once()
            self.assertEqual(snapshot.call_args.args[:3], (repo, copies.CommittedSource(commit), copies.NO_MERGE))

    def test_hand_tests_only_reaches_aws(self) -> None:
        self.check_aws_placement(("--tests-only",))

    def test_hand_named_module_reaches_aws(self) -> None:
        self.check_aws_placement(("--tests-only", "--module", "lib/test_fixture.py"))

    def test_hand_types_only_reaches_aws(self) -> None:
        self.check_aws_placement(("--types-only", "--merge-branch", "main"))

    def test_hand_affected_reaches_aws(self) -> None:
        self.check_aws_placement(("--affected", "--full"))

    def test_copies_run_with_an_installed_gate_reaches_aws(self) -> None:
        self.check_aws_placement(("--tests-only",), external=True)

    def test_hand_gate_refuses_uncommitted_changes_before_placement(self) -> None:
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            environment = fixture_git_environment(repo)
            script = repo / copies.GATE_SCRIPT
            script.parent.mkdir(parents=True)
            script.touch()
            _ = subprocess.run(["git", "init", "-q", directory], env=environment, check=True)
            _ = commit_repository(repo, "Gate fixture", env=environment)
            _ = script.write_text("# A local change.\n")
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(copies, "run_copy") as submit,
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(gate.main(["--tests-only", "--repo", directory]), 1)
            self.assertEqual(errors.getvalue(), "REFUSED: Commit your changes first. The build queue runs a commit.\n")
            submit.assert_not_called()
