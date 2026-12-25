"""Test worktrees checkout."""
from __future__ import annotations
from dataclasses import replace
from datetime import UTC, datetime
import fcntl
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from typing import Callable, cast, override
import unittest
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from scripts.lib.berth_test_support import write_unconfigured_berth
from scripts.lib.in_process_test_support import call_main
from scripts.buildlog.store import host_name
from scripts.lib import (
    build_folder_lock, build_folders, build_copies, cargo_output, copy_record, git_files, removal_guard, scratch,
)
from scripts.lib.conf import UseConfiguredValue
from scripts.lint import folder_audit, sweep, tmp_sweep
from scripts.production import staff
from scripts.worktree import finished_worktrees, worktree_records, worktrees
from scripts.worktree.worktree_lifecycle_test_support import (
    ALL_WORKTREES, CARGO_FOLDER, CHECKOUT, MAKE_WORKTREE, WORKTREES, forked_worktrees,
)
from scripts.worktree.test_worktrees import WorktreeLayoutFixture


REQUEST_COPY_WITH_UNIT_LOCK = """
from contextlib import nullcontext
from pathlib import Path
import sys
from scripts.lib import build_copies
from scripts.worktree import worktrees

source = Path(sys.argv[1])
rename = worktrees.UnitFolderRename("origin", "demo", "renamed", source, source.with_name("renamed"))
with rename.hold_copy_allocations() if "--same-process" in sys.argv else nullcontext():
    try:
        with build_copies.take_copy(source, "HEAD", showrunner="demo", unit="demo",
                                   work="rename", purpose="fixture"):
            raise AssertionError("the copy bypassed the unit lock")
    except BlockingIOError as error:
        print(error)
"""


class WorktreeLifecycleTests(WorktreeLayoutFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        tools = self.root / "unconfigured"
        tools.mkdir()
        write_unconfigured_berth(tools)
        self.environment["PATH"] = str(tools) + os.pathsep + self.environment["PATH"]

    def test_make_checks_the_callers_current_staff_name(self) -> None:
        self.layout_fixture()
        source = self.migration_main()
        self.migration_unit("another-unit")
        staff_file = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(staff_file.read_text())
        rows = tuple(replace(row, former_names=("old-fixture-unit",)) if row.name == "fixture-unit" else row
                     for row in snapshot.rows)
        _ = staff_file.write_text(replace(snapshot, rows=rows).encode())
        self.environment["CODEX_THREAD_ID"] = next(row.current_session for row in rows if row.name == "fixture-unit")

        for entry, command in (("shell", ["bash", str(MAKE_WORKTREE)]),
                               ("cli", [sys.executable, str(WORKTREES), "make"])):
            for typed in ("old-fixture-unit", "another-unit", "fixture-unit"):
                with self.subTest(entry=entry, typed=typed):
                    result = self.command(self.repository, [*command, "origin", typed, entry])
                    destination = self.trees / "origin" / typed / entry
                    if typed == "fixture-unit":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(Path(result.stdout.strip()), destination)
                        self.assertEqual(self.git(destination, "branch", "--show-current"), f"{typed}-{entry}")
                        self.hold_in_use(destination)
                    else:
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertEqual(result.stderr.splitlines(), [
                            f"make: unit {typed!r} differs from the caller's current name 'fixture-unit'",
                        ])
                        self.assertFalse(destination.exists())
                        branch = self.command(source, ["git", "show-ref", "--verify", "--quiet",
                                                       f"refs/heads/{typed}-{entry}"])
                        self.assertEqual(branch.returncode, 1, branch.stderr)

    def test_make_uses_the_session_owner_when_the_directory_has_no_staff_row(self) -> None:
        self.layout_fixture()
        source = self.migration_main()
        snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        owner = next(row for row in snapshot.rows if row.name == "fixture-unit")
        self.environment["CODEX_THREAD_ID"] = owner.current_session

        for entry, command in (("shell", ["bash", str(MAKE_WORKTREE)]),
                               ("cli", [sys.executable, str(WORKTREES), "make"])):
            with self.subTest(entry=entry, name="wrong"):
                result = self.command(self.root, [*command, "origin", "wrong", entry])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr.splitlines(), [
                    "make: unit 'wrong' differs from the caller's current name 'fixture-unit'",
                ])
                self.assertFalse((self.trees / "origin/wrong" / entry).exists())
                self.assertNotIn(f"wrong-{entry}", self.git(source, "branch", "--list"))

            with self.subTest(entry=entry, name=owner.name):
                result = self.command(self.root, [*command, "origin", owner.name, entry])
                target = self.trees / "origin" / owner.name / entry
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(target))
                self.assertEqual(self.git(target, "branch", "--show-current"), f"{owner.name}-{entry}")
                self.hold_in_use(target)
                record = self.record(target)
                self.assertEqual(record["branch"], f"{owner.name}-{entry}")
                self.assertEqual(record["owner"], owner.name)
                self.assertEqual(record["merge_branch"], "integration")

    def test_make_refuses_a_session_in_the_worktree_of_another_unit(self) -> None:
        self.layout_fixture()
        source = self.migration_main()
        self.migration_unit("another-unit")
        snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        self.environment["CODEX_THREAD_ID"] = next(row.current_session for row in snapshot.rows
                                                   if row.name == "another-unit")
        for entry, command in (("shell", ["bash", str(MAKE_WORKTREE)]),
                               ("cli", [sys.executable, str(WORKTREES), "make"])):
            for typed in ("fixture-unit", "another-unit"):
                with self.subTest(entry=entry, typed=typed):
                    result = self.command(self.repository, [*command, "origin", typed, entry])
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stderr.splitlines(), [
                        "make: the working directory belongs to 'fixture-unit', not to the caller 'another-unit'",
                    ])
                    self.assertFalse((self.trees / "origin" / typed / entry).exists())
                    self.assertNotIn(f"{typed}-{entry}", self.git(source, "branch", "--list"))

    def test_make_checks_a_showrunner_caller_by_its_own_row(self) -> None:
        self.layout_fixture()
        source = self.migration_main()
        snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        runner = next(row for row in snapshot.rows if row.kind == "showrunner")
        self.environment["CODEX_THREAD_ID"] = runner.current_session
        for entry, command in (("shell", ["bash", str(MAKE_WORKTREE)]),
                               ("cli", [sys.executable, str(WORKTREES), "make"])):
            with self.subTest(entry=entry):
                result = self.command(self.root, [*command, "origin", "fixture-unit", entry])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stderr.splitlines(), [
                    f"make: unit 'fixture-unit' differs from the caller's current name {runner.name!r}"])
                self.assertFalse((self.trees / "origin/fixture-unit" / entry).exists())
                self.assertNotIn(f"fixture-unit-{entry}", self.git(source, "branch", "--list"))
        # The showrunner's own name passes the staff check.
        result = self.command(self.root, [sys.executable, str(WORKTREES), "make", "origin", runner.name, "own"])
        target = self.trees / "origin" / runner.name / "own"
        self.assertEqual(result.returncode, 0, result.stderr)
        self.hold_in_use(target)
        self.assertEqual(self.record(target)["owner"], runner.name)

    def test_a_caller_with_no_staff_row_makes_the_typed_unit_as_before(self) -> None:
        self.layout_fixture()
        _ = self.migration_main()
        self.environment["CODEX_THREAD_ID"] = str(uuid4())
        for entry, command in (("shell", ["bash", str(MAKE_WORKTREE)]),
                               ("cli", [sys.executable, str(WORKTREES), "make"])):
            with self.subTest(entry=entry):
                result = self.command(self.root, [*command, "origin", "fixture-unit", entry])
                target = self.trees / "origin/fixture-unit" / entry
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(target))
                self.hold_in_use(target)
                record = self.record(target)
                self.assertEqual((record["owner"], record["merge_branch"]), ("", "main"))

    def test_make_refuses_when_the_staff_file_cannot_be_read(self) -> None:
        self.layout_fixture()
        source = self.migration_main()
        _ = Path(self.environment["STAFF_FILE"]).write_text("{not json")
        for entry, command in (("shell", ["bash", str(MAKE_WORKTREE)]),
                               ("cli", [sys.executable, str(WORKTREES), "make"])):
            with self.subTest(entry=entry):
                result = self.command(self.root, [*command, "origin", "demo", entry])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotEqual(result.stderr.strip(), "")
                self.assertFalse((self.trees / "origin/demo" / entry).exists())
                self.assertNotIn(f"demo-{entry}", self.git(source, "branch", "--list"))

    def test_migration_uses_origin_alias_and_strips_legacy_names(self) -> None:
        self.next_flat_fixture()
        self.migration_unit("statusline-role")
        self.migration_unit("former-foreign")
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        with config.open("a") as handle:
            _ = handle.write("repo_word.claude_commands=claude\n")
        main = self.migration_main()
        _ = self.git(self.repository, "remote", "set-url", "origin", "git@fixture:owner/claude_commands.git")
        _ = self.git(main, "remote", "set-url", "origin", "git@fixture:owner/claude_commands.git")
        names = (
            ("claude_commands-Nates-MacBook-Pro-2023-fixture-unit", "init/claude-fixture-unit", "worktree"),
            ("claude-natedev-fixture-unit-aws", "fixture-unit-other", "aws"),
            ("claude-fixture-unit-25", "init/claude_commands-Nates-MacBook-Pro-2023-fixture-unit-phase-25", "phase-25"),
            ("claude-old-fixture-unit-review", "old-fixture-unit-review", "review"),
        )
        for old, branch, _ in names:
            _ = self.add_linked_tree(main, self.trees / old, branch)
        production = self.add_linked_tree(main, self.trees / "claude-fixture-unit-showrunner", "integration-copy")
        doc = production / "docs/production.md"
        _ = doc.write_text("- **Formerly:** `old-fixture-unit`\n")
        _ = self.bind_showrunner_document(doc)
        harness = self.add_linked_tree(main, main / ".claude/worktrees/fixture-unit", "harness")
        gate = self.add_linked_tree(main, self.root / "build/claude/scratch/gate-fixture-unit", "gate")
        repo_unit = self.add_linked_tree(main, self.trees / "origin-other", "repo-unit")
        _ = self.git(repo_unit, "commit", "--allow-empty", "-m", "checkpoint(claude): save work")
        status = self.add_linked_tree(main, self.trees / "claude-legacy-status", "statusline-role")
        _ = self.git(status, "commit", "--allow-empty", "-m", "checkpoint(claude-old-fixture-unit-statusline-role): save")
        foreign = main.with_name("foreign")
        _ = self.git(self.root, "clone", str(self.origin), str(foreign))
        _ = self.git(foreign, "remote", "set-url", "origin", "git@fixture:owner/foreign.git")
        unknown = self.add_linked_tree(foreign, self.trees / "foreign-fixture-unit-probe", "probe")
        _ = self.git(unknown, "commit", "--allow-empty", "-m", "checkpoint(old-fixture-unit-fixture-unit): save")
        fallback = self.add_linked_tree(foreign, self.trees / "foreign-fixture-unit-example", "example")
        _ = self.git(fallback, "commit", "--allow-empty", "-m", "shrink(old-fixture-unit-former-foreign): save")
        wrapped = self.add_linked_tree(main, self.trees / "wrapped-fixture-unit", "wrapped")
        archived = wrapped / "docs/wrapped-production.md"
        _ = archived.write_text("# Wrapped production\n")
        with patch.dict(os.environ, self.environment, clear=True):
            _ = staff.ensure("showrunner", name="wrapped", runtime_id=staff.StaffId(str(uuid4())),
                             doc=staff.WrappedDoc(host_name(), archived))
        result = self.command(self.root, [*self.migration_command("--all"), "--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        for old, _, short in names:
            self.assertIn(f"move {self.trees / old} -> {self.trees}/claude/fixture-unit/{short} |", result.stdout)
        snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        showrunner = next(row for row in snapshot.rows if row.kind == "showrunner" and row.name == "fixture-production")
        self.assertIn(f"keep {production}: Nate's go required; ", result.stdout)
        self.assertIn(f"unit_move.py move-folder --unit {showrunner.id} --to {self.trees}/claude/fixture-production/worktree",
                      result.stdout)
        self.assertIn(f"keep {harness}: Claude Code owns this worktree", result.stdout)
        self.assertIn(f"keep {gate}: the maker owns this worktree", result.stdout)
        self.assertIn(f"keep {wrapped}: Nate's go required; ", result.stdout)
        self.assertIn(f"worktrees.py move {wrapped} wrapped worktree", result.stdout)
        self.assertIn(f"keep {repo_unit}: unit unknown", result.stdout)
        self.assertIn(f"move {status} -> {self.trees}/claude/statusline-role/legacy-status | statusline-role | legacy-status "
                      + "| commit subject | retired-unit", result.stdout)
        self.assertIn(f"keep {unknown}: unit unknown", result.stdout)
        self.assertIn(f"move {fallback} -> {self.trees}/foreign/former-foreign/fixture-unit-example | former-foreign "
                      + "| fixture-unit-example | commit subject | retired-unit", result.stdout)
        self.assertNotIn(f"{self.trees}/claude_commands/", result.stdout)

    def test_migration_keeps_claude_code_worktrees_through_parent_links(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        aliases = (
            (self.trees / ".claude/worktrees", self.trees / "plain", "registered"),
            (self.trees / "alias", self.root / "protected/.claude/worktrees", "resolved"),
        )
        listed: dict[Path, worktrees.ListedWorktree] = {}
        for registered_parent, physical_parent, name in aliases:
            physical = self.add_linked_tree(main, physical_parent / name, name)
            registered_parent.parent.mkdir(parents=True, exist_ok=True)
            registered_parent.symlink_to(physical_parent, target_is_directory=True)
            registered = registered_parent / name
            _ = (git_files.at(physical).git_dir / "gitdir").write_text(f"{registered}/.git\n")
            listed[registered] = worktrees.ListedWorktree(worktrees.StaffUnitName("fixture-unit"), name)
            self.assertEqual(registered.resolve(strict=True), physical)
            self.assertIn(f"worktree {registered}", self.git(main, "worktree", "list", "--porcelain"))
        with patch.dict(os.environ, self.environment, clear=True):
            plan = worktrees.plan_worktree_migration(
                worktrees.MigrationSelection(ALL_WORKTREES, listed), worktrees.staff_record(),
                worktrees.MigrationFolders.configured(),
                worktrees.MigrationJournalView((), {}), worktrees.MigrationLocations({}))
        self.assertEqual(plan.moves, ())
        for registered in listed:
            self.assertEqual(plan.skipped[registered], "Claude Code owns this worktree")

    def test_make_checks_the_output_before_creating_a_checkout(self) -> None:
        self.layout_fixture()
        build = self.make_output_fixture()
        _ = self.migration_main()
        foreign_origin = self.root / "foreign.git"
        _ = self.git(self.root, "clone", "--bare", str(self.origin), str(foreign_origin))
        # A checkout outside ~/rust with no main_checkout key gives no approved name.
        _ = self.git(self.root, "clone", str(foreign_origin), str(self.root / "elsewhere/foreign"))
        for repo, unit, short, reason in (
                ("foreign", "fixture-unit", "probe", "repo name is not approved: foreign"),
                ("origin", "unknown", "probe", "unit name is not approved: unknown"),
                ("origin", "fixture-unit", "+probe", "path does not match a configured form")):
            with self.subTest(repo=repo, unit=unit, short=short):
                refused = self.command(self.repository, ["bash", str(MAKE_WORKTREE), repo, unit, short])
                self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (1, "", reason + "\n"))
                self.assertFalse((self.trees / repo).exists())
                self.assertFalse(build.exists())
        made = self.command(self.repository, ["bash", str(MAKE_WORKTREE), "origin", "fixture-unit", "probe"])
        checkout = self.trees / "origin/fixture-unit/probe"
        output = build / "origin/fixture-unit/probe"
        self.assertEqual((made.returncode, made.stdout), (0, f"{checkout}\n"), made.stderr)
        self.assertTrue(output.is_dir())
        self.assertEqual((checkout / "target").readlink(), output)

    def test_make_refusal_uses_the_staff_snapshot_of_make(self) -> None:
        self.layout_fixture()
        _ = self.migration_main()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(staff, "authority_snapshot", side_effect=AssertionError("make read the staff record again"))):
            self.assertEqual(
                finished_worktrees.make_refusal("origin", "fixture-unit", "probe", staff.StaffSnapshot(())), "")

    def test_make_uses_the_checked_output_after_the_configuration_changes(self) -> None:
        self.layout_fixture()
        build = self.make_output_fixture()
        _ = self.migration_main()
        other = self.root / "other-build"
        match_path = removal_guard.RemovalGuard.match_planned_path

        def change_root(guard: removal_guard.RemovalGuard, output: Path) -> removal_guard.Form | removal_guard.MirrorForm:
            form = match_path(guard, output)
            _ = self.make_output_fixture(other)
            return form

        args = ["origin", "fixture-unit", "probe"]
        with patch.object(removal_guard.RemovalGuard, "match_planned_path", new=change_root):
            made = call_main(lambda: finished_worktrees.main(args), [MAKE_WORKTREE, *args],
                             env=self.environment, cwd=self.repository)
        checkout = self.trees / "origin/fixture-unit/probe"
        output = build / "origin/fixture-unit/probe"
        self.assertEqual((made.returncode, made.stdout), (0, f"{checkout}\n"), made.stderr)
        self.assertTrue(output.is_dir())
        self.assertEqual((checkout / "target").readlink(), output)
        self.assertFalse(other.exists())

    def test_allocator_refuses_an_output_under_a_different_repo_word(self) -> None:
        self.layout_fixture(source=self.repository)
        with patch.dict(os.environ, self.environment, clear=True):
            checkout = build_folders.worktree_path("origin", "fixture-unit", "probe")
            layout = worktrees.output_record("foreign", "fixture-unit", "probe")
            self.assertEqual(worktrees.checked_output(layout), layout.output)
            branch = build_folders.NewWorktreeBranch("fixture-unit-probe", "HEAD")

            with self.assertRaisesRegex(ValueError, "invalid worktree output in the record"):
                _ = worktrees.create_checkout(checkout, self.repository, branch, layout)

            self.assertFalse(checkout.exists())
            self.assertFalse(layout.output.exists())
            self.assertFalse(worktrees.has_branch(self.repository, branch.name))

    def test_allocator_refuses_the_name_of_a_task_clone(self) -> None:
        self.layout_fixture(source=self.repository)
        with patch.dict(os.environ, self.environment, clear=True):
            checkout = build_folders.worktree_path("origin", "fixture-unit", "probe")
            layout = worktrees.output_record("origin", "fixture-unit", "probe")
            layout.output.mkdir(parents=True)
            _ = (layout.output / copy_record.RECORD).write_text(json.dumps(
                {"task": "gate:probe", "test_hana_clone": True, "clone_path": str(layout.output)}))
            with self.assertRaisesRegex(FileExistsError, "a task clone has this name"):
                _ = worktrees.create_checkout(checkout, self.repository,
                                              build_folders.NewWorktreeBranch("fixture-unit-probe", "HEAD"), layout)
            self.assertFalse(checkout.exists())

    def test_make_leaves_the_build_root_absent_when_the_move_lock_is_held(self) -> None:
        self.layout_fixture()
        build = self.make_output_fixture()
        _ = self.migration_main()
        with patch.dict(os.environ, self.environment, clear=True), worktrees.move_lock():
            refused = self.command(self.repository, ["bash", str(MAKE_WORKTREE), "origin", "fixture-unit", "probe"])
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertEqual(refused.stderr, "another worktree move is in progress\n")
            self.assertFalse(build.exists())
            self.assertFalse((self.trees / "origin").exists())

    def test_make_refuses_a_build_root_that_changes_after_validation(self) -> None:
        self.layout_fixture()
        build = self.make_output_fixture()
        source = self.migration_main()
        build.mkdir()
        moved = build.with_name("old-build")
        match_path = removal_guard.RemovalGuard.match_planned_path

        def replace_root(guard: removal_guard.RemovalGuard, output: Path) -> removal_guard.Form | removal_guard.MirrorForm:
            form = match_path(guard, output)
            _ = build.rename(moved)
            build.mkdir()
            return form

        args = ["origin", "fixture-unit", "probe"]
        with patch.object(removal_guard.RemovalGuard, "match_planned_path", new=replace_root):
            refused = call_main(lambda: finished_worktrees.main(args), [MAKE_WORKTREE, *args],
                                env=self.environment, cwd=self.repository)
        self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (1, "", "the build root changed\n"))
        self.assertFalse((self.trees / "origin").exists())
        self.assertEqual(self.git(source, "branch", "--list", "fixture-unit-probe"), "")
        self.assertEqual(tuple(build.iterdir()), ())
        self.assertEqual(tuple(moved.iterdir()), ())

    def test_make_never_creates_parents_in_a_replaced_build_root(self) -> None:
        self.layout_fixture()
        build = self.make_output_fixture()
        _ = self.migration_main()
        build.mkdir()
        moved = build.with_name("old-build")
        authorize = build_folders.authorized_removal_parent
        open_parent = build_folder_lock.folder_parent
        output = build / "origin/fixture-unit/probe"

        def replace_root(path: Path) -> None:
            if path == output and not moved.exists():
                _ = build.rename(moved)
                build.mkdir()

        @contextmanager
        def replace_before_open(path: Path, *, root: Path | UseConfiguredValue,
                                create: bool = False) -> Generator[build_folders.AuthorizedRemovalParent]:
            replace_root(path)
            with authorize(path, root=root, create=create) as parent:
                yield parent

        @contextmanager
        def replace_before_legacy_open(path: Path, root: Path, *, create: bool) -> Generator[int]:
            replace_root(path)
            with open_parent(path, root, create=create) as parent:
                yield parent

        args = ["origin", "fixture-unit", "probe"]
        with (patch.object(build_folders, "authorized_removal_parent", new=replace_before_open),
              patch.object(build_folder_lock, "folder_parent", new=replace_before_legacy_open)):
            refused = call_main(lambda: finished_worktrees.main(args), [MAKE_WORKTREE, *args],
                                env=self.environment, cwd=self.repository)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
        self.assertIn("the build root changed", refused.stderr)
        self.assertEqual(tuple(build.iterdir()), ())
        self.assertFalse(os.path.lexists(self.trees / "origin/fixture-unit/probe/target"))

    def test_make_refuses_a_link_in_the_new_build_root(self) -> None:
        self.layout_fixture()
        parent = self.root / "parent"
        _ = self.make_output_fixture(parent / "build")
        source = self.migration_main()
        other = self.root / "other"
        other.mkdir()
        match_path = removal_guard.RemovalGuard.match_planned_path

        def link_parent(guard: removal_guard.RemovalGuard, output: Path) -> removal_guard.Form | removal_guard.MirrorForm:
            form = match_path(guard, output)
            parent.symlink_to(other, target_is_directory=True)
            return form

        args = ["origin", "fixture-unit", "probe"]
        with patch.object(removal_guard.RemovalGuard, "match_planned_path", new=link_parent):
            refused = call_main(lambda: finished_worktrees.main(args), [MAKE_WORKTREE, *args],
                                env=self.environment, cwd=self.repository)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
        self.assertFalse((self.trees / "origin").exists())
        self.assertEqual(self.git(source, "branch", "--list", "fixture-unit-probe"), "")
        self.assertEqual(tuple(other.iterdir()), ())

    def test_make_refuses_the_mirror_form_under_the_build_root(self) -> None:
        self.layout_fixture()
        build = self.make_output_fixture(self.home / "build")
        _ = self.migration_main()
        mirror = build / "origin/fixture-unit"
        output = mirror / "origin"

        def mirror_layout(home: Path) -> tuple[Path, removal_guard.MirrorForm]:
            self.assertEqual(home, self.home)
            return mirror, removal_guard.MirrorForm.MAC

        args = ["origin", "fixture-unit", "origin"]
        with patch.object(removal_guard, "_mirror_layout", new=mirror_layout):
            refused = call_main(lambda: finished_worktrees.main(args), [MAKE_WORKTREE, *args],
                                env=self.environment, cwd=self.repository)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertEqual(refused.stderr, f"path does not match a configured form: {output}\n")
        self.assertFalse((self.trees / "origin").exists())
        self.assertFalse(build.exists())

    def test_layout_make_records_names_and_lists_output_with_the_source(self) -> None:
        self.layout_fixture()
        for unit, short_name, branch in (("demo", "probe", "demo-probe"),
                                         ("pulse-shape", "extra", "pulse-shape-extra")):
            with self.subTest(unit=unit, short_name=short_name):
                tree = self.make_layout(unit, short_name)
                self.assertEqual(tree, self.trees / "origin" / unit / short_name)
                self.assertEqual(self.git(tree, "branch", "--show-current"), branch)
                output = self.root / "build/origin" / unit / short_name
                self.assertEqual((tree / "target").readlink(), output)
                saved = cast(dict[str, object], json.loads(self.record_path(tree).read_text()))
                self.assertEqual((saved["unit"], saved["short_name"], saved["output"]),
                                 (unit, short_name, str(output)))
                self.assertEqual((saved["owner"], saved["merge_branch"]), (unit, "integration"))
        tree = self.trees / "origin/demo/probe"
        output = self.root / "build/origin/demo/probe"
        _ = (output / "artifact").write_text("output")
        with output.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            busy = self.command(self.home / "rust/origin", [sys.executable, str(WORKTREES), "remove", str(tree)])
            self.assertEqual(busy.returncode, 0, busy.stderr)
            self.assertTrue(tree.is_dir())
            self.assertTrue(output.is_dir())
        gone = self.command(self.home / "rust/origin", [sys.executable, str(WORKTREES), "remove", str(tree)])
        self.assertEqual(gone.returncode, 0, gone.stderr)
        self.assertTrue(tree.is_dir())
        self.assertEqual((output / "artifact").read_text(), "output")
        for path in (tree, output):
            self.assertIn(f"kept for a manual removal list: {path}", gone.stderr)

    def test_remove_uses_the_repository_of_the_worktree_path(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        other = self.other_main()
        result = self.command(other, [sys.executable, str(WORKTREES), "remove", str(tree)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"kept for a manual removal list: {tree} (worktrees, the checkout is selected for removal)",
                      result.stderr)
        self.assertTrue(tree.is_dir())

    def test_remove_keeps_the_checkout_when_release_fails(self) -> None:
        from scripts.direct.test_phase_reservation import busy_checkout_ledger

        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        self.environment["PATH"] = busy_checkout_ledger(self.root, tree, self.environment)
        head = self.git(tree, "rev-parse", "HEAD")
        result = self.command(self.repository, [sys.executable, str(WORKTREES), "remove", str(tree)])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fixture-claim: fixture ledger busy", result.stderr)
        self.assertNotIn("kept for a manual removal list", result.stderr)
        self.assertEqual(self.git(tree, "rev-parse", "HEAD"), head)

    def test_remove_lists_no_output_folder_that_is_gone(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        output = (tree / "target").readlink()
        shutil.rmtree(output)
        result = self.command(self.home / "rust/origin", [sys.executable, str(WORKTREES), "remove", str(tree)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"kept for a manual removal list: {tree} (worktrees, the checkout is selected for removal)",
                      result.stderr)
        self.assertNotIn(str(output), result.stderr)

    def test_remove_refuses_a_worktree_from_a_different_named_repository(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        _ = self.other_main()
        result = self.command(self.home / "rust/origin",
                              [sys.executable, str(WORKTREES), "remove", str(tree), "--repo", "other"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.splitlines(), [f"{tree}: worktree belongs to another repository"])
        self.assertTrue(tree.is_dir())

    def test_remove_refuses_a_missing_checkout_recorded_for_another_repository(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        output = (tree / "target").readlink()
        _ = self.other_main()
        record = self.record_path(tree)
        saved = record.read_bytes()
        _ = self.git(self.home / "rust/origin", "worktree", "remove", "--force", str(tree))

        command = [sys.executable, str(WORKTREES), "remove", str(tree), "--repo"]
        refused = self.command(self.root, [*command, "other"])
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(refused.stderr.splitlines(), [f"{tree}: worktree belongs to another repository"])
        self.assertEqual(record.read_bytes(), saved)

        reported = self.command(self.root, [*command, "origin"])
        self.assertEqual(reported.returncode, 0, reported.stdout + reported.stderr)
        self.assertIn(f"kept for a manual removal list: {output}", reported.stderr)
        self.assertFalse(record.exists())

    def test_remove_checks_git_registration_for_a_missing_checkout_without_a_record(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        tree = self.add_linked_tree(main, self.trees / "registered", "registered")
        _ = tree.rename(self.trees / "renamed")
        command = [sys.executable, str(WORKTREES), "remove", "--repo", "origin"]

        reported = self.command(self.root, [*command, str(tree)])
        self.assertEqual(reported.returncode, 0, reported.stdout + reported.stderr)
        self.assertIn(f"kept for a manual removal list: {tree}", reported.stderr)

        missing = self.trees / "unregistered"
        refused = self.command(self.root, [*command, str(missing)])
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(refused.stderr.splitlines(), [f"{missing}: worktree is not registered in {main}"])

    def test_remove_keeps_the_record_of_a_missing_detached_worktree(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        record = self.record_path(tree)
        saved = record.read_bytes()
        _ = self.git(tree, "switch", "--detach")
        _ = tree.rename(tree.with_name("unavailable"))

        result = self.command(self.root, [sys.executable, str(WORKTREES), "remove", "--repo", "origin", str(tree)])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"kept for a manual removal list: {tree}", result.stderr)
        self.assertEqual(record.read_bytes(), saved)

    def test_remove_refuses_an_absorbed_submodule_main_checkout(self) -> None:
        submodule = self.repository / "modules/sample"
        _ = self.git(self.repository, "submodule", "add", str(self.origin), str(submodule))
        self.assertTrue((submodule / ".git").is_file())
        result = self.command(self.root, [sys.executable, str(WORKTREES), "remove", str(submodule)])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(), [f"{submodule}: cannot remove the main checkout"])

    def test_remove_requests_the_checkout_root_for_other_paths(self) -> None:
        for path in (self.repository / "missing", self.trees, self.merge_tree / "docs"):
            with self.subTest(path=path):
                result = self.command(self.repository, [sys.executable, str(WORKTREES), "remove", str(path)])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.splitlines(), [
                    f"{path}: not a Git checkout root. Give the checkout root, or use --repo WORD.",
                ])

    def test_a_try_folder_is_a_named_worktree_and_removal_keeps_unsaved_work(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "try-C12")
        self.assertEqual(tree, self.trees / "origin/demo/try-C12")
        self.assertEqual(self.git(tree, "branch", "--show-current"), "demo-try-C12")
        self.assertEqual((tree / "target").readlink(), self.root / "build/origin/demo/try-C12")
        other = self.make_layout("other", "try-C12")
        _ = (other / "notes.txt").write_text("work")
        python = self.home / ".claude/scripts/lib/py"
        code = "from scripts.worktree.worktrees import remove_named; print(remove_named('demo', 'try-C12'))"
        removed = self.command(self.repository, [str(python), "-c", code])
        self.assertEqual((removed.returncode, removed.stdout), (0, "[]\n"), removed.stderr)
        self.assertIn(f"kept for a manual removal list: {tree} (worktrees, the checkout is selected for removal)",
                      removed.stderr)
        self.assertNotIn(str(other), removed.stderr)
        code = "from scripts.worktree.worktrees import remove_named; print(*remove_named('other', 'try-C12'))"
        kept = self.command(self.repository, [str(python), "-c", code])
        self.assertEqual(kept.returncode, 0, kept.stderr)
        command = shlex.join([str(python), str(self.home / ".claude/scripts/worktree/worktrees.py"), "remove", str(other)])
        self.assertEqual(kept.stdout, f"{other} kept: dirty worktree: ?? notes.txt. Save the work, then run: {command}\n")
        self.assertNotIn("kept for a manual removal list", kept.stderr)
        printed = shlex.split(kept.stdout.split("then run: ", 1)[1])
        reported = self.command(self.root, printed)
        self.assertEqual(reported.returncode, 0, reported.stdout + reported.stderr)
        self.assertIn(f"kept for a manual removal list: {other}", reported.stderr)

    def test_make_carries_direnv_permission_only_for_the_allowed_source_file(self) -> None:
        self.layout_fixture()
        source = self.home / "rust/origin"
        source.parent.mkdir()
        _ = self.git(self.root, "clone", str(self.repository), str(source))
        _ = self.git(source, "remote", "set-url", "origin", str(self.origin))
        source_rc = source / ".envrc"
        original = b"export FIXTURE=tracked\n"
        _ = source_rc.write_bytes(original)
        target_rc = source / "fixture.envrc"
        _ = target_rc.write_bytes(original)
        _ = self.git(source, "add", source_rc.name, target_rc.name)
        _ = self.git(source, "commit", "-m", "Add the fixture environment")

        log = self.root / "direnv.log"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        direnv = bin_dir / "direnv"
        link_target = self.root / "nested"
        link_target.mkdir()
        (self.repository / "bin-link").symlink_to(link_target, target_is_directory=True)
        _ = direnv.write_text(rf"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with Path(os.environ["DIRENV_TEST_LOG"]).open("a") as log:
    log.write(json.dumps([os.getcwd(), *args]) + "\n")
if args == ["status", "--json"]:
    path = os.environ.get("DIRENV_TEST_PATH", str(Path.cwd() / ".envrc"))
    print(json.dumps({{"state": {{"foundRC": {{"path": path, "allowed": int(os.environ["DIRENV_TEST_STATUS"])}}}}}}))
    raise SystemExit(0)
if len(args) == 2 and args[0] == "allow":
    if os.environ["DIRENV_TEST_CHANGE_ON_ALLOW"] == "1":
        (Path(args[1]) / ".envrc").write_text("export FIXTURE=changed_during_allow\n")
    raise SystemExit(int(os.environ["DIRENV_TEST_ALLOW_EXIT"]))
if len(args) == 2 and args[0] == "deny":
    raise SystemExit(0)
raise SystemExit(2)
""")
        direnv.chmod(0o755)
        original_path = self.environment["PATH"]
        self.environment["DIRENV_TEST_LOG"] = str(log)

        for name, expected_commands, warning in (
            ("equal", ["status", "allow"], False),
            ("relative-path", ["status", "allow"], False),
            ("symlink-path", ["status", "allow"], False),
            ("different", [], True),
            ("unallowed", ["status"], True),
            ("other-file", ["status"], True),
            ("allow-failed", ["status", "allow"], True),
            ("changed-during-allow", ["status", "allow", "deny"], True),
            ("source-symlink", [], True),
            ("checkout-symlink", [], True),
            ("absent", [], False),
        ):
            with self.subTest(name=name):
                match name:
                    case "relative-path":
                        fake_path = os.path.relpath(bin_dir, self.repository)
                    case "symlink-path":
                        fake_path = "bin-link/../bin"
                    case _:
                        fake_path = str(bin_dir)
                self.environment["PATH"] = fake_path + os.pathsep + original_path
                self.environment["DIRENV_TEST_STATUS"] = "1" if name == "unallowed" else "0"
                self.environment["DIRENV_TEST_ALLOW_EXIT"] = "1" if name == "allow-failed" else "0"
                self.environment["DIRENV_TEST_CHANGE_ON_ALLOW"] = "1" if name == "changed-during-allow" else "0"
                found = source.parent / ".envrc" if name == "other-file" else source_rc
                self.environment["DIRENV_TEST_PATH"] = str(found)
                if name == "absent":
                    _ = self.git(source, "checkout", "--detach", self.base)
                elif name in {"source-symlink", "checkout-symlink"}:
                    source_rc.unlink()
                    source_rc.symlink_to(target_rc.name)
                    if name == "checkout-symlink":
                        _ = self.git(source, "commit", "-am", "Link the fixture environment")
                        source_rc.unlink()
                        _ = source_rc.write_bytes(original)
                else:
                    _ = source_rc.write_bytes(b"export FIXTURE=modified\n" if name == "different" else original)
                _ = log.write_text("")
                command = [sys.executable, "-B", str(WORKTREES), "make", "origin", "fixture-unit", name]
                # Check the script start in the equal case. The other cases check the direnv behavior.
                if name == "equal":
                    result = self.command(self.repository, command)
                else:
                    result = forked_worktrees(command[1:], self.repository, self.environment, timeout=20)
                if name in {"source-symlink", "checkout-symlink"}:
                    _ = self.git(source, "restore", source_rc.name)
                tree = self.trees / "origin/fixture-unit" / name
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(tree))
                notice = f"make: .envrc not allowed. Run direnv allow {shlex.quote(str(tree))}"
                notices = [line for line in result.stderr.splitlines() if line.startswith("make: .envrc")]
                self.assertEqual(notices, [notice] if warning else [])
                calls = {"status": [str(source), "status", "--json"],
                         "allow": [str(self.repository), "allow", str(tree)],
                         "deny": [str(self.repository), "deny", str(tree)]}
                self.assertEqual([json.loads(line) for line in log.read_text().splitlines()],
                                 [calls[command] for command in expected_commands])
                if name == "equal":
                    _ = log.write_text("")
                    repeated = self.command(self.repository, command)
                    self.assertEqual(repeated.returncode, 0, repeated.stderr)
                    self.assertEqual(repeated.stdout.strip(), str(tree))
                    self.assertEqual(log.read_text(), "")

    def test_make_assigns_output_to_a_legacy_checkout_on_its_recorded_branch(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        path = self.record_path(tree)
        saved = worktree_records.read_record(path)
        _ = self.git(tree, "branch", "-m", "legacy-branch")
        legacy = replace(saved, branch="legacy-branch", layout=worktree_records.UnassignedOutput())
        (tree / "target").unlink()
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(legacy)

        self.assertEqual(self.make_layout("demo", "probe"), tree)

        self.assertEqual(worktree_records.read_record(path), replace(legacy, layout=saved.layout))
        self.assertEqual(self.git(tree, "branch", "--show-current"), "legacy-branch")
        self.assertEqual((tree / "target").readlink(), self.root / "build/origin/demo/probe")

    def test_make_refreshes_a_migrated_owner_and_empty_merge_branch(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        path = self.record_path(tree)
        current = worktree_records.read_record(path)
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(replace(current, owner=str(uuid4()), merge_branch=""))

        self.assertEqual(self.make_layout("demo", "probe"), tree)

        self.assertEqual(worktree_records.read_record(path), current)

    def test_make_refreshes_caller_fields_and_output_from_another_directory(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("fixture-unit", "probe")
        path = self.record_path(tree)
        original = worktree_records.read_record(path)
        assert isinstance(original.layout, worktree_records.RecordedWorktreeOutput)
        old_output = self.root / "old-output/origin/fixture-unit/probe"
        old_output.mkdir(parents=True)
        _ = (old_output / "artifact").write_text("old output")
        target = tree / "target"
        target.unlink()
        target.symlink_to(old_output, target_is_directory=True)
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(replace(original, owner="", merge_branch="main",
                                           layout=replace(original.layout, output=old_output)))
        _ = self.git(self.home / "rust/origin", "remote", "set-head", "origin", "main")
        snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        self.environment["CODEX_THREAD_ID"] = next(row.current_session for row in snapshot.rows
                                                    if row.name == "fixture-unit")

        result = self.command(self.root, ["bash", str(MAKE_WORKTREE), "origin", "fixture-unit", "probe"])

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()), tree)
        self.assertEqual(worktree_records.read_record(path), original)
        self.assertEqual(target.readlink(), original.layout.output)
        self.assertEqual((old_output / "artifact").read_text(), "old output")

    def test_make_reuses_the_empty_directory_after_git_add_stops(self) -> None:
        self.layout_fixture(source=self.repository)
        tree = self.trees / "origin/demo/probe"
        source = worktrees.FrozenWorktreeSource(self.repository, self.base)
        run_command = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def stop_before_add(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[3:5] == ["worktree", "add"]:
                self.assertTrue(tree.is_dir())
                self.assertEqual(list(tree.iterdir()), [])
                raise OSError("stopped before Git registered the checkout")
            return run_command(command, **options)

        with patch.dict(os.environ, self.environment, clear=True):
            with (patch.object(subprocess, "run", side_effect=stop_before_add),
                  self.assertRaisesRegex(OSError, "stopped before Git registered")):
                _ = worktrees.make("origin", "demo", "probe", source)
            record_path = worktree_records.record_file(tree)
            pending = worktree_records.read_record(record_path)
            self.assertIs(pending.stage, worktree_records.MakeStage.MAKING)
            inode = tree.stat().st_ino
            foreign = tree / ".foreign"
            _ = foreign.write_text("keep this file")
            with self.assertRaisesRegex(FileExistsError, re.escape(str(tree))):
                _ = worktrees.make("origin", "demo", "probe", source)
            self.assertEqual(foreign.read_text(), "keep this file")
            self.assertEqual(worktree_records.read_record(record_path), pending)
            foreign.unlink()
            self.assertEqual(worktrees.make("origin", "demo", "probe", source), tree)
            finished = worktree_records.read_record(record_path)
            self.assertEqual(finished, replace(pending, stage=worktree_records.MakeStage.DONE))
            self.assertEqual(worktrees.make("origin", "demo", "probe", source), tree)
            self.assertEqual(worktree_records.read_record(record_path), finished)
            self.assertEqual(tree.stat().st_ino, inode)
        self.assertEqual(self.git(tree, "branch", "--show-current"), "demo-probe")
        self.assertEqual((tree / "target").readlink(), self.root / "build/origin/demo/probe")

    def test_make_refuses_a_branch_name_that_origin_holds_at_another_commit(self) -> None:
        self.layout_fixture(source=self.repository)
        source = worktrees.FrozenWorktreeSource(self.repository, self.base)
        # rca 261129-3: an old branch with the same name, which the new base does not contain.
        other = self.git(self.repository, "commit-tree", f"{self.base}^{{tree}}", "-m", "Old branch work")
        _ = self.git(self.repository, "push", "-q", "origin",
                     f"{other}:refs/heads/demo-taken", f"{self.base}:refs/heads/demo-kept")
        with patch.dict(os.environ, self.environment, clear=True):
            with self.assertRaisesRegex(worktrees.Refused,
                                        f"make_worktree: branch demo-taken already exists on origin at {other[:10]}"):
                _ = worktrees.make("origin", "demo", "taken", source)
            self.assertFalse(os.path.lexists(self.trees / "origin/demo/taken"))
            kept = worktrees.make("origin", "demo", "kept", source)
        self.assertEqual(self.git(kept, "branch", "--show-current"), "demo-kept")

    def test_make_again_after_removal_keeps_the_moved_branch(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        moved = self.commit_and_remove(tree, self.home / "rust/origin")

        self.assertEqual(self.make_layout("demo", "probe"), tree)

        self.assertEqual(self.git(tree, "branch", "--show-current"), "demo-probe")
        self.assertEqual(self.git(tree, "rev-parse", "HEAD"), moved)
        self.assertEqual((tree / "work.txt").read_text(), "branch work")
        self.assertEqual(worktree_records.read_record(self.record_path(tree)).base, moved)

    def test_frozen_make_again_refuses_a_moved_branch(self) -> None:
        self.layout_fixture(source=self.repository)
        source = worktrees.FrozenWorktreeSource(self.repository, self.base)
        with patch.dict(os.environ, self.environment, clear=True):
            tree = worktrees.make("origin", "demo", "frozen", source)
            _ = self.commit_and_remove(tree, self.repository)
            with self.assertRaisesRegex(ValueError, "the saved worktree branch changed"):
                _ = worktrees.make("origin", "demo", "frozen", source)

    def test_remove_keeps_the_checkout_and_output_when_mounts_cannot_be_verified(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        output = (tree / "target").readlink()
        artifact = output / "artifact"
        _ = artifact.write_text("keep")
        with patch.dict(os.environ, self.environment, clear=True):
            with patch.object(build_folders, "may_remove_folder_tree", return_value=False) as check:
                worktrees.remove_git_checkout(tree, self.home / "rust/origin")
                check.assert_not_called()
        self.assertTrue(tree.is_dir())
        self.assertTrue(artifact.is_file())

    def test_remove_lists_a_missing_checkout_before_reporting_output(self) -> None:
        self.layout_fixture()
        tree = self.make_layout("demo", "probe")
        output = (tree / "target").readlink()
        _ = tree.rename(tree.with_name("unavailable"))
        notices = StringIO()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "linked_trees", side_effect=worktree_records.Refused(1, "Git listing failed")),
              redirect_stderr(notices),
              self.assertRaisesRegex(worktree_records.Refused, "Git listing failed")):
            worktrees.remove_git_checkout(tree, self.home / "rust/origin")
        self.assertEqual(notices.getvalue(), "")
        self.assertTrue(output.is_dir())

    def test_retire_lists_the_unit_folders_from_each_repo(self) -> None:
        self.layout_fixture()
        root = self.root / "build"
        output = root / "origin/demo/probe"
        retained = [root / "origin/other/probe", root / "origin/ci/1", root / "origin/main"]
        for path in (output, *retained):
            path.mkdir(parents=True)
        _ = self.git(self.repository, "remote", "set-url", "origin", str(self.root / "other.git"))
        with patch.dict(os.environ, self.environment, clear=True):
            with build_copies.take_copy(self.repository, self.base, showrunner="fixture", unit="demo",
                                       work="retire", purpose="fixture") as copy:
                self.assertEqual(copy.path, root / "other/demo/1")
                git_directory = git_files.at(copy.path).git_dir
        result = self.command(self.repository, [sys.executable, str(WORKTREES), "retire", "demo"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(output.is_dir())
        self.assertIn(f"kept for a manual removal list: {output.parent}", result.stderr)
        self.assertTrue(copy.path.is_dir())
        self.assertTrue(git_directory.is_dir())
        self.assertTrue((self.repository / ".git").is_dir())
        self.assertTrue(all(path.is_dir() for path in retained))

    def test_legacy_cargo_cleanup_keeps_a_mount_under_the_output_lock(self) -> None:
        self.layout_fixture()
        cache = self.root / "legacy" / "cache"
        cache.mkdir(parents=True)
        roots = cargo_output.CargoOutputRoots(self.repository, self.repository / "target", cache)
        saved = scratch.SavedCargoOutput(roots, ())
        index = sweep.CargoOutputIndex((roots,))
        lock_path = cache.with_name(cache.name + ".lock")
        lock_path.touch()

        def has_no_mount(path: Path) -> bool:
            self.assertEqual(path, cache)
            with lock_path.open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(scratch, "save_cargo_outputs", return_value=(saved,)),
              patch.object(sweep, "saved_cargo_output_roots", return_value=index),
              patch.object(folder_audit, "process_uses", return_value=tmp_sweep.ProcessUsesKnown([])),
              patch.object(build_folders, "may_remove_folder_tree", side_effect=has_no_mount)):
            with self.assertRaisesRegex(OSError, "mounted or could not be verified"):
                folder_audit.clean_checkout_cargo_output(self.repository)
        self.assertTrue(cache.is_dir())

    def test_rename_lock_refuses_copy_allocation_before_the_scan(self) -> None:
        self.layout_fixture()
        request = [sys.executable, "-B", "-c", REQUEST_COPY_WITH_UNIT_LOCK, str(self.repository)]
        result = subprocess.run([*request, "--same-process"],
                                cwd=CHECKOUT, env=self.environment, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Rerun when idle", result.stdout)
        self.assertFalse((self.root / "build/origin/demo").exists())

    def test_rename_lock_refuses_a_copy_request_from_another_process(self) -> None:
        self.layout_fixture()
        source = self.trees / "origin/demo"
        move = worktrees.UnitFolderRename("origin", "demo", "renamed", source, source.with_name("renamed"))
        with patch.dict(os.environ, self.environment, clear=True), move.hold_copy_allocations():
            result = subprocess.run([sys.executable, "-B", "-c", REQUEST_COPY_WITH_UNIT_LOCK, str(self.repository)],
                                    cwd=CHECKOUT, env=self.environment, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Rerun when idle", result.stdout)
        self.assertFalse((self.root / "build/origin/demo").exists())

    def test_output_creation_retries_when_the_parent_moves_during_mkdir(self) -> None:
        self.layout_fixture()
        parent = self.root / "build/origin/demo"
        parent.mkdir(parents=True)
        output, former = parent / "probe", parent.with_name("former")
        mkdir = os.mkdir

        def move_parent(path: str | os.PathLike[str], mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            mkdir(path, mode, dir_fd=dir_fd)
            if path == output.name and dir_fd is not None and not former.exists():
                _ = parent.rename(former)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(os, "mkdir", side_effect=move_parent)):
            worktrees.ensure_output_folder(output)
        self.assertTrue(former.is_dir())
        self.assertTrue(output.is_dir())

    def test_rename_keeps_a_nonempty_old_output_parent(self) -> None:
        self.layout_fixture()
        source = self.trees / "origin/demo"
        move = worktrees.UnitFolderRename("origin", "demo", "renamed", source, source.with_name("renamed"))
        with patch.dict(os.environ, self.environment, clear=True), move.hold_copy_allocations():
            move.old_build.mkdir(parents=True)
            leftover = move.old_build / "unexpected"
            with move.hold_outputs():
                leftover.touch()
            self.assertTrue(leftover.is_file())

    @contextmanager
    def rename_environment(self) -> Generator[None]:
        with patch.dict(os.environ, self.environment, clear=True):
            yield

    def rename_fixture(self) -> worktrees.UnitFolderRename:
        self.layout_fixture()
        _ = self.make_layout("demo", "probe")
        # The build paths of the rename read the build root from the environment at each use.
        self.enterContext(self.rename_environment())
        source = self.trees / "origin/demo"
        return worktrees.UnitFolderRename("origin", "demo", "renamed", source, source.with_name("renamed"))

    def run_rename(self, move: worktrees.UnitFolderRename, *, journal: Path | None = None,
                   before_end: Callable[[], None] = lambda: None) -> str:
        printed = StringIO()
        with (redirect_stderr(printed), move.hold_copy_allocations(),
              move.hold_outputs(journal=journal)):
            move.finish()
            before_end()
        return printed.getvalue()

    def rename_journal(self, move: worktrees.UnitFolderRename) -> Path:
        journal = self.root / "rename.json"
        _ = journal.write_text(json.dumps({
            "kind": "rename", "source": str(move.source / "probe"), "destination": str(move.destination / "probe")}))
        return journal

    def test_rename_removes_both_empty_old_folders(self) -> None:
        move = self.rename_fixture()
        self.assertTrue(move.old_build.is_dir())
        self.assertNotIn("kept for a manual removal list", self.run_rename(move))
        self.assertFalse(os.path.lexists(move.source))
        self.assertFalse(os.path.lexists(move.old_build))
        self.assertTrue((move.destination / "probe/.git").is_file())
        self.assertTrue((move.new_build / "probe").is_dir())

    def test_rename_leaves_a_task_clone_at_its_recorded_path(self) -> None:
        move = self.rename_fixture()
        clone = move.old_build / "camera-abc123"
        clone.mkdir()
        _ = (clone / copy_record.RECORD).write_text(json.dumps(
            {"task": "gate:camera", "test_hana_clone": True, "clone_path": str(clone)}))
        side_files = [clone.with_name(clone.name + suffix) for suffix in (".lock", ".lease.json")]
        for file in side_files:
            file.touch()
        # The record of this clone is gone. Its name is also a part of the output name "probe".
        unrecorded = move.old_build / "prob"
        (unrecorded / ".git").mkdir(parents=True)
        printed = self.run_rename(move)
        self.assertTrue(copy_record.is_build_clone(clone))
        self.assertTrue((unrecorded / ".git").is_dir())
        self.assertIn(f"kept for a manual removal list: {unrecorded} (worktrees, the unit name changed)", printed)
        self.assertTrue(all(file.is_file() for file in side_files))
        self.assertIn(f"kept for a manual removal list: {clone} (worktrees, the unit name changed)", printed)
        self.assertEqual([entry.name for entry in move.new_build.iterdir() if entry.is_dir()], ["probe"])

    def test_rename_keeps_old_folders_with_one_file(self) -> None:
        move = self.rename_fixture()
        leftovers = [folder / "leftover" for folder in (move.source, move.old_build)]

        def add_files() -> None:
            for leftover in leftovers:
                leftover.touch()

        printed = self.run_rename(move, before_end=add_files)
        for leftover in leftovers:
            self.assertTrue(leftover.is_file())
            self.assertIn(f"kept for a manual removal list: {leftover.parent} (worktrees, the unit name changed)", printed)

    def test_rename_keeps_empty_folders_that_it_did_not_move(self) -> None:
        move = self.rename_fixture()

        remove = worktrees.UnitFolderRename._remove_former_folder  # pyright: ignore[reportPrivateUsage]

        def replace_first(folder: Path, moved: worktree_records.FolderIdentity | None) -> None:
            _ = folder.rename(folder.with_name(folder.name + "-former"))
            folder.mkdir()
            remove(folder, moved)

        with patch.object(worktrees.UnitFolderRename, "_remove_former_folder", side_effect=replace_first):
            printed = self.run_rename(move)
        for folder in (move.source, move.old_build):
            self.assertTrue(folder.is_dir())
            self.assertTrue(folder.with_name(folder.name + "-former").is_dir())
            self.assertIn(f"kept for a manual removal list: {folder} (worktrees, the unit name changed)", printed)

    def test_rename_retry_removes_the_folders_of_the_first_try(self) -> None:
        move = self.rename_fixture()
        journal = self.rename_journal(move)

        def stop() -> None:
            raise InterruptedError("stop after the move")

        with self.assertRaisesRegex(InterruptedError, "stop after the move"):
            _ = self.run_rename(move, journal=journal, before_end=stop)
        self.assertTrue(move.source.is_dir())
        self.assertTrue(move.old_build.is_dir())
        self.assertNotIn("kept for a manual removal list", self.run_rename(move, journal=journal))
        self.assertFalse(os.path.lexists(move.source))
        self.assertFalse(os.path.lexists(move.old_build))
        self.assertNotIn("kept for a manual removal list", self.run_rename(move, journal=journal))

    def test_rename_retry_keeps_a_folder_made_after_the_first_try(self) -> None:
        move = self.rename_fixture()
        journal = self.rename_journal(move)
        _ = self.run_rename(move, journal=journal)
        for folder in (move.source, move.old_build):
            folder.mkdir()
            # A new folder can get the inode of the removed folder, so record another one.
            fields = cast(dict[str, dict[str, list[int]]], json.loads(journal.read_text()))
            fields["folders"][str(folder)][1] = folder.stat().st_ino + 1
            _ = journal.write_text(json.dumps(fields))
        printed = self.run_rename(move, journal=journal)
        for folder in (move.source, move.old_build):
            self.assertTrue(folder.is_dir())
            self.assertIn(f"kept for a manual removal list: {folder} (worktrees, the unit name changed)", printed)

    def test_row_124_unit_rename_refuses_a_former_fixed_folder(self) -> None:
        self.layout_fixture()
        source = self.trees / "origin/demo"
        move = worktrees.UnitFolderRename("origin", "demo", "renamed", source, source.with_name("renamed"))
        with patch.dict(os.environ, self.environment, clear=True):
            former = self.root / "former-build"
            with patch.object(build_folders, "build_root", return_value=former):
                with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="verify") as fixed:
                    _ = (fixed / "artifact").write_text("fixed output")
            output = move.old_build / "probe"
            output.mkdir(parents=True)
            move.new_build.mkdir(parents=True)
            nested = output / "former-build"
            _ = former.rename(nested)
            with move.hold_outputs(), self.assertRaisesRegex(OSError, "fixed build folder"):
                move.finish()
            self.assertEqual((nested / fixed.relative_to(former) / "artifact").read_text(), "fixed output")
            self.assertFalse((move.new_build / output.name).exists())

    def test_retire_reports_and_keeps_an_unverified_copy(self) -> None:
        self.layout_fixture()
        path = self.root / "build/origin/demo/1"
        path.mkdir(parents=True)
        result = self.command(self.repository, [sys.executable, str(WORKTREES), "retire", "demo"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"kept for a manual removal list: {path.parent}", result.stderr)
        self.assertTrue(path.is_dir())

    def test_cargo_repairs_the_target_and_refuses_an_unassigned_checkout(self) -> None:
        self.layout_fixture()
        _ = self.commit(self.repository, "Cargo.toml", '[workspace]\nmembers = []\n')
        tree = self.make_layout("demo", "probe")
        target = tree / "target"
        output = target.readlink()
        for mode, expected in (("report", 0), ("enforce", 1)):
            with self.subTest(mode=mode):
                self.layout_fixture(mode=mode)
                target.unlink()
                repaired = self.command(tree, [sys.executable, str(CARGO_FOLDER), "check"])
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
                self.assertEqual(target.readlink(), output)
                self.assertEqual((output / build_folders.COPY_USE_STAMP).read_text(), f"{tree}\n")
                target.unlink()
                target.mkdir()
                saved = target / "saved"
                _ = saved.write_text("keep this file")
                kept = self.command(tree, [sys.executable, str(CARGO_FOLDER), "check"])
                self.assertEqual(kept.returncode, expected, kept.stderr)
                self.assertIn("retain the existing path", kept.stderr)
                self.assertEqual(saved.read_text(), "keep this file")
                saved.unlink()
                target.rmdir()
                target.symlink_to(output)
        escaped = self.started(tree, [sys.executable, str(CARGO_FOLDER), "check", "--target-dir", str(self.root)])
        self.assertEqual(escaped.returncode, 1, escaped.stderr)
        refused = self.command(self.repository, [sys.executable, str(CARGO_FOLDER), "check"])
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("worktrees.py make", refused.stderr)
        self.layout_fixture(mode="report")
        reported = self.command(self.repository, [sys.executable, str(CARGO_FOLDER), "check"])
        self.assertEqual(reported.returncode, 0, reported.stderr)
        self.assertIn("worktrees.py make", reported.stderr)

    def test_cargo_accepts_main_output_and_copy_output(self) -> None:
        self.layout_fixture()
        manifest = '[workspace]\nmembers = []\n'
        output = self.root / "build/origin/main"
        main = self.migration_main()
        _ = self.commit(main, "Cargo.toml", manifest)
        for mode in ("report", "enforce"):
            with self.subTest(mode=mode):
                self.layout_fixture(mode=mode)
                (main / "target").unlink(missing_ok=True)
                result = self.command(main, [sys.executable, str(CARGO_FOLDER), "check"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((main / "target").readlink(), output)
                self.assertEqual((output / build_folders.COPY_USE_STAMP).read_text(), f"{main}\n")
        copy = self.root / "build/origin/demo/1"
        copy.mkdir(parents=True)
        _ = self.git(copy, "init")
        _ = (copy / "Cargo.toml").write_text(manifest)
        copied = self.command(copy, [sys.executable, str(CARGO_FOLDER), "check"])
        self.assertEqual(copied.returncode, 0, copied.stderr)
        (copy / "target").symlink_to(output, target_is_directory=True)
        escaped = self.command(copy, [sys.executable, str(CARGO_FOLDER), "check"])
        self.assertEqual(escaped.returncode, 1, escaped.stderr)

    def test_full_cargo_clean_lists_linked_outputs_and_keeps_the_links(self) -> None:
        self.layout_fixture(mode="report")
        _ = self.commit(self.repository, "Cargo.toml", '[workspace]\nmembers = []\n')
        tree = self.make_layout("demo", "probe")
        main = self.home / "rust/origin"
        main_output = self.root / "build/origin/main"
        main_output.mkdir()
        (main / "target").symlink_to(main_output)
        for checkout in (tree, main):
            target = checkout / "target"
            output = target.readlink()
            artifact = output / "artifact"
            _ = artifact.write_text("output")
            outside = self.root / "outside"
            _ = outside.write_text("retain")
            (output / "link").symlink_to(outside)
            args = [sys.executable, str(CARGO_FOLDER), "--clean-output", "clean"]
            with output.with_name(output.name + ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                busy = self.command(checkout, args)
                self.assertEqual(busy.returncode, 0, busy.stderr)
                self.assertEqual(artifact.read_text(), "output")
            clean = self.command(checkout, args)
            self.assertEqual(clean.returncode, 0, clean.stderr)
            self.assertEqual(target.readlink(), output)
            self.assertEqual(artifact.read_text(), "output")
            self.assertTrue((output / "link").is_symlink())
            self.assertIn(f"kept for a manual removal list: {output}", clean.stderr)
            self.assertEqual(outside.read_text(), "retain")
        copy = self.root / "build/origin/demo/1"
        copy.mkdir()
        _ = self.git(copy, "init")
        _ = (copy / "Cargo.toml").write_text('[workspace]\nmembers = []\n')
        delegated = self.command(copy, [sys.executable, str(CARGO_FOLDER), "--clean-output", "clean"])
        self.assertEqual(delegated.returncode, 3, delegated.stderr)

    def test_make_records_the_staff_owner_and_merge_branch(self) -> None:
        for branch in ("recorded", "record-unwritable"):
            with self.subTest(branch=branch):
                tree = self.trees / branch
                if branch == "record-unwritable":
                    blocked_state = self.root / "blocked-state"
                    _ = blocked_state.write_text("retain this file\n")
                    self.environment["WORKTREES_STATE_DIR"] = str(blocked_state)
                    retained = self.repository_state()

                    result = self.legacy_fixture(tree, branch)

                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self.repository_state(), retained)
                    self.assertEqual(blocked_state.read_text(), "retain this file\n")
                else:
                    before = datetime.now(UTC)
                    self.make(tree, branch)
                    after = datetime.now(UTC)
                    record = self.record(tree)
                    self.assertEqual({key: value for key, value in record.items() if key != "made_at"}, {
                        "version": 1, "path": str(tree), "branch": branch, "repo": str(self.repository),
                        "base": self.base, "merge_branch": "integration", "owner": "fixture-unit",
                        "stage": "done",
                    })
                    made_at = datetime.fromisoformat(record["made_at"])
                    self.assertGreaterEqual(made_at, before.replace(microsecond=0))
                    self.assertLessEqual(made_at, after)
                    self.assertEqual((tree / "code.txt").read_text(), "base\n")
                    self.assertEqual(self.git(tree, "branch", "--show-current"), branch)
                    self.assertEqual(build_folders.build_folder_state(tree), "free")
                    lease = cast(dict[str, object], json.loads(tree.with_name(tree.name + ".lease.json").read_text()))
                    self.assertEqual(lease["purpose"], tree.name)


if __name__ == "__main__":
    _ = unittest.main()
