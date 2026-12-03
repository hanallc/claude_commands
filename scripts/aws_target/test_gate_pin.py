"""Tests for the per-run box type and region pin (List 931)."""
from __future__ import annotations

from collections.abc import Collection
from pathlib import Path
import tempfile
from typing import override
import unittest
from unittest import mock

from scripts.aws_target import config, run_cost
from scripts.aws_target.config import allowed_gate_types, default_gate_types
from scripts.aws_target.gate_pin import (BOX_TYPE_PIN, NO_PIN, REGION_PIN, GatePin, Pinned, command_pin, gate_pin,
                                         pin_refusal, read_pin_refusal, saved_pin)
from scripts.aws_target.run_cost import GateLaunchVariant
from scripts.build_targets import target_config
from scripts.lib import conf

DEPLOYED = (GateLaunchVariant('us-east-2', 'c7a.8xlarge', 'subnet-a', 'us-east-2a'),
            GateLaunchVariant('us-east-2', 'c7a.4xlarge', 'subnet-a', 'us-east-2a'),
            GateLaunchVariant('eu-south-2', 'c7a.8xlarge', 'subnet-b', 'eu-south-2a'))
REGIONS = ('us-east-2', 'eu-south-2', 'us-west-2')


class GatePinTest(unittest.TestCase):
    def test_command_words_give_the_pin_in_both_flag_forms(self) -> None:
        command = ('scripts/production/gate.py', '--affected', '--box-type', 'c7a.8xlarge', '--region=eu-south-2')
        self.assertEqual(command_pin(command), GatePin(Pinned('c7a.8xlarge'), Pinned('eu-south-2')))
        self.assertEqual(command_pin(('scripts/production/gate.py', '--affected')), NO_PIN)
        self.assertFalse(NO_PIN.pinned)

    def test_saved_fields_hold_only_the_pinned_values(self) -> None:
        pin = gate_pin('c7a.4xlarge', '')
        self.assertEqual(pin.fields(), {BOX_TYPE_PIN: 'c7a.4xlarge'})
        self.assertEqual(saved_pin({'mode': 'gate', **pin.fields()}), pin)
        self.assertEqual(gate_pin('', 'eu-south-2').fields(), {REGION_PIN: 'eu-south-2'})
        self.assertEqual(gate_pin('c7a.4xlarge', 'us-east-2').words(), '--box-type c7a.4xlarge --region us-east-2')

    def test_pin_keeps_only_matching_launch_rows(self) -> None:
        pin = gate_pin('c7a.8xlarge', 'eu-south-2')
        self.assertEqual([variant for variant in DEPLOYED if pin.admits(variant)], [DEPLOYED[2]])
        self.assertEqual([variant for variant in DEPLOYED if NO_PIN.admits(variant)], list(DEPLOYED))

    def test_refusal_names_the_value_that_no_deployed_row_allows(self) -> None:
        self.assertIsNone(pin_refusal(gate_pin('c7a.8xlarge', 'eu-south-2'), DEPLOYED, REGIONS))
        self.assertEqual(pin_refusal(gate_pin('', 'ap-south-1'), DEPLOYED, REGIONS),
                         '--region ap-south-1 is not in the cloud_gate regions (us-east-2, eu-south-2, us-west-2)')
        self.assertEqual(pin_refusal(gate_pin('m7a.8xlarge', ''), DEPLOYED, REGIONS),
                         '--box-type m7a.8xlarge is not a deployed gate type (c7a.8xlarge, c7a.4xlarge)')
        self.assertEqual(pin_refusal(gate_pin('c7a.4xlarge', 'eu-south-2'), DEPLOYED, REGIONS),
                         'No deployed gate subnet matches --box-type c7a.4xlarge --region eu-south-2')
        self.assertEqual(pin_refusal(gate_pin('', 'us-west-2'), DEPLOYED, REGIONS),
                         'No deployed gate subnet matches --region us-west-2')

    def test_a_pinned_run_takes_no_assignment_outside_aws(self) -> None:
        from pathlib import Path

        from scripts.production import gate
        from scripts.production.gate_modules import GateRefused

        pin = gate_pin('c7a.8xlarge', '')
        for target in ('natedev', gate.NO_GATE_ASSIGNMENT):
            with self.subTest(target=target), self.assertRaisesRegex(
                    GateRefused, '^gate.py --box-type c7a.8xlarge runs only on AWS, and the queue gave this run no AWS'):
                _ = gate.run_gate_suites(Path('/nonexistent'), target=target, pin=pin)

    def test_gate_flags_parse_into_the_pin(self) -> None:
        from scripts.production import gate

        import argparse

        args = gate.parse_gate_arguments(['--affected', '--box-type', 'c7a.4xlarge', '--region', 'eu-south-2'],
                                         argparse.ArgumentParser(), repo_default='.')
        self.assertEqual(gate_pin(args.box_type_pin, args.region_pin), GatePin(Pinned('c7a.4xlarge'), Pinned('eu-south-2')))


class GateTypeListTest(unittest.TestCase):
    """List 1051: a --box-type run can name a type that a normal run never takes."""
    root: Path = Path()
    account: Path = Path()
    gates: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.account = self.root / 'aws_target.conf'
        _ = self.account.write_text('region=us-east-2\n')
        self.gates = self.root / 'cloud_gate.conf'
        self.write_types('c7a.4xlarge m7a.4xlarge')

    def write_types(self, testing: str) -> None:
        _ = self.gates.write_text(f'instance_types.default=c7a.8xlarge m7a.8xlarge c7a.4xlarge\n'
                                  + f'instance_types.allowed_for_testing={testing}\n')

    def refusal(self, pin: GatePin) -> tuple[str | None, list[tuple[str, ...]]]:
        """Return the refusal and the types of each deployment read."""
        reads: list[tuple[str, ...]] = []

        def deployed(_directory: Path, types: tuple[str, ...], home: str, regions: Collection[str]
                     ) -> tuple[GateLaunchVariant, ...]:
            self.assertEqual(tuple(regions), (home,))
            reads.append(types)
            return tuple(GateLaunchVariant(home, size, 'subnet-a', 'us-east-2a') for size in types)

        with (mock.patch.object(config, 'account_settings_path', return_value=self.account),
              mock.patch.object(config, 'gate_regions', return_value=('us-east-2',)),
              mock.patch.object(conf, 'read_or_repository', return_value=conf.read(self.gates)),
              mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.root),
              mock.patch.object(run_cost, 'read_deployed_gate_variants', side_effect=deployed)):
            return read_pin_refusal(pin), reads

    def test_only_a_box_type_run_takes_a_type_allowed_for_testing(self) -> None:
        values = conf.read(self.gates)
        default = ('c7a.8xlarge', 'm7a.8xlarge', 'c7a.4xlarge')
        self.assertEqual(default_gate_types(values), default)
        self.assertEqual(allowed_gate_types(values), (*default, 'm7a.4xlarge'))
        self.assertEqual(NO_PIN.gate_types(values), default)
        self.assertEqual(gate_pin('', 'eu-south-2').gate_types(values), default)
        self.assertEqual(gate_pin('m7a.4xlarge', '').gate_types(values), (*default, 'm7a.4xlarge'))

    def test_the_hourly_price_read_covers_both_lists(self) -> None:
        from scripts.aws_target.aws_target import gate_sizes

        _ = self.gates.write_text(self.gates.read_text()
                                  + 'price_compare_instance_types=m7a.8xlarge r7a.8xlarge\ngpu_instance_types=g6.xlarge\n')
        self.assertEqual(gate_sizes(conf.read(self.gates)),
                         ('c7a.8xlarge', 'm7a.8xlarge', 'c7a.4xlarge', 'm7a.4xlarge', 'r7a.8xlarge', 'g6.xlarge'))

    def test_a_box_type_allowed_for_testing_passes_the_queue_check(self) -> None:
        self.assertEqual(self.refusal(gate_pin('m7a.4xlarge', '')),
                         (None, [('c7a.8xlarge', 'm7a.8xlarge', 'c7a.4xlarge', 'm7a.4xlarge')]))
        self.assertEqual(self.refusal(gate_pin('', 'us-east-2')), (None, [('c7a.8xlarge', 'm7a.8xlarge', 'c7a.4xlarge')]))

    def test_a_box_type_on_neither_list_is_refused_with_both_lists(self) -> None:
        self.assertEqual(self.refusal(gate_pin('g6.8xlarge', '')), (
            '--box-type g6.8xlarge is in neither cloud_gate instance_types.default (c7a.8xlarge m7a.8xlarge c7a.4xlarge)'
            + ' nor instance_types.allowed_for_testing (c7a.4xlarge m7a.4xlarge)', []))
        self.write_types('')
        self.assertEqual(self.refusal(gate_pin('m7a.4xlarge', '')), (
            '--box-type m7a.4xlarge is in neither cloud_gate instance_types.default (c7a.8xlarge m7a.8xlarge c7a.4xlarge)'
            + ' nor instance_types.allowed_for_testing (empty)', []))


if __name__ == '__main__':
    _ = unittest.main()
