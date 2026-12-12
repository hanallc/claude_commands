"""The slow request sampler names where a slow call spends its time."""
from __future__ import annotations

import time
import unittest

from scripts.build_queue import stack_sampler


def slow_call_for_sampling(seconds: float) -> None:
    time.sleep(seconds)


class StackSamplerTests(unittest.TestCase):
    def sampler(self) -> stack_sampler.StackSampler:
        sampler = stack_sampler.StackSampler(interval=0.01)
        self.addCleanup(sampler.close)
        return sampler

    def test_a_slow_call_names_its_function(self) -> None:
        sampler = self.sampler()
        sampler.begin(0.05)
        slow_call_for_sampling(0.3)
        stacks = sampler.end()
        self.assertGreater(stacks.total(), 0)
        innermost = {stack[0].split(":")[1] for stack in stacks}
        self.assertEqual(innermost, {"slow_call_for_sampling"})
        self.assertRegex(stack_sampler.sample_summary(stacks), r"^\d+x test_stack_sampler\.py:slow_call_for_sampling:\d+ < ")

    def test_a_fast_call_has_no_samples(self) -> None:
        sampler = self.sampler()
        sampler.begin(1.0)
        slow_call_for_sampling(0.05)
        self.assertEqual(sampler.end().total(), 0)

    def test_the_end_of_a_watch_stops_the_samples(self) -> None:
        sampler = self.sampler()
        sampler.begin(0.0)
        slow_call_for_sampling(0.05)
        _ = sampler.end()
        slow_call_for_sampling(0.05)
        self.assertIsNone(sampler.watch)
        self.assertEqual(sampler.end().total(), 0)
