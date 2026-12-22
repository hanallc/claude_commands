"""Test removal checks with private folders and a private mount table."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from typing import cast, override
from unittest import mock

from scripts.build_targets.target_config import SshTarget
from scripts.disks import cleanup_old_folders
from scripts.lib import build_folders, build_folders_test_support, cargo_output, conf, finished_output, removal_guard, scratch, session_move
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import eligibility, offload
from scripts.production import staff


class RemovalGuardTests(unittest.TestCase):
    fixture: Path = Path()
    home: Path = Path()
    root: Path = Path()
    config: Path = Path()
    target: Path = Path()
    names: removal_guard.KnownNames = removal_guard.KnownNames(
        frozenset(("sample", "empty", "session", "claude")), frozenset(("Unit", "scratch", "CI", "Main", "spare")))

    @override
    def setUp(self) -> None:
        self.fixture = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.fixture / "home"
        self.root = self.fixture / "build"
        self.target = self.root / "sample" / "unit" / "short"
        self.config = self.fixture / "build_folders.conf"
        self.home.mkdir()
        self.target.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home), "CONF_DIR": str(self.fixture),
                                                     "XDG_CONFIG_HOME": str(self.home / ".config")}))
        _ = self.config.write_text(build_folders_test_support.worktree_build_root_settings(self.root)
                                   + f"roots.workspace={self.home / 'worktrees'}\n"
                                   + "# range: 0.001..60\nlocks.probe_wait_seconds=0.25\n"
                                   + "# range: 0.001..1\nlocks.probe_retry_seconds=0.005\n")

    def guard(self, *mounts: Path) -> removal_guard.RemovalGuard:
        return removal_guard.read(mount_reader=lambda: (Path("/"), self.root, *mounts),
                                  build_top=self.root, names=self.names)

    def assert_refused(self, path: Path, reason: removal_guard.RefusalReason,
                       *, mounts: tuple[Path, ...] = ()) -> None:
        with self.assertRaises(removal_guard.Refused) as result:
            with self.guard(*mounts).check(path):
                self.fail("the guard approved the folder")
        self.assertEqual(result.exception.reason, reason)

    def git(self, checkout: Path, *arguments: str) -> None:
        _ = subprocess.run(["git", "-C", str(checkout), *arguments], check=True, capture_output=True, timeout=5,
                           env=fixture_git_environment(self.fixture))

    def checkout_with_origin(self, path: Path, origin: str) -> Path:
        path.mkdir(parents=True)
        self.git(path, "init", "-q")
        self.git(path, "remote", "add", "origin", f"https://example.invalid/tools/{origin}.git")
        return path

    def staff_unit(self, unit: str, checkout: Path, *, former_names: tuple[str, ...] = ()) -> None:
        staff_file = self.fixture / "staff.json"
        self.enterContext(mock.patch.dict(os.environ, {"STAFF_FILE": str(staff_file)}))
        runner = "33333333-3333-4333-8333-333333333333"
        rows = [
            {"id": runner, "parent": None, "kind": "showrunner", "name": "tools"},
            {"id": "22222222-2222-4222-8222-222222222222", "parent": runner, "kind": "unit", "name": unit,
             "unit_type": "direct", "former_names": list(former_names),
             "worktree": {"machine": conf.local_host_key_name(), "path": str(checkout), "state": "present"}},
        ]
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": rows}), encoding="utf-8")

    def test_guard_checks_build_forms_for_the_repository_alias(self) -> None:
        _ = write_config_fixture(self.config, "repo_word.claude_commands=claude\n")
        source = self.checkout_with_origin(self.home / ".claude", "claude_commands")
        self.git(source, "config", "extensions.worktreeConfig", "true")
        self.git(source, "commit", "-q", "--allow-empty", "-m", "Create the fixture")
        worktree = self.home / "worktrees/claude/resources/home"
        self.git(source, "worktree", "add", "-q", "--detach", str(worktree))
        self.git(worktree, "config", "--worktree", "url.https://example.invalid/tools/rewritten.git.insteadOf",
                 "https://example.invalid/tools/claude_commands.git")
        self.assertEqual(build_folders.repo_word(worktree), "rewritten")
        other = self.checkout_with_origin(self.home / "other", "other")
        self.staff_unit("resources", worktree)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            self.assertEqual(build_folders.verified_main_checkouts(), {"claude": source})
            guard = removal_guard.read(mount_reader=lambda: (Path("/"), self.root), build_top=self.root)
        self.assertEqual(guard.names.repositories, frozenset({"claude"}))
        for name, form in (("goneunit", removal_guard.Form.SHORT), ("1", removal_guard.Form.NUMBER)):
            output = self.root / "claude/resources" / name
            output.mkdir(parents=True)
            with self.subTest(path=output), guard.check(output) as checked:
                self.assertIs(checked.form, form)

        _ = (self.fixture / "mac_test.conf").write_text("mirror_root=~/.local/state/mac-test/mirror\n")
        mirror = self.home / ".local/state/mac-test/mirror/.claude"
        mirror.parent.mkdir(parents=True)
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(removal_guard, "mount_id", return_value="fixture")):
            self.assertIs(guard.match_planned_path(mirror), removal_guard.MirrorForm.MAC)
            self.assertFalse(mirror.exists())

    def test_guard_matches_a_former_unit_name(self) -> None:
        source = self.checkout_with_origin(self.home / "sample", "sample")
        _ = write_config_fixture(self.config, f"main_checkout.sample={source}\n")
        self.staff_unit("aws", source, former_names=("aws-unit",))
        guard = removal_guard.read(mount_reader=lambda: (Path("/"), self.root), build_top=self.root)
        self.assertIn("aws-unit", guard.names.units)
        output = self.root / "sample/aws-unit/l1192abd"
        output.mkdir(parents=True)
        with guard.check(output) as checked:
            self.assertIs(checked.form, removal_guard.Form.SHORT)

    def test_repository_names_require_configured_registered_main_checkouts(self) -> None:
        configured = self.checkout_with_origin(self.home / "configured", "nixos")
        wrong = self.checkout_with_origin(self.home / "wrong", "another")
        staff_only = self.checkout_with_origin(self.home / "staff-only", "staff-only")
        self.staff_unit("unit", staff_only)
        unregistered = self.checkout_with_origin(self.home / "unregistered", "unregistered")
        self.git(unregistered, "config", "core.bare", "true")
        host = conf.local_host_key_name()
        _ = write_config_fixture(self.config,
                                 f"main_checkout.nixos.{host}={configured}\n"
                                 + f"main_checkout.wrong={wrong}\n"
                                 + f"main_checkout.unregistered={unregistered}\n"
                                 + f"main_checkout.staff-only.foreign-host={staff_only}\n")
        self.assertEqual(build_folders.verified_main_checkouts(), {"nixos": configured})
        guard = removal_guard.read(mount_reader=lambda: (Path("/"), self.root), build_top=self.root)
        self.assertEqual(guard.names.repositories, frozenset({"nixos"}))
        for word in ("nixos", "wrong", "unregistered", "staff-only"):
            output = self.root / word / "unit/short"
            output.mkdir(parents=True)
            with self.subTest(word=word):
                if word == "nixos":
                    with guard.check(output) as checked:
                        self.assertIs(checked.form, removal_guard.Form.SHORT)
                else:
                    with self.assertRaises(removal_guard.Refused) as refusal, guard.check(output):
                        self.fail("the guard approved the folder")
                    self.assertIs(refusal.exception.reason, removal_guard.RefusalReason.UNAPPROVED_REPO)

    def test_a_repo_under_rust_is_approved_with_no_key(self) -> None:
        rust = self.checkout_with_origin(self.home / "rust/cargo-liner", "cargo-liner")
        _ = self.checkout_with_origin(self.home / "rust/renamed", "another")
        keyed = self.checkout_with_origin(self.home / "elsewhere/nixos", "nixos")
        _ = self.checkout_with_origin(self.home / "rust/nixos", "nixos")
        _ = write_config_fixture(self.config, f"main_checkout.nixos={keyed}\n")
        self.assertEqual(build_folders.verified_main_checkouts(), {"cargo-liner": rust, "nixos": keyed})
        self.staff_unit("unit", rust)
        guard = removal_guard.read(mount_reader=lambda: (Path("/"), self.root), build_top=self.root)
        output = self.root / "cargo-liner/unit/short"
        output.mkdir(parents=True)
        with guard.check(output) as checked:
            self.assertIs(checked.form, removal_guard.Form.SHORT)

    def test_malformed_main_checkout_key_does_not_hide_valid_names(self) -> None:
        valid = self.checkout_with_origin(self.home / "sample", "sample")
        invalid = self.checkout_with_origin(self.home / "invalid", "invalid")
        self.staff_unit("unit", valid)
        _ = write_config_fixture(self.config, f"main_checkout.sample={valid}\n")
        key = "main_checkout.Invalid"
        with self.config.open("a", encoding="utf-8") as config:
            _ = config.write(f"\n{key}={invalid}\n")
        errors = io.StringIO()
        with redirect_stderr(errors):
            guard = removal_guard.read(mount_reader=lambda: (Path("/"), self.root), build_top=self.root)
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"warning: {self.config}: invalid main checkout key {key!r}"])
        self.assertEqual(guard.names.repositories, frozenset({"sample"}))
        with guard.check(self.target) as checked:
            self.assertIs(checked.form, removal_guard.Form.SHORT)
        blocked = self.root / "invalid/unit/short"
        blocked.mkdir(parents=True)
        with self.assertRaises(removal_guard.Refused) as refusal, guard.check(blocked):
            self.fail("the guard approved the folder")
        self.assertIs(refusal.exception.reason, removal_guard.RefusalReason.UNAPPROVED_REPO)

    def test_whole_folder_removal_keeps_symlink_targets(self) -> None:
        keep = self.home / "keep"
        _ = keep.write_text("outside")
        (self.target / "link").symlink_to(keep)
        with self.guard().check(self.target) as checked:
            removal_guard.remove(checked)
        self.assertFalse(self.target.exists())
        self.assertEqual(keep.read_text(), "outside")

    def test_part_check_removes_only_a_part_inside_a_form(self) -> None:
        part = self.target / "debug" / ".fingerprint"
        (part / "unit").mkdir(parents=True)
        keep = self.target / "debug" / "deps"
        keep.mkdir()
        with self.guard().check_part(self.target, part) as checked:
            removal_guard.remove(checked)
        self.assertFalse(part.exists())
        self.assertTrue(keep.is_dir())

    def test_part_check_refuses_a_link_an_outside_path_and_an_empty_form(self) -> None:
        outside = self.home / "outside"
        (outside / "deps").mkdir(parents=True)
        (self.target / "debug").symlink_to(outside)
        parent = self.root / "sample" / "unit"
        cases = (
            (self.target, self.target / "debug" / "deps"),
            (self.target, self.root / "sample" / "other" / "deps"),
            (self.target, self.target),
            (self.target, self.target / ".." / "short"),
            (parent, self.target / "deps"),
        )
        for anchor, path in cases:
            with self.subTest(path=path), self.assertRaises((removal_guard.Refused, OSError)):
                with self.guard().check_part(anchor, path):
                    self.fail("the guard approved the part")
        self.assertTrue((outside / "deps").is_dir())

    def test_mount_at_between_or_below_candidate_refuses(self) -> None:
        inner = self.target / "mounted"
        inner.mkdir()
        for mount in (self.target.parent, self.target, inner):
            with self.subTest(mount=mount):
                self.assert_refused(self.target, removal_guard.RefusalReason.MOUNT, mounts=(mount,))

    def test_case_alias_of_home_refuses_by_identity(self) -> None:
        alternate = self.fixture / "Home"
        try:
            if not alternate.exists():
                alternate.symlink_to(self.home, target_is_directory=True)
        except OSError as error:
            self.fail(str(error))
        guard = self.guard()
        with (mock.patch.object(Path, "resolve", return_value=alternate),
              self.assertRaises(removal_guard.Refused) as result):
            with guard.check(alternate):
                self.fail("the guard approved home")
        self.assertEqual(result.exception.reason, removal_guard.RefusalReason.PROTECTED_PATH)

    def test_parent_must_be_empty(self) -> None:
        parent = self.root / "sample" / "unit"
        self.assertIs(self.guard().match_planned_path(parent), removal_guard.Form.EMPTY_UNIT)
        self.assert_refused(parent, removal_guard.RefusalReason.PARENT_NOT_EMPTY)
        self.target.rmdir()
        with self.guard().check(parent) as checked:
            removal_guard.remove(checked)
        self.assertFalse(parent.exists())

    def test_form_rows_omit_maker_evidence_and_manual_rows_keep_it(self) -> None:
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with self.guard().check(self.target) as checked:
            _ = plan.add_checked(checked, 0, "idle build folder", removal_guard.fingerprint(self.target, checked))
        form = plan.rows[self.target]
        self.assertNotIn('"maker"', form.line())
        self.assertEqual(removal_guard.ListedEntry.parse(form.line()), form)
        self.assertEqual(removal_guard.ListedEntry.parse(form.line().replace(
            "{", f'{{"maker": {json.dumps(str(self.target))}, ', 1)), form)

        outside = self.fixture / "outside"
        outside.mkdir()
        marker = outside / removal_guard.CARGO_TAG
        marker.touch()
        _ = plan.add_manual(removal_guard.Tool.BUILD, outside, outside, 0,
                            "manual review", removal_guard.review_evidence(outside))
        row = removal_guard.ListedEntry.parse(plan.rows[outside].line())
        self.assertEqual(row.evidence, marker)
        self.assertFalse(row.fingerprint)
        self.assert_refused(outside, removal_guard.RefusalReason.OUTSIDE_ROOT)

    def test_git_metadata_check_is_case_folded(self) -> None:
        git = self.target / ".GIT"
        _ = git.write_text("keep Git metadata")
        with self.guard().check(self.target) as checked:
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "Git metadata"):
                _ = removal_guard.fingerprint(self.target, checked)
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "Git metadata"):
                removal_guard.remove(checked)
        self.assertEqual(git.read_text(), "keep Git metadata")

    def configure_archive(self, name: str) -> Path:
        archive = self.root / name
        with self.config.open("a") as settings:
            _ = settings.write(f"{build_folders.ARCHIVE_ROOT_KEY}={archive}\n")
        (archive / "x/1").mkdir(parents=True)
        return archive

    def test_archive_refuses_even_an_approved_repository_and_unit(self) -> None:
        archive = self.configure_archive("archive")
        self.names = removal_guard.KnownNames(frozenset({"archive"}), frozenset({"x"}))
        for path in (archive, archive / "x", archive / "x/1", self.root / "Archive/x/1"):
            self.assert_refused(path, removal_guard.RefusalReason.OUTSIDE_ROOT)
        self.assertFalse(build_folders.may_remove_build_path(archive / "x"))
        with self.assertRaises(build_folders.RemovalTreeChanged):
            with build_folders.authorized_removal_parent(archive / "x"):
                self.fail("the archive has a removal parent")

    def test_copy_inventories_skip_the_configured_archive(self) -> None:
        archive = self.configure_archive("saved")
        self.assertTrue(build_folders.excluded_build_root_child(archive.name))
        self.assertFalse(build_folders.excluded_build_root_child("sample"))
        self.assertEqual(list(build_folders.copy_unit_folders(self.root)), [self.target.parent])
        self.assertEqual({path for path, _ in build_folders.form_folders(self.root, removal_guard.PROTECTED_TOP)},
                         {self.target})
        names = frozenset({"sample", "saved"})
        self.assertEqual(names - build_folders.BUILD_ROOT_EXCEPTIONS, {"sample"})
        self.assertEqual(names - removal_guard.PROTECTED_TOP, {"sample"})

    def test_a_folder_that_goes_away_during_the_scan_counts_as_absent(self) -> None:
        """List 2901: a test run removed its folder after the root was listed, and the error ended the sweep."""
        gone = self.root / "test-run"
        gone.mkdir()
        found: set[Path] = set()
        for path, _ in build_folders.form_folders(self.root, removal_guard.PROTECTED_TOP):
            found.add(path)
            gone.rmdir()
        self.assertEqual(found, {self.target})

    def test_named_copy_release_skips_the_archive(self) -> None:
        from scripts.copies import copies

        archive = self.configure_archive("saved")
        source = self.checkout_with_origin(self.home / archive.name, archive.name)
        self.assertEqual(build_folders.repo_word(source), archive.name)
        with mock.patch.object(build_folders, "unit_folder", side_effect=AssertionError("entered the archive")):
            self.assertEqual(copies.unit_copy_folders("x", source), [])

    def test_copy_release_skips_links_to_the_archive(self) -> None:
        from scripts.copies import copies

        archive = self.configure_archive("saved")
        source = self.checkout_with_origin(self.home / "alias", "alias")
        (self.root / "alias").symlink_to(archive, target_is_directory=True)
        (self.root / "sample/x").symlink_to(archive / "x", target_is_directory=True)
        self.assertEqual(copies.unit_copy_folders("x", source), [])
        self.assertEqual(copies.unit_copy_folders("x", None), [])
        self.assertEqual(copies.unit_copy_folders("unit", None), [self.target.parent])

    def test_many_repositories_need_one_archive_read_per_scan(self) -> None:
        from scripts.lib import folder_publication
        from scripts.lint import sweep
        from scripts.worktree import worktrees

        build = self.home / "build"
        names = {f"repo{i}" for i in range(32)}
        for name in names | {"saved"}:
            (build / name / "main").mkdir(parents=True)
            (build / name / "x").mkdir()
        with self.config.open("a") as settings:
            _ = settings.write(f"{build_folders.ARCHIVE_ROOT_KEY}={build / 'saved'}\n")
        with mock.patch.object(folder_publication, "archive_root", wraps=folder_publication.archive_root) as read:
            outputs = sweep.mac_build_outputs(self.home / "mirror")
            self.assertEqual({output.repository for output in outputs}, names)
            read.assert_called_once_with()
            read.reset_mock()
            with (mock.patch.object(build_folders, "build_root", return_value=build),
                  mock.patch.object(worktrees, "report_retained_folder") as report):
                worktrees.retire("x")
                self.assertEqual(report.call_count, len(names))
            read.assert_called_once_with()

    def test_form_scan_reads_the_archive_once_and_refreshes_it_next_time(self) -> None:
        from scripts.lib import folder_publication

        archive = self.configure_archive("saved")
        with mock.patch.object(folder_publication, "archive_root", wraps=folder_publication.archive_root) as read:
            self.assertEqual({path for path, _ in build_folders.form_folders(self.root, removal_guard.PROTECTED_TOP)},
                             {self.target})
            read.assert_called_once_with()
        _ = self.config.write_text(self.config.read_text().replace(str(archive), str(self.root / "sample")))
        self.assertEqual({path for path, _ in build_folders.form_folders(self.root, removal_guard.PROTECTED_TOP)},
                         {archive / "x/1"})

    def test_finished_output_skips_the_archive_in_a_repository_sweep(self) -> None:
        archive = self.configure_archive("archive")
        source = self.checkout_with_origin(self.home / archive.name, archive.name)
        with self.config.open("a") as settings:
            _ = settings.write(f"main_checkout.{archive.name}={source}\n")
        scope = finished_output.RepositorySweep(source)
        self.assertEqual(scope.word, archive.name)
        self.assertEqual(list(finished_output.scoped_build_units(self.root, scope)), [])

    def test_session_root_stays(self) -> None:
        path = self.root / "session"
        path.mkdir()
        self.assert_refused(path, removal_guard.RefusalReason.OUTSIDE_ROOT)
        self.assertTrue(path.is_dir())

    def test_legacy_scratch_is_refused_with_scratch_in_the_unit_names(self) -> None:
        legacy = self.root / "claude/scratch"
        child = legacy / "old"
        child.mkdir(parents=True)
        self.assert_refused(child, removal_guard.RefusalReason.UNAPPROVED_UNIT)
        child.rmdir()
        self.assert_refused(legacy, removal_guard.RefusalReason.UNAPPROVED_UNIT)

    def test_user_removal_root_is_refused_before_resolution(self) -> None:
        guard = self.guard()
        path = self.root / "slot" / "unit" / "1"
        with (mock.patch.object(Path, "resolve") as resolve,
              self.assertRaises(removal_guard.Refused) as result):
            _ = guard.checked_location(path)
        self.assertEqual(result.exception.reason, removal_guard.RefusalReason.OUTSIDE_ROOT)
        resolve.assert_not_called()

    def test_make_and_removal_agree_on_repo_unit_and_form(self) -> None:
        source = self.checkout_with_origin(self.home / "sample", "sample")
        _ = write_config_fixture(self.config, f"main_checkout.sample={source}\n")
        self.staff_unit("unit", source)
        guard = removal_guard.read(mount_reader=lambda: (Path("/"), self.root), build_top=self.root)
        self.assertIs(guard.match_planned_path(self.target), removal_guard.Form.SHORT)
        with guard.check(self.target) as checked:
            self.assertIs(checked.form, removal_guard.Form.SHORT)
        for path, reason, message in (
            (self.root / "nixos/unit/short", removal_guard.RefusalReason.UNAPPROVED_REPO,
             "repo name is not approved: nixos"),
            (self.root / "sample/unknown/short", removal_guard.RefusalReason.UNAPPROVED_UNIT,
             "unit name is not approved: unknown"),
            (self.target / "debug", removal_guard.RefusalReason.UNMATCHED_FORM,
             "path does not match a configured form"),
        ):
            with self.subTest(path=path):
                with self.assertRaises(removal_guard.Refused) as planned:
                    _ = guard.match_planned_path(path)
                self.assertEqual((planned.exception.reason, str(planned.exception)), (reason, message))
                self.assertFalse(path.exists())
                path.mkdir(parents=True)
                with self.assertRaises(removal_guard.Refused) as removal, guard.check(path):
                    self.fail("the guard approved the folder")
                self.assertEqual((removal.exception.reason, str(removal.exception)), (reason, message))

    def test_planned_form_accepts_missing_paths_and_refuses_parent_links(self) -> None:
        guard = self.guard()
        missing_leaf = self.target.with_name("42")
        missing_repo = self.root / "empty"
        planned = missing_repo / "spare" / "short"
        self.assertIs(guard.match_planned_path(missing_leaf), removal_guard.Form.NUMBER)
        self.assertIs(guard.match_planned_path(planned), removal_guard.Form.SHORT)
        self.assertFalse(missing_leaf.exists())
        self.assertFalse(missing_repo.exists())
        self.assert_refused(missing_leaf, removal_guard.RefusalReason.UNVERIFIED_PATH)
        missing_repo.symlink_to(self.root / "sample", target_is_directory=True)
        with self.assertRaises(removal_guard.Refused) as refused:
            _ = guard.match_planned_path(planned)
        self.assertIs(refused.exception.reason, removal_guard.RefusalReason.UNVERIFIED_PATH)

    def test_planned_form_accepts_missing_root_and_refuses_a_link_above_it(self) -> None:
        parent = self.fixture / "missing"
        root = parent / "build"
        target = root / "sample/unit/short"
        _ = self.config.write_text(f"removal.path_templates={root}/<repo>/<unit>/<short>\n")
        guard = removal_guard.read(mount_reader=lambda: (Path("/"),), build_top=root,
                                   names=self.names, allow_missing_root=True)
        self.assertIs(guard.match_planned_path(target), removal_guard.Form.SHORT)
        self.assertFalse(parent.exists())
        parent.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(removal_guard.Refused) as refused:
            _ = guard.match_planned_path(target)
        self.assertIs(refused.exception.reason, removal_guard.RefusalReason.UNVERIFIED_PATH)
        self.assertFalse((self.home / "build").exists())

    def test_planning_requires_live_removal_templates(self) -> None:
        root = self.fixture / "missing-build"
        _ = self.config.write_text(f"roots.build={root}\n")
        with self.assertRaises(removal_guard.Refused) as refused:
            _ = removal_guard.read(mount_reader=lambda: (Path("/"),), build_top=root,
                                   names=self.names, allow_missing_root=True)
        self.assertIs(refused.exception.reason, removal_guard.RefusalReason.UNAVAILABLE_ROOTS)
        self.assertFalse(root.exists())

    def test_planned_mac_mirror_uses_the_configured_root(self) -> None:
        root = self.home / "configured/mirror"
        _ = (self.fixture / "mac_test.conf").write_text("mirror_root=~/configured/mirror\n")
        guard = self.guard()
        mirror = root / "sample"
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(removal_guard, "mount_id", return_value="fixture")):
            self.assertIs(guard.match_planned_path(mirror), removal_guard.MirrorForm.MAC)
            self.assertFalse(root.parent.exists())
            root.parent.symlink_to(self.fixture, target_is_directory=True)
            with self.assertRaises(removal_guard.Refused) as refused:
                _ = guard.match_planned_path(mirror)
            self.assertIs(refused.exception.reason, removal_guard.RefusalReason.UNVERIFIED_PATH)
            root.parent.unlink()
            root.mkdir(parents=True)
            self.assertIs(guard.match_planned_path(mirror), removal_guard.MirrorForm.MAC)
            self.assertFalse(mirror.exists())
            mirror.mkdir()
            self.assertIs(guard.match_planned_path(mirror), removal_guard.MirrorForm.MAC)
            with self.assertRaises(removal_guard.Refused) as refused:
                _ = guard.match_planned_path(self.home / ".local/state/mac-test/mirror/sample")
            self.assertIs(refused.exception.reason, removal_guard.RefusalReason.OUTSIDE_ROOT)
            alias = root / "empty"
            alias.symlink_to(mirror, target_is_directory=True)
            with self.assertRaises(removal_guard.Refused) as refused:
                _ = guard.match_planned_path(alias)
            self.assertIs(refused.exception.reason, removal_guard.RefusalReason.UNVERIFIED_PATH)
        self.assert_refused(mirror, removal_guard.RefusalReason.OUTSIDE_ROOT)
        moved = root.rename(root.with_name("moved"))
        root.symlink_to(moved, target_is_directory=True)
        with (mock.patch.object(sys, "platform", "darwin"),
              self.assertRaises(removal_guard.Refused) as refused):
            _ = guard.match_planned_path(mirror)
        self.assertIs(refused.exception.reason, removal_guard.RefusalReason.UNVERIFIED_PATH)

    def test_planned_mac_mirror_inside_build_uses_the_mirror_form(self) -> None:
        build = self.home / "build"
        build.mkdir()
        _ = self.config.write_text("removal.path_templates=" + " ".join(
            str(build.joinpath(*form.value)) for form in removal_guard.Form) + "\n")
        _ = (self.fixture / "mac_test.conf").write_text("mirror_root=~/build/mirrors\n")
        names = removal_guard.KnownNames(frozenset(("mirrors", "sample")), frozenset(("sample", "unit")))
        guard = removal_guard.read(mount_reader=lambda: (Path("/"), build), build_top=build, names=names)
        root = build / "mirrors"
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(removal_guard, "mount_id", return_value="fixture")):
            self.assertIs(guard.matching_form(("mirrors", "sample")), removal_guard.Form.EMPTY_UNIT)
            self.assertIs(guard.match_planned_path(root / "sample"), removal_guard.MirrorForm.MAC)
            self.assertFalse(root.exists())
            root.mkdir()
            self.assertIs(guard.match_planned_path(root / "sample"), removal_guard.MirrorForm.MAC)
            self.assertIs(guard.match_planned_path(build / "sample/unit/short"), removal_guard.Form.SHORT)
            with self.assertRaises(removal_guard.Refused) as refused:
                _ = guard.match_planned_path(root)
            self.assertIs(refused.exception.reason, removal_guard.RefusalReason.PROTECTED_PATH)

    def test_planned_linux_mirror_checks_the_repository_key_and_slot(self) -> None:
        with self.config.open("a", encoding="utf-8") as settings:
            _ = settings.write("# whole: 1..64\nnames.repository_key_length=12\n")
            _ = settings.write("repo_word.claude_commands=claude\n")
        guard = self.guard()
        repo = eligibility.KnownRepository(".claude", "https://example.invalid/tools/claude_commands")
        target = SshTarget("mac-linux", "linux", self.fixture / "mac-linux.conf")
        with mock.patch.object(eligibility, "configured_ssh_target", return_value=target):
            mirror = self.home / offload.remote_mirror(repo, target="mac-linux", slot=2)
        root = self.home / offload.linux_mirror_root()
        self.assertEqual(mirror.parent.parent, root)
        self.assertRegex(mirror.parent.name, r"^claude_commands-[a-f0-9]{12}$")
        with (mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(removal_guard, "mount_id", return_value="fixture")):
            self.assertIs(guard.match_planned_path(mirror), removal_guard.MirrorForm.LINUX)
            self.assertFalse(root.exists())
            root.mkdir(parents=True)
            self.assertIs(guard.match_planned_path(mirror), removal_guard.MirrorForm.LINUX)
            self.assertFalse(mirror.parent.exists())
            mirror.mkdir(parents=True)
            self.assertIs(guard.match_planned_path(mirror), removal_guard.MirrorForm.LINUX)
            for path, reason in (
                (root / "unknown-0123456789ab" / mirror.name, removal_guard.RefusalReason.UNAPPROVED_REPO),
                (root / "claude_commands-01234567" / mirror.name, removal_guard.RefusalReason.UNMATCHED_FORM),
                (mirror.with_name("mac-linux-s0"), removal_guard.RefusalReason.UNMATCHED_FORM),
                (root, removal_guard.RefusalReason.PROTECTED_PATH),
            ):
                with self.subTest(path=path):
                    with self.assertRaises(removal_guard.Refused) as refused:
                        _ = guard.match_planned_path(path)
                    self.assertIs(refused.exception.reason, reason)
        self.assert_refused(mirror, removal_guard.RefusalReason.OUTSIDE_ROOT)

    def test_outside_path_below_a_file_is_outside_root(self) -> None:
        outside = self.fixture / "file"
        outside.touch()
        self.assert_refused(outside / "sample", removal_guard.RefusalReason.OUTSIDE_ROOT)
        inside = self.root / "sample" / "spare"
        inside.touch()
        self.assert_refused(inside / "short", removal_guard.RefusalReason.UNVERIFIED_PATH)

    def test_path_with_parent_step_refuses_before_resolution(self) -> None:
        path = self.target / ".." / self.target.name
        self.assert_refused(path, removal_guard.RefusalReason.OUTSIDE_ROOT)

    def test_replacement_after_check_stays(self) -> None:
        original = self.target.with_name("original")
        with self.guard().check(self.target) as checked:
            _ = self.target.rename(original)
            self.target.mkdir()
            hold = self.target / "keep"
            _ = hold.write_text("replacement")
            with self.assertRaises(removal_guard.ChangedEntry):
                removal_guard.remove(checked)
        self.assertTrue(original.is_dir())
        self.assertEqual(hold.read_text(), "replacement")

    def test_cleanup_approval_checks_exact_paths_without_extending_build_forms(self) -> None:
        candidate = self.home / "old"
        candidate.mkdir()
        child = candidate / "payload"
        child.mkdir()
        payload = child / "file"
        _ = payload.write_text("old output")
        (child / "hardlink").hardlink_to(payload)
        neighbour = self.home / "unlisted"
        neighbour.mkdir()
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate, self.target)), bounds,
                                                 mount_reader=lambda: (Path("/"),))
        self.assert_refused(candidate, removal_guard.RefusalReason.OUTSIDE_ROOT)
        for refused, reason in ((child, removal_guard.RefusalReason.OUTSIDE_ROOT),
                                (neighbour, removal_guard.RefusalReason.OUTSIDE_ROOT),
                                (self.target, removal_guard.RefusalReason.PROTECTED_PATH)):
            with (self.subTest(path=refused), self.assertRaises(removal_guard.Refused) as error,
                  guard.check(refused)):
                self.fail("the cleanup guard accepted a protected path")
            self.assertEqual(error.exception.reason, reason)
        with guard.check(candidate) as checked:
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            approval = removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.PLAIN)
            removal_guard.remove_cleanup(checked, approval)
        self.assertFalse(candidate.exists())
        self.assertTrue(neighbour.is_dir())
        self.assertTrue(self.target.is_dir())

    def test_cleanup_removal_refuses_new_or_replaced_entries(self) -> None:
        for change, name in (("new file", "new"), ("replacement", "approved"), ("bare Git", "HEAD")):
            with self.subTest(change=change):
                candidate = self.home / change
                folder = candidate / "nested"
                folder.mkdir(parents=True)
                original = folder / "approved"
                _ = original.write_text("old output")
                changed = folder / name
                bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
                guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                         mount_reader=lambda: (Path("/"),))
                listdir = os.listdir
                folder_info = folder.stat()

                def change_before_listing(directory: int) -> list[str]:
                    if os.path.samestat(os.fstat(directory), folder_info):
                        if change == "replacement":
                            replacement = self.home / "replacement-payload"
                            _ = replacement.write_text("keep the new entry")
                            _ = replacement.replace(original)
                        else:
                            _ = changed.write_text("keep the new entry")
                            if change == "bare Git":
                                (folder / "refs").mkdir()
                                (folder / "objects").mkdir()
                    return listdir(directory)

                with guard.check(candidate) as checked:
                    entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
                    _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
                    approval = removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.PLAIN)
                    reason = "holds Git work" if change == "bare Git" else "changed before removal"
                    with (mock.patch.object(os, "listdir", side_effect=change_before_listing),
                          self.assertRaisesRegex(removal_guard.ChangedEntry, reason)):
                        removal_guard.remove_cleanup(checked, approval)
                self.assertEqual(changed.read_text(), "keep the new entry")
                if change != "replacement":
                    self.assertEqual(original.read_text(), "old output")

    def test_cleanup_guard_refuses_mounts_aliases_git_and_replaced_directories(self) -> None:
        candidate = self.home / "old"
        nested = candidate / "nested"
        nested.mkdir(parents=True)
        linked = self.home / "linked"
        linked.symlink_to(candidate, target_is_directory=True)
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        for mount in (candidate, nested):
            guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                     mount_reader=lambda: (Path("/"), mount))
            with (self.subTest(mount=mount), self.assertRaises(removal_guard.Refused) as error,
                  guard.check(candidate)):
                self.fail("the cleanup guard approved a mounted tree")
            self.assertEqual(error.exception.reason, removal_guard.RefusalReason.MOUNT)
        alias = linked / nested.name
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate, linked, alias)), bounds,
                                                 mount_reader=lambda: (Path("/"),))
        for path in (linked, alias):
            with self.subTest(path=path), self.assertRaises(OSError), guard.check(path):
                self.fail("the cleanup guard followed a link")
        git = nested / ".git"
        _ = git.write_text("keep Git metadata")
        with guard.check(candidate) as checked:
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            measured = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            self.assertIs(measured.git, cleanup_old_folders.CleanupGit.PROTECTED)
            self.assertGreaterEqual(measured.size, git.stat().st_blocks * 512)
            approval = removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.PLAIN)
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "holds Git work"):
                removal_guard.remove_cleanup(checked, approval)
            saved = candidate.with_name("saved")
            _ = candidate.rename(saved)
            candidate.mkdir()
            with self.assertRaises(removal_guard.ChangedEntry):
                removal_guard.remove_cleanup(checked, approval)
        self.assertEqual((saved / "nested/.git").read_text(), "keep Git metadata")
        self.assertTrue(candidate.is_dir())

    def test_saved_checkout_approval_does_not_allow_nested_git(self) -> None:
        candidate = self.home / "old"
        (candidate / ".git").mkdir(parents=True)
        nested = candidate / "nested/.git"
        nested.mkdir(parents=True)
        head = nested / "HEAD"
        _ = head.write_text("ref: refs/heads/main\n")
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                       mount_reader=lambda: (Path("/"),))
        with guard.check(candidate) as checked:
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            approval = removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.SAVED_CHECKOUT)
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "holds Git work"):
                removal_guard.remove_cleanup(checked, approval)
        self.assertEqual(head.read_text(), "ref: refs/heads/main\n")

    def test_source_stamps_without_a_copy_cannot_authorize_nested_git_removal(self) -> None:
        candidate = self.home / "old"
        nested = candidate / "nested/.git"
        nested.mkdir(parents=True)
        head = nested / "HEAD"
        _ = head.write_text("ref: refs/heads/main\n")
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                       mount_reader=lambda: (Path("/"),))
        with guard.check(candidate) as checked:
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            source_only = cast(Callable[[Path, dict[Path, cleanup_old_folders.CleanupEntry]],
                                        removal_guard.ProvedCopyCleanup], removal_guard.ProvedCopyCleanup)
            with self.assertRaises((TypeError, removal_guard.ChangedEntry)):
                removal_guard.remove_proved_copy(checked, source_only(candidate, entries), checked.published_copy_path,
                                                 before_delete=lambda: None, after_copy_check=lambda: None)
        self.assertEqual(head.read_text(), "ref: refs/heads/main\n")

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy verifier")
    def test_proved_copy_removes_only_git_files_with_the_checked_identity(self) -> None:
        candidate = self.home / "old"
        candidate.mkdir()
        marker = candidate / ".git"
        text = "gitdir: missing\n"
        _ = marker.write_text(text)
        stale = removal_guard.CheckedGitFile.from_stat(marker, marker.stat())
        os.utime(marker, ns=(stale.modified_ns, stale.modified_ns - 1_000_000_000))
        current = removal_guard.CheckedGitFile.from_stat(marker, marker.stat())
        self.assertNotEqual(stale, current)
        destination = self.root / "claude/resources/shm-moved" / candidate.name
        _ = shutil.copytree(candidate, destination)
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                       mount_reader=lambda: (Path("/"),))

        with (guard.check(candidate) as checked, session_move.open_directory(candidate) as source,
              session_move.open_directory(destination) as copied):
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            plain = removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.PLAIN)
            copy = removal_guard.CopyDestination(destination, copied)
            unnamed = removal_guard.ProvedCopyCleanup(checked, source, copy, entries)
            outdated = removal_guard.ProvedCopyCleanup(checked, source, copy, entries,
                                                      checked_git_files=frozenset((stale,)))
            named = removal_guard.ProvedCopyCleanup(checked, source, copy, entries,
                                                   checked_git_files=frozenset((current,)))
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "holds Git work"):
                removal_guard.remove_cleanup(checked, plain)
            self.assertEqual(marker.read_text(), text)
            for proof in (unnamed, outdated):
                with self.assertRaisesRegex(removal_guard.ChangedEntry, "holds Git work"):
                    removal_guard.remove_proved_copy(checked, proof, destination,
                                                     before_delete=lambda: None, after_copy_check=lambda: None)
                self.assertEqual(marker.read_text(), text)
            removal_guard.remove_proved_copy(checked, named, destination,
                                             before_delete=lambda: None, after_copy_check=lambda: None)
        self.assertFalse(candidate.exists())
        self.assertEqual((destination / marker.name).read_text(), text)

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy verifier")
    def test_a_proved_staging_copy_cannot_authorize_removal(self) -> None:
        candidate = self.home / "old"
        nested = candidate / "nested/.git"
        nested.mkdir(parents=True)
        head = nested / "HEAD"
        _ = head.write_text("ref: refs/heads/main\n")
        destination = self.root / "claude/resources/shm-moved/.gate-move-fixture" / candidate.name
        _ = shutil.copytree(candidate, destination)
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                       mount_reader=lambda: (Path("/"),))
        with (guard.check(candidate) as checked, session_move.open_directory(candidate) as source,
              session_move.open_directory(destination) as copied):
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            with mock.patch.object(type(checked), "published_copy_path", new_callable=mock.PropertyMock,
                                   return_value=destination):
                proof = removal_guard.ProvedCopyCleanup(
                    checked, source, removal_guard.CopyDestination(destination, copied), entries)
            approved_target = destination.parent.parent / candidate.name
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "final target path"):
                removal_guard.remove_proved_copy(checked, proof, approved_target,
                                                 before_delete=lambda: None, after_copy_check=lambda: None)
        self.assertEqual(head.read_text(), "ref: refs/heads/main\n")

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy verifier")
    def test_copied_cleanup_refuses_an_extra_target(self) -> None:
        candidate = self.home / "old"
        nested = candidate / "nested/.git"
        nested.mkdir(parents=True)
        head = nested / "HEAD"
        _ = head.write_text("ref: refs/heads/main\n")
        destination = self.root / "claude/resources/shm-moved" / candidate.name
        _ = shutil.copytree(candidate, destination)
        extra = self.home / "extra"
        extra.mkdir()
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate, extra)), bounds,
                                                       mount_reader=lambda: (Path("/"),))
        with (guard.check(candidate) as checked, session_move.open_directory(candidate) as source,
              session_move.open_directory(destination) as copied, guard.check(extra) as checked_extra):
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            extra_entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked_extra, extra_entries)
            proof = removal_guard.ProvedCopyCleanup(
                checked, source, removal_guard.CopyDestination(destination, copied), entries)
            extra_approval = removal_guard.ApprovedCleanup(extra_entries, removal_guard.CleanupRemoval.PLAIN)
            target = removal_guard.CleanupTarget(checked_extra, extra_approval)
            remove_with_extra = cast(Callable[..., None], removal_guard.remove_proved_copy)
            with self.assertRaises(TypeError):
                remove_with_extra(checked, proof, destination, target,
                                  before_delete=lambda: None, after_copy_check=lambda: None)
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "approved move target"):
                removal_guard.remove_cleanup(checked, cast(removal_guard.ApprovedCleanup, cast(object, proof)), target)
            proof_target = removal_guard.CleanupTarget(checked, cast(removal_guard.ApprovedCleanup, cast(object, proof)))
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "approved move target"):
                removal_guard.remove_cleanup(checked_extra, extra_approval, proof_target)
        self.assertEqual(head.read_text(), "ref: refs/heads/main\n")
        self.assertTrue(extra.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy verifier")
    def test_proved_copy_requires_a_final_check_of_the_published_destination(self) -> None:
        candidate = self.home / "old"
        nested = candidate / "nested/.git"
        nested.mkdir(parents=True)
        head = nested / "HEAD"
        _ = head.write_text("ref: refs/heads/main\n")
        destination = self.root / "claude/resources/shm-moved" / candidate.name
        _ = shutil.copytree(candidate, destination)
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                       mount_reader=lambda: (Path("/"),))

        with (guard.check(candidate) as checked, session_move.open_directory(candidate) as source,
              session_move.open_directory(destination) as copied):
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            proof = removal_guard.ProvedCopyCleanup(
                checked, source, removal_guard.CopyDestination(destination, copied), entries)
            saved = destination.rename(destination.with_name("saved"))
            _ = shutil.copytree(saved, destination)
            with self.assertRaisesRegex(ValueError, "parent changed during the move"):
                removal_guard.remove_proved_copy(checked, proof, destination,
                                                 before_delete=lambda: None, after_copy_check=lambda: None)
            self.assertEqual(head.read_text(), "ref: refs/heads/main\n")
            with session_move.open_directory(destination) as replacement:
                current = removal_guard.ProvedCopyCleanup(
                    checked, source, removal_guard.CopyDestination(destination, replacement), entries)
                removal_guard.remove_proved_copy(checked, current, destination,
                                                 before_delete=lambda: None, after_copy_check=lambda: None)
        self.assertFalse(candidate.exists())
        self.assertEqual((destination / head.relative_to(candidate)).read_text(), "ref: refs/heads/main\n")

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy verifier")
    def test_proved_copy_keeps_the_source_when_the_destination_changes_during_the_final_scan(self) -> None:
        candidate = self.home / "old"
        head = candidate / "nested/.git/HEAD"
        head.parent.mkdir(parents=True)
        _ = head.write_text("ref: refs/heads/main\n")
        destination = self.root / "claude/resources/shm-moved" / candidate.name
        _ = shutil.copytree(candidate, destination)
        copied_head = destination / head.relative_to(candidate)
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                       mount_reader=lambda: (Path("/"),))

        with (guard.check(candidate) as checked, session_move.open_directory(candidate) as source,
              session_move.open_directory(destination) as copied):
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            proof = removal_guard.ProvedCopyCleanup(
                checked, source, removal_guard.CopyDestination(destination, copied), entries)
            with self.assertRaisesRegex(removal_guard.ChangedEntry, "the published copy changed during verification"):
                removal_guard.remove_proved_copy(checked, proof, destination,
                                                 before_delete=copied_head.unlink, after_copy_check=lambda: None)

        self.assertFalse(copied_head.exists())
        self.assertEqual(head.read_text(), "ref: refs/heads/main\n")

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy verifier")
    def test_proved_copy_runs_after_copy_check_before_source_deletion(self) -> None:
        candidate = self.home / "old"
        candidate.mkdir()
        payload = candidate / "payload"
        _ = payload.write_text("original content\n")
        destination = self.root / "claude/resources/shm-moved" / candidate.name
        _ = shutil.copytree(candidate, destination)
        bounds = cleanup_old_folders.CleanupBounds(self.home, self.root, self.names.repositories)
        guard = cleanup_old_folders.read_cleanup_guard(frozenset((candidate,)), bounds,
                                                       mount_reader=lambda: (Path("/"),))
        events: list[str] = []
        check_destination = removal_guard.ProvedCopyCleanup.require_unchanged_destination

        def record_copy_check(proof: removal_guard.ProvedCopyCleanup, approved_target: Path) -> None:
            check_destination(proof, approved_target)
            events.append("copy check")

        def after_copy_check() -> None:
            self.assertEqual(payload.read_text(), "original content\n")
            events.append("after_copy_check")

        with (guard.check(candidate) as checked, session_move.open_directory(candidate) as source,
              session_move.open_directory(destination) as copied):
            entries: dict[Path, cleanup_old_folders.CleanupEntry] = {}
            _ = cleanup_old_folders.inspect_cleanup_tree(checked, entries)
            proof = removal_guard.ProvedCopyCleanup(
                checked, source, removal_guard.CopyDestination(destination, copied), entries)
            with mock.patch.object(removal_guard.ProvedCopyCleanup, "require_unchanged_destination", record_copy_check):
                removal_guard.remove_proved_copy(checked, proof, destination,
                                                 before_delete=lambda: events.append("before_delete"),
                                                 after_copy_check=after_copy_check)

        self.assertEqual(events, ["copy check", "before_delete", "copy check", "after_copy_check"])
        self.assertFalse(candidate.exists())

    def test_each_form_checks_depth_and_number(self) -> None:
        cases = (
            (self.target, removal_guard.Form.SHORT),
            (self.target.with_name("42"), removal_guard.Form.NUMBER),
            (self.root / "sample" / "CI" / "42", removal_guard.Form.CI),
            (self.root / "sample" / "Main", removal_guard.Form.MAIN),
            (self.root / "sample" / "spare", removal_guard.Form.EMPTY_UNIT),
        )
        guard = self.guard()
        for path, form in cases:
            with self.subTest(path=path):
                path.mkdir(parents=True, exist_ok=True)
                self.assertEqual(guard.match_planned_path(path), form)
                with guard.check(path) as checked:
                    self.assertEqual(checked.form, form)
        ci = self.root / "sample" / "CI"
        for path in (ci / "short", self.root / "sample" / "Main" / "42"):
            path.mkdir()
            self.assert_refused(path, removal_guard.RefusalReason.UNMATCHED_FORM)
        (ci / "short").rmdir()
        (ci / "42").rmdir()
        self.assert_refused(ci, removal_guard.RefusalReason.UNMATCHED_FORM)
        self.assert_refused(self.root / "sample", removal_guard.RefusalReason.PARENT_NOT_EMPTY)
        empty_repo = self.root / "empty"
        empty_repo.mkdir()
        with guard.check(empty_repo) as checked:
            self.assertEqual(checked.form, removal_guard.Form.EMPTY_REPO)

    def test_bad_mount_reader_refuses(self) -> None:
        def unreadable() -> tuple[Path, ...]:
            raise OSError("unreadable")
        with self.assertRaises(removal_guard.Refused) as result:
            _ = removal_guard.read(mount_reader=unreadable, build_top=self.root, names=self.names)
        self.assertEqual(result.exception.reason, removal_guard.RefusalReason.UNAVAILABLE_MOUNTS)

    def test_missing_forms_refuse(self) -> None:
        self.config.unlink()
        with self.assertRaises(removal_guard.Refused) as result:
            _ = self.guard()
        self.assertEqual(result.exception.reason, removal_guard.RefusalReason.UNAVAILABLE_ROOTS)

    def test_saved_gate_removal_list_keeps_the_folder_for_review(self) -> None:
        path = self.fixture / "gate_folders_delete-saved.jsonl"
        data = (json.dumps({
            "tool": "gate_folders_delete", "path": str(self.target), "anchor": str(self.target),
            "bytes": 0, "reason": "idle gate folder", "fingerprint": "", "assessed_ns": 1,
        }) + "\n").encode()
        _ = path.write_bytes(data)
        console = io.StringIO()
        errors = io.StringIO()
        with (mock.patch.object(removal_guard, "read", return_value=self.guard()),
              redirect_stdout(console), redirect_stderr(errors)):
            self.assertEqual(removal_guard.remove_list(path, hashlib.sha256(data).hexdigest()), 0)
        self.assertEqual(console.getvalue().splitlines(), [f"kept {str(self.target)!r}: the row is for review only"])
        self.assertEqual(errors.getvalue(), "")
        self.assertTrue(self.target.is_dir())

    def test_unreadable_staff_authority_refuses_the_list(self) -> None:
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with self.guard().check(self.target) as checked:
            stamp = removal_guard.fingerprint(self.target, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)
        path = plan.publish()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        read = removal_guard.read
        errors = io.StringIO()

        def read_fixture_guard() -> removal_guard.RemovalGuard:
            return read(build_top=self.root, mount_reader=lambda: (Path("/"), self.root))

        with (mock.patch.object(removal_guard, "read", side_effect=read_fixture_guard),
              mock.patch.object(staff, "authority_snapshot",
                                side_effect=staff.StaffUnreadable("natedev not reached\nconnection closed")) as authority,
              redirect_stderr(errors)):
            self.assertEqual(removal_guard.remove_list(path, digest), 1)
        authority.assert_called_once_with()
        self.assertEqual(errors.getvalue().splitlines(),
                         ["removal list refused: cannot read the staff record: natedev not reached connection closed"])
        self.assertTrue(self.target.is_dir())

    def test_external_cargo_review_refuses_a_replaced_source(self) -> None:
        source = self.target
        saved_source = removal_guard.identity(source.stat())
        old_source = source.with_name("old")
        _ = source.rename(old_source)
        source.mkdir()
        output = self.fixture / "external"
        output.mkdir()
        keep = output / "keep"
        _ = keep.write_text("working output")
        saved = scratch.SavedCargoOutput(cargo_output.CargoOutputRoots(source, output, output), (), (), 0.0)
        with mock.patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(scratch.CargoOutputKept, "source identity changed"):
                scratch.clean_cargo_outputs(source, (saved,), source=saved_source)
        run.assert_not_called()
        self.assertFalse((self.home / removal_guard.LIST_DIRECTORY).exists())
        self.assertEqual(keep.read_text(), "working output")

    def test_reviewed_external_cargo_output_stays(self) -> None:
        output = self.fixture / "external"
        output.mkdir()
        saved = scratch.SavedCargoOutput(cargo_output.CargoOutputRoots(self.target, output, output), (), (), 0.0)
        console = io.StringIO()
        with redirect_stdout(console):
            scratch.clean_cargo_outputs(self.target, (saved,))
            [plan] = list((self.home / removal_guard.LIST_DIRECTORY).iterdir())
            data = plan.read_bytes()
            self.assertEqual(removal_guard.ListedEntry.parse(data.decode().strip()).path, output)
            with mock.patch.object(removal_guard, "read", return_value=self.guard()):
                self.assertEqual(removal_guard.remove_list(plan, hashlib.sha256(data).hexdigest()), 0)
        self.assertIn(f"kept {str(output)!r}", console.getvalue())
        self.assertTrue(output.is_dir())
