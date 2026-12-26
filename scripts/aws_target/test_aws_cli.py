"""Test how the AWS CLI wrapper reports command failures."""
from __future__ import annotations

import os
import subprocess
import unittest
from unittest import mock

from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_error_code, execute_command


class AwsCliTests(unittest.TestCase):
    def test_only_launch_limits_ec2_attempts(self) -> None:
        inherited = {'AWS_MAX_ATTEMPTS': '5', 'AWS_PROFILE': 'inherited'}
        explicit = {'AWS_MAX_ATTEMPTS': '5', 'AWS_PROFILE': 'explicit'}
        with mock.patch.dict(os.environ, inherited, clear=True):
            for env in (None, explicit):
                original = dict(os.environ if env is None else env)
                for operation in ('run-instances', 'describe-instances'):
                    with self.subTest(env=env, operation=operation), mock.patch.object(subprocess, 'run') as run:
                        args = ['aws', 'ec2', operation]
                        _ = execute_command(args, capture_output=True, text=True, timeout=5, check=False, env=env)
                        expected = dict(original, AWS_MAX_ATTEMPTS='1') if operation == 'run-instances' else env
                        run.assert_called_once_with([*args, '--cli-error-format', 'legacy'], capture_output=True,
                                                    text=True, timeout=5, check=False, env=expected)
                        self.assertEqual(os.environ if env is None else env, original)

    def test_head_object_preserves_the_error_code_after_a_warning(self) -> None:
        warning = 'Warning: fixture\n'
        error = 'aws: [ERROR]: An error occurred (404) when calling the HeadObject operation: Not Found'
        execute = mock.Mock(return_value=subprocess.CompletedProcess([], 255, '', warning + error))
        api = AwsCli('fixture', 'us-east-2', 5, execute=execute)

        with self.assertRaises(AwsUnavailable) as raised:
            _ = api.call('head-object', '--bucket', 'fixture', '--key', 'object', service='s3api')

        self.assertEqual(aws_error_code(raised.exception, allow_status=True), '404')
        self.assertEqual(str(raised.exception).splitlines(), [error, warning.strip()])
