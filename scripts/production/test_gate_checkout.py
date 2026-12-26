"""Gate checkpoint contracts."""
from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from textwrap import dedent
from typing import IO, cast, final
from unittest import mock
import fcntl
import io
import json
import os
import resource
import signal
import subprocess
import sys
import time
import unittest

from scripts.build_queue import admission_client, admission_records, admission_wire, first_step, placement
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue.placement_test_support import gate_names
from scripts.copies import caller_env, copies
from scripts.lib import output_sweep_request, process_group, scratch, waiting_rows
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.build_steps import GATE_UNSETTLED_LAUNCH_STATUS
from scripts.lib.process_start import Gone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate, promotion
from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.checkpoint_run_test_support import MergeGateCheckpointFixture
from scripts.production.gate_modules import FAST_TRACK_IMPORTS, GateRefused
from scripts.production.gate_test_support import fixture_type_folders, gate_suites
from scripts.production.test_gate_default_placement import placed
from scripts.test_times.gate_record import GateTimeLimit


@final
class MergeGateCheckpointTests(MergeGateCheckpointFixture):
    def test_checkout_holds_a_shared_copy_lock_through_suites_and_releases_it_on_error(self) -> None:
        copies = self.root / "copies"
        checkout = copies / "show-maker" / "21-gate"
        checkout.parent.mkdir(parents=True)
        _ = self.git(self.checkout, "clone", str(self.checkout), str(checkout))
        self.environment["SCRATCH_COPIES_ROOT"] = str(copies)
        with mock.patch.dict(os.environ, self.environment):
            commit = self.git(checkout, "rev-parse", "HEAD")
            scratch.register_copy(checkout, task="gate:fixture", owner_unit="fixture",
                                  source_path=str(self.checkout), source_commit=commit,
                                  copy_commit=commit, target_mode="none", seed_source="", borrows_from="")
        observed: list[Path] = []

        def suites(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            self.assertEqual(repo, checkout)
            with scratch.busy_path(repo).open("a") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(contender, fcntl.LOCK_SH | fcntl.LOCK_NB)
            observed.append(repo)
            raise GateRefused("injected suite stop")

        with mock.patch.object(gate, "run_suites", side_effect=suites):
            result = self.run_gate("--tests-only", "--checkout", str(checkout))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("injected suite stop", result.stderr)
        self.assertEqual(observed, [checkout])
        excludes = (checkout / ".git/info/exclude").read_text().splitlines()
        self.assertEqual(excludes.count("/.claude-busy"), 1)
        self.assertEqual(excludes.count("/.scratch.json"), 1)
        with scratch.busy_path(checkout).open("a") as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_checkpoint_names_its_unit_before_admission_and_suites(self) -> None:
        observed: list[str] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append(os.environ[admission_records.BUILDLOG_UNIT])
            return gate.GateRun((), 0, 0, tests_reused=True)

        @contextmanager
        def admit(command: Sequence[str], source: Path, *, targets: placement.GateTargets,
                  no_handoff: bool) -> Generator[object]:
            self.assertEqual(command[0], 'gate.py')
            self.assertEqual(source, self.checkout)
            self.assertEqual(targets.names, ("natedev",))
            self.assertTrue(no_handoff)
            self.assertEqual(os.environ[admission_records.BUILDLOG_UNIT], "fixture")
            self.assertEqual(self.git(source, 'rev-parse', 'HEAD^2'), self.checkpoint)
            yield mock.Mock(spec=first_step.FirstStepAdmission, grant=first_step.InheritedGatePlacement(assignment))

        assignment = placed('natedev')
        with (mock.patch.object(gate, "run_suites", side_effect=suites),
              mock.patch.object(first_step, "gate_targets",
                  return_value=gate_names(("natedev",))),
              mock.patch.object(first_step, 'admitted_run', side_effect=admit) as admitted,
              mock.patch.object(gate, 'current_gate_placement', side_effect=[gate.NO_GATE_ASSIGNMENT, assignment])):
            result = self.run_gate()
        admitted.assert_called_once()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(observed, ["fixture"])

    def test_direct_checkpoint_gate_submits_its_recorded_delivery_item(self) -> None:
        fixture_list_items(self.environment, 2467)
        checkpoint = self.checkpoint_commit(
            "Checkpoint work\n\nChange-Review: none — fixture\nChange-Review-Item: L2467")
        self.environment.update(copies.item_environment(admission_records.MISSING_ITEM))
        expected = admission_records.ItemRecord("L2467", "DELIVERY_RECORD")
        assignment = placed("natedev")

        @contextmanager
        def admit(*_arguments: object, **_options: object) -> Generator[object]:
            self.assertEqual(copies.inherited_job_item(), expected)
            yield mock.Mock(spec=first_step.FirstStepAdmission, grant=first_step.InheritedGatePlacement(assignment))

        def suites(*_arguments: object, **_options: object) -> gate.GateRun:
            self.assertEqual(copies.inherited_job_item(), expected)
            return gate.GateRun((), 0, 0, tests_reused=True)

        with (mock.patch.object(gate, "run_suites", side_effect=suites) as run,
              mock.patch.object(first_step, "gate_targets", return_value=gate_names(("natedev",))),
              mock.patch.object(first_step, "admitted_run", side_effect=admit) as admitted,
              mock.patch.object(gate, "current_gate_placement", side_effect=[gate.NO_GATE_ASSIGNMENT, assignment])):
            result = self.run_gate("--phase", "2", checkpoint=checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        admitted.assert_called_once()
        run.assert_called_once()
        self.assertIn("Change-Review-Item: L2467", self.git(self.checkout, "log", "-1", "--format=%B"))

    def test_natedev_type_check_uses_the_configured_node_heap(self) -> None:
        config = Path(self.environment["CONF_DIR"]) / "gate.conf"
        _ = write_config_fixture(config, "type_checker_heap_mib=7168\n")
        checker = self.bin / "node-options-checker"
        self.write(checker, '#!/bin/sh\nprintf "%s\\n" "$NODE_OPTIONS" "0 errors, 0 warnings, 0 notes"\n')
        checker.chmod(0o755)
        self.environment["GATE_BASEDPYRIGHT"] = str(checker)
        self.environment["NODE_OPTIONS"] = "--no-warnings"

        result = self.run_gate("--types-only")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("\n  --no-warnings --max-old-space-size=7168\n", result.stdout)

    def test_natedev_type_reservation_covers_the_configured_node_heap(self) -> None:
        config = Path(self.environment["CONF_DIR"]) / "gate.conf"
        _ = write_config_fixture(config, "type_checker_heap_mib=7168\n")
        peaks = Path(self.environment["GATE_STATE_DIR"]) / "types_peak_mib.json"
        gate.save_measures(peaks, {"scripts": 4500.0})

        with mock.patch.object(gate.SampledRSSAdmission, "reserve", autospec=True,
                               side_effect=gate.SampledRSSAdmission.reserve) as reserve:
            result = self.run_gate("--types-only")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([call.args[2] for call in reserve.call_args_list],
                         [7424] * len(fixture_type_folders(self.suites)))

    def test_only_a_main_checkpoint_push_submits_the_sweep(self) -> None:
        def publish_legacy(args: gate.GateArguments) -> Path:
            args.legacy_direct_main = args.merge_branch == "main"
            return self.quiet_production

        for branch, checkout in (("integration", self.checkout), ("main", self.main)):
            with (self.subTest(branch=branch),
                  mock.patch.object(gate, "gate_production", side_effect=publish_legacy),
                  mock.patch.object(gate, "run_gate_suites", return_value=gate.GateRun((), 0, 0, tests_reused=True)),
                  mock.patch.object(output_sweep_request, "submit_merged_worktree_sweep") as submit):
                old_main = self.git(self.origin, "rev-parse", "main")
                result = self.run_gate("--repo", str(checkout), "--merge-branch", branch)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.git(self.origin, "rev-parse", branch), self.git(checkout, "rev-parse", "HEAD"))
                if branch == "main":
                    submit.assert_called_once_with(checkout, output_sweep_request.MergedCommits(
                        old_main, self.git(checkout, "rev-parse", "HEAD")))
                else:
                    submit.assert_not_called()

    def test_the_gate_and_a_tests_only_run_name_an_owner_with_no_session(self) -> None:
        # A gate under systemd, or with no session, still names who started its queue requests.
        observed: list[dict[str, str]] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append({name: os.environ[name] for name in admission_records.OWNER_VARIABLES
                             if os.environ.get(name)})
            return gate.GateRun((), 0, 0, tests_reused=True)

        self.environment.update(dict.fromkeys(admission_records.OWNER_VARIABLES, ""))
        with mock.patch.dict(os.environ, dict.fromkeys(admission_records.OWNER_VARIABLES, "")), \
             mock.patch.object(gate, "run_suites", side_effect=suites), \
             mock.patch.object(admission_records, "family_owner",
                               return_value=admission_records.OwnerNotGiven("systemd · run-p1-i2.service")):
            merge = self.run_gate()
            tests_only = self.run_gate("--tests-only")
            self.assertFalse(admission_records.owner_given(os.environ))
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        self.assertEqual(tests_only.returncode, 0, tests_only.stdout + tests_only.stderr)
        self.assertEqual(observed, [{"CLAUDE_SESSION_NAME": "fixture"}, {"CLAUDE_SESSION_NAME": "verify"}])

    def test_a_tests_only_run_with_a_given_owner_does_not_read_the_copy_record(self) -> None:
        # A bad copy record never refuses a run whose caller gave an owner.
        observed: list[dict[str, str]] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append({name: os.environ[name] for name in admission_records.OWNER_VARIABLES
                             if os.environ.get(name)})
            return gate.GateRun((), 0, 0, tests_reused=True)

        given = {**dict.fromkeys(admission_records.OWNER_VARIABLES, ""), "CLAUDE_SESSION_NAME": "nightly"}
        self.environment.update(given)
        with mock.patch.dict(os.environ, given), mock.patch.object(gate, "run_suites", side_effect=suites), \
             mock.patch.object(copies, "source_owner", side_effect=admission_records.CopyError("bad copy record")):
            result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(observed, [{"CLAUDE_SESSION_NAME": "nightly"}])

    def test_a_tests_only_run_from_a_terminal_keeps_the_terminal_owner(self) -> None:
        # The terminal family names the owner, so the copy record does not replace it.
        observed: list[dict[str, str]] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append({name: os.environ[name] for name in admission_records.OWNER_VARIABLES
                             if os.environ.get(name)})
            return gate.GateRun((), 0, 0, tests_reused=True)

        unset: dict[str, str] = dict.fromkeys(admission_records.OWNER_VARIABLES, "")
        self.environment.update(unset)
        with mock.patch.dict(os.environ, unset), mock.patch.object(gate, "run_suites", side_effect=suites), \
             mock.patch.object(admission_records, "family_owner", return_value=admission_records.TERMINAL_OWNER), \
             mock.patch.object(copies, "source_owner", return_value="verify"):
            result = self.run_gate("--tests-only")
            owner = admission_records.request_owner("")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(observed, [{}])
        assert isinstance(owner, admission_records.QueueCaller)
        self.assertEqual(owner.name, "terminal")

    def test_checkpoint_restores_the_unit_after_success_and_failure(self) -> None:
        checkpoint = gate.merge_checkpoint
        for previous in (None, "previous"):
            for outcome in ("pass", "red", "exception"):
                with self.subTest(previous=previous, outcome=outcome):
                    if previous is None:
                        _ = self.environment.pop(admission_records.BUILDLOG_UNIT, None)
                    else:
                        self.environment[admission_records.BUILDLOG_UNIT] = previous
                    restored: list[str | None] = []

                    def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
                        self.assertEqual(os.environ.get(admission_records.BUILDLOG_UNIT), "fixture")
                        if outcome == "exception":
                            raise GateRefused("injected suite failure")
                        return gate.GateRun(
                            (gate.GateJobResult("hooks", "test_first.py", int(outcome == "red"), 0, "fixture"),),
                            0, 0, tests_reused=True)

                    def merge(arguments: gate.GateArguments, target: str | gate.NoGateAssignment) -> int:
                        self.assertEqual(arguments.gate_job, StepJob("integrate", unit="fixture", branch="integration"))
                        try:
                            return checkpoint(arguments, target)
                        finally:
                            restored.append(os.environ.get(admission_records.BUILDLOG_UNIT))

                    with mock.patch.object(gate, "run_suites", side_effect=suites), \
                         mock.patch.object(gate, "merge_checkpoint", side_effect=merge):
                        result = self.run_gate()
                    self.assertEqual(result.returncode == 0, outcome == "pass", result.stdout + result.stderr)
                    self.assertEqual(restored, [previous])

    def test_legacy_checkout_merge_and_rollback_wait_for_review_publication(self) -> None:
        flock = fcntl.flock
        for operation in ("merge", "rollback"):
            state = self.state / operation
            with self.subTest(operation=operation), mock.patch.dict(self.environment, XDG_STATE_HOME=str(state)):
                checkout = self.root / f"legacy-{operation}"
                _ = self.git(self.root, "clone", "-q", "--branch", "integration", str(self.origin), str(checkout))
                with mock.patch.dict(os.environ, self.environment, clear=True):
                    lock_path = waiting_rows.journal_path().with_suffix(".lock")
                lock_path.parent.mkdir(parents=True)
                with lock_path.open("a") as publisher:
                    inode = os.fstat(publisher.fileno())
                    blocked_at: list[str] = []
                    expected = self.base
                    if operation == "merge":
                        flock(publisher, fcntl.LOCK_SH)

                    def fail_suites(repo: Path, **options: object) -> gate.GateRun:
                        nonlocal expected
                        self.assertEqual(options["source"], "checkpoint")
                        if operation == "rollback":
                            expected = self.git(repo, "rev-parse", "HEAD")
                            self.assertNotEqual(expected, self.base)
                            flock(publisher, fcntl.LOCK_SH)
                        raise GateRefused("fixture suite failure")

                    def observe_lock(lock: int | IO[str], mode: int) -> None:
                        descriptor = lock if isinstance(lock, int) else lock.fileno()
                        if mode == fcntl.LOCK_EX and os.path.samestat(os.fstat(descriptor), inode):
                            try:
                                flock(descriptor, mode | fcntl.LOCK_NB)
                            except BlockingIOError:
                                blocked_at.append(self.git(checkout, "rev-parse", "HEAD"))
                                flock(publisher, fcntl.LOCK_UN)
                            else:
                                return
                        flock(descriptor, mode)

                    with (mock.patch.object(gate, "run_gate_suites", side_effect=fail_suites),
                          mock.patch.object(fcntl, "flock", observe_lock)):
                        result = self.run_gate("--repo", str(checkout))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("fixture suite failure; merge undone, not pushed", result.stderr)
                self.assertEqual(blocked_at, [expected])
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.base)
                self.assertEqual(self.git(checkout, "status", "--porcelain"), "")
                self.assert_not_pushed()

    def test_rollback_and_recovery_keep_a_commit_made_during_the_suites(self) -> None:
        for change in ("commit", "amend"):
            state = self.state / change
            with self.subTest(change=change), mock.patch.dict(self.environment, GATE_STATE_DIR=str(state)):
                checkout = self.root / change
                _ = self.git(self.root, "clone", "-q", "--branch", "integration", str(self.origin), str(checkout))
                file = checkout / "concurrent.txt"
                changed_head = ""

                def suites(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
                    nonlocal changed_head
                    self.assertEqual(repo, checkout)
                    self.write(file, "concurrent change\n")
                    _ = self.git(repo, "add", file.name)
                    commit_args = ("--amend", "--no-edit") if change == "amend" else ("-m", "concurrent change")
                    _ = self.git(repo, "commit", *commit_args)
                    changed_head = self.git(repo, "rev-parse", "HEAD")
                    return gate.GateRun((), 0, 0, tests_reused=True)

                with mock.patch.object(gate, "run_gate_suites", side_effect=suites):
                    result = self.run_gate("--repo", str(checkout))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), changed_head)
                self.assertIn(f"rollback kept HEAD {changed_head}", result.stderr)
                self.assertEqual(file.read_text(), "concurrent change\n")

                with mock.patch.dict(os.environ, self.environment, clear=True), \
                        mock.patch.object(gate, "process_start", return_value=Gone()):
                    with self.assertRaisesRegex(GateRefused, f"rollback kept HEAD {changed_head}"):
                        directory = gate.gate_run_directory(checkout)
                        gate.recover_gate_directory(directory, own_directory=directory)
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), changed_head)
                self.assertEqual(file.read_text(), "concurrent change\n")
                self.assert_not_pushed()

    def test_rollback_keeps_a_commit_made_before_rollback_starts(self) -> None:
        file = self.checkout / "concurrent.txt"
        changed_head = ""

        def fail_after_commit(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            nonlocal changed_head
            self.write(file, "concurrent change\n")
            changed_head = self.commit(repo, "concurrent change")
            raise GateRefused("fixture suite failure")

        with mock.patch.object(gate, "run_gate_suites", side_effect=fail_after_commit):
            result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), changed_head)
        self.assertIn(changed_head, result.stderr)
        self.assertEqual(file.read_text(), "concurrent change\n")
        self.assertEqual((self.checkout / "unit.txt").read_text(), "checkpoint\n")
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")

        with mock.patch.dict(os.environ, self.environment, clear=True), \
                mock.patch.object(gate, "process_start", return_value=Gone()):
            with self.assertRaisesRegex(GateRefused, f"rollback kept HEAD {changed_head}"):
                directory = gate.gate_run_directory(self.checkout)
                gate.recover_gate_directory(directory, own_directory=directory)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), changed_head)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assert_not_pushed()

    def test_rollback_refuses_a_competing_commit_until_the_index_is_in_place(self) -> None:
        hook = self.checkout / ".git/hooks/reference-transaction"
        attempts = self.checkout / ".git/rollback-commit-attempts"
        self.write(hook, f'''#!/bin/sh
matches=$(awk '$2 == "{self.base}" && ($3 == "HEAD" || $3 == "refs/heads/integration") {{ print $3 }}')
case "$1" in
prepared|committed)
    if [ -n "$matches" ]; then
        git commit --allow-empty -qm 'concurrent change' >/dev/null 2>&1
        printf '%s %s\\n' "$1" "$?" >> .git/rollback-commit-attempts
    fi
    ;;
esac
exit 0
''')
        hook.chmod(0o755)

        with mock.patch.object(gate, "run_gate_suites", side_effect=GateRefused("fixture suite failure")):
            result = self.run_gate()

        # Git's index lock stays held until the rollback puts the baseline index in place (List 5889).
        self.assertEqual(attempts.read_text().splitlines(), ["prepared 128", "committed 128"])
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.checkout, "ls-files", "--", "unit.txt"), "")
        self.assertFalse((self.checkout / "unit.txt").exists())
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("merge undone, not pushed", result.stderr)
        self.assert_not_pushed()

    def test_rollback_completes_when_the_prepare_hook_writes_large_diagnostics(self) -> None:
        marker = self.install_rollback_prepare_hook('sys.stderr.write("x" * (256 * 1024) + "\\n")')
        result = self.run_gate(own_process=True, preamble='''\
def fail_suites(*args, **kwargs):
    raise gate.GateRefused("fixture suite failure")

gate.run_gate_suites = fail_suites
''')
        self.assertTrue(marker.is_file(), result.stderr[-512:])
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertEqual(result.returncode, 1, result.stderr[-512:])
        self.assertIn("fixture suite failure; merge undone, not pushed", result.stderr[-512:])
        self.assert_not_pushed()

    def test_rollback_refusal_includes_the_prepare_hook_diagnostic(self) -> None:
        message = "fixture prepare hook refused rollback"
        marker = self.install_rollback_prepare_hook(f"print({message!r}, file=sys.stderr)\nraise SystemExit(1)")
        with mock.patch.object(gate, "run_gate_suites", side_effect=GateRefused("fixture suite failure")):
            result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(marker.is_file(), result.stderr)
        self.assertIn(message, result.stderr)
        self.assertIn("cannot prepare the rollback ref transaction", result.stderr)
        merged = marker.read_text()
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [merged, self.base, self.checkpoint])
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assert_not_pushed()

    def test_recovery_finishes_rollback_on_either_side_of_the_ref_commit(self) -> None:
        hold = gate.hold_rollback_head
        for when in ("before", "after"):
            state = self.state / when
            with self.subTest(when=when), mock.patch.dict(self.environment, GATE_STATE_DIR=str(state)):
                checkout = self.root / f"rollback-{when}"
                _ = self.git(self.root, "clone", "-q", "--branch", "integration", str(self.origin), str(checkout))
                merged = ""
                injected = False

                def fail_suites(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
                    nonlocal merged
                    merged = self.git(repo, "rev-parse", "HEAD")
                    raise GateRefused("fixture suite failure")

                @contextmanager
                def interrupt_ref_commit(repo: Path, baseline: str, head: str) -> Generator[None]:
                    nonlocal injected
                    with hold(repo, baseline, head):
                        yield
                        if when == "before":
                            injected = True
                            raise KeyboardInterrupt("fixture stop before the ref commit")
                    injected = True
                    raise KeyboardInterrupt("fixture stop after the ref commit")

                with mock.patch.object(gate, "run_gate_suites", side_effect=fail_suites), \
                        mock.patch.object(gate, "hold_rollback_head", side_effect=interrupt_ref_commit):
                    result = self.run_gate("--repo", str(checkout))
                self.assertTrue(injected)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"fixture stop {when} the ref commit", result.stderr)
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), merged if when == "before" else self.base)
                # The index moves with HEAD (List 5889): before the ref commit it still names the merge.
                self.assertEqual(self.git(checkout, "ls-files", "--", "unit.txt"), "unit.txt" if when == "before" else "")
                self.assertFalse((checkout / "unit.txt").exists())

                with mock.patch.dict(os.environ, self.environment, clear=True), \
                        mock.patch.object(gate, "process_start", return_value=Gone()):
                    directory = gate.gate_run_directory(checkout)
                    self.assertEqual(len(list(directory.glob("*.json"))), 1)
                    gate.recover_gate_directory(directory, own_directory=directory)
                    self.assertEqual(list(directory.glob("*.json")), [])
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.base)
                self.assertEqual(self.git(checkout, "status", "--porcelain"), "")
                self.assert_not_pushed()

    def test_checkpoint_uses_default_sigterm_for_recovery(self) -> None:
        def run(_args: gate.GateArguments, _target: gate.GateTarget) -> int:
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
            return 0

        with (mock.patch.object(gate, "checked_gate_target", return_value=gate.NO_GATE_ASSIGNMENT),
              mock.patch.object(gate, "run_gate_command", side_effect=run)):
            result = gate.main(["--repo", str(self.checkout), "--merge-branch", "integration",
                                "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint,
                                "--previous-checkpoint", self.base, "--unit", "fixture", "--phase", "1"])
        self.assertEqual(result, 0)

    def test_unsettled_checkpoint_keeps_exit_80_and_the_baseline_when_rollback_fails(self) -> None:
        pending = gate.GateSettlementPending("fixture launch remains unproven")
        with (mock.patch.object(gate, "current_gate_placement", return_value=placed("mac-linux")),
              mock.patch.object(gate, "run_gate_suites", side_effect=pending) as run,
              mock.patch.object(gate, "rollback_merge", side_effect=OSError("fixture rollback failed")) as rollback):
            result = self.run_gate()
        run.assert_called_once()
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        rollback.assert_called_once_with(self.checkout, self.base, checkpoint=self.checkpoint,
                                         recorded_merge=merged, recovery=mock.ANY)
        self.assertEqual(result.returncode, GATE_UNSETTLED_LAUNCH_STATUS, result.stdout + result.stderr)
        self.assertIn(str(pending), result.stderr)
        self.assertIn("fixture rollback failed", result.stderr)
        with mock.patch.dict(os.environ, self.environment):
            records = list(gate.gate_run_directory(self.checkout).glob("*.json"))
        self.assertEqual(len(records), 1)
        saved = cast(dict[str, object], json.loads(records[0].read_text()))
        self.assertEqual(saved["rollback"], self.base)
        self.assert_not_pushed()

    def test_unsettled_checkpoint_keeps_exit_80_when_admission_cleanup_fails(self) -> None:
        pending = gate.GateSettlementPending("fixture launch remains unproven")
        profile = admission_records.ProgramProfile("gate", str(self.checkout), str(self.checkout),
            admission_records.HistoryPeakSizing(1, admission_records.FirstProgramPeak(1), 0))
        grant = placed("mac-linux")
        assignment = grant.assignment
        constraints = placement.PlacementConstraints(assignment.source_key, ("gate.py",), str(self.checkout),
            "", assignment.session, (placement.PlacementCandidate(assignment.destination),))
        request = admission_wire.PlacementRequest(assignment.episode, assignment.owner, assignment.since,
                                                 profile, constraints)

        @contextmanager
        def admit() -> Generator[first_step.FirstStepAdmission]:
            try:
                position = CopyQueuePosition(assignment.episode, assignment.since)
                yield first_step.FirstStepAdmission(position, first_step.OwnedGatePlacement(grant, request),
                                                   self.root / "assignment.json")
            finally:
                raise OSError("fixture admission cleanup failed")

        with (mock.patch.object(gate, "current_gate_placement", side_effect=[gate.NO_GATE_ASSIGNMENT, grant]),
              mock.patch.object(first_step, "gate_targets",
                  return_value=gate_names(("mac-linux",))),
              mock.patch.object(first_step, "admitted_run", return_value=admit()),
              mock.patch.object(admission_client, "request_settlement"),
              mock.patch.object(gate, "run_gate_suites", side_effect=pending) as run):
            result = self.run_gate()
        self.assertEqual(result.returncode, GATE_UNSETTLED_LAUNCH_STATUS, result.stdout + result.stderr)
        self.assertIn(str(pending), result.stderr)
        self.assertIn("fixture admission cleanup failed", result.stderr)
        run.assert_called_once()
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_checkpoint_retries_its_merge_after_a_stop_before_push(self) -> None:
        with mock.patch.object(promotion, "push_integration", side_effect=GateRefused("injected stop before push")):
            stopped = self.run_gate()
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertIn("injected stop before push", stopped.stderr)
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertNotEqual(merged, self.base)
        self.assert_not_pushed()
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), merged)
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), merged)
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [merged, self.base, self.checkpoint])

    def test_checkpoint_retry_refuses_a_remote_rewound_below_its_base(self) -> None:
        self.write(self.checkout / "published.txt", "published code\n")
        published = self.commit(self.checkout, "published non-doc change")
        _ = self.git(self.checkout, "push", "origin", "integration")
        with mock.patch.object(promotion, "push_integration", side_effect=GateRefused("injected stop before push")):
            stopped = self.run_gate()
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertIn("injected stop before push", stopped.stderr)
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [merged, published, self.checkpoint])
        _ = self.git(self.origin, "update-ref", "refs/heads/integration", self.base, published)

        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("merge HEAD differs from origin merge branch", result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), merged)
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), self.base)

    def test_the_gate_fetches_main_before_the_first_delivery_record(self) -> None:
        from scripts.production import merge_records

        calls: list[str] = []
        fetch, record = gate.fetch_branches, merge_records.record_delivery

        def fetched(repo: Path, *branches: str) -> None:
            calls.extend(f"fetch {branch}" for branch in branches)
            fetch(repo, *branches)

        def recorded(*arguments: object, **options: object) -> object:
            calls.append("record")
            return record(*arguments, **options)  # pyright: ignore[reportArgumentType]

        with (mock.patch.object(gate, "fetch_branches", side_effect=fetched),
              mock.patch.object(merge_records, "record_delivery", side_effect=recorded)):
            result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertLess(calls.index("fetch main"), calls.index("record"), calls)

    def test_checkpoint_retry_refuses_a_recorded_merge_for_another_checkpoint(self) -> None:
        with mock.patch.object(promotion, "push_integration", side_effect=GateRefused("injected push failure")):
            stopped = self.run_gate()
        self.assertIn("injected push failure", stopped.stderr)
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        self.write(self.unit / "next.txt", "next checkpoint\n")
        checkpoint = self.commit(self.unit, "next checkpoint")
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        result = self.run_gate(checkpoint=checkpoint)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), merged)
        self.assert_not_pushed()

    @gate_suites("folder_from_the_checkout")
    def test_a_folder_without_a_registry_entry_runs_and_is_reported(self) -> None:
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_all_modules_started()
        self.assertRegex(result.stdout, r"(?m)^folder_from_the_checkout: OK \d+\.\d+s$")
        self.assertEqual(self.pass_records()[0]["suites"], ["folder_from_the_checkout"])

    def test_natedev_import_failure_fails_the_prepared_gate(self) -> None:
        path = "scripts/hooks/broken.py"
        self.write(self.checkout / path, 'raise RuntimeError("fixture import failure")\n')
        with (mock.patch.dict(self.environment, {"BUILDLOG_PREPARED_COPY": str(self.checkout),
                                                 FAST_TRACK_IMPORTS: json.dumps([path]),
                                                 "GATE_PYTHON": sys.executable}),
              mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
              mock.patch.object(gate, "current_gate_placement", return_value=placed("natedev"))):
            result = self.run_gate("--tests-only")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(f"Python import failed: {path}", output)
        self.assertIn("RuntimeError: fixture import failure", output)
        self.assert_gate_released()

    @gate_suites("alpha", "beta", "gamma")
    def test_guest_report_prints_failure_tails_and_pending_modules(self) -> None:
        now = 0.0
        machine = gate.WholeMachine(rerun_failed_modules=True, report_pending_jobs=True)

        def start(suite: str, path: Path, _argv: Sequence[str], _repo: Path,
                  _environment: dict[str, str], log: Path) -> gate.RunningGateJob:
            nonlocal now
            self.assertIn(suite, ("alpha", "beta"))
            process = cast(subprocess.Popen[str], mock.Mock(spec=subprocess.Popen, pid=987654321,
                                                            returncode=1 if suite == "alpha" else None))
            self.write(log, f"{suite} fixture failure output\n")
            if suite == "beta":
                now = 10.0
            return gate.RunningGateJob(suite, path, process, now, 0, log.open("r+"), log, path.name)

        def stop(jobs: Sequence[gate.RunningGateJob]) -> None:
            for job in jobs:
                job.process.returncode = -signal.SIGTERM

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(time, "sleep"),
              mock.patch.object(os, "cpu_count", return_value=1),
              mock.patch.object(gate, "start_gate_job", side_effect=start),
              mock.patch.object(gate, "stop_gate_jobs", side_effect=stop),
              mock.patch.object(os, "wait4", return_value=(0, 0, resource.getrusage(resource.RUSAGE_SELF))),
              mock.patch.object(process_group, "send_process_group"),
              redirect_stdout(io.StringIO()) as output):
            run = gate.run_suites(self.checkout, machine=machine, time_limit=GateTimeLimit(10))

        self.assertFalse(run.passed)
        self.assertEqual({job.suite: job.returncode for job in run.jobs}, {"alpha": 1, "beta": -15, "gamma": 124})
        self.assertIn("alpha fixture failure output", run.time_limit_report)
        self.assertIn("beta fixture failure output", run.time_limit_report)
        lines = output.getvalue().splitlines()
        failure = lines.index("  alpha fixture failure output")
        self.assertLess(failure, lines.index("Starting module: beta/test_first.py"))
        self.assertIn("  beta fixture failure output", lines)
        pending = lines.index("--- gamma/test_first.py exit=124 ---")
        self.assertEqual(lines[pending + 1], "  did not start before the time limit")
        self.assertEqual(lines.count("  did not start before the time limit"), 1, lines)

    @gate_suites("hooks")
    def test_gate_module_uses_private_temp_and_drops_the_caller_session(self) -> None:
        caller = {
            "BASH_ENV": "/session/caller/shell-env",
            "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1",
            "CLAUDE_CODE_SESSION_ID": "caller",
            "CLAUDE_SESSION_FOLDER": "/session/caller",
            "HERDR_PANE_ID": "caller-pane",
            "SESSION_TEMP_ROOT": "/session",
            "SESSION_FORMER_ROOT": "/session/former",
            "TMP": "/session/caller",
            "TEMP": "/session/caller",
        }
        self.write(self.checkout / "scripts/hooks/test_first.py", dedent("""\
            import os
            from pathlib import Path
            import tempfile
            import unittest

            class ModuleEnvironmentTest(unittest.TestCase):
                def test_private_environment(self):
                    for name in ("BASH_ENV", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE", "CLAUDE_CODE_SESSION_ID",
                                 "CLAUDE_SESSION_FOLDER", "HERDR_PANE_ID", "TMP", "TEMP"):
                        self.assertNotIn(name, os.environ)
                    root = Path(os.environ["TMPDIR"]).resolve()
                    self.assertEqual(root, Path(os.environ["GATE_MODULE_TEMP_DIR"]))
                    self.assertEqual(root, Path(tempfile.gettempdir()).resolve())
                    self.assertTrue(root.is_relative_to(Path(os.environ["GATE_FIXTURE_TMP"]).resolve()))
                    self.assertEqual(Path(os.environ["SESSION_TEMP_ROOT"]).resolve(), root / "session")
                    self.assertEqual(Path(os.environ["SESSION_FORMER_ROOT"]).resolve(), root / "former-session")
                    (Path(os.environ["GATE_TEST_STATE"]) / "environment-checked").touch()
            """))
        with mock.patch.dict(self.environment, caller):
            result = self.run_gate("--tests-only", "--module", "hooks/test_first.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.state / "environment-checked").is_file())


if __name__ == "__main__":
    _ = unittest.main()
