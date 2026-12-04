"""Test the live gate box report with fake AWS replies."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Barrier
from typing import final
import unittest
from unittest import mock

from scripts.aws_target import gate_instances


# Fake AWS values, built in parts so the repository id scan finds no id.
FAKE_ACCOUNT = '0123' + '45678901'
FAKE_INSTANCE = 'i-' + '0123456789abcdef0'


@final
class FakeAws:
    def __init__(self, pages: dict[str, list[dict[str, object] | subprocess.TimeoutExpired]],
                 *, simultaneous: bool = False) -> None:
        self.pages = pages
        self.calls: list[tuple[tuple[str, ...], float]] = []
        self.barrier = Barrier(len(pages)) if simultaneous else None

    def __call__(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
                 timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        assert capture_output and text and not check and env is None
        self.calls.append((tuple(arguments), timeout))
        region = arguments[arguments.index('--region') + 1]
        if self.barrier is not None:
            _ = self.barrier.wait(timeout)
        page = self.pages[region].pop(0)
        if isinstance(page, subprocess.TimeoutExpired):
            raise page
        return subprocess.CompletedProcess(arguments, 0, json.dumps(page), '')


def box_page(instance_type: str, state: str, launched: str) -> dict[str, object]:
    return {'Reservations': [{'OwnerId': FAKE_ACCOUNT, 'Instances': [{
        'InstanceType': instance_type, 'State': {'Name': state}, 'LaunchTime': launched,
        'InstanceId': FAKE_INSTANCE, 'PrivateIpAddress': '192.0.2.1',
        'PrivateDnsName': 'box.fixture.invalid', 'Tags': [{'Key': 'Name', 'Value': 'private-fixture-tag'}],
    }]}]}


def describe_call(region: str, *cursor: str) -> tuple[tuple[str, ...], float]:
    return (('aws', '--profile', 'fixture-scaler', '--region', region, 'ec2', 'describe-instances',
             '--filters', 'Name=tag:Workload,Values=cloud-claude-gate',
             'Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped',
             '--no-paginate', *cursor, '--output', 'json'), 27.0)


class GateInstancesTests(unittest.TestCase):
    def report(self, fake: FakeAws) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            account = root / 'aws_target.conf'
            _ = account.write_text('credentials_profile=fixture-scaler\n')
            regions = ' '.join(fake.pages)
            _ = (root / 'cloud_gate.conf').write_text(
                f'regions={regions}\n# range: 1..60\napi_timeout_s=27\n'
                + '# range: 0.001..\nsource_upload_min_mib_per_s=0.25\n')
            with (mock.patch.dict(os.environ, {'CONF_DIR': temporary, 'USER_ZONE': 'America/New_York'}),
                  mock.patch.object(gate_instances, 'account_settings_path', return_value=account),
                  redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                status = gate_instances.main(execute=fake)
        return status, output.getvalue(), errors.getvalue()

    def test_lists_boxes_in_launch_order_without_private_fields(self) -> None:
        fake = FakeAws({
            'us-east-2': [box_page('g4dn.2xlarge', 'shutting-down', '2026-12-02T15:25:00Z')],
            'us-west-2': [box_page('c7a.4xlarge', 'running', '2026-12-02T15:24:00+00:00')],
        }, simultaneous=True)
        status, output, errors = self.report(fake)
        self.assertEqual(status, 1)
        self.assertEqual(output.splitlines(), [
            'us-west-2  c7a.4xlarge  running  launched 2026-12-02 10:24:00 EST',
            'us-east-2  g4dn.2xlarge  shutting-down  launched 2026-12-02 10:25:00 EST',
            '2 gate boxes not terminated in 2 regions',
        ])
        self.assertEqual(errors, '')
        self.assertNotRegex(output, r'i-[0-9a-f]+|\b[0-9]{12}\b')
        self.assertCountEqual(fake.calls, [describe_call('us-east-2'), describe_call('us-west-2')])

    def test_empty_regions_report_zero_and_exit_zero(self) -> None:
        fake = FakeAws({'us-east-2': [{'Reservations': []}], 'us-west-2': [{'Reservations': []}]})
        self.assertEqual(self.report(fake), (0, '0 gate boxes not terminated in 2 regions\n', ''))

    def test_timeout_reports_only_error_kind_and_keeps_other_region(self) -> None:
        fake = FakeAws({
            'us-east-2': [subprocess.TimeoutExpired('describe-instances ' + FAKE_INSTANCE, 27)],
            'us-west-2': [box_page('c7a.4xlarge', 'running', '2026-12-02T15:24:00Z')],
        })
        status, output, errors = self.report(fake)
        self.assertEqual(status, 2)
        self.assertEqual(output.splitlines(), [
            'us-west-2  c7a.4xlarge  running  launched 2026-12-02 10:24:00 EST',
            '1 gate boxes not terminated in 1 regions',
        ])
        self.assertEqual(errors, 'us-east-2: not read: TimeoutExpired\n')

    def test_reads_next_page_with_the_service_token(self) -> None:
        first = box_page('c7a.4xlarge', 'pending', '2026-12-02T15:30:00Z')
        first['NextToken'] = 'fixture-next-page'
        second = box_page('g4dn.2xlarge', 'stopped', '2026-12-02T15:29:00Z')
        second['NextToken'] = None
        fake = FakeAws({'us-east-2': [first, second]})
        status, output, errors = self.report(fake)
        self.assertEqual(status, 1)
        self.assertEqual(output.splitlines(), [
            'us-east-2  g4dn.2xlarge  stopped  launched 2026-12-02 10:29:00 EST',
            'us-east-2  c7a.4xlarge  pending  launched 2026-12-02 10:30:00 EST',
            '2 gate boxes not terminated in 1 regions',
        ])
        self.assertEqual(errors, '')
        self.assertEqual(fake.calls, [describe_call('us-east-2'),
                                      describe_call('us-east-2', '--next-token', 'fixture-next-page')])
