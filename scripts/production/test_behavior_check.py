"""Check test changes against fixture repositories."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from typing import cast, override
from unittest import mock

from scripts.lib.rerun_test_support import ScriptRepositoryTestCase
from scripts.production import behavior_check, behavior_review


_CFG_TWINS = """mod tests {
    #[cfg(target_os = "macos")]
    #[test]
    fn gpu_rows_keep_the_content_width() {
        assert_eq!(width(), 10);
    }

    #[cfg(not(target_os = "macos"))]
    #[test]
    fn gpu_rows_keep_the_content_width() {
        assert_eq!(width(), 20);
    }
}
"""
_MAC_TEST = 'tests::gpu_rows_keep_the_content_width[cfg(target_os = "macos")]'
_OTHER_TEST = 'tests::gpu_rows_keep_the_content_width[cfg(not(target_os = "macos"))]'


class BehaviorCheckTests(ScriptRepositoryTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment["SHOWRUNNER_STATE_DIR"] = str(self.root / "showrunner")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment, clear=True)))
        self.seed()

    def commit_files(self, message: str = "fixture") -> str:
        _ = self.git("add", "-A")
        _ = self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def changes(self, base: str, head: str) -> behavior_check.ChangedTests:
        changes = behavior_check.changed_tests(behavior_check.GitRange(self.repo, base, head))
        assert isinstance(changes, behavior_check.ChangedTests)
        return changes

    def test_non_test_changes_use_only_the_tree_diff(self) -> None:
        base = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.write(self.repo / "application.py", "invalid Python that must not be parsed\n")
        head = self.commit_files()
        with mock.patch.object(behavior_check, "test_lines", wraps=behavior_check.test_lines) as parse:
            with mock.patch.object(behavior_check, "test_blobs", wraps=behavior_check.test_blobs) as read:
                self.assertIs(behavior_check.changed_tests(behavior_check.GitRange(self.repo, base, head)),
                              behavior_check.NoChangedTests.EMPTY)
        parse.assert_not_called()
        read.assert_not_called()

    def test_reports_altered_and_removed_tests_but_skips_new_and_moved_tests(self) -> None:
        original = ("class Demo:\n"
                    + "    @fixture\n    def test_alter(self):\n        self.assertTrue(True)\n\n"
                    + "    async def test_remove(self):\n        pass\n")
        altered = ("class Demo:\n"
                   + "    @fixture\n    def test_alter(self):\n        self.assertTrue(False)\n\n"
                   + "    def test_new(self):\n        pass\n")
        moved = "def test_move():\n    assert 3\n"
        _ = self.write(self.repo / "test_fixture.py", original)
        _ = self.write(self.repo / "test_before.py", moved)
        base = self.commit_files()
        _ = (self.repo / "test_before.py").rename(self.repo / "test_after.py")
        _ = self.write(self.repo / "test_fixture.py", altered)
        head = self.commit_files()
        result = self.changes(base, head)
        self.assertEqual(result.tests, (
            behavior_check.TestChange("test_fixture.py::Demo.test_alter",
                                      "    @fixture\n    def test_alter(self):\n        self.assertTrue(True)\n",
                                      "    @fixture\n    def test_alter(self):\n        self.assertTrue(False)\n"),
            behavior_check.TestChange("test_fixture.py::Demo.test_remove",
                                      "    async def test_remove(self):\n        pass\n", ""),
        ))

    def test_commands_ignore_tests_added_to_main_after_the_fork(self) -> None:
        _ = self.git("switch", "-c", "topic")
        _ = self.write(self.repo / "application.txt", "topic change\n")
        topic = self.commit_files()
        _ = self.git("switch", "main")
        _ = self.write(self.repo / "test_main.py", "def test_new_on_main():\n    assert True\n")
        _ = self.commit_files()
        with mock.patch.object(behavior_review, "execute", side_effect=AssertionError("Unexpected review lookup")):
            for action in ("find", "run", "check", "status"):
                with self.subTest(action=action), redirect_stdout(io.StringIO()) as output, redirect_stderr(output):
                    status = behavior_check.main([action, "--repo", str(self.repo), "--base", "main", "--commit", topic])
                    self.assertEqual((status, output.getvalue()), (0, ""))

    def test_rust_checks_plain_and_qualified_attributes_and_skips_comments(self) -> None:
        original = """mod tests {
    /* #[test] fn commented() {} */
    #[test]
    fn plain() {
        let braces = r#"}"#;
        assert!(true);
    }

    #[tokio::test(flavor = "current_thread")]
    async fn qualified() {
        assert!(true);
    }
}
"""
        _ = self.write(self.repo / "src/lib.rs", original)
        base = self.commit_files()
        _ = self.write(self.repo / "src/lib.rs", original.replace("assert!(true)", "assert!(false)").replace(
            "fn commented()", "fn ignored()"))
        head = self.commit_files()
        result = self.changes(base, head)
        self.assertEqual([test.test for test in result.tests], ["src/lib.rs::tests::plain", "src/lib.rs::tests::qualified"])
        self.assertIn('let braces = r#"}"#;', result.tests[0].new)
        self.assertIn('assert!(false)', result.tests[0].new)

    def test_rust_cfg_test_without_twin_keeps_plain_name(self) -> None:
        source = """#[cfg(test)]
mod tests {
    #[test]
    fn foo() {}
}
"""
        path = "src/pane.rs"
        lines, spans = behavior_check.test_lines(path, source.encode())
        texts = behavior_check.test_texts(path, lines, spans, {span.name for span in spans})
        self.assertEqual(list(texts), [f"{path}::tests::foo"])

    def test_rust_cfg_twin_functions_have_distinct_keys(self) -> None:
        path = "src/pane.rs"
        lines, spans = behavior_check.test_lines(path, _CFG_TWINS.encode())
        texts = behavior_check.test_texts(path, lines, spans, {span.name for span in spans})
        self.assertEqual(list(texts), [f"{path}::{_MAC_TEST}", f"{path}::{_OTHER_TEST}"])

    def test_rust_cfg_duplicates_still_raise(self) -> None:
        path = "src/pane.rs"
        duplicate = _CFG_TWINS.replace('not(target_os = "macos")', '  target_os="macos"  ')
        lines, spans = behavior_check.test_lines(path, duplicate.encode())
        with self.assertRaises(behavior_check.BehaviorCheckError) as error:
            _ = behavior_check.test_texts(path, lines, spans, {span.name for span in spans})
        self.assertEqual(str(error.exception), f"more than one definition of {path}::{_MAC_TEST}")

    def test_rust_cfg_twin_edit_reports_only_the_edited_test(self) -> None:
        path = self.write(self.repo / "src/pane.rs", _CFG_TWINS)
        base = self.commit_files()
        _ = self.write(path, _CFG_TWINS.replace("width(), 10", "width(), 11"))
        change, = self.changes(base, self.commit_files()).tests
        self.assertEqual(change.test, f"src/pane.rs::{_MAC_TEST}")
        self.assertIn("width(), 10", change.old)
        self.assertEqual(change.new, change.old.replace("width(), 10", "width(), 11"))

    def test_rust_cfg_twin_move_matches_both_tests_by_text(self) -> None:
        source_tail = "const OLD_VALUE: u32 = 1;\n"
        destination_head = "const NEW_VALUE: u32 = 2;\n"
        source = self.write(self.repo / "src/old.rs", _CFG_TWINS + source_tail)
        destination = self.write(self.repo / "src/new.rs", destination_head)
        base = self.commit_files()
        _ = self.write(source, source_tail)
        _ = self.write(destination, destination_head + _CFG_TWINS)
        head = self.commit_files()
        self.assertIs(behavior_check.changed_tests(behavior_check.GitRange(self.repo, base, head)),
                      behavior_check.NoChangedTests.EMPTY)

    def test_rust_cfg_twin_modules_have_distinct_keys(self) -> None:
        source = """#[cfg( target_os="macos" )]
mod tests {
    #[test]
    fn width() {}
}
mod tests {
    #![cfg(not(target_os = "macos"))]
    #[test]
    fn width() {}
}
"""
        path = "src/pane.rs"
        lines, spans = behavior_check.test_lines(path, source.encode())
        texts = behavior_check.test_texts(path, lines, spans, {span.name for span in spans})
        self.assertEqual(list(texts), [
            f'{path}::tests[cfg(target_os = "macos")]::width',
            f'{path}::tests[cfg(not(target_os = "macos"))]::width',
        ])

    def test_the_same_patch_keeps_its_key_across_a_merge_and_reword(self) -> None:
        test = self.repo / "test_example.py"
        _ = self.write(test, "def test_example():\n    assert 1\n")
        base = self.commit_files()
        _ = self.git("switch", "-c", "topic")
        _ = self.write(test, "def test_example():\n    assert 2\n")
        topic = self.commit_files()
        changes = self.changes(base, topic)
        _ = self.git("switch", "main")
        _ = self.write(self.repo / "test_main.py", "def test_new_on_main():\n    assert True\n")
        main = self.commit_files()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(behavior_check.main(["find", "--repo", str(self.repo), "--base", "main", "--commit", topic]), 0)
        self.assertEqual(cast(object, json.loads(output.getvalue())), {
            "key": changes.key,
            "tests": [{"test": entry.test, "old": entry.old, "new": entry.new} for entry in changes.tests],
        })
        _ = self.git("merge", "--no-ff", "--no-edit", "topic")
        merged = self.git("rev-parse", "HEAD").stdout.strip()
        merged_changes = self.changes(main, merged)
        self.assertEqual((merged_changes.files, merged_changes.tests), (changes.files, changes.tests))
        self.assertEqual(merged_changes.key, changes.key)

        _ = self.git("commit", "--amend", "--no-edit", "--date=2025-01-01T00:00:00Z")
        rebuilt = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(rebuilt, merged)
        self.assertEqual(self.changes(main, rebuilt).key, merged_changes.key)

        _ = self.git("commit", "--amend", "-m", "Keep the current work before a move.")
        reworded = self.changes(main, self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual((reworded.files, reworded.tests), (merged_changes.files, merged_changes.tests))
        self.assertEqual(reworded.key, merged_changes.key)

    def test_finding_authors_follow_each_test_across_file_edits_and_renames(self) -> None:
        original = self.repo / "test_original.py"
        unchanged = "VALUE = 'Text that stays in the file during each rename.'\n\n"
        first = "def test_first():\n    assert 1\n\n"
        second = "def test_second():\n    assert 2\n"
        _ = self.write(original, unchanged + first + second)
        base = self.commit_files()
        _ = self.git("switch", "-c", "moves")
        updated = first.replace("assert 1", "assert 3")
        _ = self.write(original, unchanged + updated + second)
        tip = self.commit_files("Change the first test.")
        _ = self.git("switch", "main")
        _ = self.git("merge", "--no-ff", "moves", "-m", f"Merge moves phase 7 ({tip[:7]}) into production")
        prior = original
        for name in ("test_intermediate.py", "test_final.py"):
            current = prior.rename(self.repo / name)
            _ = self.commit_files("Move the test file.")
            prior = current
        _ = self.write(prior, unchanged + updated)
        removed = self.commit_files("Remove the second test.")
        _ = self.write(prior, unchanged + updated + "\nOTHER = 4\n")
        head = self.commit_files("Add a value to the test file.")
        change = behavior_check.GitRange(self.repo, base, head)
        tests = self.changes(base, head)
        self.assertEqual(behavior_check.question_authors(change, tests, {test.test for test in tests.tests}), {
            "test_original.py::test_first": "Ask moves (phase 7)",
            "test_original.py::test_second": f"{removed} Remove the second test.",
        })

    def test_a_phase_merge_that_combines_edits_names_its_unit(self) -> None:
        test = self.repo / "test_fixture.py"
        original = "def test_move():\n    assert 1\n    assert 2\n    assert 3\n    assert 4\n"
        _ = self.write(test, original)
        _ = self.commit_files()
        _ = self.git("switch", "-c", "moves")
        _ = self.write(test, original.replace("assert 4", "assert 40"))
        tip = self.commit_files("Change the final assertion.")
        _ = self.git("switch", "main")
        _ = self.write(test, original.replace("assert 1", "assert 10"))
        main = self.commit_files("Change the first assertion.")
        _ = self.git("merge", "--no-ff", "moves", "-m", f"Merge moves phase 7 ({tip[:7]}) into production")
        _ = self.write(self.repo / "application.txt", "A change after the merge.\n")
        head = self.commit_files("Change the application.")
        tests = self.changes(main, head)
        self.assertEqual([finding.new for finding in tests.tests],
                         [original.replace("assert 1", "assert 10").replace("assert 4", "assert 40")])
        change = behavior_check.GitRange(self.repo, main, head)
        name = "test_fixture.py::test_move"
        self.assertEqual(behavior_check.question_authors(change, tests, {name}), {name: "Ask moves (phase 7)"})

    def test_record_round_trip_keeps_a_negative_answer_and_its_time(self) -> None:
        key = "f" * 64
        answer = behavior_check.Answered("Q2", "owner", behavior_check.Approval.NO, "No", datetime.now(timezone.utc))
        behavior_check.write_record(key, answer)
        self.assertEqual(behavior_check.read_record(key), answer)


    def test_the_same_test_edit_has_a_different_key_for_other_code_or_origin(self) -> None:
        test = self.repo / "test_fixture.py"
        _ = self.write(test, "def test_fixture():\n    assert 1\n")
        base = self.commit_files()
        _ = self.write(test, "def test_fixture():\n    assert 2\n")
        implementation = self.write(self.repo / "application.py", 'value = "a b"\n')
        first = self.changes(base, self.commit_files())
        _ = self.write(implementation, 'value = "ab"\n')
        head = self.commit_files()
        second = self.changes(base, head)
        self.assertEqual(first.tests, second.tests)
        self.assertNotEqual(first.key, second.key)
        _ = self.git("remote", "set-url", "origin", str(self.root / "other.git"))
        third = self.changes(base, head)
        self.assertEqual((second.tests, second.files), (third.tests, third.files))
        self.assertNotEqual(second.key, third.key)

    def test_edits_to_identical_code_blocks_have_distinct_keys(self) -> None:
        test = self.write(self.repo / "test_fixture.py", "def test_fixture():\n    assert 1\n")
        block = "a = 1\nb = 2\nc = 3\nvalue = 4\nd = 5\ne = 6\nf = 7\n"
        code = self.write(self.repo / "application.py", block * 2)
        base = self.commit_files()
        _ = self.write(test, "def test_fixture():\n    assert 2\n")
        edited = block.replace("value = 4", "value = 8")
        _ = self.write(code, edited + block)
        first = self.changes(base, self.commit_files())
        _ = self.write(code, block + edited)
        second = self.changes(base, self.commit_files())
        self.assertEqual(first.tests, second.tests)
        self.assertNotEqual(first.key, second.key)

    def test_the_same_blob_edits_have_different_keys_when_a_file_mode_changes(self) -> None:
        test = self.write(self.repo / "test_fixture.py", "def test_fixture():\n    assert 1\n")
        script = self.write(self.repo / "run.sh", "#!/bin/sh\necho before\n")
        plain_base = self.commit_files()
        script.chmod(0o755)
        executable_base = self.commit_files()
        _ = self.write(test, "def test_fixture():\n    assert 2\n")
        _ = self.write(script, "#!/bin/sh\necho after\n")
        executable_head = self.commit_files()
        script.chmod(0o644)
        plain_head = self.commit_files()
        executable = self.changes(executable_base, executable_head)
        for base, head in ((plain_base, executable_head), (executable_base, plain_head)):
            with self.subTest(base=base, head=head):
                changed = self.changes(base, head)
                self.assertEqual(changed.tests, executable.tests)
                self.assertNotEqual(changed.key, executable.key)

    def test_a_class_decorator_changes_each_enclosed_python_test(self) -> None:
        original = ("class Demo:\n    def test_first(self):\n        pass\n"
                    "    class Inner:\n        async def test_second(self):\n            pass\n")
        path = self.write(self.repo / "test_fixture.py", original)
        base = self.commit_files()
        decorator = '@unittest.skip(\n    "no longer runs",\n)\n'
        _ = self.write(path, decorator + original)
        tests = self.changes(base, self.commit_files()).tests
        self.assertEqual([test.test for test in tests], [
            "test_fixture.py::Demo.Inner.test_second", "test_fixture.py::Demo.test_first"])
        for test in tests:
            self.assertEqual(test.new, decorator + test.old)

    def test_a_conditional_rust_test_attribute_keeps_both_bodies_in_the_diff(self) -> None:
        original = """#[cfg_attr(all(test, feature = "x"), allow(dead_code), test)]
fn conditional() {
    assert!(true);
}
"""
        path = self.write(self.repo / "tests/fixture.rs", original)
        base = self.commit_files()
        updated = original.replace("true", "false")
        _ = self.write(path, updated)
        self.assertEqual(self.changes(base, self.commit_files()).tests, (
            behavior_check.TestChange("tests/fixture.rs::conditional", original, updated),))

    def test_a_renamed_test_file_keeps_the_edited_test_on_both_sides(self) -> None:
        old_test = "def test_fixture():\n    assert 1\n"
        new_test = old_test.replace("1", "2")
        other_test = "\n\ndef test_unchanged():\n    assert long_value == expected_value\n"
        source = self.write(self.repo / "test_before.py", old_test + other_test)
        base = self.commit_files()
        target = source.rename(source.with_name("test_after.py"))
        _ = self.write(target, new_test + other_test)
        self.assertEqual(self.changes(base, self.commit_files()).tests, (
            behavior_check.TestChange("test_before.py::test_fixture", old_test, new_test),))

    def test_a_rust_module_attribute_changes_each_nested_test(self) -> None:
        original = """#[cfg(test)]
mod tests {
    #![allow(dead_code)]
    #[test]
    fn first() {}
    #[cfg(test)]
    mod nested {
        #[test]
        fn second() {}
    }
}
"""
        path = self.write(self.repo / "src/lib.rs", original)
        base = self.commit_files()
        for before, after in (("#[cfg(test)]", "#[cfg(any())]"),
                              ("#![allow(dead_code)]", "#![cfg(any())]")):
            with self.subTest(attribute=before):
                _ = self.write(path, original.replace(before, after, 1))
                tests = self.changes(base, self.commit_files()).tests
                self.assertEqual([test.test for test in tests], [
                    "src/lib.rs::tests::first", "src/lib.rs::tests::nested::second"])
                for test in tests:
                    self.assertIn(before, test.old)
                    self.assertEqual(test.new, test.old.replace(before, after, 1))
                self.assertEqual(tests[1].old.count("#[cfg(test)]"), 2)
