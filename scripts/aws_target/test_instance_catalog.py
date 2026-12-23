"""Test the Machines catalog refresh and its saved fallback."""

from collections.abc import Sequence
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread, current_thread
import unittest
from unittest import mock

from scripts.aws_target import instance_catalog
from scripts.aws_target.aws_cli import AwsCli


class InstanceCatalogTests(unittest.TestCase):
    def test_keeps_the_last_catalog_when_a_daily_refresh_fails(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        now = 100000
        calls: list[tuple[str, ...]] = []
        _ = (directory / 'cloud_gate.conf').write_text('spot_candidate_regions=us-east-1 us-west-2\n', encoding='utf-8')
        self.enterContext(mock.patch.dict('os.environ', {'CONF_DIR': str(directory)}))

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            del capture_output, text, check, env
            self.assertEqual(timeout, 9)
            calls.append(tuple(arguments))
            if now > 100000:
                return subprocess.CompletedProcess(arguments, 255, '', 'AWS unavailable')
            if 'describe-instance-types' in arguments:
                shared = {'InstanceType': 'c7a.4xlarge', 'VCpuInfo': {'DefaultVCpus': 16}}
                body = {'InstanceTypes': [shared] if 'us-east-1' in arguments else [
                    {'InstanceType': 'g6.2xlarge', 'VCpuInfo': {'DefaultVCpus': 8}, 'GpuInfo': {'TotalGpuMemoryInMiB': 24000}},
                    shared,
                ]}
            else:
                body = {'InstanceTypeOfferings': [{'InstanceType': 'c7a.4xlarge'}]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(body), '')

        refresh_catalog = instance_catalog.refresh

        def refresh() -> instance_catalog.Catalog:
            return refresh_catalog(directory, make_api=lambda: AwsCli('scaler', 'us-east-1', 9, execute),
                                   clock=lambda: now)

        first = refresh()
        self.assertEqual([call[call.index('--region') + 1] for call in calls], ['us-east-1', 'us-west-2', 'us-east-1'])
        self.assertIn('describe-instance-type-offerings', calls[2])
        self.assertEqual([(item.name, item.kind, item.vcpus, item.offered_at_home) for item in first.types],
                         [('c7a.4xlarge', instance_catalog.Kind.CPU, 16, True),
                          ('g6.2xlarge', instance_catalog.Kind.GPU, 8, False)])
        now += 86400
        failed = refresh()
        self.assertEqual(failed.types, first.types)
        self.assertEqual(failed.read_at, first.read_at)
        self.assertTrue(failed.refresh_failed)
        self.assertEqual(refresh(), failed)
        self.assertEqual(len(calls), 4)

        now += instance_catalog.REFRESH_SECONDS
        entered, release = Event(), Event()
        workers: list[Thread] = []

        def refresh_in_background(path: Path) -> instance_catalog.Catalog:
            self.assertEqual(path, directory.resolve())
            workers.append(current_thread())
            entered.set()
            self.assertTrue(release.wait(5))
            return refresh()

        with mock.patch.object(instance_catalog, 'refresh', side_effect=refresh_in_background) as background:
            try:
                first_search = instance_catalog.read_for_search(directory, now=now)
                self.assertTrue(entered.wait(5))
                self.assertEqual(first_search, instance_catalog.SearchCatalog(failed, refreshing=True))
                self.assertEqual(instance_catalog.read_for_search(directory, now=now), first_search)
                background.assert_called_once_with(directory.resolve())
            finally:
                release.set()
                for worker in workers:
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
        completed = instance_catalog.read_for_search(directory, now=now)
        self.assertFalse(completed.refreshing)
        self.assertEqual(completed.catalog, instance_catalog.Catalog(first.types, first.read_at, now, True))
