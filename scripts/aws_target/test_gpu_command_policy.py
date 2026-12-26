"""Check the nextest command policy for Hana GPU runs."""

import unittest

from scripts.aws_target.gpu_command_policy import nextest_allows_empty, nextest_name_filters


class PackageSelectionTests(unittest.TestCase):
    def test_workspace_refuses_stress_options(self) -> None:
        args = ("--workspace",)
        self.assertEqual(nextest_name_filters(args), [])
        for option, value in (("--stress-count", "2"), ("--stress-duration", "1m")):
            for suffix in ((option, value), (f"{option}={value}",)):
                with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, option):
                    _ = nextest_name_filters((*args, *suffix))

    def test_empty_package_union_requires_warn_and_no_test_filter(self) -> None:
        packages = "(package(=tui_pane) | package(=cargo-port))"
        args = ("--workspace", "--test", "integration", "-E")
        for suffix in ("", " & (group(=gpu))", " & not (group(=gpu) | group(/^gpu-/))"):
            self.assertTrue(nextest_allows_empty((*args, packages + suffix, "--no-tests=warn")))
        self.assertFalse(nextest_allows_empty((*args, packages)))
        self.assertFalse(nextest_allows_empty((*args, packages + " & test(one)", "--no-tests=warn")))
        self.assertFalse(nextest_allows_empty((*args, packages, "--run-ignored", "only", "--no-tests=warn")))
