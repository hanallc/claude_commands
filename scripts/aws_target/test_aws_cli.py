"""Test the AWS CLI adapter with a local executor."""

from collections.abc import Sequence
import json
import subprocess
import unittest

from scripts.aws_target.aws_cli import AwsCli, InstanceEvidence


class AwsCliTests(unittest.TestCase):
    def test_observe_reads_the_instance_state_and_generation(self) -> None:
        instance = 'i-0123456789abcdef0'
        launch_time = '2026-12-07T03:00:00Z'

        def execute(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments[5:], ['ec2', 'describe-instances', '--instance-ids', instance, '--output', 'json'])
            self.assertEqual(options['timeout'], 2)
            reply = {'Reservations': [{'Instances': [
                {'InstanceId': instance, 'State': {'Name': 'running'}, 'LaunchTime': launch_time},
            ]}]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        api = AwsCli('fixture', 'us-east-2', 1, execute=execute)
        self.assertEqual(api.observe(instance, 123, timeout_s=2),
                         InstanceEvidence(instance, f'{instance}:{launch_time}', 'running', 123))
