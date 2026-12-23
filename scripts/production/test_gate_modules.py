"""Gate checkpoint contracts."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast, final
from unittest import mock
import fcntl
import json
import os
import re
import unittest

from scripts.build_queue.step_estimator import read_measures
from scripts.copies import caller_env
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib import build_folders, conf_fixture
from scripts.lib.build_steps import MAC_LINUX_PRELAUNCH_REFUSED_STATUS
from scripts.production import gate
from scripts.production.checkpoint_run_test_support import MergeGateCheckpointFixture
from scripts.production.gate_test_support import SUITE_MODULE, gate_suites


@final
class MergeGateCheckpointTests(MergeGateCheckpointFixture):
    def test_module_folders_are_removed_after_success_and_preparation_error(self) -> None:
        prepare = gate.test_module_environment
        for fails in (False, True):
            with self.subTest(raises=fails):
                folders: list[Path] = []

                def prepare_module(root: Path, environment: dict[str, str]) -> dict[str, str]:
                    folders.append(root)
                    self.assertTrue(root.is_dir())
                    if fails:
                        raise RuntimeError("module preparation failed")
                    prepared = prepare(root, {**environment, "HERDR_BIN": "/host/herdr"})
                    self.assertEqual(prepared["HERDR_BIN"], MISSING_HERDR_BIN)
                    return prepared

                with mock.patch.object(gate, "test_module_environment", side_effect=prepare_module):
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, "module preparation failed"):
                            _ = self.run_gate("--tests-only", "--full")
                    else:
                        result = self.run_gate("--tests-only", "--full")
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(folders)
                self.assertTrue(all(not folder.exists() for folder in folders), folders)

    def test_finished_module_keeps_a_held_child_folder(self) -> None:
        prepare = gate.test_module_environment
        children: list[Path] = []

        def hold_child(root: Path, environment: dict[str, str]) -> dict[str, str]:
            child = root / "active-child"
            child.mkdir()
            lock = self.enterContext((root / "active-child.lock").open("wb"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            children.append(child)
            return prepare(root, environment)

        with mock.patch.object(gate, "test_module_environment", side_effect=hold_child):
            result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(children)
        self.assertTrue(all(child.is_dir() for child in children), children)

    def test_nested_modules_run_and_retry_from_their_own_folder_under_the_top_suite(self) -> None:
        nested = self.checkout / "scripts" / "hooks" / "tests" / "test_first.py"
        self.write(nested, SUITE_MODULE)
        _ = self.commit(self.checkout, "nested test fixture")
        self.write(self.state / "fail-first-hooks", "fail")
        result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        starts = [(row["suite"], row["module"]) for row in self.module_events() if row["event"] == "start"]
        self.assertCountEqual(starts, [("hooks", "test_first.py"), ("hooks", "tests/test_first.py")] * 2)
        self.assertIn("Rerun alone: hooks/tests/test_first.py passed", result.stdout)
        self.assertIn("Rerun alone: hooks/test_first.py passed", result.stdout)
        self.assertRegex(result.stdout, r"(?m)^hooks: OK \d+\.\d+s$")
        self.assertNotRegex(result.stdout, r"(?m)^tests:")
        launches = [call for call in self.calls() if call["tool"] == "suite-python"]
        runner = str(self.checkout / "scripts/test_times/module_run.py")
        # Each rerun names the failed test after the module's own folder and file.
        self.assertCountEqual([call["args"] for call in launches],
                              [[runner, str(folder), nested.name, *failed]
                               for folder in (nested.parent, nested.parent.parent)
                               for failed in ((), ("FixtureTest.test_gate_fixture",))])
        self.assertTrue(all(call["cwd"] == str(self.checkout) for call in launches))
        timings = read_measures(self.state / "runner" / "module_seconds.json")
        self.assertEqual(set(timings), {"hooks/test_first.py", "hooks/tests/test_first.py"})
        self.assertEqual(self.pass_records()[0]["suites"], ["hooks"])

    def test_gate_ignores_the_inherited_module_folder_for_placement(self) -> None:
        temporary = self.fixture_root.parent
        parent = temporary / "gate-test-runs"
        existing = parent / "inherited-module"
        existing.mkdir(parents=True)
        for inherited in (temporary / "missing-module", existing, self.root):
            with (self.subTest(inherited=inherited),
                  mock.patch.dict(self.environment, {build_folders.GATE_MODULE_TEMP_DIR: str(inherited)}),
                  mock.patch.object(gate, "gate_temporary", wraps=gate.gate_temporary) as allocate):
                self.clear_gate_events()
                result = self.run_gate("--tests-only", "--module", "hooks/test_first.py")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                allocate.assert_called_once_with(mock.ANY, "g", parent)
                self.assert_all_modules_started()
        self.assertTrue(existing.is_dir())

    @gate_suites("hooks", "message")
    def test_gate_and_affected_modules_use_the_checkout_test_runs(self) -> None:
        prepare = gate.test_module_environment
        output = self.root / "build/fixture/verify/deadbeef"
        output.mkdir(parents=True)
        (self.checkout / "target").symlink_to(output, target_is_directory=True)
        expected = self.root / "build/test-runs/fixture/verify/deadbeef"
        gate_root = self.fixture_root.parent
        inherited_run = gate_root / "test-runs/test-run-abcdefgh"
        inherited_run.mkdir(parents=True)
        deep_tmpdir = gate_root / "gate-invocation-abcdefghijklmnopqrstuvwxyz"
        deep_tmpdir.mkdir()
        caller_state = str(self.root / "caller-state")
        for flag in ("--tests-only", "--affected"):
            extra_root = inherited_run if flag == "--tests-only" else deep_tmpdir
            for inherited in (gate_root, extra_root):
                with self.subTest(mode=flag, inherited=inherited):
                    self.clear_gate_events()
                    job_folders: list[Path] = []

                    def prepare_module(root: Path, environment: dict[str, str]) -> dict[str, str]:
                        self.assertEqual(environment["XDG_STATE_HOME"], caller_state)
                        job_folders.append(root)
                        return prepare(root, environment)

                    environment = {"TMPDIR": str(inherited), "XDG_STATE_HOME": caller_state,
                                   "BUILDLOG_PREPARED_COPY": str(self.checkout)}
                    with (mock.patch.dict(self.environment, environment),
                          mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                          mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
                          mock.patch.object(gate, "test_module_environment", side_effect=prepare_module)):
                        result = self.run_gate(flag, "--module", "hooks/test_first.py", "--module", "message/test_first.py")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assert_all_modules_started()
                    self.assertCountEqual([root.name for root in job_folders], ["m0001", "m0002"])
                    for root in job_folders:
                        self.assertEqual(root.parent.parent, expected)
                        self.assertRegex(root.parent.name, r"^[gt]-[a-z0-9_]{8}$")
                        self.assertFalse(root.exists())

    @gate_suites("hooks")
    def test_box_gate_suite_and_module_use_the_selected_root(self) -> None:
        root = self.root / "box-gate"
        root.mkdir()
        made: list[Path] = []
        cleaned: set[Path] = set()
        mkdir = os.mkdir
        removal_hold = build_folders.hold_removal_names

        def check_hold(path: Path) -> None:
            name = build_folders.PublicationName(root, path)
            with (build_folders.host_publications(),
                  self.assertRaises(build_folders.PublicationNameHeld),
                  build_folders.hold_publication_names((name,), borrow=False)):
                self.fail(f"{path} can move during gate allocation or removal")

        def check_creation(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                           mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            name = os.fsdecode(path)
            if dir_fd is not None and (re.fullmatch(r"g-[a-z0-9_]{8}", name) or name == "m0001"):
                folder = root / name if name.startswith("g-") else made[0] / name
                check_hold(folder)
                made.append(folder)
            mkdir(path, mode, dir_fd=dir_fd)

        @contextmanager
        def check_cleanup(path: Path, parent: build_folders.AuthorizedRemovalParent, *stages: Path,
                          gate: Path | None = None, wait: bool = False) -> Generator[None]:
            with removal_hold(path, parent, *stages, gate=gate, wait=wait):
                if path in made:
                    self.assertEqual(parent.root, root)
                    check_hold(path)
                    cleaned.add(path)
                yield

        with (mock.patch.dict(os.environ, self.environment),
              conf_fixture.host_account_home(self.root / "home"),
              mock.patch.object(os, "mkdir", check_creation),
              mock.patch.object(build_folders, "hold_removal_names", check_cleanup)):
            run = gate.run_suites(self.checkout, machine=gate.WholeMachine(),
                                  suite_location=gate.GateBoxParent(root))
        self.assertTrue(run.passed, run.jobs)
        self.assertEqual(len(made), 2)
        self.assertEqual(cleaned, set(made))
        self.assertTrue(all(not path.exists() for path in made))

    def test_folders_without_test_modules_and_cached_files_are_not_suites(self) -> None:
        scripts = self.checkout / "scripts"
        self.write(scripts / "empty" / "helper.py", "raise AssertionError('helper was run')\n")
        self.write(scripts / "cached" / "__pycache__" / "test_cached.py",
                   "raise AssertionError('cached test was run')\n")
        (scripts / "empty" / "test_directory.py").mkdir()
        _ = self.commit(self.checkout, "non-test folder fixture")
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_all_modules_started()
        self.assertNotRegex(result.stdout, r"(?m)^(?:empty|cached|__pycache__):")
        self.assertEqual(self.pass_records()[0]["suites"], ["hooks"])

    @gate_suites()
    def test_an_empty_test_list_is_refused_before_any_job_runs(self) -> None:
        result = self.run_gate("--tests-only")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the test list is empty", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.module_events(), [])

    def test_dirty_merge_checkout_is_refused_without_destroying_changes(self) -> None:
        self.write(self.checkout / "subject.txt", "uncommitted\n")
        self.assert_refused_before_gate(self.run_gate())
        self.assertEqual((self.checkout / "subject.txt").read_text(), "uncommitted\n")
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)

    def test_untracked_showrunner_log_does_not_block_the_gate(self) -> None:
        self.write(self.checkout / "docs" / "plans" / "build-followups-log.md", "log\n")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.checkout / "docs" / "plans" / "build-followups-log.md").read_text(), "log\n")

    def test_merge_refuses_type_check_options_before_any_suite_runs(self) -> None:
        result = self.run_gate("--type-dirs", "scripts")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unrecognized arguments: --type-dirs scripts", result.stderr)
        self.assertEqual(self.module_events(), [])
        self.assert_not_pushed()
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)

    def test_merge_checkout_ahead_of_origin_is_refused(self) -> None:
        self.write(self.checkout / "local.txt", "local\n")
        local = self.commit(self.checkout, "unpublished merge work")
        self.assert_refused_before_gate(self.run_gate())
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), local)

    def test_a_local_production_doc_commit_goes_out_with_the_merge(self) -> None:
        # agents retire, add_unit and promote_showrunner leave their doc commit to the next merge push.
        self.write(self.checkout / "local.txt", "retired\n")
        local = self.commit(self.checkout, "production(fixture): retire alpha")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Local doc commit goes out with this merge: {local[:12]}", result.stdout)
        head = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), head)
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [head, local, self.checkpoint])

    def test_a_red_gate_keeps_the_local_production_doc_commit(self) -> None:
        self.write(self.checkout / "local.txt", "retired\n")
        local = self.commit(self.checkout, "production(fixture): retire alpha")
        self.write(self.state / "modify-tracked", "modify")
        result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), local)
        self.assert_not_pushed()

    def test_a_mac_linux_guest_that_took_no_run_undoes_the_merge(self) -> None:
        cause = "the guest did not arm the run: fixture SSH refused the connection"
        with mock.patch.object(gate, "run_gate_suites",
                               side_effect=gate.MacLinuxTookNoRun(f"Mac Linux guest took no run: {cause}")):
            result = self.run_gate()
        self.assertEqual(result.returncode, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines()[-2:],
                         ["Merge undone. The merge was not pushed.", f"Mac Linux guest took no run: {cause}"])
        self.assertNotIn("REFUSED", result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_a_mac_linux_guest_that_took_no_run_keeps_its_status_when_rollback_fails(self) -> None:
        refusal = "Mac Linux guest took no run: fixture SSH refused the connection"
        with (mock.patch.object(gate, "run_gate_suites", side_effect=gate.MacLinuxTookNoRun(refusal)),
              mock.patch.object(gate, "rollback_merge", side_effect=OSError("fixture rollback failed")) as rollback):
            result = self.run_gate()
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        rollback.assert_called_once_with(self.checkout, self.base, checkpoint=self.checkpoint,
                                         recorded_merge=merged, recovery=mock.ANY)
        self.assertEqual(result.returncode, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, result.stdout + result.stderr)
        self.assertIn(refusal, result.stderr)
        self.assertIn("fixture rollback failed", result.stderr)
        self.assertNotIn("merge undone", result.stderr)
        self.assert_not_pushed()

    def test_a_mac_linux_guest_that_took_no_run_keeps_the_recovery_record_when_save_fails(self) -> None:
        save = gate.GateRecovery.save

        def fail_cleanup_save(recovery: gate.GateRecovery) -> None:
            if recovery.rollback_head and not recovery.rollback:
                raise OSError("fixture recovery save failed")
            save(recovery)

        refusal = gate.MacLinuxTookNoRun("Mac Linux guest took no run: fixture SSH refused the connection")
        with (mock.patch.object(gate, "run_gate_suites", side_effect=refusal),
              mock.patch.object(gate.GateRecovery, "save", new=fail_cleanup_save)):
            result = self.run_gate()
        self.assertEqual(result.returncode, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, result.stdout + result.stderr)
        self.assertIn("fixture recovery save failed", result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        with mock.patch.dict(os.environ, self.environment):
            records = list(gate.gate_run_directory(self.checkout).glob("*.json"))
        self.assertEqual(len(records), 1, "The gate must keep the recovery record.")
        saved = cast(dict[str, object], json.loads(records[0].read_text()))
        self.assertEqual(saved["rollback"], self.base)

    def test_merge_checkout_behind_origin_is_refused(self) -> None:
        _ = self.git(self.unit, "push", "origin", "HEAD:integration")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), self.checkpoint)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.calls(), [])

    def test_wrong_checkout_branch_is_refused(self) -> None:
        _ = self.git(self.checkout, "checkout", "-b", "wrong-branch")
        self.assert_refused_before_gate(self.run_gate())

    def test_checkpoint_not_on_remote_unit_branch_is_refused(self) -> None:
        self.write(self.unit / "unpublished.txt", "unpublished\n")
        unpublished = self.commit(self.unit, "unpublished checkpoint")
        self.assert_refused_before_gate(self.run_gate(checkpoint=unpublished))

    def test_missing_checkpoint_is_refused(self) -> None:
        self.assert_refused_before_gate(self.run_gate(checkpoint="does-not-exist"))

    def test_missing_previous_checkpoint_is_refused(self) -> None:
        self.assert_refused_before_gate(self.run_gate(previous="does-not-exist"))


if __name__ == "__main__":
    _ = unittest.main()
