"""Mac offload eligibility tests."""

from pathlib import Path
import unittest

from scripts.mac_test.eligibility import KnownRepository, has_linux_only


class RepositoryPolicyNameTests(unittest.TestCase):
    def test_git_dir_key_uses_the_readable_name(self) -> None:
        repository = KnownRepository("hana", "git-dir:/source/hana/.git")
        self.assertEqual(repository.policy_name, "hana")

    def test_only_selected_packages_can_exclude_the_mac(self) -> None:
        excluded = {"hana_video"}
        self.assertFalse(has_linux_only(Path(), "alpha,beta", excluded))
        self.assertTrue(has_linux_only(Path(), "alpha,hana_video", excluded))
