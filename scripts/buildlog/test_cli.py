"""Check which hosts sample CI on the minute pass."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import override
from unittest import mock

from scripts.build_queue import head_stall
from scripts.buildlog import ci, cli, machine_facts, machine_watch, memory_stop, sample
from scripts.buildlog.test_index import point_root_at


class CliSampleTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.github_paths: list[str] = []

    @override
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        point_root_at(self, Path(temporary) / "buildlog")
        _ = self.enterContext(mock.patch.object(ci, "check_runner_losses", new=self.list_ci))

    def list_ci(self) -> None:
        self.github_paths.extend(f"repos/{repo}/actions/runs" for repo in ci.REPOS)

    def test_minute_sample_lists_ci_on_natedev(self) -> None:
        now = time.time()
        host = "mac"
        listing = "repos/hanallc/hana/actions/runs"
        github_paths = self.github_paths

        def take_sample() -> sample.SampleTaken:
            return sample.SampleTaken(now, host)

        with (mock.patch.object(sample, "sample", new=take_sample),
              mock.patch.object(cli, "run_in_user_zone"),
              mock.patch.object(machine_watch, "watch_once"),
              mock.patch.object(head_stall, "watch_once"),
              mock.patch.object(machine_facts, "sample_once"),
              mock.patch.object(memory_stop, "watch_once")):
            self.assertEqual(cli.main(["sample"]), 0)
            self.assertEqual(github_paths, [])
            host = "natedev"
            self.assertEqual(cli.main(["sample"]), 0)
            self.assertEqual(github_paths, [listing])
