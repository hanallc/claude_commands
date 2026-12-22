"""Check the empty test selection policy for Verify."""

import unittest

from scripts.aws_target.gpu_command_policy import nextest_allows_empty


class PackageSelectionTests(unittest.TestCase):
    def test_empty_package_union_requires_warn_and_no_test_filter(self) -> None:
        packages = "(package(=tui_pane) | package(=cargo-port))"
        args = ("--workspace", "--test", "integration", "-E")
        for suffix in ("", " & (group(=gpu))", " & not (group(=gpu) | group(/^gpu-/))"):
            self.assertTrue(nextest_allows_empty((*args, packages + suffix, "--no-tests=warn")))
        self.assertFalse(nextest_allows_empty((*args, packages)))
        self.assertFalse(nextest_allows_empty((*args, packages + " & test(one)", "--no-tests=warn")))
        self.assertFalse(nextest_allows_empty((*args, packages, "--run-ignored", "only", "--no-tests=warn")))
