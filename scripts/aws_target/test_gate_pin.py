"""Tests for the per-run box type and region pin (List 931)."""
from __future__ import annotations

import unittest

from scripts.aws_target.gate_pin import (BOX_TYPE_PIN, NO_PIN, REGION_PIN, GatePin, Pinned, command_pin, gate_pin,
                                         pin_refusal, saved_pin)
from scripts.aws_target.run_cost import GateLaunchVariant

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


if __name__ == '__main__':
    _ = unittest.main()
