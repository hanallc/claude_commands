"""Test how the AWS CLI wrapper reports command failures."""
from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_error_code


class AwsCliTests(unittest.TestCase):
    def test_head_object_preserves_the_error_code_after_a_warning(self) -> None:
        warning = 'Warning: fixture\n'
        error = 'aws: [ERROR]: An error occurred (404) when calling the HeadObject operation: Not Found'
        execute = mock.Mock(return_value=subprocess.CompletedProcess([], 255, '', warning + error))
        api = AwsCli('fixture', 'us-east-2', 5, execute=execute)

        with self.assertRaises(AwsUnavailable) as raised:
            _ = api.call('head-object', '--bucket', 'fixture', '--key', 'object', service='s3api')

        self.assertEqual(aws_error_code(raised.exception, allow_status=True), '404')
        self.assertEqual(str(raised.exception).splitlines(), [error, warning.strip()])
