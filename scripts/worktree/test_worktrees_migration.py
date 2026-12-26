"""Test worktrees migration."""
from __future__ import annotations
from dataclasses import replace
import errno
from functools import partial
import fcntl
from itertools import product
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from typing import cast
import unittest
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from scripts.lib import ssh_text
from scripts.buildlog.store import host_name
from scripts.agents import remote
from scripts.build_queue import mac_run
from scripts.herdr import pane_reader, herdr, pane_launch
from scripts.lib import build_folders, conf, git_exclude, git_files, peer_reach, scratch
from scripts.mac_test.mac_ssh_test_support import answer, hidden_exit_codes
from scripts.message import sessions
from scripts.lint import sweep, tmp_sweep
from scripts.lint.memory_test_support import require_prefix_before_legacy, write_config_fixture
from scripts.production import staff
from scripts.worktree import worktree_records, worktrees
from scripts.worktree.worktree_lifecycle_test_support import ALL_WORKTREES, CHECKOUT, WORKTREES
from scripts.worktree.test_worktrees import WorktreeLayoutFixture, use_test_production


NO_PROBE_FDS: frozenset[int] = frozenset()


class WorktreeLifecycleTests(WorktreeLayoutFixture):
    def test_migration_limits_the_dry_run_and_apply_to_listed_worktrees(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        listed = self.add_linked_tree(main, self.trees / "listed", "listed")
        unlisted = self.add_linked_tree(main, self.trees / "origin-fixture-unit-unlisted", "unlisted")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{listed} fixture-unit chosen\n")
        new = self.trees / "origin/fixture-unit/chosen"
        command = self.migration_command("--list", list_file)

        missing_selection = self.command(self.root, self.migration_command("--dry-run"))
        self.assertEqual(missing_selection.returncode, 2, missing_selection.stdout + missing_selection.stderr)
        self.assertIn("specify --list FILE, --all or --repo WORD", missing_selection.stderr)
        for flags in (["--dry-run"], []):
            with self.subTest(flags=flags):
                result = self.command(self.root, [*command, *flags])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                moves = [line for line in result.stdout.splitlines() if line.startswith("move ")]
                self.assertEqual(moves, [f"move {listed} -> {new} | fixture-unit | chosen | list | live-unit"])
                self.assertNotIn(str(unlisted), result.stdout)
                self.assertFalse(unlisted.is_symlink())
                self.assertFalse(os.path.lexists(main / "target"))
                self.assertFalse((self.trees / "origin/fixture-unit/unlisted").exists())
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(listed))
        self.assertTrue(new.is_dir())
        self.assertIn(f"worktree {unlisted}", self.git(main, "worktree", "list", "--porcelain"))

    def test_migration_repo_selects_one_repository(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        tree = self.add_linked_tree(main, self.trees / "origin-fixture-unit-repair", "repair")
        other = self.other_main()
        other_tree = self.add_linked_tree(other, self.trees / "other-fixture-unit-probe", "probe")
        command = self.migration_command("--repo", "origin")
        for flags in (["--dry-run"], []):
            with self.subTest(flags=flags):
                result = self.command(self.root, [*command, *flags])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"main output {main} -> {self.root}/build/origin/main", result.stdout)
                self.assertIn(f"move {tree} -> {self.trees}/origin/fixture-unit/repair |", result.stdout)
                self.assertNotIn(str(other), result.stdout)
                self.assertNotIn(str(other_tree), result.stdout)
        self.assertEqual((main / "target").readlink(), self.root / "build/origin/main")
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(tree))
        self.assertTrue((self.trees / "origin/fixture-unit/repair").is_dir())
        self.assertFalse(os.path.lexists(other / "target"))
        self.assertFalse(other_tree.is_symlink())

    def test_migration_refuses_repo_with_all(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        result = self.command(self.root, self.migration_command("--repo", "origin", "--all", "--dry-run"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("not allowed with argument", result.stderr)
        self.assertFalse(os.path.lexists(main / "target"))

    def test_mac_host_migration_runs_no_ssh_when_the_claim_is_busy(self) -> None:
        self.layout_fixture()
        _ = self.migration_main()
        busy = mac_run.MacRunRefused("mac is busy with native Mac run")
        status, output, events, commands = self.mac_migration("origin", dry_run=False, claim_error=busy)
        self.assertEqual(status, 1)
        self.assertEqual(output, "kept: origin: mac is busy with native Mac run\n")
        self.assertEqual((events, commands), ([], []))

    def test_mac_host_dry_run_takes_no_claim_and_passes_the_dry_run(self) -> None:
        self.layout_fixture()
        status, output, events, commands = self.mac_migration("origin", dry_run=True,
                                                              claim_error=AssertionError("claimed"))
        self.assertEqual(status, 0, output)
        self.assertEqual(events, ["ssh"])
        self.assertEqual(commands, [f"{worktrees._MAC_MIGRATE} origin --dry-run"])  # pyright: ignore[reportPrivateUsage]

    def test_mac_host_migration_refuses_a_repo_with_no_natedev_checkout(self) -> None:
        self.layout_fixture()
        status, output, events, commands = self.mac_migration("missing", dry_run=False)
        self.assertEqual(status, 2)
        self.assertRegex(output, r"\Amigrate --repo missing: [^\n]*no main checkout for 'missing'\n\Z")
        self.assertEqual((events, commands), ([], []))

    def test_migration_refuses_an_unknown_repo_word_in_one_line(self) -> None:
        self.layout_fixture()
        result = self.command(self.root, self.migration_command("--repo", "missing"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertRegex(result.stderr, r"\Amigrate --repo missing: [^\n]*no main checkout for 'missing'\n\Z")

    def test_mac_host_needs_repo_and_natedev(self) -> None:
        self.layout_fixture()
        for arguments in (["--host", "mac", "--all"], ["--host", "mac", "--repo", "origin", "--list", os.devnull]):
            with self.subTest(arguments=arguments):
                result = self.command(self.root, self.migration_command(*arguments))
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("--host needs --repo WORD and takes no --list", result.stderr)
        with (patch.object(sys, "argv", ["worktrees.py", "migrate", "--repo", "origin", "--host", "mac"]),
              patch.object(remote, "local_machine", return_value="mac"), redirect_stderr(errors := StringIO()),
              self.assertRaises(SystemExit) as refused):
            _ = worktrees.main()
        self.assertEqual(refused.exception.code, 2)
        self.assertIn("--host runs on natedev only", errors.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_a_main_checkout_whose_target_a_process_uses(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                              cwd=main / "target/debug", stdin=subprocess.PIPE, env=self.environment) as child:
            self.register_process(child.pid)
            result = self.command(self.root, self.migration_command("--repo", "origin"))
            _ = child.communicate(b"")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"keep {main}: target in use (pids {child.pid})", result.stdout)
        self.assertNotIn(f"main output {main} ->", result.stdout)
        self.assertEqual((main / "target/debug/artifact").read_text(), "warm")
        self.assertFalse((main / "target").is_symlink())

    def test_migration_keeps_a_main_checkout_with_a_held_cargo_lock(self) -> None:
        self.layout_fixture()
        main, lock = self.real_main_target()
        with lock.open("rb") as descriptor:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            for flags in (["--dry-run"], []):
                with self.subTest(flags=flags):
                    result = self.command(self.root, [*self.migration_command("--all"), *flags])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(f"keep {main}: kept: {lock} held", result.stdout)
                    self.assertNotIn(f"main output {main} ->", result.stdout)
        self.assertEqual((main / "target/debug/artifact").read_text(), "warm")
        self.assertFalse((main / "target").is_symlink())

    def test_migration_keeps_a_main_checkout_with_a_held_cargo_lock_at_any_depth(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        profile = main / "target/x86_64-unknown-linux-gnu/debug"
        profile.mkdir(parents=True)
        lock = profile / ".cargo-lock"
        lock.touch()
        with lock.open("rb") as descriptor:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.command(self.root, self.migration_command("--repo", "origin"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"keep {main}: kept: {lock} held", result.stdout)
        self.assertFalse((main / "target").is_symlink())

    def test_migration_moves_a_free_main_target_into_the_main_output(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        result = self.command(self.root, self.migration_command("--repo", "origin"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        output = self.root / "build/origin/main"
        self.assertIn(f"main output {main} -> {output}", result.stdout)
        self.assertEqual((main / "target").readlink(), output)
        self.assertEqual((output / "debug/artifact").read_text(), "warm")
        with (output / "debug/.cargo-lock").open("rb") as descriptor:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_migration_asks_for_a_rerun_when_a_new_main_target_appears_after_the_move(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        target = main / "target"
        output = self.root / "build/origin/main"
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(os, "rename", self.rename_then(target, target.mkdir)),
              redirect_stdout(output_text := StringIO())):
            status = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                                 repo="origin", dry_run=False)
        self.assertEqual(status, 1, output_text.getvalue())
        self.assertIn(f"keep {main}: rerun: a new {target} appeared after the move; the earlier target is in {output}",
                      output_text.getvalue())
        self.assertNotIn(f"main output {main} ->", output_text.getvalue())
        self.assertEqual((output / "debug/artifact").read_text(), "warm")
        self.assertFalse(target.is_symlink())
        self.assertEqual(list(target.iterdir()), [])

    def test_migration_links_the_real_target_of_an_already_moved_worktree(self) -> None:
        self.layout_fixture()
        new, output, lock = self.moved_worktree_with_real_target()
        command = self.migration_command("--repo", "origin")
        with lock.open("rb") as descriptor:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = self.command(self.root, command)
        self.assertEqual(held.returncode, 1, held.stdout + held.stderr)
        self.assertIn(f"keep {new}: kept: {lock} held", held.stdout)
        self.assertFalse((new / "target").is_symlink())
        result = self.command(self.root, command)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"output {new} -> {output}", result.stdout)
        self.assertNotIn(f"keep {new}", result.stdout)
        self.assertEqual((new / "target").readlink(), output)
        self.assertEqual((output / "debug/artifact").read_text(), "warm")

    def test_migration_all_links_the_real_target_of_an_already_moved_worktree(self) -> None:
        self.layout_fixture()
        new, output, _lock = self.moved_worktree_with_real_target()
        result = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"output {new} -> {output}", result.stdout)
        self.assertEqual((new / "target").readlink(), output)
        self.assertEqual((output / "debug/artifact").read_text(), "warm")

    def test_migration_finishes_a_retired_move_with_a_real_target_and_no_output(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "retired-source", "retired-source")
        self.migration_unit("former-unit", staff.RemovedWorktree(host_name(), old))
        _ = self.real_target(old)
        listed = self.root / "list"
        _ = listed.write_text(f"{old} former-unit check\n")
        moved = self.command(self.root, self.migration_command("--list", listed))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        new = self.trees / "origin/former-unit/check"
        self.assertFalse(os.path.lexists(old))
        with patch.dict(os.environ, self.environment, clear=True):
            record = worktrees.record_file(new)
            journal = worktrees.read_move(worktrees.move_file(old))
            self.assertEqual(journal.move.output, worktrees.MoveOutput.RETIRED_UNIT)
            self.assertEqual(journal.stage, worktrees.MoveStage.FINISHED)
            self.assertIsInstance(worktrees.worktree_output(new), worktrees.UnassignedOutput)
        before = record.read_bytes()
        for flags in (["--dry-run"], []):
            result = self.command(self.root, self.migration_command("--repo", "origin", *flags))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"keep {new}: already moved", result.stdout.splitlines())
            self.assertFalse((new / "target").is_symlink())
            self.assertEqual((new / "target/debug/artifact").read_text(), "warm")
            self.assertEqual(record.read_bytes(), before)
            self.assertFalse((self.root / "build/origin/former-unit/check").exists())

    def test_migration_keeps_a_checkout_whose_new_target_appears_after_the_save_and_goes_on(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        other = self.other_main()
        _ = self.real_target(other)
        output = self.root / "build/origin/main"
        output.mkdir(parents=True)
        _ = (output / "earlier").write_text("kept")
        target = main / "target"
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(os, "rename", self.rename_then(target, target.mkdir)),
              redirect_stdout(text := StringIO()), redirect_stderr(StringIO())):
            status = worktrees.migrate_worktrees(None, scope=ALL_WORKTREES, dry_run=False)
        self.assertEqual(status, 0, text.getvalue())
        saved, = (self.home / "rust").glob(".saved-target-origin-*/target")
        self.assertIn(f"keep {main}: rerun: a new {target} appeared after the move; the earlier target is in {saved}",
                      text.getvalue())
        self.assertEqual((saved / "debug/artifact").read_text(), "warm")
        self.assertEqual((output / "earlier").read_text(), "kept")
        self.assertFalse(target.is_symlink())
        self.assertIn(f"main output {other} -> {self.root}/build/other/main", text.getvalue())
        self.assertEqual((other / "target").readlink(), self.root / "build/other/main")
        self.assertEqual((self.root / "build/other/main/debug/artifact").read_text(), "warm")
        with (patch.dict(os.environ, self.environment, clear=True),
              redirect_stdout(StringIO()), redirect_stderr(rerun := StringIO())):
            _ = worktrees.migrate_worktrees(None, scope=ALL_WORKTREES, dry_run=False)
        self.assertIn(f"kept for a manual removal list: {saved.parent} (worktrees, the checkout's earlier Cargo target)",
                      rerun.getvalue())

    def test_migration_links_the_target_when_a_stop_comes_between_the_move_and_the_link(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        target = main / "target"
        output = self.root / "build/origin/main"
        stop = partial(signal.pthread_kill, threading.get_ident(), signal.SIGINT)
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(os, "rename", self.rename_then(target, stop)),
              redirect_stdout(StringIO()), self.assertRaises(KeyboardInterrupt)):
            _ = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                            repo="origin", dry_run=False)
        self.assertEqual(target.readlink(), output)
        self.assertEqual((output / "debug/artifact").read_text(), "warm")

    def test_migration_links_the_target_when_a_stop_comes_between_the_save_and_the_link(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        target = main / "target"
        output = self.root / "build/origin/main"
        output.mkdir(parents=True)
        _ = (output / "earlier").write_text("kept")
        stop = partial(signal.pthread_kill, threading.get_ident(), signal.SIGINT)
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(os, "rename", self.rename_then(target, stop)),
              redirect_stdout(StringIO()), redirect_stderr(StringIO()), self.assertRaises(KeyboardInterrupt)):
            _ = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                            repo="origin", dry_run=False)
        self.assertEqual(target.readlink(), output)
        saved, = main.parent.glob(".saved-target-origin-*/target")
        self.assertEqual((saved / "debug/artifact").read_text(), "warm")

    def test_migration_keeps_a_checkout_whose_target_appears_after_the_check(self) -> None:
        self.layout_fixture()
        with build_folders.independent_publications():
            new, output, _lock = self.moved_worktree_with_real_target()
        shutil.rmtree(new / "target")
        link = worktrees.ensure_target_link

        def appear_then_link(checkout: Path, linked: Path, *, save_existing: bool,
                             saved_target: Path | None = None) -> None:
            (checkout / "target").mkdir()
            link(checkout, linked, save_existing=save_existing, saved_target=saved_target)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "ensure_target_link", appear_then_link),
              redirect_stdout(text := StringIO())):
            status = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                                 repo="origin", dry_run=False)
        self.assertEqual(status, 1, text.getvalue())
        self.assertIn(f"keep {new}: kept: {new / 'target'}: expected a link to {output}", text.getvalue())
        self.assertFalse((new / "target").is_symlink())
        self.assertTrue((new / "target").is_dir())

    def test_migration_moves_the_target_back_when_the_link_fails(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        other = self.other_main()
        _ = self.real_target(other)
        target = main / "target"
        link = Path.symlink_to

        def refuse_origin(path: Path, to: str | os.PathLike[str], target_is_directory: bool = False) -> None:
            if path == target:
                raise PermissionError(errno.EACCES, "fixture refusal", str(path))
            link(path, to, target_is_directory)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(Path, "symlink_to", refuse_origin),
              redirect_stdout(text := StringIO())):
            status = worktrees.migrate_worktrees(None, scope=ALL_WORKTREES, dry_run=False)
        self.assertEqual(status, 0, text.getvalue())
        self.assertIn(f"keep {main}: kept: [Errno {errno.EACCES}] fixture refusal: '{target}'", text.getvalue())
        self.assertEqual((target / "debug/artifact").read_text(), "warm")
        self.assertFalse(target.is_symlink())
        self.assertEqual((other / "target").readlink(), self.root / "build/other/main")

    def test_target_migration_marks_the_lock_before_checking_the_parent(self) -> None:
        self.layout_fixture()
        checkout, _ = self.real_main_target()
        previous = checkout / "target"
        output = self.root / "build/origin/main"
        check_parent = build_folders.allocation_parent_current

        def try_removal(path: Path, parent: int) -> bool:
            self.assertEqual(path, output)
            self.assertFalse(path.exists())
            self.assertFalse(build_folders.remove_build_folder(path.parent, wait=False))
            return check_parent(path, parent)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(build_folders, "allocation_parent_current", try_removal)):
            worktrees._link_with_previous_target(checkout, output, previous)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(previous.readlink(), output)
        self.assertEqual((output / "debug/artifact").read_text(), "warm")

    def test_failed_link_moves_the_output_back_to_the_previous_target(self) -> None:
        self.layout_fixture()
        checkout = self.migration_main()
        previous = self.root / "backup/target"
        (previous / "debug").mkdir(parents=True)
        _ = (previous / "debug/artifact").write_text("warm")
        output = self.root / "build/origin/main"
        refusal = PermissionError(errno.EACCES, "fixture refusal")
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(Path, "symlink_to", side_effect=refusal), self.assertRaises(PermissionError)):
            worktrees._link_with_previous_target(checkout, output, previous)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((previous / "debug/artifact").read_text(), "warm")
        self.assertFalse(output.exists())
        self.assertFalse(os.path.lexists(checkout / "target"))

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_scan_skips_its_own_cargo_lock_descriptors(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        self.register_process(os.getpid())
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.dict(sys.modules, {sweep.__name__: None}),
              patch("scripts.lint.sweep", None),
              redirect_stdout(text := StringIO())):
            status = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                                 repo="origin", dry_run=False)
        self.assertEqual(status, 0, text.getvalue())
        self.assertIn(f"main output {main} -> {self.root}/build/origin/main", text.getvalue())
        self.assertEqual((main / "target").readlink(), self.root / "build/origin/main")

    def test_migration_repo_keeps_the_text_of_an_error_that_is_not_an_unknown_word(self) -> None:
        self.layout_fixture()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "repository_selection", side_effect=ValueError("fixture journal")),
              self.assertRaisesRegex(ValueError, "fixture journal")):
            _ = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                            repo="origin", dry_run=False)

    def test_migration_repo_counts_a_deferred_output_as_no_work(self) -> None:
        self.layout_fixture()
        new, _output, _lock = self.moved_worktree_with_real_target()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees.MigrationPublication, "places_output", return_value=False),
              redirect_stdout(text := StringIO())):
            status = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                                 repo="origin", dry_run=False)
        self.assertEqual(status, 0, text.getvalue())
        self.assertIn(f"keep {new}: already moved; defer output: archive the old build root first", text.getvalue())

    def test_migration_reports_an_unnamed_saved_target_once_per_run(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        _ = self.other_main()
        unnamed = main.parent / ".saved-target-ab_d1234"
        (unnamed / "target").mkdir(parents=True)
        result = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = f"kept for a manual removal list: {unnamed} (worktrees, the checkout's earlier Cargo target)"
        self.assertEqual(result.stderr.count(line), 1, result.stderr)

    def test_migration_reports_the_saved_target_of_a_main_checkout_with_a_deferred_output(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        saved = main.parent / f".saved-target-{main.name}-abcd1234"
        (saved / "target").mkdir(parents=True)
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees.MigrationPublication, "places_output", return_value=False),
              redirect_stdout(text := StringIO()), redirect_stderr(errors := StringIO())):
            status = worktrees.migrate_worktrees(None, scope=worktrees.MigrationScope.REPOSITORY,
                                                 repo="origin", dry_run=False)
        self.assertEqual(status, 0, text.getvalue() + errors.getvalue())
        self.assertIn(f"defer main output {main} ->", text.getvalue())
        self.assertIn(f"kept for a manual removal list: {saved} (worktrees, the checkout's earlier Cargo target)",
                      errors.getvalue())

    def test_migration_reports_the_saved_target_of_a_linked_moved_worktree(self) -> None:
        self.layout_fixture()
        new, output, _lock = self.moved_worktree_with_real_target()
        _ = (output / "earlier").write_text("kept")
        command = self.migration_command("--repo", "origin")
        saved = self.command(self.root, command)
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
        self.assertEqual((new / "target").readlink(), output)
        folder, = new.parent.glob(f".saved-target-{new.name}-*")
        rerun = self.command(self.root, command)
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertIn(f"kept for a manual removal list: {folder} (worktrees, the checkout's earlier Cargo target)",
                      rerun.stderr)

    def test_migration_links_a_moved_worktree_whose_target_is_missing(self) -> None:
        self.layout_fixture()
        new, output, _lock = self.moved_worktree_with_real_target()
        shutil.rmtree(new / "target")
        result = self.command(self.root, self.migration_command("--repo", "origin"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"output {new} -> {output}", result.stdout)
        self.assertNotIn(f"keep {new}", result.stdout)
        self.assertEqual((new / "target").readlink(), output)

    def test_migration_rechecks_the_recorded_output_under_the_move_and_prefix_locks(self) -> None:
        self.layout_fixture()
        checkout, output, _lock = self.moved_worktree_with_real_target()
        before = output.stat()
        replacement = output.with_name("replacement")
        read_output = worktrees._moved_output  # pyright: ignore[reportPrivateUsage]
        checks: list[Path] = []

        def changed_output(path: Path, publication: worktrees.MigrationPublication) -> Path | str:
            if path != checkout:
                return read_output(path, publication)
            lock = worktrees.move_folder() / "move.lock"
            with lock.open("r") as competing, self.assertRaises(BlockingIOError):
                fcntl.flock(competing.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            checks.append(path)
            if len(checks) == 1:
                return read_output(path, publication)
            require_prefix_before_legacy(checkout, output)
            return replacement

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_moved_output", changed_output), redirect_stdout(StringIO()) as report):
            self.assertEqual(worktrees.migrate_worktrees(None, dry_run=False,
                scope=worktrees.MigrationScope.REPOSITORY, repo="origin"), 1)
        self.assertEqual(checks, [checkout, checkout])
        self.assertIn("the output names changed", report.getvalue())
        self.assertTrue((checkout / "target").is_dir())
        self.assertFalse((checkout / "target").is_symlink())
        self.assertTrue(os.path.samestat(output.stat(), before))

    def test_migration_keeps_a_checkout_whose_build_folder_lock_is_held_and_goes_on(self) -> None:
        self.layout_fixture()
        main, _lock = self.real_main_target()
        other = self.other_main()
        _ = self.real_target(other)
        output = self.root / "build/origin/main"
        output.parent.mkdir(parents=True)
        with output.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"keep {main}: kept: {output}: the build folder lock is held. Rerun when idle", result.stdout)
        self.assertEqual((main / "target/debug/artifact").read_text(), "warm")
        self.assertFalse((main / "target").is_symlink())
        self.assertIn(f"main output {other} -> {self.root}/build/other/main", result.stdout)
        self.assertEqual((other / "target").readlink(), self.root / "build/other/main")

    def test_a_saved_branch_read_that_fails_on_the_mac_raises_its_reason(self) -> None:
        """An unread branch must never look like a worktree with no branch."""
        for reply, reason in ((answer(0, '["one"]\n'), ""), (answer(1, '["one"]\n', "cannot read\n"), "cannot read"),
                              (subprocess.CompletedProcess(["ssh"], 0, '["one"]\n', ""), peer_reach.NO_EXIT_CODE)):
            with (self.subTest(reason=reason), hidden_exit_codes(), patch.object(remote, "other_machine", return_value="mac"),
                  patch.object(subprocess, "run", return_value=reply) as run):
                if reason:
                    with self.assertRaisesRegex(OSError, reason):
                        _ = worktrees.remote_saved_branches("mac", [Path("/fixture/one")])
                else:
                    self.assertEqual(worktrees.remote_saved_branches("mac", [Path("/fixture/one")]), ["one"])
                self.assertEqual(cast(str, run.call_args.kwargs["input"]), '["/fixture/one"]')

    def test_a_mac_migration_gives_the_exit_code_of_the_mac_and_prints_its_lines(self) -> None:
        """SSH ends with 0 for each command, as on the Mac."""
        binaries = self.root / "mac-bin"
        binaries.mkdir()
        ssh = binaries / "ssh"
        for ending, work, expected, printed, reason in (
                ('sh -c "$work"', "echo one; echo; echo two; exit 3", 3, "one\n\ntwo\n", ""),
                ('sh -c "$work"', "printf last", 0, "last", ""),
                ("echo one", "exit 0", 1, "one\n", "migrate on ")):
            with (self.subTest(ending=ending, work=work), redirect_stdout(StringIO()) as output,
                  redirect_stderr(StringIO()) as errors,
                  patch.dict(os.environ, {"PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}"})):
                _ = ssh.write_text(f'#!/bin/sh\nfor work; do :; done\n{ending}\nexit 0\n', encoding="utf-8")
                ssh.chmod(0o755)
                self.assertEqual(worktrees._run_on_mac(work), expected)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(output.getvalue().rstrip("\n"), printed.rstrip("\n"))
                self.assertTrue(errors.getvalue().startswith(reason), errors.getvalue())

    def test_run_ssh_waits_for_ssh_to_end_on_sigterm(self) -> None:
        marker = self.root / "ended"
        # The fake ssh sends SIGTERM to the caller, sleeps briefly, and then records whether it leads its own session.
        child = ("import os, pathlib, signal, sys, time; os.kill(os.getppid(), signal.SIGTERM); time.sleep(0.2); "
                 + "pathlib.Path(sys.argv[1]).write_text(str(os.getsid(0) == os.getpid()))")
        runner = ("import sys\nfrom scripts.worktree import worktrees\n"
                  + "worktrees._run_ssh((sys.executable, '-c', sys.argv[1], sys.argv[2]))\nprint('after ssh')\n")
        result = subprocess.run([sys.executable, "-c", runner, child, str(marker)], cwd=CHECKOUT,
                                capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        self.assertEqual(marker.read_text(), "True")
        self.assertNotIn("after ssh", result.stdout)

    def test_migration_refuses_rows_for_numbered_hana_copies(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        list_file = self.root / "list"
        copies = tuple(
            self.add_linked_tree(main, self.root / "build/hana" / unit / "1", unit)
            for unit in ("hana-merges", "startup")
        )
        for path, flags in product(copies, ([], ["--dry-run"], ["--all", "--dry-run"])):
            with self.subTest(path=path, flags=flags):
                _ = list_file.write_text(f"{path} fixture-unit selected\n")
                result = self.command(self.root, self.migration_command("--list", list_file, *flags))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"{list_file}:1: cannot migrate numbered build copy {path}", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse((self.state / "moves").exists())
        full = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
        for path in copies:
            self.assertIn(f"keep {path}: a numbered build copy; the build folder model owns it", full.stdout)
            self.assertNotIn(f"move {path} ->", full.stdout)
            self.assertFalse(path.is_symlink())
            self.assertIn(f"worktree {path}", self.git(main, "worktree", "list", "--porcelain"))

    def test_migration_uses_the_staff_unit_name_for_list_rows_and_fallback(self) -> None:
        self.layout_fixture()
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        with config.open("a") as handle:
            _ = handle.write("repo_word.origin=claude\n")
        main = self.migration_main()
        self.migration_unit("unit-board", staff.PresentWorktree(host_name(), main))
        listed = self.add_linked_tree(main, self.trees / "claude-natedev-unit-board-home", "home")
        by_folder = self.add_linked_tree(main, self.trees / "claude-natedev-unit-board-cablesfault", "cablesfault")
        by_subject = self.add_linked_tree(main, self.trees / "claude-legacy-note", "note")
        _ = self.git(by_subject, "commit", "--allow-empty", "-m", "checkpoint(claude-natedev-unit-board): save work")
        list_file = self.root / "list"
        for unit, flags in (("natedev-unit-board", []), ("claude-unit-board", ["--all", "--dry-run"]),
                            ("fixture-production/unit-board", ["--dry-run"])):
            with self.subTest(unit=unit):
                _ = list_file.write_text(f"{listed} {unit} home\n")
                result = self.command(self.root, self.migration_command("--list", list_file, *flags))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"{unit} is not a staff unit; use unit-board", result.stderr)
                self.assertFalse(listed.is_symlink())
                self.assertFalse((self.state / "moves").exists())

        _ = list_file.write_text(f"{listed} unit-board home\n")
        result = self.command(self.root, self.migration_command("--all", "--list", list_file, "--dry-run"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        unit_folder = self.trees / "claude/unit-board"
        for old, short, source in ((listed, "home", "list"), (by_folder, "cablesfault", "folder name"),
                                   (by_subject, "legacy-note", "commit subject")):
            self.assertIn(f"move {old} -> {unit_folder / short} | unit-board | {short} | {source}", result.stdout)
        self.assertNotIn(f" -> {self.trees}/claude/natedev-unit-board/", result.stdout)

    def test_migration_refuses_a_different_valid_staff_unit_for_an_owned_checkout(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        owned = self.add_linked_tree(main, self.trees / "owned", "owned")
        recorded = self.add_linked_tree(main, self.trees / "recorded", "recorded")
        self.migration_unit("owner", staff.PresentWorktree(host_name(), owned))
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(worktrees.new_record(recorded, "recorded", main, self.base, "owner", ""))
        list_file = self.root / "list"
        for old in (owned, recorded):
            with self.subTest(old=old):
                _ = list_file.write_text(f"{old} fixture-unit chosen\n")
                result = self.command(self.root, self.migration_command("--list", list_file, "--dry-run"))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"{list_file}:1: {old} belongs to staff unit owner; use owner", result.stderr)
                _ = list_file.write_text(f"{old} owner chosen\n")
                result = self.command(self.root, self.migration_command("--list", list_file, "--dry-run"))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"move {old} -> {self.trees}/origin/owner/chosen", result.stdout)

    def test_migration_dry_run_reads_without_writing_then_applies_the_same_plan(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        named = self.add_linked_tree(main, self.trees / "named source", "branch-list")
        inferred = self.add_linked_tree(main, self.trees / "origin-fixture-unit-repair", "branch-name")
        retired = self.add_linked_tree(main, self.trees / "legacy-readme", "branch-subject")
        self.migration_unit("former-unit", staff.RemovedWorktree(host_name(), self.trees / "former-checkout"))
        _ = self.git(retired, "commit", "--allow-empty", "-m", "checkpoint(former-unit): save work")
        unknown = self.add_linked_tree(main, self.trees / "orphan", "branch-unknown")
        _ = self.git(unknown, "commit", "--allow-empty", "-m", "checkpoint(unlisted-unit): save work")
        by_record = self.add_linked_tree(main, self.trees / "legacy-proof", "saved-branch")
        by_branch = self.add_linked_tree(main, self.trees / "fixture-unit-45", "fixture-unit-phase-45")
        digits = self.add_linked_tree(main, self.trees / "fixture-unit-47", "47")
        empty = self.add_linked_tree(main, self.trees / "origin-fixture-unit", "fixture-unit")
        repeated = self.add_linked_tree(main, self.trees / "fixture-unit-natedev-tool-based-ui-patch", "one-patch")
        duplicate = self.add_linked_tree(main, self.trees / "fixture-unit-mac-patch", "other-patch")
        with patch.dict(os.environ, self.environment, clear=True):
            recorded = worktrees.new_record(by_record, "saved-branch", main, self.base, "fixture-unit", "")
            worktrees.write_record(recorded)
        made_before = self.record_path(by_record).read_bytes()
        missing = self.add_linked_tree(main, self.trees / "vanished", "branch-missing")
        shutil.rmtree(missing)
        catalyst = self.add_linked_tree(main, self.home / "rust/hana-production", "protected-catalyst")
        hana_doc = catalyst / "docs/hana-production.md"
        _ = hana_doc.write_text("# Hana production\n")
        staff_file = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(staff_file.read_text())
        hana_id = staff.StaffId(str(uuid4()))
        hana = staff.StaffRow(hana_id, "showrunner", "hana", staff.StaffRoot(), current_session=hana_id,
                               doc=staff.LiveDoc(host_name(), hana_doc))
        _ = staff_file.write_text(replace(snapshot, rows=(*snapshot.rows, hana)).encode())
        user_tree = self.add_linked_tree(main, self.home / "worktrees/nate_style-message-clarity", "user-branch")
        maker = self.add_linked_tree(main, self.root / "b44doc-123", "maker-branch")
        session_tree = self.add_linked_tree(main, self.root / "session-root/fixture-unit-probe", "session-probe")
        scratch_tree = self.add_linked_tree(main, self.root / "scratch/fixture-unit-probe", "scratch-probe")
        conflict = self.add_linked_tree(main, self.trees / "conflict", "branch-conflict")
        occupied = self.trees / "origin/fixture-unit/taken"
        occupied.mkdir(parents=True)
        list_file = self.root / "list"
        _ = list_file.write_text(f"{shlex.quote(str(named))} fixture-unit chosen\n{conflict} fixture-unit taken\n")
        check = self.migration_command("--all", "--list", list_file)
        registered = self.git(main, "worktree", "list", "--porcelain")
        staff_file = Path(self.environment["STAFF_FILE"])
        staff_before = staff_file.read_bytes()
        log = self.root / "conf-reads"
        self.environment["CONF_READ_LOG"] = str(log)
        dry = self.command(self.root, [*check, "--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(f"move {named} -> {self.trees}/origin/fixture-unit/chosen | fixture-unit | chosen | list", dry.stdout)
        self.assertIn(f"move {inferred} -> {self.trees}/origin/fixture-unit/repair |", dry.stdout)
        self.assertIn(f"move {retired} -> {self.trees}/origin/former-unit/legacy-readme |", dry.stdout)
        self.assertIn("commit subject | retired-unit", dry.stdout)
        self.assertIn(f"review {missing}", dry.stdout)
        self.assertIn(f"keep {main}: main checkout", dry.stdout)
        self.assertIn(f"keep {unknown}: unit unknown", dry.stdout)
        self.assertIn(f"move {by_record} -> {self.trees}/origin/fixture-unit/legacy-proof |", dry.stdout)
        self.assertIn("legacy-proof | staff row | live-unit", dry.stdout)
        self.assertIn(f"move {by_branch} -> {self.trees}/origin/fixture-unit/phase-45 |", dry.stdout)
        self.assertIn(f"move {digits} -> {self.trees}/origin/fixture-unit/p47 |", dry.stdout)
        self.assertIn(f"move {empty} -> {self.trees}/origin/fixture-unit/worktree |", dry.stdout)
        for shared in (repeated, duplicate):
            self.assertIn(f"keep {shared}: short name shared by multiple worktrees", dry.stdout)
            self.assertNotIn(f"move {shared} ->", dry.stdout)
        self.assertIn(f"keep {catalyst}: Nate's go required", dry.stdout)
        self.assertIn(f"keep {user_tree}: the user's worktree", dry.stdout)
        for protected in (maker, session_tree, scratch_tree):
            self.assertIn(f"keep {protected}: the maker owns this worktree", dry.stdout)
        self.assertIn(f"keep {conflict}: short name occupied", dry.stdout)
        self.assertEqual(self.git(main, "worktree", "list", "--porcelain"), registered)
        self.assertEqual(staff_file.read_bytes(), staff_before)
        self.assertFalse((self.state / "moves").exists())
        self.assertEqual(self.record_path(by_record).read_bytes(), made_before)
        self.assertFalse((self.root / "build").exists())
        self.assertFalse(log.exists())
        applied = self.command(self.root, check)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn(str(missing), self.git(main, "worktree", "list", "--porcelain"))
        self.assertEqual((main / "target").readlink(), self.root / "build/origin/main")
        for former in (named, inferred, retired):
            self.assertFalse(os.path.lexists(former))
        live_unit = self.trees / "origin/fixture-unit"
        self.assertEqual((live_unit / "chosen/target").readlink(), self.root / "build/origin/fixture-unit/chosen")
        self.assertEqual(self.git(live_unit / "repair", "branch", "--show-current"), "branch-name")
        retired_checkout = self.trees / "origin/former-unit/legacy-readme"
        self.assertTrue(retired_checkout.is_dir())
        self.assertFalse((retired_checkout / "target").is_symlink())
        self.assertFalse((self.root / "build/origin/former-unit").exists())

    def test_migration_takes_the_home_branch_from_the_staff_row(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        home = self.add_linked_tree(main, self.trees / "origin/cables/physical", "cables")
        probe = self.add_linked_tree(main, self.trees / "origin/cables/probe", "cables-probe")
        # No staff row names this folder as a home, so its bare unit branch is off the rule.
        stray = self.add_linked_tree(main, self.trees / "origin/drums/stray", "drums")
        self.migration_unit("cables", staff.PresentWorktree(remote.local_machine(), home))
        dry = self.command(self.root, self.migration_command("--all", "--dry-run"))
        self.assertEqual(dry.returncode, 0, dry.stderr)
        for folder in (home, probe):
            self.assertIn(f"keep {folder}: already at the destination", dry.stdout)
        self.assertIn(f"keep {stray}: unit unknown", dry.stdout)
        self.assertEqual(worktrees.unit_rule_branch("cables", "physical", home=True), "cables")
        self.assertEqual(worktrees.unit_rule_branch("cables", "physical", home=False), "cables-physical")

    def test_migration_uses_producer_model_paths_and_checks_the_branch_suffix(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        staff_file = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(staff_file.read_text())
        identity = staff.StaffId(str(uuid4()))
        producer = staff.StaffRow(identity, "producer", "bob", staff.StaffRoot(), current_session=identity)
        _ = staff_file.write_text(replace(snapshot, rows=(*snapshot.rows, producer)).encode())
        for short in ("awsconfig", "awspage"):
            _ = self.add_linked_tree(main, self.trees / "origin/bob" / short, f"bob-awsrun-{short}")
        queue = self.add_linked_tree(main, self.trees / "origin/queue/holdstart", "queue-holdstart")
        home = self.add_linked_tree(main, self.trees / "origin/synth/worktree", "synth")
        extras = self.add_linked_tree(main, self.home / "rust/origin_input-modifiers", "extras-input-modifiers")
        unknown = self.add_linked_tree(main, self.home / "rust/origin_input-filters", "extras-input-others")
        dry = self.command(self.root, self.migration_command("--all", "--dry-run"))
        self.assertEqual(dry.returncode, 0, dry.stderr)
        for folder in (queue, self.trees / "origin/bob/awsconfig", self.trees / "origin/bob/awspage"):
            self.assertIn(f"keep {folder}: already at the destination", dry.stdout)
        # The folder name "worktree" does not mark a home; only a staff row does.
        self.assertIn(f"keep {home}: unit unknown", dry.stdout)
        new = self.trees / "origin/extras/input-modifiers"
        self.assertIn(f"move {extras} -> {new} | extras | input-modifiers | branch name | retired-unit", dry.stdout)
        self.assertIn(f"keep {unknown}: unit unknown", dry.stdout)
        self.assertTrue(extras.is_dir())
        applied = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertFalse(os.path.lexists(extras))
        self.assertEqual(self.git(new, "branch", "--show-current"), "extras-input-modifiers")

    def test_migration_and_next_flat_classify_occupied_short_names(self) -> None:
        self.next_flat_fixture()
        main = self.migration_main()
        self.migration_unit("new-unit")
        base = self.trees / "origin"
        for short in ("base", "dirty", "merged", "unmerged"):
            old = self.add_linked_tree(main, base / "old-unit" / short, f"old-unit-{short}")
            if short in ("merged", "unmerged"):
                _ = self.git(old, "commit", "--allow-empty", "-m", "checkpoint(new-unit): save work")
            else:
                with patch.dict(os.environ, self.environment, clear=True):
                    recorded = worktrees.new_record(old, f"old-unit-{short}", main, self.base, "new-unit", "")
                    worktrees.write_record(recorded)
            occupant = self.add_linked_tree(main, base / "new-unit" / short, f"new-unit-{short}")
            if short == "merged":
                _ = self.git(occupant, "merge", "--ff-only", f"old-unit-{short}")
            if short == "dirty":
                _ = (old / "local.txt").write_text("local work\n")
        result = self.command(self.root, self.migration_command("--all", "--dry-run"))
        self.assertEqual(result.returncode, 0, result.stderr)
        for short in ("base", "merged"):
            self.assertIn(f"unused {base / 'old-unit' / short}:", result.stdout)
            self.assertNotIn(f"keep {base / 'old-unit' / short}:", result.stdout)
        for short in ("dirty", "unmerged"):
            self.assertIn(f"keep {base / 'old-unit' / short}: short name occupied at {base / 'new-unit' / short};"
                          + " the new name waits for nate", result.stdout)
        first = base / "old-unit/base"
        self.assertEqual(self.next_flat_json(), {
            "path": str(first), "kind": "unused folder", "owner": "none",
            "fix": shlex.join(["git", "-C", str(main), "worktree", "remove", "--", str(first)]), "left": 1,
        })
        applied = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(applied.returncode, 0, applied.stderr)
        for line in result.stdout.splitlines():
            if "old-unit/" in line:
                self.assertIn(line, applied.stdout)
        for short in ("base", "dirty", "merged", "unmerged"):
            self.assertTrue((base / "old-unit" / short).is_dir())
            self.assertFalse((base / "old-unit" / short).is_symlink())
            self.assertFalse((base / "new-unit" / (short + "-2")).exists())

    def test_migration_keeps_build_folders_and_moves_legacy_scratch(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        with patch.dict(os.environ, self.environment, clear=True):
            copy = build_folders.copy_path("origin", "fixture-unit", 12)
            ci = build_folders.ci_path("origin", 3)
            output = build_folders.main_output_path("origin")
        _ = self.add_linked_tree(main, copy, "numbered-copy")
        _ = self.add_linked_tree(main, ci, "ci-runner")
        _ = self.add_linked_tree(main, output, "main-output")
        scratch = self.add_linked_tree(main, self.root / "build/claude/scratch/12", "legacy-scratch")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{ci} fixture-unit ci\n{output} fixture-unit output\n{scratch} fixture-unit legacy\n")

        result = self.command(self.root, [*self.migration_command("--all", "--list", list_file), "--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"keep {copy}: a numbered build copy; the build folder model owns it", result.stdout)
        self.assertIn(f"keep {ci}: a CI runner folder; the build folder model owns it", result.stdout)
        self.assertIn(f"keep {output}: a main output; the build folder model owns it", result.stdout)
        for path in (copy, ci, output):
            self.assertNotIn(f"move {path} ->", result.stdout)
        self.assertIn(f"move {scratch} -> {self.trees}/origin/fixture-unit/legacy |", result.stdout)

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_retries_a_worktree_after_its_process_exits(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        busy = self.add_linked_tree(main, self.trees / "busy", "busy")
        idle = self.add_linked_tree(main, self.trees / "idle", "idle")
        nested = busy / "nested"
        nested.mkdir()
        list_file = self.root / "list"
        _ = list_file.write_text(f"{busy} fixture-unit busy\n{idle} fixture-unit idle\n")
        command = self.migration_command("--all", "--list", list_file)

        idle_destination = self.trees / "origin/fixture-unit/idle"
        with self.process_in(nested) as pid:
            reason = f"keep {busy}: in use (pids {pid})"
            dry = self.command(self.root, [*command, "--dry-run"])
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn(reason, dry.stdout)
            self.assertEqual(dry.stdout.splitlines()[-1], "would move 1, kept in use 1, kept 1")
            first = self.command(self.root, command)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn(reason, first.stdout)
            self.assertEqual(first.stdout.splitlines()[-1], "moved 1, kept in use 1, kept 1")
            self.assertFalse(busy.is_symlink())
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(idle))
            self.assertTrue(idle_destination.is_dir())
            with patch.dict(os.environ, self.environment, clear=True):
                self.assertFalse(worktrees.move_file(busy).exists())
                self.assertEqual(worktrees.read_move(worktrees.move_file(idle)).stage, worktrees.MoveStage.FINISHED)

        second = self.command(self.root, command)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout.splitlines()[-1], "moved 1, kept in use 0, kept 2")
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(busy))
        self.assertTrue((self.trees / "origin/fixture-unit/busy").is_dir())
        self.assertIn(f"keep {idle_destination}: already moved", second.stdout)

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_a_held_busy_claim(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        busy = self.add_linked_tree(main, self.trees / "busy", "busy")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{busy} fixture-unit busy\n")
        command = self.migration_command("--all", "--list", list_file)
        busy_mark = scratch.busy_path(busy)
        with busy_mark.open("wb") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            for flags, verb in ((["--dry-run"], "would move"), ([], "moved")):
                with self.subTest(verb=verb):
                    result = self.command(self.root, [*command, *flags])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"keep {busy}: kept: {busy_mark} held", result.stdout)
                    self.assertEqual(result.stdout.splitlines()[-1], f"{verb} 0, kept in use 1, kept 1")
        self.assertFalse(busy.is_symlink())
        self.assertFalse((self.trees / "origin/fixture-unit/busy").exists())

    def test_migration_keeps_a_held_removal_lock_in_both_modes(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        command = self.migration_command("--all", "--list", list_file)
        sidecar = old.with_name(old.name + ".lock")
        with sidecar.open("wb") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            dry = self.command(self.root, [*command, "--dry-run"])
            applied = self.command(self.root, command)
        for result in (dry, applied):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"keep {old}: kept: {sidecar} held", result.stdout)
            self.assertNotIn(f"move {old} ->", result.stdout)
        self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
        self.assertFalse(old.is_symlink())

    def test_migration_reports_a_held_move_lock_in_both_modes(self) -> None:
        self.layout_fixture()
        with patch.dict(os.environ, self.environment, clear=True):
            lock = worktrees.move_folder() / "move.lock"
        lock.parent.mkdir(parents=True)
        command = self.migration_command("--all")
        with lock.open("wb") as descriptor:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            dry = self.command(self.root, [*command, "--dry-run"])
            applied = self.command(self.root, command)
        for result in (dry, applied):
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stdout.strip(), f"kept: {lock} held")

    def test_migration_keeps_a_source_when_its_publication_lock_is_held(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        command = self.migration_command("--all", "--list", list_file)
        staff_file = Path(self.environment["STAFF_FILE"])
        with patch.dict(os.environ, self.environment, clear=True):
            row = staff.snapshot().unit_by_worktree(host_name(), self.repository)
            assert row is not None
            previous = staff.PresentWorktree(host_name(), self.repository)
            _ = staff.set_worktree(row.id, replace(previous, path=old), expected=previous)
        for lock in (staff_file.with_suffix(".json.lock"), git_exclude.exclude_lock_path(main / ".git")):
            with self.subTest(lock=lock), lock.open("wb") as descriptor:
                fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                dry = self.command(self.root, [*command, "--dry-run"])
                applied = self.command(self.root, command)
                for result in (dry, applied):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"keep {old}: kept: {lock} held", result.stdout)
                    self.assertNotIn(f"move {old} ->", result.stdout)
                self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
                self.assertFalse(old.is_symlink())

    def test_migration_holds_the_move_names_before_the_write_lock(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        new = self.trees / "origin/fixture-unit/source"
        listed = self.root / "list"
        _ = listed.write_text(f"{old} fixture-unit source\n")
        real_lock = worktrees._migration_write_lock  # pyright: ignore[reportPrivateUsage]
        checked: list[Path] = []

        @contextmanager
        def check_lock() -> Generator[None]:
            if old.is_dir():
                require_prefix_before_legacy(old, new)
                checked.append(old)
            with real_lock():
                yield

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_migration_write_lock", check_lock), redirect_stdout(StringIO())):
            self.assertEqual(worktrees.migrate_worktrees(listed, dry_run=False), 0)
        self.assertEqual(checked, [old])
        self.assertTrue(new.is_dir())

    def test_migration_checks_the_owner_lock_before_a_remote_move(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        new = self.trees / "origin/fixture-unit/source"
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        staff_file = Path(self.environment["STAFF_FILE"])
        lock = staff_file.with_suffix(".json.lock")
        with patch.dict(os.environ, self.environment, clear=True):
            previous = staff.PresentWorktree(host_name(), self.repository)
            snapshot = staff.snapshot()
            row = snapshot.unit_by_worktree(previous.machine, previous.path)
            assert row is not None
            migrated = replace(row, worktree=staff.PresentWorktree("mac", old))
            _ = staff_file.write_text(replace(snapshot, rows=tuple(
                migrated if member.id == row.id else member for member in snapshot.rows)).encode())

        commands: list[str] = []

        def run_owner(arguments: list[str], *, machine: str = staff.OWNER_MACHINE) -> object:
            if arguments[0] == "publication-proof":
                self.assertEqual(machine, "mac")
                proof = staff.PeerStaffPublication.decode(arguments[1])
                name = build_folders.PublicationName(proof.root, proof.destination)
                names = tuple(affected for path in proof.locations
                              for affected in build_folders.checkout_publication_names(path))
                return str(build_folders.publication_proof(proof.operation, arguments[2], name, names).operation)
            if arguments[0] == "--publication":
                commands.append(arguments[2])
                with (patch.object(staff, "is_owner", return_value=True),
                      patch.object(remote, "local_machine", return_value=staff.OWNER_MACHINE),
                      redirect_stdout(reply := StringIO()), redirect_stderr(errors := StringIO())):
                    status = staff.main([*arguments, "--json"])
                self.assertEqual(status, 0, errors.getvalue())
                output = reply.getvalue()
                return cast(object, json.loads(ssh_text.unpack(output) if "--gzip" in arguments else output))
            commands.append(arguments[0])
            result = self.command(CHECKOUT, [sys.executable, "-m", "scripts.production.staff", *arguments, "--json"])
            self.assertEqual(result.returncode, 0, result.stderr)
            return cast(object, json.loads(ssh_text.unpack(result.stdout) if "--gzip" in arguments else result.stdout))

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(remote, "local_machine", return_value="mac"),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "_remote", side_effect=run_owner)):
            with lock.open("wb") as descriptor:
                fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                for dry_run in (True, False):
                    with redirect_stdout(output := StringIO()):
                        self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=dry_run), 0)
                    self.assertIn(f"keep {old}: kept: {lock} held", output.getvalue())
                    self.assertNotIn(f"move {old} ->", output.getvalue())
                self.assertEqual(commands, ["show", "worktree-write-lock-status"] * 2)
                self.assertFalse(old.is_symlink())
            with redirect_stdout(StringIO()):
                self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())
        self.assertIn("set-worktree", commands)

    def test_migration_keeps_a_planned_source_that_becomes_a_showrunner_checkout(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        new = self.trees / "origin/fixture-unit/source"
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "source", worktrees.MoveOutput.LIVE_UNIT)
        staff_file = Path(self.environment["STAFF_FILE"])
        original = staff_file.read_text()
        for kind in ("showrunner", "test_showrunner"):
            with self.subTest(kind=kind):
                _ = staff_file.write_text(original)
                with patch.dict(os.environ, self.environment, clear=True):
                    journal = worktrees._open_move(move)  # pyright: ignore[reportPrivateUsage]
                    record = worktrees.move_file(old)
                doc = old / "docs/production.md"
                _ = doc.write_text("# Fixture production\n")
                _ = self.bind_showrunner_document(doc)
                if kind == "test_showrunner":
                    use_test_production(staff_file)
                command = self.migration_command("--all")
                for flags in (["--dry-run"], []):
                    result = self.command(self.root, [*command, *flags])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"keep {old}: Nate's go required; ", result.stdout)
                    self.assertIn("unit_move.py move-folder --unit ", result.stdout)
                    self.assertFalse(old.is_symlink())
                    self.assertFalse(new.exists())
                    if flags:
                        with patch.dict(os.environ, self.environment, clear=True):
                            self.assertEqual(worktrees.read_move(record), journal)
                self.assertFalse(record.exists())

    def test_migration_dry_run_and_apply_replan_the_same_pending_source(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        stale = self.trees / "origin/fixture-unit/stale"
        new = stale.with_name("chosen")
        stale.parent.mkdir(parents=True)
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit chosen\n")
        move = worktrees.WorktreeMove(old, stale, "origin", "fixture-unit", "stale", worktrees.MoveOutput.LIVE_UNIT)
        with patch.dict(os.environ, self.environment, clear=True):
            journal = replace(worktrees._open_move(move), copy_tag=uuid4().hex)  # pyright: ignore[reportPrivateUsage]
            _ = shutil.copytree(old, journal.staging, symlinks=True)
            worktrees.write_move(replace(journal, destination=worktrees.FolderIdentity.read(journal.staging)))
            record = worktrees.move_file(old)
        before = record.read_bytes()
        command = self.migration_command("--list", list_file)
        dry = self.command(self.root, [*command, "--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(record.read_bytes(), before)
        self.assertFalse(old.is_symlink())

        applied = self.command(self.root, command)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        rows = [line for line in dry.stdout.splitlines() if line.startswith("move ")]
        self.assertEqual(rows, [line for line in applied.stdout.splitlines() if line.startswith("move ")])
        self.assertEqual(len(rows), 1)
        self.assertIn(f"move {old} -> {new} |", rows[0])
        self.assertIn(f"kept for a manual removal list: {journal.staging}", applied.stderr)
        self.assertTrue(journal.staging.is_dir())
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())
        self.assertFalse(stale.exists())

    def test_migration_keeps_unverified_moves_and_previously_published_copies(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        missing = self.add_linked_tree(main, self.trees / "missing", "missing")
        new = self.trees / "origin/fixture-unit/source"
        new.parent.mkdir(parents=True)
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "source", worktrees.MoveOutput.LIVE_UNIT)
        with patch.dict(os.environ, self.environment, clear=True):
            journal = replace(worktrees._open_move(move), copy_tag=uuid4().hex)  # pyright: ignore[reportPrivateUsage]
            _ = shutil.copytree(old, new, symlinks=True)
            worktrees.write_move(replace(journal, destination=worktrees.FolderIdentity.read(new)))
            unverified = replace(move, old=missing, new=new.with_name("missing"), short_name="missing")
            _ = worktrees._open_move(unverified)  # pyright: ignore[reportPrivateUsage]
            _ = missing.rename(missing.with_name("displaced"))
            unverified.new.mkdir()
            records = {path: path.read_bytes() for path in worktrees.move_folder().glob("*.json")}
        command = self.migration_command("--all")
        for flags in (["--dry-run"], []):
            result = self.command(self.root, [*command, *flags])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"keep {old}: review the previously published copy at {new} before retry", result.stdout)
            self.assertIn(f"keep {missing}: cannot verify the source identity in the saved move", result.stdout)
        self.assertFalse(old.is_symlink())
        self.assertTrue(new.is_dir())
        for path, contents in records.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_migration_finishes_a_saved_move_when_both_paths_are_absent(self) -> None:
        self.next_flat_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "removed", "removed")
        new = self.trees / "origin/fixture-unit/removed"
        link = self.add_linked_tree(main, self.trees / "origin/old-unit/dangling", "dangling")
        absent = new.with_name("dangling")
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "removed", worktrees.MoveOutput.RETIRED_UNIT)
        with patch.dict(os.environ, self.environment, clear=True):
            _ = worktrees._open_move(move)  # pyright: ignore[reportPrivateUsage]
            record = worktrees.move_file(old)
            stale_move = replace(move, old=link, new=absent, short_name="dangling")
            stale = worktrees._open_move(stale_move)  # pyright: ignore[reportPrivateUsage]
            worktrees.write_move(replace(stale, stage=worktrees.MoveStage.RELOCATED))
            stale_record = worktrees.move_file(link)
        _ = self.git(main, "worktree", "remove", str(old))
        _ = self.git(main, "worktree", "remove", str(link))
        link.symlink_to(absent)
        before = {path: path.read_bytes() for path in (record, stale_record)}
        for flags in (["--dry-run"], []):
            result = self.command(self.root, self.migration_command("--all", *flags))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"finish saved move {old} -> {new}: both paths are absent", result.stdout)
            self.assertIn(f"finish saved move {link} -> {absent}: both checkout paths are absent", result.stdout)
            for path in (old, new, link, absent):
                self.assertNotIn(f"keep {path}:", result.stdout)
            for path in (old, new, absent):
                self.assertFalse(os.path.lexists(path))
            self.assertEqual(link.readlink(), absent)
            if flags:
                for path, saved in before.items():
                    self.assertEqual(path.read_bytes(), saved)
        with patch.dict(os.environ, self.environment, clear=True):
            for path in before:
                self.assertEqual(worktrees.read_move(path).stage, worktrees.MoveStage.FINISHED)
        first = self.next_flat_json()
        self.assertEqual(first["path"], str(link))
        self.assertEqual(first["kind"], "old link")
        self.assertEqual(first["fix"], shlex.join(["rm", str(link)]))

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_checks_for_new_use_before_renaming_and_replans_when_free(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        new = self.trees / "origin/fixture-unit/source"
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        write_move = worktrees.write_move
        with patch.dict(os.environ, self.environment, clear=True), ExitStack() as children:
            pids: list[int] = []

            def write_then_start_process(journal: worktrees.MoveJournal) -> None:
                write_move(journal)
                if journal.move.old == old and journal.stage is worktrees.MoveStage.PLANNED and not pids:
                    pids.append(children.enter_context(self.process_in(old)))

            with patch.object(worktrees, "write_move", write_then_start_process), redirect_stdout(first := StringIO()):
                self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
            pid, = pids
            keep = f"keep {old}: in use (pids {pid})"
            self.assertIn(keep, first.getvalue())
            self.assertFalse(new.exists())
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.PLANNED)
            for dry_run in (True, False):
                with redirect_stdout(held := StringIO()):
                    self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=dry_run), 0)
                self.assertIn(keep, held.getvalue())
                self.assertFalse(new.exists())

        with patch.dict(os.environ, self.environment, clear=True), redirect_stdout(resumed := StringIO()):
            self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.FINISHED)
        self.assertIn(f"move {old} -> {new}", resumed.getvalue())
        self.assertEqual(resumed.getvalue().splitlines()[-1], "moved 1, kept in use 0, kept 1")
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_ignores_only_the_idle_shell_of_a_stopped_pane(self) -> None:
        self.check_idle_pane_migration(("child", "non-herdr", "live", "open-file", "mapped-file", "root", "not-ended"))

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_a_pane_shell_that_execs_during_the_herdr_query(self) -> None:
        self.check_idle_pane_migration(("shell-exec",))

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_a_pid_that_is_not_the_pane_shell(self) -> None:
        self.check_idle_pane_migration(("other-shell", "unknown-shell"))

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_a_reused_pid(self) -> None:
        self.check_idle_pane_migration(("reused-pid",))

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_shells_with_missing_path_data(self) -> None:
        self.check_idle_pane_migration(("missing-root", "missing-fd", "missing-maps"))

    def check_idle_pane_migration(self, kept: tuple[str, ...]) -> None:
        self.layout_fixture()
        main = self.migration_main()
        cases = ("stopped", *kept)
        trees = {name: self.add_linked_tree(main, self.trees / name, name) for name in cases}
        list_file = self.root / "list"
        _ = list_file.write_text("".join(f"{old} fixture-unit {name}\n" for name, old in trees.items()))
        record_dir = self.root / "panes"
        record_dir.mkdir()
        registry = self.root / "sessions"
        registry.mkdir()
        self.environment.update(HERDR_PANE_RECORD_DIR=str(record_dir), NOTIFIER_SESSIONS_DIR=str(registry),
                                HERDR_PROC=str(registry))
        snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        owner = next(row for row in snapshot.rows if row.kind == "unit")
        live_id = staff.StaffId(str(uuid4()))
        live_owner = replace(owner, id=live_id, current_session=live_id, name="live-unit", worktree=staff.WORKTREE_UNFILLED)
        snapshot = replace(snapshot, rows=(*snapshot.rows, live_owner))
        _ = Path(self.environment["STAFF_FILE"]).write_text(snapshot.encode())
        live_pid = os.getpid()
        _ = (registry / f"{live_pid}.json").write_text(json.dumps({
            "pid": live_pid, "sessionId": live_id, "name": live_owner.name, "messagingSocketPath": "",
            "procStart": sessions.process_start(live_pid), "updatedAt": 1,
        }))
        entries: dict[str, pane_launch.PaneLaunch] = {}
        parent_processes = [(100, 1, b"herdr\0--session\0agents\0server\0"), (101, 1, b"python3\0")]
        if "child" in cases:
            parent_processes.append((999, 200 + cases.index("child"), b"python3\0"))
        for pid, ppid, argv in parent_processes:
            parent = self.proc / str(pid)
            parent.mkdir()
            _ = (parent / "status").write_text(f"State:\tS\nUid:\t{os.geteuid()}\t{os.geteuid()}\nThreads:\t1\n")
            _ = (parent / "stat").write_text(f"{pid} (fixture) S {ppid}\n")
            _ = (parent / "cmdline").write_bytes(argv)
            (parent / "cwd").symlink_to(self.root)
            (parent / "root").symlink_to("/")
            (parent / "exe").symlink_to(sys.executable)
            (parent / "fd").mkdir()
            _ = (parent / "maps").write_text("")
        responses: dict[str, dict[str, object]] = {}
        for pid, (name, old) in enumerate(trees.items(), 200):
            pane = f"w1:p{pid}"
            launch = pane_launch.launch(pane, live_id if name == "live" else owner.current_session,
                                        str(old), {}, ["claude"])
            launch["ended"] = name != "not-ended"
            entries[pane] = pane_launch.retained_launch(launch, snapshot)
            process = self.proc / str(pid)
            process.mkdir()
            parent = 101 if name == "non-herdr" else 100
            _ = (process / "stat").write_text(f"{pid} (zsh) S {parent} {'0 ' * 17}{pid}\n")
            _ = (process / "comm").write_text("zsh\n")
            _ = (process / "status").write_text(f"State:\tS\nUid:\t{os.geteuid()}\t{os.geteuid()}\nThreads:\t1\n")
            _ = (process / "environ").write_bytes(f"HERDR_PANE_ID={pane}\0".encode())
            (process / "cwd").symlink_to(old)
            (process / "exe").symlink_to("/usr/bin/zsh")
            if name != "missing-root":
                (process / "root").symlink_to(old if name == "root" else "/")
            if name != "missing-fd":
                (process / "fd").mkdir()
            if name == "open-file":
                (process / "fd/7").symlink_to(old / "code.txt")
            mapped = f"00-01 r--p 0 00:1 1 {old / 'code.txt'}\n" if name == "mapped-file" else ""
            if name != "missing-maps":
                _ = (process / "maps").write_text(mapped)
            info = {} if name == "unknown-shell" else {"shell_pid": pid + 100 if name == "other-shell" else pid}
            responses[f"--session agents pane process-info --pane {pane}"] = {
                "code": 0, "stdout": json.dumps({"result": {"process_info": info}}),
            }
        _ = (record_dir / "agents.json").write_text(json.dumps(entries))
        response_file = self.root / "herdr-responses.json"
        _ = response_file.write_text(json.dumps(responses))
        self.environment.update(HERDR_BIN=str(CHECKOUT / "scripts/herdr/fake_herdr.py"),
                                FAKE_HERDR_RESPONSES=str(response_file), FAKE_HERDR_LOG=str(self.root / "herdr.log"))

        if "shell-exec" in cases:
            exec_pid = 200 + cases.index("shell-exec")
            process = self.proc / str(exec_pid)
            old = trees["shell-exec"]
            query = herdr.Herdr.result

            def exec_during_query(server: herdr.Herdr, *args: str) -> dict[str, object]:
                result = query(server, *args)
                if args == ("pane", "process-info", "--pane", f"w1:p{exec_pid}"):
                    _ = (process / "comm").write_text("python3\n")
                    (process / "exe").unlink()
                    (process / "exe").symlink_to("/usr/bin/python3")
                    (process / "fd/7").symlink_to(old / "code.txt")
                return result

            with (patch.dict(os.environ, self.environment, clear=True), redirect_stdout(report := StringIO()),
                  patch.object(pane_reader.HerdrReader, "result", exec_during_query)):
                self.assertEqual(worktrees.migrate_worktrees(list_file, dry_run=True), 0)
            self.assertIn(f"keep {old}: in use (pids {exec_pid})", report.getvalue())
            return

        if "reused-pid" in cases:
            scan = tmp_sweep.process_paths
            reused = 200 + cases.index("reused-pid")
            process_stat = self.proc / str(reused) / "stat"
            start = reused

            def reuse_pid(proc: str, prefix: str | tuple[str, ...], *,
                          require_readable_user_processes: bool = False,
                          ignored_self_fds: frozenset[int] = NO_PROBE_FDS,
                          ) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
                nonlocal start
                result = scan(proc, prefix, require_readable_user_processes=require_readable_user_processes,
                              ignored_self_fds=ignored_self_fds)
                start += 1
                _ = process_stat.write_text(f"{reused} (zsh) S 100 {'0 ' * 17}{start}\n")
                return result

            with (patch.dict(os.environ, self.environment, clear=True), redirect_stdout(report := StringIO()),
                  patch.object(tmp_sweep, "process_paths", side_effect=reuse_pid)):
                self.assertEqual(worktrees.migrate_worktrees(list_file, dry_run=True), 0)
            self.assertIn(f"keep {trees['reused-pid']}: in use (pids {reused})", report.getvalue())
            return

        command = self.migration_command("--list", list_file)
        if "missing-fd" in cases:
            pid = 200 + cases.index("missing-fd")
            for flags in (["--dry-run"], []):
                result = self.command(self.root, [*command, *flags])
                self.assertEqual(result.returncode, 0, result.stderr)
                for old in trees.values():
                    self.assertIn(f"keep {old}: in use: unreadable process {pid}", result.stdout)
                    self.assertFalse(old.is_symlink())
            descriptors = self.proc / str(pid) / "fd"
            descriptors.mkdir()
            (descriptors / "7").symlink_to(trees["missing-fd"] / "code.txt")

        new = self.trees / "origin/fixture-unit/stopped"
        for flags in (["--dry-run"], []):
            result = self.command(self.root, [*command, *flags])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"move {trees['stopped']} -> {new}", result.stdout)
            for pid, name in enumerate(cases[1:], 201):
                with self.subTest(name=name, flags=flags):
                    self.assertIn(f"keep {trees[name]}: in use (pids {pid})", result.stdout)
                    self.assertFalse(trees[name].is_symlink())
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(trees["stopped"]))
        self.assertEqual(self.git(new, "branch", "--show-current"), "stopped")

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_every_candidate_for_an_unreadable_same_user_process(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        first = self.add_linked_tree(main, self.trees / "first", "first")
        second = self.add_linked_tree(main, self.trees / "second", "second")
        for pid, uid in ((100, os.geteuid() + 1), (101, os.geteuid())):
            process = self.proc / str(pid)
            process.mkdir()
            _ = (process / "status").write_text(
                f"State:\tS\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nCapPrm:\t0000000000000000\nThreads:\t1\n")
            (process / "cwd").symlink_to(self.root)
            (process / "maps").mkdir()
        list_file = self.root / "list"
        _ = list_file.write_text(f"{first} fixture-unit first\n{second} fixture-unit second\n")
        result = self.command(self.root, self.migration_command("--all", "--list", list_file))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], "moved 0, kept in use 2, kept 1")
        for path in (first, second):
            self.assertIn(f"keep {path}: in use: unreadable process 101", result.stdout)
            self.assertFalse(path.is_symlink())

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_rechecks_only_unreadable_processes_that_exit(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "fixture-unit-check", "check")
        new = self.trees / "origin/fixture-unit/check"
        scan = tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(101,))
        process = self.proc / "101"
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(tmp_sweep, "process_paths", return_value=scan) as read):
            for exists in (True, False):
                if exists:
                    process.mkdir()
                else:
                    process.rmdir()
                with redirect_stdout(dry := StringIO()):
                    self.assertEqual(worktrees.migrate_worktrees(None, scope=ALL_WORKTREES, dry_run=True), 0)
                if exists:
                    self.assertIn(f"keep {old}: in use: unreadable process 101", dry.getvalue())
                else:
                    self.assertIn(f"move {old} -> {new} |", dry.getvalue())
            self.assertEqual(read.call_count, 4)
            process.mkdir()
            read.side_effect = [scan, tmp_sweep.ProcessUsesKnown([(str(old), 101, tmp_sweep.WORKS_IN)])]
            with redirect_stdout(dry := StringIO()):
                self.assertEqual(worktrees.migrate_worktrees(None, scope=ALL_WORKTREES, dry_run=True), 0)
            self.assertIn(f"keep {old}: in use (pids 101)", dry.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_prints_each_kernel_hidden_process_once_per_run(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        first = self.add_linked_tree(main, self.trees / "first", "first")
        second = self.add_linked_tree(main, self.trees / "second", "second")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{first} fixture-unit first\n{second} fixture-unit second\n")
        uses = tmp_sweep.ProcessUsesKnown([], kernel_hidden=(tmp_sweep.KernelHiddenProcess(17, "fixture-monitor"),))
        line = "not checked (hidden by the kernel): 17 fixture-monitor"
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_migration_processes", return_value=uses) as scan):
            with redirect_stdout(dry := StringIO()):
                self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=True), 0)
            with redirect_stdout(applied := StringIO()):
                self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
        self.assertEqual(scan.call_count, 4)
        self.assertEqual(dry.getvalue().splitlines().count(line), 1)
        self.assertEqual(applied.getvalue().splitlines().count(line), 1)
        self.assertEqual(applied.getvalue().splitlines()[-1], "moved 2, kept in use 0, kept 1")

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_holds_claim_and_lease_during_scan_and_rename(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        marks = (scratch.busy_path(old), old.with_name(old.name + ".lock"))
        for mark in marks:
            mark.touch()
        scan = worktrees._migration_processes  # pyright: ignore[reportPrivateUsage]
        rename = build_folders.rename_checked
        events: list[str] = []

        def assert_held(event: str) -> None:
            for mark in marks:
                with mark.open("rb") as descriptor, self.assertRaises(BlockingIOError):
                    fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append(event)

        def scan_under_lock(paths: tuple[Path, ...], *, ignored_fds: frozenset[int] = NO_PROBE_FDS
                            ) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
            if ignored_fds:
                assert_held("scan")
            return scan(paths, ignored_fds=ignored_fds)

        def rename_under_lock(source: Path, target: Path, expected: tuple[int, int]) -> None:
            assert_held("rename")
            rename(source, target, expected)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_migration_processes", scan_under_lock),
              patch.object(build_folders, "rename_checked", rename_under_lock), redirect_stdout(StringIO())):
            self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
        self.assertEqual(events, ["scan", "rename"])
        for mark in marks:
            with mark.open("rb") as descriptor:
                fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_migration_keeps_a_checkout_at_the_build_unit_folder(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.root / "build/origin/fixture-unit", "source")
        new = self.trees / "origin/fixture-unit/source"
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        command = self.migration_command("--list", list_file)
        for flags in (["--dry-run"], []):
            result = self.command(self.root, [*command, *flags])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"keep {old}: a build unit folder; the build folder model owns it", result.stdout)
            self.assertNotIn(f"move {old} ->", result.stdout)
        self.assertFalse(old.is_symlink())
        self.assertFalse(new.exists())
        self.assertIn(f"worktree {old}", self.git(main, "worktree", "list", "--porcelain"))

    def test_migration_checks_three_build_unit_paths_with_no_config_read(self) -> None:
        self.layout_fixture()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(conf, "read_or_repository", wraps=conf.read_or_repository) as config):
            folders = worktrees.MigrationFolders.configured()
            reads = config.call_count
            for name in ("unit-one", "unit-two", "unit-three"):
                path = folders.build_root / "origin" / name
                reason = worktrees._migration_build_keep(path, folders)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(reason, "a build unit folder; the build folder model owns it")
        self.assertEqual(config.call_count, reads)

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_discards_the_staged_copy_when_the_source_changes(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.root / "build/claude/scratch/source", "source")
        new = self.trees / "origin/fixture-unit/source"
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        scans: list[Path] = []
        journals: list[worktrees.MoveJournal] = []
        scan = worktrees._migration_processes  # pyright: ignore[reportPrivateUsage]
        plan_move = worktrees._plan_move  # pyright: ignore[reportPrivateUsage]

        def plan_copy(move: worktrees.WorktreeMove, *, clone_members: tuple[Path, ...]) -> worktrees.MoveJournal:
            journal = replace(plan_move(move, clone_members=clone_members), copy_tag=uuid4().hex)
            journals.append(journal)
            return journal

        with patch.dict(os.environ, self.environment, clear=True):
            def change_after_copy(paths: tuple[Path, ...], *, ignored_fds: frozenset[int] = NO_PROBE_FDS
                                  ) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
                if ignored_fds:
                    scans.append(paths[0])
                    if len(scans) == 2:
                        self.assertTrue(journals[0].staging.is_dir())
                        _ = (old / "code.txt").write_text("changed\n")
                return scan(paths, ignored_fds=ignored_fds)

            with (patch.object(worktrees, "_plan_move", plan_copy),
                  patch.object(worktrees, "_migration_processes", change_after_copy), redirect_stdout(kept := StringIO())):
                self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 1)
            self.assertIn(f"keep {old}: in use: changed during copy", kept.getvalue())
            self.assertEqual((old / "code.txt").read_text(), "changed\n")
            self.assertFalse(old.is_symlink())
            self.assertFalse(new.exists())
            self.assertFalse(journals[0].staging.exists())
            with redirect_stdout(StringIO()):
                self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
        self.assertEqual((new / "code.txt").read_text(), "changed\n")

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_a_pending_clone_when_a_linked_checkout_is_in_use(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        clone = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        member = self.add_linked_tree(clone, self.trees / "member", "member")
        new = self.trees / "origin/fixture-unit/clone"
        with patch.dict(os.environ, self.environment, clear=True):
            move = worktrees.WorktreeMove(clone, new, "origin", "fixture-unit", "clone", worktrees.MoveOutput.LIVE_UNIT)
            _ = worktrees._open_move(move, clone_members=(member,))  # pyright: ignore[reportPrivateUsage]
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} fixture-unit clone\n{member} fixture-unit member\n")
        command = self.migration_command("--all", "--list", list_file)
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                              cwd=member, stdin=subprocess.PIPE, env=self.environment) as child:
            self.register_process(child.pid)
            for flags, status in ((["--dry-run"], 0), ([], 1)):
                result = self.command(self.root, [*command, *flags])
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertIn(f"keep {clone}: {clone}: {member} stays in use", result.stdout)
                self.assertIn(f"keep {member}: in use (pids {child.pid})", result.stdout)
                self.assertFalse(new.exists())
        self.assertFalse(clone.is_symlink())

    def test_migration_keeps_a_clone_with_a_nested_member_added_after_the_plan(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        clone = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        new = self.trees / "origin/fixture-unit/clone"
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} fixture-unit clone\n")
        member = clone / "member"
        scan = worktrees._migration_processes  # pyright: ignore[reportPrivateUsage]

        def add_member_at_final_scan(paths: tuple[Path, ...], *, ignored_fds: frozenset[int] = NO_PROBE_FDS
                                     ) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
            if ignored_fds:
                _ = self.add_linked_tree(clone, member, "member")
            return scan(paths, ignored_fds=ignored_fds)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_migration_processes", add_member_at_final_scan),
              redirect_stdout(kept := StringIO())):
            self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 1)
        self.assertIn(f"keep {clone}: linked checkouts changed since the plan", kept.getvalue())
        self.assertFalse(clone.is_symlink())
        self.assertFalse(new.exists())
        self.assertEqual(git_files.at(member).common_dir, clone / ".git")

    def test_migration_keeps_a_clone_when_a_finished_member_changes(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        unit = "fixture-unit"
        list_file = self.root / "list"
        foreign_store = git_files.at(self.repository).common_dir
        changes = ("replacement-before-planning", "git-change-before-planning", "git-change-after-planning")
        for change in changes:
            with self.subTest(change=change):
                clone = scratch_root / change
                _ = self.git(self.root, "clone", str(self.origin), str(clone))
                member_name = f"{change}-member"
                old = self.add_linked_tree(clone, scratch_root / member_name, "member")
                clone_new = self.trees / "origin" / unit / change
                with patch.dict(os.environ, self.environment, clear=True):
                    member = worktrees.move_worktree(old, "origin", unit, member_name)
                    journal = worktrees.read_move(worktrees.move_file(old))
                self.assertEqual(journal.stage, worktrees.MoveStage.FINISHED)
                _ = list_file.write_text(f"{clone} {unit} {change}\n{member} {unit} {member_name}-moved\n")
                command = self.migration_command("--all", "--list", list_file)
                registration = git_files.at(member).git_dir / "gitdir"
                registration_before = registration.read_bytes()

                if change != "git-change-after-planning":
                    if change == "replacement-before-planning":
                        original = self.root / "original-member"
                        _ = member.rename(original)
                        _ = self.add_linked_tree(self.repository, member, "replacement")
                        self.assertTrue(journal.destination.matches(original))
                        self.assertFalse(journal.destination.matches(member))
                        reason = "the finished move destination has changed"
                    else:
                        _ = (member / ".git").write_text(f"gitdir: {foreign_store}\n")
                        self.assertTrue(journal.destination.matches(member))
                        reason = f"linked worktree {member} now uses a different Git store"
                    dry = self.command(self.root, [*command, "--dry-run"])
                    applied = self.command(self.root, command)
                    self.assertEqual(dry.returncode, 0, dry.stderr)
                    self.assertEqual(applied.returncode, 1, applied.stdout + applied.stderr)
                    self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
                    self.assertIn(f"keep {member}: {reason}", dry.stdout)
                    self.assertIn(f"keep {clone}: {clone}: linked worktree {member} stays", dry.stdout)
                    self.assertNotIn(f"move {member} ->", dry.stdout)
                    self.assertNotIn(f"move {clone} ->", dry.stdout)
                else:
                    dry = self.command(self.root, [*command, "--dry-run"])
                    self.assertEqual(dry.returncode, 0, dry.stderr)
                    self.assertIn(f"move {clone} -> {clone_new} |", dry.stdout)
                    self.assertIn(f"keep {member}: already moved", dry.stdout)

                    def change_store_at_final_scan(
                        _paths: tuple[Path, ...], *, ignored_fds: frozenset[int] = NO_PROBE_FDS,
                    ) -> tmp_sweep.ProcessUsesKnown:
                        if ignored_fds:
                            _ = (member / ".git").write_text(f"gitdir: {foreign_store}\n")
                        return tmp_sweep.ProcessUsesKnown([])

                    with (patch.dict(os.environ, self.environment, clear=True),
                          patch.object(worktrees, "_migration_processes", change_store_at_final_scan),
                          redirect_stdout(kept := StringIO())):
                        self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 1)
                    self.assertIn(f"keep {clone}: linked worktree {member} now uses a different Git store",
                                  kept.getvalue())
                    self.assertTrue(journal.destination.matches(member))

                self.assertEqual(git_files.at(member).common_dir, foreign_store)
                self.assertEqual(registration.read_bytes(), registration_before)
                self.assertTrue(clone.is_dir() and not clone.is_symlink())
                self.assertFalse(clone_new.exists())

    def test_migration_moves_a_clone_with_a_missing_finished_member(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        clone = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        old = self.add_linked_tree(clone, scratch_root / "member", "member")
        with patch.dict(os.environ, self.environment, clear=True):
            member = worktrees.move_worktree(old, "origin", "fixture-unit", "member")
            journal = worktrees.read_move(worktrees.move_file(old))
        self.assertEqual(journal.stage, worktrees.MoveStage.FINISHED)
        checkout = git_files.at(member)
        registration = checkout.git_dir / "gitdir"
        registration_before = registration.read_bytes()
        shutil.rmtree(member)
        clone_new = member.with_name("clone")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} fixture-unit clone\n")
        command = self.migration_command("--all", "--list", list_file)

        dry = self.command(self.root, [*command, "--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(registration.read_bytes(), registration_before)
        self.assertFalse(clone_new.exists())
        applied = self.command(self.root, command)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
        self.assertIn(f"review {member}: missing registration path", applied.stdout)
        self.assertIn(f"move {clone} -> {clone_new} |", applied.stdout)
        self.assertNotIn("the finished move destination has changed", applied.stdout)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(clone))
        self.assertTrue(clone_new.is_dir())
        self.assertFalse(member.exists())
        self.assertIn(f"worktree {member}", self.git(clone_new, "worktree", "list", "--porcelain"))
        relocated_registration = clone_new / ".git" / registration.relative_to(checkout.common_dir)
        self.assertEqual(relocated_registration.read_bytes(), registration_before)

    def test_migration_keeps_a_clone_when_git_reads_fail(self) -> None:
        self.layout_fixture()
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        is_directory = Path.is_dir
        read_registrations = worktrees.linked_trees
        read_head = git_files.head
        run_git = worktree_records.git
        failures = ("Git directory", "registration", "HEAD", "origin", "HEAD and origin", "subject")
        for has_journal_keep, failure in product((False, True), failures):
            with (self.subTest(has_journal_keep=has_journal_keep, failure=failure),
                  tempfile.TemporaryDirectory(dir=self.root) as folder):
                root = Path(folder)
                build = root / "build"
                _ = write_config_fixture(config, f"roots.workspace={root}/trees\nroots.build={build}\n"
                                         + f"roots.build.{conf.local_host_key_name()}={build}\n")
                scratch_root = build / "claude/scratch"
                scratch_root.mkdir(parents=True)
                damaged = scratch_root / "damaged"
                healthy = scratch_root / "healthy"
                for clone in (damaged, healthy):
                    _ = self.git(self.root, "clone", str(self.origin), str(clone))
                member = self.add_linked_tree(damaged, root / "member", "member")
                missing = self.add_linked_tree(damaged, root / "missing", "missing")
                shutil.rmtree(missing)
                registration = git_files.at(member).git_dir / "gitdir"
                registration_before = registration.read_bytes()
                listed = root / "list"
                subject_checkout = member if has_journal_keep else damaged
                paths = {damaged: "damaged", healthy: "healthy", member: "member", missing: "missing"}
                if failure == "subject":
                    del paths[subject_checkout]
                _ = listed.write_text("".join(f"{path} fixture-unit {name}\n" for path, name in paths.items()))
                destination = root / "trees/origin/fixture-unit"
                journal_reason = "cannot verify the source identity in the saved move"
                journals = worktrees.MigrationJournalView((), {damaged: journal_reason} if has_journal_keep else {})
                origin_error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "origin read failed")

                def is_dir(path: Path) -> bool:
                    if path == damaged / ".git" and failure == "Git directory":
                        raise PermissionError("Git directory read failed")
                    return is_directory(path)

                def registrations(repo: Path) -> tuple[worktrees.RegisteredTree, ...]:
                    if repo == damaged and failure == "registration":
                        raise worktree_records.Refused(1, "registration read failed")
                    return read_registrations(repo)

                def head(checkout: git_files.Checkout) -> git_files.OnBranch | git_files.DetachedHead:
                    if checkout.toplevel == damaged and failure in ("HEAD", "HEAD and origin"):
                        raise OSError("HEAD read failed")
                    return read_head(checkout)

                def git(repo: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
                    if (repo == damaged and failure in ("origin", "HEAD and origin")
                            and arguments == ("remote", "get-url", "origin")):
                        raise origin_error
                    if repo == subject_checkout and failure == "subject" and arguments[:1] == ("log",):
                        raise worktree_records.Refused(1, "subject read failed")
                    return run_git(repo, *arguments, check=check)

                environment = self.environment | {"WORKTREES_STATE_DIR": str(root / "state")}
                with (patch.dict(os.environ, environment, clear=True),
                      patch.object(worktrees, "_migration_journals", return_value=journals),
                      patch.object(Path, "is_dir", is_dir),
                      patch.object(worktrees, "linked_trees", side_effect=registrations),
                      patch.object(git_files, "head", side_effect=head),
                      patch.object(worktrees, "git", side_effect=git)):
                    with redirect_stdout(dry := StringIO()):
                        self.assertEqual(worktrees.migrate_worktrees(listed, scope=ALL_WORKTREES, dry_run=True), 0)
                    self.assertFalse(destination.exists())
                    with redirect_stdout(applied := StringIO()), redirect_stderr(StringIO()):
                        self.assertEqual(worktrees.migrate_worktrees(listed, scope=ALL_WORKTREES, dry_run=False), 1)

                self.assertEqual(dry.getvalue().splitlines()[:-1], applied.getvalue().splitlines()[:-1])
                read_reasons = {
                    "Git directory": "cannot read the clone's Git metadata (Git directory read failed)",
                    "registration": "cannot read the clone's Git metadata (registration read failed)",
                    "HEAD": "cannot read the clone's Git metadata (HEAD read failed)",
                    "origin": f"cannot read the clone's origin ({origin_error})",
                    "HEAD and origin": "cannot read the clone's Git metadata (HEAD read failed)",
                    "subject": "cannot read the Git commit subject (subject read failed)",
                }
                reason = journal_reason if has_journal_keep else read_reasons[failure]
                self.assertIn(f"keep {damaged}: {reason}", applied.getvalue().splitlines())
                self.assertIn(f"move {healthy} -> {destination / 'healthy'} |", applied.getvalue())
                if failure in ("Git directory", "registration"):
                    for unknown in (member, missing):
                        self.assertNotIn(f"review {unknown}:", applied.getvalue())
                else:
                    self.assertIn(f"review {missing}: missing registration path", applied.getvalue().splitlines())
                if failure == "HEAD" or (failure == "subject" and not has_journal_keep):
                    self.assertIn(f"keep {member}: {damaged}: the clone and every linked worktree need move names",
                                  applied.getvalue())
                elif failure in ("origin", "HEAD and origin"):
                    self.assertIn(f"keep {member}: the repository has no usable origin name", applied.getvalue())
                elif failure == "subject":
                    self.assertIn(f"keep {member}: {read_reasons['subject']}", applied.getvalue())
                # Nate: "i don't want links at the old path".
                self.assertFalse(os.path.lexists(healthy))
                self.assertTrue((destination / "healthy").is_dir())
                self.assertTrue(damaged.is_dir() and not damaged.is_symlink())
                self.assertTrue(member.is_dir() and not member.is_symlink())
                self.assertFalse((destination / "damaged").exists())
                self.assertFalse((destination / "member").exists())
                self.assertEqual(registration.read_bytes(), registration_before)

    def test_migration_checks_registered_members_before_journal_history(self) -> None:
        self.layout_fixture()
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        foreign_store = git_files.at(self.repository).common_dir
        for state in ("valid", "foreign", "missing"):
            with self.subTest(state=state), tempfile.TemporaryDirectory(dir=self.root) as folder:
                root = Path(folder)
                build = root / "build"
                _ = write_config_fixture(config, f"roots.workspace={root}/trees\nroots.build={build}\n"
                                         + f"roots.build.{conf.local_host_key_name()}={build}\n")
                scratch_root = build / "claude/scratch"
                scratch_root.mkdir(parents=True)
                clone = scratch_root / "clone"
                _ = self.git(self.root, "clone", str(self.origin), str(clone))
                old = self.add_linked_tree(clone, scratch_root / "member", "member")
                environment = self.environment | {"WORKTREES_STATE_DIR": str(root / "state")}
                with patch.dict(os.environ, environment, clear=True):
                    member = worktrees.move_worktree(old, "origin", "fixture-unit", "member")
                    current = worktrees.read_move(worktrees.move_file(old))
                self.assertEqual(current.stage, worktrees.MoveStage.FINISHED)
                other_source = root / "earlier-source"
                earlier_identity = worktrees.FolderIdentity.read(clone)

                def journal_view(history_first: bool, source_field: str) -> worktrees.MigrationJournalView:
                    move_old, record_source = (member, other_source) if source_field == "move.old" else (other_source, member)
                    history = replace(current, source=earlier_identity, destination=earlier_identity,
                                      move=replace(current.move, old=move_old, new=member.with_name("historical")),
                                      record_source=record_source)
                    self.assertNotEqual(current.destination, history.destination)
                    return worktrees.MigrationJournalView((history, current) if history_first else (current, history), {})

                checkout = git_files.at(member)
                registration = checkout.git_dir / "gitdir"
                registration_before = registration.read_bytes()
                if state == "foreign":
                    _ = (member / ".git").write_text(f"gitdir: {foreign_store}\n")
                    self.assertTrue(current.destination.matches(member))
                elif state == "missing":
                    shutil.rmtree(member)
                clone_new = member.with_name("clone")
                list_file = root / "list"
                _ = list_file.write_text(f"{clone} fixture-unit clone\n{member} fixture-unit moved-member\n")
                plan = worktrees.plan_worktree_migration

                def compare_plans(selection: worktrees.MigrationSelection, snapshot: staff.StaffSnapshot,
                                  folders: worktrees.MigrationFolders, journals: worktrees.MigrationJournalView,
                                  locations: worktrees.MigrationLocations) -> worktrees.WorktreeMigration:
                    expected = plan(selection, snapshot, folders, journals, locations)
                    for history_first, source_field in product((False, True), ("move.old", "source_key")):
                        if not history_first and source_field == "move.old":
                            continue
                        with self.subTest(history_first=history_first, source_field=source_field):
                            view = journal_view(history_first, source_field)
                            self.assertEqual(plan(selection, snapshot, folders, view, locations), expected)
                    return expected

                with (patch.dict(os.environ, environment, clear=True),
                      patch.object(worktrees, "_migration_journals", return_value=journal_view(False, "move.old"))):
                    with (redirect_stdout(dry := StringIO()),
                          patch.object(worktrees, "plan_worktree_migration", compare_plans)):
                        self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=True), 0)
                    self.assertFalse(clone_new.exists())
                    self.assertEqual(registration.read_bytes(), registration_before)
                    with redirect_stdout(applied := StringIO()), redirect_stderr(StringIO()):
                        self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), int(state == "foreign"))

                decisions = [line for line in dry.getvalue().splitlines() if line.startswith(("move ", "keep ", "review "))]
                self.assertEqual(decisions, [line for line in applied.getvalue().splitlines()
                                             if line.startswith(("move ", "keep ", "review "))])
                if state == "foreign":
                    self.assertIn(f"keep {member}: linked worktree {member} now uses a different Git store", decisions)
                    self.assertIn(f"keep {clone}: {clone}: linked worktree {member} stays", applied.getvalue())
                    self.assertFalse(clone_new.exists())
                    self.assertEqual(registration.read_bytes(), registration_before)
                else:
                    self.assertIn(f"move {clone} -> {clone_new} |", applied.getvalue())
                    # Nate: "i don't want links at the old path".
                    self.assertFalse(os.path.lexists(clone))
                    self.assertTrue(clone_new.is_dir())
                    relocated_registration = clone_new / ".git" / registration.relative_to(checkout.common_dir)
                    self.assertEqual(relocated_registration.read_bytes(), registration_before)
                    if state == "missing":
                        self.assertIn(f"review {member}: missing registration path", decisions)
                        self.assertFalse(member.exists())
                    else:
                        self.assertIn(f"keep {member}: already moved", decisions)
                        self.assertEqual(git_files.at(member).common_dir, clone_new / ".git")

    @unittest.skipUnless(sys.platform == "linux", "requires the synthetic /proc scan")
    def test_migration_keeps_a_clone_when_a_member_destination_lock_is_held(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        clone = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        member = self.add_linked_tree(clone, scratch_root / "member", "member")
        new = self.trees / "origin/fixture-unit/member"
        clone_new = new.with_name("clone")
        new.parent.mkdir(parents=True)
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} fixture-unit clone\n{member} fixture-unit member\n")
        command = self.migration_command("--all", "--list", list_file)
        lock = new.with_name(new.name + ".lock")
        with lock.open("wb") as descriptor:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            dry = self.command(self.root, [*command, "--dry-run"])
            applied = self.command(self.root, command)
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertEqual(applied.returncode, 1, applied.stdout + applied.stderr)
            self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
            self.assertIn(f"keep {member}: kept: {lock} held", dry.stdout)
            self.assertIn(f"keep {clone}: {clone}: {member} stays in use", dry.stdout)
            self.assertNotIn(f"move {member} ->", dry.stdout)
            self.assertNotIn(f"move {clone} ->", dry.stdout)
            self.assertTrue(clone.is_dir() and not clone.is_symlink())
            self.assertTrue(member.is_dir() and not member.is_symlink())
            self.assertFalse(new.exists())
            self.assertFalse(clone_new.exists())

        applied = self.command(self.root, command)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(member))
        self.assertFalse(os.path.lexists(clone))
        self.assertTrue(clone_new.is_dir())
        self.assertEqual(git_files.at(new).common_dir, clone_new / ".git")

    def test_migration_publishes_a_staged_copy_after_the_source_reaches_backup(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        old = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(old))
        new = self.trees / "origin/fixture-unit/clone"
        new.parent.mkdir(parents=True)
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "clone", worktrees.MoveOutput.LIVE_UNIT)
        with patch.dict(os.environ, self.environment, clear=True):
            journal = replace(worktrees._open_move(move), copy_tag=uuid4().hex)  # pyright: ignore[reportPrivateUsage]
            _ = shutil.copytree(old, journal.staging, symlinks=True)
            worktrees.write_move(replace(journal, destination=worktrees.FolderIdentity.read(journal.staging)))
            _ = old.rename(journal.backup)
        doc = self.merge_tree / "docs/production.md"
        _ = doc.write_text(f"")

        result = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(result.returncode, 0, result.stderr)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())
        self.assertTrue(journal.backup.is_dir())
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.FINISHED)

    def test_full_migration_names_the_scratch_backup_for_a_blocked_move(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.root / "build/claude/scratch/legacy", "legacy")
        new = self.trees / "origin/fixture-unit/legacy"
        new.parent.mkdir(parents=True)
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "legacy", worktrees.MoveOutput.LIVE_UNIT)
        with patch.dict(os.environ, self.environment, clear=True):
            journal = replace(worktrees._open_move(move), copy_tag=uuid4().hex)  # pyright: ignore[reportPrivateUsage]
            _ = shutil.copytree(old, journal.staging, symlinks=True)
            worktrees.write_move(replace(journal, destination=worktrees.FolderIdentity.read(journal.staging)))
            _ = old.rename(journal.backup)
        new.mkdir()

        command = self.migration_command("--all")
        for blocking in (self.migration_command("--repo", "origin"), command):
            with self.subTest(blocking=blocking):
                blocked = self.command(self.root, blocking)
                self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
                self.assertIn(str(journal.backup), blocked.stderr)
                self.assertTrue(journal.source.matches(journal.backup))

        new.rmdir()
        applied = self.command(self.root, command)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())
        self.assertTrue(journal.source.matches(journal.backup))

    def test_migration_models_a_linked_registration_repair_in_both_modes(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        clone = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        old = self.add_linked_tree(clone, scratch_root / "member", "member")
        new = self.trees / "origin/fixture-unit/member"
        new.parent.mkdir(parents=True)
        clone_new = new.with_name("clone")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} fixture-unit clone\n{old} fixture-unit member\n")
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "member", worktrees.MoveOutput.LIVE_UNIT)
        gitdir = git_files.at(old).git_dir / "gitdir"
        back_pointer = gitdir.read_bytes()
        with patch.dict(os.environ, self.environment, clear=True):
            _ = worktrees._open_move(move)  # pyright: ignore[reportPrivateUsage]
            _ = old.rename(new)

        command = self.migration_command("--all", "--list", list_file)
        dry = self.command(self.root, [*command, "--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(gitdir.read_bytes(), back_pointer)
        self.assertFalse(os.path.lexists(old))

        applied = self.command(self.root, command)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
        self.assertIn(f"move {clone} -> {clone_new} |", dry.stdout)
        self.assertIn(f"keep {new}: already moved", dry.stdout)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertFalse(os.path.lexists(clone))
        self.assertTrue(clone_new.is_dir())
        self.assertEqual(git_files.at(new).common_dir, clone_new / ".git")

    def stage_linked_migration_member(self) -> tuple[Path, Path, worktrees.MoveJournal]:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        clone = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        old = self.add_linked_tree(clone, scratch_root / "member", "member")
        new = self.trees / "origin/fixture-unit/member"
        new.parent.mkdir(parents=True)
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} fixture-unit clone\n{old} fixture-unit member\n")
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "member", worktrees.MoveOutput.LIVE_UNIT)
        with patch.dict(os.environ, self.environment, clear=True):
            journal = replace(worktrees._open_move(move), copy_tag=uuid4().hex)  # pyright: ignore[reportPrivateUsage]
            _ = shutil.copytree(old, journal.staging, symlinks=True)
            journal = replace(journal, destination=worktrees.FolderIdentity.read(journal.staging))
            worktrees.write_move(journal)
            _ = old.rename(journal.backup)
        return clone, list_file, journal

    def test_migration_uses_the_unfinished_journal_in_both_orders(self) -> None:
        clone, list_file, journal = self.stage_linked_migration_member()
        old, new = journal.move.old, journal.move.new
        history = replace(journal, move=replace(journal.move, old=old.with_name("historical-member")),
                          destination=journal.source, stage=worktrees.MoveStage.FINISHED)
        self.assertNotEqual(history.destination, journal.destination)
        decisions: list[list[str]] = []
        with patch.dict(os.environ, self.environment, clear=True):
            for journals in ((journal, history), (history, journal)):
                with (patch.object(worktrees, "_migration_journals",
                                   return_value=worktrees.MigrationJournalView(journals, {})),
                      redirect_stdout(output := StringIO())):
                    self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=True), 0)
                decisions.append(output.getvalue().splitlines()[:-1])
                self.assertIn(f"resume {old} -> {new} |", output.getvalue())
                self.assertIn(f"move {clone} -> {new.with_name('clone')} |", output.getvalue())
                self.assertTrue(journal.destination.matches(journal.staging))
                self.assertFalse(new.exists())
            self.assertEqual(decisions[0], decisions[1])

            duplicate = replace(history, stage=worktrees.MoveStage.PLANNED)
            with (patch.object(worktrees, "_migration_journals",
                               return_value=worktrees.MigrationJournalView((journal, duplicate), {})),
                  self.assertRaisesRegex(ValueError, "multiple unfinished move journals")):
                _ = worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=True)

            with (patch.object(worktrees, "_migration_journals",
                               return_value=worktrees.MigrationJournalView((journal, history), {})),
                  redirect_stdout(output := StringIO())):
                self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
            self.assertEqual(output.getvalue().splitlines()[:-1], decisions[0])
            self.assertTrue(journal.destination.matches(new))

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_migration_keeps_a_clone_with_a_process_in_a_staged_linked_checkout(self) -> None:
        clone, list_file, journal = self.stage_linked_migration_member()
        old, new = journal.move.old, journal.move.new
        command = self.migration_command("--all", "--list", list_file)
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                              cwd=journal.staging, stdin=subprocess.PIPE, env=self.environment) as child:
            self.register_process(child.pid)
            dry = self.command(self.root, [*command, "--dry-run"])
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertTrue(journal.staging.is_dir())
            applied = self.command(self.root, command)
            self.assertEqual(applied.returncode, 1, applied.stderr)
        for result in (dry, applied):
            self.assertIn(f"keep {clone}: {clone}: {new} stays in use", result.stdout)
            self.assertNotIn(f"move {clone} ->", result.stdout)
        self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
        self.assertFalse(clone.is_symlink())
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())

    def check_staged_member_lock(self, *, use_removal_lease: bool) -> None:
        clone, list_file, journal = self.stage_linked_migration_member()
        stage, new = journal.staging, journal.move.new
        lock = stage.with_name(stage.name + ".lock") if use_removal_lease else scratch.busy_path(stage)
        with patch.dict(os.environ, self.environment, clear=True):
            journal_path = worktrees.move_file(journal.source_key)
        journal_before = journal_path.read_bytes()
        registration = git_files.at(stage).git_dir / "gitdir"
        git_before = registration.read_bytes()
        command = self.migration_command("--all", "--list", list_file)

        def move_and_keep_rows(result: subprocess.CompletedProcess[str]) -> list[str]:
            return [line for line in result.stdout.splitlines() if line.startswith(("move ", "keep "))]

        with lock.open("wb") as descriptor:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            dry = self.command(self.root, [*command, "--dry-run"])
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertEqual(journal_path.read_bytes(), journal_before)
            self.assertEqual(registration.read_bytes(), git_before)
            self.assertTrue(journal.destination.matches(stage))
            self.assertFalse(new.exists())
            applied = self.command(self.root, command)
            self.assertEqual(applied.returncode, 1, applied.stdout + applied.stderr)
            self.assertEqual(move_and_keep_rows(dry), move_and_keep_rows(applied))
            for result in (dry, applied):
                self.assertIn(f"keep {clone}: {clone}: {new} stays in use (kept: {lock} held)", result.stdout)
                self.assertNotIn(f"move {clone} ->", result.stdout)
            self.assertFalse(clone.is_symlink())

        dry = self.command(self.root, [*command, "--dry-run"])
        applied = self.command(self.root, command)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertEqual(move_and_keep_rows(dry), move_and_keep_rows(applied))
        clone_new = new.with_name("clone")
        self.assertIn(f"move {clone} -> {clone_new} |", applied.stdout)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(clone))
        self.assertTrue(clone_new.is_dir())
        self.assertEqual(git_files.at(new).common_dir, clone_new / ".git")

    @unittest.skipUnless(sys.platform == "linux", "requires the synthetic /proc scan")
    def test_migration_keeps_a_clone_with_a_held_busy_claim_in_a_staged_linked_checkout(self) -> None:
        self.check_staged_member_lock(use_removal_lease=False)

    @unittest.skipUnless(sys.platform == "linux", "requires the synthetic /proc scan")
    def test_migration_keeps_a_clone_with_a_held_removal_lease_in_a_staged_linked_checkout(self) -> None:
        self.check_staged_member_lock(use_removal_lease=True)

    def test_migration_keeps_a_clone_when_its_staged_member_cannot_be_verified(self) -> None:
        clone, list_file, journal = self.stage_linked_migration_member()
        _ = journal.staging.rename(journal.staging.with_name("unrecorded-location"))
        command = self.migration_command("--all", "--list", list_file)
        dry = self.command(self.root, [*command, "--dry-run"])
        applied = self.command(self.root, command)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(applied.returncode, 1, applied.stdout + applied.stderr)
        self.assertEqual(dry.stdout.splitlines()[:-1], applied.stdout.splitlines()[:-1])
        for result in (dry, applied):
            self.assertIn(f"keep {clone}:", result.stdout)
            self.assertIn(f"cannot verify the saved checkout at {journal.staging}", result.stdout)
            self.assertNotIn("resume ", result.stdout)
            self.assertNotIn(f"move {clone} ->", result.stdout)
        self.assertFalse(journal.move.new.exists())

    def test_migration_recovers_a_renamed_clone_with_a_nested_member(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        old = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(old))
        member = self.add_linked_tree(old, old / "member", "member")
        new = self.trees / "origin/fixture-unit/clone"
        new.parent.mkdir(parents=True)
        move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "clone", worktrees.MoveOutput.LIVE_UNIT)
        with patch.dict(os.environ, self.environment, clear=True):
            _ = worktrees._open_move(move, clone_members=(member,))  # pyright: ignore[reportPrivateUsage]
            worktrees.write_record(worktrees.new_record(member, "member", old, self.base, "", ""))
            _ = old.rename(new)

        result = self.command(self.root, self.migration_command("--all"))
        self.assertEqual(result.returncode, 0, result.stderr)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())
        relocated = new / "member"
        self.assertEqual(git_files.at(relocated).common_dir, new / ".git")
        self.assertIn(f"worktree {relocated}", self.git(new, "worktree", "list", "--porcelain"))
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.FINISHED)
            record = worktree_records.read_record(worktree_records.record_file(relocated))
            self.assertEqual(record.path, str(relocated))
            self.assertEqual(record.repo, str(new))
            self.assertFalse(worktree_records.record_file(member).exists())

    def test_migration_moves_a_detached_clone_with_a_detached_member(self) -> None:
        self.layout_fixture()
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        clone = scratch_root / "clone"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        member = self.add_linked_tree(clone, clone / "member", "member")
        for tree in (clone, member):
            _ = self.git(tree, "switch", "--detach")
        new = self.trees / "origin/fixture-unit/clone"
        relocated = new.with_name("member")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} fixture-unit clone\n{member} fixture-unit member\n")
        with patch.dict(os.environ, self.environment, clear=True):
            prior = worktrees.new_record(member, "member", clone, self.base, "", "")
            worktrees.write_record(prior)
        result = self.command(self.root, self.migration_command("--all", "--list", list_file))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(clone))
        self.assertFalse(os.path.lexists(member))
        self.assertEqual(git_files.at(relocated).common_dir, new / ".git")
        for tree in (new, relocated):
            self.assertEqual(git_files.current_branch(tree), "")
        with patch.dict(os.environ, self.environment, clear=True):
            layout = worktrees.output_record("origin", "fixture-unit", "member")
            self.assertEqual(worktree_records.checkout_record(relocated),
                             replace(prior, path=str(relocated), repo=str(new), layout=layout))
            self.assertIsNone(worktree_records.checkout_record(member))

    def test_migration_moves_scratch_clone_and_repairs_its_linked_worktrees(self) -> None:
        self.layout_fixture()
        self.migration_unit("lfo")
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        with config.open("a") as handle:
            _ = handle.write("repo_word.origin=claude\n")
        scratch_root = self.root / "build/claude/scratch"
        scratch_root.mkdir(parents=True)
        archived = scratch_root / "crprof-8a8cbf"
        _ = self.git(scratch_root, "init", str(archived))
        _ = (archived / "notes").write_text("retain with the old build root")
        clone = scratch_root / "lfo-reach-row-88b16c"
        _ = self.git(self.root, "clone", str(self.origin), str(clone))
        first = self.add_linked_tree(clone, scratch_root / "lfo-float-delay", "float")
        second = self.add_linked_tree(clone, scratch_root / "lfo-open-close", "open")
        for tree in (first, second):
            _ = (git_files.at(tree).git_dir / "cargo-berth-worktree-id").write_text(tree.name)
        list_file = self.root / "list"
        _ = list_file.write_text(f"{clone} lfo reach\n{first} lfo float\n{second} lfo open\n")
        new = self.trees / "claude/lfo"
        plan_move = worktrees._plan_move  # pyright: ignore[reportPrivateUsage]

        def copy_move(move: worktrees.WorktreeMove, *, clone_members: tuple[Path, ...]) -> worktrees.MoveJournal:
            return replace(plan_move(move, clone_members=clone_members), copy_tag=uuid4().hex)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_plan_move", copy_move),
              redirect_stdout(dry_run := StringIO())):
            self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=True), 0)
            self.assertIn(f"keep {archived}: no origin; moves with the build root to old-claude", dry_run.getvalue())
            self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(clone))
            self.assertTrue((new / "reach").is_dir())
            self.assertFalse((new / "reach/target").is_symlink())
            self.assertTrue(any(scratch_root.glob(".worktree-move-*")))
            for old, short in ((first, "float"), (second, "open")):
                self.assertFalse(os.path.lexists(old))
                repaired = git_files.at(new / short)
                self.assertEqual(repaired.common_dir, new / "reach/.git")
                self.assertEqual((repaired.git_dir / "cargo-berth-worktree-id").read_text(), old.name)
            archive = self.root / "build/old-claude"
            _ = scratch_root.parent.rename(archive)
            self.assertEqual((archive / "scratch" / archived.name / "notes").read_text(),
                             "retain with the old build root")
            self.assertEqual(worktrees.migrate_worktrees(list_file, scope=ALL_WORKTREES, dry_run=False), 0)
            for short in ("reach", "float", "open"):
                self.assertEqual((new / short / "target").readlink(), self.root / "build/claude/lfo" / short)

    def test_make_uses_the_exact_main_checkout_for_the_repo_word(self) -> None:
        self.layout_fixture()
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        main = self.migration_main()
        sibling = main.with_name("origin-version")
        _ = self.git(self.root, "clone", str(self.origin), str(sibling))
        unregistered = self.home / "unregistered"
        unregistered.mkdir()
        _ = write_config_fixture(config, "repo_word.claude_commands=claude\n"
                                 + f"main_checkout.{sibling.name}={sibling}\n"
                                 + f"main_checkout.unregistered={unregistered}\n")
        claude = self.home / ".claude"
        _ = self.git(claude, "init", "-b", "main")
        _ = self.git(claude, "commit", "--allow-empty", "-m", "Fixture main")
        _ = self.git(claude, "remote", "add", "origin", "ssh://fixture/claude_commands.git")
        for word in ("missing", sibling.name, "unregistered", "claude_commands"):
            with self.subTest(word=word):
                result = self.command(self.repository,
                                      [sys.executable, str(WORKTREES), "make", word, "fixture-unit", "probe"])
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr.strip(), f"repo name is not approved: {word}")
                self.assertFalse((self.trees / word).exists())
                self.assertFalse((self.root / "build" / word).exists())
        for repo, source in (("origin", main), ("claude", self.home / ".claude")):
            result = self.command(self.repository,
                                  [sys.executable, str(WORKTREES), "make", repo, "fixture-unit", "probe"])
            self.assertEqual(result.returncode, 0, result.stderr)
            target = self.trees / repo / "fixture-unit/probe"
            self.assertEqual(Path(result.stdout.strip()), target)
            self.assertEqual(git_files.at(target).common_dir, git_files.at(source).common_dir)
        migration = self.command(self.root, [*self.migration_command("--all"), "--dry-run"])
        self.assertEqual(migration.returncode, 0, migration.stderr)
        self.assertIn(f"main output {main} -> {self.root}/build/origin/main", migration.stdout)
        self.assertIn(f"keep {sibling}: keeps its current output; {main} is the main checkout for origin",
                      migration.stdout)
        self.assertNotIn(f"main output {sibling} ->", migration.stdout)


if __name__ == "__main__":
    _ = unittest.main()
