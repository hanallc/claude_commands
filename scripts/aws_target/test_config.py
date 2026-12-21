"""Check region configuration and deployment migration with private files."""
from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path
from unittest import TestCase, mock
import tempfile

from scripts.aws_target.config import (
    AwsOn, account_settings_path, cloud_gate_launch_switch, gate_deployment, gate_regions,
    gate_spot_policy, lane_spot_policy, trial_spot_policy,
)
from scripts.lib import conf


class AccountSettingsPathTests(TestCase):
    def test_uses_installed_file_with_conflicting_conf_dir(self) -> None:
        # SourceScanTests.test_config_readers_variables_and_tunable_literals rejects
        # reads of the removed override.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / 'home'
            with mock.patch.dict(os.environ, {
                'HOME': str(home),
                'CONF_DIR': str(root / 'checkout' / 'config'),
            }):
                self.assertEqual(account_settings_path(), home / '.claude/config/aws_target.conf')


class SpotPolicyTests(TestCase):
    def test_an_older_live_config_uses_the_checkout_spot_policy(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _ = (root / 'build_targets.conf').write_text(
                'enabled.claude-aws=on\nlanes.claude-aws.claude_commands=8\n')
            _ = (root / 'cloud_gate.conf').write_text('regions=us-east-2\n')
            with mock.patch.dict(os.environ), mock.patch.object(conf, 'directory', return_value=root):
                _ = os.environ.pop('CONF_DIR', None)
                self.assertEqual(cloud_gate_launch_switch(), AwsOn())
                values = conf.read(root / 'cloud_gate.conf')
                gate = gate_spot_policy(values)
                self.assertEqual(gate.cap, Decimal('0.80'))
                self.assertIn('c7a.8xlarge', gate.types)
                self.assertNotIn('g4dn.2xlarge', gate.types)
                trial = trial_spot_policy(values)
                self.assertEqual(trial.cap, Decimal('1.00'))
                self.assertIn('g4dn.2xlarge', trial.types)
                hana_gpu = lane_spot_policy('hana-gpu.hana.gpu_tests', values)
                self.assertEqual(hana_gpu.cap, Decimal('0.25'))
                self.assertEqual(hana_gpu.types, trial.types)
                hana_cpu = lane_spot_policy('hana-gpu.hana', values)
                self.assertEqual(hana_cpu.cap, Decimal('0.25'))
                self.assertEqual(hana_cpu.types, gate.types)

    def test_spot_policy_refuses_a_missing_key_in_a_fixture_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {'CONF_DIR': folder}):
            path = Path(folder) / 'cloud_gate.conf'
            settings = {
                'machines': 'c7a.8xlarge cpu 32',
                'test_machines': 'g4dn.2xlarge gpu 8',
                'cap.trial': '1.00',
            }
            for missing in settings:
                with self.subTest(key=missing):
                    _ = path.write_text(''.join(f'{key}={value}\n' for key, value in settings.items() if key != missing))
                    with self.assertRaisesRegex(conf.Unusable, f"{missing}='<missing>'"):
                        _ = trial_spot_policy(conf.read_or_repository('cloud_gate'))


class GateRegionTests(TestCase):
    def test_region_order_starts_at_home_without_repeated_entries(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'cloud_gate.conf'
            for value, home, valid in (
                ('us-east-2 us-west-2', 'us-east-2', True), ('us-east-2', 'us-east-2', True),
                ('us-west-2 us-east-2', 'us-east-2', False), ('us-east-2 us-east-2', 'us-east-2', False),
                ('us-east-2 us-east-1', 'us-east-2', True), ('us-east-2 us-west-2', 'us-west-2', False),
                ('us-west-2 us-east-2', 'us-west-2', True), ('eu-west-1 ap-south-1', 'eu-west-1', True),
                ('eu-west-1', 'eu-west-1', True), ('', 'us-east-2', False)):
                with self.subTest(value=value, home=home):
                    _ = path.write_text('regions=' + value + '\n')
                    if valid:
                        self.assertEqual(gate_regions(home, conf.read(path)), tuple(value.split()))
                    else:
                        with self.assertRaises(ValueError):
                            _ = gate_regions(home, conf.read(path))

    def test_old_deployment_migrates_once_and_preserves_shared_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'gate-deployment.json'
            old: dict[str, object] = {'region': 'us-east-2', 'image': 'ami-fixture', 'subnets': [], 'template': 'lt-fixture',
                   'version': '1', 'security_group': 'sg-fixture', 'bucket': 'fixture-bucket',
                   'revision': 'fixture-revision', 'artifact_prefix': 'artifacts/', 'deployment_id': 'fixture'}
            _ = path.write_text(json.dumps(old))
            migrated = gate_deployment(path, 'us-east-2')
            self.assertNotIn('image', migrated)
            self.assertEqual(migrated['bucket'], old['bucket'])
            self.assertEqual(migrated['regions'], [{key: old[key] for key in
                ('region', 'image', 'subnets', 'template', 'version', 'security_group')}])
            stamp = path.stat().st_mtime_ns
            self.assertEqual(gate_deployment(path, 'us-east-2'), migrated)
            self.assertEqual(path.stat().st_mtime_ns, stamp)
