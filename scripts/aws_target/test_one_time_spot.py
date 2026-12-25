"""Verify that every AWS launch uses a one-time Spot request that ends with its box."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from scripts.aws_target import cloud_gate, deploy, gpu_size_trial, ledger, remote
from scripts.aws_target.aws_cli import AwsCli
from scripts.aws_target.cloud_gate_test_support import FakeGateAws, fixture_pack
from scripts.aws_target.ledger_test_support import CostFixture


class OneTimeLaunchTests(CostFixture):
    def test_the_gate_template_uses_one_time_spot_requests(self) -> None:
        gate = ledger.mapping(remote.read_record(deploy.TEMPLATE)['Resources'])
        for name, resource in gate.items():
            data = ledger.mapping(ledger.mapping(resource).get('Properties', {})).get('LaunchTemplateData')
            if data is None:
                continue
            options = ledger.mapping(ledger.mapping(ledger.mapping(data)['InstanceMarketOptions'])['SpotOptions'])
            self.assertEqual((options['SpotInstanceType'], options['InstanceInterruptionBehavior']), ('one-time', 'terminate'), name)
        self.assertEqual(sorted(gate.keys() & {'Instance', 'LaunchTemplate', 'DataVolume'}), [])

    def test_gate_launches_keep_the_template_market_options(self) -> None:
        source = (Path(deploy.__file__).parent / 'cloud_gate.py').read_text()
        cap = '0.95'
        self.configure_targets(f'cap.claude-aws.claude_commands={cap}')
        self.configure_gate('machines=m7a.8xlarge cpu 32')
        now = int(datetime(2026, 1, 15, 1, tzinfo=UTC).timestamp())
        folder = self.root / 'attempt'
        folder.mkdir()
        _ = fixture_pack(self.state)
        request: dict[str, object] = {'style_commits': {'style': 'b' * 40}, 'attempt': folder.name, 'commit': 'commit', 'tree': 'tree',
            'mode': 'gate', 'origin': '/fixture', 'modules': [], 'named_modules': True,
            'expires': now + 1200, 'module_time_limit_s': 1800, 'source_key': ''}
        deployment: dict[str, object] = {'deployment_id': 'fixture', 'bucket': 'fixture-bucket',
            'revision': 'fixture-revision', 'regions': [{'region': 'fixture-region',
                'template': 'fixture-template', 'version': '1', 'security_group': 'fixture-group',
                'subnets': [{'id': 'fixture-a', 'zone': 'a'}, {'id': 'fixture-b', 'zone': 'b'}]}]}
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(now - 1,
            (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
        booking = ledger.gate_booking(cloud_gate.settings(), folder.name, now, now + 1200)
        self.assertIsInstance(book.reserve_gate(self.settings, booking), ledger.GateReserved)
        fake = FakeGateAws()
        fake.refusals = ['InsufficientInstanceCapacity', 'An error occurred (InternalFailure)']
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=fake),
            book, self.settings, folder / 'reservation', clock=lambda: now)
        self.assertEqual(worker.launch(folder, request, deployment), 'i-fixture')
        self.assertEqual(len(fake.launches), 3)
        for launch in fake.launches:
            options = ledger.mapping(ledger.mapping(launch['InstanceMarketOptions'])['SpotOptions'])
            self.assertEqual(options.get('SpotInstanceType'), 'one-time')
            self.assertEqual(options.get('InstanceInterruptionBehavior'), 'terminate')
            self.assertEqual(options.get('MaxPrice'), cap)
        self.assertNotIn('persistent', source)

    def test_gpu_size_trial_launches_one_time_spot_with_terminate(self) -> None:
        source = Path(gpu_size_trial.__file__).read_text()
        self.assertIn("'SpotInstanceType': 'one-time'", source)
        self.assertIn("'InstanceInterruptionBehavior': 'terminate'", source)
        self.assertNotIn("'persistent'", source)
