"""Tests for the saved quota request amounts."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import override

from scripts.aws_target import quota_amounts


class QuotaAmountsTests(unittest.TestCase):
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def test_a_missing_file_has_no_amounts_and_a_save_reads_back(self) -> None:
        self.assertEqual(quota_amounts.read(self.folder), {'standard': {}, 'gpu': {}})
        amounts = {'standard': {'eu-north-1': 256}, 'gpu': {'us-east-2': 32}}
        self.assertEqual(quota_amounts.save(self.folder, {'version': 1, 'amounts': amounts}), amounts)
        self.assertEqual(quota_amounts.read(self.folder), amounts)

    def test_only_whole_vcpu_counts_for_region_names_are_saved(self) -> None:
        for rows in ({'eu-north-1': 25.5}, {'eu-north-1': 0}, {'eu-north-1': True}, {'eu-north-1': '256'},
                     {'Stockholm': 256}):
            with self.subTest(rows=rows), self.assertRaises(quota_amounts.AmountsRefused):
                _ = quota_amounts.save(self.folder, {'version': 1, 'amounts': {'standard': rows, 'gpu': {}}})
        documents: tuple[object, ...] = ({'version': 2, 'amounts': {'standard': {}, 'gpu': {}}},
                                         {'version': 1, 'amounts': {'standard': {}}}, [])
        for document in documents:
            with self.subTest(document=document), self.assertRaises(quota_amounts.AmountsRefused):
                _ = quota_amounts.save(self.folder, document)
        self.assertFalse((self.folder / quota_amounts.FILE_NAME).exists())


if __name__ == '__main__':
    _ = unittest.main()
