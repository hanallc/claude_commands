"""Tests for the daily S3 request count (List 947)."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import redirect_stderr
from datetime import date
from decimal import Decimal
from errno import EMFILE
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from typing import BinaryIO, final, override
from unittest import mock
import unittest
from urllib.parse import parse_qs, urlsplit

from scripts.aws_target import aws_cli, aws_target, ledger, paid_calls
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_error_code, aws_service_operation, execute_command
from scripts.aws_target.ledger_test_support import account_reply, install_cost_settings, override_fixture_settings

DAY = 1768521600  # 2026-01-16 00:00 UTC


def request_trace(operation: str, at: str) -> str:
    return (f'{at} - MainThread - botocore.hooks - DEBUG - Event request-created.s3.{operation}: '
            'calling handler <bound method UserAgentString.rebuild_and_replace_user_agent_handler of fixture>\n'
            f'{at} - MainThread - botocore.endpoint - DEBUG - Sending http request: fixture-private-header\n')


def trace_command(trace: str, *, hang: bool = False, output: str = '{}', status: int = 0) -> list[str]:
    script = ('import os, sys, threading\n'
              'assert os.environ["TZ"] == "UTC" and "--debug" in sys.argv\n'
              'sys.stdout.write(sys.argv[2])\n'
              'sys.stderr.write(sys.argv[1])\n'
              'sys.stderr.flush()\n')
    if hang:
        script += 'threading.Event().wait()\n'
    script += 'sys.exit(int(sys.argv[3]))\n'
    return [sys.executable, '-c', script, trace, output, str(status)]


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

        def child(arguments: Sequence[str]) -> list[str]:
            operation = arguments[arguments.index('s3api') + 1]
            name = ''.join(word.title() for word in operation.split('-'))
            return trace_command(request_trace(name, '2026-01-16 00:01:00,000'))

        command_arguments = aws_cli.command_arguments
        with (mock.patch.object(paid_calls, 'count_folder', return_value=folder),
              mock.patch.object(aws_cli, 'command_arguments', side_effect=child),
              mock.patch.object(subprocess, 'run', return_value=reply) as run):
            _ = AwsCli('profile', 'us-east-2', 5, execute_command).call('get-object', service='s3api')
            _ = AwsCli('profile', 'us-east-2', 5, without_profile).call('put-object', service='s3api')
            _ = AwsCli('profile', 'us-east-2', 5, fake).call('get-object', service='s3api')
        run.assert_not_called()
        with mock.patch.object(subprocess, 'run', return_value=reply) as uncounted:
            _ = AwsCli('profile', 'us-east-2', 5, execute_command).call('describe-instances')
        uncounted.assert_called_once_with(command_arguments(
            ['aws', '--profile', 'profile', '--region', 'us-east-2', 'ec2', 'describe-instances', '--output', 'json']),
            capture_output=True, text=True, timeout=5, check=False, env=None)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 2)

    def test_s3_timeout_counts_attempts_by_utc_day_and_removes_the_trace(self) -> None:
        folder = self.make_folder()
        trace = (request_trace('GetObject', '2026-01-15 23:59:59,999')
                 + request_trace('GetObject', '2026-01-16 00:00:00,001'))
        with (mock.patch.object(paid_calls, 'count_folder', return_value=folder),
              mock.patch.object(aws_cli, 'command_arguments', return_value=trace_command(trace, hang=True)),
              self.assertRaises(subprocess.TimeoutExpired) as raised):
            _ = AwsCli('profile', 'us-east-2', 2).call('get-object', service='s3api')
        self.assertIsNone(raised.exception.stderr)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 15), folder), 1)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 1)

    def test_s3_copy_counts_multipart_sends_and_preserves_stderr(self) -> None:
        folder = self.make_folder()
        at = '2026-01-16 00:01:00,000'
        warnings = ('warning: Invalid Expires value\n'
                    f'{at} - MainThread - botocore.parsers - WARNING - Invalid Expires value\n')
        trace = (request_trace('CreateMultipartUpload', at)
                 + f'{at} - MainThread - botocore.auth - DEBUG - CanonicalRequest:\n'
                 + 'PUT\n/fixture\nx-amz-security-token:fixture-private-token\nUNSIGNED-PAYLOAD\n'
                 + warnings
                 + request_trace('UploadPart', at).replace('MainThread', 'ThreadPoolExecutor-0_1')
                 + request_trace('UploadPart', at).replace('MainThread', 'ThreadPoolExecutor-0_2')
                 + request_trace('CompleteMultipartUpload', at))
        argv = ['aws', 's3', 'cp', 'payload', 's3://fixture/key']
        with (mock.patch.object(paid_calls, 'count_folder', return_value=folder),
              mock.patch.object(aws_cli, 'command_arguments',
                                side_effect=[trace_command(trace), trace_command(trace, output='')])):
            result = execute_command(argv, capture_output=True, text=True, timeout=5, check=True)
            self.assertEqual((result.stdout, result.stderr), ('{}', warnings))
            with redirect_stderr(StringIO()) as stderr:
                displayed = execute_command(argv, capture_output=False, text=True, timeout=5, check=True)
            self.assertEqual(stderr.getvalue(), warnings)
            self.assertIsNone(displayed.stderr)
        self.assertEqual(paid_calls.s3_requests(date(2026, 1, 16), folder), 8)

    def test_s3_warning_stays_visible_and_preserves_the_legacy_error_code(self) -> None:
        at = '2026-01-16 00:01:00,000'
        warning = 'warning: Invalid Expires value\n'
        trace = request_trace('GetObject', at) + warning
        error = 'aws: [ERROR]: An error occurred (NoSuchKey) when calling the GetObject operation: missing'
        api = AwsCli('fixture', 'us-east-2', 5)
        with (mock.patch.object(paid_calls, 'count_folder', return_value=self.make_folder()),
              mock.patch.object(aws_cli, 'command_arguments',
                                side_effect=[trace_command(trace), trace_command(trace + error, status=1)])):
            with redirect_stderr(StringIO()) as stderr:
                self.assertEqual(api.call('get-object', service='s3api'), {})
            self.assertEqual(stderr.getvalue(), warning)
            with self.assertRaises(AwsUnavailable) as raised:
                _ = api.call('get-object', service='s3api')
        self.assertEqual(aws_error_code(raised.exception, first_attempt_of='GetObject'), 'NoSuchKey')
        self.assertEqual(str(raised.exception), f'{error}\n{warning.strip()}')

    def test_interrupt_preserves_the_s3_request_count_before_the_cli_exits(self) -> None:
        folder = self.make_folder()
        day = date(2026, 1, 16)
        trace = request_trace('ListObjectsV2', '2026-01-16 00:01:00,000')
        read_ready = select.select

        def interrupt_after_request(readers: list[BinaryIO], writers: list[BinaryIO],
                                    errors: list[BinaryIO], timeout: float
                                    ) -> tuple[list[BinaryIO], list[BinaryIO], list[BinaryIO]]:
            if paid_calls.s3_requests(day, folder):
                raise KeyboardInterrupt
            return read_ready(readers, writers, errors, timeout)

        with (mock.patch.object(paid_calls, 'count_folder', return_value=folder),
              mock.patch.object(aws_cli, 'command_arguments', return_value=trace_command(trace, hang=True)),
              mock.patch.object(select, 'select', side_effect=interrupt_after_request),
              self.assertRaises(KeyboardInterrupt)):
            _ = AwsCli('profile', 'us-east-2', 5).call('list-objects-v2', service='s3api')
        self.assertEqual(paid_calls.s3_requests(day, folder), 1)

    def test_a_count_folder_error_does_not_stop_a_running_s3_call(self) -> None:
        trace = request_trace('GetObject', '2026-01-16 00:01:00,000')
        with (mock.patch.object(paid_calls, 'count_folder', side_effect=RuntimeError('missing state root')),
              mock.patch.object(aws_cli, 'command_arguments', return_value=trace_command(trace)),
              redirect_stderr(StringIO()) as stderr):
            self.assertEqual(AwsCli('fixture', 'us-east-2', 5).call('get-object', service='s3api'), {})
        self.assertIn('cannot count the S3 request get-object', stderr.getvalue())

    def test_the_real_cli_counts_each_request_of_a_multipart_copy(self) -> None:
        if not shutil.which('aws'):
            self.skipTest('AWS CLI is unavailable')
        folder = self.make_folder()
        requests: list[str] = []

        class S3(BaseHTTPRequestHandler):
            def reply(self, body: bytes = b'') -> None:
                self.send_response(200)
                self.send_header('Content-Type', 'application/xml')
                self.send_header('ETag', '"fixture-etag"')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                _ = self.rfile.read(int(self.headers['Content-Length']))
                if 'uploads' in query:
                    requests.append('create')
                    self.reply(b'<InitiateMultipartUploadResult><UploadId>fixture</UploadId></InitiateMultipartUploadResult>')
                else:
                    requests.append('complete:' + query['uploadId'][0])
                    self.reply(b'<CompleteMultipartUploadResult><ETag>"fixture-etag"</ETag></CompleteMultipartUploadResult>')

            def do_PUT(self) -> None:
                query = parse_qs(urlsplit(self.path).query)
                _ = self.rfile.read(int(self.headers['Content-Length']))
                requests.append('part:' + query['partNumber'][0])
                self.reply()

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
        configuration = folder.parent / 'aws-config'
        original = ('[profile fixture]\ns3 =\n    preferred_transfer_client = crt\n'
                    + '    multipart_threshold = 5MB\n    multipart_chunksize = 5MB\n')
        _ = configuration.write_text(original)
        payload = folder.parent / 'payload'
        with payload.open('wb') as file:
            _ = file.truncate(6 * 1024**2)
        with (mock.patch.object(paid_calls, 'count_folder', return_value=folder),
              mock.patch.dict(os.environ, {
                  'PATH': os.environ['PATH'], 'AWS_CONFIG_FILE': str(configuration),
                  'AWS_SHARED_CREDENTIALS_FILE': str(credentials), 'AWS_EC2_METADATA_DISABLED': 'true',
                  'AWS_MAX_ATTEMPTS': '1', 'AWS_PAGER': '', 'AWS_REQUEST_CHECKSUM_CALCULATION': 'when_required',
                  'AWS_ENDPOINT_URL': f'http://127.0.0.1:{server.server_port}',
              }, clear=True)):
            _ = AwsCli('fixture', 'us-east-2', 10).call(
                'cp', str(payload), 's3://fixture/key', '--only-show-errors', service='s3')
        self.assertEqual(requests[0], 'create')
        self.assertCountEqual(requests[1:-1], ['part:1', 'part:2'])
        self.assertEqual(requests[-1], 'complete:fixture')
        self.assertEqual(sum(path.stat().st_size for path in folder.glob('*.count')), len(requests))
        self.assertEqual(configuration.read_text(), original)

    def test_s3_counts_the_cli_retry_and_each_list_page(self) -> None:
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
            objects = api.call('list-objects-v2', '--bucket', 'fixture', service='s3api')
            keys = [ledger.text(row, 'Key') for row in ledger.rows(objects, 'Contents')]
            self.assertEqual(keys, ['first', 'second'])
            _ = api.call('delete-objects', '--bucket', 'fixture', '--delete',
                         json.dumps({'Objects': [{'Key': key} for key in keys]}), service='s3api')
            _ = api.call('delete-bucket', '--bucket', 'fixture', service='s3api')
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

    def test_cost_explorer_reserves_the_retry_before_the_cli_sends_it(self) -> None:
        if not shutil.which('aws'):
            self.skipTest('AWS CLI is unavailable')
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = folder / 'aws_target.conf'
        install_cost_settings(settings)
        override_fixture_settings(settings, 'cost_explorer_read_usd=0.01')
        book = ledger.CostLedger(folder / 'state')
        requests: list[tuple[bytes, list[int]]] = []

        class CostExplorer(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                request = self.rfile.read(int(self.headers['Content-Length']))
                requests.append((request, book.read_snapshot().cost_explorer_reads))
                if len(requests) == 1:
                    status = 500
                    result: dict[str, object] = {'__type': 'InternalError', 'Message': 'Try again.'}
                else:
                    status = 200
                    result = {'ResultsByTime': [
                        {'TimePeriod': {'Start': '2026-01-15', 'End': '2026-01-16'}, 'Groups': [], 'Estimated': False},
                    ]}
                body = json.dumps(result).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/x-amz-json-1.1')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        server = self.enterContext(HTTPServer(('127.0.0.1', 0), CostExplorer))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        credentials = folder / 'credentials'
        _ = credentials.write_text('[fixture]\naws_access_key_id=fixture\naws_secret_access_key=fixture\n')
        at = DAY + 60
        with mock.patch.dict(os.environ, {
            'PATH': os.environ['PATH'], 'HOME': str(folder), 'XDG_STATE_HOME': str(folder / 'xdg'),
            'AWS_CONFIG_FILE': os.devnull, 'AWS_SHARED_CREDENTIALS_FILE': str(credentials),
            'AWS_EC2_METADATA_DISABLED': 'true', 'AWS_MAX_ATTEMPTS': '4', 'AWS_PAGER': '',
            'AWS_ENDPOINT_URL': f'http://127.0.0.1:{server.server_port}',
        }, clear=True):
            api = AwsCli('fixture', 'us-east-2', 10)
            book.probe_charges(settings, lambda: at,
                lambda start, end, now, fee: aws_target.fetch_account_charges(api, start, end, now, fee))
        (first, first_count), (retry, retry_count) = requests
        self.assertEqual(first, retry)
        self.assertEqual((first_count, retry_count), ([at], [at, at]))
        self.assertEqual(book.read_snapshot().cost_explorer_request_fees,
                         [ledger.CostExplorerRequestFee(at, Decimal('0.01'))] * 2)

    def test_cost_explorer_releases_the_reservation_if_the_cli_does_not_start(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = folder / 'aws_target.conf'
        install_cost_settings(settings)
        at = DAY + 60
        for path, failure, sent in (('refresh', FileNotFoundError, 0), ('probe', FileNotFoundError, 0),
                                    ('retry', FileNotFoundError, 1), ('next page', FileNotFoundError, 1),
                                    ('retry', OSError, 1), ('after launch', OSError, 1)):
            with self.subTest(path=path, failure=failure):
                override_fixture_settings(settings, f'cost_explorer_read_usd=0.01\npaid_calls.cost_explorer.daily_limit={sent + 1}')
                book = ledger.CostLedger(folder / f'{path}-{failure.__name__}')
                account = aws_target.AccountRefresh(settings, book.directory, clock=lambda: at)
                calls = 0

                def start_cli(arguments: Sequence[str], *, capture_output: bool, text: bool,
                              timeout: float, check: bool,
                              env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                    nonlocal calls
                    calls += 1
                    if path == 'retry' and calls == 1:
                        return subprocess.CompletedProcess(arguments, 255, '',
                            'An error occurred (InternalError) when calling the GetCostAndUsage operation: try again')
                    if path == 'next page' and calls == 1:
                        reply = {**account_reply(arguments), 'NextPageToken': 'next'}
                        return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
                    if path == 'after launch':
                        with (mock.patch.object(aws_cli, 'command_arguments', return_value=[sys.executable, '-c', 'pass']),
                              mock.patch.object(subprocess.Popen, 'communicate',
                                                side_effect=OSError(EMFILE, 'fixture read failed', 'aws'))):
                            return execute_command(arguments, capture_output=capture_output, text=text,
                                                   timeout=timeout, check=check, env=env)
                    if failure is OSError:
                        with mock.patch.object(os, 'pipe', side_effect=OSError(EMFILE, 'too many open files')):
                            return execute_command(arguments, capture_output=capture_output, text=text,
                                                   timeout=timeout, check=check, env=env)
                    return execute_command(arguments, capture_output=capture_output, text=text, timeout=timeout,
                                           check=check, env=dict(env or {}, PATH=str(folder)))

                api = AwsCli('fixture', 'us-east-2', 5, start_cli)
                with (mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as notice,
                      mock.patch.object(ledger, 'send_read_failure_notice', return_value=True),
                      mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(book.directory / 'xdg')})):
                    with self.assertRaises(ledger.ChargeReadError if path == 'next page' else failure):
                        if path == 'probe':
                            book.probe_charges(settings, lambda: at, lambda start, end, now, fee:
                                aws_target.fetch_account_charges(api, start, end, now, fee))
                        else:
                            _ = account.refresh_charges(api, at)
                    saved = book.read_snapshot()
                    self.assertEqual(saved.cost_explorer_reads, [at] * sent)
                    self.assertEqual(saved.cost_explorer_request_fees,
                                     [ledger.CostExplorerRequestFee(at, Decimal('0.01'))] * sent)
                    failure, = saved.charge_read_failures
                    self.assertEqual(failure.query_usd, Decimal('0.01') * sent)
                    self.assertEqual(saved.charge_read_limit_notices, {})
                    notice.assert_not_called()
                    retry = mock.Mock(return_value=())
                    book.probe_charges(settings, lambda: at + 1, retry)
                    retry.assert_called_once()
                    notice.assert_called_once()

    def test_the_service_and_operation_follow_the_global_options(self) -> None:
        self.assertEqual(aws_service_operation(['aws', '--profile', 'p', '--region', 'r', 's3api', 'get-object', '--bucket', 'b']),
                         ('s3api', 'get-object'))
        self.assertEqual(aws_service_operation(['aws', '--region', 'r', 's3api', 'put-object']), ('s3api', 'put-object'))
        self.assertIsNone(aws_service_operation(['git', 'status']))


if __name__ == '__main__':
    _ = unittest.main()
