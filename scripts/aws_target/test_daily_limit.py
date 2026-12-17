"""A run that nate authorized outside daily_limit_usd (List 930)."""
from __future__ import annotations

import argparse
import unittest

from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit,
                                           command_daily_limit, daily_limit_scope)

GATE = ('./scripts/lib/py', 'scripts/production/gate.py', '--affected')
WORDS = 'run the ten box trials'


class DailyLimitScopeTests(unittest.TestCase):
    def test_gate_words_give_the_scope_in_both_flag_forms(self) -> None:
        for command in ((*GATE, OUTSIDE_DAILY_LIMIT_FLAG, WORDS), (*GATE, f'{OUTSIDE_DAILY_LIMIT_FLAG}={WORDS}')):
            with self.subTest(command=command):
                self.assertEqual(command_daily_limit(command), OutsideDailyLimit(WORDS))

    def test_gate_words_without_the_flag_or_its_words_count_toward_the_daily_limit(self) -> None:
        for command in (GATE, (*GATE, OUTSIDE_DAILY_LIMIT_FLAG), (*GATE, OUTSIDE_DAILY_LIMIT_FLAG, '  ')):
            with self.subTest(command=command):
                self.assertEqual(command_daily_limit(command), COUNTED_IN_DAILY_LIMIT)

    def test_saved_words_keep_single_spaces(self) -> None:
        self.assertEqual(daily_limit_scope(' run  the\nten box trials '), OutsideDailyLimit(WORDS))

    def test_gate_flag_gives_the_words_to_the_run(self) -> None:
        from scripts.production import gate

        args = gate.parse_gate_arguments(['--affected', OUTSIDE_DAILY_LIMIT_FLAG, WORDS], argparse.ArgumentParser(),
                                         repo_default='.')
        self.assertEqual(daily_limit_scope(args.daily_limit_words), OutsideDailyLimit(WORDS))
        counted = gate.parse_gate_arguments(['--affected'], argparse.ArgumentParser(), repo_default='.')
        self.assertEqual(daily_limit_scope(counted.daily_limit_words), COUNTED_IN_DAILY_LIMIT)


if __name__ == '__main__':
    _ = unittest.main()
