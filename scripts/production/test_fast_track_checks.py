"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import final
import unittest

from scripts.production.checkpoint_run_test_support import DIRECT_TEST, FastTrackFixture, MODULE
from scripts.production.cli_fixture import process_boundary


@final
class FastTrackTests(FastTrackFixture):
    def test_fast_track_without_a_build_cache_records_the_push_and_removes_its_copy(self) -> None:
        self.enable_promotion()
        _ = self.git("rm", "Cargo.toml")
        _ = self.git("commit", "-m", "repository without a build cache")
        _ = self.git("push", "origin", "HEAD:main", "HEAD:production")
        _ = self.git("reset", "--hard", "production", cwd=self.unit)
        _ = self.git("merge", "--ff-only", "production", cwd=self.promote)
        self.change_module()

        result = self.command("--unit", "alpha", "--production", self.production_name,
                              "--why", "List item 1: repair the sample", "scripts/sample/item.py")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        row, = self.records()
        self.assertEqual((row["unit"], row["commit"], row["review"]), ("alpha", tip, "pending"))
        self.assertIn("Change-Review-Item: L1", self.git("show", "-s", "--format=%B", tip, cwd=self.origin).splitlines())
        tests = self.observations("test")
        self.assertEqual({row["module"] for row in tests}, {"test_item", "test_item_extra"})
        for observed in tests:
            checkout = Path(str(observed["cwd"]))
            self.assertNotIn(checkout, (self.unit, self.checkout, self.promote))
            self.assertTrue(observed["slot_git"], observed)
            self.assertTrue(checkout.exists())
            self.assertEqual(self.build_folder_state(checkout), "free")
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)

    # Keep one complete CLI process case.
    @process_boundary
    def test_push_queues_selected_tests_in_a_private_clone_and_restores_named_paths(self) -> None:
        self.enable_promotion()
        self.change_module()
        self.env.update(PYTHONUNBUFFERED="1", REFUSAL_WATCH_INVENTORY="fixture", STAFF_OPERATION_FD="-1")
        self.env["FAST_TRACK_TEST_RECORD_GIT"] = "1"
        self.write(self.unit, "unrelated.txt", "keep this edit\n")
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertNotEqual(tip, self.initial)
        self.assertEqual(self.git("show", "-s", "--format=%B", tip, cwd=self.origin),
                         "fast-track(alpha): List 1: repair the sample\n\nFast-Track: alpha\nChange-Review-Item: L1")
        self.assertEqual(self.git("show", f"{tip}:scripts/sample/item.py", cwd=self.origin),
                         MODULE.replace('VALUE = "before"', 'VALUE = "after"').strip())
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        self.assertEqual((self.unit / "unrelated.txt").read_text(), "keep this edit\n")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.unit), self.initial)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.events("ssh"), [])
        tests = self.observations("test")
        self.assertEqual(self.observations("gate"), [{
            "kind": "gate", "cwd": tests[0]["cwd"], "modules": ["sample/test_item.py", "sample/test_item_extra.py"],
            "imports": ["scripts/sample/item.py"],
            "commit": tip, "target": "claude-aws", "provider": "scaler",
        }])
        self.assertEqual({row["module"] for row in tests}, {"test_item", "test_item_extra"})
        self.assertEqual(len(self.observations("second-test")), 1)
        for row in tests:
            with self.subTest(module=row["module"], case="package name"):
                self.assertEqual(row["package_module"], "scripts.sample." + str(row["module"]))
            self.assertTrue(row["slot_git"], row)
            self.assertEqual(row["branch"], "", row)
            self.assertEqual(Path(str(row["common"])), self.common_directory)
        self.assertEqual(self.observations("types"), [])
        checks = self.observations("check")
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["cwd"], tests[0]["cwd"])
        self.assertFalse(checks[0]["lock_held"], checks)
        self.assertTrue(any(row["value"] == "after" for row in self.observations("import")))
        for row in [*tests, *checks]:
            clone = Path(str(row["cwd"]))
            self.assertEqual(clone.parent.parent, self.root.resolve() / "build/origin")
            self.assertTrue(clone.name.isdecimal())
            self.assertNotIn(clone, (self.unit, self.checkout, self.promote))
            self.assertTrue(clone.exists())
            self.assertEqual(self.build_folder_state(clone), "free")
        row, = self.records()
        self.assertEqual((row["unit"], row["commit"], row["why"], row["review"]),
                         ("alpha", tip, "List 1: repair the sample", "pending"))
        self.assertRegex(str(row["patch_sha256"]), r"^[0-9a-f]{64}$")
        self.assertTrue(datetime.fromisoformat(str(row["time"]).replace("Z", "+00:00")).isoformat().endswith("+00:00"))

    def test_new_files_and_changed_test_modules_are_checked_and_removed_after_push(self) -> None:
        path = "scripts/sample/test_added.py"
        self.write(self.unit, path, DIRECT_TEST.replace('self.assertEqual(item.VALUE, "after")',
                                                     'self.assertEqual(item.VALUE, "before")'))
        result = self.fast_track(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.unit / path).exists())
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertIn(path, self.git("ls-tree", "-r", "--name-only", tip, cwd=self.origin))
        self.assertEqual(self.observations("types"), [])
        self.assertEqual([row["module"] for row in self.observations("test")], ["test_added"])

    @process_boundary
    def test_import_with_empty_suite_text_and_nonzero_exit_refuses_the_patch(self) -> None:
        path = "scripts/sample/added.py"
        self.write(self.unit, path, "print('Ran 0 tests in 0.0s\\nNO TESTS RAN')\nraise SystemExit(5)\n")
        self.write(self.unit, "scripts/sample/test_added.py", "# This module has no tests.\n")
        result = self.fast_track(path, "scripts/sample/test_added.py")
        self.assert_refused(result, f"Python import failed: {path}")
        self.assertIn("sample/test_added.py exit=0", result.stdout)
        run, = self.observations("gate")
        self.assertEqual(run["modules"], ["sample/test_added.py"])
        self.assertEqual(run["imports"], [path, "scripts/sample/test_added.py"])
        self.assertEqual(self.observations("types"), [])

    @process_boundary
    def test_empty_discovery_passes_before_a_successful_import(self) -> None:
        path = "scripts/sample/added.py"
        self.write(self.unit, path, "VALUE = 'checked'\n")
        self.write(self.unit, "scripts/sample/test_added.py", "# This module has no tests.\n")
        result = self.fast_track(path, "scripts/sample/test_added.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("sample/test_added.py exit=0", result.stdout)
        self.assertIn("scripts/sample/added.py", self.git("ls-tree", "-r", "--name-only", "main", cwd=self.origin))
        self.assertFalse((self.unit / path).exists())

    @process_boundary
    def test_import_failure_without_a_direct_test_refuses_the_patch(self) -> None:
        path = "scripts/sample/added.py"
        self.write(self.unit, path, "raise RuntimeError('broken package import')\n")
        self.assert_refused(self.fast_track(path), "broken package import")
        run, = self.observations("gate")
        self.assertEqual((run["target"], run["modules"], run["imports"]), ("claude-aws", [], [path]))
        self.assertEqual(self.git("show", f"{run['commit']}:{path}", cwd=self.unit),
                         "raise RuntimeError('broken package import')")

    def test_no_change_and_outside_paths_are_refused_without_a_push(self) -> None:
        self.assert_refused(self.fast_track())
        outside = self.root / "outside.txt"
        _ = outside.write_text("outside\n")
        self.assert_refused(self.fast_track(str(outside)))

    def test_sensitive_paths_are_refused_before_any_check(self) -> None:
        paths = (
            "scripts/production/add_unit.py", "scripts/production/gate.py", "scripts/production/staff.py",
            "scripts/agents/fixture.py", "private-hooks/nested/check.py", "state/private/staff.json",
        )
        for path in paths:
            with self.subTest(path=path):
                self.write(self.unit, path, "VALUE = 1\n")
                self.assert_refused(self.fast_track(path), f"refused path: {path}")
        self.assertEqual(self.observations("types"), [])

    def test_missing_and_invalid_configuration_keys_name_the_key(self) -> None:
        self.change_module()
        valid = self.settings.copy()
        invalid: dict[str, list[object]] = {
            "max_changed_lines": [0, -1, 1.5, "many", True], "max_files": [0, -1, 1.5, "many", True],
            "check_time_limit_seconds": [0, -1, "1e400", "many", True],
            "max_push_attempts": [0, -1, 1.5, "many", True], "refused_paths": ["", "   "],
        }
        for key, values in invalid.items():
            for value in [None, *values]:
                with self.subTest(key=key, value=value):
                    self.settings = valid.copy()
                    if value is None:
                        del self.settings[key]
                    else:
                        self.settings[key] = value
                    self.save_config()
                    self.assert_refused(self.fast_track(), key)

    def test_file_and_line_limits_are_read_from_configuration(self) -> None:
        self.write(self.unit, "one.txt", "one\n")
        self.write(self.unit, "two.txt", "two\n")
        self.settings["max_files"] = 1
        self.save_config()
        self.assert_refused(self.fast_track("one.txt", "two.txt"), "max_files")
        self.settings.update(max_files=2, max_changed_lines=1)
        self.save_config()
        self.assert_refused(self.fast_track("one.txt", "two.txt"), "max_changed_lines")

    def test_conflicting_main_change_keeps_the_patch_and_pushes_nothing(self) -> None:
        self.change_module()
        self.write(self.checkout, "scripts/sample/item.py", MODULE.replace('VALUE = "before"', 'VALUE = "other"'))
        _ = self.git("add", ".")
        _ = self.git("commit", "-m", "other repair")
        _ = self.git("push", "origin", "HEAD:main")
        self.initial = self.git("rev-parse", "HEAD")
        self.assert_refused(self.fast_track())
        self.assertIn('VALUE = "after"', (self.unit / "scripts/sample/item.py").read_text())

    def test_a_failing_type_tool_does_not_prevent_the_push(self) -> None:
        self.change_module()
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.observations("types"), [])

    def test_a_reason_that_names_no_list_item_is_refused_before_the_push(self) -> None:
        self.change_module()
        result = self.command("--unit", "alpha", "--production", self.production_name,
                              "--why", "repair the sample", "scripts/sample/item.py")
        self.assert_refused(result, 'names no List item; nothing was pushed. Fix: start the fast-track reason')


if __name__ == "__main__":
    _ = unittest.main()
