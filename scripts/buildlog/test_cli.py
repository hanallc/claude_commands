"""Check which hosts sample CI on the minute pass."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts.build_queue import head_stall
from scripts.buildlog import cli, machine_facts, machine_watch, memory_stop, sample
from scripts.buildlog.test_index import point_root_at


class CliSampleTests(unittest.TestCase):
    def test_minute_sample_lists_ci_on_natedev(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        point_root_at(self, Path(temporary) / "buildlog")
        now = time.time()
        host = "mac"
        listing = "repos/hanallc/hana/actions/runs"
        run = {"id": 1234, "run_attempt": 1, "status": "queued", "conclusion": None}
        github_paths: list[str] = []

        def github(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if args == ["github-warm-status"]:
                return subprocess.CompletedProcess(args, 0, "", "")
            self.assertEqual(args[:4], ["gh", "api", "-X", "GET"], str(options))
            github_paths.append(args[4])
            return subprocess.CompletedProcess(args, 0, json.dumps({"workflow_runs": [run]}), "")

        def take_sample() -> sample.SampleTaken:
            return sample.SampleTaken(now, host)

        with (mock.patch.object(subprocess, "run", new=github),
              mock.patch.object(sample, "sample", new=take_sample),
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
