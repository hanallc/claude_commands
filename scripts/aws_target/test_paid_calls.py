"""Tests for the daily S3 request count (List 947)."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from pathlib import Path
import subprocess
import tempfile
from typing import final
from unittest import mock
import unittest

from scripts.aws_target import paid_calls
from scripts.aws_target.aws_cli import AwsCli, aws_service_operation, execute_command

DAY = 1768521600  # 2026-01-16 00:00 UTC


@final
class PaidCallsTest(unittest.TestCase):
    def make_folder(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory())) / 's3'

    def test_each_paid_request_counts_in_its_utc_day_and_free_requests_do_not(self) -> None:
        folder = self.make_folder()
        for operation in ('put-object', 'get-object', 'list-objects-v2', 'delete-objects', 'abort-multipart-upload'):
            paid_calls.count_s3_request(operation, DAY + 60, folder)
        paid_calls.count_s3_request('get-object', DAY - 60, folder)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 3)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 15), folder), 1)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 14), folder), 0)

    def test_the_first_request_of_a_day_keeps_only_that_day_and_the_day_before(self) -> None:
        folder = self.make_folder()
        for at in (DAY - 2 * 86400, DAY - 86400, DAY):
            paid_calls.count_s3_request('get-object', at, folder)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ['2026-01-15.count', '2026-01-16.count'])

    def test_every_executor_counts_where_the_aws_command_runs(self) -> None:
        folder = self.make_folder()
        reply = subprocess.CompletedProcess[str]([], 0, '{}', '')

        def without_profile(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            # The admin and plan wrappers remove the profile before the command runs.
            command = [arguments[0], *arguments[3:]]
            return execute_command(command, capture_output=True, text=True, timeout=5, check=False)

        def fake(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments[5:7], ['s3api', 'get-object'])
            return reply
        with mock.patch.object(paid_calls, 'count_folder', return_value=folder), \
                mock.patch('scripts.aws_target.aws_cli.subprocess.run', return_value=reply), \
                mock.patch('scripts.aws_target.aws_cli.time.time', return_value=DAY + 60):
            _ = AwsCli('profile', 'us-east-2', 5, execute_command).call('get-object', service='s3api')
            _ = AwsCli('profile', 'us-east-2', 5, without_profile).call('put-object', service='s3api')
            _ = AwsCli('profile', 'us-east-2', 5, execute_command).call('describe-instances')
            _ = AwsCli('profile', 'us-east-2', 5, fake).call('get-object', service='s3api')
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 2)

    def test_the_service_and_operation_follow_the_global_options(self) -> None:
        self.assertEqual(aws_service_operation(['aws', '--profile', 'p', '--region', 'r', 's3api', 'get-object', '--bucket', 'b']),
                         ('s3api', 'get-object'))
        self.assertEqual(aws_service_operation(['aws', '--region', 'r', 's3api', 'put-object']), ('s3api', 'put-object'))
        self.assertIsNone(aws_service_operation(['git', 'status']))


if __name__ == '__main__':
    _ = unittest.main()
