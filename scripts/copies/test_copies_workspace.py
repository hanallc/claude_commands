"""Test copies workspace."""
from __future__ import annotations
from collections.abc import Callable
from contextlib import ExitStack, nullcontext, redirect_stderr
import fcntl
import io
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time
import unittest
from typing import cast
from unittest import mock
from scripts.buildlog import record
from scripts.copies import remote_copy_records
from scripts.copies import copies
from scripts.copies.copies_test_support import activate_fixture_receive
from scripts.copies.workspace_test_support import registered_workspace
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.accounts import accounts
from scripts.lib import build_folders, copy_record, scratch, session_folder
from scripts.lint import folder_audit, tmp_sweep
from scripts.lint.memory_test_support import write_config_fixture
from textwrap import dedent
from scripts.mac_test import floor_claims, offload
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib.cargo_output import CargoOutputRoots
from scripts.lib import removal_guard
from scripts.copies.standing_copy_test_support import SSH_SOURCE_TRUST, StandingCopyFixture


class StandingTests(StandingCopyFixture):
    def test_ssh_copy_checks_envrc_against_the_prepared_merge(self) -> None:
        trusted = Path.home() / "rust"
        trusted.mkdir()
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "nix_env.conf", "trusted_home_folders=rust\n")
        binaries = self.base / "bin"
        binaries.mkdir()
        direnv = binaries / "direnv"
        _ = direnv.write_text("#!/bin/sh\nexit 1\n")
        direnv.chmod(0o755)
        fixture_path = str(binaries) + os.pathsep + os.environ["PATH"]
        initial = "export FIRST=0\n# Keep the two edits separate.\n\n# More settings.\n\nexport LAST=0\n"
        incoming_envrc = initial.replace("LAST=0", "LAST=1")

        for name in ("incoming-envrc", "three-way-envrc", "stale-origin-envrc", "task-clone-envrc",
                     "worktree-envrc", "staged-envrc", "worktree-with-committed-envrc"):
            with self.subTest(merge=name), mock.patch.dict(os.environ, {"PATH": fixture_path}):
                repository = trusted / name
                _ = self.git(self.source, "clone", "-q", str(self.source), str(repository))
                _ = (repository / ".envrc").write_text(initial)
                _ = self.git(repository, "add", ".envrc")
                _ = self.git(repository, "commit", "-qm", "Add the envrc")
                base = self.git(repository, "rev-parse", "HEAD")
                stale = name == "stale-origin-envrc"
                publisher = repository
                if stale:
                    upstream = self.base / "upstream.git"
                    publisher = self.base / "publisher"
                    _ = self.git(repository, "clone", "-q", "--bare", str(repository), str(upstream))
                    _ = self.git(repository, "remote", "set-url", "origin", str(upstream))
                    _ = self.git(repository, "clone", "-q", str(upstream), str(publisher))
                    _ = self.git(repository, "update-ref", "refs/remotes/origin/incoming", base)

                _ = self.git(publisher, "switch", "-qc", "incoming")
                staged = name == "staged-envrc"
                worktree = name == "worktree-with-committed-envrc"
                edited = name == "worktree-envrc" or staged
                expected = incoming_envrc
                if edited:
                    _ = (publisher / "merged.txt").write_text("merge without an envrc change\n")
                    _ = self.git(publisher, "add", "merged.txt")
                    expected = initial.replace("LAST=0", "LAST=2")
                else:
                    _ = (publisher / ".envrc").write_text(incoming_envrc)
                    _ = self.git(publisher, "add", ".envrc")
                _ = self.git(publisher, "commit", "-qm", "Prepare the incoming change")
                incoming = self.git(publisher, "rev-parse", "HEAD")
                _ = self.git(publisher, "switch", "-q", "main")
                revision = "incoming"
                if stale:
                    _ = self.git(publisher, "push", "-q", "origin", "incoming")
                    with self.assertRaises(copies.GitExit):
                        _ = copies.commit_at(repository, incoming)
                    revision = "origin/incoming"
                if name == "three-way-envrc":
                    local_envrc = initial.replace("FIRST=0", "FIRST=1")
                    _ = (repository / ".envrc").write_text(local_envrc)
                    _ = self.git(repository, "commit", "-qam", "Change the first setting")
                    expected = incoming_envrc.replace("FIRST=0", "FIRST=1")

                caller = repository
                if name == "task-clone-envrc":
                    caller = copies.clone(repository, "gate:ssh-merge-envrc")
                    _ = self.git(caller, "commit", "--allow-empty", "-qm", "Advance the task clone")
                    _ = self.git(caller, "update-ref", "refs/heads/incoming", incoming)
                policy: copies.SourcePolicy = copies.CommittedSource("HEAD")
                merge: copies.MergePolicy = copies.MergeRevision(revision)
                if edited:
                    _ = (caller / ".envrc").write_text(expected)
                    if staged:
                        _ = self.git(caller, "add", ".envrc")
                        policy = copies.StagedSource(copies.staged_tree(caller))
                        merge = copies.NO_MERGE
                    else:
                        policy = copies.WorktreeSource("HEAD", caller)
                if worktree:
                    _ = (caller / "tracked.txt").write_text("uncommitted worktree bytes\n")
                    policy = copies.WorktreeSource("HEAD", caller)
                self.assertTrue(offload.trusted_linux_source(caller))

                before: dict[Path, tuple[str, bytes]] = {}
                for watched in dict.fromkeys((caller, repository)):
                    fetch_head = Path(self.git(watched, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
                    _ = fetch_head.write_bytes(b"keep the existing FETCH_HEAD\n")
                    before[fetch_head] = self.git(watched, "for-each-ref"), fetch_head.read_bytes()
                with copies.requested_source(caller, policy, merge) as source:
                    prepared = self.git(source, "rev-parse", "HEAD")
                    if not staged:
                        self.assertEqual(self.git(source, "rev-parse", "HEAD^2"), incoming)
                    self.assertEqual((source / ".envrc").read_text(), expected)
                    _ = (source / "tracked.txt").write_text("change after snapshot preparation\n")
                    tree = copies.staged_tree(source, include_worktree=True)
                    with copies.remote_step_source(source, tree, caller, SSH_SOURCE_TRUST) as checkout:
                        self.assertEqual((checkout / ".envrc").read_text(), expected)
                        self.assertEqual(offload.trusted_linux_source(checkout), not edited,
                                         "SSH envrc approval differs from the prepared merge")
                        record = copy_record.read_record(checkout / copy_record.RECORD)
                        assert isinstance(record, copy_record.Registered)
                        self.assertIs(record.fields.get("generated_source"), True)
                        if edited:
                            self.assertNotIn("source_commit", record.fields)
                            self.assertNotIn("source_path", record.fields)
                        else:
                            self.assertEqual(record.fields["source_path"], str(repository))
                            reference = record.fields["source_commit"]
                            assert isinstance(reference, str)
                            self.assertEqual(copies.commit_at(repository, reference), reference)
                            if worktree:
                                self.assertNotEqual(reference, prepared)
                                self.assertEqual(self.git(repository, "show", f"{reference}:tracked.txt"),
                                                 self.git(repository, "show", "HEAD:tracked.txt"))
                                self.assertEqual(self.git(repository, "rev-parse", f"{reference}^2"), incoming)
                            else:
                                self.assertEqual(reference, prepared)
                for watched in dict.fromkeys((caller, repository)):
                    fetch_head = Path(self.git(watched, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
                    self.assertEqual((self.git(watched, "for-each-ref"), fetch_head.read_bytes()), before[fetch_head])

    def test_clone_git_child_keeps_both_destination_locks_after_parent_death(self) -> None:
        task = "gate:orphan-clone"
        child = """import os, sys
ready, release, *locks = map(int, sys.argv[2:])
os.write(ready, os.fsencode(sys.argv[1]) + b'\\n')
os.read(release, 1)
for lock in locks:
    os.close(lock)
"""
        maker = """import subprocess, sys
from pathlib import Path
from unittest.mock import patch
from scripts.copies import copies

source, task, child, ready, release = sys.argv[1:]
run = subprocess.run
ready, release = int(ready), int(release)

def pause_clone(arguments, **options):
    if arguments[0] != 'git' or arguments[5:8] != ['-C', source, 'clone']:
        return run(arguments, **options)
    locks = options['pass_fds']
    options['pass_fds'] = (*locks, ready, release)
    destination = Path(arguments[-1]).parent
    return run([sys.executable, '-c', child, str(destination), str(ready), str(release), *map(str, locks)], **options)

with patch.object(subprocess, 'run', pause_clone):
    copies.clone(Path(source), task, 'orphan')
"""
        with ExitStack() as pipes:
            ready_read, ready_write = os.pipe()
            ready = pipes.enter_context(os.fdopen(ready_read, "r", encoding="utf-8"))
            ready_writer = pipes.enter_context(os.fdopen(ready_write, "wb"))
            release_read, release_write = os.pipe()
            release_reader = pipes.enter_context(os.fdopen(release_read, "rb"))
            release = pipes.enter_context(os.fdopen(release_write, "wb"))
            process = pipes.enter_context(subprocess.Popen(
                [sys.executable, "-c", maker, str(self.source), task, child, str(ready_write), str(release_read)],
                env={**os.environ, session_folder.ROOT_ENV: str(self.base / "session")},
                pass_fds=(ready_write, release_read), stderr=subprocess.PIPE))
            ready_writer.close()
            release_reader.close()
            try:
                self.assertTrue(select.select([ready], [], [], TEST_HANG_GUARD_SECS)[0], "Git did not start")
                line = ready.readline().strip()
                if not line:
                    _, error = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.fail(f"The clone maker exited before Git started: {error.decode(errors='replace')}")
                checkout = Path(line)
                self.assertEqual(checkout.parent, self.base / "build/checkout/.clone")
                process.kill()
                _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(build_folders.build_folder_state(checkout), "held")
                with scratch.busy_path(checkout).open("rb") as other, self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = scratch.remove_task_copy(checkout, task, time.time())
                self.assertEqual(result, scratch.KeptFolder(checkout, scratch.BUSY_REASON))
                self.assertTrue(checkout.is_dir())
                release.close()
                self.assertTrue(select.select([ready], [], [], TEST_HANG_GUARD_SECS)[0], "Git did not exit")
                self.assertEqual(ready.read(), "")
                self.assertTrue(scratch.end_copy(checkout, task, time.time()))
                self.assertFalse(checkout.exists())
            finally:
                release.close()
                if process.poll() is None:
                    process.kill()
                    _ = process.wait(timeout=TEST_HANG_GUARD_SECS)

    def test_removal_retry_claims_a_missing_busy_mark_and_refuses_a_linked_checkout(self) -> None:
        task = "gate:retry-source"
        clone = copies.clone(self.source, task, "source")
        with mock.patch.object(scratch, "remove", side_effect=OSError("stop after removal intent")):
            with self.assertRaisesRegex(OSError, "stop after removal intent"):
                _ = scratch.remove_task_copy(clone, task, time.time())
        self.assertTrue(scratch.removal_mark(clone).is_file())
        busy = scratch.busy_path(clone)
        busy.unlink()
        destination = self.base / "late-worktree"
        request = build_folders.LinkedEditableRepository(destination, clone,
                                                         build_folders.NewWorktreeBranch("late", self.head))
        with self.assertRaisesRegex(BlockingIOError, "source removal has already started"):
            _ = build_folders.create_build_folder(request)
        self.assertFalse(destination.exists())
        self.assertEqual(self.git(clone, "branch", "--list", "late"), "")

        work = clone / "new-work" / scratch.BUSY
        work.parent.mkdir()
        _ = work.write_text("Keep this file")
        kept = scratch.remove_task_copy(clone, task, time.time())
        self.assertIsInstance(kept, scratch.KeptFolder)
        self.assertEqual(work.read_text(), "Keep this file")
        work.unlink()
        work.parent.rmdir()
        busy.unlink(missing_ok=True)

        remove = scratch.remove

        original = clone.stat()

        def check_retry(path: Path) -> None:
            self.assertTrue(os.path.samestat(path.stat(), original))
            with (path / busy.relative_to(clone)).open("rb") as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                _ = build_folders.create_build_folder(request)
            remove(path)

        with mock.patch.object(scratch, "remove", side_effect=check_retry):
            self.assertTrue(scratch.end_copy(clone, task, time.time()))
        self.assertFalse(scratch.removal_mark(clone).exists())
        self.assertFalse(destination.exists())

    def test_clone_inherits_trust_in_every_home_and_preserves_other_values(self) -> None:
        paths = self.clone_trust_files()
        before = {path: accounts.read_json_object(path) for path in paths}
        checkout = copies.clone(self.source, "gate:trusted")
        self.assert_clone_trust(checkout, paths)
        for path in paths:
            after = accounts.read_json_object(path)
            projects = self.trust_projects(path)
            del projects[str(checkout.resolve())]
            self.assertEqual(projects, before[path]["projects"])
            self.assertEqual(after["keep"], before[path]["keep"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_clone_trusted_in_only_one_home_gains_trust_in_every_home(self) -> None:
        for index in range(3):
            with self.subTest(home=index):
                paths = self.clone_trust_files((index,))
                checkout = copies.clone(self.source, f"gate:trusted-{index}")
                self.assert_clone_trust(checkout, paths)

    def test_clone_of_an_untrusted_source_changes_no_account_file(self) -> None:
        paths = self.clone_trust_files(())
        before = {path: path.read_bytes() for path in paths}
        checkout = copies.clone(self.source, "gate:untrusted")
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertNotIn("claude_trust_folder", record.fields)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_clone_uses_the_main_checkout_trust_for_a_linked_source(self) -> None:
        paths = self.clone_trust_files((2,))
        linked = self.base / "linked-source"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), "HEAD")
        checkout = copies.clone(linked, "gate:linked-trust")
        self.assert_clone_trust(checkout, paths)

    def test_clone_skips_a_home_without_a_trust_file(self) -> None:
        paths = self.clone_trust_files((0,))
        paths[2].unlink()
        errors = io.StringIO()
        with redirect_stderr(errors):
            checkout = copies.clone(self.source, "gate:missing-trust")
        self.assert_clone_trust(checkout, paths[:2])
        self.assertFalse(paths[2].exists())
        self.assertEqual(list(paths[2].parent.iterdir()), [])
        self.assertEqual(errors.getvalue(), "")

    def test_clone_reports_one_bad_home_and_updates_other_homes(self) -> None:
        paths = self.clone_trust_files((1,))
        _ = paths[0].write_text("{bad JSON")
        errors = io.StringIO()
        with redirect_stderr(errors):
            checkout = copies.clone(self.source, "gate:bad-trust")
        self.assert_clone_trust(checkout, paths[1:])
        self.assertEqual(paths[0].read_text(), "{bad JSON")
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertTrue(errors.getvalue().startswith("accounts: anomaly:"))

    def test_mirror_receiver_names_the_check_that_refused_it(self) -> None:
        _ = activate_fixture_receive(self.base)
        tree = self.base / "scratch/mirrors/hana"
        tree.mkdir(parents=True)
        _ = (tree / floor_claims.MIRROR_SESSION).write_text("reader\n")
        receive = ("mirror-receive", "--path", str(tree), "--owner", "verify",
                   "--repository", "hana", "--session", "writer", "--", "true")
        with floor_claims.mirror_lock_path(tree).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            refused = self.cli(*receive)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("busy; held by session reader (mirror lease)", refused.stderr)

        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesUnavailable(), frozenset())
        with mock.patch.object(copies, "scan_mirror_processes", return_value=processes):
            refused = self.cli(*receive)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("busy; held by an unreadable holder (mirror process check)", refused.stderr)

    def test_mirror_receiver_refusal_names_each_process_and_its_use(self) -> None:
        _ = activate_fixture_receive(self.base)
        tree = self.base / "scratch/mirrors/hana"
        tree.mkdir(parents=True)
        _ = (tree / floor_claims.MIRROR_SESSION).write_text("reader\n")
        with subprocess.Popen(["cat"], cwd=tree, stdin=subprocess.PIPE) as child:
            assert child.stdin is not None
            uses = tmp_sweep.ProcessUsesKnown([
                (str(tree), child.pid, tmp_sweep.WORKS_IN),
                (str(tree / "file"), child.pid, tmp_sweep.MAPS_FILE),
                (str(tree / "output"), child.pid, tmp_sweep.WRITES_FILE),
            ], commands={child.pid: "cat"})
            try:
                with mock.patch.object(copies, "scan_mirror_processes",
                                       return_value=copies.MirrorProcessScan(uses, frozenset())):
                    refused = self.cli("mirror-receive", "--path", str(tree), "--owner", "verify",
                                       "--repository", "hana", "--session", "writer", "--", "true")
            finally:
                child.stdin.close()
        self.assertEqual(refused.returncode, 2)
        self.assertIn(f"pid {child.pid} cat (cwd, mapped file, written file)", refused.stderr)
        self.assertNotIn("session reader", refused.stderr)

    def test_invalid_mirror_record_still_reports_the_writer(self) -> None:
        _ = activate_fixture_receive(self.base)
        tree = self.base / "scratch/mirrors/hana"
        tree.mkdir(parents=True)
        _ = (tree / floor_claims.MIRROR_RECORD).write_text("[]")
        pid = os.getpid() + 1
        uses = tmp_sweep.ProcessUsesKnown([(str(tree / "output"), pid, tmp_sweep.WRITES_FILE)],
                                         commands={pid: "writer"})
        key = "e" * 32
        with (mock.patch.object(copies, "scan_mirror_processes",
                                return_value=copies.MirrorProcessScan(uses, frozenset())),
              mock.patch.dict(os.environ, {floor_claims.MIRROR_REFUSAL_KEY: key})):
            result = self.cli("mirror-receive", "--path", str(tree), "--owner", "verify",
                              "--repository", "hana", "--session", "writer", "--", "true")
        self.assertEqual(result.returncode, 2, result.stderr)
        prefix = f"{floor_claims.MIRROR_REFUSAL_RESULT}{key} "
        records = [json.loads(line.removeprefix(prefix)) for line in result.stderr.splitlines()
                   if line.startswith(prefix)]
        self.assertEqual(records, [{"check": "mirror process check", "processes": f"pid {pid} writer (written file)"}])

    def test_copies_removal_clears_clone_trust_before_deleting_the_folder(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:remove-trust")
        self.add_clone_project_settings(checkout, paths)
        copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
        self.assertIn(str(checkout), scratch.holds())
        remove = scratch.remove

        def delete(folder: Path) -> None:
            self.assertTrue(scratch.removal_mark(checkout).exists())
            self.assert_clone_project_removed(checkout, paths)
            remove(folder)

        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
        with (mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
              mock.patch.object(copies, "mirror_metadata_locks",
                                return_value=nullcontext(floor_claims.ClaimSnapshot(frozenset()))),
              mock.patch.object(scratch, "remove", side_effect=delete)):
            result = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                              "--repository", "hana", "--session", "fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(checkout.exists())
        self.assertNotIn(str(checkout), scratch.holds())
        self.assert_clone_project_removed(checkout, paths)

    def test_mirror_removal_writes_one_row_with_the_size_removed(self) -> None:
        checkout = copies.clone(self.source, "gate:remove-record")
        copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
        size = int(subprocess.check_output(["du", "-sk", str(checkout)], text=True).split()[0]) * 1024
        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
        with (mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
              mock.patch.object(copies, "mirror_metadata_locks",
                                return_value=nullcontext(floor_claims.ClaimSnapshot(frozenset()))),
              mock.patch.object(record, "sweep_trim") as sweep_trim):
            result = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                              "--repository", "hana", "--session", "fixture")
            again = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                             "--repository", "hana", "--session", "fixture")
        self.assertEqual((result.returncode, again.returncode), (0, 0), result.stderr + again.stderr)
        self.assertFalse(checkout.exists())
        self.assertGreater(size, 0)
        sweep_trim.assert_called_once_with(str(checkout), size, "whole", "mirror removal", mock.ANY)

    def test_mirror_retry_keeps_authority_until_absent_source_cargo_recovery_finishes(self) -> None:
        checkout = copies.clone(self.source, "gate:mirror-recovery")
        copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
        authority = floor_claims.removal_authority_path(checkout)
        cargo_mark, task_mark = scratch.cargo_removal_mark(checkout), scratch.removal_mark(checkout)
        scratch.atomic_record(cargo_mark, [])
        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
        with (mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
              mock.patch.object(copies, "mirror_metadata_locks",
                                return_value=nullcontext(floor_claims.ClaimSnapshot(frozenset())))):
            with mock.patch.object(scratch, "finish_removal", side_effect=OSError("stop after source deletion")):
                first = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                                 "--repository", "hana", "--session", "fixture")
            self.assertNotEqual(first.returncode, 0)
            self.assertFalse(checkout.exists())
            self.assertTrue(authority.is_file())
            with mock.patch.object(scratch, "clean_cargo_outputs", side_effect=scratch.CargoOutputKept("Cargo refuses recovery")):
                refused = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                                   "--repository", "hana", "--session", "fixture")
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("Cargo refuses recovery", refused.stderr)
            self.assertTrue(authority.is_file())
            self.assertTrue(task_mark.is_file())
            self.assertTrue(cargo_mark.is_file())
            finished = self.cli("mirror-remove", "--path", str(checkout), "--owner", "clone-owner",
                                "--repository", "hana", "--session", "fixture")
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertFalse(authority.exists())
        self.assertFalse(task_mark.exists())
        self.assertFalse(cargo_mark.exists())

    def test_temporary_review_keeps_clone_trust(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:sweep-trust")
        self.add_clone_project_settings(checkout, paths)
        before = tuple(path.read_bytes() for path in paths)
        entry = tmp_sweep.RemovableEntry(str(checkout), str(checkout.parent), time.time(), 1)
        result = tmp_sweep.Sweep()
        plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        self.assertFalse(tmp_sweep.remove_entry(entry, result, False, plan=plan))
        self.assertEqual(list(plan.rows), [checkout])
        self.assertTrue(checkout.is_dir())
        self.assertEqual(result.kept.get("manual review"), [str(checkout)])
        self.assertEqual(tuple(path.read_bytes() for path in paths), before)

    def test_folder_audit_clears_clone_trust(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:audit-trust")
        self.add_clone_project_settings(checkout, paths)
        self.assertEqual(folder_audit.remove(checkout, time.time(), time.time()), folder_audit.REMOVED)
        self.assertFalse(checkout.exists())
        self.assert_clone_project_removed(checkout, paths)

    def test_task_end_clears_clone_trust(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:end-trust")
        self.add_clone_project_settings(checkout, paths)
        self.assertTrue(scratch.end_copy(checkout, "gate:end-trust", time.time()))
        self.assert_clone_project_removed(checkout, paths)

    def test_mirror_removal_checks_for_user_changes(self) -> None:
        for state in ("untracked", "tracked"):
            with self.subTest(state=state):
                task = f"gate:mirror-work-{state}"
                checkout = copies.clone(self.source, task)
                copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
                self.assertEqual(self.git(checkout, "status", "--porcelain"), "")
                for name in floor_claims.MIRROR_METADATA:
                    self.assertTrue((checkout / name).is_file())
                work = checkout / ("new-work.txt" if state == "untracked" else "tracked.txt")
                original = work.read_text() if work.exists() else ""
                _ = work.write_text("user work in a registered mirror")
                result = scratch.remove_task_copy(checkout, task, time.time())
                self.assertIsInstance(result, scratch.KeptFolder)
                assert isinstance(result, scratch.KeptFolder)
                self.assertEqual(work.read_text(), "user work in a registered mirror")
                self.assertIn("uncommitted changes", result.reason)
                if state == "untracked":
                    work.unlink()
                else:
                    _ = work.write_text(original)
                self.assertTrue(scratch.end_copy(checkout, task, time.time()))
                self.assertFalse(checkout.exists())

    def test_old_mirror_cleanup_checks_user_work_without_metadata_exclusions(self) -> None:
        for state in ("clean", "untracked", "tracked", "tracked-metadata", "invalid-record", "wrong-session"):
            with self.subTest(state=state):
                task = f"gate:old-mirror-{state}"
                checkout = copies.clone(self.source, task)
                copies.mark_mirror(checkout, "clone-owner", "hana", "fixture")
                exclude = checkout / ".git/info/exclude"
                patterns = {f"/{name}" for name in floor_claims.MIRROR_METADATA}
                _ = exclude.write_text("\n".join(line for line in exclude.read_text().splitlines()
                                               if line not in patterns) + "\n")
                status = self.git(checkout, "status", "--porcelain").splitlines()
                self.assertEqual(set(status), {f"?? {name}" for name in floor_claims.MIRROR_METADATA})
                work = checkout / "new-work.txt"
                if state == "tracked":
                    work = checkout / "tracked.txt"
                elif state in ("tracked-metadata", "invalid-record"):
                    work = checkout / floor_claims.MIRROR_RECORD
                elif state == "wrong-session":
                    work = checkout / floor_claims.MIRROR_SESSION
                if state == "tracked-metadata":
                    _ = self.git(checkout, "add", "--", work.name)
                    _ = self.git(checkout, "commit", "-qm", "Track the mirror record")
                    fields = cast(dict[str, object], json.loads(work.read_text()))
                    _ = work.write_text(json.dumps({**fields, "user_note": "keep this work"}))
                elif state != "clean":
                    _ = work.write_text("keep this work")
                result = scratch.remove_task_copy(checkout, task, time.time())
                if state == "clean":
                    self.assertIsInstance(result, scratch.RemovedCopy)
                    self.assertFalse(checkout.exists())
                else:
                    self.assertIsInstance(result, scratch.KeptFolder)
                    assert isinstance(result, scratch.KeptFolder)
                    self.assertTrue(checkout.is_dir())
                    self.assertIn("uncommitted changes", result.reason)
                    self.assertIn("keep this work", work.read_text())
                    self.assertFalse(scratch.removal_mark(checkout).exists())

    def test_removal_keeps_the_clone_when_a_read_only_account_denies_trust_removal(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:denied-trust")
        _ = self.enterContext(fake_cargo_output_roots(CargoOutputRoots(checkout, checkout / "target", checkout / "target")))
        blocked = paths[1]
        blocked.chmod(0o444)
        blocked.parent.chmod(0o555)
        try:
            with self.assertRaisesRegex(scratch.ScratchError, "PermissionError") as failure:
                _ = scratch.remove_task_copy(checkout, "gate:denied-trust", time.time())
            self.assertTrue(checkout.is_dir())
            self.assertFalse(scratch.removal_mark(checkout).exists())
            self.assertIn(str(blocked), str(failure.exception))
            self.assertIn(str(checkout.resolve()), self.trust_projects(blocked))
        finally:
            blocked.parent.chmod(0o755)
            blocked.chmod(0o640)
        self.assertTrue(scratch.end_copy(checkout, "gate:denied-trust", time.time()))
        self.assertFalse(checkout.exists())
        self.assertFalse(scratch.removal_mark(checkout).exists())
        for path in paths:
            self.assertNotIn(str(checkout.resolve()), self.trust_projects(path))

    def test_removal_rechecks_unsaved_work_after_a_denied_trust_write(self) -> None:
        paths = self.clone_trust_files()
        task = "gate:retry-unsaved"
        checkout = copies.clone(self.source, task)
        _ = self.enterContext(fake_cargo_output_roots(CargoOutputRoots(checkout, checkout / "target", checkout / "target")))
        blocked = paths[1]
        blocked.chmod(0o444)
        blocked.parent.chmod(0o555)
        work = checkout / "new-work.txt"
        try:
            with self.assertRaisesRegex(scratch.ScratchError, "PermissionError"):
                _ = scratch.remove_task_copy(checkout, task, time.time())
            self.assertTrue(checkout.is_dir())
            record = scratch.task_of(checkout)
            assert isinstance(record, copy_record.Registered)
            self.assertEqual(record.fields["claude_trust_folder"], str(checkout.resolve()))
            _ = work.write_text("work written after the failed trust update")
        finally:
            blocked.parent.chmod(0o755)
            blocked.chmod(0o640)
        result = scratch.remove_task_copy(checkout, task, time.time())
        self.assertIsInstance(result, scratch.KeptFolder)
        assert isinstance(result, scratch.KeptFolder)
        self.assertEqual(work.read_text(), "work written after the failed trust update")
        self.assertIn("uncommitted changes", result.reason)
        self.assertFalse(scratch.removal_mark(checkout).exists())
        self.assertIn(str(checkout.resolve()), self.trust_projects(blocked))
        work.unlink()
        self.assertTrue(scratch.end_copy(checkout, task, time.time()))
        self.assertFalse(checkout.exists())
        for path in paths:
            self.assertNotIn(str(checkout.resolve()), self.trust_projects(path))

    def test_removal_rechecks_unsaved_work_after_cargo_review_fails(self) -> None:
        task = "gate:retry-cargo-cleanup"
        checkout = copies.clone(self.source, task)
        cache = self.base / "external-cargo-output"
        cache.mkdir()
        _ = (cache / "output").write_text("saved build output")
        roots = CargoOutputRoots(checkout, checkout / "target", cache)
        _ = self.enterContext(fake_cargo_output_roots(roots))
        with mock.patch.object(scratch, "cargo_checkout_peers", return_value=()):
            with (mock.patch.object(removal_guard.RemovalList, "publish", side_effect=OSError("Cargo review failed")),
                  self.assertRaisesRegex(OSError, "Cargo review failed")):
                _ = scratch.remove_task_copy(checkout, task, time.time())
            self.assertTrue(checkout.is_dir())
            self.assertTrue(scratch.cargo_removal_mark(checkout).exists())
            work = checkout / "new-work.txt"
            _ = work.write_text("work written after Cargo review failed")

            result = scratch.remove_task_copy(checkout, task, time.time())
            self.assertIsInstance(result, scratch.KeptFolder)
            assert isinstance(result, scratch.KeptFolder)
            self.assertEqual(work.read_text(), "work written after Cargo review failed")
            self.assertIn("uncommitted changes", result.reason)
            self.assertFalse(scratch.removal_mark(checkout).exists())
            self.assertTrue(scratch.cargo_removal_mark(checkout).exists())
            self.assertEqual((cache / "output").read_text(), "saved build output")

            work.unlink()
            self.assertTrue(scratch.end_copy(checkout, task, time.time()))
        self.assertFalse(checkout.exists())
        self.assertEqual((cache / "output").read_text(), "saved build output")
        [plan] = (Path.home() / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
        [line] = plan.read_text().splitlines()
        row = removal_guard.ListedEntry.parse(line)
        self.assertEqual((row.tool, row.path, row.fingerprint), (removal_guard.Tool.CARGO, cache, ""))
        self.assertFalse(scratch.removal_mark(checkout).exists())
        self.assertFalse(scratch.cargo_removal_mark(checkout).exists())

    def test_removal_retries_with_only_the_external_mark_and_changes_no_account_file(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:retry-trust")
        self.add_clone_project_settings(checkout, paths)

        def stopped(folder: Path) -> None:
            (folder / copy_record.RECORD).unlink()
            raise OSError("stopped removal")

        with mock.patch.object(scratch, "remove", side_effect=stopped):
            with self.assertRaisesRegex(OSError, "stopped removal"):
                scratch.remove_marked(checkout)
        self.assertTrue(scratch.removal_mark(checkout).exists())
        self.assert_clone_project_removed(checkout, paths)
        before = {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths}
        scratch.remove_marked(checkout)
        self.assertFalse(checkout.exists())
        self.assertFalse(scratch.removal_mark(checkout).exists())
        self.assertEqual({path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths}, before)

    def test_clone_records_the_trust_key_before_writing_account_files(self) -> None:
        paths = self.clone_trust_files()
        before = {path: path.read_bytes() for path in paths}
        with mock.patch.object(accounts, "set_claude_folder_trust", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _ = copies.clone(self.source, "gate:stop-before-trust")
        folder = next(folder.path for folder in scratch.folders() if folder.task == "gate:stop-before-trust")
        record = scratch.task_of(folder)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["claude_trust_folder"], str(folder.resolve()))
        self.assertTrue(scratch.end_copy(folder, "gate:stop-before-trust", time.time()))
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_removal_without_a_recorded_trust_key_keeps_account_trust(self) -> None:
        paths = self.clone_trust_files(())
        checkout = copies.clone(self.source, "gate:no-trust-field")
        self.assertIsInstance(accounts.set_claude_folder_trust(checkout, trusted=True), accounts.FolderTrustComplete)
        before = {path: path.read_bytes() for path in paths}
        self.assertTrue(scratch.end_copy(checkout, "gate:no-trust-field", time.time()))
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_clone_trust_key_survives_task_transfer_and_renewal(self) -> None:
        paths = self.clone_trust_files()
        checkout = copies.clone(self.source, "gate:original")
        scratch.hand_over(checkout, "next-unit", "gate:transferred")
        scratch.renew(checkout)
        self.assert_clone_trust(checkout, paths)
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        fields = scratch.fields_for_task(record.fields, "gate:another")
        self.assertEqual(fields["claude_trust_folder"], str(checkout.resolve()))

    def test_clone_keeps_a_commit_that_exists_only_in_its_shared_source(self) -> None:
        source, commit = self.shared_source_commit()
        checkout = copies.clone(source, task="gate:shared-source")
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), commit)
        self.assertEqual((checkout / "tracked.txt").read_text(), "shared source commit\n")
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["source_commit"], commit)

    def test_workspace_selects_a_detached_commit_that_exists_only_in_its_shared_source(self) -> None:
        source, commit = self.shared_source_commit()
        with registered_workspace(self.owner_id, source, commit, name="detached", branch="worker") as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), commit)
            self.assertEqual((tree / "tracked.txt").read_text(), "shared source commit\n")
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertEqual(record.fields["source_commit"], commit)

    def test_clone_cli_with_one_until_value_ends_only_the_selected_clone(self) -> None:
        checkouts: list[Path] = []
        records: list[copy_record.Registered] = []
        for name in ("first", "second"):
            result = self.cli("clone", str(self.source), "--until", "2099-01-01 09:30", "--name", name)
            self.assertEqual(result.returncode, 0, result.stderr)
            checkout = Path(result.stdout.strip())
            record = scratch.task_of(checkout)
            assert isinstance(record, copy_record.Registered)
            checkouts.append(checkout)
            records.append(record)
        self.assertNotEqual(records[0].task, records[1].task)

        self.assertEqual([entry.path for entry in scratch.end(records[0].task)], [checkouts[0]])
        self.assertTrue(checkouts[0].is_dir())
        self.assertEqual((checkouts[1] / "tracked.txt").read_text(), "source HEAD\n")
        self.assertEqual(self.git(checkouts[1], "rev-parse", "HEAD"), self.head)
        self.assertEqual(scratch.task_of(checkouts[1]), records[1])

    def test_clone_through_symlink_scratch_root(self) -> None:
        alias = self.symlink_scratch_root()
        result = self.cli("clone", str(self.source), "--task", "gate:symlink", "--name", "camera")
        self.assertEqual(result.returncode, 0, result.stderr)
        checkout = Path(result.stdout.strip())
        self.assertFalse(checkout.is_relative_to(alias))
        self.assertEqual(checkout.parent, self.base / "build/checkout/copy-owner")
        self.assertEqual(checkout, checkout.resolve())
        self.assertEqual(self.git(checkout, "rev-parse", "--absolute-git-dir"),
                         str((checkout / ".git").resolve()))
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.head)
        self.assertEqual((checkout / "tracked.txt").read_text(), "source HEAD\n")
        self.assertEqual([entry.path for entry in scratch.end("gate:symlink")], [checkout])
        self.assertTrue(checkout.is_dir())

    def test_symlink_scratch_clone_refuses_foreign_git_directory(self) -> None:
        _ = self.symlink_scratch_root()
        checkout = copies.clone(self.source, task="gate:foreign")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.source / ".git")}):
            with self.assertRaisesRegex(copies.CopyError, "Git directory is .*expected"):
                copies.initialize_git(checkout, self.source)
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.head)

    def test_symlink_scratch_clone_refuses_symlink_git_directory(self) -> None:
        _ = self.symlink_scratch_root()
        checkout = copies.clone(self.source, task="gate:git-link")
        metadata = checkout / ".git"
        saved = checkout / "saved-git"
        _ = metadata.rename(saved)
        metadata.symlink_to(saved, target_is_directory=True)
        with self.assertRaisesRegex(copies.CopyError, "must own its .git directory"):
            copies.initialize_git(checkout, self.source)

    def test_apply_changes_through_symlink_scratch_root(self) -> None:
        _ = self.symlink_scratch_root()
        checkout = copies.clone(self.source, task="gate:apply-link")
        _ = (self.source / "untracked.txt").write_text("new file\n")
        _ = copies.apply_changes(checkout, self.source, self.head)
        self.assertEqual((checkout / "untracked.txt").read_text(), "new file\n")

    def test_borrower_order_resolves_stored_git_directory(self) -> None:
        alias = self.symlink_scratch_root()
        with registered_workspace(self.owner_id, self.source, self.head, name="a-parent", branch="parent") as parent:
            pass
        with registered_workspace(self.owner_id, parent, self.head, name="z-child", branch="child") as child:
            pass
        link = alias / "parent"
        link.symlink_to(parent, target_is_directory=True)
        _ = scratch.update_record(child, lambda record: {
            **(record.fields if isinstance(record, copy_record.Registered) else {}),
            "borrows_from": str(link / ".git"),
        })
        self.assertEqual([tree for tree, _ in copies.owned_workspaces(self.owner_id)], [child, parent])

    def test_first_use_owns_git_and_never_changes_source_branch(self) -> None:
        _ = self.git(self.source, "status", "--porcelain")
        before = {key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}
        source_index = (self.source / ".git/index").read_bytes()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertTrue(tree.is_relative_to(self.gates))
            self.assertFalse((tree / "target").is_symlink())
            self.assertTrue((tree / ".git").is_file())
            self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"), str(self.source / ".git"))
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            self.assertEqual(self.git(tree, "branch", "--show-current"), "")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
        self.assertEqual({key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}, before)
        self.assertEqual((self.source / ".git/index").read_bytes(), source_index)
        self.assertEqual(self.git(self.source, "rev-parse", "main"), self.head)

    def test_copies_use_upstream_url_and_tracking_refs_instead_of_local_branches(self) -> None:
        _ = self.git(self.source, "branch", "builds", self.head)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/builds", self.published)
        origin = self.git(self.source, "remote", "get-url", "origin")
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace(self.owner_id, self.source, self.head,
                                                         name="upstream", branch="worker")),
                     copies.clone(self.source, task="gate:upstream", word="upstream")]
            for tree in trees:
                with self.subTest(tree=tree):
                    if tree == trees[0]:
                        self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                         str(self.source / ".git"))
                        self.assertEqual(self.git(tree, "remote", "get-url", "origin"),
                                         self.git(self.source, "remote", "get-url", "origin"))
                        self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                        self.assertEqual(self.git(tree, "branch", "--show-current"), "")
                        continue
                    self.assertEqual(self.git(tree, "remote", "get-url", "origin"), origin)
                    self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                    self.assertNotEqual(self.git(tree, "rev-parse", "origin/builds"),
                                        self.git(self.source, "rev-parse", "builds"))
                    self.assertEqual(self.git(tree, "remote", "get-url", "source"), str(self.source))
                    self.assertEqual(self.git(tree, "config", "--get-all", "remote.source.fetch"),
                                     "+refs/heads/*:refs/remotes/source/*")
                    self.assertEqual(self.git(tree, "rev-parse", "source/builds"), self.head)
                    self.assertIsNone(scratch.repo_problem(tree))
                    self.assertEqual((tree / ".git/objects/info/alternates").read_text().strip(),
                                     str(self.source / ".git/objects"))

    def test_existing_copies_heal_local_origin_and_prune_local_branch_refs(self) -> None:
        _ = self.git(self.source, "branch", "builds", self.head)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/builds", self.published)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as standing:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="heal", branch="worker") as workspace:
            pass
        for tree in (workspace,):
            _ = self.git(tree, "remote", "set-url", "origin", str(self.source))
            _ = self.git(tree, "update-ref", "refs/remotes/origin/builds", self.head)
            _ = self.git(tree, "update-ref", "refs/remotes/origin/local-only", self.head)
            _ = self.git(tree, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/builds")
            _ = self.git(tree, "remote", "remove", "source")
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace(self.owner_id, self.source, self.head,
                                                         name="heal", branch="worker"))]
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[1], workspace)
            for tree in trees:
                with self.subTest(tree=tree):
                    if tree == trees[0]:
                        self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                         str(self.source / ".git"))
                        self.assertEqual(self.git(tree, "remote", "get-url", "origin"),
                                         self.git(self.source, "remote", "get-url", "origin"))
                        self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                        self.assertEqual(self.git(tree, "branch", "--show-current"), "")
                        continue
                    self.assertEqual(self.git(tree, "remote", "get-url", "origin"),
                                     self.git(self.source, "remote", "get-url", "origin"))
                    self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)
                    self.assertEqual(self.git(tree, "for-each-ref", "--format=%(refname) %(objectname)",
                                              "refs/remotes/origin"),
                                     self.git(self.source, "for-each-ref", "--format=%(refname) %(objectname)",
                                              "refs/remotes/origin"))
                    self.assertEqual(self.git(tree, "remote", "get-url", "source"), str(self.source))
                    self.assertEqual(self.git(tree, "rev-parse", "source/builds"), self.head)
                    self.assertIsNone(scratch.repo_problem(tree))
        for tree in (workspace,):
            self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.published)

    def test_origin_head_is_copied_only_when_the_source_records_it(self) -> None:
        _ = self.git(self.source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "origin/HEAD"), self.published)
        _ = self.git(self.source, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(self.git(tree, "for-each-ref", "--format=%(refname)",
                                      "refs/remotes/origin/HEAD"), "")

    def test_end_of_use_refreshes_source_branches_for_the_copy_sweep(self) -> None:
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace(self.owner_id, self.source, self.head,
                                                         name="saved", branch="worker"))]
            incoming = self.incoming()
        self.assertTrue(trees[0].exists())
        for tree in trees[1:]:
            with self.subTest(tree=tree):
                self.assertEqual(self.git(tree, "rev-parse", "source/incoming"), incoming)
                self.assertIsNone(scratch.repo_problem(tree))

    def test_source_without_origin_keeps_local_url_and_branch_tracking(self) -> None:
        _ = self.git(self.source, "remote", "remove", "origin")
        _ = self.git(self.source, "branch", "builds", self.head)
        with registered_workspace(self.owner_id, self.source, self.head, name="no-origin", branch="no-origin") as tree:
            self.assertEqual(self.git(tree, "remote", "get-url", "origin"), str(self.source))
            self.assertEqual(self.git(tree, "rev-parse", "origin/builds"), self.head)
            self.assertEqual(self.git(tree, "remote", "get-url", "source"), str(self.source))
            self.assertEqual(self.git(tree, "rev-parse", "source/builds"), self.head)

    def test_warm_copies_refresh_moved_and_deleted_refs_without_a_new_head(self) -> None:
        _ = self.git(self.source, "branch", "retired", self.head)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/retired", self.published)
        with copies.standing("verify-unit", self.source, copies.CommittedSource(self.head)) as standing:
            pass
        with registered_workspace("verify-unit", self.source, self.head, name="refs", branch="worker") as workspace:
            pass
        _ = self.git(self.source, "branch", "-D", "retired")
        _ = self.git(self.source, "update-ref", "-d", "refs/remotes/origin/retired")
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/main", self.head)
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing("verify-unit", self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace("verify-unit", self.source, self.head,
                                                         name="refs", branch="worker"))]
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[1], workspace)
            for tree in trees:
                with self.subTest(tree=tree):
                    self.assertEqual(self.git(tree, "rev-parse", "origin/main"), self.head)
                    self.assertEqual(self.git(tree, "for-each-ref", "--format=%(refname)",
                                              "refs/remotes/source/retired", "refs/remotes/origin/retired"), "")
                    self.assertEqual((tree / "tracked.txt").read_text(), "source HEAD\n")

    def test_warm_copies_remove_tracking_refs_after_source_objects_are_pruned(self) -> None:
        retired = self.incoming()
        with copies.standing("verify-unit", self.source, copies.CommittedSource(self.head)) as standing:
            pass
        with registered_workspace("verify-unit", self.source, self.head, name="pruned", branch="worker") as workspace:
            pass
        _ = self.git(self.source, "branch", "-D", "incoming")
        _ = self.git(self.source, "reflog", "expire", "--expire=now", "--all")
        _ = self.git(self.source, "gc", "--prune=now")
        with ExitStack() as stack:
            trees = [stack.enter_context(copies.standing("verify-unit", self.source, copies.CommittedSource(self.head))),
                     stack.enter_context(registered_workspace("verify-unit", self.source, self.head,
                                                         name="pruned", branch="worker"))]
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[0], standing)
            self.assertEqual(trees[1], workspace)
            for tree in trees[1:]:
                with self.subTest(tree=tree):
                    fetched = subprocess.run(["git", "-C", str(tree), "fetch", "--quiet", "source"],
                                             capture_output=True, text=True, timeout=10)
                    self.assertEqual(fetched.returncode, 0, fetched.stderr)
                    listed = subprocess.run(["git", "-C", str(tree), "for-each-ref",
                                             "--format=%(refname) %(objectname)"],
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(listed.returncode, 0, listed.stderr)
                    self.assertEqual(listed.stderr, "")
                    self.assertNotIn("refs/remotes/source/incoming", listed.stdout)
                    self.assertNotIn(retired, listed.stdout)
                    self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
                    self.assertEqual((tree / "tracked.txt").read_text(), "source HEAD\n")

    def test_new_commit_reuses_tree_keeps_unchanged_mtime_and_target(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            stable = tree / "stable.txt"
            os.utime(stable, ns=(1_500_000_000_000_000_000, 1_500_000_000_000_000_000))
            # Keep this an unchanged tracked file after arranging its sentinel timestamp.
            _ = self.git(tree, "update-index", "--refresh")
            unchanged_mtime = stable.stat().st_mtime_ns
            cache = tree / "target/debug/compiled"
            cache.parent.mkdir(parents=True, exist_ok=True)
            _ = cache.write_bytes(b"warm build output")
            _ = (tree / "leftover.txt").write_text("remove untracked work\n")
        _ = (self.source / "tracked.txt").write_text("new commit\n")
        _ = self.git(self.source, "commit", "-qam", "next source commit")
        next_commit = self.git(self.source, "rev-parse", "HEAD")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual(reused, tree)
            self.assertEqual(self.git(reused, "rev-parse", "HEAD"), next_commit)
            self.assertEqual((reused / "stable.txt").stat().st_mtime_ns, unchanged_mtime)
            self.assertEqual(cache.read_bytes(), b"warm build output")
            self.assertFalse((tree / "leftover.txt").exists())
            self.assertEqual(self.git(reused, "status", "--porcelain"), "")
        self.assertIn(scratch.CACHE_TAG_SIGNATURE, (tree / "target/CACHEDIR.TAG").read_text())
        self.assertTrue((tree / "target" / scratch.USE_STAMP).is_file())

    def test_held_first_tree_sends_second_caller_to_second_tree(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(second, first.with_name('2'))
                self.assertEqual(build_folders.build_folder_state(first), 'held')
                self.assertEqual(build_folders.build_folder_state(second), 'held')
            self.assertEqual(build_folders.build_folder_state(second), 'free')

    def test_configured_root_contains_only_the_two_standing_checkouts(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(first, self.gates / '1')
                self.assertEqual(second, self.gates / '2')
                self.assertEqual(sorted(path.name for path in self.gates.iterdir() if path.is_dir()),
                                 ['1', '2'])
                for tree in (first, second):
                    self.assertTrue((tree / '.git').is_file())
                    self.assertTrue((tree / 'tracked.txt').is_file())
                    self.assertEqual(self.lease(tree)['unit'], tree.parent.name)

    def test_copies_settings_select_the_fixture_or_the_code_checkout(self) -> None:
        path, values = remote_copy_records.config_settings()
        self.assertEqual(path, self.configuration)
        self.assertEqual(values["remote_registry"], str(self.base / "remote-mirrors"))
        with mock.patch.dict(os.environ):
            del os.environ["CONF_DIR"]
            path, _ = remote_copy_records.config_settings()
        self.assertEqual(path, Path(copies.__file__).resolve().parents[2] / "config/copies.conf")

    def test_missing_or_invalid_required_configuration_refuses_before_clone(self) -> None:
        variants = [
            {**self.settings, key: value}
            for key, value in (("remote_registry", ""),
                               ("git_timeout_seconds", "0"), ("git_timeout_seconds", "nan"),
                               ("guard_timeout_seconds", "inf"))
        ]
        variants.extend({key: value for key, value in self.settings.items() if key != missing}
                        for missing in ("remote_registry", "git_timeout_seconds", "guard_timeout_seconds"))
        for settings in variants:
            with self.subTest(settings=settings):
                self.write_config(settings)
                result = self.run_cli()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.gates.exists())
        for legacy in ("absent", "empty", "relative"):
            with self.subTest(legacy_root=legacy):
                settings = {key: value for key, value in self.settings.items() if key != "root"}
                if legacy != "absent":
                    settings["root"] = "" if legacy == "empty" else "unused-relative-root"
                self.write_config(settings)
                result = self.run_cli()
                self.assertEqual(result.returncode, 0, result.stderr)
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    self.assertEqual(tree, self.gates / "1")

    def test_copy_roots_use_build_folders(self) -> None:
        scratch_root = self.base / "configured-scratch"
        workspace_root = self.base / "configured-workspaces"
        configuration = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        _ = configuration.write_text(f"roots.scratch={scratch_root}\nroots.workspace={workspace_root}\n", encoding="utf-8")
        environment = {key: value for key, value in os.environ.items()
                       if key not in (copy_record.ROOT_ENV, copy_record.COPIES_ENV)}
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertEqual(remote_copy_records.load_config().remote_registry, self.base / "remote-mirrors")
            self.assertEqual(copy_record.root(), scratch_root)
            self.assertEqual(copy_record.copies_root(), workspace_root)

    def test_linked_source_uses_canonical_repository_folder_name(self) -> None:
        linked = self.base / "linked-worktree"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.published)
        with copies.standing(self.owner_id, linked, copies.CommittedSource("HEAD")) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.published)
            self.assertTrue((tree / ".git").is_file())

    def test_main_worktree_and_local_clones_share_the_upstream_identity(self) -> None:
        linked = self.base / "worktree"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.head)
        checkout = self.base / "clone/checkout"
        reload = self.base / "clone/reload"
        for path, origin in ((checkout, self.source), (reload, checkout)):
            _ = self.git(self.base, "clone", "-q", str(origin), str(path))
        _ = self.git(self.source, "remote", "set-url", "origin", "git@example.invalid:team/project.git")
        for source in (self.source, linked, checkout, reload):
            with self.subTest(source=source):
                self.assertEqual(copies.repository_name(source), "project")
        _ = self.git(reload, "remote", "set-url", "origin", checkout.as_uri())
        self.assertEqual(copies.repository_name(reload), "project")
        _ = self.git(self.source, "remote", "set-url", "origin", "work:team/project.git")
        _ = self.git(self.source, "remote", "set-url", "--add", "origin", "ssh://backup.invalid/project.git")
        _ = self.git(self.source, "config", "url.ssh://fallback.invalid/.insteadOf", "work:")
        _ = self.git(self.source, "config", "url.ssh://preferred.invalid/team/.insteadOf", "work:team/")
        resolved = self.git(self.source, "remote", "get-url", "origin")
        self.assertEqual(resolved, "ssh://preferred.invalid/team/project.git")
        self.assertEqual(copies.origin_url(self.source), resolved)

    def test_clone_folder_uses_the_upstream_name_of_a_local_origin(self) -> None:
        reload = self.base / "reload"
        _ = self.git(self.base, "clone", "-q", str(self.source), str(reload))
        _ = self.git(self.source, "remote", "set-url", "origin", "git@example.invalid:team/project.git")
        clone = copies.clone(reload, "gate:upstream", owner="copy-owner")
        self.assertEqual(clone.parent, copy_record.build_root() / "project/copy-owner")
        record = scratch.task_of(clone)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["clone_repository"], "project")

    def test_repository_without_origin_uses_main_checkout_name(self) -> None:
        _ = self.git(self.source, "remote", "remove", "origin")
        linked = self.base / "worktree"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.head)
        bare = self.base / "bare.git"
        _ = self.git(self.base, "clone", "-q", "--bare", str(self.source), str(bare))
        _ = self.git(bare, "remote", "remove", "origin")
        bare_linked = self.base / "bare-worktree"
        _ = self.git(bare, "worktree", "add", "--detach", str(bare_linked), self.head)
        for source, main in ((self.source, self.source), (linked, self.source),
                             (bare, bare), (bare_linked, bare)):
            with self.subTest(source=source):
                self.assertEqual(copies.main_checkout(source), main)
                self.assertEqual(copies.repository_name(source), main.name)

    def test_relative_origin_uses_the_main_checkout_from_each_worktree(self) -> None:
        _ = self.git(self.source, "remote", "set-url", "origin", "../origin.git")
        upstream = self.source.parent / "origin.git"
        _ = self.git(upstream, "remote", "set-url", "origin", "git@example.invalid:team/widget.git")
        linked = self.base / "worktrees" / "unit"
        _ = self.git(self.source, "worktree", "add", "--detach", str(linked), self.head)
        for source in (self.source, linked):
            with self.subTest(source=source), copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
                self.assertEqual(tree.name, "1")
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_separate_git_directory_uses_the_main_checkout_origin(self) -> None:
        main = self.base / "widget"
        metadata = self.base / "state" / "widget-index"
        metadata.parent.mkdir()
        _ = self.git(self.base, "clone", "-q", "--separate-git-dir", str(metadata), str(self.source), str(main))
        _ = self.git(main, "remote", "set-url", "origin", "https://example.invalid/widget.git")
        self.assertEqual(copies.repository_name(main), "widget")
        # Linked worktrees need the main path recorded when Git metadata lives elsewhere.
        _ = self.git(main, "config", "core.worktree", str(main))
        linked = self.base / "separate-worktree"
        _ = self.git(main, "worktree", "add", "--detach", str(linked), "HEAD")
        for source in (main, linked):
            with self.subTest(source=source), copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
                self.assertEqual(copies.main_checkout(source), main)
                self.assertEqual(tree.name, "1")
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_gate_borrows_the_last_store_and_keeps_source_commits_after_clones_are_deleted(self) -> None:
        first, second = self.base / "first", self.base / "second"
        for checkout, source in ((first, self.source), (second, first)):
            _ = self.git(self.base, "clone", "--shared", "-q", str(source), str(checkout))
        # Git resolves a relative alternate from the object store that contains it.
        _ = (second / ".git/objects/info/alternates").write_text(
            os.path.relpath(first / ".git/objects", second / ".git/objects") + "\n")
        _ = (second / "only-in-source.txt").write_text("source-only object\n")
        _ = self.git(second, "add", "only-in-source.txt")
        _ = self.git(second, "commit", "-qm", "source-only commit")
        commit = self.git(second, "rev-parse", "HEAD")
        linked = self.base / "linked"
        _ = self.git(second, "worktree", "add", "--detach", str(linked), commit)
        for source in (second, linked):
            with self.subTest(source=source), copies.standing(self.owner_id, source, copies.CommittedSource(commit)) as tree:
                self.assertEqual(self.git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                 str(self.source / ".git"))
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), commit)
                saved = copies.clone(tree, task="gate:retained-proof")
        shutil.rmtree(first)
        shutil.rmtree(second)
        self.assertEqual(self.git(saved, "rev-list", "--objects", "--all", "--quiet"), "")
        self.assertEqual(self.git(saved, "show", "HEAD:only-in-source.txt"), "source-only object")

    def test_gate_copies_a_registered_scratch_store_without_alternates(self) -> None:
        source = copies.clone(self.source, task="gate:independent")
        _ = self.git(source, "repack", "-a", "-d")
        (source / ".git/objects/info/alternates").unlink()
        with copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
            self.assertFalse((tree / ".git/objects/info/alternates").exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            saved = copies.clone(tree, task="gate:retained-proof")
        shutil.rmtree(source)
        self.assertEqual(self.git(saved, "rev-list", "--objects", "--all", "--quiet"), "")
        self.assertEqual(self.git(saved, "show", "HEAD:tracked.txt"), "source HEAD")

    def test_gate_copies_a_registered_store_with_multiple_alternates_without_borrowing(self) -> None:
        source = copies.clone(self.source, task="gate:multiple-alternates")
        _ = (source / ".git/objects/info/alternates").write_text(
            str(self.source / ".git/objects") + "\n" + str(self.base / "origin.git/objects") + "\n")
        with copies.standing(self.owner_id, source, copies.CommittedSource("HEAD")) as tree:
            self.assertFalse((tree / ".git/objects/info/alternates").exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            saved = copies.clone(tree, task="gate:retained-proof")
        shutil.rmtree(source)
        self.assertEqual(self.git(saved, "rev-list", "--objects", "--all", "--quiet"), "")
        self.assertEqual(self.git(saved, "show", "HEAD:tracked.txt"), "source HEAD")

    def test_local_origin_cycle_refuses_a_gate(self) -> None:
        other = self.base / "other-clone"
        _ = self.git(self.base, "clone", "-q", str(self.source), str(other))
        _ = self.git(self.source, "remote", "set-url", "origin", str(other))
        with self.assertRaisesRegex(copies.CopyError, "local origins form a cycle"):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")):
                self.fail("a local origin cycle started a gate")

    def test_repository_removal_keeps_workspace_identity_after_source_deletion(self) -> None:
        _ = self.git(self.source, "remote", "set-url", "origin", "git@example.invalid:team/widget.git")
        selector = self.base / "selector"
        _ = self.git(self.base, "clone", "-q", str(self.source), str(selector))
        _ = self.git(selector, "remote", "set-url", "origin", "git@example.invalid:team/widget.git")
        with registered_workspace(self.owner_id, self.source, "HEAD", name="worker", branch="worker") as tree:
            pass
        _ = self.git(tree, "repack", "-a", "-d")
        (tree / ".git/objects/info/alternates").unlink()
        shutil.rmtree(self.source)
        result = self.cli("remove", "--repo", str(selector))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())

    def test_remove_reports_a_filesystem_failure_as_a_copy_error(self) -> None:
        with registered_workspace(self.owner_id, self.source, 'HEAD', name='removal', branch='removal') as tree:
            pass
        with mock.patch.object(scratch, 'remove', side_effect=OSError('removal interrupted')):
            with self.assertRaisesRegex(copies.CopyError, 'removal interrupted'):
                copies.remove_trees(self.owner_id)
        self.assertTrue(tree.exists())
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.Registered)
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.NotRegistered)

    def test_new_editable_workspace_points_to_the_worktree_tool(self) -> None:
        destination = copies.workspace_path(self.owner_id, self.source, "new-editor")
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    destination.mkdir(parents=True)
                with (self.assertRaisesRegex(copies.CopyError, "worktrees.py make <repo> <unit> <short-name>"),
                      copies.workspace(self.owner_id, self.source, self.head, name="new-editor", branch="editor")):
                    self.fail("an unregistered workspace reached the caller")
                self.assertEqual(destination.exists(), present)
                if present:
                    self.assertEqual(list(destination.iterdir()), [])

    def test_workspace_records_ownership_and_preserves_edits_on_resume(self) -> None:
        name = "crate-run-package"
        branch = "style-crate/run/package"
        with registered_workspace(self.owner_id, self.source, self.head, name=name, branch=branch) as tree:
            record = scratch.task_of(tree)
            self.assertIsInstance(record, copy_record.Registered)
            assert isinstance(record, copy_record.Registered)
            self.assertEqual(record.fields["owner_unit"], self.owner_id)
            self.assertEqual(record.fields["source_commit"], self.head)
            self.assertEqual(record.fields["borrows_from"], str(self.source / ".git"))
            self.assertEqual(self.git(tree, "rev-parse", "--absolute-git-dir"), str(tree / ".git"))
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
            _ = (tree / "tracked.txt").write_text("pending recovery\n")
            _ = self.git(tree, "add", "tracked.txt")
            _ = (tree / "untracked.txt").write_text("pending file\n")
            with scratch.busy_locks(tree, create=False) as idle:
                self.assertFalse(idle)
            with self.assertRaisesRegex(copies.CopyError, "busy"):
                with registered_workspace(self.owner_id, self.source, self.head, name=name, branch=branch):
                    self.fail("a concurrent caller entered the workspace")
        with copies.workspace(self.owner_id, self.source, self.head, name=name, branch=branch) as resumed:
            self.assertEqual(resumed, tree)
            self.assertEqual((resumed / "tracked.txt").read_text(), "pending recovery\n")
            self.assertEqual(self.git(resumed, "diff", "--cached", "--name-only"), "tracked.txt")
            self.assertTrue((resumed / "untracked.txt").is_file())
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.head)

    def test_workspace_retries_each_initialization_boundary_without_resetting_finished_edits(self) -> None:
        for boundary in ("registration", "clone", "checkout", "config"):
            with self.subTest(boundary=boundary):
                tree = copies.workspace_path(self.owner_id, self.source, boundary)
                original_git = copies.git
                original_register = scratch.register_copy
                interrupted = False
                def register(path: Path, **fields: str) -> None:
                    nonlocal interrupted
                    original_register(path, **fields)
                    if boundary == "registration" and not interrupted:
                        interrupted = True
                        raise RuntimeError("interrupted init")
                def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
                    nonlocal interrupted
                    result = original_git(repo, *arguments, data=data)
                    match = ((boundary == "clone" and "clone" in arguments)
                             or (boundary == "checkout" and "checkout" in arguments)
                             or (boundary == "config" and repo == tree and len(arguments) == 3
                                 and arguments[:2] == ("config", "user.email")))
                    if match and not interrupted:
                        interrupted = True
                        raise RuntimeError("interrupted init")
                    return result
                with mock.patch.object(scratch, "register_copy", side_effect=register), mock.patch.object(copies, "git", side_effect=git):
                    with self.assertRaisesRegex(RuntimeError, "interrupted init"):
                        with registered_workspace(self.owner_id, self.source, self.head, name=boundary, branch="worker"):
                            self.fail("initialization reached the caller")
                record = scratch.task_of(tree)
                assert isinstance(record, copy_record.Registered)
                self.assertEqual(record.fields["copy_commit"], "")
                self.assertEqual(copies.workspace_repository(record), copies.repository_name(self.source))
                with registered_workspace(self.owner_id, self.source, self.head, name=boundary, branch="worker") as resumed:
                    self.assertEqual(self.git(resumed, "rev-parse", "HEAD"), self.head)
                    _ = (resumed / "tracked.txt").write_text("finished workspace edit\n")
                with registered_workspace(self.owner_id, self.source, self.head, name=boundary, branch="worker") as resumed:
                    self.assertEqual((resumed / "tracked.txt").read_text(), "finished workspace edit\n")

    def test_workspace_reads_identity_after_the_checkout(self) -> None:
        real_git = copies.git

        def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            result = real_git(repo, *arguments, data=data)
            if arguments[:1] == ("checkout",):
                _ = self.git(self.source, "config", "user.name", "Checkout Hook")
                _ = self.git(self.source, "config", "user.email", "hook@example.invalid")
            return result

        with mock.patch.object(copies, "git", side_effect=git):
            with registered_workspace(self.owner_id, self.source, self.head, name="identity", branch="worker") as tree:
                self.assertEqual(self.git(tree, "config", "user.name"), "Checkout Hook")
                self.assertEqual(self.git(tree, "config", "user.email"), "hook@example.invalid")

    def test_legacy_workspace_keeps_commits_index_journal_and_the_checkout_at_task_end(self) -> None:
        tree = self.base / "old-run/worker"
        tree.mkdir(parents=True)
        copies.initialize_git(tree, self.source)
        _ = self.git(tree, "checkout", "-q", "-B", "worker", self.head)
        _ = (tree / "stable.txt").write_text("legacy commit\n")
        _ = self.git(tree, "commit", "-qam", "legacy worker commit")
        tip = self.git(tree, "rev-parse", "HEAD")
        _ = (tree / "tracked.txt").write_text("legacy index\n")
        _ = self.git(tree, "add", "tracked.txt")
        journal = tree / ".git/style-batch-intent.json"
        _ = journal.write_text("journal\n")
        _ = (tree / "pending.txt").write_text("pending\n")
        with registered_workspace(self.owner_id, self.source, self.head, name="legacy", branch="worker",
                              task="gate:legacy-run", path=tree) as resumed:
            self.assertEqual(resumed, tree)
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), tip)
            self.assertEqual(self.git(tree, "diff", "--cached", "--name-only"), "tracked.txt")
            self.assertEqual(journal.read_text(), "journal\n")
            self.assertEqual((tree / "pending.txt").read_text(), "pending\n")
        with redirect_stderr(io.StringIO()) as errors:
            copies.end_workspaces("gate:legacy-run", [tree])
        self.assertGreater(scratch.holds()[str(tree)]["ended"], 0)
        self.assertIn(f"kept for a manual removal list: {tree} (scratch, task gate:legacy-run ended)", errors.getvalue())
        self.assertEqual(self.git(tree, "rev-parse", "HEAD"), tip)
        self.assertEqual(self.git(tree, "diff", "--cached", "--name-only"), "tracked.txt")
        self.assertEqual(journal.read_text(), "journal\n")
        self.assertEqual((tree / "pending.txt").read_text(), "pending\n")

    def test_legacy_workspace_refuses_matching_relative_urls_for_different_repositories(self) -> None:
        tree = self.base / "old-run/worker"
        tree.mkdir(parents=True)
        copies.initialize_git(tree, self.source)
        _ = self.git(tree, "checkout", "-q", "-B", "worker", self.head)
        _ = self.git(self.base, "clone", "-q", "--bare", str(self.source), str(tree.parent / "origin.git"))
        for repo in (self.source, tree):
            _ = self.git(repo, "remote", "set-url", "origin", "../origin.git")

        with self.assertRaisesRegex(copies.CopyError, "legacy workspace source differs"):
            with registered_workspace(self.owner_id, self.source, self.head, name="legacy", branch="worker", path=tree):
                self.fail("the unrelated workspace reached the caller")

        self.assertIsInstance(scratch.task_of(tree), copy_record.NotRegistered)
        self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git(tree, "remote", "get-url", "origin"), "../origin.git")

    def test_workspace_uses_the_existing_copy_sweep(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.published,
                              name="sweep-package", branch="worker") as tree:
            self.assertIn(tree, list(scratch.copy_paths()))
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertFalse(scratch.end_copy(tree, record.task, time.time()))
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        self.assertTrue(scratch.end_copy(tree, record.task, time.time()))
        self.assertFalse(tree.exists())

        with self.subTest(ended_workspace="unlinked native copy with unsaved work"):
            with registered_workspace(self.owner_id, self.source, self.published,
                                  name="unsaved-sweep-package", branch="worker", task="gate:unlinked-run") as unsaved:
                _ = (unsaved / "pending.txt").write_text("keep unsaved work\n")
            record = scratch.task_of(unsaved)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn("crate_run", record.fields)
            copies.end_workspaces(record.task, [unsaved])
            self.assertTrue(unsaved.exists())
            ended = scratch.task_of(unsaved)
            assert isinstance(ended, copy_record.Registered)
            self.assertEqual(ended.fields["ended_task"], record.task)
            self.assertIsInstance(scratch.lifetime(unsaved), scratch.Ended)
            self.assertEqual((unsaved / "pending.txt").read_text(), "keep unsaved work\n")

    def test_workspace_refuses_another_base_or_branch_without_resetting(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="reserved", branch="worker") as tree:
            _ = (tree / "tracked.txt").write_text("keep these edits\n")
        for revision, branch in ((self.published, "worker"), (self.head, "other")):
            with self.subTest(revision=revision, branch=branch):
                with self.assertRaises(copies.CopyError):
                    with registered_workspace(self.owner_id, self.source, revision, name="reserved", branch=branch):
                        self.fail("a different request entered the workspace")
                self.assertEqual((tree / "tracked.txt").read_text(), "keep these edits\n")

    def test_proof_reuses_its_held_standing_checkout(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            with copies.standing(self.owner_id, tree, copies.CommittedSource(self.head)) as proof:
                self.assertEqual(proof, tree)
                with build_folders.collector_lease(proof, wait=False) as idle:
                    self.assertFalse(idle)
            self.assertEqual([path for path in self.gates.iterdir() if path.is_dir()], [tree])

    def test_worker_proof_uses_the_source_repository_gate_pool(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as frozen:
            with registered_workspace(self.owner_id, self.source, self.head, name="package", branch="worker") as worker:
                with copies.standing(self.owner_id, worker, copies.CommittedSource(self.head)) as proof:
                    self.assertEqual(proof, frozen.with_name("2"))

    def test_apply_uncommitted_captures_staged_unstaged_and_untracked(self) -> None:
        _ = (self.source / "tracked.txt").write_text("staged edit\n")
        _ = self.git(self.source, "add", "tracked.txt")
        _ = (self.source / "stable.txt").write_text("unstaged edit\n")
        _ = (self.source / "untracked.bin").write_bytes(b"binary\x00payload")
        _ = (self.source / "ignored.txt").write_text("ignored\n")
        _ = self.git(self.source, "status", "--porcelain")
        before = {key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}
        source_index = (self.source / ".git/index").read_bytes()
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(self.head, self.source)) as tree:
            self.assertEqual((tree / "tracked.txt").read_text(), "staged edit\n")
            self.assertEqual((tree / "stable.txt").read_text(), "unstaged edit\n")
            self.assertEqual((tree / "untracked.bin").read_bytes(), b"binary\x00payload")
            self.assertFalse((tree / "ignored.txt").exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^"), self.head)
            self.assertEqual(self.git(tree, "log", "-1", "--format=%s"),
                             f"gate: uncommitted {self.source} at {self.head[:7]}")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
        self.assertEqual({key: value for key, value in self.snapshot(self.source).items() if not key.startswith(".git/")}, before)
        self.assertEqual((self.source / ".git/index").read_bytes(), source_index)

    def test_apply_changes_refuses_an_untracked_nested_repository(self) -> None:
        nested = self.source / "nested"
        nested.mkdir()
        _ = self.git(nested, "init", "--quiet")
        _ = (nested / "file").write_text("nested source\n")
        _ = self.git(nested, "add", ".")
        _ = self.git(nested, "commit", "-qm", "nested source")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            with self.assertRaisesRegex(copies.PreparationError, "NestedRepository: nested"):
                _ = copies.apply_changes(tree, self.source, self.head)
            self.assertFalse((tree / "nested").exists())

    def test_apply_changes_error_names_untracked_files(self) -> None:
        _ = (self.source / "untracked.txt").write_text("new source\n")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            with mock.patch.object(copies, "staged_tree", side_effect=copies.PreparationError("fixture failure")):
                with self.assertRaisesRegex(copies.PreparationError, "files: untracked.txt; fixture failure"):
                    _ = copies.apply_changes(tree, self.source, self.head)

    def test_private_capture_timeout_exits_three_and_names_changed_files(self) -> None:
        _ = (self.source / "tracked.txt").write_text("changed source\n")
        _ = (self.source / "untracked.txt").write_text("new source\n")
        real_run = cast(Callable[..., object], subprocess.run)
        for step in ("add", "write-tree"):
            with self.subTest(step=step):
                def timeout_capture(arguments: list[str], **options: object) -> object:
                    if arguments[:3] == ["git", "-C", str(self.source)] and arguments[3] == step:
                        raise subprocess.TimeoutExpired(arguments, float(self.settings["git_timeout_seconds"]))
                    return real_run(arguments, **options)
                with mock.patch("scripts.copies.copies.subprocess.run", side_effect=timeout_capture):
                    result = self.run_cli("--apply-uncommitted", str(self.source))
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("tracked.txt", result.stderr)
                self.assertIn("untracked.txt", result.stderr)
                arguments = "add --all -- ." if step == "add" else "write-tree"
                self.assertIn(f"git {arguments} in {self.source}: timed out after 10 seconds", result.stderr)

    def test_merge_fetches_source_ref_and_creates_a_merge_commit(self) -> None:
        incoming = self.incoming()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head), merge=copies.MergeRevision("incoming")) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^1"), self.head)
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertEqual((tree / "incoming.txt").read_text(), "merged content\n")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")

    def test_apply_precedes_merge(self) -> None:
        incoming = self.incoming()
        _ = (self.source / "untracked.txt").write_text("applied before merge\n")
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(self.head, self.source), merge=copies.MergeRevision("incoming")) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertTrue(self.git(tree, "log", "-1", "--format=%s", "HEAD^1").startswith("gate: uncommitted "))
            self.assertEqual((tree / "untracked.txt").read_text(), "applied before merge\n")

    def test_merge_conflict_exits_three_names_file_and_next_use_resets(self) -> None:
        _ = self.git(self.source, "switch", "-qc", "conflict")
        _ = (self.source / "tracked.txt").write_text("incoming conflict\n")
        _ = self.git(self.source, "commit", "-qam", "conflicting change")
        _ = self.git(self.source, "switch", "-q", "main")
        _ = (self.source / "tracked.txt").write_text("uncommitted conflict\n")
        result = self.run_cli("--apply-uncommitted", str(self.source), "--merge", "conflict")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("tracked.txt", result.stdout + result.stderr)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertEqual((tree / "tracked.txt").read_text(), "source HEAD\n")
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")
            self.assertFalse((tree / ".git/MERGE_HEAD").exists())

    def test_failed_apply_exits_three_releases_lock_and_resets(self) -> None:
        _ = (self.source / "tracked.txt").write_text("patch based on source HEAD\n")
        result = self.run_cli("--commit", self.published, "--apply-uncommitted", str(self.source))
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("tracked.txt", result.stdout + result.stderr)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(tree, self.gates / "1")
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            self.assertEqual(self.git(tree, "status", "--porcelain"), "")

    def test_direct_cargo_uses_the_numbered_copy_and_its_lock(self) -> None:
        cargo = self.base / "cargo"
        _ = cargo.write_text(f"#!{sys.executable}\n" + dedent("""\
            import os
            import sys
            from pathlib import Path

            assert sys.argv[1] == "test"
            assert Path(os.environ["CARGO_TARGET_DIR"]) == Path.cwd() / "target"
            os.fstat(int(os.environ["NUMBERED_COPY_LOCK_FD"]))
            Path(sys.argv[2]).write_text(str(Path.cwd()))
            """))
        cargo.chmod(0o700)
        evidence = self.base / "cargo-cwd"
        result = self.run_cli(command=(str(cargo), "test", str(evidence)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(evidence.read_text().strip()).resolve(), self.gates / "1")

    def test_run_publishes_identical_bytes_after_a_repeat_build(self) -> None:
        program = dedent("""\
            path=$CARGO_TARGET_DIR/debug/artifact
            if [ "$1" = repeat ]; then
                printf 'same artifact' | cmp -s - "$path"
            fi
            mkdir -p "${path%/*}"
            printf 'same artifact' > "$path"
            """)
        cargo = self.base / "cargo"
        _ = cargo.write_text('#!/bin/sh\nexec "$@"\n')
        cargo.chmod(0o700)
        for build in ("first", "repeat"):
            with self.subTest(build=build):
                result = self.run_cli("--publish", "target/debug/artifact",
                                      command=(str(cargo), "sh", "-euc", program, "writer", build))
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = [line for line in result.stdout.splitlines() if line.startswith("published: ")]
                self.assertEqual(len(lines), 1, result.stderr)
                path, commit = lines[0].removeprefix("published: ").rsplit(" ", 1)
                self.assertEqual(commit, self.head)
                self.assertEqual(Path(path).read_bytes(), b"same artifact")


if __name__ == "__main__":
    _ = unittest.main()
