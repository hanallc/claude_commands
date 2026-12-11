"""Test how the ledger counts paid Cost Explorer requests."""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from errno import EMFILE
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from typing import final, override
from unittest import mock
import unittest

from scripts.aws_target import aws_cli, aws_target, ledger
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_service_operation, execute_command
from scripts.aws_target.ledger_test_support import account_reply, install_cost_settings, override_fixture_settings

DAY = 1768521600  # 2026-01-16 00:00 UTC


@final
class PaidCallsTest(unittest.TestCase):
    def test_s3_copy_uses_the_supplied_cli_configuration(self) -> None:
        arguments = ['aws', '--profile', 'fixture', 's3', 'cp', 'source', 's3://fixture/object']
        env = {'AWS_CONFIG_FILE': '/fixture/aws-config', 'TZ': 'America/New_York'}
        expected = [*arguments, '--cli-error-format', 'legacy']
        result = subprocess.CompletedProcess(expected, 0, '', 'warning: fixture\n')
        with mock.patch.object(subprocess, 'run', return_value=result) as run:
            returned = execute_command(arguments, capture_output=True, text=True, timeout=5, check=True, env=env)
        self.assertEqual(returned, result)
        run.assert_called_once_with(expected, capture_output=True, text=True, timeout=5, check=True, env=env)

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

    def test_cost_explorer_stops_at_the_configured_retry_limit(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = folder / 'aws_target.conf'
        install_cost_settings(settings)
        at = DAY + 60
        failure = subprocess.CompletedProcess([], 255, '',
            'An error occurred (InternalError) when calling the GetCostAndUsage operation: try again')
        for retries in (0, 2):
            with self.subTest(retries=retries):
                override_fixture_settings(settings, f'cost_explorer_request_retries={retries}\ncost_explorer_read_usd=0.01')
                book = ledger.CostLedger(folder / str(retries))
                execute = mock.Mock(return_value=failure)
                api = AwsCli('fixture', 'us-east-2', 10, execute=execute)
                with (mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(book.directory / 'xdg')}),
                      mock.patch.object(ledger, 'send_read_failure_notice', return_value=True),
                      self.assertRaises(AwsUnavailable)):
                    book.probe_charges(settings, lambda: at,
                        lambda start, end, now, fee: aws_target.fetch_account_charges(api, start, end, now, fee))
                self.assertEqual(execute.call_count, 1 + retries)
                saved = book.read_snapshot()
                self.assertEqual(saved.cost_explorer_reads, [at] * (1 + retries))
                self.assertEqual(saved.cost_explorer_request_fees,
                                 [ledger.CostExplorerRequestFee(at, Decimal('0.01'))] * (1 + retries))

    def test_cost_explorer_waits_an_hour_after_the_request_and_retry_fail(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = folder / 'aws_target.conf'
        install_cost_settings(settings)
        override_fixture_settings(settings, 'price_refresh_seconds=3600\ncost_explorer_request_retries=1')
        at = DAY + 60
        now = at
        failure = subprocess.CompletedProcess([], 255, '',
            'An error occurred (InternalError) when calling the GetCostAndUsage operation: try again')
        execute = mock.Mock(return_value=failure)
        api = AwsCli('fixture', 'us-east-2', 10, execute=execute)
        directory = folder / 'state'
        account = aws_target.AccountRefresh(settings, directory, clock=lambda: now)
        book = ledger.CostLedger(directory)
        with (mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(folder / 'xdg')}),
              mock.patch.object(ledger, 'send_read_failure_notice', return_value=True)):
            with self.assertRaises(AwsUnavailable):
                _ = account.refresh_charges(api, now)
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(book.read_snapshot().cost_explorer_reads, [at, at])

            account = aws_target.AccountRefresh(settings, directory, clock=lambda: now)
            for elapsed in (60, 120, 3599):
                now = at + elapsed
                _ = account.refresh_charges(api, now)
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(book.read_snapshot().cost_explorer_reads, [at, at])

            now = at + 3600
            with self.assertRaises(AwsUnavailable):
                _ = account.refresh_charges(api, now)
        self.assertEqual(execute.call_count, 4)
        self.assertEqual(book.read_snapshot().cost_explorer_reads, [at, at, now, now])

    def test_the_service_and_operation_follow_the_global_options(self) -> None:
        self.assertEqual(aws_service_operation(['aws', '--profile', 'p', '--region', 'r', 's3api', 'get-object', '--bucket', 'b']),
                         ('s3api', 'get-object'))
        self.assertEqual(aws_service_operation(['aws', '--region', 'r', 's3api', 'put-object']), ('s3api', 'put-object'))
        self.assertIsNone(aws_service_operation(['git', 'status']))


if __name__ == '__main__':
    _ = unittest.main()
