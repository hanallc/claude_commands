"""Exercise checkpoint merges against disposable repositories and command stubs."""

from __future__ import annotations

from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.production import checkpoint_gate, gate

from scripts.agents import remote
from scripts.agents.remote import local_machine

from scripts.production.staff_test_support import fixture_runtime_id, isolated_staff_file, unit_membership, recorded_showrunner
from scripts.production import staff

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from unittest import mock
from pathlib import Path
from typing import cast, final, override
from zoneinfo import ZoneInfo

from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit,
                                           command_daily_limit)
from scripts.build_queue import admission_client, admission_protocol, admission_records, ci_cargo_front, placement
from scripts.copies import copies
from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission
from scripts.production import delivery_store, land_queue, merge_bisect, merge_checkpoint
from scripts.berth import work_name
from scripts.direct import phase_reservation, recorder_state
from scripts.worktree import worktrees
from scripts.production import showrunners
from scripts.production import change_review, production_doc

from scripts.lib import build_folders, conf_fixture, main_publish, output_sweep_request, process_start, process_stop, scratch, step_report
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture

from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.merge_checkpoint_test_support import (
    DELIVERS, REAL_MERGE_TESTS, STARTED, STUB, TRIAL, MergeCheckpointFixture, configure_test_environment,
)

MAC_RECOVERY = ("{ [ ! -f scripts/lib/waiting_rows.py ] || "
                + "scripts/lib/py scripts/lib/waiting_rows.py fast-forward HEAD; }")


def setUpModule() -> None:
    state = Path(tempfile.mkdtemp(prefix="checkpoint-zone-fixture-")).resolve()
    unittest.addModuleCleanup(shutil.rmtree, state)
    environment = fixture_git_environment(state)
    _ = environment.pop("BASH_ENV", None)
    environment["ZONE_STATE"] = str(state)
    unittest.enterModuleContext(mock.patch.dict(os.environ, environment, clear=True))
    configure_test_environment()


class ParentProductionTests(unittest.TestCase):
    def test_merge_checkpoint_marks_gate_commands_and_runs_verify_directly(self) -> None:
        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            folder = Path(temporary).resolve()
            production = production_doc.ProductionDocument(folder / "production.md", "fixture", "merge", folder,
                folder / "production.log", ZoneInfo("UTC"))
            gate = ("env", "FIXTURE_MERGE=1", "scripts/lib/py",
                    str(Path(checkpoint_gate.__file__).with_name("gate.py")), "--tests-only")
            verify = ("./verify.sh", "test", "fixture")
            commands = (gate, verify)
            result = subprocess.CompletedProcess(gate, 0, "", "")
            with mock.patch.object(subprocess, "run", return_value=result) as run:
                _ = merge_checkpoint.run_checkpoint_tests(production, (), commands, frozenset(), frozenset(),
                    folder / "test.log", "fixture-tip", "fixture-base", checkpoint="fixture-tip",
                    base_tip="")
            submitted = [cast(list[str], call.args[0]) for call in run.call_args_list]
            self.assertEqual(len(submitted), 2)
            self.assertIn("--merge-test", submitted[0])
            self.assertEqual(submitted[1], list(verify))
            self.assertEqual(cast(dict[str, str], run.call_args_list[1].kwargs["env"])[placement.MERGE_TEST_RUN_ENV], "1")

    def test_rust_merge_test_ranks_ahead_of_an_older_step(self) -> None:
        with AdmissionFixture() as fixture:
            folder = fixture.root
            production = production_doc.ProductionDocument(folder / "production.md", "fixture", "merge", folder,
                folder / "production.log", ZoneInfo("UTC"))
            command = ("./verify.sh", "test", "fixture")
            result = subprocess.CompletedProcess(command, 0, "", "")
            with mock.patch.object(subprocess, "run", return_value=result) as run:
                _ = merge_checkpoint.run_checkpoint_tests(production, (), (command,), frozenset(), frozenset(),
                    folder / "test.log", "fixture-tip", "fixture-base", checkpoint="fixture-tip",
                    base_tip="")
            environment = cast(dict[str, str], run.call_args.kwargs.get("env", dict(os.environ)))
            fixture.free(0)
            fixture.hold_starts()
            older = fixture.request()
            self.assertIsInstance(fixture.server.handle_request(older)[0], admission_protocol.Wait)
            fixture.clock.advance(1)
            rust = fixture.request()
            with mock.patch.dict(os.environ, {**environment, "CLAUDE_SESSION_NAME": "rust-merge",
                    "BUILDLOG_VERIFY_VERB": "test", "BUILDLOG_VERIFY_CALL": "verify.sh test fixture",
                    "BUILDLOG_VERIFY_POSITION": "1", "BUILDLOG_VERIFY_TOTAL": "1"}, clear=True):
                request = admission_client.step_request(list(rust.argv), rust.cwd, rust.owner, rust.since,
                    rust.sidecar, rust.episode, rust.profile)
            self.assertIsInstance(fixture.server.handle_request(request)[0], admission_protocol.Wait)
            self.assertEqual(fixture.queue_pids(), [rust.owner.pid, older.owner.pid])
            self.assertEqual(request.identity.run_kind, placement.MERGE_TEST_RUN)

    def test_land_group_tip_marks_its_gates_as_merge_test_runs(self) -> None:
        # A land group (run_to_end) sent its gate without the merge test mark (List 1670, live 12:53 +07 Dec 17).
        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            folder = Path(temporary).resolve()
            _ = subprocess.run(["git", "init", "-q", str(folder)], check=True)
            _ = subprocess.run(["git", "-C", str(folder), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                                "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
            tip = subprocess.run(["git", "-C", str(folder), "rev-parse", "HEAD"], check=True, capture_output=True,
                                 text=True).stdout.strip()
            production = production_doc.ProductionDocument(folder / "production.md", "fixture", "merge", folder,
                folder / "production.log", ZoneInfo("UTC"))
            gate = ["python3", "scripts/production/gate.py", "--tests-only"]
            marks: list[tuple[str, ...]] = []

            def run_steps(*_: object, **_options: object) -> tuple[mock.Mock]:
                marks.append(checkpoint_gate.merge_test_options(gate))
                return (mock.Mock(result=merge_bisect.Passed(), retried=()),)

            with (mock.patch.object(checkpoint_gate, "restore_test_tree"),
                  mock.patch.object(checkpoint_gate, "test_steps",
                                    return_value=(checkpoint_gate.CheckpointTestStep("gate", gate, folder),)),
                  mock.patch.object(checkpoint_gate, "run_test_steps", side_effect=run_steps)):
                result = merge_checkpoint._test_group_tip(  # pyright: ignore[reportPrivateUsage]
                    production, (), (), tip, tip, folder / "test.log")
            self.assertEqual(result.results, {merge_bisect.CommandId(".", tuple(gate)): merge_bisect.Passed()})
            self.assertEqual(marks, [(copies.MERGE_TEST_FLAG,)])

    def test_parent_production_resolves_the_parent_at_the_time_of_use(self) -> None:
        # List 921: a batch row read the parent document at its path from before a folder move.
        captured = cast(production_doc.Production, object())
        moved = cast(production_doc.Production, object())
        fields = [None] * len(merge_checkpoint.MergeRequest._fields)
        request = merge_checkpoint.MergeRequest._make(fields)._replace(staff_parent=captured)
        with mock.patch.object(production_doc, "current_production", return_value=moved) as current:
            self.assertIs(request.parent_production, moved)
        current.assert_called_once_with(captured)
        refusal = production_doc.Refusal("cannot read production doc: gone")
        with (mock.patch.object(production_doc, "current_production", side_effect=refusal),
              self.assertRaisesRegex(OSError, "gone")):
            _ = request.parent_production


class PromotionEditConflictTests(unittest.TestCase):
    def test_promotion_compares_cleaned_worktree_and_index_to_target(self) -> None:
        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            root = Path(temporary)
            repo = root / "repo"
            repo.mkdir()
            environment = {**fixture_git_environment(root), "XDG_STATE_HOME": str(root / "state"),
                           "CONF_DIR": str(repo / "config")}

            def git(*arguments: str) -> str:
                return subprocess.check_output(["git", *arguments], cwd=repo, env=environment, text=True).strip()

            _ = git("init", "-q")
            _ = git("config", "filter.fixture.clean", "sed '/^local:/d'")
            _ = git("config", "filter.fixture.smudge", "cat")
            _ = git("config", "filter.fixture.required", "true")
            _ = (repo / ".gitattributes").write_text("*.txt filter=fixture\n")
            files = (repo / "settings.txt", repo / "quote\" and\nnewline.txt")
            removed = repo / "removed.txt"
            link = repo / "link"
            for file in (*files, removed):
                _ = file.write_text("base\n")
            link.symlink_to(removed.name)
            base = commit_repository(repo, "Fixture base", env=environment)
            for file in files:
                _ = file.write_text("target\n")
            files[1].chmod(0o755)
            removed.unlink()
            link.unlink()
            link.symlink_to(files[0].name)
            target = commit_repository(repo, "Fixture target", env=environment)
            _ = git("reset", "--hard", base)

            for file in files:
                _ = file.write_text("target\nlocal: kept by the worktree\n")
            files[1].chmod(0o755)
            removed.unlink()
            link.unlink()
            link.symlink_to(files[0].name)
            with mock.patch.dict(os.environ, environment, clear=True):
                self.assertEqual(gate.promotion_edit_conflict(repo, target), "")
                _ = git("add", "-u")
                index = (repo / ".git/index").read_bytes()
                self.assertEqual(gate.promotion_edit_conflict(repo, target), "")
                self.assertEqual((repo / ".git/index").read_bytes(), index)

                _ = files[0].write_text("different\nlocal: kept by the worktree\n")
                refusal = 'promotion refused: tracked edits overlap promotion: "settings.txt"'
                self.assertEqual(gate.promotion_edit_conflict(repo, target), refusal)
                _ = git("add", "settings.txt")
                _ = files[0].write_text("target\nlocal: kept by the worktree\n")
                self.assertEqual(gate.promotion_edit_conflict(repo, target), refusal)

                _ = git("reset", "--mixed", base)
                files[0].chmod(0o755)
                self.assertEqual(gate.promotion_edit_conflict(repo, target), refusal)
                files[0].chmod(0o644)
                _ = files[0].write_text("different\nlocal: kept by the worktree\n")
                with self.assertRaisesRegex(OSError, "settings.txt.*not uptodate"):
                    main_publish.install_live_checkout(repo, target, fast_forward=True, expected_head=base)
                self.assertEqual(git("rev-parse", "HEAD"), base)
                self.assertEqual(git("diff", "--cached", "--name-only"), "")
                self.assertEqual(files[0].read_text(), "different\nlocal: kept by the worktree\n")

                _ = files[0].write_text("target\nlocal: kept by the worktree\n")
                _ = git("update-index", "--assume-unchanged", "--", files[1].name)
                _ = git("update-index", "--skip-worktree", "--", link.name)
                versions = [file.stat().st_ctime_ns for file in files]
                main_publish.install_live_checkout(repo, target, fast_forward=True, expected_head=base)
                self.assertEqual(git("rev-parse", "HEAD"), target)
                self.assertEqual(git("status", "--porcelain"), "")
                self.assertEqual([file.read_text() for file in files],
                                 ["target\nlocal: kept by the worktree\n"] * len(files))
                self.assertEqual([file.stat().st_ctime_ns for file in files], versions)


class CheckpointTestFolderTests(unittest.TestCase):
    def _cargo_example_environment(self, checkout: Path, package: Path) -> dict[str, str]:
        metadata = json.dumps({"packages": [{"manifest_path": str(package / "Cargo.toml"),
                                            "targets": [{"name": "demo", "kind": ["example"],
                                                         "src_path": str(package / "examples/demo.rs")}]}]})
        cargo = checkout / "cargo"
        _ = cargo.write_text("#!/bin/sh\n"
                             + '[ "$*" = "metadata --no-deps --format-version 1" ] || exit 1\n'
                             + f"printf '%s\\n' {shlex.quote(metadata)}\n")
        cargo.chmod(0o755)
        return {"PATH": str(checkout) + os.pathsep + os.environ["PATH"]}

    def test_package_step_uses_the_manifest_name_and_package_folder(self) -> None:
        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            checkout = Path(temporary)
            package = checkout / "scripts/aws_target/proof_crate"
            package.mkdir(parents=True)
            _ = (package / "Cargo.toml").write_text('[package]\nname = "aws-routing-proof"\nversion = "0.1.0"\n')
            production = production_doc.ProductionDocument(checkout / "production.md", "fixture", "merge", checkout,
                                                  checkout / "production.log", ZoneInfo("UTC"))
            steps = checkpoint_gate.test_steps(production, ("scripts/aws_target/proof_crate/src/lib.rs",), ())
            self.assertEqual(len(steps), 1)
            self.assertEqual(steps[0].label, "package aws-routing-proof")
            self.assertEqual(steps[0].command[-2:], ["test", "aws-routing-proof"])
            self.assertEqual(steps[0].folder, package)

    def test_example_step_uses_the_manifest_name_and_package_folder(self) -> None:
        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            checkout = Path(temporary)
            package = checkout / "crates/proof_crate"
            (package / "src").mkdir(parents=True)
            (package / "src/lib.rs").touch()
            (package / "examples").mkdir()
            _ = (package / "examples/demo.rs").write_text("fn main() {}\n")
            _ = (package / "Cargo.toml").write_text('[package]\nname = "aws-routing-proof"\nversion = "0.1.0"\n'
                                                    + '[[example]]\nname = "demo"\npath = "examples/demo.rs"\n')
            production = production_doc.ProductionDocument(checkout / "production.md", "fixture", "merge", checkout,
                                                  checkout / "production.log", ZoneInfo("UTC"))
            with mock.patch.dict(os.environ, self._cargo_example_environment(checkout, package)):
                steps = checkpoint_gate.test_steps(production, ("crates/proof_crate/examples/demo.rs",), ())
            self.assertEqual(len(steps), 2)
            self.assertEqual(steps[1].label, "example aws-routing-proof/demo")
            self.assertEqual(steps[1].command[-4:], ["example", "aws-routing-proof", "--name", "demo"])
            self.assertEqual(steps[1].folder, package)

    def test_package_commands_use_the_workspace_and_retries_use_the_package_folder(self) -> None:
        for workspace in (False, True):
            for retry in (False, True):
                with self.subTest(workspace=workspace, retry=retry), tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
                    checkout = Path(temporary)
                    relative = ("crates/proof_crate/examples/demo.rs" if workspace
                                else "scripts/aws_target/proof_crate/src/lib.rs")
                    package = checkout / Path(relative).parents[1]
                    source = checkout / relative
                    source.parent.mkdir(parents=True)
                    _ = source.write_text("fn main() {}\n" if workspace else "pub fn proof() {}\n")
                    _ = (package / "Cargo.toml").write_text('[package]\nname = "proof_crate"\nversion = "0.1.0"\n')
                    if workspace:
                        _ = (checkout / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/proof_crate"]\n')
                        (package / "src").mkdir()
                        (package / "src/lib.rs").touch()
                    verify = checkout / "verify.sh"
                    _ = verify.write_text(
                        f"#!{sys.executable}\nfrom pathlib import Path\nimport sys\n"
                        + "print(f'{sys.argv[1]}={Path.cwd()}')\n"
                        + ("marker = Path(__file__).with_name('retried')\n"
                           + "if sys.argv[1] == 'test' and not marker.exists():\n"
                           + "    marker.touch()\n    sys.exit(1)\n" if retry else ""))
                    verify.chmod(0o755)
                    production = production_doc.ProductionDocument(checkout / "production.md", "fixture", "merge", checkout,
                                                          checkout / "production.log", ZoneInfo("UTC"))
                    log = checkout / "test.log"
                    merge_tests = ((sys.executable, "-c", "from pathlib import Path; print(f'merge={Path.cwd()}')"),)
                    environment = {"MERGE_CHECKPOINT_VERIFY": str(verify)}
                    if workspace:
                        environment.update(self._cargo_example_environment(checkout, package))
                    with mock.patch.dict(os.environ, environment):
                        _ = checkpoint_gate.run_checkpoint_test_steps(
                            production, (relative,), merge_tests, frozenset({"proof_crate"}), frozenset(), log,
                            merge_head="fixture-merge")
                    output = log.read_text()
                    initial_folder = checkout.resolve() if workspace else package.resolve()
                    expected = [f"test={initial_folder}"]
                    if retry:
                        expected.append(f"test={package.resolve()}")
                    self.assertEqual([line for line in output.splitlines() if line.startswith("test=")], expected)
                    self.assertIn("package_proof_crate_EXIT=" + ("1" if retry else "0"), output)
                    if retry:
                        self.assertIn("package_proof_crate_RERUN_EXIT=0", output)
                    if workspace:
                        self.assertIn(f"example={package.resolve()}\n", output)
                    self.assertIn(f"merge={checkout}\n", output)


@final
class MergeCheckpointTests(MergeCheckpointFixture):
    @override
    def bind_fixture(self, root: Path) -> None:
        super().bind_fixture(root)
        for key in tuple(self.env):
            if key.startswith("GIT_"):
                del self.env[key]
        self.env.update({key: value for key, value in fixture_git_environment(root.parent).items()
                         if key.startswith("GIT_")})
        self.env["GIT_CONFIG_SYSTEM"] = os.devnull

    def test_bump_places_a_gate_while_the_parent_keeps_the_copy_lease(self) -> None:
        self.prepare_bump_gate(blocked=False)
        self.env["BUILDLOG_DIR"] = str(self.root / "buildlog")
        queue = self.root / "queue"
        queue.mkdir()
        # Only a Claude gate gets the configured gate targets; no caller word names them (L2602 part a).
        registry = "targets=natedev\nlanes.natedev.origin=99\nlanes.natedev.claude=99\nlanes.natedev.claude_commands=99\n"
        for folder in (self.root, queue):
            _ = write_config_fixture(folder / "build_targets.conf", registry)
            folders = folder / "build_folders.conf"
            existing = folders.read_text() if folders.exists() else ""
            _ = write_config_fixture(folders, existing + "repo_word.origin=claude\n")
        _ = caller_admission(self, queue, self.env)
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py --tests-only`")
        launched = self.state / "gate-started"
        checkpoint = self.checkpoint("scripts/production/gate.py", "\n".join((
            "import os, subprocess",
            "from pathlib import Path",
            "os.fstat(int(os.environ['NUMBERED_COPY_LOCK_FD']))",
            "assert Path(os.environ['BUILDLOG_PLACEMENT_FILE']).is_file()",
            f"Path({str(launched)!r}).write_bytes(subprocess.check_output(['git', 'rev-parse', 'HEAD']))",
        )))
        result = self.run_checkpoint(checkpoint, "--bump")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        record = self.wait_bump_result(tip)
        self.assertEqual(record["result"], "green", record)
        self.assertEqual(launched.read_text().strip(), tip)

    def test_legacy_git_push_to_main_submits_one_sweep(self) -> None:
        _ = self.git("commit", "--allow-empty", "-m", "Publish the tested checkpoint",
                     "-m", "Change-Review: none — fixture publication", cwd=self.promote)
        tip = self.git("rev-parse", "HEAD", cwd=self.promote)
        production = production_doc.ProductionDocument(
            self.doc, "example", "main", self.promote, self.doc, ZoneInfo("UTC"))
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(output_sweep_request, "submit_unused_folder_sweep") as submit):
            self.assertEqual(merge_checkpoint.push_git(production, tip), tip)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        submit.assert_called_once_with(self.promote)

    def test_a_queued_row_must_name_its_list_item_before_the_claim(self) -> None:
        fixture_list_items(self.env, 2467)
        self.write(self.unit, "src/plain.txt", "plain work\n")
        _ = self.git("add", "src/plain.txt", cwd=self.unit)
        _ = self.git("commit", "-m", "plain work", cwd=self.unit, fixture_trailer=False)
        plain = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        line = shlex.join(("alpha", "2", plain, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers plain work."))
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(merge_checkpoint.fetch_queued_commit("example", line), "")
            with self.assertRaisesRegex(production_doc.Refusal, f"{plain[:10]} names no List item"):
                _ = merge_checkpoint.validate_queued_checkpoint("alpha", "example", "production", line)
            _ = merge_checkpoint.validate_queued_checkpoint("alpha", "example", "production", f"{line} --list-item L2467")
            with self.assertRaisesRegex(production_doc.Refusal, "is not in .*The queue fetches origin/alpha-branch"):
                _ = merge_checkpoint.validate_queued_checkpoint("alpha", "example", "production",
                                                            line.replace(plain, "f" * 40))

    def test_the_queue_item_takes_part_in_the_item_resolution(self) -> None:
        fixture_list_items(self.env, 2467)
        self.write(self.unit, "src/plain.txt", "plain work\n")
        _ = self.git("add", "src/plain.txt", cwd=self.unit)
        _ = self.git("commit", "-m", "plain work", cwd=self.unit, fixture_trailer=False)
        plain = self.git("rev-parse", "HEAD", cwd=self.unit)
        self.write(self.unit, "src/named.txt", "named work\n")
        _ = self.git("add", "src/named.txt", cwd=self.unit)
        _ = self.git("commit", "-m", "named work", "-m", "Change-Review-Item: L9", cwd=self.unit, fixture_trailer=False)
        named = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)

        def line(commit: str, *options: str) -> str:
            return shlex.join(("alpha", "2", commit, "--started", STARTED, "--review-trial", TRIAL,
                               "--delivers", "Delivers work.", *options))

        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(merge_checkpoint.fetch_queued_commit("example", line(named)), "")
            self.assertEqual(merge_checkpoint.validate_queued_checkpoint(
                "alpha", "example", "production", line(plain), list_item="L2467"), ("L2467",))
            with self.assertRaisesRegex(production_doc.Refusal, "names L9, but --list-item is L6"):
                _ = merge_checkpoint.validate_queued_checkpoint("alpha", "example", "production", line(named),
                                                                list_item="L6")
            with self.assertRaisesRegex(production_doc.Refusal, "The queue item L6 differs from --list-item L2467"):
                _ = merge_checkpoint.validate_queued_checkpoint(
                    "alpha", "example", "production", line(plain, "--list-item", "L2467"), list_item="L6")

    def test_the_gate_jobs_use_the_saved_queue_item(self) -> None:
        # astra round 2 P2-6 (List 2467): a row with only the queue --item keeps that item for its gate jobs.
        request = cast(merge_checkpoint.MergeRequest,
                       mock.Mock(list_item=None, items=("L6",), commit="a" * 40, phase="2"))
        with mock.patch.object(copies, "resolve_item",
                               return_value=admission_records.ItemRecord("L6", "SUBMITTED")) as resolve:
            self.assertEqual(merge_checkpoint._checkpoint_item(request).item, "L6")  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(resolve.call_args.args[0], "L6")

    def test_unnumbered_checkpoint_merge_keeps_the_item_for_ci(self) -> None:
        fixture_list_items(self.env, 2467)
        checkpoint = self.checkpoint(
            subject="Checkpoint work\n\nChange-Review: none — fixture\nChange-Review-Item: L2467")
        result = self.run_checkpoint(checkpoint, phase="2")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        merge = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", f"{merge}^2", cwd=self.origin), checkpoint)
        with mock.patch.dict(os.environ, {
            "GITHUB_SHA": merge, "GITHUB_ACTIONS": "true", "HISTORY_DIR": str(self.root / "runner-history"),
            admission_client.ITEM_ENV: "", admission_client.ITEM_SOURCE_ENV: "",
        }):
            item = ci_cargo_front.ci_job_item(["cargo", "test"], str(self.origin))
        self.assertEqual(item, admission_records.ItemRecord("L2467", "SUBMITTED"))
        self.assertIn("Change-Review-Item: L2467", self.git("show", "-s", "--format=%B", merge, cwd=self.origin))

    def test_unnumbered_checkpoint_saves_the_explicit_list_item(self) -> None:
        fixture_list_items(self.env, 2467)
        checkpoint = self.checkpoint(subject="Checkpoint work\n\nChange-Review: none — fixture")

        result = self.run_checkpoint(checkpoint, "--list-item", "L2467", delivers="Delivers the checkpoint work.")

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        merge = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            record, = delivery_store.records_for_merge(merge)
        self.assertEqual((record.source, record.item), (checkpoint, "L2467"))

    def test_the_merge_keeps_every_resolved_item_with_a_request_item(self) -> None:
        fixture_list_items(self.env, 5, 6)
        checkpoint = self.checkpoint(subject="Work for List 5 and List 6\n\nChange-Review: none — fixture")

        result = self.run_checkpoint(checkpoint, "--list-item", "L5", delivers="Delivers the checkpoint work.")

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        merge = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        message = self.git("show", "-s", "--format=%B", merge, cwd=self.origin)
        self.assertIn("Change-Review-Item: L5\nChange-Review-Item: L6", message)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            records = delivery_store.records_for_merge(merge)
        self.assertEqual(sorted(record.item for record in records), ["L5", "L6"])

    def test_the_merge_uses_the_items_that_its_group_saved(self) -> None:
        fixture_list_items(self.env, 2467)
        self.write(self.unit, "src/plain.txt", "plain work\n")
        _ = self.git("add", "src/plain.txt", cwd=self.unit)
        _ = self.git("commit", "-m", "plain work", cwd=self.unit, fixture_trailer=False)
        plain = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        line = shlex.join(("alpha", "2", plain, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers plain work."))
        with mock.patch.dict(os.environ, self.env, clear=True):
            _ = self.git("fetch", "-q", "origin", "alpha-branch")
            request = merge_checkpoint._batch_request(  # pyright: ignore[reportPrivateUsage]
                line, "test", "example", "")._replace(items=("L2467",))
            with mock.patch.object(merge_checkpoint, "request_items", side_effect=AssertionError("resolved again")):
                self.assertIn("Change-Review-Item: L2467",
                              merge_checkpoint.item_trailers(merge_checkpoint.merge_message(request), request.items))
                head = merge_checkpoint.merge(request, save_delivery=False)
        self.assertIn("Change-Review-Item: L2467", self.git("show", "-s", "--format=%B", head))

    def test_the_merge_uses_the_phase_instance_that_recorded_the_checkpoint(self) -> None:
        fixture_list_items(self.env, 2467)
        checkpoint = self.checkpoint(subject="Checkpoint work\n\nChange-Review: none — fixture\nChange-Review-Item: L2467")
        line = shlex.join(("alpha", "2", checkpoint, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers checkpoint work."))
        with mock.patch.dict(os.environ, {**self.env, "HOME": str(self.root)}, clear=True):
            _ = self.git("fetch", "-q", "origin", "alpha-branch")
            request = merge_checkpoint._batch_request(  # pyright: ignore[reportPrivateUsage]
                line, "test", "example", "")._replace(items=("L2467",))
            record = request.staff_record
            assert record is not None
            owner = record.by_id(request.unit.staff_id)
            assert owner is not None
            earlier, current = self.root / "checkpoint-run", self.root / "current-run"
            owner = replace(owner, run=staff.OpenRun(current))
            request = request._replace(staff_record=staff.StaffSnapshot(rows=(owner,)))
            earlier_key = work_name.legacy_work_name("previous-session", "2")
            for run, key in ((earlier, earlier_key), (current, work_name.legacy_work_name("current-session", "2"))):
                directory = phase_reservation.phase_directory(run, "2")
                directory.mkdir(parents=True)
                _ = (directory / work_name.WORK_NAME_FILE).write_text(key)
            directory = phase_reservation.phase_directory(earlier, "2")
            recorder = earlier / recorder_state.STATE_FILENAME
            _ = recorder.write_text(json.dumps({"phase": {"id": "2", "instance_id": "old-instance", "status": "completed"}}))
            phase_reservation.reset_for_start(directory, "2")
            _ = recorder.write_text(json.dumps({"open_phases": [{"id": "2", "instance_id": "new-instance"}]}))
            _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name("reopened-session", "2"))
            runs = Path(self.env["UNIT_HISTORY_DIR"]) / "runs"
            runs.mkdir(parents=True, exist_ok=True)
            history = runs / "checkpoint.jsonl"
            _ = history.write_text(json.dumps({
                "schema_version": 1, "event_type": "checkpoint", "phase_id": "2", "session_dir": str(earlier),
                "checkpoint_commit": checkpoint, "owner_staff_id": owner.id, "phase_instance_id": "old-instance",
            }) + "\n")
            clean_history = history.read_text()
            with mock.patch.object(merge_checkpoint, "run_merge_command", wraps=merge_checkpoint.run_merge_command) as merge:
                _ = history.write_text(clean_history + '{"event_type": "checkpoint",\n')
                with self.assertRaisesRegex(checkpoint_gate.Stop, r"checkpoint\.jsonl: .*unreadable checkpoint records"):
                    _ = merge_checkpoint.merge(request, save_delivery=False)
                merge.assert_not_called()
                second_event = clean_history.replace('"old-instance"', '"new-instance"')
                _ = history.write_text(clean_history + second_event)
                with self.assertRaisesRegex(checkpoint_gate.Stop, "more than one phase instance recorded checkpoint"):
                    _ = merge_checkpoint.merge(request, save_delivery=False)
                merge.assert_not_called()
                _ = history.write_text(clean_history)
                archive = directory / phase_reservation.INSTANCE_NAMES_DIR
                parked = archive.with_name("parked-names")
                _ = archive.rename(parked)
                with self.assertRaisesRegex(checkpoint_gate.Stop, "no saved Berth name for phase instance old-instance"):
                    _ = merge_checkpoint.merge(request, save_delivery=False)
                merge.assert_not_called()
                _ = parked.rename(archive)
                _ = merge_checkpoint.merge(request, save_delivery=False)
            merge.assert_called_once()
            self.assertEqual(cast(object, merge.call_args.kwargs["berth_session"]), earlier_key)

    def test_bound_release_uses_the_same_earlier_run_as_the_merge(self) -> None:
        fixture_list_items(self.env, 2467)
        checkpoint = self.checkpoint(subject="Checkpoint work\n\nChange-Review: none — fixture\nChange-Review-Item: L2467")
        line = shlex.join(("alpha", "2", checkpoint, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers checkpoint work."))
        with mock.patch.dict(os.environ, self.env, clear=True):
            _ = self.git("fetch", "-q", "origin", "alpha-branch")
            request = merge_checkpoint._batch_request(  # pyright: ignore[reportPrivateUsage]
                line, "test", "example", "")._replace(items=("L2467",))
            assert request.staff_record is not None
            owner = request.staff_record.by_id(request.unit.staff_id)
            assert owner is not None
            earlier, current = self.root / "earlier", self.root / "current"
            owner = replace(owner, kind="test_unit", name="i1716-test-release", run=staff.OpenRun(current),
                            ownership=staff.RecordedOwnership(2, "claude", "natedev"))
            request = request._replace(unit=request.unit._replace(name=owner.name),
                                       staff_record=staff.StaffSnapshot((owner,)))
            keys = [work_name.legacy_work_name(name, "2") for name in ("earlier-session", "current-session")]
            directories: list[Path] = []
            for run, key, reservation, commit in zip((earlier, current), keys, ("r1", "r2"),
                                                     (checkpoint, self.git("rev-parse", "HEAD")), strict=True):
                directory = phase_reservation.phase_directory(run, "2")
                directories.append(directory)
                directory.mkdir(parents=True)
                _ = (directory / work_name.WORK_NAME_FILE).write_text(key)
                _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps({
                    "kind": phase_reservation.PENDING, phase_reservation.PENDING_FIELD: {
                        "phase": "2", "checkpoint_commit": commit, "reservation_id": reservation,
                        "coordination_run_id": "c1", "phase_start_head": commit}}))
                _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({
                    "open_phases": [{"id": "2", "instance_id": run.name}]}))
                bindings = run / phase_reservation.PHASE_BINDINGS
                bindings.mkdir()
                _ = (bindings / f"{owner.current_session}.2.json").write_text(json.dumps({
                    "member": owner.id, "native_session": owner.current_session, "generation": 2,
                    "work": {"run": str(run), "home": str(self.unit), "base_key": key,
                             "phases": {run.name: {"directory": "2", "key": key}}},
                }))
            runs = Path(self.env["UNIT_HISTORY_DIR"]) / "runs"
            runs.mkdir(parents=True, exist_ok=True)
            _ = (runs / "checkpoint.jsonl").write_text(json.dumps({
                "schema_version": 1, "event_type": "checkpoint", "phase_id": "2", "session_dir": str(earlier),
                "checkpoint_commit": checkpoint, "owner_staff_id": owner.id, "phase_instance_id": earlier.name,
            }) + "\n")
            with (mock.patch.object(merge_checkpoint, "run_merge_command", wraps=merge_checkpoint.run_merge_command) as merge,
                  mock.patch.object(phase_reservation, "_lifecycle", side_effect=[
                      {"status": "active"}, {"status": "released_after_checkpoint", "protected_tip": checkpoint}]),
                  mock.patch.object(phase_reservation, "session_reservation", return_value=("r1", "c1")),
                  mock.patch.object(phase_reservation, "_berth") as berth,
                  mock.patch.object(merge_checkpoint, "record"),
                  mock.patch.object(merge_checkpoint, "record_land"),
                  mock.patch.object(merge_checkpoint, "end_phase_scratch")):
                _ = merge_checkpoint.merge(request, save_delivery=False)
                self.assertEqual(cast(object, merge.call_args.kwargs["berth_session"]), keys[0])
                merge_checkpoint.finish_checkpoint(request, checkpoint, "green")
            berth.assert_called_once_with(self.unit, "release", "r1", session_key=keys[0])
            self.assertTrue((directories[0] / phase_reservation.RELEASED_FILE).is_file())
            self.assertTrue((directories[1] / phase_reservation.STATE_FILE).is_file())
    def test_an_item_named_phase_gets_a_trailer_for_each_checked_item(self) -> None:
        line = shlex.join(("alpha", "2", "0" * 40, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers plain work."))
        with mock.patch.dict(os.environ, self.env, clear=True):
            request = merge_checkpoint._batch_request(  # pyright: ignore[reportPrivateUsage]
                line, "test", "example", "")._replace(phase="l2467", items=("L2467", "L5"))
            message = merge_checkpoint.item_trailers("Merge l2467", request.items)
        self.assertIn("Change-Review-Item: L2467\nChange-Review-Item: L5", message)

    def _saved_item_merge(self) -> tuple[merge_checkpoint.MergeRequest, str]:
        """Merge a commit that names L5 for a row whose group saved L6."""
        fixture_list_items(self.env, 5, 6)
        self.write(self.unit, "src/ancestor.txt", "ancestor work\n")
        _ = self.git("add", "src/ancestor.txt", cwd=self.unit)
        _ = self.git("commit", "-m", "ancestor work\n\nChange-Review-Item: L5", cwd=self.unit, fixture_trailer=False)
        commit = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        line = shlex.join(("alpha", "2", commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers the work."))
        _ = self.git("fetch", "-q", "origin", "alpha-branch")
        request = merge_checkpoint._batch_request(  # pyright: ignore[reportPrivateUsage]
            line, "test", "example", "")._replace(items=("L6",))
        return request, merge_checkpoint.merge(request, save_delivery=False)

    def test_the_publication_records_the_items_that_its_group_saved(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, head = self._saved_item_merge()
            merge_checkpoint.record_resumed_merge(request, head)
            records = delivery_store.records_for_merge(head)
        self.assertEqual(sorted(record.item for record in records), ["L6"])

    def test_the_publication_stops_when_a_saved_item_has_no_record(self) -> None:
        from scripts.production import merge_records

        with mock.patch.dict(os.environ, self.env, clear=True):
            request, head = self._saved_item_merge()
            with (mock.patch.object(merge_records, "record_delivery", return_value=()),
                  self.assertRaisesRegex(checkpoint_gate.Stop, "L6")):
                merge_checkpoint.record_resumed_merge(request, head)

    def test_a_queued_row_fetch_failure_refuses_only_that_row(self) -> None:
        fixture_list_items(self.env, 2467)
        line = shlex.join(("alpha", "2", "f" * 40, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers plain work.", "--list-item", "L2467"))
        _ = self.git("remote", "set-url", "origin", str(self.root / "missing-origin"))
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertIn("git fetch origin alpha-branch", merge_checkpoint.fetch_queued_commit("example", line))
            with self.assertRaisesRegex(production_doc.Refusal, "is not in .*The queue fetches origin/alpha-branch"):
                _ = merge_checkpoint.validate_queued_checkpoint("alpha", "example", "production", line)

    def test_a_queued_row_fetch_has_a_deadline(self) -> None:
        line = shlex.join(("alpha", "2", "f" * 40, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers plain work.", "--list-item", "L2467"))
        stalled = change_review.ChangeReviewError("git fetch origin alpha-branch: no answer after 1 s")
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(change_review, "git_step", side_effect=stalled) as step):
            self.assertEqual(merge_checkpoint.fetch_queued_commit("example", line), str(stalled))
        self.assertEqual(step.call_args.args[2:4], ("fetch", "--no-prune"))

    def test_checkpoint_refuses_a_list_item_that_conflicts_with_its_metadata(self) -> None:
        fixture_list_items(self.env, 2467, 2468, 2469)
        checkpoint = self.checkpoint(
            subject="Checkpoint work\n\nChange-Review: none — fixture\nChange-Review-Item: L2467")
        before = self.git("rev-parse", "refs/heads/production", cwd=self.origin)

        # The commit names L2467. A phase that names another item refuses first (astra P1-4), then --list-item.
        for phase, conflict in (("l2469", "its phase l2469 names L2469"), ("2", "--list-item is L2468")):
            with self.subTest(phase=phase):
                result = self.run_checkpoint(checkpoint, "--list-item", "L2468", phase=phase)

                self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
                self.assertIn(f"{checkpoint[:10]} names L2467, but {conflict}; send it again with one item",
                              result.process.stdout)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), before)
                self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), before)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            self.assertEqual(delivery_store.records(), [])

    def test_resumed_checkpoint_saves_the_explicit_list_item(self) -> None:
        fixture_list_items(self.env, 2467)
        checkpoint = self.checkpoint(subject="Checkpoint work\n\nChange-Review: none — fixture")
        _ = self.git("merge", "--no-ff", "-m", f"Merge alpha phase 2 ({checkpoint[:7]}) into production", checkpoint)
        merge = self.git("rev-parse", "HEAD")

        result = self.run_checkpoint(checkpoint, "--list-item", "L2467", delivers="Delivers the checkpoint work.")

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), merge)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            record, = delivery_store.records_for_merge(merge)
        self.assertEqual((record.source, record.item), (checkpoint, "L2467"))

    def test_resumed_checkpoint_uses_its_saved_list_item_trailer(self) -> None:
        fixture_list_items(self.env, 2467, 2468)
        checkpoint = self.checkpoint(subject="Checkpoint work\n\nChange-Review: none — fixture")
        before = self.git("rev-parse", "HEAD")
        _ = self.git("merge", "--no-ff", "-m", f"Merge alpha phase 2 ({checkpoint[:7]}) into production",
                     "-m", "Change-Review-Item: L2467", checkpoint)
        merge = self.git("rev-parse", "HEAD")

        refused = self.run_checkpoint(checkpoint, "--list-item", "L2468", delivers="Delivers the checkpoint work.")

        self.assertEqual(refused.process.returncode, 1, refused.process.stdout + refused.process.stderr)
        self.assertIn(f"{checkpoint[:10]} names L2467, but --list-item is L2468; send it again with one item",
                      refused.process.stdout)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), before)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            self.assertEqual(delivery_store.records_for_merge(merge), [])

        resumed = self.run_checkpoint(checkpoint, delivers="Delivers the checkpoint work.")

        self.assertEqual(resumed.process.returncode, 0, resumed.process.stdout + resumed.process.stderr)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), merge)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            record, = delivery_store.records_for_merge(merge)
        self.assertEqual((record.source, record.item), (checkpoint, "L2467"))

    def test_child_handoff_saves_the_explicit_list_item(self) -> None:
        _ = self.child_production()
        fixture_list_items(self.env, 2467)
        checkpoint = self.checkpoint(subject="Style work\n\nChange-Review: none — fixture")

        result = self.run_handoff(checkpoint, "--list-item", "L2467")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        merge = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            record, = delivery_store.records_for_merge(merge)
            delivery_store.record_path(checkpoint, "L2467").unlink()
        self.assertEqual((record.source, record.item), (checkpoint, "L2467"))

        resumed = self.run_handoff(checkpoint)

        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), merge)
        with mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            recovered, = delivery_store.records_for_merge(merge)
        self.assertEqual((recovered.source, recovered.item), (checkpoint, "L2467"))

    def test_checkpoint_protects_enrolled_live_files_before_publication(self) -> None:
        for path, content, allowed, merge_on_main in (
            ("live/ledger", "live bytes\n", False, False),
            ("live/ledger", "incoming bytes\n", False, False),
            ("live", "incoming ancestor\n", False, False),
            ("src/alpha.txt", "ordinary checkpoint\n", True, False),
            ("live/ledger", "incoming bytes\n", False, True),
        ):
            with self.subTest(path=path, content=content, merge_on_main=merge_on_main):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                _ = self.git("switch", "--detach", "main", cwd=self.promote)
                _ = self.git("switch", "main")
                integration = self.root / "integration"
                _ = self.git("worktree", "add", str(integration), "production")
                # The ignore rule applies to the unit worktree too.
                checkpoint = self.checkpoint(path, content)
                live_doc = self.checkout / "docs/plans/example-production-live.md"
                self.write(self.checkout, str(live_doc.relative_to(self.checkout)), self.doc.read_text()
                    + f"- **Merge checkout:** `{integration}`\n")
                self.write(self.checkout, "live/ledger", "live bytes\n")
                with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
                    _ = exclude.write("\n/live/ledger\n")
                with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
                    if merge_on_main:
                        _ = recorded_showrunner("other", live_doc, log=Path("live/ledger"))
                    else:
                        owner = showrunners.owner_for("example")
                        _ = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), live_doc))
                        _ = staff.rename(owner.id, owner.name, showrunner_log=staff.ShowrunnerLog(Path("live/ledger")))
                main = self.git("rev-parse", "main")
                original_index = self.git("write-tree")
                original_tip = self.git("rev-parse", "production", cwd=self.origin)
                result = self.run_checkpoint(checkpoint)
                self.assertEqual(result.process.returncode == 0, allowed, result.process.stdout + result.process.stderr)
                self.assertEqual(self.git("rev-parse", "HEAD"), main)
                self.assertEqual(self.git("write-tree"), original_index)
                log = (self.checkout / "live/ledger").read_text()
                if allowed:
                    self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=integration), checkpoint)
                    self.assertIn(checkpoint, log)
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin),
                                     self.git("rev-parse", "HEAD", cwd=integration))
                else:
                    self.assertIn("merge: held — incoming tree conflicts with live production files",
                                  result.process.stdout)
                    self.assertIn(str(self.checkout / "live/ledger"), result.process.stdout)
                    self.assertEqual(log, "live bytes\n")
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), original_tip)
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=integration), original_tip)
                    if merge_on_main:
                        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), main)

    def test_checkpoint_recovers_a_gate_interrupted_after_worktree_creation(self) -> None:
        for boundary in ("before allocation", "after allocation", "after registration"):
            with self.subTest(boundary=boundary):
                if boundary != "before allocation":
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(self.fixture_snapshot, self.root)
                    self.bind_fixture(self.root)
                start = self.showrunner_state()
                checkpoint = self.checkpoint()
                create_build_folder = build_folders.create_build_folder

                def interrupt(request: build_folders.BuildFolderRequest | build_folders.BuildFolderSpec,
                              *, on_create: build_folders.FolderCreationNotice = "untracked") -> Path:
                    if not isinstance(request, build_folders.LinkedEditableRepository) or request.path != self.gate_checkout:
                        return create_build_folder(request, on_create=on_create)
                    intent = self.gate_checkout.with_name(self.gate_checkout.name + ".checkpoint-gate-intent")
                    self.assertIn(str(self.checkout), intent.read_text())
                    if boundary == "after allocation":
                        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

                        def stop_before_git_add(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                            if command[3:5] == ["worktree", "add"] and str(self.gate_checkout) in command:
                                self.assertEqual(list(self.gate_checkout.iterdir()), [])
                                raise KeyboardInterrupt
                            return run(command, **kwargs)

                        with mock.patch.object(subprocess, "run", side_effect=stop_before_git_add):
                            self.fail(f"The gate service returned {create_build_folder(request, on_create=on_create)}")
                    if boundary == "after registration":
                        self.assertEqual(create_build_folder(request, on_create=on_create), self.gate_checkout)
                    raise KeyboardInterrupt

                with (mock.patch.object(build_folders, "create_build_folder", side_effect=interrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = self.run_checkpoint(checkpoint)
                self.assertEqual(self.showrunner_state(), start)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start.head)
                self.assertEqual(self.events("checkpoint-test"), [])

                result = self.run_checkpoint(checkpoint).process

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.git("rev-parse", "HEAD^2"), checkpoint)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), self.git("rev-parse", "HEAD"))
                self.assertEqual(self.events("checkpoint-test"), [[]])

    def record_serving_merge_unit(self, production: production_doc.Production) -> staff.StaffRow:
        return staff.ensure("unit", name="example-merges", parent=staff.ReportsTo(production.owner.id),
                            unit_type="merge", runtime_id=fixture_runtime_id("example-merges"))

    def test_productions_share_the_serving_merge_unit_gate(self) -> None:
        with mock.patch.dict(os.environ):
            _ = os.environ.pop("MERGE_CHECKPOINT_GATE_ROOT", None)
            production = production_doc.read_production("example")
            merge_unit = self.record_serving_merge_unit(production)
            child_doc = self.promote / "child-production.md"
            _ = child_doc.write_text("# Child production\n")
            child = production_doc.read_production(recorded_showrunner("child", child_doc, "example"))
            self.assertNotEqual(child.checkout, production.checkout)

            gate = merge_checkpoint.open_gate_checkout(production)
            child_gate = merge_checkpoint.open_gate_checkout(child)

            expected = self.root / "workspaces" / build_folders.repo_word(self.checkout) / merge_unit.name / "gate"
            self.assertEqual(gate.checkout, expected)
            self.assertEqual(child_gate.checkout, expected)
            self.assertNotEqual(merge_checkpoint.single_green_path(gate), merge_checkpoint.single_green_path(child_gate))

    def test_a_new_gate_checkout_links_its_target_to_its_build_folder(self) -> None:
        with mock.patch.dict(os.environ):
            _ = os.environ.pop("MERGE_CHECKPOINT_GATE_ROOT", None)
            production = production_doc.read_production("example")
            merge_unit = self.record_serving_merge_unit(production)
            gate = merge_checkpoint.open_gate_checkout(production)
            expected = build_folders.output_path(build_folders.repo_word(self.checkout), merge_unit.name, "gate")
            self.assertEqual(gate.output, expected)
            self.assertTrue(gate.output.is_relative_to(self.root), gate.output)
            target = gate.checkout / "target"

            merge_checkpoint.start_gate_checkout(gate, gate.start_tip)
            self.assertEqual(target.readlink(), gate.output)
            self.assertTrue(gate.output.is_dir())
            _ = (target / "cache.txt").write_text("kept\n")

            # The clean at the next gate start removes the link; the start links it again, and the output stays.
            merge_checkpoint.start_gate_checkout(gate, gate.start_tip)
            self.assertEqual(target.readlink(), gate.output)
            self.assertEqual((gate.output / "cache.txt").read_text(), "kept\n")
            self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all", cwd=gate.checkout), "")

    def test_gate_root_uses_the_serving_merge_unit_name(self) -> None:
        with mock.patch.dict(os.environ, {"MERGE_CHECKPOINT_GATE_ROOT": self.env["MERGE_CHECKPOINT_GATE_ROOT"]}):
            production = production_doc.read_production("example")
            merge_unit = self.record_serving_merge_unit(production)

            gate = merge_checkpoint.open_gate_checkout(production)

        self.assertEqual(gate.checkout, self.root / "gates" / merge_unit.name)
        git_dir = Path(self.git("rev-parse", "--absolute-git-dir", cwd=gate.checkout))
        common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir")
        self.assertEqual((git_dir / "checkpoint-gate-owner").read_text(), f"{common}\n{merge_unit.name}\n")

    def test_open_gate_checkout_reuses_the_merge_unit_gate(self) -> None:
        with mock.patch.dict(os.environ, {"MERGE_CHECKPOINT_GATE_ROOT": self.env["MERGE_CHECKPOINT_GATE_ROOT"]}):
            production = production_doc.read_production("example")
            _ = self.record_serving_merge_unit(production)
            gate = merge_checkpoint.open_gate_checkout(production)
            self.write(gate.checkout, "gate-note.txt", "Retained gate\n")

            with mock.patch.object(build_folders, "create_build_folder") as create:
                reopened = merge_checkpoint.open_gate_checkout(production)

        create.assert_not_called()
        self.assertEqual(reopened.checkout, gate.checkout)
        self.assertEqual((reopened.checkout / "gate-note.txt").read_text(), "Retained gate\n")

    def test_checkpoint_refuses_an_unowned_registered_gate_and_keeps_its_edits(self) -> None:
        checkpoint = self.checkpoint()
        showrunner = self.showrunner_state()
        _ = self.git("worktree", "add", "--detach", str(self.gate_checkout), showrunner.head)
        tracked = "src/alpha.txt"
        self.write(self.gate_checkout, tracked, "Operator edit\n")
        self.write(self.gate_checkout, "operator-notes.txt", "Operator notes\n")

        result = self.run_checkpoint(checkpoint).process

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("expected the private gate checkout for example", result.stdout)
        self.assertEqual((self.gate_checkout / tracked).read_text(), "Operator edit\n")
        self.assertEqual((self.gate_checkout / "operator-notes.txt").read_text(), "Operator notes\n")
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), showrunner.head)
        self.assertEqual(self.events("checkpoint-test"), [])

    def test_checkpoint_resolves_a_reflog_revision_in_the_invocation_checkout(self) -> None:
        start = self.git("rev-parse", "HEAD")
        checkpoint = self.checkpoint()
        _ = self.git("reset", "--hard", checkpoint)
        _ = self.git("reset", "--hard", start)
        self.assertEqual(self.git("rev-parse", "HEAD@{1}"), checkpoint)

        result = self.run_checkpoint("HEAD@{1}").process

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), checkpoint)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), self.git("rev-parse", "HEAD"))

    def test_checkpoint_resolves_the_fetched_production_revision(self) -> None:
        checkpoint, published = self.advance_origin_past_tracking_ref()

        result = self.run_checkpoint("origin/production^2").process

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("send ")], [
            f"send alpha: phase 2 published to production as {published}, not on main; "
            + "wait for the on-main notice before the next step",
        ])
        self.assertEqual(self.git("rev-parse", "origin/production^2"), checkpoint)
        self.assertEqual(self.git("rev-parse", "HEAD"), published)

    def test_successful_push_ends_landed_worktrees_and_keeps_dirty_worktrees(self) -> None:
        for case in ("promote", "promotion fails", "removed during promotion"):
            with self.subTest(case=case):
                if case != "promote":
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(self.fixture_snapshot, self.root)
                    self.bind_fixture(self.root)
                promotion_fails = case == "promotion fails"
                checkout = Path(__file__).resolve().parents[2]
                records = self.root / "worktree-records"
                config = Path(self.env["CONF_DIR"]) / "staff.conf"
                _ = copy_config_file_fixture(checkout / "config/staff.conf", config)
                self.env["WORKTREES_STATE_DIR"] = str(records)
                _ = self.git("remote", "set-head", "origin", "production")
                _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {self.promote}\n")
                if promotion_fails:
                    _ = self.git("switch", "-c", "promotion-blocked", cwd=self.promote)
                checkpoint = self.checkpoint()
                workspace = self.root / "workspace"
                build = self.root / "build"
                _ = write_config_fixture(self.root / "build_folders.conf",
                                         f"roots.workspace={workspace}\nroots.build={build}\nroots.build.natedev={build}\n"
                                         + conf_fixture.main_checkout_setting("origin", self.checkout)
                                         + "locks.probe_wait_seconds=0.05\nlocks.probe_retry_seconds=0.005\n")
                trees = {f"{unit}-work": workspace / "origin" / unit / "work" for unit in ("landed", "dirty", "absent")}
                for unit in ("landed", "dirty", "absent"):
                    branch = f"{unit}-work"
                    tree = trees[branch]
                    with mock.patch.dict(os.environ, self.env):
                        made = worktrees.create_checkout(
                            tree, self.checkout, build_folders.NewWorktreeBranch(branch, "HEAD"),
                            worktrees.output_record("origin", unit, "work"), owner=unit, merge_branch="production")
                    self.assertEqual(made, tree)
                    _ = self.git("merge", "--ff-only", checkpoint, cwd=tree)
                    _ = self.git("push", "-u", "origin", branch, cwd=tree)
                absent = trees.pop("absent-work")
                if case == "removed during promotion":
                    hook = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push",
                                         cwd=self.promote))
                    command = shlex.join(["git", "-C", str(self.checkout), "worktree", "remove", str(absent)])
                    self.executable(hook, f"""#!/bin/sh
while read -r local_ref local_tip remote_ref remote_tip; do
    if [ "$remote_ref" = refs/heads/main ]; then
        {command} || exit 1
    fi
done
""")
                else:
                    _ = self.git("worktree", "remove", str(absent))
                self.assertNotIn(checkpoint, self.git("rev-list", "main", cwd=self.origin).splitlines())
                self.write(trees["dirty-work"], "src/alpha.txt", "uncommitted work\n")
                retained = self.git("rev-parse", "HEAD")
                _ = self.git("update-ref", "refs/remotes/origin/other-production", retained)
                with mock.patch.dict(os.environ, self.env):
                    self.assertIsInstance(worktrees.cleanup(trees["dirty-work"]), worktrees.Kept)
                self.assertEqual(self.git("rev-parse", "refs/remotes/origin/other-production"), retained)

                result = self.run_checkpoint(checkpoint).process

                self.assertEqual(result.returncode, int(promotion_fails), result.stdout + result.stderr)
                self.assertIn("push: ok", result.stdout)
                self.assertEqual(self.git("rev-parse", "refs/remotes/origin/other-production"), retained)
                self.assertIn("worktrees: kept", result.stdout)
                review = f"{trees['landed-work']}: the checkout landed and requires manual review"
                self.assertIn(review, result.stdout)
                promotion = "promote: failed" if promotion_fails else "promote: ok"
                self.assertLess(result.stdout.index("push: ok"), result.stdout.index(review))
                self.assertLess(result.stdout.index(review), result.stdout.index(promotion))
                if case == "removed during promotion":
                    absent_review = f"{absent}: the checkout landed and requires manual review"
                    self.assertIn(absent_review, result.stdout)
                    self.assertLess(result.stdout.index(absent_review), result.stdout.index(promotion))
                    self.assertFalse(absent.exists())
                self.assertIn(str(trees["dirty-work"]), result.stdout)
                ended = f"worktrees: ended — {absent}; branch absent-work"
                self.assertEqual(ended in result.stdout, not promotion_fails)
                if promotion_fails:
                    self.assertIn("is on promotion-blocked, expected main", result.stdout)
                else:
                    self.assertLess(result.stdout.index(promotion), result.stdout.index(ended))
                on_main = checkpoint in self.git("rev-list", "main", cwd=self.origin).splitlines()
                self.assertEqual(on_main, not promotion_fails)
                self.assertEqual(self.git("rev-parse", "HEAD"),
                                 self.git("rev-parse", "refs/heads/production", cwd=self.origin))
                tree_listing = self.git("worktree", "list", "--porcelain")
                self.assertIn(f"worktree {trees['landed-work']}\n", tree_listing + "\n")
                self.assertTrue(trees["landed-work"].is_dir())
                self.assertTrue((build / "origin/landed/work").is_dir())
                self.assertTrue((build / "origin/dirty/work").is_dir())
                for folder in (self.checkout, self.origin):
                    branches = self.git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=folder).splitlines()
                    self.assertIn("refs/heads/landed-work", branches)
                    self.assertIn("refs/heads/dirty-work", branches)
                    self.assertEqual("refs/heads/absent-work" in branches, promotion_fails)
                if promotion_fails:
                    trees["absent-work"] = absent
                remaining = [cast(dict[str, object], json.loads(path.read_text()))
                             for path in (records / "made").glob("*.json")]
                self.assertEqual({(row["path"], row["branch"]) for row in remaining},
                                 {(str(tree), branch) for branch, tree in trees.items()})
                self.assertEqual((trees["dirty-work"] / "src/alpha.txt").read_text(), "uncommitted work\n")

    def test_merge_uses_the_staff_name_with_a_different_document_name(self) -> None:
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            _ = staff.rename(showrunners.owner_for("example").id, "hana")
        result = self.run_checkpoint(self.checkpoint(), "--production", "hana")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "production", cwd=self.origin))

    def test_checkpoint_refuses_another_staff_parent_without_changes_on_retry(self) -> None:
        checkpoint = self.checkpoint()
        receiving_checkout = self.root / "receiving"
        _ = self.git("init", "-b", "main", str(receiving_checkout), cwd=self.root)
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            parent = recorded_showrunner("receiving", self.root / "receiving-production.md")
            unit = unit_membership("example", "alpha")
            moved = staff.move(unit.id, staff.ReportsTo(parent.id))
            _ = staff.set_worktree(moved.id, staff.PresentWorktree(local_machine(), receiving_checkout),
                                   expected=moved.worktree)
        before = self.git("show-ref"), self.git("status", "--porcelain")
        origin = self.git("show-ref", cwd=self.origin)
        document = self.doc.read_bytes()
        record = Path(self.env["STAFF_FILE"]).read_bytes()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                result = self.run_checkpoint(checkpoint).process
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("alpha: staff parent is receiving; use that production", result.stdout)
                self.assertEqual((self.git("show-ref"), self.git("status", "--porcelain")), before)
                self.assertEqual(self.git("show-ref", cwd=self.origin), origin)
                self.assertEqual(self.doc.read_bytes(), document)
                self.assertEqual(Path(self.env["STAFF_FILE"]).read_bytes(), record)
                self.assertEqual(self.events("checkpoint-test"), [])

    def test_as_built_merges_after_code_checkpoint_reaches_branch_through_second_parent(self) -> None:
        for merge_production, unmerged_code, side_docs, missing_main in (
                (False, False, False, False), (True, False, False, False), (True, True, False, False),
                (False, False, True, False), (False, False, False, True)):
            with self.subTest(merge_production=merge_production, unmerged_code=unmerged_code,
                              side_docs=side_docs, missing_main=missing_main):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                first = self.run_checkpoint(self.checkpoint())
                self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
                code_merge = self.git("rev-parse", "HEAD")
                _ = self.git("checkout", "-b", "integration", "HEAD^1")
                _ = self.git("commit", "--allow-empty", "-m", "Independent integration")
                _ = self.git("merge", "--no-ff", "-m", "Integrate production", "production")
                _ = self.git("branch", "-f", "production", "HEAD")
                _ = self.git("checkout", "production")
                self.assertNotIn(code_merge, self.git("rev-list", "--first-parent", "HEAD").splitlines())
                self.assertEqual(self.git("merge-base", "--is-ancestor", code_merge, "production"), "")
                closing = self.as_built_commit()
                held_commit = closing
                if unmerged_code:
                    closing = self.checkpoint(content="code after the as-built commit\n")
                if side_docs:
                    _ = self.git("checkout", "-b", "side-phase", f"{closing}^", cwd=self.unit)
                    side = self.checkpoint("docs/side.md", "unmerged side phase\n",
                                           subject="checkpoint(beta): side phase", push=False)
                    held_commit = side
                    _ = self.git("checkout", "alpha-branch", cwd=self.unit)
                    _ = self.git("merge", "--no-ff", "-m", "Merge side phase after as-built", side, cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                    closing = self.git("rev-parse", "HEAD", cwd=self.unit)
                if merge_production:
                    _ = self.git("fetch", "origin", "production", cwd=self.unit)
                    _ = self.git("merge", "--no-ff", "-m", "Merge production after as-built",
                                 "origin/production", cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                    closing = self.git("rev-parse", "HEAD", cwd=self.unit)
                if missing_main:
                    _ = self.push_main_change("docs/main.md", "independent main change\n")
                    _ = self.git("fetch", "origin", "main", cwd=self.unit)
                    _ = self.git("merge", "--no-ff", "-m", "Merge main after as-built", "origin/main", cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                    closing = self.git("rev-parse", "HEAD", cwd=self.unit)
                    _ = self.git("update-ref", "-d", "refs/remotes/origin/main")
                (self.state / "events.jsonl").unlink()
                result = self.run_checkpoint(closing, "--as-built", review=False)
                if unmerged_code or side_docs:
                    subject = self.git("show", "-s", "--format=%s", held_commit)
                    self.assert_stopped_before_merge(result, "held", f"unmerged commit {held_commit[:12]}: {subject}")
                    self.assertIn(f"wait for {held_commit[:12]} to merge, then resend the as-built",
                                  result.process.stdout)
                else:
                    self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
                    self.assertIn("test: ok — shrink and as-built have no package tests", result.process.stdout)
                    tree = self.git("ls-tree", "-r", "--name-only", "HEAD")
                    self.assertIn("docs/as-built/alpha.md", tree)
                    self.assertNotIn("docs/plans/alpha.md", tree)
                    self.assertRegex(self.git("log", "-1", "--format=%s"), r"^Merge alpha phase \S+ as-built \(")

    def duplicate_shrink_on_unit_branch(self) -> str:
        plan = "docs/plans/alpha.md"
        subject = "shrink(alpha): phase 43"
        initial = "Phase 43 is open.\n\n# Schedule\n\nReview the plan.\n\n# Phase 44\n"
        base = self.checkpoint(plan, initial, subject="Add the plan", push=False)
        _ = self.git("merge", "--ff-only", base)
        _ = self.git("merge", "--ff-only", base, cwd=self.promote)
        shortened = initial.replace("Phase 43 is open.", "Phase 43 is complete.")
        original = self.checkpoint(plan, shortened, subject=subject, push=False)
        _ = self.git("merge", "--no-ff", "-m", "Merge the first shrink", original, cwd=self.promote)
        _ = self.git("push", "origin", "main", "production")
        _ = self.push_main_change("src/alpha.txt", "main changes this file\n")
        _ = self.git("reset", "--hard", base, cwd=self.unit)
        duplicate = self.checkpoint(plan, shortened, subject=subject + " again", push=False)
        self.assertEqual(self.git("merge-base", original, duplicate), base)
        self.assertEqual(self.git("diff", original, duplicate), "")
        return duplicate

    def test_shrink_scope_accepts_an_empty_diff_already_on_main(self) -> None:
        shrink = self.duplicate_shrink_on_unit_branch()
        _ = self.git("fetch", "origin", "main")
        _ = self.git("merge", "--no-ff", "-m", "Bring main into production", "origin/main")
        _ = self.git("push", "origin", "production")
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        before = self.git("rev-parse", "HEAD^{tree}")
        main = self.git("rev-parse", "main", cwd=self.origin)
        _ = self.git("update-ref", "refs/heads/main", f"{shrink}^1", cwd=self.origin)
        held = self.run_checkpoint(shrink, "--shrink", phase="43", review=False)
        self.assertEqual(held.process.returncode, 1, held.process.stdout + held.process.stderr)
        self.assertIn("scope: held — shrink paths must be", held.process.stdout)
        _ = self.git("update-ref", "refs/heads/main", main, cwd=self.origin)

        result = self.run_checkpoint(shrink, "--shrink", phase="43", review=False)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("scope: ok — 0 changed paths", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "origin/production^{tree}"), before)
        self.assertEqual(self.git("rev-parse", "origin/production^2"), shrink)

    def test_shrink_ancestry_accepts_a_duplicate_shrink_on_another_branch(self) -> None:
        duplicate = self.duplicate_shrink_on_unit_branch()
        plan = "docs/plans/alpha.md"
        content = (self.unit / plan).read_text() + "\nPhase 44 is complete.\n"
        closing = self.checkpoint(plan, content, subject="shrink(alpha): phase 44")
        self.assertEqual(self.git("rev-parse", f"{closing}^"), duplicate)
        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("ancestry: ok", result.process.stdout)

    def test_shrink_ancestry_accepts_a_duplicate_with_a_production_only_parent(self) -> None:
        duplicate = self.duplicate_shrink_on_unit_branch()
        _ = self.git("reset", "--hard", f"{duplicate}^", cwd=self.unit)
        parent = self.checkpoint("src/beta.txt", "production work\n", subject="Update production", push=False)
        _ = self.git("merge", "--ff-only", parent)
        _ = self.git("push", "origin", "production")
        _ = self.git("cherry-pick", duplicate, cwd=self.unit)
        plan = "docs/plans/alpha.md"
        content = (self.unit / plan).read_text() + "\nPhase 44 is complete.\n"
        closing = self.checkpoint(plan, content, subject="shrink(alpha): phase 44")
        self.assertEqual(self.git("rev-list", "main..production", cwd=self.origin), parent)

        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("ancestry: ok", result.process.stdout)

    def test_shrink_ancestry_holds_on_content_after_a_duplicate_shrink(self) -> None:
        _ = self.duplicate_shrink_on_unit_branch()
        subject = "Add pending work"
        pending = self.checkpoint("src/beta.txt", "pending work\n", subject=subject, push=False)
        closing = self.checkpoint("docs/plans/alpha.md", "phase 44 complete\n", subject="shrink(alpha): phase 44")
        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)
        self.assert_stopped_before_merge(result, "held", f"ancestry: held — unmerged commit {pending[:12]}: {subject}")
        self.assertIn(f"wait for {pending[:12]} to merge, then resend the shrink", result.process.stdout)

    def test_shrink_ancestry_holds_on_conflict_after_a_duplicate_shrink(self) -> None:
        _ = self.duplicate_shrink_on_unit_branch()
        subject = "Change a line that main changed"
        pending = self.checkpoint("src/alpha.txt", "branch changes this file\n", subject=subject, push=False)
        closing = self.checkpoint("docs/plans/alpha.md", "phase 44 complete\n", subject="shrink(alpha): phase 44")
        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)
        self.assert_stopped_before_merge(result, "held", f"ancestry: held — unmerged commit {pending[:12]}: {subject}")
        self.assertIn(f"wait for {pending[:12]} to merge, then resend the shrink", result.process.stdout)

    def test_checkpoint_merges_into_its_staff_parent_and_ignores_unavailable_worktrees(self) -> None:
        checkpoint = self.checkpoint()
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            row = unit_membership("example", "retired")
            _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), self.root / "removed"), expected=row.worktree)
            _ = unit_membership("example", "standby")
        result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), checkpoint)

        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            snapshot = Path(temporary) / "snapshot"
            _ = shutil.copytree(self.root, snapshot)
            for outcome in ("green", "red", "conflict", "resume", "moving-green", "moving-red"):
                with self.subTest(main=outcome):
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(snapshot, self.root)
                    self.bind_fixture(self.root)
                    (self.state / "events.jsonl").unlink()
                    relative = "src/alpha.txt" if outcome == "conflict" else "crates/main-proof/Cargo.toml"
                    content = "main side\n" if outcome == "conflict" else '[package]\nname = "main-proof"\nversion = "0.1.0"\n'
                    main = self.push_main_change(relative, content)
                    checkpoint = self.checkpoint(content="later unit change\n")
                    before = self.git("rev-parse", "HEAD")
                    origin_tip = self.git("rev-parse", "production", cwd=self.origin)
                    observer = STUB + '''
import fcntl
import subprocess
tip = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
common = subprocess.run(["git", "rev-parse", "--git-common-dir"], check=True, capture_output=True, text=True).stdout.strip()
with (Path(common) / "main-push.lock").open("a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_state = "held"
    else:
        lock_state = "free"
with (state / "tested-locks").open("a") as output:
    output.write(lock_state + "\\n")
with (state / "tested-tips").open("a") as output:
    output.write(tip + "\\n")
if name == "checkpoint-test" and (state / "move-main").exists() and not (state / "moved-main").exists():
    writer = Path((state / "move-main").read_text())
    manifest = writer / "crates/later-main/Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('[package]\\nname = "later-main"\\nversion = "0.1.0"\\n')
    for args in (["add", "crates/later-main"], ["commit", "-m", "Main moves during checkpoint tests"], ["push", "origin", "main"]):
        subprocess.run(["git", *args], cwd=writer, check=True, capture_output=True)
    moved = subprocess.run(["git", "rev-parse", "HEAD"], cwd=writer, check=True, capture_output=True, text=True).stdout.strip()
    (state / "moved-main").write_text(moved)
if (state / "second-red").exists() and (state / "moved-main").exists():
    moved = (state / "moved-main").read_text()
    if subprocess.run(["git", "merge-base", "--is-ancestor", moved, tip]).returncode == 0:
        raise SystemExit(1)
raise SystemExit(1 if (state / "red").exists() else 0)
'''
                    for name in ("checkpoint-test", "verify.sh"):
                        self.executable(self.bin / name, observer)
                    if outcome == "red":
                        _ = (self.state / "red").touch()
                    if outcome.startswith("moving-"):
                        _ = (self.state / "move-main").write_text(str(self.root / "main-fix-writer"))
                    if outcome == "moving-red":
                        _ = (self.state / "second-red").touch()
                    if outcome == "resume":
                        _ = self.git("merge", "--no-ff", "-m", "Merge interrupted checkpoint", checkpoint)
                    result = self.run_checkpoint(checkpoint, phase="3")
                    tips: list[str] = []
                    if outcome != "conflict":
                        observed = list(zip((self.state / "tested-tips").read_text().splitlines(),
                                            (self.state / "tested-locks").read_text().splitlines()))
                        # The base check of a red runs on a tip without the checkpoint; the red outcomes alone have one.
                        held = [pair for pair in observed if merge_checkpoint.git(
                            self.checkout, "merge-base", "--is-ancestor", checkpoint, pair[0]).returncode == 0]
                        self.assertEqual(len(held) < len(observed), outcome in ("red", "moving-red"))
                        tips = [tip for tip, _ in held]
                        self.assertEqual([lock for _, lock in held], ["free" if tip == tips[0] else "held" for tip in tips])
                    if outcome.startswith("moving-"):
                        moved = (self.state / "moved-main").read_text()
                        self.assertEqual(len(set(tips)), 2)
                        self.assertNotEqual(merge_checkpoint.git(self.checkout, "merge-base", "--is-ancestor", moved, tips[0]).returncode, 0)
                        self.assertEqual(self.git("merge-base", "--is-ancestor", moved, tips[-1]), "")
                        self.assertIn(["test", "later-main"], self.events("verify.sh"))
                        if outcome == "moving-red":
                            # The moved main is red without the checkpoint too, so the checkpoint waits.
                            self.assertIn("red: held", result.process.stdout)
                            self.assertIn("merge director: package later-main, merge test 1 red on base ", result.process.stdout)
                            self.assertEqual(self.git("rev-parse", "HEAD"), before)
                        else:
                            self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tips[-1])
                    elif outcome == "conflict":
                        self.assertIn("push: held — origin/main conflicts: src/alpha.txt", result.process.stdout)
                        self.assertIn("merge origin/main into the merge branch, resolve the conflict, and run the push again",
                                      result.process.stdout)
                        self.assertEqual(self.events("checkpoint-test"), [])
                        self.assertEqual(self.git("rev-parse", "HEAD"), before)
                    else:
                        self.assertEqual(len(set(tips)), 1)
                        self.assertEqual(self.git("merge-base", "--is-ancestor", main, tips[0]), "")
                        self.assertEqual(self.git("merge-base", "--is-ancestor", checkpoint, tips[0]), "")
                        self.assertIn(["test", "main-proof"], self.events("verify.sh"))
                        if outcome == "red":
                            # The fixture is red on every tree, so the base check holds the checkpoint.
                            self.assertIn("red: held", result.process.stdout)
                            self.assertIn("send alpha: your checkpoint adds no red", result.process.stdout)
                            self.assertEqual(self.git("rev-parse", "HEAD"), before)
                        else:
                            self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tips[0])
                    if outcome in ("red", "conflict", "moving-red"):
                        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
                        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), origin_tip)
                        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_staff_parent_authorizes_a_checkpoint_in_the_units_repository(self) -> None:
        for outcome in ("parent commit", "detached checkout", "test policy", "push", "promotion", "overlap", "batch"):
            with self.subTest(outcome=outcome):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                parent = self.root / "cargo-liner"
                parent_origin = self.root / "cargo-liner.git"
                parent_doc = parent / "cargo-liner-production.md"
                parent.mkdir()
                _ = self.git("init", "--bare", str(parent_origin), cwd=self.root)
                _ = self.git("init", "-b", "production", cwd=parent)
                with (parent / ".git/info/exclude").open("a", encoding="utf-8") as stream:
                    _ = stream.write(f"\n/{parent_doc.name}\n")
                _ = self.git("commit", "--allow-empty", "-m", "Parent repository", cwd=parent)
                _ = self.git("remote", "add", "origin", str(parent_origin), cwd=parent)
                _ = self.git("push", "origin", "production", "production:main", cwd=parent)
                foreign_commit = self.git("rev-parse", "HEAD", cwd=parent)
                destination = self.root / "sdlc-checkout"
                repo_branch = "sdlc-merge"
                _ = self.git("worktree", "add", "-b", repo_branch, str(destination), "production")
                _ = self.git("push", "-u", "origin", repo_branch, cwd=destination)
                destination_before = self.git("rev-parse", "HEAD", cwd=destination)
                repo_text = self.doc.read_text()
                parent_text = repo_text.replace(str(self.checkout), str(parent))
                if outcome == "detached checkout":
                    _ = self.git("checkout", "--detach", cwd=destination)
                if outcome == "test policy":
                    parent_text = parent_text.replace("`checkpoint-test`", "`checkpoint-test parent-policy`")
                    repo_text = repo_text.replace("`checkpoint-test`", "`checkpoint-test repo-policy`")
                    repo_text += "- **Known flakes:** `proof`\n- **Known flaky tests:** `fixture_flake`\n"
                    self.executable(self.bin / "checkpoint-test", STUB + '''
if "-E" not in args:
    print("    FAIL [  0.1s] (1/1) proof fixture_flake")
    raise SystemExit(1)
''')
                    _ = (self.state / "fail-once-test-proof").touch()
                    checkpoint = self.checkpoint("crates/proof/Cargo.toml",
                                                 '[package]\nname = "proof"\nversion = "0.1.0"\n')
                elif outcome in ("promotion", "batch"):
                    checkpoint = self.checkpoint(subject="alpha work\n\n"
                                                 + "Change-Review: Alpha result | Read | Proof | image 012345abcdef")
                else:
                    checkpoint = self.checkpoint()
                if outcome == "push":
                    parent_text = parent_text.replace("Push:** git", "Push:** validate_and_push")
                if outcome in ("promotion", "batch"):
                    parent_install = self.root / "parent-installed"
                    _ = self.git("clone", "-b", "main", str(parent_origin), str(parent_install), cwd=self.root)
                    parent_text += f"- **Promote:** {parent_install}\n"
                    repo_text += f"- **Promote:** {self.promote}\n"
                    review_dir = Path(self.env["HOME"]) / "rust/hanadocs/change-review"
                    parent_text += f"- **Change review:** `{review_dir / 'change-review - cargo-liner.md'}`\n"
                    if outcome == "promotion":
                        repo_text += f"- **Change review:** `{review_dir / 'change-review - sdlc.md'}`\n"
                self.doc = destination / self.doc.name
                _ = self.doc.write_text(repo_text)
                _ = parent_doc.write_text(parent_text)
                parent_row = recorded_showrunner("cargo-liner", parent_doc)
                owner = showrunners.owner_for("example")
                _ = staff.set_doc(owner.id, staff.LiveDoc(local_machine(), self.doc))
                _ = staff.rename(owner.id, "sdlc")
                alpha = unit_membership("sdlc", "alpha")
                _ = staff.move(alpha.id, staff.ReportsTo(parent_row.id))
                if outcome == "overlap":
                    foreign_worktree = self.root / "foreign-beta"
                    _ = self.git("worktree", "add", "-b", "beta-branch", str(foreign_worktree), cwd=parent)
                    self.write(foreign_worktree, ".unit.toml",
                               'plan = "docs/plans/beta.md"\nresponsibilities = []\n')
                    self.write(foreign_worktree, "src/alpha.txt", "an unrelated change\n")
                    beta = unit_membership("sdlc", "beta")
                    _ = staff.set_worktree(beta.id, staff.PresentWorktree(local_machine(), foreign_worktree),
                                           expected=beta.worktree)
                    same_repo = unit_membership("sdlc", "same-repo")
                    _ = staff.set_worktree(same_repo.id, staff.PresentWorktree(local_machine(), self.other),
                                           expected=same_repo.worktree)
                    self.write(self.other, "src/alpha.txt", "a change in the destination repo\n")

                if outcome == "parent commit":
                    result = self.run_checkpoint(foreign_commit, "--production", "sdlc")
                    self.assert_stopped_before_merge(result, "failed", f"commit {foreign_commit} is absent")
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), destination_before)
                    continue
                if outcome == "batch":
                    self.write(self.other, "src/beta.txt", "local batch item\n")
                    _ = self.git("add", "src/beta.txt", cwd=self.other)
                    _ = self.git("commit", "-m", "beta work",
                                 "-m", "Change-Review: none — batch fixture", cwd=self.other)
                    _ = self.git("push", "origin", "beta-branch", cwd=self.other)
                    beta_tip = self.git("rev-parse", "HEAD", cwd=self.other)
                    flags = ("--started", STARTED, "--review-trial", TRIAL, "--delivers", DELIVERS)
                    batch = self.root / "batch.txt"
                    self.env["GATE_STATE_DIR"] = str(self.root / "gate-state")
                    lines: list[str] = []
                    with mock.patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                        for unit, commit in (("beta", beta_tip), ("alpha", checkpoint)):
                            label = f"{unit} 2"
                            invocation = shlex.join((unit, "2", commit, *flags))
                            land_queue.add(label, invocation=invocation, destination="sdlc", branch=repo_branch,
                                           policy="all")
                            land_queue.approve(label, commit, by="producer")
                            lines.append(invocation)
                    _ = batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    result = self.invoke(["--production", "sdlc", "--batch", str(batch)])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    landed = self.git("rev-parse", repo_branch, cwd=self.origin)
                    self.assertEqual(self.git("rev-parse", f"{landed}^2", cwd=self.origin), checkpoint)
                    self.assertEqual(self.git("rev-parse", f"{landed}^1^2", cwd=self.origin), beta_tip)
                    self.assertIn("beta phase 2", (destination / "production.log").read_text())
                    self.assertIn("alpha phase 2", (parent / "production.log").read_text())
                    review_dir = Path(self.env["HOME"]) / "rust/hanadocs/change-review"
                    self.assertIn("Alpha result", (review_dir / "change-review - cargo-liner.md").read_text())
                    continue
                result = self.run_checkpoint(checkpoint, "--production", "sdlc")
                if outcome == "detached checkout":
                    self.assert_stopped_before_merge(result, "failed", "the Git checkout has a detached HEAD")
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), destination_before)
                    continue
                self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                if outcome == "push":
                    self.assertEqual(self.events("validate_and_push.sh"), [])
                landed = self.git("rev-parse", repo_branch, cwd=self.origin)
                self.assertEqual(self.git("rev-parse", f"{landed}^2", cwd=self.origin), checkpoint)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), landed)
                self.assertEqual(self.git("rev-parse", "HEAD"), destination_before)
                self.assertEqual(self.git("rev-parse", "production", cwd=parent_origin), foreign_commit)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=parent), foreign_commit)
                parent_log = (parent / "production.log").read_text()
                self.assertIn(landed, parent_log)
                self.assertFalse((destination / "production.log").exists())
                if outcome == "test policy":
                    self.assertEqual(self.events("checkpoint-test"),
                                     [["repo-policy"], ["repo-policy", "-E", "test(=fixture_flake)"]])
                    self.assertIn("known flake proof", parent_log)
                    self.assertIn("known flaky tests fixture_flake", parent_log)
                if outcome == "promotion":
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.promote), landed)
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), landed)
                    self.assertEqual(self.git("rev-parse", "main", cwd=parent_origin), foreign_commit)
                    review_dir = Path(self.env["HOME"]) / "rust/hanadocs/change-review"
                    self.assertIn("Alpha result", (review_dir / "change-review - cargo-liner.md").read_text())
                    self.assertFalse((review_dir / "change-review - sdlc.md").exists())
                if outcome == "overlap":
                    self.assertNotIn("beta:", result.process.stdout)
                    self.assertIn("other units: ok — same-repo: src/alpha.txt", result.process.stdout)

    def test_failed_push_preserves_the_merge_branches_unpublished_tip(self) -> None:
        rust_file = "src/alpha.rs"
        validation_failures = {
            "validation": ("rustfmt", f"error: expected a closing delimiter\n --> {rust_file}:2:5"),
            "validation rollback": ("rustfmt", f"error: formatter failed\n --> {rust_file}:2:5"),
            "long diagnostic": ("rustfmt", "error: " + "unexpected closing delimiter in this block; " * 12
                                + f"\n --> {rust_file}:2:5"),
            # rustfmt names the absolute path in the validation copy.
            "rustfmt missing module": ("rustfmt", "Error writing files: failed to resolve mod `alpha`: "
                                       + f"@CWD@/{rust_file} does not exist"),
            "cargo-mend warning": ("cargo-mend", f"warning: unused variable\n --> {rust_file}:2:5"),
            "git fatal": ("direct push to production", "fatal: the remote end hung up unexpectedly"),
            "branch moved": ("direct push to production", "merge branch moved during validation"),
        }
        for failure in ("push", "final-fetch", "gate-base-fetch", "gate-base-ref", *validation_failures):
            with self.subTest(failure=failure):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                if failure == "rustfmt missing module":
                    self.write(self.checkout, rust_file, "fn work() {}\n")
                    _ = self.git("add", rust_file)
                    _ = self.git("commit", "-m", "Add alpha module",
                                 "-m", "Change-Review: none — Rust module fixture")
                    _ = self.git("merge", "--ff-only", self.git("rev-parse", "HEAD"), cwd=self.unit)
                self.write(self.checkout, "local-only.txt", "local commit must survive\n")
                _ = self.git("add", "local-only.txt")
                _ = self.git("commit", "-m", "local merge branch work not on origin")
                before = self.git("rev-parse", "HEAD")
                remote = self.git("rev-parse", "origin/production")
                self.assertNotEqual(before, remote)
                main = self.push_main_change("main-only.txt", "independent main work\n")
                step, diagnostic = validation_failures.get(failure, ("", ""))
                validation = f"!!! VALIDATION FAILED at step: {step} !!!" if step and not step.startswith("direct push") else ""
                progress = "still waiting for memory (47 min): place 8 in line"
                if failure == "rustfmt missing module":
                    _ = self.git("rm", rust_file, cwd=self.unit)
                    _ = self.git("commit", "-m", "Remove alpha module",
                                 "-m", "Change-Review: none — Rust module fixture", cwd=self.unit)
                    checkpoint = self.git("rev-parse", "HEAD", cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                else:
                    checkpoint = self.checkpoint(rust_file if step else "src/alpha.txt")
                showrunner = self.showrunner_state()
                if failure in ("gate-base-fetch", "gate-base-ref"):
                    arguments = (("fetch", "--no-prune", "--no-write-fetch-head", "origin",
                                  "+refs/heads/production:refs/remotes/origin/production",
                                  "+refs/heads/main:refs/remotes/origin/main")
                                 if failure == "gate-base-fetch" else ("rev-parse", "refs/remotes/origin/production"))
                    original_git = merge_checkpoint.git

                    def fail_preparation(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                        if checkout == self.checkout and args == arguments:
                            return subprocess.CompletedProcess(["git", *args], 1, "", "fixture gate preparation failed")
                        return original_git(checkout, *args)

                    with mock.patch.object(merge_checkpoint, "git", side_effect=fail_preparation) as commands:
                        stopped = self.run_checkpoint(checkpoint).process
                    self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
                    self.assertIn("gate checkout: failed — stderr: fixture gate preparation failed", stopped.stdout)
                    self.assertFalse(any(call.args[1] in ("push", "ls-remote") for call in commands.call_args_list))
                    self.assertEqual(self.events("checkpoint-test"), [])
                    self.assertEqual(self.showrunner_state(), showrunner)
                    self.assertEqual(self.git("status", "--porcelain"), "")
                    self.assertEqual((self.checkout / "local-only.txt").read_text(), "local commit must survive\n")
                    self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), remote)
                    self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), main)
                    continue
                if failure == "push":
                    hook = self.origin / "hooks/pre-receive"
                    _ = hook.write_text("#!/bin/sh\nexit 1\n")
                    hook.chmod(0o755)
                elif step:
                    self.push = "validate_and_push"
                    self.production_doc()
                    formatter_edit = (f"Path({rust_file!r}).write_text('partial formatter edit\\n')\n"
                                      if failure == "validation rollback" else "")
                    self.executable(self.bin / "validate_and_push.sh", STUB + f"""
print("=== STEP: {step} ===", flush=True)
{formatter_edit}print({diagnostic!r}.replace("@CWD@", os.getcwd()), flush=True)
print({validation!r}, flush=True)
print({progress!r}, file=sys.stderr, flush=True)
raise SystemExit(1)
""")
                else:
                    real_git = shutil.which("git")
                    self.executable(self.bin / "checkpoint-test", STUB + '''
import subprocess
tip = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
(state / "tested-tip").write_text(tip)
''')
                    assert real_git is not None
                    # A shell wrapper: each git call of the checkpoint passes through it, and sh starts fast.
                    self.executable(self.bin / "git", f'''#!/bin/sh
if [ "$#" -ge 3 ] && [ -e "$CHECKPOINT_TEST_STATE/tested-tip" ]; then
    eval "first=\\${{$(($# - 2))}} second=\\${{$(($# - 1))}} third=\\${{$#}}"
    if [ "$first" = fetch ] && [ "$second" = origin ] && [ "$third" = +refs/heads/main:refs/remotes/origin/main ]; then
        echo "fixture final fetch failed" >&2
        exit 1
    fi
fi
exec {shlex.quote(real_git)} "$@"
''')
                result = self.run_checkpoint(checkpoint)
                self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
                self.assertIn("push: failed", result.process.stdout)
                if step:
                    push_log = self.root / "scratch" / f"merge_{checkpoint[:7]}_push.log"
                    summary = (f"Error writing files: failed to resolve mod `alpha`: {rust_file} does not exist"
                               if failure == "rustfmt missing module" else diagnostic.splitlines()[0])
                    cause = " ".join(part for part in (validation, summary) if part)
                    if failure == "long diagnostic":
                        stop = result.process.stdout[result.process.stdout.index("push: failed — "):].splitlines()[0]
                        self.assertTrue(stop.startswith(f"push: failed — {validation} error: unexpected closing"), stop)
                        self.assertTrue(stop.endswith(f" — log {push_log}"), stop)
                        self.assertNotIn(summary, stop)
                    else:
                        self.assertIn(f"push: failed — {cause} — log {push_log}",
                                      result.process.stdout)
                    self.assertNotIn(progress, result.process.stdout)
                    notices = [line for line in result.process.stdout.splitlines() if line.startswith("send ")]
                    if failure in ("git fatal", "branch moved"):
                        self.assertEqual(notices, ["send alpha: the showrunner will inspect the failed command"])
                    else:
                        self.assertEqual(notices, [f"send alpha: repair the push failure in {rust_file} "
                                                   + "and send a new checkpoint"])
                    logged = f"=== STEP: {step} ===\n{diagnostic}\n{validation}\n{progress}\n"
                    self.assertRegex(push_log.read_text(), "[^\n]+".join(map(re.escape, logged.split("@CWD@"))))
                    if failure == "validation rollback":
                        # The partial formatter edit stays in the validation copy.
                        self.assertFalse((self.checkout / rust_file).exists())
                if failure == "final-fetch":
                    self.assertIn("test: ok", result.process.stdout)
                    self.assertIn("fixture final fetch failed", result.process.stdout)
                    tested_tip = (self.state / "tested-tip").read_text()
                    self.assertEqual(self.git("merge-base", "--is-ancestor", checkpoint, tested_tip), "")
                    self.assertEqual(self.git("merge-base", "--is-ancestor", main, tested_tip), "")
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual((self.checkout / "local-only.txt").read_text(), "local commit must survive\n")
                self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), remote)
                self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), main)

    def import_production_paths(self, *, review_rows: bool = True) -> Path:
        self.write(self.other, "outside/imported.txt", "other production\n")
        self.write(self.other, "outside/second.txt", "second imported path\n")
        _ = self.git("add", "outside", cwd=self.other)
        _ = self.git("commit", "-m", "checkpoint(other): imported paths\n\nChange-Review: none — internal check", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:refs/heads/other-production", cwd=self.other)
        _ = self.git("merge", "--no-ff", "-m", "merge other production", "origin/other-production", cwd=self.unit)
        return self.other_production_doc(review_rows=review_rows)

    def other_production_doc(self, *, review_rows: bool = True) -> Path:
        checkout = self.root / "other-production"
        _ = self.git("worktree", "add", "-b", "other-production", str(checkout), "origin/other-production")
        doc = checkout / "production.md"
        lines = ["# Other production"]
        if review_rows:
            lines.append(f"- **Change review:** `{self.root / 'other-review.md'}`")
        _ = doc.write_text("\n".join(lines) + "\n")
        return doc

    def test_scope_leaves_out_another_productions_paths(self) -> None:
        for outcome in ("clean", "validation fails in imported file"):
            with self.subTest(outcome=outcome):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                doc = self.import_production_paths()
                sha = self.checkpoint(subject="checkpoint(alpha): own work\n\nChange-Review: none — internal check")
                if outcome != "clean":
                    self.push = "validate_and_push"
                    self.production_doc()
                    self.executable(self.bin / "validate_and_push.sh", STUB + """
print("=== STEP: taplo ===")
print("error: invalid TOML")
print("  ┌─ outside/imported.txt:2:5")
print("!!! VALIDATION FAILED at step: taplo !!!")
raise SystemExit(1)
""")
                with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
                    result = self.run_checkpoint(sha).process
                self.assertIn("scope: ok — 1 changed paths; 2 came from origin merge branches", result.stdout)
                if outcome == "clean":
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self.git("rev-parse", "HEAD^2"), sha)
                    self.assertEqual((self.checkout / "outside/imported.txt").read_text(), "other production\n")
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("error: invalid TOML", result.stdout)
                    notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                    self.assertEqual(notices, ["send alpha: the showrunner will inspect the failed command"])

    def test_scope_keeps_imported_path_changed_by_unit(self) -> None:
        doc = self.import_production_paths()
        sha = self.checkpoint("outside/imported.txt", "unit changed this\n")
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 1 changed paths; 1 came from origin merge branches", accepted.process.stdout)
        self.assertEqual((self.checkout / "outside/imported.txt").read_text(), "unit changed this\n")

    def test_scope_keeps_deleted_plan_absent_at_an_origin_merge_base(self) -> None:
        doc = self.import_production_paths()
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
            code = self.run_checkpoint(self.checkpoint())
            self.assertEqual(code.process.returncode, 0, code.process.stdout + code.process.stderr)
            sha = self.as_built_commit()
            accepted = self.run_checkpoint(sha, "--as-built", review=False)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 2 changed paths", accepted.process.stdout)
        self.assertIn("docs/plans/alpha.md", self.git(
            "diff", "--name-only", "--diff-filter=D", "HEAD^1", "HEAD").splitlines())

    def test_scope_leaves_out_own_origin_paths_not_in_local_merge_branch(self) -> None:
        self.write(self.other, "outside/own-production.txt", "already on own origin branch\n")
        _ = self.git("add", "outside/own-production.txt", cwd=self.other)
        _ = self.git("commit", "-m", "checkpoint(beta): own production work", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:refs/heads/production", cwd=self.other)
        upstream = self.git("rev-parse", "production", cwd=self.origin)
        _ = self.git("merge", "--no-ff", "-m", "merge production", "origin/production", cwd=self.unit)
        sha = self.checkpoint()
        with mock.patch.object(showrunners, "timer_docs", return_value={}):
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 1 changed paths", accepted.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD^1"), upstream)
        self.assertEqual(self.git("diff", "--name-only", "HEAD^1", "HEAD"), "src/alpha.txt")
        self.assertEqual((self.checkout / "outside/own-production.txt").read_text(), "already on own origin branch\n")

    def test_scope_leaves_out_paths_after_production_review_rows_are_added(self) -> None:
        doc = self.import_production_paths(review_rows=False)
        sha = self.checkpoint()
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
            _ = doc.write_text(doc.read_text() + f"- **Change review:** `{self.root / 'other-review.md'}`\n")
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 1 changed paths; 2 came from origin merge branches", accepted.process.stdout)

    def test_same_checkpoint_rerun_skips_another_productions_reviewed_commits(self) -> None:
        from scripts.production import change_review

        self.write(self.other, "crates/alpha/imported.txt", "other production\n")
        _ = self.git("add", "crates/alpha/imported.txt", cwd=self.other)
        _ = self.git("commit", "-m", "checkpoint(other): already on another production", cwd=self.other,
                     fixture_trailer=False)
        foreign = self.git("rev-parse", "HEAD", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:refs/heads/other-production", cwd=self.other)
        _ = self.git("fetch", "origin", cwd=self.unit)
        _ = self.git("merge", "--no-ff", "-m", "merge other production", "origin/other-production", cwd=self.unit)
        sha = self.checkpoint(subject="checkpoint(alpha): own work\n\nChange-Review: none — internal check")
        other_doc = self.other_production_doc()
        with mock.patch.object(showrunners, "timer_docs", return_value={}):
            held = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(held, "held", "change review: held")
        self.assertIn(foreign[:change_review.SHORT], held.process.stdout)
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": other_doc}):
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("change review: ok — 1 unit commit(s)", accepted.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), sha)

        for subject, count in (("checkpoint(alpha): final change", 1), ("queue(7): final change", 2)):
            with self.subTest(subject=subject):
                _ = self.checkpoint(content=f"draft for {subject}\n",
                                    subject="fix(alpha): draft\n\nChange-Review: Draft change | Read | Draft result | image 012345abcdef")
                final = self.checkpoint(content=f"final for {subject}\n",
                                        subject=f"{subject}\n\nChange-Review: Final change | Read | Final result | image 012345abcdef")
                with mock.patch.object(showrunners, "timer_docs", return_value={"other": other_doc}):
                    accepted = self.run_checkpoint(final)
                self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
                self.assertIn(f"change review: ok — {count} unit commit(s)", accepted.process.stdout)

    def test_missing_hash_and_unpushed_checkpoint_stop_at_ancestry(self) -> None:
        missing = self.run_checkpoint("0" * 40)
        self.assert_stopped_before_merge(missing, "failed", "commit")
        self.assertIn("push", missing.process.stdout)
        sha = self.checkpoint(push=False)
        unpushed = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(unpushed, "held", "origin")
        self.assertIn("push", unpushed.process.stdout)

        with self.subTest(checkpoint="stale unit clone"):
            clone = self.root / "stale-alpha"
            _ = self.git("clone", "--no-local", "-b", "alpha-branch", str(self.origin), str(clone))
            _ = shutil.copyfile(self.unit / ".unit.toml", clone / ".unit.toml")
            _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
            self.assertNotEqual(merge_checkpoint.git(clone, "cat-file", "-e", f"{sha}^{{commit}}").returncode, 0)
            self.assertEqual(self.git("rev-parse", "--verify", f"{sha}^{{commit}}"), sha)
            unit = unit_membership("example", "alpha")
            _ = staff.set_worktree(unit.id, staff.PresentWorktree(local_machine(), clone), expected=unit.worktree)
            landed = self.run_checkpoint(sha).process
            self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
            self.assertIn("is on origin/alpha-branch", landed.stdout)
            self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), sha)

    def test_never_pushed_unit_branch_is_held_like_an_unpushed_checkpoint(self) -> None:
        sha = self.checkpoint(push=False)
        unpushed = self.run_checkpoint(sha)
        _ = self.git("push", "origin", "--delete", "alpha-branch", cwd=self.unit)
        never_pushed = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(never_pushed, "held", "ancestry: held — commit is not on origin")
        self.assertIn("send alpha: push your branch to origin and resend the checkpoint",
                      never_pushed.process.stdout)
        self.assertEqual(never_pushed.process.stdout, unpushed.process.stdout)
    def test_promotion_keeps_the_unit_branch(self) -> None:
        _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {self.promote}\n")
        sha = self.checkpoint()
        self.record_cleanup_branch("alpha-branch", tree=self.unit)
        result = self.run_checkpoint(sha).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("merge-base", "--is-ancestor", sha, "main", cwd=self.origin), "")
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch"), sha)
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch", cwd=self.origin), sha)
        kept = [line for line in result.stdout.splitlines() if line.startswith("branch: kept")]
        self.assertEqual(kept, ["branch: kept — alpha-branch: alpha uses this unit branch"])

    def record_cleanup_branch(self, branch: str, *, tree: Path | None = None) -> None:
        workspace = self.root / "workspace"
        _ = write_config_fixture(self.root / "build_folders.conf", f"roots.workspace={workspace}\n")
        self.env["WORKTREES_STATE_DIR"] = str(self.root / "worktree-records")
        tree = tree if tree is not None else workspace / "origin" / "alpha" / "p2"
        base = self.git("rev-parse", "refs/heads/production")
        with mock.patch.dict(os.environ, self.env):
            worktrees.write_record(worktrees.new_record(tree, branch, self.checkout, base, "alpha", ""))

    # List 2628: four tests of about six cases each, so one test stays far under the direct-test time limit.
    def test_checkpoint_on_second_origin_branch_with_a_branch_owner(self) -> None:
        self.assert_second_origin_branch("live-owner", "recorded-unit", "staff-owner", "separate-rebase",
                                         "linked-rebase", "linked-worktree")

    def test_checkpoint_on_second_origin_branch_with_a_named_phase_or_main(self) -> None:
        self.assert_second_origin_branch("ancestor", "explicit-phase", "reused-name", "direct-main", "direct-extra",
                                         "local-only")

    def test_checkpoint_on_second_origin_branch_with_a_moved_branch(self) -> None:
        self.assert_second_origin_branch("suffix-only", "equal-patch", "merge-branch", "enrolled-merge-branch", "moved",
                                         "local-moved")

    def test_checkpoint_on_second_origin_branch_with_no_landing_or_promotion(self) -> None:
        self.assert_second_origin_branch("unlanded", "local-unlanded", "delete-failed", "unresolved production",
                                         "no-promotion")

    def assert_second_origin_branch(self, *outcomes: str) -> None:
        """The checkpoint on a second origin branch merges, and the branch is named or cleaned for each outcome."""
        suffix_ref = "refs/heads/archive/refs/heads/alpha-phase"
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                target = self.checkout
                promote = self.promote
                direct_main = outcome in ("direct-main", "direct-extra")
                if direct_main:
                    _ = self.git("switch", "--detach", "main", cwd=promote)
                    _ = self.git("switch", "main")
                    _ = self.doc.write_text(self.doc.read_text().replace(
                        "- **Merge branch:** `production`", "- **Merge branch:** `main`") + "\n- **Promote:** none\n")
                _ = self.git("checkout", "-b", "alpha-phase", cwd=self.unit)
                sha = self.checkpoint(push=False)
                # The request can name a commit before the branch tip.
                later = self.checkpoint("outside.txt", "later work\n", push=False)
                _ = self.git("push", "origin", "alpha-phase", cwd=self.unit)
                self.record_cleanup_branch("alpha-phase")
                if outcome not in ("equal-patch", "unlanded", "direct-extra"):
                    _ = self.git("update-ref", "refs/heads/alpha-phase", sha, cwd=self.origin)
                if outcome != "live-owner":
                    _ = self.git("checkout", "alpha-branch", cwd=self.unit)
                    if outcome != "local-unlanded":
                        local_tip = later if outcome == "direct-extra" else sha
                        _ = self.git("update-ref", "refs/heads/alpha-phase", local_tip)
                if outcome == "recorded-unit":
                    self.record_cleanup_branch("alpha-phase", tree=self.unit)
                    self.assertEqual(self.git("branch", "--show-current", cwd=self.unit), "alpha-branch")
                if outcome == "explicit-phase":
                    explicit = self.root / "checkout-selected-by-the-phase"
                    _ = self.git("worktree", "add", "--detach", str(explicit), sha)
                    self.record_cleanup_branch("alpha-phase", tree=explicit)
                    self.record_cleanup_branch("archive")
                    for folder in (self.checkout, self.origin):
                        _ = self.git("update-ref", "refs/heads/archive", sha, cwd=folder)
                    phase_run = self.root / "unit-runs" / "alpha-run"
                    phase = phase_reservation.phase_directory(phase_run, "2")
                    phase.mkdir(parents=True)
                    self.write(phase, phase_reservation.WORKTREE_FILE, str(explicit) + "\n")
                    _ = staff.set_run(unit_membership("example", "alpha").id, staff.OpenRun(phase_run))
                if outcome == "staff-owner":
                    _ = self.git("switch", "alpha-phase", cwd=self.other)
                if outcome == "separate-rebase":
                    separate = self.root / "separate"
                    _ = self.git("clone", "-b", "beta-branch", str(self.origin), str(separate))
                    with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
                        owner = unit_membership("example", "beta")
                        _ = staff.set_worktree(owner.id, staff.PresentWorktree(local_machine(), separate),
                                               expected=owner.worktree)
                    (separate / ".git/rebase-merge").mkdir()
                    self.write(separate, ".git/rebase-merge/head-name", "refs/heads/alpha-phase\n")
                    _ = self.git("update-ref", "refs/heads/alpha-phase", sha, cwd=separate)
                if outcome == "linked-rebase":
                    linked = self.root / "rebasing"
                    _ = self.git("worktree", "add", "--detach", str(linked), sha)
                    git_dir = Path(self.git("rev-parse", "--absolute-git-dir", cwd=linked))
                    (git_dir / "rebase-merge").mkdir()
                    self.write(git_dir, "rebase-merge/head-name", "refs/heads/alpha-phase\n")
                if outcome == "linked-worktree":
                    _ = self.git("worktree", "add", str(self.root / "unregistered"), "alpha-phase")
                if outcome in ("local-only", "suffix-only"):
                    suffix = f"git update-ref {suffix_ref} {sha}\n" if outcome == "suffix-only" else ""
                    self.executable(self.origin / "hooks/post-receive", "#!/bin/sh\n"
                        + 'while read old new ref; do\n'
                        + 'if [ "$ref" = refs/heads/main ]; then\n'
                        + 'git update-ref -d refs/heads/alpha-phase\n'
                        + suffix
                        + 'fi\ndone\n')
                if outcome == "equal-patch":
                    _ = self.git("cherry-pick", later, cwd=self.promote)
                    _ = self.git("push", "origin", "main", cwd=self.promote)
                if outcome == "ancestor":
                    # A producer's launch folder is not a checkout; it keeps no branch.
                    (self.root / "producer-folder").mkdir()
                    _ = staff.ensure("producer", name="dwight", runtime_id=fixture_runtime_id("dwight"),
                                     worktree=staff.PresentWorktree(local_machine(), self.root / "producer-folder"))
                if outcome == "merge-branch":
                    other = self.root / "other-integration"
                    _ = self.git("worktree", "add", str(other), "alpha-phase")
                    doc = other / "other-production.md"
                    _ = doc.write_text("# Other production\n")
                    _ = recorded_showrunner("other", doc)
                if outcome == "unresolved production":
                    doc = self.root / "unresolved-production.md"
                    _ = doc.write_text("# Unresolved production\n")
                    _ = recorded_showrunner("unresolved", doc)
                if outcome == "enrolled-merge-branch":
                    _ = self.git("switch", "--detach", "main", cwd=self.promote)
                    _ = self.git("switch", "main")
                    other = self.root / "other-integration"
                    _ = self.git("worktree", "add", str(other), "alpha-phase")
                    live = self.checkout / "docs/plans/other-production-live.md"
                    self.write(self.checkout, str(live.relative_to(self.checkout)),
                               f"- **Merge checkout:** `{other}`\n")
                    _ = recorded_showrunner("other", live, log=Path("other.log"))
                    target = self.root / "integration"
                    _ = self.git("worktree", "add", str(target), "production")
                    source = self.doc
                    self.doc = target / source.name
                    _ = self.doc.write_text(source.read_text())
                    _ = staff.set_doc(showrunners.owner_for("example").id, staff.LiveDoc(local_machine(), self.doc))
                    promote = self.checkout
                if outcome in ("moved", "local-moved"):
                    destination = f"--git-dir={shlex.quote(str(self.origin))} " if outcome == "moved" else ""
                    self.executable(self.checkout / ".git/hooks/pre-push", "#!/bin/sh\n"
                        + 'read local_ref local_sha remote_ref remote_sha\n'
                        + 'if [ "$local_sha" = 0000000000000000000000000000000000000000 ] '
                        + '&& [ "$remote_ref" = refs/heads/alpha-phase ]; then\n'
                        + f"git {destination}update-ref refs/heads/alpha-phase {later} {sha}\n"
                        + "fi\nexit 0\n")
                if outcome == "delete-failed":
                    self.executable(self.origin / "hooks/pre-receive", "#!/bin/sh\n"
                        + 'read old new ref\n'
                        + '[ "$new" != 0000000000000000000000000000000000000000 ]\n')
                if outcome != "no-promotion" and not direct_main:
                    _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {promote}\n")
                _ = self.git("config", "remote.origin.fetch",
                             "+refs/heads/alpha-branch:refs/remotes/origin/alpha-branch")
                if outcome != "no-promotion":
                    for branch in ("production", "main"):
                        _ = self.git("config", "--add", "remote.origin.fetch",
                                     f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
                with mock.patch("scripts.production.behavior_check.require_review") if direct_main else nullcontext():
                    result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                if direct_main:
                    self.assertIn("no promotion configured", result.process.stdout)
                    self.assertEqual(self.git("merge-base", "--is-ancestor", sha, "main", cwd=self.origin), "")
                    main = self.git("rev-parse", "main", cwd=self.origin)
                    self.assertIn(f"send alpha: phase 2 merged and pushed as {main}; continue with the next step",
                                  result.process.stdout.splitlines())
                self.assertIn("ancestry: ok — checkpoint exists and is on origin/alpha-phase\n",
                              result.process.stdout)
                if outcome == "equal-patch":
                    self.assertEqual(self.git("merge-base", "--is-ancestor", sha, "HEAD"), "")
                    self.assertNotIn(later, self.git("rev-list", "HEAD").splitlines())
                else:
                    self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=target), sha)
                    self.assertNotEqual(self.git("rev-parse", "HEAD^2", cwd=target), later)
                self.assertEqual((target / "outside.txt").exists(), outcome == "equal-patch")
                published_branch = "main" if direct_main else "production"
                self.assertEqual(self.git("rev-parse", published_branch, cwd=self.origin),
                                 self.git("rev-parse", "HEAD", cwd=target))
                remote = self.git("ls-remote", "--heads", "origin", "refs/heads/alpha-phase")
                local = self.git("for-each-ref", "--format=%(objectname)", "refs/heads/alpha-phase")
                if outcome == "suffix-only":
                    self.assertEqual(remote, f"{sha}\t{suffix_ref}")
                    self.assertEqual(local, sha)
                    kept = [line for line in result.process.stdout.splitlines() if line.startswith("branch:")]
                    self.assertEqual(kept, ["branch: kept — alpha-phase: cannot read origin tip: "
                                            + "couldn't find remote ref refs/heads/alpha-phase"])
                elif outcome in ("ancestor", "direct-main", "explicit-phase", "local-only", "reused-name", "separate-rebase"):
                    self.assertEqual(remote, "")
                    self.assertEqual(local, "")
                    self.assertIn("branch: deleted — local alpha-phase", result.process.stdout)
                    if outcome != "local-only":
                        self.assertIn("branch: deleted — origin/alpha-phase", result.process.stdout)
                    if outcome == "separate-rebase":
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase", cwd=self.root / "separate"), sha)
                    if outcome in ("ancestor", "reused-name"):
                        _ = self.git("update-ref", "refs/heads/archive", sha, cwd=self.origin)
                        _ = self.git("update-ref", "refs/heads/archive", sha)
                    if outcome in ("ancestor", "local-only"):
                        rerun = self.run_checkpoint(sha).process
                        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                        if outcome == "ancestor":
                            self.assertIn("is on origin/archive", rerun.stdout)
                            self.assertNotIn("branch: deleted", rerun.stdout)
                    if outcome == "reused-name":
                        replacement = self.git("rev-parse", f"{sha}^")
                        for source in ("local", "origin"):
                            with self.subTest(replacement=source):
                                local_tip = replacement if source == "local" else sha
                                origin_tip = replacement if source == "origin" else sha
                                _ = self.git("update-ref", "refs/heads/alpha-phase", local_tip)
                                _ = self.git("update-ref", "refs/heads/alpha-phase", origin_tip, cwd=self.origin)
                                rerun = self.run_checkpoint(sha).process
                                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                                kept = [line for line in rerun.stdout.splitlines() if line.startswith("branch:")]
                                self.assertEqual(kept, ["branch: kept — alpha-phase: "
                                                        + f"the submitted checkpoint is absent from the branch ({source})"])
                                self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase"), local_tip)
                                self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase", cwd=self.origin),
                                                 origin_tip)
                    if outcome in ("ancestor", "explicit-phase", "reused-name"):
                        for folder in (self.checkout, self.origin):
                            self.assertEqual(self.git("rev-parse", "refs/heads/archive", cwd=folder), sha)
                elif outcome == "local-moved":
                    self.assertEqual(remote, "")
                    self.assertEqual(local, later)
                    kept = [line for line in result.process.stdout.splitlines() if line.startswith("branch: kept")]
                    self.assertEqual(len(kept), 1)
                    self.assertIn("but expected", kept[0])
                else:
                    expected = later if outcome in ("direct-extra", "equal-patch", "moved", "unlanded") else sha
                    self.assertEqual(remote.split()[0], expected)
                    self.assertEqual(local, later if outcome in ("direct-extra", "live-owner", "local-unlanded") else sha)
                    if outcome == "equal-patch":
                        self.assertEqual(self.git("cherry", "origin/main", later).split()[0], "-")
                        self.record_cleanup_branch("archive")
                        rerun = self.run_checkpoint(sha)
                        self.assertEqual(rerun.process.returncode, 0, rerun.process.stdout + rerun.process.stderr)
                        self.assertIn("work has not reached main (origin)", rerun.process.stdout)
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase", cwd=self.origin), later)
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase"), sha)
                    reasons = {"live-owner": "uses this unit branch", "recorded-unit": "alpha uses this unit branch",
                               "staff-owner": "beta has a present worktree on this branch",
                               "linked-rebase": "a registered worktree holds this branch for a Git operation",
                               "linked-worktree": "uses this branch",
                               "merge-branch": "production merge branch",
                               "enrolled-merge-branch": "other uses this production merge branch",
                               "moved": "delete failed or branch moved", "unlanded": "work has not reached main (origin)",
                               "equal-patch": "work has not reached main (origin)",
                               "direct-extra": "work has not reached main (local, origin)",
                               "local-unlanded": "work has not reached main (local)",
                               "delete-failed": "delete failed", "no-promotion": "no promotion configured",
                               "unresolved production": "no checkout with an attached HEAD"}
                    self.assertIn(reasons[outcome], result.process.stdout)
                    kept = [line for line in result.process.stdout.splitlines() if line.startswith("branch: kept")]
                    self.assertEqual(len(kept), int(outcome != "no-promotion"))

    def test_promotion_keeps_branches_without_a_proved_source(self) -> None:
        _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {self.promote}\n")
        sha = self.checkpoint(push=False)
        _ = self.git("branch", "archive", sha)
        _ = self.git("push", "origin", "archive")
        for retry in (False, True):
            with self.subTest(retry=retry):
                if retry:
                    self.record_cleanup_branch("archive")
                result = self.run_checkpoint(sha).process
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("branch:")],
                                 ["branch: kept — the submitted work branch is unknown"])
                for folder in (self.checkout, self.origin):
                    self.assertEqual(self.git("rev-parse", "refs/heads/archive", cwd=folder), sha)

    def test_checkpoint_on_no_origin_branch_checks_all_heads_and_still_holds(self) -> None:
        sha = self.checkpoint(push=False)
        # Keep stale tracking refs without accepting them as origin evidence.
        _ = self.git("push", "origin", f"{sha}:refs/heads/alpha-phase", cwd=self.unit)
        _ = self.git("update-ref", "refs/remotes/origin/alpha-phase", sha)
        _ = self.git("update-ref", "-d", "refs/heads/alpha-phase", cwd=self.origin)
        retained = self.git("rev-parse", "HEAD")
        _ = self.git("push", "origin", "HEAD:refs/heads/sdlc")
        sibling = self.root / "sibling"
        _ = self.git("worktree", "add", "--detach", str(sibling), "HEAD")
        _ = self.git("config", "uploadpack.hideRefs", "refs/heads/sdlc", cwd=self.origin)
        _ = self.git("config", "fetch.prune", "true")
        with mock.patch.object(merge_checkpoint, "git", wraps=merge_checkpoint.git) as commands:
            result = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(result, "held", "ancestry: held — commit is not on origin")
        self.assertIn("send alpha: push your branch to origin and resend the checkpoint", result.process.stdout)
        for checkout in (self.checkout, sibling):
            self.assertEqual(self.git("rev-parse", "refs/remotes/origin/sdlc", cwd=checkout), retained)
        self.assertEqual(self.git("rev-parse", "refs/heads/sdlc", cwd=self.origin), retained)
        self.assertEqual(self.git("rev-parse", "refs/remotes/origin/alpha-phase"), sha)
        commands.assert_any_call(self.gate_checkout, "fetch", "--no-prune", "--porcelain", "--verbose", "origin",
                                 "+refs/heads/*:refs/remotes/origin/*")

    def test_second_origin_branch_is_accepted_when_the_unit_branch_was_deleted(self) -> None:
        for tracking_ref in ("missing", "behind"):
            with self.subTest(tracking_ref=tracking_ref):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                before = self.git("rev-parse", "HEAD")
                sha = self.checkpoint(push=False)
                _ = self.git("push", "origin", "HEAD:refs/heads/alpha-phase", cwd=self.unit)
                _ = self.git("push", "origin", "--delete", "alpha-branch", cwd=self.unit)
                if tracking_ref == "behind":
                    _ = self.git("update-ref", "refs/remotes/origin/alpha-phase", before)
                    self.assertEqual(self.git("merge-base", "--is-ancestor", before, sha, cwd=self.unit), "")
                    self.assertNotEqual(before, sha)
                result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                self.assertIn("is on origin/alpha-phase", result.process.stdout)
                self.assertEqual(self.git("rev-parse", "HEAD^2"), sha)

    def test_unit_branch_on_origin_uses_the_fast_path(self) -> None:
        sha = self.checkpoint()
        with mock.patch.object(merge_checkpoint, "git", wraps=merge_checkpoint.git) as commands:
            result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("is on origin/alpha-branch", result.process.stdout)
        self.assertFalse(any(call.args[1:3] == ("fetch", "--prune") for call in commands.call_args_list))

    def test_unreachable_origin_fails_before_the_gate_merges(self) -> None:
        sha = self.checkpoint()
        _ = self.git("remote", "set-url", "origin", str(self.root / "absent.git"))
        showrunner = self.showrunner_state()
        result = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(result, "failed", "gate checkout: failed")
        self.assertIn("absent.git", result.process.stdout)
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertIn("send alpha: the showrunner will inspect the failed command", result.process.stdout)
    def test_a_code_checkpoint_keeps_its_phases_scratch_folders(self) -> None:
        plan = self.root / "scratch-plan.md"
        _ = plan.write_text("### Phase 2 — Checkpoint\n\n### Phase 3 — Later work\n")
        with mock.patch.dict(os.environ, self.env), mock.patch.object(scratch, "registered_plan", return_value=plan):
            done = [scratch.new("phase:alpha/2", word) for word in ("gate", "copy")]
            later = scratch.new("phase:alpha/3")
        result = self.run_checkpoint(self.checkpoint())
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        for path in done:
            self.assertIn(f"kept for a manual removal list: {path} (scratch, task phase:alpha/2 ended)", result.process.stderr)
            self.assertTrue(path.is_dir())
        self.assertTrue(later.is_dir())

    def test_a_code_checkpoint_reports_retained_scratch_folders(self) -> None:
        plan = self.root / "scratch-plan.md"
        _ = plan.write_text("### Phase 2 — Checkpoint\n")
        with mock.patch.dict(os.environ, self.env), mock.patch.object(scratch, "registered_plan", return_value=plan):
            folder = scratch.new("phase:alpha/2", "unsaved")
        _ = self.git("init", "-q", str(folder))
        _ = (folder / "work").write_text("keep this work")
        result = self.run_checkpoint(self.checkpoint())
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn(f"kept for a manual removal list: {folder} (scratch, task phase:alpha/2 ended)", result.process.stderr)
        self.assertEqual((folder / "work").read_text(), "keep this work")
    def test_real_merge_tests_run_only_the_two_commands_before_commentary(self) -> None:
        self.production_doc(merge_tests_line=REAL_MERGE_TESTS)
        self.env["CLAUDE_PYTHON"] = sys.executable
        for name in ("python3", "basedpyright"):
            self.executable(self.bin / name, STUB)
        sha = self.checkpoint()
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertEqual(self.events("python3"), [
            ["-m", "unittest", "discover", "-s", "scripts/buildlog", "-p", "test_*.py"],
        ])
        self.assertEqual(self.events("style_sync.py"), [
            ["notify", "--repo-dir", str(self.checkout),
             "--branch", "production", "--tip", self.git("rev-parse", "HEAD")],
        ])
        self.assertEqual(self.events("basedpyright"), [["scripts/buildlog"]])
        self.assertEqual(self.events("0"), [])
        all_args = [arg for event in (self.events("python3") + self.events("basedpyright")) for arg in event]
        self.assertFalse(any(".venv" in arg for arg in all_args))
        self.assertIn("test: ok", result.process.stdout)

    def test_a_markdown_path_that_a_test_names_keeps_the_tests(self) -> None:
        self.production_doc()
        first = self.run_checkpoint(self.checkpoint("scripts/test_words.py", 'WORDS = "docs/words.md"\n'))
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        checkpoint = self.checkpoint("docs/words.md", "# Words\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertNotIn("test: skipped — docs-only", result.process.stdout)

    def test_markdown_outside_docs_keeps_the_tests(self) -> None:
        self.production_doc()
        checkpoint = self.checkpoint("commands/alpha.md", "# Command\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertNotIn("test: skipped — docs-only", result.process.stdout)

    def test_docs_only_checkpoint_pushes_and_promotes_without_tests(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`")
        _ = self.checkpoint("docs/plans/alpha.md", "# Plan\n")
        _ = self.checkpoint("docs/as-built/alpha.md", "# As built\n")
        checkpoint = self.checkpoint("docs/accounts.md", "# Accounts\n")
        main = self.push_main_change("scripts/main.py", "VALUE = 1\n")

        result = self.run_checkpoint(checkpoint)

        output = result.process.stdout
        self.assertEqual(result.process.returncode, 0, output + result.process.stderr)
        self.assertEqual(output.count("test: skipped — docs-only (3 Markdown files)"), 1)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertEqual(self.events("verify.sh"), [])
        self.assertIn("tests skipped for docs-only checkpoint", self.log.read_text())
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.git("merge-base", checkpoint, tip), checkpoint)
        self.assertEqual(self.git("merge-base", main, tip), main)

    def test_markdown_outside_plan_and_as_built_folders_runs_merge_tests(self) -> None:
        _ = self.checkpoint("docs/plans/alpha.md", "# Plan\n")
        checkpoint = self.checkpoint("CLAUDE.md", "# Instructions\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.assertNotIn("test: skipped", result.process.stdout)

    def test_docs_only_handoff_pushes_with_a_missing_merge_test_program(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`")
        _ = self.child_production()
        checkpoint = self.checkpoint("docs/accounts.md", "# Accounts\n")

        result = self.run_handoff(checkpoint)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test: skipped — docs-only (1 Markdown file)", result.stdout)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), checkpoint)

    def add_plan_reader(self) -> None:
        fixture = self.checkpoint("scripts/test_plan.py", 'PLAN = "docs/plans/sdlc-phases-design.md"\n', push=False)
        _ = self.git("merge", "--ff-only", fixture)
        _ = self.git("push", "origin", "production", "production:main")

    def test_a_shrink_of_a_plan_that_a_test_reads_runs_no_tests(self) -> None:
        self.add_plan_reader()
        checkpoint = self.checkpoint("docs/plans/sdlc-phases-design.md", "# Updated design\n",
                                     subject="shrink(sdlc-phases-design): phase 2 — Complete the phase")

        result = self.run_checkpoint(checkpoint, "--shrink", review=False)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertIn("test: ok — shrink and as-built have no package tests", result.process.stdout)

    def test_python_path_in_plan_folder_runs_merge_tests(self) -> None:
        _ = self.checkpoint("docs/as-built/alpha.md", "# As built\n")
        checkpoint = self.checkpoint("docs/plans/alpha.py", "VALUE = 1\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.assertNotIn("test: skipped", result.process.stdout)

    def test_red_gate_uses_the_unpushed_tip_and_checks_the_base_after_rollback(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `env HERDR_BIN=/nonexistent/herdr "
                            + "python3 scripts/production/gate.py --checkout . --tests-only`")
        self.env["BUILDLOG_UNIT"] = "fixture-merge-unit"
        original_tip = self.git("rev-parse", "HEAD")
        showrunner = self.showrunner_state()
        main = self.push_main_change("src/main.txt", "new on main\n")
        checkpoint = self.checkpoint()
        tested: list[str] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(options["cwd"], self.gate_checkout)
            self.assertEqual(self.showrunner_state(), showrunner)
            self.assertNotIn("env", options)
            self.assertEqual(os.environ["BUILDLOG_UNIT"], "fixture-merge-unit")
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), original_tip)
            tip = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
            self.assertEqual(command[2:16], [
                "run", "--repo", str(self.gate_checkout), "--commit", tip, "--merge-test",
                "env", "HERDR_BIN=/nonexistent/herdr", "--",
                "python3", "scripts/production/gate.py", "--checkout", "{tree}", "--tests-only",
            ])
            _ = self.git("merge-base", "--is-ancestor", main, tip)
            tested.append(tip)
            if len(tested) < 3:
                _ = self.git("merge-base", "--is-ancestor", checkpoint, tip)
                self.assertEqual(command[16:], [])
                return subprocess.CompletedProcess(command, 1, "--- lib/test_fixture.py exit=1 ---\n", "")
            self.assertEqual(command[16:], ["--module", "lib/test_fixture.py"])
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(tested), 3)
        self.assertEqual(tested[0], tested[1])
        self.assertNotEqual(tested[0], tested[2])
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), original_tip)
        self.assertIn("red: failed", result.stdout)

    def test_git_push_uses_the_tested_tip_when_the_branch_moves_during_publication(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        checkpoint = self.checkpoint()
        tested: list[str] = []
        untested: list[str] = []
        original_git = merge_checkpoint.git

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            tested.append(command[command.index("--commit") + 1])
            return subprocess.CompletedProcess(command, 0, "", "")

        def git(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
            if args[:2] == ("push", "origin") and args[-1].endswith(":refs/heads/production"):
                self.assertEqual(checkout, self.gate_checkout)
                _ = self.git("commit", "--allow-empty", "-m", "Commit after testing", cwd=checkout)
                untested.append(self.git("rev-parse", "HEAD", cwd=checkout))
            return original_git(checkout, *args)

        with (mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)),
              mock.patch.object(merge_checkpoint, "git", side_effect=git)):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip, = tested
        later, = untested
        self.assertNotEqual(tip, later)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("rev-parse", f"{later}^"), tip)

    def test_base_check_keeps_an_operator_commit_when_the_gate_finishes(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        main = self.push_main_change("src/main.txt", "new on main\n")
        checkpoint = self.checkpoint()
        tested: list[str] = []
        operator: list[str] = []

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            tip = command[command.index("--commit") + 1]
            tested.append(tip)
            if "--module" in command:
                _ = self.git("merge-base", "--is-ancestor", main, tip)
                _ = self.git("commit", "--allow-empty", "-m", "Operator commit during base check")
                operator.append(self.git("rev-parse", "HEAD"))
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 1, "--- lib/test_fixture.py exit=1 ---\n", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
        self.assertEqual(len(tested), 3)
        self.assertEqual(self.git("rev-parse", "HEAD"), operator[0])
        self.assertEqual(self.git("rev-parse", "HEAD^"), result.before)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Operator commit during base check")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)

    def assert_moved_merge_tip_cancels_publication(self, *, move_during_retest: bool, retest_status: int = 0,
                                                    push: str = "git") -> None:
        self.push = push
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        checkpoint = self.checkpoint()
        original_main = self.git("rev-parse", "main", cwd=self.origin)
        new_main = self.push_main_change("main-retest.txt", "new main\n")
        _ = self.git("update-ref", "refs/heads/main", original_main, cwd=self.origin)
        tested: list[str] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(options["cwd"], self.gate_checkout)
            tip = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
            self.assertIn(tip, command)
            tested.append(tip)
            if move_during_retest and len(tested) == 1:
                _ = self.git("update-ref", "refs/heads/main", new_main, cwd=self.origin)
            else:
                _ = self.git("commit", "--allow-empty", "-m", "Operator commit during tests",
                             cwd=self.gate_checkout)
                return subprocess.CompletedProcess(command, retest_status, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 77, result.process.stdout + result.process.stderr)
        self.assertIn("publication cancelled because the tree changed", result.process.stdout)
        self.assertEqual(len(tested), 2 if move_during_retest else 1)
        self.assertEqual(self.git("rev-parse", "HEAD^", cwd=self.gate_checkout), tested[-1])
        self.assertEqual(self.git("log", "-1", "--format=%s", cwd=self.gate_checkout),
                         "Operator commit during tests")
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        self.assertEqual(self.events("validate_and_push.sh") + self.events("push_direct.sh"), [])

    def test_copied_gate_cancels_publication_when_the_merge_tip_moves(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=False)

    def test_validated_push_cancels_publication_when_the_merge_tip_moves(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=False, push="validate_and_push")

    def test_copied_gate_cancels_publication_when_the_retested_tip_moves(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=True)

    def test_blocked_retest_keeps_an_operator_commit(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=True,
                                                       retest_status=os.EX_TEMPFAIL)

    def test_sigterm_interrupts_the_main_retest_before_publication(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        checkpoint = self.checkpoint()
        original_main = self.git("rev-parse", "main", cwd=self.origin)
        new_main = self.push_main_change("main-retest.txt", "new main\n")
        _ = self.git("update-ref", "refs/heads/main", original_main, cwd=self.origin)
        showrunner = self.showrunner_state()
        published = self.git("rev-parse", "production", cwd=self.origin)
        tested: list[str] = []

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            tested.append(command[command.index("--commit") + 1])
            if len(tested) == 1:
                _ = self.git("update-ref", "refs/heads/main", new_main, cwd=self.origin)
                return subprocess.CompletedProcess(command, 0, "", "")
            handler = signal.getsignal(signal.SIGTERM)
            if not callable(handler):
                self.fail("the checkpoint has no stop handler")
            handler(signal.SIGTERM, None)
            self.fail("the retest continued after SIGTERM")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("merge: stopped", result.stdout)
        self.assertEqual(len(tested), 2)
        self.assertNotEqual(tested[0], tested[1])
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)

    def gate_words(self, checkpoint: str, *arguments: str,
                   red: bool = False) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        """Run the checkpoint with a gate.py merge test, and return the gate words of each submitted gate."""
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        gates: list[list[str]] = []

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            gates.append(command[command.index("--") + 1:])
            if red and "--module" not in command:
                return subprocess.CompletedProcess(command, 1, "--- lib/test_fixture.py exit=1 ---\n", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            return self.run_checkpoint(checkpoint, *arguments).process, gates

    def test_outside_daily_limit_words_reach_each_gate_command(self) -> None:
        """The first gate, its rerun and the base check take nate's words (List 1095)."""
        words = "nate: linus merge runs may break the cap"
        result, gates = self.gate_words(self.checkpoint(), OUTSIDE_DAILY_LIMIT_FLAG, words, red=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        gate = ["python3", "scripts/production/gate.py", "--checkout", "{tree}", "--tests-only",
                OUTSIDE_DAILY_LIMIT_FLAG, words]
        self.assertEqual(gates, [gate, gate, [*gate, "--module", "lib/test_fixture.py"]])
        for command in gates:
            self.assertEqual(command_daily_limit(command), OutsideDailyLimit(words))

    def test_a_run_without_outside_daily_limit_keeps_its_gate_words(self) -> None:
        result, gates = self.gate_words(self.checkpoint())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(gates, [["python3", "scripts/production/gate.py", "--checkout", "{tree}", "--tests-only"]])
        self.assertEqual(command_daily_limit(gates[0]), COUNTED_IN_DAILY_LIMIT)

    def test_outside_daily_limit_refuses_merge_tests_without_gate_before_the_merge(self) -> None:
        sha = self.checkpoint()
        for line, detail in (("- **Merge tests:** `checkpoint-test`", "Merge tests entry `checkpoint-test` is not gate.py"),
                             ("- **Merge tests:** —", "this production has none")):
            with self.subTest(line=line):
                self.production_doc(merge_tests_line=line)
                result = self.run_checkpoint(sha, OUTSIDE_DAILY_LIMIT_FLAG, "nate: linus merge runs may break the cap")
                self.assertEqual(result.process.returncode, 1)
                self.assert_stopped_before_merge(result, "failed", detail)

    def test_merge_tests_that_are_not_commands_are_refused_by_name_before_the_merge(self) -> None:
        """cargo-liner wrote packages and a crate directory where the line wants commands."""
        (self.checkout / "crates/tui_pane").mkdir(parents=True)
        sha = self.checkpoint()
        for entry, detail in (("crates/tui_pane", "crates/tui_pane is neither on PATH"),
                              ("tui-pane-package", "tui-pane-package is neither on PATH"),
                              ("checkpoint-executable-that-does-not-exist", "does-not-exist is neither on PATH"),
                              ("$MERGE_TEST_UNSET/bin/tool --all", "names $MERGE_TEST_UNSET, which is not set")):
            with self.subTest(entry=entry):
                self.production_doc(merge_tests_line=f"- **Merge tests:** `checkpoint-test`, `{entry}`")
                result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 1)
                self.assert_stopped_before_merge(result, "failed", f"Merge tests entry `{entry}`")
                self.assertIn(detail, result.process.stdout)
    def test_merge_tests_expand_home_and_variables(self) -> None:
        """The commands run with no shell, so ~ and $VAR are expanded before they run."""
        tools = Path(self.env["HOME"]) / "tools"
        tools.mkdir()
        self.executable(tools / "merge-tool", STUB)
        self.env["MERGE_TEST_DIR"] = "scripts/buildlog"
        self.production_doc(merge_tests_line="- **Merge tests:** `~/tools/merge-tool $MERGE_TEST_DIR`, "
                                             + "`$HOME/tools/merge-tool ${MERGE_TEST_DIR}/one ~/two`")
        sha = self.checkpoint()
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertEqual(self.events("merge-tool"),
                         [["scripts/buildlog"], ["scripts/buildlog/one", str(tools.parent / "two")]])
    def test_merge_tests_field_is_required_but_dash_runs_no_merge_test(self) -> None:
        sha = self.checkpoint()
        self.production_doc(merge_tests_line=None)
        absent = self.run_checkpoint(sha)
        self.assertEqual(absent.process.returncode, 1)
        self.assertIn("input: failed", absent.process.stdout)
        self.assertIn("production doc lacks Merge tests", absent.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), absent.before)
        self.production_doc(merge_tests_line="- **Merge tests:** —")
        empty = self.run_checkpoint(sha)
        self.assertEqual(empty.process.returncode, 0, empty.process.stderr + empty.process.stdout)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertIn("test: ok — 0 commands", empty.process.stdout)
    def test_later_phase_uses_last_unit_checkpoint_for_ancestry(self) -> None:
        first_sha = self.checkpoint()
        first = self.run_checkpoint(first_sha)
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        self.assertIn(f"({first_sha[:7]})", self.git("log", "-1", "--format=%s"))
        next_sha = self.checkpoint(content="phase three\n")
        later = self.run_checkpoint(next_sha, phase="3")
        self.assertEqual(later.process.returncode, 0, later.process.stderr + later.process.stdout)
        self.assertIn("ancestry: ok", later.process.stdout)
    def test_code_checkpoint_requires_review_trial_before_merge(self) -> None:
        sha = self.checkpoint()
        result = self.run_checkpoint(sha, review=False)
        self.assertIn("failed", result.process.stdout)
        self.assertIn("--review-trial", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.events("checkpoint-test"), [])
    def test_alternate_review_trial_is_refused_and_canonical_numbers_reach_record(self) -> None:
        sha = self.checkpoint()
        alternate = self.run_checkpoint(sha, trial="review trial: UX 2, code 3, review 14 min, UX check 4 min, UX repair 1 min")
        self.assertEqual(alternate.process.returncode, 1)
        self.assert_stopped_before_merge(alternate, "failed", "review trial: ux <N> findings")
        self.assertIn("input: failed", alternate.process.stdout)
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        review = self.events("review_regime.py")
        self.assertEqual(len(review), 1)
        self.assertIn("--checkpoint", review[0])
        self.assertEqual(review[0][review[0].index("--checkpoint") + 1], sha)
        for flag, value in (("--ux-findings", "2"), ("--code-findings", "3"),
                            ("--review-minutes", "14"), ("--ux-check-minutes", "4"),
                            ("--ux-repair-minutes", "1")):
            self.assertEqual(review[0][review[0].index(flag) + 1], value)
        self.assertNotIn("--note", review[0])

    def test_a_checkpoint_merge_adds_a_review_row_beside_an_older_row(self) -> None:
        self.env["MERGE_CHECKPOINT_REVIEW_REGIME"] = str(Path(__file__).with_name("review_regime.py"))
        ledger = Path(self.env["HOME"]) / ".claude/data/review_regime.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        old = {"unit": "alpha", "plan": "docs/plans/alpha.md", "phase": "2", "regime": "after",
               "started": STARTED, "merged": STARTED, "holds": 0, "merge_defects": 0}
        before = json.dumps(old) + "\n"
        _ = ledger.write_text(before)

        sha = self.checkpoint()
        result = self.run_checkpoint(sha)

        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn("record: ok — review ledger and production log updated\n", result.process.stdout)
        saved = ledger.read_text()
        self.assertTrue(saved.startswith(before))
        added = cast(dict[str, object], json.loads(saved[len(before):]))
        self.assertEqual(added["checkpoint"], sha)

    def test_a_failed_repair_review_add_keeps_the_first_log_until_a_retry_succeeds(self) -> None:
        first = self.run_checkpoint(self.checkpoint())
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        first_log = self.log.read_bytes()
        sha = self.checkpoint(content="alpha repair\n",
                              subject="repair alpha\n\nChange-Review: none — repair fixture")
        failure = self.state / "fail-review_regime.py"
        failure.touch()

        failed = self.run_checkpoint(sha)
        self.assertEqual(failed.process.returncode, 1, failed.process.stdout + failed.process.stderr)
        self.assertIn("record: failed", failed.process.stdout)
        self.assertNotIn("record: ok", failed.process.stdout)
        self.assertEqual(self.log.read_bytes(), first_log)
        pushed = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        self.assertNotEqual(pushed, failed.before)
        self.assertEqual(len(self.events("review_regime.py")), 2)

        failure.unlink()
        resumed = self.run_checkpoint(sha)
        self.assertEqual(resumed.process.returncode, 0, resumed.process.stderr + resumed.process.stdout)
        self.assertIn("record: ok — review ledger and production log updated\n", resumed.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), pushed)
        self.assertEqual(len(self.events("review_regime.py")), 3)
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], first_log.decode().strip())
        self.assertIn(f"alpha phase 2 ({sha}) merged as {pushed}; ", lines[1])


@final
class TestPassedTests(unittest.TestCase):
    VENV = "venv .venv subdirectory not found in venv path /checkout.\n"

    def judge(self, status: int, stdout: str, stderr: str = "") -> bool:
        result = subprocess.CompletedProcess(["basedpyright"], status, stdout, stderr)
        return checkpoint_gate.test_passed(result)

    def test_clean_basedpyright_requires_status_zero(self) -> None:
        self.assertTrue(self.judge(0, "0 errors, 0 warnings, 0 notes\n", self.VENV))
        self.assertFalse(self.judge(3, "0 errors, 0 warnings, 0 notes\n", self.VENV))

    def test_basedpyright_with_errors_fails(self) -> None:
        self.assertFalse(self.judge(1, "/checkout/a.py:1:1 - error: x\n2 errors, 0 warnings, 0 notes\n", self.VENV))
        self.assertFalse(self.judge(3, "2 errors, 0 warnings, 0 notes\n", self.VENV))

    def test_other_commands_pass_only_on_status_zero(self) -> None:
        result = subprocess.CompletedProcess(["python3"], 3, "0 errors, 0 warnings, 0 notes\n", "")
        self.assertFalse(checkpoint_gate.test_passed(result))
        self.assertTrue(checkpoint_gate.test_passed(subprocess.CompletedProcess(["python3"], 0, "", "")))


_GATE_SCOPE_CALLER = """import subprocess, sys
sys.path.insert(0, sys.argv[1])
from scripts.production import merge_checkpoint
merge_checkpoint.GATE_SLICE = sys.argv[2]
sleep = [sys.executable, "-c", "import time; time.sleep(600)"]
quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
scope = merge_checkpoint.gate_scope("a" * 40)
gate = subprocess.Popen([*scope.prefix, *sleep], start_new_session=True, **quiet)
held = subprocess.Popen(sleep, start_new_session=True, **quiet)
print(gate.pid, held.pid, scope.unit, flush=True)
"""


def private_slice_name() -> str:
    """Name a private test slice after the test process that owns it."""
    return f"bumpgatetest_{os.getpid()}_{time.monotonic_ns()}.slice"


def private_scope_name() -> str:
    return f"bump-gate-caller-{os.getpid()}-{time.monotonic_ns()}.scope"


@final
@unittest.skipUnless(sys.platform == "linux", "gate scopes use the systemd user manager")
class GateScopeTests(unittest.TestCase):
    def test_a_stop_of_the_caller_scope_leaves_the_bump_gate_running(self) -> None:
        private = private_slice_name()
        caller = private_scope_name()
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", private], capture_output=True, check=False)
        environment = {key: value for key, value in os.environ.items() if key != "BUILDLOG_SCOPE"}
        started = subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--slice={private}", f"--unit={caller}",
             "--", sys.executable, "-c", _GATE_SCOPE_CALLER, str(Path(__file__).resolve().parents[2]), private],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=True, env=environment)
        gate_text, held_text, unit = started.stdout.split()

        _ = subprocess.run(["systemctl", "--user", "stop", caller], capture_output=True, timeout=60, check=True)

        # List 2778: the stop returns once the scope is empty. The ended held process can still be a zombie
        # until its new parent reaps it, so its /proc entry can remain for a short time.
        self.assertIsInstance(process_start.process_start(int(held_text)), (process_start.Gone, process_start.Zombie))
        self.assertIn(f"/{private}/{unit}", Path(f"/proc/{gate_text}/cgroup").read_text())


@final
class GateScopeEnvironmentTests(unittest.TestCase):
    # linus Dec 11 (List 2467): the bump gate in its own scope kept the run slice of the merge run, and the AWS gate
    # controller refused it with "the caller is outside its run slice".
    def test_a_gate_in_its_own_scope_drops_the_run_slice(self) -> None:
        scope = merge_checkpoint.GateScope("bump-gate-x.scope", ("systemd-run",))
        environment = scope.environment({process_stop.DETACHED_SLICE_ENV: "builds-detached-r1.slice", "KEEP": "1"})
        self.assertEqual(environment, {"KEEP": "1"})

    def test_a_gate_without_its_own_scope_keeps_the_run_slice(self) -> None:
        environment = {process_stop.DETACHED_SLICE_ENV: "builds-detached-r1.slice"}
        self.assertEqual(merge_checkpoint.GateScope("", ()).environment(environment), environment)


@final
class MacPromotionPathTests(unittest.TestCase):
    def remote_command(self, promote_line: str) -> str:
        promotion = production_doc.promotion_from_doc([f"- **Promote:** {promote_line}"])
        assert isinstance(promotion, production_doc.PromoteTo)
        assert isinstance(promotion.mac, production_doc.MacCheckout)
        return main_publish.mac_pull_command(promotion.mac.path, Path("/home/natepiano/.claude"))

    def test_tilde_mac_path_is_expanded_by_the_mac_shell(self) -> None:
        remote = self.remote_command("mac `~/.claude`")
        self.assertTrue(remote.startswith(f'cd "$HOME"/.claude && {MAC_RECOVERY} && tip=$(git ls-remote'), remote)
        self.assertNotIn(str(Path.home()) + "/.claude &&", remote)

    def test_absolute_mac_path_is_kept(self) -> None:
        remote = self.remote_command("/home/natepiano/.claude, mac /Users/someone/my repo")
        self.assertTrue(remote.startswith(f"cd '/Users/someone/my repo' && {MAC_RECOVERY} && tip=$(git ls-remote"), remote)

    def test_queued_mac_pull_requires_a_complete_receipt(self) -> None:
        for output, expected in (("rc=0junk\n", main_publish.MacPullFailed),
                                 ("rc=0", main_publish.MacPullFailed),
                                 ("rc=0\nmore output\n", main_publish.MacPullFailed),
                                 ("rc=0\n", main_publish.MacPulled)):
            with self.subTest(output=output), mock.patch.object(
                    main_publish, "ssh", return_value=subprocess.CompletedProcess(["ssh"], 0, output, "")):
                self.assertIsInstance(main_publish.run_mac_pull("fixture pull", ssh_program="ssh"), expected)



@final
class PublicationFailureTests(unittest.TestCase):
    """astra round 4 P1-1, P1-6 and P1-7 (List 2467 rule 1): a tool failure never lets a merge run finish."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.reports: list[tuple[str, str]] = []

    @override
    def setUp(self) -> None:
        self.reports.clear()
        def record(_step: str, state: str, text: str) -> None:
            self.reports.append((state, text))

        _ = self.enterContext(mock.patch.object(step_report, "report", side_effect=record))

    def publish_without_a_resolved_list(self, doc_text: str) -> int:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        doc = folder / "production.md"
        _ = doc.write_text(doc_text, encoding="utf-8")
        pair = change_review.RequiredPair(source="a" * 40, item="L3")
        with (mock.patch.object(merge_checkpoint, "_publication_list", return_value=iter(())),
              mock.patch.object(change_review, "merge_required_pairs", return_value=(pair,)),
              mock.patch.object(sys, "stdin", new=mock.Mock(read=mock.Mock(return_value="")))):
            return merge_checkpoint._publish_review_command(  # pyright: ignore[reportPrivateUsage]
                [str(folder), str(doc), "production", "--require-merge", "b" * 40])

    def test_a_run_with_items_and_a_list_that_does_not_resolve_fails(self) -> None:
        status = self.publish_without_a_resolved_list("- **Change review:** `missing.md` — review list\n")
        self.assertEqual(status, 1, self.reports)
        self.assertIn("failed", [state for state, _ in self.reports])

    def test_a_production_without_a_change_review_line_needs_no_entries(self) -> None:
        self.assertEqual(self.publish_without_a_resolved_list("# Production\n"), 0, self.reports)

    def test_an_unconfirmed_list_write_fails_the_run(self) -> None:
        unconfirmed = change_review.ReviewListDurabilityUnconfirmed(Path("/list.md"), [], OSError("sync failed"))
        with mock.patch.object(change_review, "list_ready_rows", side_effect=unconfirmed):
            written = merge_checkpoint._write_publication_changes(  # pyright: ignore[reportPrivateUsage]
                Path("/repo"), Path("/production.md"), "production", Path("/list.md"), True, None,
                change_review.UNKNOWN_PRODUCER)
        self.assertFalse(written)
        self.assertIn("failed", [state for state, _ in self.reports])

    def test_unreadable_live_files_hold_the_group(self) -> None:
        from scripts.lib import main_sync

        with (mock.patch.object(main_sync, "live_file_conflicts",
                                side_effect=production_doc.ProductionPathsError("document unreadable")),
              self.assertRaises(checkpoint_gate.Stop) as stop):
            merge_checkpoint.require_live_files_clear(Path("/checkout"), "c" * 40, "merge")
        self.assertFalse(merge_checkpoint._row_refusal(stop.exception))  # pyright: ignore[reportPrivateUsage]

if __name__ == "__main__":
    _ = unittest.main()
