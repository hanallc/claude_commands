"""Tests for the AWS machine lists and live Spot offer order."""
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.aws_target import ledger, machines
from scripts.lib import conf


def machine_entries(types: Sequence[str], kind: str = 'cpu') -> str:
    """Write test types with their fixture vCPU counts."""
    def count(size: str) -> int:
        suffix = size.partition('.')[2]
        if suffix == 'large':
            return 2
        return 4 * int(suffix.removesuffix('xlarge') or '1')

    return ', '.join(f'{size} {kind} {count(size)}' for size in types)

class MachinesTests(unittest.TestCase):
    def config(self, text: str) -> conf.ConfigRead:
        path = Path(self.enterContext(TemporaryDirectory())) / 'cloud_gate.conf'
        _ = path.write_text(text)
        return conf.read(path)

    def test_specs_use_the_declared_kind_and_vcpus(self) -> None:
        config = self.config('machines=g6.2xlarge cpu 13, m7a.8xlarge cpu 28\n'
                             + 'test_machines=c7a.4xlarge gpu 10\n')
        self.assertEqual(machines.listed('cpu', config), ('g6.2xlarge', 'm7a.8xlarge'))
        self.assertEqual(machines.spec('c7a.4xlarge', config), machines.MachineSpec('gpu', 10, 'test_machines'))
        self.assertIsNone(machines.spec('unknown.xlarge', config))
        self.assertEqual(ledger.gate_vcpus('g6.2xlarge', config), 13)
        self.assertEqual(ledger.spot_quota_class('g6.2xlarge', config), ledger.SpotQuotaClass.STANDARD)
        self.assertEqual(ledger.spot_quota_class('c7a.4xlarge', config), ledger.SpotQuotaClass.G_AND_VT)
        self.assertEqual(ledger.gate_vcpus('unknown.xlarge', config), 0)
        grants: tuple[tuple[machines.MachineKind, machines.ListName,
                            machines.DeploymentGrant | machines.NoDeploymentGrant], ...] = (
            ('cpu', 'machines', machines.DeploymentGrant.STANDARD),
            ('cpu', 'test_machines', machines.DeploymentGrant.STANDARD),
            ('gpu', 'machines', machines.NoDeploymentGrant.NO_MATCH),
            ('gpu', 'test_machines', machines.DeploymentGrant.GPU),
        )
        for kind, list_name, grant in grants:
            with self.subTest(kind=kind, list_name=list_name):
                self.assertIs(machines.deployment_grant(kind, list_name), grant)

    def test_off_types_keep_their_specs_and_leave_the_launch_lists(self) -> None:
        config = self.config('machines=c7a.4xlarge cpu 16 off, m7a.4xlarge cpu 16\n'
                             + 'test_machines=g4dn.2xlarge gpu 8, g6.4xlarge gpu 16 off, g6.2xlarge gpu 8\n')
        self.assertEqual(tuple(machines.read_lists(config).items()), (
            ('c7a.4xlarge', machines.MachineSpec('cpu', 16, 'machines', enabled=False)),
            ('m7a.4xlarge', machines.MachineSpec('cpu', 16, 'machines')),
            ('g4dn.2xlarge', machines.MachineSpec('gpu', 8, 'test_machines')),
            ('g6.4xlarge', machines.MachineSpec('gpu', 16, 'test_machines', enabled=False)),
            ('g6.2xlarge', machines.MachineSpec('gpu', 8, 'test_machines')),
        ))
        self.assertEqual(machines.listed('cpu', config), ('m7a.4xlarge',))
        self.assertEqual(machines.listed('gpu', config, list_name='test_machines'), ('g4dn.2xlarge', 'g6.2xlarge'))
        for size, enabled in (('m7a.4xlarge', True), ('c7a.4xlarge', False), ('g6.4xlarge', False)):
            with self.subTest(size=size):
                machine = machines.spec(size, config)
                assert machine is not None
                self.assertIs(machine.enabled, enabled)
        self.assertEqual(ledger.gate_vcpus('g6.4xlarge', config), 16)
        self.assertEqual(ledger.spot_quota_class('g6.4xlarge', config), ledger.SpotQuotaClass.G_AND_VT)
        for list_name in ('machines', 'test_machines'):
            with self.subTest(list_name=list_name):
                rows = tuple((name, spec) for name, spec in machines.read_lists(config).items()
                             if spec.list_name == list_name)

                def capture(stem: str, key: str, value: str, words: str) -> str:
                    self.assertEqual((stem, key, words), ('cloud_gate', list_name, f'Save {list_name}'))
                    return value

                saved = machines.write_list(list_name, rows, publish=capture)
                other = 'test_machines' if list_name == 'machines' else 'machines'
                restored = machines.read_lists(self.config(f'{list_name}={saved}\n{other}=\n'))
                self.assertEqual(tuple(restored.items()), rows)

    def test_a_fourth_word_other_than_off_is_a_config_error(self) -> None:
        config = self.config('machines=c7a.4xlarge cpu 16\ntest_machines=g6.4xlarge gpu 16 on\n')
        with self.assertRaisesRegex(conf.Unusable, r'test_machines.*expected off'):
            _ = machines.listed('gpu', config)

    def test_refuses_bad_entries_and_duplicate_types(self) -> None:
        for bad in ('g6.2xlarge accelerator 8', 'g6.2xlarge gpu 0', 'g6.2xlarge gpu',
                    'm7a.8xlarge gpu 8', 'g6.2xlarge gpu 8, g6.2xlarge gpu 9'):
            with self.subTest(bad=bad):
                config = self.config(f'machines=m7a.8xlarge cpu 32\ntest_machines={bad}\n')
                with self.assertRaisesRegex(conf.Unusable, 'test_machines'):
                    _ = machines.listed('cpu', config)

    def test_live_prices_obey_each_cap_and_use_list_order_for_ties(self) -> None:
        config = self.config('machines=c7a.8xlarge cpu 32, m7a.8xlarge cpu 32\n'
                             + 'test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8\n')
        for kind, maximum, amounts, expected in (
                ('cpu', '0.80', ('0.80', '0.41'), ('m7a.8xlarge', 'c7a.8xlarge')),
                ('cpu', '0.25', ('0.26', '0.25'), ('m7a.8xlarge',)),
                ('gpu', '0.25', ('0.25', '0.25'), ('g4dn.2xlarge', 'g6.2xlarge')),
                ('gpu', '1.00', ('1.01', '1.02'), ())):
            with self.subTest(kind=kind, maximum=maximum):
                types = machines.listed(machines.machine_kind(kind), config)
                prices = [(name, Decimal(amount)) for name, amount in zip(types, amounts, strict=True)]
                offers = [*reversed(prices), ('unknown.xlarge', Decimal('0.01'))]
                ranked = machines.ranked_offers(offers, types, Decimal(maximum),
                                                instance_type=lambda row: row[0], price=lambda row: row[1])
                self.assertEqual(tuple(name for name, _ in ranked), expected)
