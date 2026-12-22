"""Test copies gate."""
from __future__ import annotations
from collections.abc import Callable
from contextlib import nullcontext, redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import unittest
from typing import cast
from unittest import mock
from scripts.copies import copies
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES
from scripts.build_queue import first_step
from scripts.lib import build_folders, copy_record, scratch
from scripts.lib.checkout_test_support import copy_runtime, copy_test_runner
from scripts.lib.python_startup.sitecustomize import TEST_RUNNER_FILES
from textwrap import dedent
from scripts.copies.standing_copy_test_support import StandingCopyFixture


def launch_copy_fixture(launch: Callable[[], subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    return launch()


class StandingTests(StandingCopyFixture):
    def test_run_refuses_a_named_gate_without_a_test_mode_before_admission(self) -> None:
        _ = self.commit_gate_validator()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli(command=("./scripts/lib/py", "scripts/production/gate.py", "--module", "x"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: --module needs --tests-only or --affected\n")
        admit.assert_not_called()

    def test_run_reports_the_gate_refusal_for_an_invalid_nightly_owner(self) -> None:
        from scripts.production import gate

        _ = self.commit_gate_validator()
        arguments = ("--nightly", "--merge-branch", "builds", "--unit", "Bad!")
        with (mock.patch.object(gate, "checked_gate_target", return_value=gate.NO_GATE_ASSIGNMENT),
              redirect_stderr(io.StringIO()) as direct_errors):
            self.assertEqual(gate.main(arguments), 1)
        command = (sys.executable, "scripts/production/gate.py", *arguments)
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            result = self.run_cli(command=command)
        admit.assert_not_called()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, direct_errors.getvalue())
        self.assertEqual(result.stderr, "REFUSED: 'Bad!': owner must match [a-z0-9][a-z0-9_-]*\n")

    def test_run_checks_the_absolute_gate_parser_against_the_snapshot(self) -> None:
        _ = self.commit_gate_script("""\
            def check_prepared_gate_source(arguments, parser, source):
                parser.error("The snapshot parser ran")
            """)
        launcher = Path(__file__).resolve().parents[1] / "production/gate.py"
        arguments = ("--checkout", "{tree}", "--tests-only", "--module", "copies/test_copies.py")
        for script in (str(launcher), "{tree}/scripts/production/gate.py"):
            with self.subTest(script=script):
                result = self.run_cli(command=(sys.executable, script, *arguments))
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "copies: The snapshot parser ran\n")

    def test_installed_gate_validates_named_modules_in_the_snapshot_before_admission(self) -> None:
        _ = self.commit_gate_validator()
        launcher = Path(__file__).resolve().parents[1] / "production/gate.py"
        command = (sys.executable, str(launcher), "--checkout", "{tree}", "--tests-only", "--module", "lib/test_new.py")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            missing = self.run_cli(command=command)
            self.assertEqual(missing.returncode, 2)
            self.assertIn("--module 'lib/test_new.py' does not name a test module", missing.stderr)
            admit.assert_not_called()

            module = self.source / "scripts/lib/test_new.py"
            module.parent.mkdir(parents=True, exist_ok=True)
            module.touch()
            _ = self.git(self.source, "add", str(module))
            _ = self.git(self.source, "commit", "-qm", "Add the named module to the snapshot")
            found = self.run_cli(command=command)
            self.assertNotEqual(found.returncode, 0)
            self.assertEqual(found.stderr, "copies: Fixture reached admission\n")
            admit.assert_called_once()

    def test_gate_started_by_a_shell_in_a_copy_submits_its_commit(self) -> None:
        runtime = self.base / "tools"
        copy_runtime(runtime)
        copy_test_runner(self.source)
        _ = self.git(self.source, "add", "--", *TEST_RUNNER_FILES)
        commit = self.commit_gate_script(f"""\
            from pathlib import Path
            from unittest.mock import patch

            from scripts.copies import copies
            from scripts.production import gate

            def submit(args, command, policy, merge, **_options):
                assert Path(args.repo) == Path.cwd(), args.repo
                assert Path(args.repo) != Path({str(self.source)!r}), args.repo
                assert policy.revision == gate.checked_git(Path.cwd(), "rev-parse", "HEAD")
                assert command == ["./scripts/lib/py", "scripts/production/gate.py",
                                   "--tests-only", "--repo", "{{tree}}"], command
                return 17

            with patch.object(copies, "run_copy", side_effect=submit) as submit_run:
                result = gate.main()
                submit_run.assert_called_once()
            raise SystemExit(result)
            """)
        environment = {key: value for key, value in os.environ.items()
                       if key not in (*CALLER_RUN_VARIABLES, "GATE_PARENT_PID")}
        with mock.patch.dict(os.environ, environment, clear=True):
            result = self.cli("run", "--repo", str(self.source), "--commit", commit, "--item", "L2467",
                              "--", "sh", "-c", 'exec "$@"', "gate-shell", "env",
                              f"VERIFY_SCRIPT_PIN={runtime}", str(runtime / "scripts/lib/py"),
                              "scripts/production/gate.py", "--tests-only")
        self.assertEqual(result.returncode, 17, result.stdout + result.stderr)

    def test_run_refuses_a_module_with_the_scripts_prefix_before_admission(self) -> None:
        _ = self.commit_gate_validator()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli(command=("./scripts/lib/py", "scripts/production/gate.py",
                                           "--tests-only", "--module", "scripts/lib/test_fixture.py"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--module 'scripts/lib/test_fixture.py' needs a path under scripts/", result.stderr)
        self.assertIn("lib/test_x.py", result.stderr)
        admit.assert_not_called()

    def test_run_refuses_a_module_absent_from_the_requested_commit_before_admission(self) -> None:
        revision = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir(parents=True)
        test.touch()
        _ = self.git(self.source, "add", str(test))
        _ = self.git(self.source, "commit", "-qm", "Add the test module")
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli("--commit", revision, command=(
                "./scripts/lib/py", "scripts/production/gate.py", "--tests-only", "--module", "lib/test_fixture.py"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--module 'lib/test_fixture.py' does not name a test module", result.stderr)
        admit.assert_not_called()

    def test_run_checks_both_gate_script_spellings_with_a_dot_segment(self) -> None:
        _ = self.commit_gate_validator()
        arguments = ("--tests-only", "--module", "lib/test_missing.py")
        for script in ("./scripts/production/gate.py", "{tree}/./scripts/production/gate.py"):
            with (self.subTest(script=script),
                  mock.patch.object(first_step, "admitted_run",
                                    side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit):
                result = self.run_cli(command=(sys.executable, script, *arguments))
                admit.assert_not_called()
                self.assertEqual(result.returncode, 2)
                self.assertIn("--module 'lib/test_missing.py' does not name a test module", result.stderr)

    def test_run_admits_a_module_from_the_requested_commit_once(self) -> None:
        _ = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir(parents=True)
        test.touch()
        _ = self.git(self.source, "add", str(test))
        _ = self.git(self.source, "commit", "-qm", "Add the test module")
        revision = self.git(self.source, "rev-parse", "HEAD")
        _ = self.git(self.source, "rm", str(test))
        _ = self.git(self.source, "commit", "-qm", "Remove the test module")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            result = self.run_cli("--commit", revision, command=("./scripts/lib/py", "scripts/production/gate.py",
                "--affected", "--module", "lib/test_fixture.py", "--repo", "{tree}"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: Fixture reached admission\n")
        admit.assert_called_once()

    def test_run_refuses_an_inner_repo_outside_the_requested_snapshot(self) -> None:
        revision = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir()
        test.touch()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli("--commit", revision, command=(sys.executable, "scripts/production/gate.py",
                "--tests-only", "--module", "lib/test_fixture.py", "--repo", str(self.source)))
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("The gate --repo must stay in the prepared source.", result.stderr)
        admit.assert_not_called()

    def test_run_refuses_a_repo_path_that_only_matches_the_validation_snapshot(self) -> None:
        _ = self.commit_gate_validator()
        test = self.source / "scripts/lib/test_fixture.py"
        test.parent.mkdir()
        test.touch()
        _ = self.git(self.source, "add", str(test))
        _ = self.git(self.source, "commit", "-qm", "Add the test module")
        for repo in ("../source", "./{tree}"):
            with self.subTest(repo=repo), mock.patch.object(first_step, "admitted_run") as admit:
                result = self.run_cli(command=(sys.executable, "scripts/production/gate.py",
                    "--tests-only", "--module", "lib/test_fixture.py", f"--checkout={repo}"))
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("Use --repo '{tree}'.", result.stderr)
                admit.assert_not_called()

    def test_run_launches_alternate_gate_script_paths_without_early_validation(self) -> None:
        revision = self.commit_gate_script("""\
            from pathlib import Path
            import sys

            def check_prepared_gate_source(arguments, parser, source):
                raise AssertionError("An alternate script path reached validation")

            assert sys.argv[1:] == ["--targeted", str(Path.cwd())]
            """)
        for script in (str(self.source / "scripts/production/gate.py"),
                       "{tree}/scripts/production/../production/gate.py", "scripts/production/../production/gate.py"):
            with self.subTest(script=script):
                run_gate = mock.Mock(side_effect=launch_copy_fixture)
                admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
                with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit:
                    result = self.run_cli("--commit", revision,
                                          command=(sys.executable, script, "--targeted", "{tree}"))
                self.assertEqual(result.returncode, 0, result.stderr)
                admit.assert_called_once()
                run_gate.assert_called_once()

    def test_run_checks_only_the_requested_module_paths(self) -> None:
        _ = self.commit_gate_validator()
        named = self.source / "scripts/lib/test_fixture.py"
        named.parent.mkdir()
        named.touch()
        unrelated = self.source / "scripts/test_unrelated.py"
        unrelated.touch()
        _ = self.git(self.source, "add", str(named), str(unrelated))
        _ = self.git(self.source, "commit", "-qm", "Add the fixture modules")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            result = self.run_cli(command=(sys.executable, "scripts/production/gate.py",
                "--tests-only", "--module", "lib/test_fixture.py"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: Fixture reached admission\n")
        admit.assert_called_once()

    def test_run_uses_the_gate_parser_from_the_requested_revision(self) -> None:
        revision = self.commit_gate_script("""\
            def check_prepared_gate_source(arguments, parser, source):
                parser.add_argument("--selected-option", action="store_true", required=True)
                parser.parse_args(arguments)
            """)
        _ = self.commit_gate_validator()
        command = (sys.executable, "scripts/production/gate.py")
        with mock.patch.object(first_step, "admitted_run",
                               side_effect=first_step.FirstStepRefused("Fixture reached admission")) as admit:
            refused = self.run_cli("--commit", revision, command=command)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("the following arguments are required: --selected-option", refused.stderr)
            admit.assert_not_called()
            result = self.run_cli("--commit", revision, command=(*command, "--selected-option"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "copies: Fixture reached admission\n")
        admit.assert_called_once()

    def test_run_preserves_a_legacy_gate_without_a_validator(self) -> None:
        revision = self.commit_gate_script("""\
            import argparse

            assert __name__ == "__main__"
            parser = argparse.ArgumentParser()
            parser.add_argument("--targeted", action="store_true", required=True)
            parser.parse_args()
            """)
        _ = self.commit_gate_validator()
        run_gate = mock.Mock(side_effect=launch_copy_fixture)
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
        with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit:
            result = self.run_cli("--commit", revision,
                                  command=(sys.executable, "scripts/production/gate.py", "--targeted"))
        self.assertEqual(result.returncode, 0, result.stderr)
        admit.assert_called_once()
        run_gate.assert_called_once()

    def test_run_does_not_validate_an_unrelated_gate_script_or_module(self) -> None:
        _ = self.commit_gate_validator()
        vendor_script = "vendor/tool/scripts/production/gate.py"
        for name in ("tools/gate.py", vendor_script):
            script = self.source / name
            script.parent.mkdir(parents=True)
            _ = script.write_text("import sys\nassert sys.argv[1:] == ['--report']\n")
            _ = self.git(self.source, "add", str(script))
        _ = self.git(self.source, "commit", "-qm", "Add the report commands")
        for program in (("tools/gate.py",), ("-m", "tools.gate"), (vendor_script,)):
            with self.subTest(program=program):
                run_gate = mock.Mock(side_effect=launch_copy_fixture)
                admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
                with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)):
                    result = self.run_cli(command=(sys.executable, *program, "--report"))
                self.assertEqual(result.returncode, 0, result.stderr)
                run_gate.assert_called_once()

    def test_run_passes_qualified_gate_module_arguments_to_the_child(self) -> None:
        _ = self.commit_gate_script("""\
            import sys

            def check_prepared_gate_source(arguments, parser, source):
                raise AssertionError("A module invocation reached validation")

            assert sys.argv[1:] == ["--tests-only", "--module", "x"]
            """)
        run_gate = mock.Mock(side_effect=launch_copy_fixture)
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
        command = (sys.executable, "-m", "scripts.production.gate")
        with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit:
            refused = self.run_cli(command=(*command, "--module", "x"))
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stderr, "copies: --module needs --tests-only or --affected\n")
            admit.assert_not_called()
            result = self.run_cli(command=(*command, "--tests-only", "--module", "x"))
        self.assertEqual(result.returncode, 0, result.stderr)
        admit.assert_called_once()
        run_gate.assert_called_once()

    def test_run_launches_the_qualified_gate_without_a_prepared_handoff(self) -> None:
        revision = self.commit_gate_script(f"""\
            import os
            from pathlib import Path
            import sys

            def parse(arguments, parser):
                parser.add_argument("--repo")
                return parser.parse_args(arguments)

            def check_prepared_gate_source(arguments, parser, source):
                parse(arguments, parser)

            if __name__ == "__main__":
                import argparse

                root = Path.cwd()
                assert Path(__file__).parents[2] == root
                assert parse(sys.argv[1:], argparse.ArgumentParser()).repo == str(root)
                assert {copies.PREPARED_GATE_FD!r} not in os.environ
            """)
        _ = self.commit_gate_script("raise SystemExit(9)\n")
        run_gate = mock.Mock(side_effect=launch_copy_fixture)
        admitted = mock.Mock(spec=first_step.FirstStepAdmission, run_gate=run_gate)
        with mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)):
            result = self.run_cli("--commit", revision,
                command=(sys.executable, "-m", "scripts.production.gate", "--repo", "{tree}"))
        self.assertEqual(result.returncode, 0, result.stderr)
        run_gate.assert_called_once()

    def test_run_prints_gate_help_without_admission(self) -> None:
        _ = self.commit_gate_validator()
        with mock.patch.object(first_step, "admitted_run") as admit:
            result = self.run_cli(command=(sys.executable, "scripts/production/gate.py", "--help"))
        self.assertEqual(result.returncode, 0)
        self.assertIn("usage: gate.py", result.stdout)
        admit.assert_not_called()

    def test_run_uses_tree_cwd_substitution_and_command_exit_status(self) -> None:
        output = self.base / "command-result.json"
        evidence = self.base / "build-evidence.json"
        # A shell writer starts no Python process, so each case costs one start less.
        program = dedent("""\
            printf '["%s", "%s"]' "$(pwd -P)" "$2" > "$1"
            built=target
            mkdir -p "$built/debug" "$built/release"
            printf 'binary\\000x' > "$built/debug/x"
            chmod 751 "$built/debug/x"
            printf 'binary\\000y' > "$built/release/y"
            chmod 705 "$built/release/y"
            mkdir -p "$built/debug/broken"
            printf '["%s", "%s"]' "$(git rev-parse HEAD)" "$(pwd -P)/target" > "$3"
            exit "$4"
            """)
        verifier = self.base / "verify.sh"
        _ = verifier.write_text(dedent("""\
            python=$1 script=$2 program=$3
            shift 3
            tree=$(git write-tree)
            exec "$python" "$script" hold --repo "$COPIES_STEP_SOURCE" --tree "$tree" \
                -- sh -euc "$program" writer "$@"
            """))
        copy_write = program.replace("built=target", 'built="$CARGO_TARGET_DIR"')
        cases = (
            ("plain", (), 7, False),
            ("published", ("target/debug/x", "target/release/y"), 0, False),
            ("command-failed", ("target/debug/x", "target/release/y"), 7, False),
            ("applied", ("target/debug/x",), 0, True),
            ("partly-built", ("target/debug/x", "target/debug/missing"), 7, False),
            ("not-built", ("target/debug/missing",), 0, False),
            ("not-built-command-failed", ("target/debug/missing",), 7, False),
            ("copy-failed", ("target/debug/x", "target/debug/broken"), 0, False),
            ("copy-and-command-failed", ("target/debug/x", "target/debug/broken"), 7, False),
            ("retained-copy-file", ("target/debug/x",), 0, False),
            ("touched-copy-file", ("target/debug/x",), 0, False),
            ("explicit-target-dir", ("target/debug/x",), 0, False),
            ("two-changed-target-dirs", ("target/debug/x",), 0, False),
            ("metadata-only", ("target/debug/x",), 0, False),
            ("copy-symlink-loop", ("target/debug/loop", "report.txt"), 0, False),
            ("replaced-copy-symlink-loop", ("target/debug/loop",), 0, False),
        )
        for label, requested, command_exit, apply in cases:
            with self.subTest(case=label):
                previous_target = self.gates / "1/target"
                if previous_target.is_dir():
                    shutil.rmtree(previous_target)
                options = [part for path in requested for part in ("--publish", path)]
                if apply:
                    _ = (self.source / "untracked.txt").write_text("gate publication\n")
                    options.extend(("--apply-uncommitted", str(self.source)))
                folders_before = {folder.path for folder in scratch.folders()}
                arguments = (str(output), "checkout={tree}/tracked.txt", str(evidence), str(command_exit))
                if label in ("retained-copy-file", "touched-copy-file", "metadata-only", "copy-symlink-loop",
                             "replaced-copy-symlink-loop"):
                    with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as copy:
                        old = copy / "target/debug/x"
                        old.parent.mkdir(parents=True, exist_ok=True)
                        _ = old.write_bytes(b"old binary")
                        if label in ("copy-symlink-loop", "replaced-copy-symlink-loop"):
                            loop = old.with_name("loop")
                            loop.unlink(missing_ok=True)
                            loop.symlink_to(loop.name)
                    touch = "touch target/debug/x\n"
                    copy_command = copy_write
                    if label == "touched-copy-file":
                        copy_command = touch + copy_write
                    elif label == "metadata-only":
                        copy_command = touch
                    elif label == "copy-symlink-loop":
                        copy_command = "printf 'step report\\n' > report.txt"
                    elif label == "replaced-copy-symlink-loop":
                        copy_command = dedent("""\
                            rm target/debug/loop
                            printf replacement > target/debug/loop
                            """)
                    result = self.run_cli(*options, command=(
                        "sh", "-eu", str(verifier), sys.executable,
                        str(Path(copies.__file__).resolve()), copy_command, *arguments,
                    ))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    published = [Path(line.removeprefix("published: ").rsplit(" ", 1)[0])
                                 for line in result.stdout.splitlines() if line.startswith("published: ")]
                    if label == "metadata-only":
                        self.assertEqual(published, [])
                    elif label == "copy-symlink-loop":
                        self.assertEqual([path.name for path in published], ["report.txt"], result.stderr)
                        self.assertEqual(published[0].read_text(), "step report\n")
                    elif label == "replaced-copy-symlink-loop":
                        self.assertEqual([path.name for path in published], ["loop"], result.stderr)
                        self.assertEqual(published[0].read_bytes(), b"replacement")
                    else:
                        self.assertEqual(len(published), 1, result.stderr)
                        self.assertEqual(published[0].read_bytes(), b"binary\x00x")
                    expected = b"binary\x00x" if label in ("retained-copy-file", "touched-copy-file") else b"old binary"
                    self.assertEqual(old.read_bytes(), expected)
                    continue
                if label in ("explicit-target-dir", "two-changed-target-dirs"):
                    inherited = self.base / label
                    stale = inherited / "debug/x"
                    stale.parent.mkdir(parents=True)
                    _ = stale.write_bytes(b"stale inherited binary")
                    # The last argument names the target folder, after "--target-dir".
                    target_program = program.replace("built=target", 'built="$6"')
                    target_directory = "target"
                    if label == "two-changed-target-dirs":
                        target_directory = "target/override"
                        target_program = (
                            'mkdir -p "$CARGO_TARGET_DIR/debug"\n'
                            + "printf 'new default binary' > \"$CARGO_TARGET_DIR/debug/x\"\n"
                            + target_program)
                    with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(inherited)}):
                        result = self.run_cli(*options, command=(
                            "sh", "-euc", target_program, "writer", *arguments, "--target-dir", target_directory,
                        ))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    published = [Path(line.removeprefix("published: ").rsplit(" ", 1)[0])
                                 for line in result.stdout.splitlines() if line.startswith("published: ")]
                    self.assertEqual(len(published), 1, result.stderr)
                    self.assertEqual(published[0].read_bytes(), b"binary\x00x")
                    self.assertEqual(stale.read_bytes(), b"stale inherited binary")
                    continue
                result = self.run_cli(*options, command=("sh", "-euc", program, "writer", *arguments))
                self.assertEqual(result.returncode, command_exit, result.stderr)
                row = cast(list[str], json.loads(output.read_text()))
                checkout = Path(row[0])
                self.assertEqual(row, [str(checkout), f"checkout={checkout}/tracked.txt"])
                self.assertEqual(checkout, self.gates / "1")
                self.assertEqual(build_folders.build_folder_state(checkout), "free")
                commit, target = cast(list[str], json.loads(evidence.read_text()))
                self.assertEqual(Path(target), checkout / "target")
                if apply:
                    self.assertNotEqual(commit, self.head)
                else:
                    self.assertEqual(commit, self.head)
                lines = [line for line in result.stdout.splitlines() if line.startswith("published: ")]
                folders_after = {folder.path for folder in scratch.folders()}
                if "target/debug/broken" in requested:
                    self.assertIn("copies: publish:", result.stderr)
                    self.assertIn("Is a directory", result.stderr)
                    self.assertEqual(lines, [], result.stdout)
                    self.assertEqual(folders_after, folders_before)
                    continue
                missing = [path for path in requested if path.endswith("/missing")]
                self.assertEqual(result.stderr.splitlines(),
                                 [f"copies: publish: {path} not built" for path in missing])
                built = [path for path in requested if path not in missing]
                self.assertEqual(len(lines), len(built), result.stdout)
                if not built:
                    self.assertEqual(folders_after, folders_before)
                    continue
                published = [Path(line.removeprefix("published: ").rsplit(" ", 1)[0]) for line in lines]
                publication = published[0].parent
                self.assertEqual(folders_after - folders_before, {publication})
                self.assertTrue(publication.is_relative_to(self.base / "scratch"))
                self.assertFalse(publication.is_relative_to(checkout))
                self.assertEqual([path.parent for path in published], [publication] * len(built))
                self.assertEqual([path.name for path in published], [Path(path).name for path in built])
                self.assertEqual([line.rsplit(" ", 1)[1] for line in lines], [commit] * len(built))
                record = scratch.task_of(publication)
                assert isinstance(record, copy_record.Registered)
                self.assertTrue(record.fields["throwaway"])
                self.assertTrue(record.task.startswith("until:"))
                manifest = cast(dict[str, object], json.loads((publication / "manifest.json").read_text()))
                self.assertEqual(manifest, {
                    "repository": self.source.name, "commit": commit, "command_exit": command_exit,
                    "files": [path.name for path in published],
                })
                files = {"target/debug/x": (b"binary\x00x", 0o751), "target/release/y": (b"binary\x00y", 0o705)}
                expected = [files[relative] for relative in built]
                copies.remove_trees(self.owner_id)
                for path, (content, mode) in zip(published, expected, strict=True):
                    self.assertTrue(path.is_absolute())
                    self.assertFalse(path.is_symlink())
                    self.assertTrue(stat.S_ISREG(path.stat().st_mode))
                    self.assertEqual(path.read_bytes(), content)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)


if __name__ == "__main__":
    _ = unittest.main()
