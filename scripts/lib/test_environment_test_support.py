"""The light environment patches leave `os.environ` as `mock.patch.dict` does."""

from __future__ import annotations

from contextlib import AbstractContextManager
import os
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib.environment_test_support import exact_environment, patched_environment

KEPT = "ENVIRONMENT_TEST_SUPPORT_KEPT"
CHANGED = "ENVIRONMENT_TEST_SUPPORT_CHANGED"
ADDED = "ENVIRONMENT_TEST_SUPPORT_ADDED"
LATER = "ENVIRONMENT_TEST_SUPPORT_LATER"


class EnvironmentPatchTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        start = {key: value for key, value in os.environ.items() if not key.startswith("ENVIRONMENT_TEST_SUPPORT_")}
        _ = self.enterContext(cast(AbstractContextManager[object],
                                   mock.patch.dict(os.environ, {**start, KEPT: "kept", CHANGED: "old"}, clear=True)))

    def change_inside(self) -> None:
        os.environ[LATER] = "set inside"
        del os.environ[KEPT]

    def test_patched_environment_matches_patch_dict_inside_and_after(self) -> None:
        values = {CHANGED: "new", ADDED: "added"}
        before = dict(os.environ)
        with mock.patch.dict(os.environ, values):
            expected_inside = dict(os.environ)
            self.change_inside()
        self.assertEqual(dict(os.environ), before)
        with patched_environment(values):
            self.assertEqual(dict(os.environ), expected_inside)
            self.change_inside()
        self.assertEqual(dict(os.environ), before)

    def test_exact_environment_matches_a_clear_patch_inside_and_after(self) -> None:
        values = {CHANGED: "new", ADDED: "added"}
        before = dict(os.environ)
        with exact_environment(values):
            self.assertEqual(dict(os.environ), values)
            os.environ[LATER] = "set inside"
        self.assertEqual(dict(os.environ), before)

    def test_patched_environment_restores_after_an_error(self) -> None:
        before = dict(os.environ)
        with self.assertRaises(RuntimeError), patched_environment({CHANGED: "new"}):
            raise RuntimeError("stop")
        self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    _ = unittest.main()
