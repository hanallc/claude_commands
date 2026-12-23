"""Check the removal list names that a proof record accepts."""

import unittest

from scripts.lib import removal_proof


class RemovalProofTests(unittest.TestCase):
    def test_sweep_and_tmp_sweep_list_names_pass(self) -> None:
        for name in ("sweep-0abc.jsonl", "tmp_sweep-0abc.jsonl"):
            self.assertIsNotNone(removal_proof.LIST_NAME.fullmatch(name), name)

    def test_other_underscores_and_invalid_list_names_fail(self) -> None:
        for name in ("other_sweep-a.jsonl", "tmp_sweep-.jsonl", "tmp_sweep-g.jsonl", "tmp_sweep-a.jsonl.bak"):
            self.assertIsNone(removal_proof.LIST_NAME.fullmatch(name), name)
