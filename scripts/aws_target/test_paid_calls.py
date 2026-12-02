"""Tests for the daily S3 request count (List 947)."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
from typing import final, override
from unittest import mock
import unittest
from urllib.parse import parse_qs, urlsplit

from scripts.aws_target import paid_calls, retained
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_service_operation, execute_command

DAY = 1768521600  # 2026-01-16 00:00 UTC


def request_trace(operation: str, at: str) -> str:
    return (f'{at} - MainThread - botocore.hooks - DEBUG - Event request-created.s3.{operation}: '
            'calling handler <bound method UserAgentString.rebuild_and_replace_user_agent_handler of fixture>\n'
            f'{at} - MainThread - botocore.endpoint - DEBUG - Sending http request: fixture-private-header\n')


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

    def test_cleanup_runs_when_another_writer_already_appended_today(self) -> None:
        folder = self.make_folder()
        paid_calls.count_s3_request('get-object', DAY - 172800, folder)
        paid_calls.count_s3_request('get-object', DAY - 86400, folder)
        _ = (folder / '2026-01-16.count').write_bytes(b'\n')

        paid_calls.count_s3_request('get-object', DAY, folder)

        self.assertEqual(sorted(path.name for path in folder.iterdir()), ['2026-01-15.count', '2026-01-16.count'])
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 2)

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

        def child(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            operation = arguments[arguments.index('s3api') + 1] if 's3api' in arguments else ''
            if not operation:
                self.assertNotIn('--debug', arguments)
                return reply
            self.assertIn('--debug', arguments)
            self.assertEqual(options['env'], dict(os.environ, TZ='UTC'))
            name = ''.join(word.title() for word in operation.split('-'))
            return subprocess.CompletedProcess(arguments, 0, '{}', request_trace(name, '2026-01-16 00:01:00,000'))

        with mock.patch.object(paid_calls, 'count_folder', return_value=folder), \
                mock.patch('scripts.aws_target.aws_cli.subprocess.run', side_effect=child):
            _ = AwsCli('profile', 'us-east-2', 5, execute_command).call('get-object', service='s3api')
            _ = AwsCli('profile', 'us-east-2', 5, without_profile).call('put-object', service='s3api')
            _ = AwsCli('profile', 'us-east-2', 5, execute_command).call('describe-instances')
            _ = AwsCli('profile', 'us-east-2', 5, fake).call('get-object', service='s3api')
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 2)

    def test_s3_timeout_counts_attempts_by_utc_day_and_removes_the_trace(self) -> None:
        folder = self.make_folder()
        trace = (request_trace('GetObject', '2026-01-15 23:59:59,999')
                 + request_trace('GetObject', '2026-01-16 00:00:00,001'))
        error = subprocess.TimeoutExpired('get-object', 2, stderr=trace.encode())
        with (mock.patch.object(paid_calls, 'count_folder', return_value=folder),
              mock.patch('scripts.aws_target.aws_cli.subprocess.run', side_effect=error),
              self.assertRaises(subprocess.TimeoutExpired) as raised):
            _ = AwsCli('profile', 'us-east-2', 2).call('get-object', service='s3api')
        self.assertIs(raised.exception, error)
        self.assertIsNone(raised.exception.stderr)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 15), folder), 1)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 1)

    def test_retained_bucket_counts_the_cli_retry_and_each_list_page(self) -> None:
        if not shutil.which('aws'):
            self.skipTest('AWS CLI is unavailable')
        folder = self.make_folder()
        paths: list[str] = []
        deletes: list[bytes] = []

        class S3(BaseHTTPRequestHandler):
            def reply(self, status: int, body: bytes = b'') -> None:
                self.send_response(status)
                self.send_header('Content-Type', 'application/xml')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            def do_GET(self) -> None:
                paths.append(self.path)
                if len(paths) == 1:
                    self.reply(503, b'<Error><Code>SlowDown</Code><Message>Retry</Message></Error>')
                    return
                contents = b'<Contents><Key>first</Key></Contents><IsTruncated>true</IsTruncated>'
                cursor = b'<NextContinuationToken>page-two</NextContinuationToken>'
                if 'continuation-token' in parse_qs(urlsplit(self.path).query):
                    contents = b'<Contents><Key>second</Key></Contents><IsTruncated>false</IsTruncated>'
                    cursor = b''
                self.reply(200, b'<ListBucketResult>' + contents + cursor + b'</ListBucketResult>')

            def do_POST(self) -> None:
                deletes.append(self.rfile.read(int(self.headers['Content-Length'])))
                self.reply(200, b'<DeleteResult/>')

            def do_DELETE(self) -> None:
                deletes.append(self.path.encode())
                self.reply(204)

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        server = self.enterContext(HTTPServer(('127.0.0.1', 0), S3))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        credentials = folder.parent / 'credentials'
        _ = credentials.write_text('[fixture]\naws_access_key_id=fixture\naws_secret_access_key=fixture\n')
        with (mock.patch.object(paid_calls, 'count_folder', return_value=folder),
              mock.patch.dict(os.environ, {
                  'PATH': os.environ['PATH'], 'HOME': str(folder.parent), 'AWS_CONFIG_FILE': os.devnull,
                  'AWS_SHARED_CREDENTIALS_FILE': str(credentials), 'AWS_EC2_METADATA_DISABLED': 'true',
                  'AWS_MAX_ATTEMPTS': '2', 'AWS_RETRY_MODE': 'standard', 'AWS_PAGER': '',
                  'AWS_ENDPOINT_URL': f'http://127.0.0.1:{server.server_port}',
              }, clear=True)):
            api = AwsCli('fixture', 'us-east-2', 10)
            retained.delete(api, retained.Retained(buckets=frozenset({'fixture'})), wait_s=10)
            with self.assertRaises(AwsUnavailable):
                _ = api.call('list-objects-v2', service='s3api')
        self.assertEqual(len(paths), 3)
        self.assertEqual(paths[0], paths[1])
        self.assertNotIn('continuation-token', parse_qs(urlsplit(paths[0]).query))
        self.assertEqual(parse_qs(urlsplit(paths[2]).query)['continuation-token'], ['page-two'])
        payload, bucket = deletes
        self.assertIn(b'<Key>first</Key>', payload)
        self.assertIn(b'<Key>second</Key>', payload)
        self.assertEqual(bucket, b'/fixture')
        self.assertEqual(sum(path.stat().st_size for path in folder.glob('*.count')), 3)

    def test_the_service_and_operation_follow_the_global_options(self) -> None:
        self.assertEqual(aws_service_operation(['aws', '--profile', 'p', '--region', 'r', 's3api', 'get-object', '--bucket', 'b']),
                         ('s3api', 'get-object'))
        self.assertEqual(aws_service_operation(['aws', '--region', 'r', 's3api', 'put-object']), ('s3api', 'put-object'))
        self.assertIsNone(aws_service_operation(['git', 'status']))


if __name__ == '__main__':
    _ = unittest.main()
