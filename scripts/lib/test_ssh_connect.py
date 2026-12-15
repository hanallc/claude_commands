from __future__ import annotations

import unittest

from scripts.lib import ssh_connect


class ConnectFailedTests(unittest.TestCase):
    def test_a_dns_fault_in_git_output_is_a_connect_failure(self) -> None:
        stderr = ("ssh: Could not resolve hostname github.com: Temporary failure in name resolution\n"
                  "fatal: Could not read from remote repository.\n")
        self.assertTrue(ssh_connect.connect_failed(stderr))

    def test_a_refused_key_is_not_a_connect_failure(self) -> None:
        stderr = "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.\n"
        self.assertFalse(ssh_connect.connect_failed(stderr))


if __name__ == "__main__":
    _ = unittest.main()
