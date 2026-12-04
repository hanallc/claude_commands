"""Tests for the per-run box type and region pin (List 931)."""
from __future__ import annotations

from pathlib import Path
import tempfile
from typing import override
import unittest
from unittest import mock

from scripts.aws_target import config, run_cost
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
    """Gate pins use the types of the gate lane."""
    root: Path = Path()
    account: Path = Path()
    gates: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.account = self.root / 'aws_target.conf'
        _ = self.account.write_text('region=us-east-2\n')
        self.gates = self.root / 'cloud_gate.conf'
        self.write_types('m7a.4xlarge cpu 16')
        registry = self.root / 'build_targets.conf'
        _ = registry.write_text('needs.claude-aws.claude_commands=cpu\ncap.claude-aws.claude_commands=0.80\n')
        _ = self.enterContext(mock.patch.object(conf, 'read_or_repository', side_effect=self.read_config))

    def read_config(self, name: str) -> conf.ConfigRead:
        return conf.read(self.root / f'{name}.conf')

    def write_types(self, extra: str = '') -> None:
        cpu = 'c7a.8xlarge cpu 32, m7a.8xlarge cpu 32, c7a.4xlarge cpu 16'
        if extra:
            cpu += ', ' + extra
        _ = self.gates.write_text(f'machines={cpu}\ntest_machines=g6.2xlarge gpu 8\n')

    def refusal(self, pin: GatePin) -> tuple[str | None, list[tuple[str, ...]]]:
        """Return the refusal and the types of each deployment read."""
        reads: list[tuple[str, ...]] = []

        def deployed(_directory: Path, types: tuple[str, ...], _home: str) -> tuple[GateLaunchVariant, ...]:
            reads.append(types)
            return tuple(GateLaunchVariant('us-east-2', size, 'subnet-a', 'us-east-2a') for size in types)

        with (mock.patch.object(config, 'account_settings_path', return_value=self.account),
              mock.patch.object(config, 'gate_regions', return_value=('us-east-2',)),
              mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.root),
              mock.patch.object(run_cost, 'read_deployed_gate_variants', side_effect=deployed)):
            return read_pin_refusal(pin), reads

    def test_gate_accepts_any_type_of_the_needed_kind(self) -> None:
        values = conf.read(self.gates)
        types = ('c7a.8xlarge', 'm7a.8xlarge', 'c7a.4xlarge', 'm7a.4xlarge')
        self.assertEqual(NO_PIN.gate_types(values), types)
        self.assertEqual(self.refusal(gate_pin('m7a.4xlarge', '')), (None, [types]))
        self.assertEqual(self.refusal(gate_pin('', 'us-east-2')), (None, [types]))

    def test_the_hourly_price_read_covers_both_lists(self) -> None:
        from scripts.aws_target.aws_target import gate_sizes

        self.assertEqual(gate_sizes(conf.read(self.gates)),
                         ('c7a.8xlarge', 'm7a.8xlarge', 'c7a.4xlarge', 'm7a.4xlarge', 'g6.2xlarge'))

    def test_a_box_type_of_another_kind_is_refused(self) -> None:
        self.assertEqual(self.refusal(gate_pin('g6.2xlarge', '')), (
            '--box-type g6.2xlarge is not a configured gate type (c7a.8xlarge, m7a.8xlarge, c7a.4xlarge, m7a.4xlarge)', []))

    def test_an_off_box_type_is_refused_before_the_deployment_read(self) -> None:
        self.write_types('m7a.4xlarge cpu 16 off')
        self.assertEqual(self.refusal(gate_pin('m7a.4xlarge', '')),
                         ('--box-type m7a.4xlarge is off in cloud_gate.conf', []))
