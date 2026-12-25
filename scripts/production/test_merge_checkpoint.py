"""Exercise checkpoint merges against disposable repositories and command stubs."""
from __future__ import annotations

from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.production import checkpoint_gate, gate
from scripts.agents import remote
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import (
    fixture_runtime_id, isolated_staff_file, unit_membership, recorded_showrunner,
)
from scripts.production import staff
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import replace
from unittest import mock
from pathlib import Path
from typing import cast, final, override
from zoneinfo import ZoneInfo
from scripts.build_queue import admission_client, admission_protocol, admission_records, ci_cargo_front, placement
from scripts.copies import copies
from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission
from scripts.production import delivery_store, land_queue, merge_bisect, merge_checkpoint
from scripts.berth import work_name
from scripts.direct import phase_reservation, recorder_state
from scripts.worktree import finished_worktrees, worktree_records, worktrees
from scripts.production import showrunners
from scripts.production import change_review, production_doc
from scripts.lib import build_folders_test_support, finished_output, removal_guard
from scripts.lib import (
    build_folders, conf_fixture, main_publish, output_sweep_request, process_start, process_stop, session_folder,
    step_report,
)
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.merge_checkpoint_test_support import STARTED, TRIAL
from scripts.production.checkpoint_merge_test_support import CheckpointMergeFixture
from scripts.production.checkpoint_run_test_support import MergeCheckpointBatchFixture, set_up_checkpoint_merge


def setUpModule() -> None:
    set_up_checkpoint_merge()


MAC_RECOVERY = ("{ [ ! -f scripts/lib/waiting_rows.py ] || "
                + "scripts/lib/py scripts/lib/waiting_rows.py fast-forward HEAD; }")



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

    def test_every_command_of_a_merge_test_marks_its_queued_steps(self) -> None:
        # A plain cargo or unittest command is a merge test too: its queued steps go first (List 2714).
        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            folder = Path(temporary).resolve()
            production = production_doc.ProductionDocument(folder / "production.md", "fixture", "merge", folder,
                folder / "production.log", ZoneInfo("UTC"))
            commands = (("cargo", "nextest", "run"), ("scripts/lib/py", "-m", "unittest", "scripts.fixture"))
            result = subprocess.CompletedProcess(commands[0], 0, "", "")
            with mock.patch.object(subprocess, "run", return_value=result) as run:
                _ = merge_checkpoint.run_checkpoint_tests(production, (), commands, frozenset(), frozenset(),
                    folder / "test.log", "fixture-tip", "fixture-base", checkpoint="fixture-tip",
                    base_tip="")
            self.assertEqual([cast(list[str], call.args[0]) for call in run.call_args_list], [list(command) for command in commands])
            for call in run.call_args_list:
                self.assertEqual(cast(dict[str, str], call.kwargs["env"])[placement.MERGE_TEST_RUN_ENV], "1")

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
                return (mock.Mock(result=merge_bisect.Passed(), retried=(), confirmed=()),)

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
class OriginFetchTests(MergeCheckpointBatchFixture):
    def rename_topic(self) -> str:
        tip = self.git("rev-parse", "HEAD", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:refs/heads/topic", cwd=self.other)
        _ = self.git("branch", "-m", "topic", "topic/rework", cwd=self.origin)
        return tip

    def test_fetch_after_rename_keeps_unrelated_tracking_refs(self) -> None:
        tip = self.rename_topic()
        _ = self.git("update-ref", "refs/remotes/origin/retained", tip, cwd=self.other)
        _ = self.git("config", "fetch.prune", "true")
        fetched = merge_checkpoint.fetch_origin_heads(self.checkout, "--verbose")
        self.assertIn("refs/remotes/origin/topic/rework", fetched)
        for tree in (self.checkout, self.other):
            self.assertEqual(self.git("rev-parse", "origin/topic/rework", cwd=tree), tip)
            self.assertEqual(self.git("rev-parse", "origin/retained", cwd=tree), tip)

    def resolve(self, revision: str) -> str:
        batch = self.root / "batch.txt"
        _ = batch.write_text(self.batch_line("alpha", "2", revision))
        with mock.patch.dict(os.environ, self.env, clear=True):
            requests = merge_checkpoint.batch_requests(batch, "example", "")
            with mock.patch.object(merge_checkpoint, "git", wraps=merge_checkpoint.git) as commands:
                resolved = merge_checkpoint.resolve_batch_checkpoints(requests)
        network = [call.args[1] for call in commands.call_args_list if call.args[1] in ("fetch", "ls-remote")]
        self.assertEqual(network, ["fetch"])
        return resolved[0].commit

    def test_a_finished_group_member_needs_no_staff_row(self) -> None:
        # List 5994: the unit pugsley retired after its row merged, and its open group could not continue.
        merged = self.git("rev-parse", "HEAD")
        batch = self.root / "batch.txt"
        line = self.batch_line("departed", "2", merged)
        _ = batch.write_text(line)
        with mock.patch.dict(os.environ, self.env, clear=True):
            with self.assertRaisesRegex(staff.StaffUnreadable, "departed: no unique staff entry"):
                _ = merge_checkpoint.batch_requests(batch, "example", "")
            requests = merge_checkpoint.batch_requests(batch, "example", "", finished=(line.strip(),))
            request, = merge_checkpoint.resolve_batch_checkpoints(requests)
        self.assertEqual((request.unit.name, request.phase, request.commit), ("departed", "2", merged))

    def test_narrow_fetch_updates_the_named_unit_ref(self) -> None:
        old = self.git("rev-parse", "origin/alpha-branch")
        _ = self.git("config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
        tip = self.checkpoint()
        self.assertEqual(self.git("rev-parse", "origin/alpha-branch"), old)
        self.assertEqual(self.resolve("origin/alpha-branch"), tip)
        self.assertEqual(self.git("rev-parse", "origin/alpha-branch", cwd=self.other), tip)

    def test_cached_phase_ref_ignores_an_unrelated_rename(self) -> None:
        old = self.rename_topic()
        _ = self.git("update-ref", "refs/remotes/origin/alpha-phase", old)
        tip = self.checkpoint(push=False)
        _ = self.git("push", str(self.origin), "HEAD:refs/heads/alpha-phase", cwd=self.unit)
        self.assertEqual(self.resolve("refs/remotes/origin/alpha-phase"), tip)
        self.assertEqual(self.git("rev-parse", "origin/topic", cwd=self.other), old)

    def test_stopped_batch_recognizes_its_merge_after_branch_rename(self) -> None:
        commit = self.checkpoint()
        line = self.batch_line("alpha", "2", commit)
        stopped = self.interrupt_batch(line)
        _ = self.git("branch", "-m", "production", "renamed", cwd=self.origin)
        _ = self.git("branch", "-m", "production", "renamed")
        _ = self.doc.write_text(self.doc.read_text().replace("`production`", "`renamed`"))
        result = self.land_batch([line])
        self.assertIn(f"batch: restart — no test run ended green on {stopped}", result.stdout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "renamed^2", cwd=self.origin), commit)
        self.assertEqual(self.events("checkpoint-test"), [[], []])


class MergeCheckpointTests(CheckpointMergeFixture):
    def test_outside_plan_uses_the_repository_plan_folder_for_closing_commits(self) -> None:
        plan = self.root / "outside.md"
        _ = plan.write_text("# Outside plan\n")
        config = self.unit / ".unit.toml"
        _ = config.write_text(config.read_text().replace("docs/plans/alpha.md", str(plan)))
        for kind, subject in (("shrink", "shrink(example): phase 2 — Example"),
                              ("as-built", "docs(example): as-built")):
            with self.subTest(kind=kind):
                sha = self.checkpoint("docs/plans/example.md", subject + "\n", subject=subject)
                args = merge_checkpoint.checkpoint_parser().parse_args([
                    "--production", "example", "alpha", "2", sha, "--started", STARTED, "--" + kind])
                with mock.patch.dict(os.environ, self.env, clear=True):
                    request = merge_checkpoint.request_from(args)
                    self.assertEqual(request.unit.plan, plan)
                    self.assertEqual(merge_checkpoint.checkpoint_plan(request), Path("docs/plans/example.md"))
                    merge_checkpoint.check_closing_scope(request, ("docs/plans/example.md",))

    def test_urgent_places_a_gate_while_the_parent_keeps_the_copy_lease(self) -> None:
        self.prepare_after_merge_gate(blocked=False)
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
            f"assert os.environ.get({checkpoint_gate.MAIN_GATE_ENV!r}) == '1'",
            "os.fstat(int(os.environ['NUMBERED_COPY_LOCK_FD']))",
            "assert Path(os.environ['BUILDLOG_PLACEMENT_FILE']).is_file()",
            f"Path({str(launched)!r}).write_bytes(subprocess.check_output(['git', 'rev-parse', 'HEAD']))",
        )))
        result = self.run_checkpoint(checkpoint, "--tests-after-merge")
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        record = self.wait_urgent_result(tip)
        self.assertEqual(record["result"], "green", record)
        self.assertEqual(launched.read_text().strip(), tip)

    def test_legacy_git_push_to_main_submits_one_sweep(self) -> None:
        _ = self.git("commit", "--allow-empty", "-m", "Publish the tested checkpoint",
                     "-m", "Change-Review: none — fixture publication", cwd=self.promote)
        tip = self.git("rev-parse", "HEAD", cwd=self.promote)
        old_main = self.git("rev-parse", "main", cwd=self.origin)
        production = production_doc.ProductionDocument(
            self.doc, "example", "main", self.promote, self.doc, ZoneInfo("UTC"))
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(output_sweep_request, "submit_merged_worktree_sweep") as submit):
            self.assertEqual(merge_checkpoint.push_git(production, tip), tip)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        submit.assert_called_once_with(self.promote, output_sweep_request.MergedCommits(old_main, tip))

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

    def test_failed_release_keeps_the_checkout_and_phase_state(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, merged = self._saved_item_merge()
            run = self.root / "run"
            directory = phase_reservation.phase_directory(run, request.phase)
            _ = phase_reservation.enroll(directory, request.phase, "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
            _ = (directory / work_name.WORK_NAME_FILE).write_text("fixture-key")
            held = phase_reservation.Acquisition("r1", "c1", request.commit)
            self.assertTrue(phase_reservation.record_active(directory, held))
            phase_reservation.committed(directory, request.commit)
            state = (directory / phase_reservation.STATE_FILE).read_bytes()
            with (mock.patch.object(merge_checkpoint, "_checkpoint_work",
                                    return_value=phase_reservation.CheckpointWork(run, request.phase)),
                  mock.patch.object(phase_reservation, "_lifecycle", return_value={"status": "active"}),
                  mock.patch.object(phase_reservation, "session_reservation", return_value=("r1", "c1")),
                  mock.patch.object(phase_reservation, "_berth", return_value={"message": "ledger busy"}),
                  mock.patch.object(merge_checkpoint, "record") as record,
                  mock.patch.object(merge_checkpoint, "end_phase_scratch") as end,
                  self.assertRaises(checkpoint_gate.Stop) as stopped):
                merge_checkpoint.finish_checkpoint(request, merged, "green")
            self.assertIn("ledger busy", stopped.exception.detail)
            record.assert_not_called()
            end.assert_not_called()
            self.assertTrue(self.unit.is_dir())
            self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), state)
            self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def test_the_last_checkpoint_of_a_phase_releases_its_reservation(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, merged = self._saved_item_merge()
            first = request.commit
            run = self.root / "run"
            directory = phase_reservation.phase_directory(run, request.phase)
            _ = phase_reservation.enroll(directory, request.phase, "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
            _ = (directory / work_name.WORK_NAME_FILE).write_text("fixture-key")
            self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", first)))
            commits: list[str] = []
            for name in ("second", "third"):
                self.write(self.unit, f"src/{name}.txt", f"{name} work\n")
                _ = self.git("add", f"src/{name}.txt", cwd=self.unit)
                _ = self.git("commit", "-m", f"{name} work", cwd=self.unit)
                commits.append(self.git("rev-parse", "HEAD", cwd=self.unit))
            second, third = commits
            _ = self.git("reset", "-q", "--hard", second, cwd=self.unit)
            other = self.git("commit-tree", f"{first}^{{tree}}", "-p", f"{first}^", "-m", "other line", cwd=self.unit)
            phase_reservation.committed(directory, second)
            state = (directory / phase_reservation.STATE_FILE).read_bytes()
            marker = directory / phase_reservation.RELEASED_FILE
            lifecycle: dict[str, object] = {"status": "active"}

            def read_lifecycle(*_arguments: object) -> dict[str, object]:
                return dict(lifecycle)

            def release(*_arguments: object, **_options: object) -> dict[str, object]:
                lifecycle.update(status="released_after_checkpoint", protected_tip=second)
                return {}

            with (mock.patch.object(merge_checkpoint, "_checkpoint_work",
                                    return_value=phase_reservation.CheckpointWork(run, request.phase)),
                  mock.patch.object(phase_reservation, "_lifecycle", side_effect=read_lifecycle),
                  mock.patch.object(phase_reservation, "session_reservation", return_value=("r1", "c1")),
                  mock.patch.object(phase_reservation, "_berth", side_effect=release) as berth,
                  mock.patch.object(merge_checkpoint, "record") as record,
                  mock.patch.object(merge_checkpoint, "record_land"),
                  mock.patch.object(merge_checkpoint, "end_phase_scratch")):
                for attempt in (1, 2):
                    with self.subTest(attempt=attempt):
                        merge_checkpoint.finish_checkpoint(request, merged, "green")
                        self.assertEqual(record.call_count, attempt)
                        self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), state)
                        self.assertFalse(marker.exists())
                        berth.assert_not_called()
                for name, commit, status in (("later commit", third, "active"), ("other line", other, "active"),
                                             ("inactive reservation", first, "released_without_checkpoint")):
                    with self.subTest(refused=name):
                        lifecycle["status"] = status
                        with self.assertRaisesRegex(checkpoint_gate.Stop, "different checkpoint"):
                            merge_checkpoint.finish_checkpoint(request._replace(commit=commit), merged, "green")
                        self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), state)
                        self.assertFalse(marker.exists())
                        berth.assert_not_called()
                lifecycle["status"] = "active"
                merge_checkpoint.finish_checkpoint(request._replace(commit=second), second, "green")
                berth.assert_called_once()
                self.assertEqual(marker.read_text().strip(), second)
                self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def _pending_release(self, request: merge_checkpoint.MergeRequest, checkpoint: str) -> tuple[Path, Path]:
        """Save a pending release at this checkpoint. Return the run folder and the phase folder."""
        run = self.root / "run"
        directory = phase_reservation.phase_directory(run, request.phase)
        _ = phase_reservation.enroll(directory, request.phase, "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
        _ = (directory / work_name.WORK_NAME_FILE).write_text("fixture-key")
        self.assertTrue(phase_reservation.record_active(
            directory, phase_reservation.Acquisition("r1", "c1", request.commit)))
        phase_reservation.committed(directory, checkpoint)
        return run, directory

    def test_a_checkout_with_later_commits_keeps_the_reservation_and_completes_the_row(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, merged = self._saved_item_merge()
            run, directory = self._pending_release(request, request.commit)
            before = (directory / phase_reservation.STATE_FILE).read_bytes()
            self.write(self.unit, "src/later.txt", "later work\n")
            _ = self.git("add", "src/later.txt", cwd=self.unit)
            _ = self.git("commit", "-m", "later work", cwd=self.unit)
            later = self.git("rev-parse", "HEAD", cwd=self.unit)
            with (mock.patch.object(merge_checkpoint, "_checkpoint_work",
                                    return_value=phase_reservation.CheckpointWork(run, request.phase)),
                  mock.patch.object(phase_reservation, "_lifecycle") as lifecycle,
                  mock.patch.object(phase_reservation, "session_reservation", return_value=("r1", "c1")),
                  mock.patch.object(phase_reservation, "_berth") as berth,
                  mock.patch.object(checkpoint_gate, "report") as report,
                  mock.patch.object(merge_checkpoint, "record") as record,
                  mock.patch.object(merge_checkpoint, "record_land"),
                  mock.patch.object(merge_checkpoint, "end_phase_scratch")):
                for status, place, verbs in (("active", f"{self.unit} is at {later}", ["release-checkpoint"]),
                                             ("outstanding", f"Berth protects {later}", ["release", "release-checkpoint"])):
                    with self.subTest(status=status):
                        record.reset_mock()
                        report.reset_mock()
                        lifecycle.return_value = {"status": status, "protected_tip": later if status == "outstanding" else ""}
                        merge_checkpoint.finish_checkpoint(request, merged, "green")
                        record.assert_called_once()
                        report.assert_called_once()
                        step, state, line = cast(tuple[str, str, str], report.call_args.args)
                        self.assertEqual((step, state), ("record", "warning"))
                        for part in (f"reservation r1 of phase {request.phase} stays {status}: {place}", "while its run is open",
                                     f"The merge of the next checkpoint of phase {request.phase} releases it"):
                            self.assertIn(part, line)
                        self.assertEqual([shlex.split(command)[2] for command in line.split("`")[1::2]], verbs)
                lifecycle.return_value = {"status": "active"}
                _ = self.git("reset", "-q", "--hard", f"{request.commit}^", cwd=self.unit)
                with self.assertRaisesRegex(checkpoint_gate.Stop, "does not contain the checkpoint"):
                    merge_checkpoint.finish_checkpoint(request, merged, "green")
                (directory / phase_reservation.WORKTREE_FILE).unlink()
                assert request.staff_record is not None
                owner = request.staff_record.by_id(request.unit.staff_id)
                assert owner is not None
                homeless = staff.StaffSnapshot(rows=(replace(owner, worktree=staff.WorktreeUnfilled()),))
                report.reset_mock()
                merge_checkpoint.finish_checkpoint(request._replace(staff_record=homeless), merged, "green")
                report.assert_called_once()
                self.assertIn(f"reservation r1 of phase {request.phase} stays held: the phase has no checkout",
                              cast(tuple[str, str, str], report.call_args.args)[2])
                # The target proof can read the board. No call makes a release.
                self.assertNotIn("release", [cast(str, call.args[1]) for call in berth.call_args_list])
            self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), before)
            self.assertFalse((directory / phase_reservation.RELEASED_FILE).exists())

    def test_an_earlier_checkpoint_completes_its_row_when_berth_protects_the_later_one(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, merged = self._saved_item_merge()
            later = self.git("commit-tree", f"{request.commit}^{{tree}}", "-p", request.commit, "-m", "later work", cwd=self.unit)
            further = self.git("commit-tree", f"{later}^{{tree}}", "-p", later, "-m", "further work", cwd=self.unit)
            run, directory = self._pending_release(request, later)
            before = (directory / phase_reservation.STATE_FILE).read_bytes()
            work = phase_reservation.CheckpointWork(run, request.phase)
            for status, tip in (("outstanding", later), ("released_after_checkpoint", later), ("outstanding", further)):
                with (self.subTest(status=status, tip=tip),
                      mock.patch.object(merge_checkpoint, "_checkpoint_work", return_value=work),
                      mock.patch.object(phase_reservation, "_lifecycle", return_value={"status": status, "protected_tip": tip}),
                      mock.patch.object(phase_reservation, "_berth") as berth,
                      mock.patch.object(checkpoint_gate, "report") as report,
                      mock.patch.object(merge_checkpoint, "record") as record,
                      mock.patch.object(merge_checkpoint, "record_land"),
                      mock.patch.object(merge_checkpoint, "end_phase_scratch")):
                    merge_checkpoint.finish_checkpoint(request, merged, "green")
                    record.assert_called_once()
                    report.assert_not_called()
                    berth.assert_not_called()
                    self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), before)
                    assert request.staff_record is not None
                    owner = request.staff_record.by_id(request.unit.staff_id)
                    assert owner is not None
                    release = phase_reservation.release_bound_checkpoint(owner, request.phase, request.commit, merged, work=work)
                    self.assertIs(release.state, phase_reservation.BoundReleaseState.NOTHING_TO_RELEASE)
                    self.assertEqual(release.detail, f"reservation r1 belongs to the later checkpoint {later}, which contains "
                                     + f"{request.commit}; Berth reports {status}")

    def test_a_failed_berth_read_stops_the_release_with_its_reason(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, merged = self._saved_item_merge()
            run, directory = self._pending_release(request, request.commit)
            before = (directory / phase_reservation.STATE_FILE).read_bytes()
            with (mock.patch.object(merge_checkpoint, "_checkpoint_work",
                                    return_value=phase_reservation.CheckpointWork(run, request.phase)),
                  mock.patch.object(phase_reservation, "_berth", return_value={"message": "timed out after 90 seconds"}),
                  mock.patch.object(merge_checkpoint, "record") as record,
                  mock.patch.object(merge_checkpoint, "record_land"),
                  mock.patch.object(merge_checkpoint, "end_phase_scratch")):
                with self.assertRaisesRegex(checkpoint_gate.Stop, "cannot read reservation r1: timed out after 90 seconds"):
                    merge_checkpoint.finish_checkpoint(request, merged, "green")
                record.assert_not_called()
                self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), before)
                # The phase's own repository gives the proof when its checkout is gone.
                _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.root / "gone"))
                with mock.patch.object(phase_reservation, "_missing_target_proof", return_value="") as proof:
                    merge_checkpoint.finish_checkpoint(request, merged, "green")
                proof.assert_called_once()
                record.assert_called_once()
            self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), request.commit)

    def test_the_merge_releases_a_record_whose_checkpoint_another_commit_replaced(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, merged = self._saved_item_merge()
            commit = request.commit
            old = self.git("commit-tree", f"{commit}^{{tree}}", "-p", f"{commit}^", "-m", "first try", cwd=self.unit)
            later = self.git("commit-tree", f"{commit}^{{tree}}", "-p", commit, "-m", "later work", cwd=self.unit)
            for case, saved, status, tip, released in (
                    ("held at the merged checkpoint", old, "outstanding", commit, True),
                    ("ended at the merged checkpoint", old, "released_after_checkpoint", commit, True),
                    ("held at the saved checkpoint", old, "outstanding", old, False),
                    ("still active", old, "active", "", False),
                    ("a later checkpoint is saved", later, "outstanding", commit, False)):
                with self.subTest(case=case):
                    run = self.root / case.replace(" ", "-")
                    directory = phase_reservation.phase_directory(run, request.phase)
                    _ = phase_reservation.enroll(directory, request.phase, "board_ready")
                    _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
                    _ = (directory / work_name.WORK_NAME_FILE).write_text("fixture-key")
                    self.assertTrue(phase_reservation.record_active(
                        directory, phase_reservation.Acquisition("r1", "c1", commit)))
                    phase_reservation.committed(directory, saved)
                    state = directory / phase_reservation.STATE_FILE
                    before = state.read_bytes()
                    with (mock.patch.object(merge_checkpoint, "_checkpoint_work",
                                            return_value=phase_reservation.CheckpointWork(run, request.phase)),
                          mock.patch.object(phase_reservation, "_lifecycle",
                                            return_value={"status": status, "protected_tip": tip}),
                          mock.patch.object(phase_reservation, "_berth") as berth,
                          mock.patch.object(merge_checkpoint, "record"),
                          mock.patch.object(merge_checkpoint, "record_land"),
                          mock.patch.object(merge_checkpoint, "end_phase_scratch")):
                        if released:
                            merge_checkpoint.finish_checkpoint(request, merged, "green")
                            self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), commit)
                            self.assertFalse(state.exists())
                        else:
                            with self.assertRaisesRegex(checkpoint_gate.Stop, "different checkpoint"):
                                merge_checkpoint.finish_checkpoint(request, merged, "green")
                            self.assertEqual(state.read_bytes(), before)
                        berth.assert_not_called()

    def test_the_release_uses_the_present_folder_of_the_run(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            request, merged = self._saved_item_merge()
            runs = Path(self.env["UNIT_HISTORY_DIR"]) / "runs"
            runs.mkdir(parents=True, exist_ok=True)
            for case, moved, holders in (("moved", True, ("new",)), ("never moved", False, ("old",)),
                                         ("ended run", True, ("new",)), ("no folder", True, ()),
                                         ("two folders", True, ("new", "copy"))):
                with self.subTest(case=case):
                    sessions = self.root / case.replace(" ", "-")
                    # The old folder stays after a move, without the record of the run.
                    saved = sessions / "old-name/run/run-1" if moved else sessions / "old/unit"
                    (saved / "tmp").mkdir(parents=True)
                    _ = (runs / "run-1.jsonl").write_text(json.dumps({
                        "schema_version": 1, "event_type": "checkpoint", "phase_id": request.phase, "run_id": "run-1",
                        "checkpoint_commit": request.commit, "owner_staff_id": request.unit.staff_id,
                        "session_dir": str(saved)}) + "\n")
                    os.environ[session_folder.ROOT_ENV] = str(sessions)
                    directories: list[Path] = []
                    for holder in holders:
                        run = sessions / holder / "unit"
                        run.mkdir(parents=True, exist_ok=True)
                        names = {recorder_state.WORK_NAMES_KEY: {request.phase: "L5"}}
                        _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({"run_id": "run-1", **names}))
                        if case == "ended run":
                            recorder_state.set_ended_run_aside(run)
                            _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({"run_id": "run-2", **names}))
                        directory = phase_reservation.phase_directory(run, request.phase)
                        self.assertEqual(directory, sessions / holder / "L5")
                        directories.append(directory)
                        _ = phase_reservation.enroll(directory, request.phase, "board_ready")
                        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
                        _ = (directory / work_name.WORK_NAME_FILE).write_text("fixture-key")
                        held = phase_reservation.Acquisition("r1", "c1", request.commit)
                        self.assertTrue(phase_reservation.record_active(directory, held))
                        phase_reservation.committed(directory, request.commit)
                    with (mock.patch.object(phase_reservation, "_lifecycle", side_effect=[
                              {"status": "active"},
                              {"status": "released_after_checkpoint", "protected_tip": request.commit}]),
                          mock.patch.object(phase_reservation, "session_reservation", return_value=("r1", "c1")),
                          mock.patch.object(phase_reservation, "_berth") as berth,
                          mock.patch.object(checkpoint_gate, "report") as report,
                          mock.patch.object(merge_checkpoint, "record") as record,
                          mock.patch.object(merge_checkpoint, "record_land"),
                          mock.patch.object(merge_checkpoint, "end_phase_scratch")):
                        merge_checkpoint.finish_checkpoint(request, merged, "green")
                    record.assert_called_once()
                    if len(holders) == 1:
                        report.assert_not_called()
                        berth.assert_called_once_with(self.unit, "release", "r1", session_key="fixture-key")
                        self.assertEqual((directories[0] / phase_reservation.RELEASED_FILE).read_text().strip(),
                                         request.commit)
                        continue
                    berth.assert_not_called()
                    report.assert_called_once()
                    step, state, line = cast(tuple[str, str, str], report.call_args.args)
                    self.assertEqual((step, state), ("record", "warning"))
                    self.assertIn(f"phase {request.phase}, checkpoint {request.commit[:7]}: reservation "
                                  + ("r1" if holders else "unknown") + " can stay active", line)
                    for folder in (saved, *(sessions / holder / "unit" for holder in holders)):
                        self.assertIn(str(folder), line)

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

    def _joined_row_request(self, *options: str) -> merge_checkpoint.MergeRequest:
        """Put a joined row (L5) and a row that carries it (L6) in the line. Return the request of the second row."""
        fixture_list_items(self.env, 5, 6)
        commits: list[str] = []
        for name, item in (("joined", "L5"), ("own", "L6")):
            self.write(self.unit, f"src/{name}.txt", f"{name} work\n")
            _ = self.git("add", f"src/{name}.txt", cwd=self.unit)
            _ = self.git("commit", "-m", f"{name} work\n\nChange-Review-Item: {item}", cwd=self.unit, fixture_trailer=False)
            commits.append(self.git("rev-parse", "HEAD", cwd=self.unit))
        joined, commit = commits
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        _ = self.git("fetch", "-q", "origin", "alpha-branch")
        line = shlex.join(("alpha", "2", commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", "Delivers the work.", "--list-item", "L6", *options))
        request = merge_checkpoint._batch_request(  # pyright: ignore[reportPrivateUsage]
            line, "test", "example", "")._replace(items=("L5", "L6"))
        production = request.production
        land_queue.line_path().parent.mkdir(parents=True, exist_ok=True)
        _ = land_queue.line_path().write_text(json.dumps([
            {"label": label, "batch": "", "commits": [row], "added": STARTED,
             "destination": production.name, "branch": production.merge_branch}
            for label, row in (("joined row", joined), ("own row", commit))]))
        return request

    def test_the_merge_and_its_records_leave_out_the_items_of_a_joined_row(self) -> None:
        """A joined commit with its own row in the line gives its items to that row, also after the row leaves the line."""
        with mock.patch.dict(os.environ, {**self.env, "GATE_STATE_DIR": str(self.root / "line")}, clear=True):
            request = self._joined_row_request()
            head = merge_checkpoint.merge(request, save_delivery=False)
            _ = land_queue.line_path().write_text("[]")
            merge_checkpoint.record_resumed_merge(request, head)
            records = delivery_store.records_for_merge(head)
        message = self.git("show", "-s", "--format=%B", head)
        self.assertIn("Change-Review-Item: L6", message)
        self.assertNotIn("Change-Review-Item: L5", message)
        self.assertEqual([record.item for record in records], ["L6"])

    def test_a_merge_that_names_no_item_records_only_the_items_of_its_own_work(self) -> None:
        """A search merges with a message that names no item."""
        with mock.patch.dict(os.environ, {**self.env, "GATE_STATE_DIR": str(self.root / "line")}, clear=True):
            request = self._joined_row_request()
            _ = self.git("merge", "-q", "--no-ff", "-m", "Search merge", request.commit, cwd=request.production.checkout)
            head = self.git("rev-parse", "HEAD", cwd=request.production.checkout)
            merge_checkpoint.record_resumed_merge(request, head)
            records = delivery_store.records_for_merge(head)
        self.assertEqual([record.item for record in records], ["L6"])

    def test_an_item_that_a_trailer_of_the_request_names_stays(self) -> None:
        """The own work names only L6. The request also names L5, the item of the joined row."""
        with mock.patch.dict(os.environ, {**self.env, "GATE_STATE_DIR": str(self.root / "line")}, clear=True):
            request = self._joined_row_request("--trailer", "Change-Review-Item: L5", "--trailer", "Change-Review-Item: L6")
            saved = merge_checkpoint.request_items(request, "HEAD")
            items = merge_checkpoint.own_request_items(request, "HEAD", saved)
        self.assertEqual(saved, ("L5", "L6"))
        self.assertEqual(items, ("L5", "L6"))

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
            path = worktree_records.record_file(gate.checkout)
            saved = path.read_bytes()
            record = worktree_records.read_record(path)
            self.assertEqual((record.repo, record.owner), (str(self.checkout), merge_unit.name))
            with redirect_stdout(io.StringIO()) as printed:
                child_gate = merge_checkpoint.open_gate_checkout(child)
            self.assertNotIn("does not match", printed.getvalue())
            self.assertEqual(path.read_bytes(), saved)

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

    def test_the_gate_checkout_gets_a_worktree_record_that_a_later_open_keeps(self) -> None:
        for root in ("", self.env["MERGE_CHECKPOINT_GATE_ROOT"]):
            with self.subTest(root=root), mock.patch.dict(os.environ, {"MERGE_CHECKPOINT_GATE_ROOT": root}):
                production = production_doc.read_production("example")
                gate = merge_checkpoint.open_gate_checkout(production)
                path = worktree_records.record_file(gate.checkout)
                self.assertTrue(path.is_relative_to(self.root), path)
                record = worktree_records.read_record(path)
                self.assertEqual(record, worktree_records.WorktreeRecord(
                    1, str(gate.checkout), "", str(self.checkout), gate.start_tip, "", "example", record.made_at,
                    worktree_records.RecordedWorktreeOutput("example", "gate", gate.output)))
                self.assertEqual(worktree_records.checked_assignment(gate.checkout), gate.output)

                _ = self.git("commit", "--allow-empty", "-m", "later")
                saved = path.read_bytes()
                _ = merge_checkpoint.open_gate_checkout(production)
                self.assertEqual(path.read_bytes(), saved)

                path.unlink()
                _ = merge_checkpoint.open_gate_checkout(production)
                self.assertEqual(replace(worktree_records.read_record(path), base=record.base, made_at=record.made_at), record)

    def test_the_cleanup_keeps_the_gate_checkout_with_its_record(self) -> None:
        with mock.patch.dict(os.environ, {"MERGE_CHECKPOINT_GATE_ROOT": ""}):
            gate = merge_checkpoint.open_gate_checkout(production_doc.read_production("example"))
            merge_checkpoint.start_gate_checkout(gate, gate.start_tip)
            record = worktree_records.record_file(gate.checkout).read_bytes()

            self.assertEqual(finished_worktrees.gate_or_lock_keep(gate.checkout),
                             finished_worktrees.WorktreeKeepReason.MERGE_GATE)
            self.assertEqual(finished_worktrees.finished_unit_worktrees(
                self.checkout, gate.checkout.parent, "example", staff.snapshot(), paths=(gate.checkout,)), ())
            self.assertEqual(worktrees.end_landed(self.checkout, "production"), [])
            for discard in (False, True):
                kept = finished_worktrees.finish(gate.checkout, accept_equal_changes=True, discard=discard)
                self.assertIsInstance(kept, worktrees.Kept)
            self.assertTrue(gate.checkout.is_dir())
            self.assertTrue(gate.output.is_dir())
            self.assertEqual(worktree_records.record_file(gate.checkout).read_bytes(), record)

    def test_a_failed_write_of_the_gate_record_does_not_stop_the_open_step(self) -> None:
        production = production_doc.read_production("example")
        with (mock.patch.object(worktrees, "write_record", side_effect=OSError("disk full")) as write,
              redirect_stdout(io.StringIO()) as printed):
            gate = merge_checkpoint.open_gate_checkout(production)
        write.assert_called_once()
        self.assertEqual(printed.getvalue().count("kept"), 1, printed.getvalue())
        self.assertIn("worktree record: disk full", printed.getvalue())
        self.assertTrue(gate.checkout.is_dir())
        self.assertFalse(worktree_records.record_file(gate.checkout).exists())

    def test_a_gate_record_with_other_values_stays_and_an_unreadable_one_is_written_again(self) -> None:
        with mock.patch.dict(os.environ, {"MERGE_CHECKPOINT_GATE_ROOT": ""}):
            production = production_doc.read_production("example")
            gate = merge_checkpoint.open_gate_checkout(production)
            path = worktree_records.record_file(gate.checkout)
            record = worktree_records.read_record(path)

            other = replace(record, branch="other", owner="other")
            worktrees.write_record(other)
            with redirect_stdout(io.StringIO()) as printed:
                _ = merge_checkpoint.open_gate_checkout(production)
            self.assertEqual(printed.getvalue().count("\n"), 1, printed.getvalue())
            self.assertIn(f"{path} does not match {gate.checkout}; the gate does not change it", printed.getvalue())
            self.assertEqual(worktree_records.read_record(path), other)

            _ = path.write_text("{")
            with redirect_stdout(io.StringIO()) as printed:
                merge_checkpoint.start_gate_checkout(merge_checkpoint.open_gate_checkout(production), gate.start_tip)
            self.assertIn("the gate writes it again", printed.getvalue())
            self.assertEqual(replace(worktree_records.read_record(path), made_at=record.made_at), record)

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
                                         f"roots.workspace={workspace}\nroots.build={build}\n"
                                         + build_folders_test_support.worktree_build_root_settings(build)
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
                self.assertFalse(absent.exists())
                self.assertNotIn(f"worktrees: ended — {absent}", result.stdout)
                if promotion_fails:
                    self.assertIn("promote: failed", result.stdout)
                    self.assertIn("is on promotion-blocked, expected main", result.stdout)
                    self.assertNotIn("worktrees: ", result.stdout)
                else:
                    promotion = "promote: ok"
                    review = f"{trees['landed-work']}: the checkout landed and requires manual review"
                    self.assertIn(review, result.stdout)
                    self.assertLess(result.stdout.index(promotion), result.stdout.index(review))
                    self.assertIn(str(trees["dirty-work"]), result.stdout)
                    output = build / "origin/absent/work"
                    kept = f"worktrees: kept — {absent}: {output} stays: run worktrees.py finish {shlex.quote(str(absent))}"
                    self.assertIn(kept, result.stdout.splitlines())
                    self.assertLess(result.stdout.index(promotion), result.stdout.index(kept))
                    self.assertTrue(output.is_dir())
                    with mock.patch.dict(os.environ, self.env):
                        names = removal_guard.KnownNames(frozenset({"origin"}), frozenset({"absent"}))
                        guard = removal_guard.read(build_top=build, names=names, mount_reader=lambda: (Path("/"), build))
                        with (mock.patch.object(removal_guard, "read", return_value=guard),
                              mock.patch.object(finished_output, "form_folder_use", return_value="")):
                            finished = finished_worktrees.finish(absent, accept_equal_changes=False)
                    self.assertEqual(finished, worktrees.Ended(absent, "absent-work"), finished)
                    self.assertFalse(output.exists())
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
                gate = Path(self.env["MERGE_CHECKPOINT_GATE_ROOT"]) / "example"
                self.assertEqual({(row["path"], row["branch"]) for row in remaining},
                                 {(str(gate), ""), *((str(tree), branch) for branch, tree in trees.items())})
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
                self.assertIn("alpha: staff parent is receiving, and the unit made no worktree", result.stdout)
                self.assertEqual((self.git("show-ref"), self.git("status", "--porcelain")), before)
                self.assertEqual(self.git("show-ref", cwd=self.origin), origin)
                self.assertEqual(self.doc.read_bytes(), document)
                self.assertEqual(Path(self.env["STAFF_FILE"]).read_bytes(), record)
                self.assertEqual(self.events("checkpoint-test"), [])

    def test_a_unit_of_another_repo_merges_from_its_worktree_in_this_repo(self) -> None:
        """List 5805: a unit whose own worktree is in another repo sends a row from a worktree it made here."""
        checkpoint = self.checkpoint()
        receiving_checkout = self.root / "receiving"
        _ = self.git("init", "-b", "main", str(receiving_checkout), cwd=self.root)
        _ = shutil.copy(self.unit / ".unit.toml", receiving_checkout / ".unit.toml")
        _ = self.git("-c", "user.name=Checkpoint Test", "-c", "user.email=checkpoint@example.invalid",
                     "commit", "--allow-empty", "-m", "receiving start", cwd=receiving_checkout)
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            parent = recorded_showrunner("receiving", self.root / "receiving-production.md")
            unit = unit_membership("example", "alpha")
            moved = staff.move(unit.id, staff.ReportsTo(parent.id))
            _ = staff.set_worktree(moved.id, staff.PresentWorktree(local_machine(), receiving_checkout),
                                   expected=moved.worktree)
        records = self.root / "worktree-records"
        self.env["WORKTREES_STATE_DIR"] = str(records)
        made = {"version": 1, "path": str(self.unit), "branch": "alpha-branch", "repo": str(self.checkout),
                "base": checkpoint, "merge_branch": "production", "owner": "alpha", "made_at": STARTED, "stage": "done"}
        (records / "made").mkdir(parents=True)
        _ = (records / "made" / "alpha.json").write_text(json.dumps(made), encoding="utf-8")
        result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), checkpoint)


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
    return f"urgentgatetest_{os.getpid()}_{time.monotonic_ns()}.slice"


def private_scope_name() -> str:
    return f"after-merge-gate-caller-{os.getpid()}-{time.monotonic_ns()}.scope"


@final
@unittest.skipUnless(sys.platform == "linux", "gate scopes use the systemd user manager")
class GateScopeTests(unittest.TestCase):
    def test_a_stop_of_the_caller_scope_leaves_the_after_merge_gate_running(self) -> None:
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
    # linus Dec 11 (List 2467): the after-merge gate in its own scope kept the run slice of the merge run, and the AWS gate
    # controller refused it with "the caller is outside its run slice".
    def test_a_gate_in_its_own_scope_drops_the_run_slice(self) -> None:
        scope = merge_checkpoint.GateScope("after-merge-gate-x.scope", ("systemd-run",))
        environment = scope.environment({process_stop.DETACHED_SLICE_ENV: "builds-detached-r1.slice", "KEEP": "1"})
        self.assertEqual(environment, {"KEEP": "1"})

    def test_a_gate_without_its_own_scope_keeps_the_run_slice(self) -> None:
        environment = {process_stop.DETACHED_SLICE_ENV: "builds-detached-r1.slice"}
        self.assertEqual(merge_checkpoint.GateScope("", ()).environment(environment), environment)

    # L5715: the run removed its TMPDIR when the merge command ended, and the after-merge gate lost its temporary files.
    def test_a_gate_takes_back_the_caller_temp_folder(self) -> None:
        run_temp = {"TMPDIR": "/session/u/t/run/tmp", "TEMP": "/session/u/t/run/tmp", "TMP": "/session/u/t/run/tmp"}
        for unit in ("after-merge-gate-x.scope", ""):
            with self.subTest(unit=unit):
                scope = merge_checkpoint.GateScope(unit, ("systemd-run",) if unit else ())
                environment = scope.environment({**run_temp, process_stop.DETACHED_OUTER_TEMP_ENV: "/session/u/tmp",
                                                 "KEEP": "1"})
                self.assertEqual(environment, {"TMPDIR": "/session/u/tmp", "TEMP": "/session/u/tmp",
                                               "TMP": "/session/u/tmp", "KEEP": "1"})
                environment = scope.environment({**run_temp, process_stop.DETACHED_OUTER_TEMP_ENV: "", "KEEP": "1"})
                self.assertEqual(environment, {"KEEP": "1"})
                self.assertEqual(scope.environment({**run_temp, "KEEP": "1"}), {**run_temp, "KEEP": "1"})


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
