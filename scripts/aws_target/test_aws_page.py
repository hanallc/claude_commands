"""Check the published AWS table and quota case instructions."""

from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import unescape
from io import StringIO
import json
from pathlib import Path
import re
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from typing import BinaryIO, Literal, cast, override
import unittest
from unittest import mock

from scripts.alerts import aws_reads
from scripts.aws_target import (
    aws_page, aws_target, cloud_gate, config as aws_config, console_help, ledger, ledger_test_support, machines,
    plan_identity, quota_requests, run_cost, spot_table, teardown,
)
from scripts.aws_target import spend as aws_spend
from scripts.aws_target.daily_limit import OutsideDailyLimit
from scripts.aws_target.test_machines import machine_entries
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, StepJob
from scripts.lib import conf, conf_reads
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.production import duty_alert
from scripts.review_links.browser_test_support import Chrome, chrome_page_dom


def check_aws_page_in_browser(page: Path, query: str, checks: str, window_size: tuple[int, int]) -> None:
    probe = """<script>
(async () => {
  const result = document.createElement("p");
  result.id = "table-checks";
  document.body.appendChild(result);
  function check(condition, description) { if (!condition) throw new Error(description); }
  try {
""" + checks + """
    result.textContent = "passed";
  } catch (error) {
    result.textContent = String(error);
  }
})();
</script>"""
    _ = page.write_text(page.read_text().replace('</body>', probe + '</body>', 1))
    result = chrome_page_dom('google-chrome', page.as_uri() + query, window_size,
                             arguments=('--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND'))
    result.check_returncode()
    marker = re.search(r'<p id="table-checks">(.*?)</p>', result.stdout)
    assert marker is not None, 'The browser must finish the table checks.'
    assert unescape(marker[1]) == 'passed', unescape(marker[1])


class AwsPageQuotaHelpTests(ledger_test_support.CostFixture):
    def test_quota_help_is_closed_and_contains_the_ordered_steps_and_case_link(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
        section = page.read_text().split('<section class="card" id="prices-quotas">', 1)[1].split('</section>', 1)[0]
        details = re.search(r'<details id="quota-help">(.*?)</details>\s*$', section, flags=re.S)
        assert details is not None
        block = details[1]
        self.assertIn('<summary>How to open the quota cases in AWS</summary>', block)
        self.assertRegex(block, r'<ol><li>.*</li></ol>')
        steps = tuple(match[1] for match in re.finditer(r'<li>(.*?)</li>', block))
        self.assertEqual(tuple(unescape(re.sub(r'<[^>]+>', '', step)) for step in steps), console_help.QUOTA_CASE_STEPS)
        url = console_help.CASE_LIST_URL
        self.assertIn(f'<a href="{url}">{url}</a>', steps[2])
        self.assertEqual(block.count('<a href='), 1)
        self.assertEqual(re.findall(r'<p>(.*?)</p>', unescape(block)), [console_help.WRONG_ACCOUNT])

    def test_accounts_card_lists_each_account_and_marks_what_is_not_in_aws_yet(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
        section = page.read_text().split('<section class="card" id="accounts">', 1)[1].split('</section>', 1)[0]
        rows: list[tuple[str, str, str]] = re.findall(r'<tr><td>(.*?)</td><td>(.*?)</td><td>(.*?)</td></tr>', section)
        self.assertEqual([re.sub(r'<[^>]+>', '', row[0]).split()[0] for row in rows],
                         ['build-scaler', 'build-cost-reader', 'build-admin', 'aws-build-plan', 'GateRole', 'GateExpiryRole'])
        marked = [re.sub(r'<[^>]+>', '', row[0]).split()[0] for row in rows if 'class="later"' in ''.join(row)]
        self.assertEqual(marked, ['build-scaler', 'build-cost-reader'])

    def test_quota_help_uses_the_shared_words(self) -> None:
        with (mock.patch.object(console_help, 'QUOTA_CASE_STEPS', ('Open the test console.',)),
              mock.patch.object(console_help, 'WRONG_ACCOUNT', 'Choose the test account.')):
            self.assertEqual(aws_page.quota_help(), '<ol><li>Open the test console.</li></ol>'
                             + '\n<p>Choose the test account.</p>')

    def test_quota_request_uses_plain_labels_when_values_are_missing(self) -> None:
        applied = aws_page.AppliedQuotaUnavailable.NOT_MEASURED
        known = {'wanted': '32', 'age': 'age unknown'}
        for status, expected in (
            ('APPROVED', {'wanted': '—', 'request': '—', 'age': '—'}),
            ('IN_PROGRESS', {**known, 'request': 'open'}),
            ('FIXTURE_UNKNOWN', {**known, 'request': 'not measured', 'detail': 'status unknown'}),
        ):
            with self.subTest(status=status):
                request = quota_requests.quota_request(status, Decimal(32), None, None)
                self.assertEqual(aws_page.quota_request_columns(request, applied, 0), expected)
        reading = quota_requests.QuotaRequestReadFailed('fixture private diagnostic')
        self.assertEqual(aws_page.quota_request_columns(reading, applied, 0), {
            'wanted': '—', 'request': 'not measured', 'age': '—', 'detail': 'Quota request history read failed: other.',
            'note': 'Quota request history read failed: other.',
        })

    def test_saved_quota_history_failures_show_the_cause(self) -> None:
        applied = aws_page.AppliedQuotaUnavailable.NOT_MEASURED
        for reading, cause in (
            (quota_requests.QuotaRequestReadFailed('AccessDeniedException'),
             'missing permission (servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota)'),
            (quota_requests.QuotaRequestReadFailed('missing permission (servicequotas:GetServiceQuota)'),
             'missing permission (servicequotas:GetServiceQuota)'),
            (quota_requests.QuotaRequestReadFailed('no credentials'), 'no credentials'),
            (quota_requests.QuotaRequestReadFailed('timeout'), 'timeout'),
            (quota_requests.QuotaRequestsNotMeasured('The AWS plan key is missing.'), 'no credentials'),
            (quota_requests.QuotaRequestsNotMeasured('The quota request history deadline expired.'), 'timeout'),
        ):
            with self.subTest(reading=reading):
                columns = aws_page.quota_request_columns(reading, applied, 0)
                self.assertEqual(columns.get('detail'), f'Quota request history read failed: {cause}.')

    def test_a_key_that_does_not_open_is_not_shown_as_an_aws_refusal(self) -> None:
        applied = aws_page.AppliedQuotaUnavailable.NOT_MEASURED
        shown = 'natedev could not open the key for AWS.'
        for outcome in (
            OSError('fixture private diagnostic'),
            subprocess.TimeoutExpired('gpg', 10),
            subprocess.CompletedProcess[bytes](['gpg'], 2, b'', b'fixture private diagnostic'),
        ):
            with self.subTest(outcome=outcome):
                with (mock.patch.object(subprocess, 'run', side_effect=(outcome,)),
                      self.assertRaises(plan_identity.PlanIdentityRefused) as refused):
                    _ = plan_identity.decrypt_credential(b'fixture')
                reading = quota_requests.QuotaRequestsNotMeasured(str(refused.exception))
                columns = aws_page.quota_request_columns(reading, applied, 0)
                self.assertEqual((columns.get('detail'), columns.get('note')), (shown, shown))
                failure = aws_page.quota_history_failure(reading)
                assert failure is not None
                self.assertEqual(failure.notice_detail(), 'natedev could not open the key for AWS')
        denied = aws_page.quota_request_columns(quota_requests.QuotaRequestReadFailed('AccessDeniedException'), applied, 0)
        refusal = ('Quota request history read failed: missing permission '
                   + '(servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota).')
        self.assertEqual((denied.get('detail'), denied.get('note')), (refusal, refusal))

    def test_future_quota_request_dates_have_unknown_age(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        future = '2026-01-22T12:00:00Z'
        past = '2026-01-14T12:00:00Z'
        for created, updated in ((future, past), (None, future)):
            with self.subTest(created=created, updated=updated):
                request = quota_requests.quota_request('PENDING', Decimal(32), created, updated)
                self.assertEqual(aws_page.quota_request_age(request, now), 'age unknown')


class PageCostFixture(ledger_test_support.CostFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.costs({'spend_pace_days': '3', 'run_cost_days': '5', 'billed_hours_gap_max_ratio': '0.2'})
        self.configure_gate("""
regions=us-east-1
spot_candidate_regions=us-east-1
machines=m7a.8xlarge cpu 32, c7a.8xlarge cpu 32
test_machines=g6.2xlarge gpu 8
gate_wait_usd_per_minute=0
unmeasured_region_extra_seconds={}
# whole: 1..
lifetime_minutes=30
# whole: 1..
gpu_spot_quota_request_vcpus=32
""")


PUBLISH_AT = ledger_test_support.instant('2026-01-15T12:00:00Z')


def seed_publish_history(root: Path, settings: Path) -> Path:
    """Create a compact ledger and a launch index with old and recent rows."""
    old = PUBLISH_AT - 120 * 86400
    recent = PUBLISH_AT - 1800
    size, region = 'c7a.8xlarge', 'us-east-2'
    book = ledger.CostLedger(root / 'source')
    with book.transaction() as evidence:
        evidence.inventories.append(ledger.ResourceInventory(old, (), 'fixture', builder_removed=True))
        for attempt, at in (('old', old), ('recent', recent)):
            evidence.gate_reservations.append(ledger.GateReservation(attempt, at, at + 600, Decimal(1), Decimal(0),
                ledger.GateTerminated(at + 600, f'i-{attempt}'), instance_type=size, region=region))
    directory = root / 'compact'
    book.stage_gate_start(directory, settings, PUBLISH_AT)
    events = (
        {'time': old, 'attempt': 'old', 'result': 'launched'},
        {'time': recent, 'attempt': 'recent', 'result': 'launched'},
        {'time': recent + 600, 'attempt': 'recent', 'result': 'finished', 'gate_s': 540},
        {'time': recent + 900, 'attempt': 'refusal', 'result': 'refused', 'error_code': 'AuthFailure'},
        {'time': recent + 960, 'attempt': 'old', 'result': 'fallback', 'error_code': 'Blocked'},
    )
    for event in events:
        cloud_gate.append_launch(directory, {'mode': 'gate', 'region': region, 'instance_type': size, **event},
                                 gate_job=StepJob('test-all'))
    with ThreadPoolExecutor(max_workers=1) as worker:
        _ = worker.submit(ledger.GateSpendingReader(directory).read_pricing_launch_history).result()
    cloud_gate.save(directory / 'gate-deployment.json', {'regions': [
        {'region': region, 'subnets': [{'id': 'subnet-fixture', 'zone': region + 'a'}]},
    ]})
    ledger.write_spot_prices(directory, [ledger.RegionalSpotPrice(region, region + 'a', size, Decimal(1), PUBLISH_AT)])
    return directory


@contextmanager
def require_bounded_publish() -> Generator[None]:
    """Fail if a publisher scans the launch journal, launch index, or confirmed bookings."""
    with (mock.patch.object(ledger._GateBookingHistory, 'read',  # pyright: ignore[reportPrivateUsage]
                            side_effect=AssertionError('full confirmed booking history')),
          mock.patch.object(ledger._GateJournalIndex, 'history',  # pyright: ignore[reportPrivateUsage]
                            side_effect=AssertionError('full launch index')),
          mock.patch.object(ledger._JournalAppend, 'rows',  # pyright: ignore[reportPrivateUsage]
                            side_effect=AssertionError('full launch journal')),
          mock.patch.object(ledger._JournalRows, 'spans_from',  # pyright: ignore[reportPrivateUsage]
                            side_effect=AssertionError('all journal spans'))):
        yield


class AwsPageHistoryTests(PageCostFixture):
    def publish_data(self, directory: Path) -> aws_page.PageData:
        page = aws_page.publish(directory, PUBLISH_AT, self.root / 'page', settings_path=self.settings)
        raw = page.read_text().split('<script id="aws-prices-data" type="application/json">', 1)[1]
        return cast(aws_page.PageData, json.loads(raw.split('</script>', 1)[0]))

    def test_publish_shows_spend_while_runs_save_costs(self) -> None:
        self.configure_gate('spot_candidate_regions=us-east-2\n')
        start = PUBLISH_AT - 3600
        source = ledger.CostLedger(self.root / 'source')
        with source.transaction() as state:
            state.inventories.append(ledger.ResourceInventory(start, (), 'fixture', builder_removed=True))
            for attempt in ('first', 'second'):
                state.gate_reservations.append(ledger.GateReservation(
                    attempt, start, PUBLISH_AT + 600, Decimal(1), Decimal(0), ledger.GateRunning('i-' + attempt),
                    'c7a.8xlarge', region='us-east-2'))
            state.gate_reservations.append(ledger.GateReservation(
                'ended', start, start + 600, Decimal(1), Decimal(0), ledger.GateTerminated(start + 600, 'i-ended'),
                'c7a.8xlarge', region='us-east-2'))

        def today(directory: Path) -> tuple[str, int]:
            spend = self.publish_data(directory)['spend']
            self.assertEqual(spend['unavailable'], '')
            tile = spend['tiles'][0]
            readout = tile.get('readout')
            assert readout is not None
            return tile['usd'], readout['runs']

        reconcile = ledger.CostLedger.reconcile_gpu_closure_copies
        for mode in ('kept', 'full'):
            with self.subTest(mode=mode):
                directory = self.root / mode
                source.stage_gate_start(directory, self.settings, PUBLISH_AT)
                cloud_gate.append_launch(directory, {'attempt': 'ended', 'result': 'launched', 'time': start,
                    'mode': 'gate', 'instance_type': 'c7a.8xlarge', 'region': 'us-east-2'}, gate_job=StepJob('test-all'))
                if mode == 'kept':
                    day = PUBLISH_AT - PUBLISH_AT % 86400 - 2 * 86400
                    bill = ledger.ChargeRead('2026-01-13', PUBLISH_AT, day, day + 86400,
                                             Decimal(1), Decimal(0), Decimal(0), ())
                    ledger_test_support.write_settled_bill(directory, bill, self.settings)
                before = today(directory)
                attempts = iter(('first', 'second'))

                def save_costs(book: ledger.CostLedger, evidence: ledger.LedgerEvidence, now: int) -> bool:
                    # Only the full read already includes the ended booking at this point.
                    full = any(row.attempt == 'ended' for row in evidence.gate_reservations)
                    if full == (mode == 'full'):
                        attempt = next(attempts)
                        for name, result in (('new-' + attempt, 'launched'), (attempt, 'finished')):
                            cloud_gate.append_launch(directory, {'attempt': name, 'result': result,
                                'time': start + 600, 'mode': 'gate', 'instance_type': 'c7a.8xlarge',
                                'region': 'us-east-2'}, gate_job=StepJob('test-all'))
                        book.resolve_gate(attempt, ledger.GateTerminated(start + 600, 'i-' + attempt),
                                          settings_path=self.settings)
                    return reconcile(book, evidence, now)

                with mock.patch.object(ledger.CostLedger, 'reconcile_gpu_closure_copies', new=save_costs):
                    self.assertEqual(today(directory), before)
                amount, runs = today(directory)
                self.assertNotEqual(amount, before[0])
                # Two finished runs used 10 minutes each. The open run has 70 minutes at $1 per hour.
                machine = Decimal(2 * 10 + 70) / 60
                # Only the kept case carries the fixed charge from the settled bill.
                fixed = Decimal(1) if mode == 'kept' else Decimal(0)
                self.assertEqual(amount, f'${machine + fixed:.2f}')
                self.assertEqual(runs, before[1] + 1)

    def test_publish_reads_only_the_history_needed_by_the_page(self) -> None:
        self.configure_gate('spot_candidate_regions=us-east-2\n')
        directory = seed_publish_history(self.root, self.settings)
        with (require_bounded_publish(),
              mock.patch.object(aws_config, 'cloud_gate_launch_switch', return_value=aws_page.GATE_SWITCH_ON)):
            data = self.publish_data(directory)
        state = data['launch_state']
        assert state['kind'] == 'refused'
        self.assertEqual((state['code'], state['count']), ('AuthFailure', 1))
        self.assertEqual(data['spend']['unavailable'], '')

    def append_finished_run(self, directory: Path) -> None:
        for at, result in ((PUBLISH_AT - 3600, 'launched'), (PUBLISH_AT - 3000, 'finished')):
            cloud_gate.append_launch(directory, {'time': at, 'attempt': 'extra', 'result': result, 'mode': 'gate',
                                     'instance_type': 'c7a.8xlarge', 'region': 'us-east-2', 'gate_s': 540},
                                     gate_job=StepJob('test-all'))

    def test_publish_uses_saved_outcomes_and_opens_gate_configuration_once(self) -> None:
        self.configure_gate('spot_candidate_regions=us-east-2\n')
        directory = seed_publish_history(self.root, self.settings)
        self.append_finished_run(directory)
        opens: list[Path] = []
        outcome_opens: list[int] = []
        journal_path = ledger.CostLedger(directory).launch_history_path
        original_open = Path.open
        read_outcomes = ledger.GateLaunchHistory.page_run_rows

        def counted_open(path: Path, *args: object, **kwargs: object) -> object:
            opens.append(path)
            return cast(Callable[..., object], original_open)(path, *args, **kwargs)

        def counted_outcomes(history: ledger.GateLaunchHistory, since: float, end: float
                             ) -> tuple[list[tuple[float, Mapping[str, object]]], dict[str, Mapping[str, object]]]:
            before = opens.count(journal_path)
            rows = read_outcomes(history, since, end)
            outcome_opens.append(opens.count(journal_path) - before)
            return rows

        with (mock.patch.object(Path, 'open', autospec=True, side_effect=counted_open),
              mock.patch.object(ledger.GateLaunchHistory, 'page_run_rows', counted_outcomes),
              mock.patch.object(ledger.GateSpendingReader, 'read_page_launch_history', autospec=True,
                                side_effect=ledger.GateSpendingReader.read_page_launch_history) as read_journal,
              mock.patch.object(aws_config, 'cloud_gate_launch_switch', return_value=aws_page.GATE_SWITCH_ON)):
            data = self.publish_data(directory)
        read_journal.assert_called_once()
        self.assertEqual(outcome_opens, [0])
        self.assertEqual([path for path in opens if path.name == 'cloud_gate.conf'], [self.root / 'cloud_gate.conf'])
        self.assertEqual(data['spend']['unavailable'], '')
        sizes = data['spend'].get('machine_sizes')
        assert sizes is not None
        [size] = [row for row in sizes['rows'] if row['size'] == 'c7a.8xlarge']
        self.assertEqual(size['groups'][0]['runs'], 2)

    def test_next_publish_reads_new_outcomes_and_machine_settings(self) -> None:
        self.configure_gate('spot_candidate_regions=us-east-2\n')
        directory = seed_publish_history(self.root, self.settings)
        before = self.publish_data(directory)
        self.append_finished_run(directory)
        self.configure_gate('machines=m7a.8xlarge cpu 32, c7a.8xlarge cpu 16\n')
        after = self.publish_data(directory)
        for data, vcpus, runs in ((before, 32, 1), (after, 16, 2)):
            self.assertIn(f'c7a.8xlarge ({vcpus} vCPUs)', data['quotas'][0]['headers'])
            sizes = data['spend'].get('machine_sizes')
            assert sizes is not None
            [size] = [row for row in sizes['rows'] if row['size'] == 'c7a.8xlarge']
            self.assertEqual(size['groups'][0]['runs'], runs)

    @contextmanager
    def journal_offsets(self) -> Generator[list[int]]:
        offsets: list[int] = []
        journal_lines = ledger._journal_lines  # pyright: ignore[reportPrivateUsage]

        def record(stream: BinaryIO, start: int, end: int) -> Iterator[tuple[int, bytes]]:
            offsets.append(start)
            yield from journal_lines(stream, start, end)

        with mock.patch.object(ledger, '_journal_lines', record):
            yield offsets

    def finished_runs(self, data: aws_page.PageData) -> int:
        sizes = data['spend'].get('machine_sizes')
        assert sizes is not None
        [size] = [row for row in sizes['rows'] if row['size'] == 'c7a.8xlarge']
        return size['groups'][0]['runs']

    def test_publish_reads_only_the_appended_journal_rows(self) -> None:
        directory = seed_publish_history(self.root, self.settings)
        journal = ledger.CostLedger(directory).launch_history_path
        self.assertEqual(self.finished_runs(self.publish_data(directory)), 1)
        offset = journal.stat().st_size
        self.append_finished_run(directory)
        with self.journal_offsets() as offsets:
            self.assertEqual(self.finished_runs(self.publish_data(directory)), 2)
        self.assertEqual(offsets, [offset])
        with self.journal_offsets() as offsets, ThreadPoolExecutor(max_workers=1) as worker:
            data = worker.submit(self.publish_data, directory).result()
        self.assertEqual(self.finished_runs(data), 2)
        self.assertEqual(offsets, [])

    def test_publish_rebuilds_the_outcomes_after_a_journal_or_mark_change(self) -> None:
        for change in ('shorter', 'replacement', 'saved tail', 'index mark'):
            with self.subTest(change=change):
                directory = seed_publish_history(self.root / change, self.settings)
                journal = ledger.CostLedger(directory).launch_history_path
                self.assertEqual(self.finished_runs(self.publish_data(directory)), 1)
                original = journal.read_text()
                rewritten = original.replace('test-all', 'no-step!')
                if change == 'shorter':
                    _ = journal.write_text(rewritten.splitlines(keepends=True)[0])
                elif change == 'replacement':
                    write_text_atomic(journal, rewritten)
                elif change == 'saved tail':
                    _ = journal.write_text(rewritten.replace('Blocked', 'Changed'))
                    self.append_finished_run(directory)
                else:
                    with closing(sqlite3.connect(journal.with_suffix('.index.sqlite'))) as db, db:
                        db.execute('DELETE FROM report_outcomes WHERE position = -1').close()
                expected = int(change in ('saved tail', 'index mark'))
                with self.journal_offsets() as offsets:
                    self.assertEqual(self.finished_runs(self.publish_data(directory)), expected)
                self.assertEqual(offsets, [0])


class AwsImageStorageTests(PageCostFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(aws_reads, 'send_notice', return_value=True))
        _ = self.enterContext(mock.patch.object(aws_reads, '_live_state_directory', return_value=self.state))

    def test_cli_selects_the_notice_sender(self) -> None:
        for options, sender in (([], None), (['--notice-route=private'], None),
                                (['--notice-route=live'], aws_reads.send_notice)):
            with (self.subTest(options=options),
                  mock.patch.object(aws_page, 'publish_configured', return_value=0) as publish):
                _ = aws_page.main(['publish', '--quiet', *options])
            publish.assert_called_once_with(notice_sender=sender)

    def fixture_images(self, *, failing_regions: set[str] | None = None,
                       denied_snapshots: set[str] | None = None) -> tuple[int, AwsCli, list[tuple[str, ...]]]:
        now = ledger_test_support.instant('2026-02-02T12:00:00Z')
        if failing_regions is None:
            failing_regions = {'eu-west-1'}
        self.configure_gate('spot_candidate_regions=us-east-2 us-west-2 eu-west-1\n')
        (self.state / 'hana').mkdir()
        _ = (self.state / 'hana/image.json').write_text(json.dumps({'image': 'ami-hana-new'}))
        _ = (self.state / 'gate-deployment.json').write_text(json.dumps(
            {'regions': [{'region': 'us-west-2', 'cpu_image': 'ami-gate'}]}))
        rows = (
            ('us-east-2', 'hana-old', 'nixos-hana-old', '2026-01-31T10:00:00Z', 10),
            ('us-east-2', 'hana-new', 'nixos-hana-new', '2026-02-01T10:00:00Z', 8),
            ('us-west-2', 'gate', 'nixos-cpu-gate-new', '2026-01-30T09:00:00Z', 9),
        )
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(now, (
            ledger.PricedResource(teardown.cpu_snapshot_cost_name('us-west-2', 'nixos-cpu-gate-new'), Decimal('0.62')),
            ledger.PricedResource(teardown.hana_snapshot_cost_name('us-east-2', 'nixos-hana-old'), Decimal('0.28')),
        ), 'Private snapshot costs'))
        calls: list[tuple[str, ...]] = []

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            calls.append(tuple(arguments))
            profile, region, service, operation = arguments[2], arguments[4], arguments[5], arguments[6]
            self.assertEqual((profile, service), ('build-scaler', 'ec2'))
            options = tuple(arguments[7:-2])
            regional = [row for row in rows if row[0] == region]
            if operation == 'describe-images':
                if region == 'us-west-2' and 'Name=image-id,Values=ami-gate' in options:
                    self.assertEqual(options, ('--owners', 'self', '--filters', 'Name=image-id,Values=ami-gate'))
                else:
                    self.assertEqual(options, ('--owners', 'self', '--filters', 'Name=tag:Project,Values=fixture-build'))
                    if region in failing_regions:
                        return subprocess.CompletedProcess(arguments, 1, '', 'Private error')
                    if region == 'us-west-2':
                        regional = []
                reply = {'Images': [
                    {'Name': name, 'ImageId': 'ami-' + image, 'State': 'available', 'CreationDate': created,
                     'BlockDeviceMappings': [{'Ebs': {'SnapshotId': 'snap-' + image}}]}
                    for _, image, name, created, _ in regional]}
            else:
                self.assertEqual(operation, 'describe-snapshots')
                if denied_snapshots is not None and region in denied_snapshots:
                    return subprocess.CompletedProcess(arguments, 1, '',
                        'An error occurred (UnauthorizedOperation) when calling the DescribeSnapshots operation: '
                        + 'Fixture cannot perform ec2:DescribeSnapshots. Private diagnostic.')
                snapshots = sorted(('snap-' + row[1], row[4]) for row in regional)
                self.assertEqual(options, ('--owner-ids', 'self', '--snapshot-ids', *(name for name, _ in snapshots)))
                reply = {'Snapshots': [{'SnapshotId': name, 'State': 'completed', 'StorageTier': 'standard',
                                        'FullSnapshotSizeInBytes': size * 2**30}
                                       for name, size in snapshots]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        return now, AwsCli('build-scaler', 'us-east-2', 1, execute), calls

    def record_hana_removal(self) -> None:
        path = self.state / 'hana' / teardown.CREATED_HANA_IMAGE_REMOVALS / '000000000000-us-east-2.json'
        path.parent.mkdir()
        _ = path.write_text(json.dumps({'ami-hana-old': {
            'image': 'ami-hana-old', 'region': 'us-east-2', 'snapshots': ['snap-hana-old'],
            'name': 'nixos-hana-old', 'created': '2026-01-31T10:00:00Z',
        }}))

    def read_storage(self, now: int, api: AwsCli) -> aws_page.ImageStorageData:
        return aws_page.image_storage(self.state, now, ('us-east-2', 'us-west-2', 'eu-west-1'),
                                      conf.read(self.settings), api)

    def test_at_most_two_regions_are_read_at_once(self) -> None:
        now, api, _ = self.fixture_images()
        open_reads: list[str] = []
        most = 0
        third_read = threading.Event()

        def read(_api: AwsCli, scope: aws_page.ImageScope, *, tag: str, now: int) -> aws_page.RegionalImageRead:
            nonlocal most
            self.assertTrue(tag)
            open_reads.append(scope.region)
            most = max(most, len(open_reads))
            if len(open_reads) > 2:
                third_read.set()
            _ = third_read.wait(0.2)
            open_reads.remove(scope.region)
            return {'region': scope.region, 'read_at': now, 'images': [], 'error': ''}

        with mock.patch.object(aws_page, '_read_image_region', side_effect=read):
            _ = self.read_storage(now, api)
        self.assertLessEqual(most, 2)

    def test_publisher_reads_image_copies_and_uses_recorded_snapshot_prices(self) -> None:
        now, api, calls = self.fixture_images(failing_regions=set())
        self.record_hana_removal()

        def publish(at: int, *, force: bool = False) -> aws_page.ImageStorageData:
            page = aws_page.publish(self.state, at, self.root / 'page', settings_path=self.settings,
                                    image_api=api, force_image_read=force)
            raw = page.read_text().split('<script id="aws-prices-data" type="application/json">', 1)[1]
            data = cast(aws_page.PageData, json.loads(raw.split('</script>', 1)[0]))
            assert 'image_storage' in data
            return data['image_storage']

        data = publish(now)
        self.assertEqual(len(calls), 6)
        self.assertEqual(data['errors'], [])
        self.assertEqual(data['periods']['month'], ['2026-01-01', '2026-02-01'])
        self.assertEqual(data['periods']['week'], ['2026-01-26', '2026-02-02'])
        current, replaced, gate = data['rows']
        self.assertEqual([(row['region'], row['name'], row['size_gib'], row['replaced']) for row in data['rows']],
                         [('us-east-2', 'hana', '8', False), ('us-east-2', 'hana', '10', True),
                          ('us-west-2', 'claude_commands', '9', False)])
        self.assertEqual(current['costs']['month'], None)
        self.assertEqual(replaced['costs']['month'], [1, 2])
        self.assertEqual(gate['costs']['month'], [4, 4])
        self.assertEqual(data, publish(now + 1))
        self.assertEqual(len(calls), 6)
        updated = publish(now + 2, force=True)
        self.assertEqual(len(calls), 12)
        self.assertEqual(updated['last_read_at'], '2026-02-02T12:00:02+00:00')
        _ = (self.state / 'hana/image.json').write_text(json.dumps({'image': 'ami-hana-old'}))
        updated = publish(now + 3)
        self.assertEqual(len(calls), 18)
        self.assertFalse(any(row['replaced'] for row in updated['rows']))

    def test_hana_image_needs_a_removal_record_to_show_as_replaced(self) -> None:
        now, api, _ = self.fixture_images()
        self.assertFalse(any(row['replaced'] for row in self.read_storage(now, api)['rows']))
        self.record_hana_removal()
        marked, = [row for row in self.read_storage(now + 1, api)['rows'] if row['replaced']]
        self.assertEqual((marked['name'], marked['size_gib']), ('hana', '10'))

    def test_failed_cpu_removal_marks_a_copy_after_the_official_image_replaces_it(self) -> None:
        now, api, _ = self.fixture_images()
        region = 'us-west-2'
        manifest = self.state / 'gate-deployment.json'
        _ = manifest.write_text(json.dumps({'regions': [{'region': region, 'image': 'ami-official'}]}))
        saved = self.state / 'regional-images.json'
        _ = saved.write_text(json.dumps({'copy': {
            'region': region, 'image': 'ami-gate', 'name': 'nixos-cpu-gate-fixture',
            'cpu_gate': True, 'snapshots': ['snap-gate'],
        }}))
        self.assertFalse(any(row['replaced'] for row in self.read_storage(now, api)['rows']))

        def fail_removal(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(tuple(arguments[6:-2]), ('deregister-image', '--image-id', 'ami-gate'))
            return subprocess.CompletedProcess(arguments, 1, '', 'fixture refusal')

        admin = AwsCli('fixture', 'us-east-2', 1, fail_removal)
        scope = teardown.SupersededCpuImages(frozenset({(region, 'ami-official')}))
        approval = teardown.ImageRemovalList(frozenset(('nixos-cpu-gate-fixture',)))
        with self.assertRaisesRegex(AwsUnavailable, 'fixture refusal'):
            _ = teardown.remove_regional_images(admin, self.state, scope, approval)
        replaced, = [row for row in self.read_storage(now + 1, api)['rows'] if row['replaced']]
        self.assertEqual((replaced['region'], replaced['name']), (region, 'claude_commands'))
        _ = manifest.write_text(json.dumps({'regions': [{'region': region, 'cpu_image': 'ami-gate'}]}))
        self.assertFalse(any(row['replaced'] for row in self.read_storage(now + 2, api)['rows']))

    def test_failed_image_read_retries_only_that_region_and_keeps_other_expiry_times(self) -> None:
        failing = {'eu-west-1'}
        now, api, calls = self.fixture_images(failing_regions=failing)
        first = self.read_storage(now, api)
        self.assertEqual(first['errors'], [{'region': 'eu-west-1', 'text': 'Image storage read failed: other.'}])
        self.assertEqual(len(calls), 6)
        calls.clear()
        failed = self.read_storage(now + 1, api)
        self.assertEqual(failed['errors'], first['errors'])
        self.assertEqual([call[4] for call in calls], ['eu-west-1'])
        calls.clear()
        failing.clear()
        recovered = self.read_storage(now + 2, api)
        self.assertEqual(recovered['errors'], [])
        self.assertEqual(recovered['rows'], first['rows'])
        self.assertEqual([call[4] for call in calls], ['eu-west-1'])
        calls.clear()
        _ = self.read_storage(now + 86400, api)
        self.assertEqual(sorted(call[4] for call in calls), ['us-east-2'] * 2 + ['us-west-2'] * 3)

    def test_a_denied_snapshot_read_sends_one_notice_and_one_recovery(self) -> None:
        denied = {'us-east-2'}
        now, api, _ = self.fixture_images(failing_regions=set(), denied_snapshots=denied)
        page_folder = self.root / 'page'
        notices: list[tuple[str, str]] = []

        def send(key: str, message: str, _settings: conf.ConfigRead) -> aws_reads.NoticeResult:
            notices.append((key, message))
            return "sent"

        with mock.patch.object(aws_reads, 'send_notice', side_effect=send):
            page = aws_page.publish(self.state, now, page_folder, settings_path=self.settings, image_api=api,
                                    notice_sender=send).read_text()
            self.assertIn('Image storage read failed: missing permission (ec2:DescribeSnapshots).', page)
            self.assertNotIn('Private diagnostic', page)
            self.assertEqual(len(notices), 1)
            key, message = notices[0]
            self.assertEqual(message,
                'Image storage read in us-east-2 failed: missing permission (UnauthorizedOperation, ec2:DescribeSnapshots).')
            _ = aws_page.publish(self.state, now + 1, page_folder, settings_path=self.settings, image_api=api, notice_sender=send)
        self.assertEqual(len(notices), 1)

        # A new publisher uses the same saved outage.
        restarted = AwsCli(api.profile, api.region, api.timeout_s, api.execute)
        with mock.patch.object(aws_reads, 'send_notice', side_effect=send):
            _ = aws_page.publish(self.state, now + 2, self.root / 'restart', settings_path=self.settings, image_api=restarted,
                                 notice_sender=send)
            self.assertEqual(len(notices), 1)
            denied.clear()
            _ = aws_page.publish(self.state, now + 3, page_folder, settings_path=self.settings, image_api=restarted,
                                 notice_sender=send)
            _ = aws_page.publish(self.state, now + 4, page_folder, settings_path=self.settings, image_api=restarted,
                                 notice_sender=send)
        self.assertEqual(notices[1:], [(key + ':clear', 'Image storage read in us-east-2 works again.')])

    def test_default_publication_records_safe_failures_at_the_apparent_live_path(self) -> None:
        now, api, _ = self.fixture_images(failing_regions=set(), denied_snapshots={'us-east-2'})

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
                    env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            if arguments[4] == 'eu-west-1':
                raise ValueError('Private fixture text')
            return api.execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)

        with (mock.patch.object(aws_reads, 'send_notice', side_effect=AssertionError('Live sender called')) as send,
              mock.patch.object(duty_alert, 'configured', side_effect=AssertionError('Live duty read')) as route):
            _ = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings,
                                 image_api=AwsCli(api.profile, api.region, api.timeout_s, execute))
        send.assert_not_called()
        route.assert_not_called()
        saved = (self.state / aws_reads.STATE_NAME).read_text()
        self.assertNotIn('Private fixture text', saved)
        self.assertNotIn('Private diagnostic', saved)
        self.assertIn('missing permission (UnauthorizedOperation, ec2:DescribeSnapshots)', saved)
        self.assertIn('other (ValueError)', saved)
        state = ledger.mapping(cast(object, json.loads(saved)))
        self.assertEqual(state['notices'], {})

    def test_an_outage_in_all_eleven_regions_sends_one_notice_and_one_recovery(self) -> None:
        regions = ('us-east-2', 'us-west-2', 'eu-north-1', 'eu-south-2', 'us-east-1', 'us-west-1',
                   'eu-south-1', 'eu-west-1', 'eu-west-2', 'eu-west-3', 'eu-central-1')
        failing: set[str] = set(regions)
        now, api, _ = self.fixture_images(failing_regions=failing)
        self.configure_gate('spot_candidate_regions=' + ' '.join(regions))
        folder = self.root / 'page'
        notices: list[str] = []

        def send(_key: str, message: str, _settings: conf.ConfigRead) -> aws_reads.NoticeResult:
            with exclusive(folder / '.aws-page.lock', wait=False) as access:
                self.assertIs(access, LockResult.ACQUIRED)
            notices.append(message)
            return "sent"

        def publish(at: int, *, force: bool = False) -> None:
            _ = aws_page.publish(self.state, at, folder, settings_path=self.settings,
                                 image_api=api, force_image_read=force, notice_sender=send)

        with mock.patch.object(aws_reads, 'send_notice', side_effect=send):
            publish(now)
            publish(now + 1)
            self.assertEqual(len(notices), 1)
            failing.clear()
            publish(now + 2, force=True)
            self.assertEqual(len(notices), 1)
            publish(now + 3)
            publish(now + 4)

        failure, recovery = (notice.splitlines() for notice in notices)
        self.assertEqual(failure[0], '11 AWS page reads failed.')
        self.assertCountEqual(failure[1:], [f'Image storage read in {region} failed: other (AwsUnavailable).' for region in regions])
        self.assertEqual(recovery[0], '11 AWS page reads work again.')
        self.assertCountEqual(recovery[1:], [f'Image storage read in {region} works again.' for region in regions])

    def test_image_costs_use_the_same_cents_for_each_period(self) -> None:
        _, api, _ = self.fixture_images(failing_regions=set())
        now = ledger_test_support.instant('2026-02-28T12:00:00Z')
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(now, (
            ledger.PricedResource(teardown.hana_snapshot_cost_name('us-east-2', 'nixos-hana-new'), Decimal('0.12')),
            ledger.PricedResource(teardown.hana_snapshot_cost_name('us-east-2', 'nixos-hana-old'), Decimal('0.10')),
        ), 'Fixture snapshot prices'))
        storage = self.read_storage(now, api)
        daily, weekly, monthly, annual = (
            [sum(cents) for row in storage['rows'] if (cents := row['costs'][period]) is not None]
            for period in cast(tuple[aws_page.ImagePeriod, ...], ('day', 'week', 'month', 'year')))
        self.assertEqual(daily, [12, 10])
        self.assertEqual((weekly, monthly, annual), (daily, daily, daily))

    @unittest.skipUnless(shutil.which('google-chrome'), 'Chrome is required for the image table check')
    def test_image_storage_period_controls_show_totals_and_missing_prices(self) -> None:
        now, api, _ = self.fixture_images()
        page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings, image_api=api)
        proof = """
<script>
const card = document.getElementById("image-storage");
const cells = selector => [...card.querySelectorAll(selector)].map(cell => cell.textContent);
const monthly = cells("tfoot td").join() === "$0.05,$0.06" &&
  cells("thead th").join() === "Region,Name,Image,Size,Age,Cost Jan 2026,Cost Feb 2026";
const row = cells("tbody tr:first-child td").join();
card.querySelector('[data-period="year"]').click();
const annual = cells("tfoot td").join() === "$0.11" && cells("thead th").at(-1) === "Cost 2026";
const errors = card.querySelector("tbody tr:last-child").textContent.includes("Image storage read failed");
document.body.dataset.imageTest = String(monthly && annual && errors &&
  row === "us-east-2,US East (Ohio),hana,8 GiB,1 d,no price,no price" && !card.hidden);
</script>
"""
        _ = page.write_text(page.read_text().replace('</body>', proof + '</body>', 1))
        result = chrome_page_dom('google-chrome', page.as_uri(), (1920, 1080),
                                 arguments=('--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND'))
        result.check_returncode()
        self.assertIn('data-image-test="true"', result.stdout)

    @unittest.skipUnless(shutil.which('google-chrome'), 'Chrome is required for the image table check')
    def test_image_read_now_refreshes_the_table_and_keeps_the_period(self) -> None:
        now, api, _ = self.fixture_images()
        self.record_hana_removal()
        with mock.patch.dict(os.environ, {'USER_ZONE': 'America/New_York'}):
            page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings, image_api=api)
            _ = (self.state / 'hana/image.json').write_text(json.dumps({'image': 'ami-hana-old'}))
            refreshed = aws_page.publish(self.state, now + 120, self.root / 'new', settings_path=self.settings,
                                         image_api=api, force_image_read=True)
        browser = Chrome(self.root)
        self.addCleanup(browser.close)
        session = browser.session
        _ = browser.command('Network.enable', {}, session)
        _ = browser.command('Network.setBlockedURLs', {'urls': ['http://*', 'https://*']}, session)
        browser.navigate(page.as_uri())
        expression = r"""
(async refreshed => {
  const button = document.getElementById("image-read-now");
  const status = document.getElementById("image-read-status");
  const card = document.getElementById("image-storage");
  const stamp = card.querySelector("time");
  const require = (condition, reason) => { if (!condition) throw new Error(reason); };
  const click = () => new Promise(resolve => {
    const observer = new MutationObserver(() => {
      if (!button.disabled) { observer.disconnect(); resolve(); }
    });
    observer.observe(button, {attributes: true, attributeFilter: ["disabled"]});
    button.focus();
    button.click();
    require(button.disabled && button.textContent === "Reading", "The read must show its progress.");
    button.click();
  });
  const calls = [];
  let fail = true, partial = true;
  window.fetch = async (path, options) => {
    calls.push([path, options.method || "GET"]);
    if (options.method === "POST") {
      require(String(options.body) === "read_images=now", "The request must name the read action.");
      return fail ? Response.json({reason: "Fixture read failure"}, {status: 503}) : Response.json({state: "reading"}, {status: 202});
    }
    if (path === "/console/aws/image-read?status=1") {
      require(button.disabled && button.textContent === "Reading", "Keep Reading until publication.");
      if (!partial) return Response.json({state: "done", last_read_at: "2026-02-02T12:02:00Z"});
      require(card.querySelector(".replaced") && stamp.textContent === "Feb 02, 2026, 07:00 EST",
              "Keep the old rows and time while reading.");
      return Response.json({state: "failed", last_read_at: "2026-02-02T12:02:00Z", failed_regions: ["eu-west-1"]});
    }
    return new Response(refreshed);
  };
  require(stamp.textContent === "Feb 02, 2026, 07:00 EST", "Show the saved time in EST.");
  require(card.querySelector(".replaced"), "Show the saved replacement mark.");
  card.querySelector('[data-period="year"]').click();
  await click();
  require(status.textContent === "Fixture read failure", "Show the server error.");
  require(stamp.textContent === "Feb 02, 2026, 07:00 EST", "Keep the saved time on failure.");
  fail = false;
  await click();
  require(!status.hidden && status.textContent === "Read failed in eu-west-1.", "Name the failed region.");
  partial = false;
  await click();
  require(status.hidden && !button.disabled && button.textContent === "Read now", "Clear the error and enable Read now.");
  require(document.activeElement === button, "Keep focus on Read now.");
  require(stamp.textContent === "Feb 02, 2026, 07:02 EST", "Show the new read time.");
  require(!card.querySelector(".replaced"), "Show the new image rows.");
  require(card.querySelector('[data-period="year"]').getAttribute("aria-pressed") === "true", "Keep Year selected.");
  return calls;
})(""" + json.dumps(refreshed.read_text()) + ')'
        result = browser.command('Runtime.evaluate', {'expression': expression, 'awaitPromise': True,
                                                       'returnByValue': True}, session)
        self.assertNotIn('exceptionDetails', result, result)
        self.assertEqual(cast(dict[str, object], result['result'])['value'],
                         [['/console/aws/image-read', 'POST'], ['/console/aws/image-read', 'POST'],
                          ['/console/aws/image-read?status=1', 'GET'], [page.as_posix(), 'GET'],
                          ['/console/aws/image-read', 'POST'], ['/console/aws/image-read?status=1', 'GET'],
                          [page.as_posix(), 'GET']])


class AwsGpuQuotaSummaryTests(PageCostFixture):
    now: int = ledger_test_support.instant('2026-01-15T12:00:00Z')

    def test_snapshot_failure_marks_the_failed_read_and_leaves_later_reads_unmeasured(self) -> None:
        region = 'us-east-1'
        _ = (self.state / 'spot-prices.json').write_text(json.dumps({
            'prices': [], 'regions': [], 'failures': [{
                'region': region, 'at': self.now, 'read': 'Standard quota', 'error': 'AwsUnavailable',
                'reason': 'An error occurred (AccessDeniedException) when calling the GetServiceQuota operation: private',
            }],
        }))
        tables = spot_table.spot_tables(self.state, self.now, cloud_gate.settings(), settings_path=self.settings)
        reads: dict[str, str | None] = {}
        lines, status = aws_page.snapshot_notices(tables, {region}, reads)
        detail = 'missing permission (servicequotas:GetServiceQuota)'
        notice_detail = 'missing permission (AccessDeniedException, servicequotas:GetServiceQuota)'
        self.assertEqual(reads, {f'Spot price read in {region}': None, f'Standard quota read in {region}': notice_detail})
        self.assertEqual(status, {region: f'read failed: {detail}'})
        line, = lines
        self.assertIn(f'Standard quota read failed: {detail}.', line['text'])
        self.assertNotIn('private', line['text'])

    def quota_summary(self, applied: dict[str, str], history: dict[str, dict[str, str]]) -> aws_page.GpuQuotaSummary:
        _ = (self.state / 'spot-prices.json').write_text(json.dumps({
            'prices': [],
            'regions': [{'region': region, 'read_at': self.now, 'standard_vcpus': '64', 'gpu_vcpus': vcpus}
                        for region, vcpus in applied.items()],
            'quota_requests': [{'region': region, 'standard': {'state': 'no_request'}, 'gpu': reading}
                               for region, reading in history.items()],
        }))
        tables = spot_table.spot_tables(self.state, self.now, cloud_gate.settings(), settings_path=self.settings)
        return aws_page.quota_history_data(tables, self.now, {read.region for read in tables.regions})['gpu_summary']

    def test_summary_has_no_open_request_without_request_history(self) -> None:
        for history in (
            {},
            {'us-east-1': {'state': 'no_request'}},
            {'us-east-1': {'state': 'not_measured', 'reason': 'fixture'}},
            {'us-east-1': {'state': 'read_failed', 'reason': 'fixture'}},
        ):
            with self.subTest(history=history):
                self.assertEqual(self.quota_summary({'us-east-1': '32'}, history), {
                    'target_vcpus': 32,
                    'open_regions': [],
                })

    def test_summary_counts_each_open_request_in_the_quota_table(self) -> None:
        config = self.root / 'cloud_gate.conf'
        ledger_test_support.text_setting(config, 'regions', 'us-east-1 us-east-2')
        ledger_test_support.text_setting(config, 'spot_candidate_regions', 'us-east-1 eu-north-1')
        request = {'state': 'requested', 'status': 'PENDING', 'requested_vcpus': '32'}
        self.assertEqual(self.quota_summary(
            {'us-east-1': '32', 'eu-north-1': '8'},
            {'us-east-1': request, 'eu-north-1': request},
        ), {'target_vcpus': 32, 'open_regions': ['us-east-1', 'eu-north-1']})


class AwsPageLaunchStateTests(PageCostFixture):
    now: int = ledger_test_support.instant('2026-01-15T12:00:00Z')

    def published_launch_state(self, *events: Mapping[str, object],
                               default_attempt_ids: bool = True) -> dict[str, object]:
        rows = ({'instance_type': 'm7a.8xlarge', 'region': 'us-east-1', 'mode': 'gate',
                 **({'attempt': f'fixture-{index}'} if default_attempt_ids else {}),
                 **event} for index, event in enumerate(events))
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
        page = aws_page.publish(self.state, self.now, self.root / 'page', settings_path=self.settings)
        source = page.read_text()
        self.assertNotIn('private diagnostic', source)
        payload = source.split('<script id="aws-prices-data" type="application/json">', 1)[1].split('</script>', 1)[0]
        return ledger.mapping(ledger.mapping(cast(object, json.loads(payload)))['launch_state'])

    def test_account_refusals_count_from_the_last_good_launch(self) -> None:
        normal_codes = ('SpotMaxPriceTooLow', 'VcpuLimitExceeded', 'MaxSpotInstanceCountExceeded',
                        'InsufficientSpotCapacity', 'InsufficientInstanceCapacity')
        state = self.published_launch_state(
            {'time': self.now - 600, 'result': 'refused', 'error_code': 'Blocked'},
            {'time': self.now - 500, 'result': 'launched'},
            {'time': self.now - 240.25, 'result': 'refused', 'error_code': 'ExpiredToken'},
            {'time': self.now - 180, 'result': 'refused', 'error_code': 'Blocked', 'reason': 'private diagnostic'},
            *({'time': self.now - 120 + index, 'result': 'refused', 'error_code': code}
              for index, code in enumerate(normal_codes)),
            {'time': self.now - 10, 'result': 'finished'},
        )
        self.assertEqual(state, {'kind': 'refused', 'code': 'Blocked', 'reason': 'The account is blocked.',
                                 'first_at': self.now - 240.25, 'count': 2, 'last_good_at': self.now - 500,
                                 'latest_attempt_at': self.now - 116})

    def test_a_good_launch_clears_the_refusal_run(self) -> None:
        state = self.published_launch_state(
            {'time': self.now - 180, 'result': 'refused', 'error_code': 'InvalidClientTokenId'},
            {'time': self.now - 120, 'result': 'launched'},
            {'time': self.now - 60, 'result': 'refused', 'error_code': 'InsufficientSpotCapacity'},
        )
        self.assertEqual(state, {'kind': 'working', 'last_good_at': self.now - 120,
                                 'latest_attempt_at': self.now - 60})

    def test_other_refusals_replace_the_working_state_without_publishing_diagnostics(self) -> None:
        for code, shown in (({}, 'unknown code'), ({'error_code': 'fixture-private-id'}, 'unknown code'),
                            ({'error_code': 'UnauthorizedOperation'}, 'UnauthorizedOperation')):
            with self.subTest(code=code):
                state = self.published_launch_state(
                    {'time': self.now - 120, 'result': 'launched'},
                    {'time': self.now - 60, 'result': 'refused', 'reason': 'private diagnostic', **code})
                self.assertEqual((state['kind'], state['code']), ('refused', shown))
                self.assertEqual(state['reason'], 'The launch could not proceed.')
                self.assertNotIn('fixture-private-id', json.dumps(state))

    def test_prelaunch_credential_fallback_counts_and_local_fallback_does_not(self) -> None:
        state = self.published_launch_state(
            {'time': self.now - 120, 'result': 'launched'},
            {'time': self.now - 90, 'result': 'fallback', 'error_code': 'ExpiredToken', 'reason': 'private diagnostic'},
            {'time': self.now - 60, 'result': 'fallback', 'error_code': 'Spot'},
        )
        self.assertEqual((state['kind'], state['code'], state['count']), ('refused', 'ExpiredToken', 1))

    def test_fallback_after_launch_does_not_report_a_refusal(self) -> None:
        launched_at = self.now - 120
        state = self.published_launch_state(
            {'attempt': 'gate-a', 'time': launched_at, 'result': 'launched'},
            {'attempt': 'gate-a', 'time': self.now - 60, 'result': 'fallback', 'error_code': 'AccessDenied',
             'reason': 'GetObject failed: private diagnostic'},
        )
        self.assertEqual(state, {'kind': 'working', 'last_good_at': launched_at, 'latest_attempt_at': launched_at})

    def test_fallback_after_refusal_counts_only_the_gate_attempt(self) -> None:
        refused_at = self.now - 90
        refusal = {'attempt': 'gate-b', 'time': refused_at, 'result': 'refused',
                   'error_code': 'ServiceUnavailable'}
        fallback = {**refusal, 'time': self.now - 60, 'result': 'fallback'}
        for worker_rows in ((refusal,), (refusal, {**refusal, 'time': refused_at + 1})):
            with self.subTest(worker_rows=len(worker_rows)):
                state = self.published_launch_state(*worker_rows, fallback)
                self.assertEqual((state['kind'], state['code'], state['count']), ('refused', 'ServiceUnavailable', 1))
                self.assertEqual(state['latest_attempt_at'], worker_rows[-1]['time'])

    def test_fallback_without_attempt_id_keeps_the_good_launch(self) -> None:
        launched_at = self.now - 120
        for identity in ({}, {'attempt': ''}):
            with self.subTest(identity=identity):
                state = self.published_launch_state(
                    {'time': launched_at, 'result': 'launched', **identity},
                    {'time': self.now - 60, 'result': 'fallback', 'error_code': 'AccessDenied', **identity},
                    default_attempt_ids=False,
                )
                self.assertEqual(state, {'kind': 'working', 'last_good_at': launched_at,
                                         'latest_attempt_at': launched_at})

    def test_fallback_without_attempt_id_does_not_count_the_refusal_twice(self) -> None:
        refused_at = self.now - 120
        for identity in ({}, {'attempt': ''}):
            with self.subTest(identity=identity):
                refusal = {'time': refused_at, 'result': 'refused', 'error_code': 'ServiceUnavailable', **identity}
                state = self.published_launch_state(
                    refusal,
                    {**refusal, 'time': self.now - 60, 'result': 'fallback'},
                    default_attempt_ids=False,
                )
                self.assertEqual((state['kind'], state['count'], state['latest_attempt_at']),
                                 ('refused', 1, refused_at))

    def test_state_without_a_good_launch(self) -> None:
        self.assertEqual(self.published_launch_state(), {'kind': 'no-evidence'})
        state = self.published_launch_state(
            {'time': self.now - 60, 'result': 'refused', 'error_code': 'AuthFailure'})
        self.assertEqual(state, {'kind': 'refused', 'code': 'AuthFailure',
                                 'reason': 'AWS could not authenticate the launch credentials.',
                                 'first_at': self.now - 60, 'count': 1, 'latest_attempt_at': self.now - 60})

    def test_a_closed_gate_lane_shows_the_launch_alert_with_the_switch_on(self) -> None:
        self.configure_targets('enabled.claude-aws=on\nlanes.claude-aws.claude_commands=0')
        state = self.published_launch_state()
        self.assertEqual(state['kind'], 'off')
        self.assertEqual(state['reason'], 'lanes.claude-aws.claude_commands=0 in build_targets.conf')

    def test_publisher_settings_have_fixed_fixture_values(self) -> None:
        settings = conf.read(self.settings)
        self.assertEqual((settings.whole('spend_pace_days'), settings.whole('run_cost_days'),
                          settings.number('billed_hours_gap_max_ratio')), (3, 5, 0.2))
        self.assertEqual(conf.read('cloud_gate').words('spot_candidate_regions'), ('us-east-1',))

    def test_quiet_publish_reads_the_changed_gpu_types(self) -> None:
        from scripts.build_targets import target_config

        folder = self.root / 'page'
        _ = conf.path('aws_page').write_text(f'output_folder={folder}\n')
        leaf = folder / aws_page.PAGE_NAME
        size = 'g6.4xlarge'
        stamp = self.now
        read_log = self.root / 'page-config-reads.log'
        reading = {'region': 'us-east-1', 'read_at': stamp, 'standard_vcpus': '64', 'gpu_vcpus': '32'}
        price = {'region': 'us-east-1', 'zone': 'us-east-1a', 'instance_type': 'g6.2xlarge',
                 'usd_per_hour': '0.16', 'read_at': stamp}
        snapshot = self.state / 'spot-prices.json'
        _ = snapshot.write_text(json.dumps({'regions': [reading], 'prices': [price]}))
        output = StringIO()

        def read_images(operation: str, *args: str, service: str = 'ec2') -> dict[str, object]:
            self.assertEqual((service, operation), ('ec2', 'describe-images'))
            self.assertEqual(args, ('--owners', 'self', '--filters', 'Name=tag:Project,Values=fixture-build'))
            return {'Images': []}

        with (redirect_stdout(output),
              mock.patch.object(time, 'time', return_value=stamp),
              mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state),
              mock.patch.object(AwsCli, 'call', side_effect=AssertionError('The page must use saved readings'))):
            with mock.patch.object(AwsCli, 'call', side_effect=read_images) as image_read:
                self.assertEqual(aws_page.main(['publish', '--quiet']), 0)
            image_read.assert_called_once()
            self.assertNotIn(size, leaf.read_text())
            self.configure_gate(f'test_machines=g6.2xlarge gpu 8, {size} gpu 16')
            with conf_reads.record_reads(read_log):
                self.assertEqual(aws_page.main(['publish', '--quiet']), 0)
            self.assertIn(size, leaf.read_text())
            tables = spot_table.spot_tables(self.state, stamp, cloud_gate.settings(), settings_path=self.settings)
            self.assertEqual(tables.prices[1].rows, (('us-east-1', '0.1600', 'price not read yet'),))
            self.assertEqual(tables.prices[1].not_sold, frozenset())
            self.assertTrue('price not read yet' in leaf.read_text())
            for requested, other_offer, expected, marked in (
                (('g6.2xlarge',), True, 'price not read yet', False),
                (('g6.2xlarge', size), False, spot_table.NOT_SOLD, True),
            ):
                with self.subTest(requested=requested, other_offer=other_offer):
                    if other_offer:
                        other = {**price, 'region': 'us-east-2', 'zone': 'us-east-2a', 'instance_type': size}
                        _ = snapshot.write_text(json.dumps({
                            'regions': [{**reading, 'requested_types': list(requested)}], 'prices': [price, other],
                        }))
                    else:
                        def read_aws(operation: str, *args: str, service: str = 'ec2') -> dict[str, object]:
                            if operation == 'describe-spot-price-history':
                                self.assertEqual(service, 'ec2')
                                self.assertEqual(tuple(item for item in args if item.startswith('g6.')), requested)
                                return {'SpotPriceHistory': [{
                                    'AvailabilityZone': price['zone'], 'InstanceType': price['instance_type'],
                                    'SpotPrice': price['usd_per_hour'],
                                    'Timestamp': datetime.fromtimestamp(stamp, UTC).isoformat(),
                                }]}
                            self.assertEqual(operation, 'get-service-quota')
                            self.assertEqual(service, 'service-quotas')
                            return {'Quota': {'Value': 32}}

                        with (mock.patch.object(AwsCli, 'call', side_effect=read_aws),
                              mock.patch.object(aws_target, 'read_snapshot_quota_requests', return_value=())):
                            self.assertEqual(aws_target.snapshot(self.settings, self.state, clock=lambda: stamp), 0)
                    gpu_prices = spot_table.spot_tables(self.state, stamp, cloud_gate.settings(),
                        settings_path=self.settings).prices[1]
                    self.assertEqual(gpu_prices.rows, (('us-east-1', '0.1600', expected),))
                    self.assertEqual(gpu_prices.not_sold, frozenset({(0, 2)}) if marked else frozenset())
        registry = conf.repository_root() / 'config/live_settings.conf'
        readers = conf.read(registry).words('readers')
        page_stems = {pair.removesuffix(':aws-page') for pair in readers if pair.endswith(':aws-page')}
        self.assertEqual(set(read_log.read_text().splitlines()) - page_stems, set())
        self.assertEqual(output.getvalue(), '')


class AwsPageSpendCardTests(unittest.TestCase):
    """nate's List 1023 picture 58b35fc5f5fd: each card splits the cost inside the daily limit and names the rest."""

    def spend_with_finished_runs(self, today: ledger.DailySpend, costs: tuple[str, ...],
                                 *past: ledger.DailySpend) -> aws_spend.Spend:
        start = ledger_test_support.instant(today.day + 'T00:01:00Z')
        charges = tuple(ledger.ChargedInterval(start, start + 300, Decimal(cost), f'gate:{index}', 'instance')
                        for index, cost in enumerate(costs))
        return aws_spend.Spend((replace(today, intervals=charges), *past), Decimal(10), Decimal(400),
                               finished_gate_sources=frozenset(charge.source for charge in charges))

    def test_today_splits_used_fixed_and_booked_and_keeps_the_outside_line_at_zero(self) -> None:
        day = ledger.DailySpend('2026-11-30', 'estimate', (ledger.SpendGroupCost('compute', Decimal(2)),), 4,
                                parts=ledger.SpendParts(Decimal('1.5'), Decimal('.2'), Decimal('.25')))
        tile = aws_page.day_tile('Today', '2026-11-30', aws_spend.Spend((day,), Decimal(10), Decimal(400)))
        self.assertEqual((tile['usd'], tile.get('inside'), tile.get('outside')),
                         ('$2.25', 'inside the daily limit', {'usd': '$0.00', 'label': 'outside the daily limit'}))
        self.assertEqual([(row['label'], row['usd'], row['kind']) for row in tile.get('breakdown', [])], [
            ('Used', '$1.50', ''), ('Fixed', '$0.50', ''), ('Hana storage', '$0.20', 'sub'),
            ('Booked rest of running machines', '$0.25', ''), ('Total', '$2.25', 'total')])
        self.assertEqual(tile['note'], 'UTC 2026-11-30, estimate of the $10.00 daily limit. 4 runs.')
        self.assertNotIn('title', tile)
        self.assertEqual(tile.get('period'), '2026-11-30')
        small = replace(day, groups=(ledger.SpendGroupCost('compute', Decimal('.008')),), runs=1,
                        parts=ledger.SpendParts(Decimal('.004')))
        split = replace(day, groups=(ledger.SpendGroupCost('compute', Decimal('45.408')),), runs=3,
                        parts=ledger.SpendParts(Decimal('45.408')),
                        outside_daily_limit=ledger.OutsideDailyLimitSpend(1, Decimal('1.884')))
        for row, costs, inside, outside, total, per_run in (
                (day, ('.25', '.50', '.75'), '$2.25', '$0.00', '$2.25', '$0.500'),
                (small, ('.004',), '$0.00', '$0.00', '$0.00', '$0.004'),
                (split, ('21', '22.524', '1.884'), '$43.52', '$1.88', '$45.40', '$15.136')):
            with self.subTest(total=total):
                shown = aws_page.day_tile('Today', row.day, self.spend_with_finished_runs(row, costs))
                self.assertEqual(shown['usd'], inside)
                self.assertEqual(shown.get('outside'), {'usd': outside, 'label': 'outside the daily limit'})
                outside_runs = row.outside_daily_limit.runs
                self.assertEqual(shown.get('readout'), {
                    'kind': 'day', 'inside_runs': row.runs - outside_runs, 'outside_runs': outside_runs,
                    'runs': row.runs, 'total_usd': total, 'per_run': per_run,
                })

    def test_outside_runs_count_machine_time_only_and_keep_nate_words(self) -> None:
        day = ledger.DailySpend('2026-11-30', 'estimate', (ledger.SpendGroupCost('compute', Decimal(2)),), 4,
                                outside_daily_limit=ledger.OutsideDailyLimitSpend(
                                    2, Decimal('1.25'), ('run the ten box trials', 'compare the box types')),
                                parts=ledger.SpendParts(Decimal('1.5'), booked_outside=Decimal('.5')))
        tile = aws_page.day_tile('Today', '2026-11-30', self.spend_with_finished_runs(day, ('.10', '.15', '1.25')))
        self.assertEqual((tile['usd'], tile.get('outside')),
                         ('$0.75', {'usd': '$1.75', 'label': 'outside the daily limit'}))
        self.assertEqual([row['usd'] for row in tile.get('breakdown', [])], ['$0.25', '$0.50', '$0.00', '$0.00', '$0.75'])
        self.assertEqual(tile['note'], 'UTC 2026-11-30, estimate of the $10.00 daily limit. 2 runs inside the limit,'
                                       + ' 2 outside.')
        self.assertEqual(tile.get('title'), 'Outside the daily limit: run the ten box trials; compare the box types')
        self.assertEqual(tile.get('readout'), {'kind': 'day', 'inside_runs': 2, 'outside_runs': 2,
                                           'runs': 4, 'total_usd': '$2.50', 'per_run': '$0.500'})

    def test_yesterday_shows_the_bill_so_far_and_the_highest_limit_of_that_day(self) -> None:
        day = ledger.DailySpend('2026-11-30', 'estimated from the newest bill',
                                (ledger.SpendGroupCost('compute', Decimal('64.65')),), 967,
                                parts=ledger.SpendParts(Decimal(60)),
                                bill_so_far=ledger.BillSoFar(Decimal('37.62'), Decimal('35.83')))
        # nate's tunes of Nov 29 and Nov 30 (EST): 35 -> 70, 70 -> 10, 10 -> 20.
        changes = aws_spend.limit_changes('\n'.join((
            'commit 1795983001', '@@ -3 +3 @@', '-daily_limit_usd=35', '+daily_limit_usd=70',
            'commit 1796079463', '-daily_limit_usd=70', '+daily_limit_usd=10', '-monthly_limit_usd=400',
            'commit 1796079841', '-daily_limit_usd=10', '+daily_limit_usd=20')))
        spend = aws_spend.Spend((day,), Decimal(20), Decimal(400))
        tile = aws_page.day_tile('Yesterday', '2026-11-30', spend, past=True, limit_changes=changes)
        self.assertEqual((tile['usd'], [row['usd'] for row in tile.get('breakdown', [])]),
                         ('$37.62', ['$35.83', '$1.79', '$0.00', '$0.00', '$37.62']))
        self.assertEqual(tile['note'], 'UTC 2026-11-30, AWS bill so far (it can still change), of the $70.00 daily limit'
                                       + ' (the highest limit that day). 967 runs.')
        self.assertEqual(tile.get('readout'), {'kind': 'day', 'inside_runs': 967, 'outside_runs': 0,
                                           'runs': 967, 'total_usd': '$37.62', 'per_run': '$0.037'})
        # Today keeps the estimate of the same day.
        self.assertEqual(aws_page.day_tile('Today', '2026-11-30', spend)['usd'], '$64.65')
        self.assertEqual([aws_spend.highest_daily_limit(changes, Decimal(20), day) for day in
                          ('2026-11-28', '2026-11-29', '2026-12-01')], [Decimal(35), Decimal(70), Decimal(20)])
        self.assertEqual(aws_spend.highest_daily_limit((), Decimal(20), '2026-11-30'), Decimal(20))
        midnight = ledger_test_support.instant('2026-11-30T00:00:00Z')
        midnight_changes = (aws_spend.LimitChange(midnight, Decimal(70), Decimal(20)),)
        self.assertEqual(aws_spend.highest_daily_limit(midnight_changes, Decimal(20), '2026-11-30'), Decimal(20))

    def test_month_to_date_sums_the_day_cards_of_the_month(self) -> None:
        def day(name: str, usd: str, machine: str, outside: str = '0') -> ledger.DailySpend:
            return ledger.DailySpend(name, 'AWS bill', (ledger.SpendGroupCost('compute', Decimal(usd)),), 1,
                                     outside_daily_limit=ledger.OutsideDailyLimitSpend(1, Decimal(outside)),
                                     parts=ledger.SpendParts(Decimal(machine)))
        today = datetime(2026, 12, 2, tzinfo=UTC).date()
        now = ledger_test_support.instant('2026-12-02T18:00:00Z')
        current = day('2026-12-02', '3', '2', '1')
        past = day('2026-12-01', '2', '1.5')
        previous_month = day('2026-11-30', '9', '8')
        current_with_read = replace(current, source='estimate',
                                    bill_so_far=ledger.BillSoFar(Decimal(10), Decimal(2)),
                                    parts=replace(current.parts, booked_outside=Decimal('.30')))
        past_with_read = replace(past, source='estimate', parts=ledger.SpendParts(Decimal('1.9')),
                                 bill_so_far=ledger.BillSoFar(Decimal('4.006'), Decimal('1.5')))
        small = (day('2026-12-02', '.004', '.004', '.004'), day('2026-12-01', '.004', '0'), previous_month)
        for case, days, cost, past_total, today_total, expected_parts, per_run in (
            ('settled bills', (current, past, previous_month), '2', '2', '3', ('2.5', '1.5', '0', '0', '1'), '$1.750'),
            ('unsettled reads', (current_with_read, previous_month, past_with_read), '2',
             '4.01', '3.30', ('2.50', '3.51', '0', '0', '1.30'), '$1.750'),
            ('subcent amounts', small, '.004', '0', '0', ('0', '0', '0', '0', '0'), '$0.002'),
        ):
            with self.subTest(case=case):
                card = aws_spend.month_card(days, today)
                self.assertEqual(card, aws_spend.CardSpend(*map(Decimal, expected_parts)))
                shown = aws_spend.month_days(days, today)
                self.assertEqual([(row.day, row.card.total()) for row in shown],
                                 [('2026-12-01', Decimal(past_total)), ('2026-12-02', Decimal(today_total))])
                self.assertEqual(card.total(), sum((row.card.total() for row in shown), Decimal(0)))
                spend = self.spend_with_finished_runs(days[0], (cost,), *days[1:])
                today_tile, past_tile, month_tile = aws_page.spend_data(spend, now, 3)['tiles']
                today_readout, past_readout = today_tile.get('readout'), past_tile.get('readout')
                assert today_readout is not None and past_readout is not None
                self.assertEqual(today_readout['total_usd'], f'${Decimal(today_total):.2f}')
                self.assertEqual(past_readout['total_usd'], f'${Decimal(past_total):.2f}')
                self.assertEqual(month_tile.get('period'), '2026-12')
                self.assertNotIn('inside', month_tile)
                self.assertEqual(month_tile.get('readout'), {
                    'kind': 'month', 'total_usd': f'${card.total():.2f}', 'runs': 2, 'per_run': per_run})

    def test_spend_chart_uses_inside_charges_for_today_and_all_charges_for_the_month(self) -> None:
        start = ledger_test_support.instant('2026-12-01T00:00:00Z')
        now = start + 12 * 3600
        day = ledger.DailySpend('2026-12-01', 'estimate', (ledger.SpendGroupCost('compute', Decimal(18)),), 0,
                                intervals=(ledger.ChargedInterval(start, now, Decimal(12), 'gate:inside', 'instance'),
                                           ledger.ChargedInterval(start, now, Decimal(6), 'gate:outside', 'instance')))
        billed = ledger.DailySpend('2026-11-30', 'AWS bill', (ledger.SpendGroupCost('compute', Decimal(2)),), 1)
        spend = aws_spend.Spend((day, billed), Decimal(20), Decimal(400), frozenset({'gate:outside'}))
        today_tile, yesterday_tile, month_tile = aws_page.spend_data(spend, now, 3)['tiles']
        readout = today_tile.get('readout')
        assert readout is not None
        self.assertEqual(readout['per_run'], '')
        self.assertNotIn('chart', yesterday_tile)
        daily_chart, monthly_chart = today_tile.get('chart'), month_tile.get('chart')
        assert daily_chart is not None and monthly_chart is not None
        self.assertEqual((daily_chart['points'][1], daily_chart['points'][-1]), ((1, 1), (12, 12)))
        self.assertEqual((daily_chart['limit'], daily_chart['forecast']),
                         (20, 'Forecast $24.00 at 24:00 UTC, over the limit'))
        self.assertEqual((monthly_chart['points'][1], monthly_chart['points'][-1]), ((1, 1.5), (12, 18)))
        self.assertEqual((monthly_chart['limit'], monthly_chart['forecast']),
                         (400, 'Forecast $62.00 at Dec 31'))
        start_usd = monthly_chart['trend_start']
        end_usd = monthly_chart['trend_end']
        self.assertAlmostEqual(start_usd + (end_usd - start_usd) * 12 / monthly_chart['end_hour'], 18)
        for hours, inside_usd, daily_limit, monthly_limit, day_words, month_words in (
                (12, '12', '25', '63', 'Forecast $24.00 inside the limit at 24:00 UTC', 'Forecast $62.00 at Dec 31'),
                (12, '12', '24', '62', 'Forecast $24.00 at 24:00 UTC, over the limit', 'Forecast $62.00 at Dec 31, over the limit'),
                (1, '.7625', '18.30', '1000', 'Forecast $18.30 at 24:00 UTC, over the limit', 'Forecast $62.00 at Dec 31')):
            with self.subTest(daily_limit=daily_limit, monthly_limit=monthly_limit):
                end = start + hours * 3600
                inside, outside = day.intervals
                today = replace(day, intervals=(replace(inside, end=end, usd=Decimal(inside_usd)),
                                                replace(outside, end=end, usd=Decimal(hours) / 2)))
                with_limits = replace(spend, days=(today, billed), daily_limit=Decimal(daily_limit),
                                      monthly_limit=Decimal(monthly_limit))
                day_tile, _, month_tile = aws_page.spend_data(with_limits, end, 3)['tiles']
                daily_chart, monthly_chart = day_tile.get('chart'), month_tile.get('chart')
                assert daily_chart is not None and monthly_chart is not None
                self.assertEqual(daily_chart['forecast'], day_words)
                self.assertEqual(monthly_chart['forecast'], month_words)
        for source, saved_usd, bill_so_far, fee, historic_fee, prior_total, day_forecast, month_forecast in (
                ('AWS bill', '2', None, '0', '0', '2', '$24.00', '$62.00'),
                ('estimate', '2', None, '2', '.25', '2.25', '$28.77', '$62.25'),
                ('estimate', '2', ledger.BillSoFar(Decimal('2.25'), Decimal(0)),
                 '2', '.25', '2.25', '$28.77', '$66.00'),
                ('AWS bill', '2.25', None, '2', '.25', '2.25', '$28.77', '$66.00')):
            with self.subTest(source=source, bill_so_far=bill_so_far, fee=fee):
                fee_at = start + 86400 + 6 * 3600
                today = replace(day, day='2026-12-02', query_usd=Decimal(fee),
                                parts=ledger.SpendParts(machine=Decimal(18)),
                                outside_daily_limit=ledger.OutsideDailyLimitSpend(usd=Decimal(6)), intervals=(
                    *(replace(charge, start=charge.start + 86400, end=charge.end + 86400) for charge in day.intervals),
                    ledger.ChargedInterval(fee_at, fee_at, Decimal(fee), 'query', 'explorer')))
                yesterday = replace(billed, day='2026-12-01', source=source, query_usd=Decimal(historic_fee),
                                    bill_so_far=bill_so_far,
                                    groups=(ledger.SpendGroupCost('compute', Decimal(saved_usd)),))
                month_spend = replace(spend, days=(today, yesterday, billed))
                day_tile, yesterday_tile, month_tile = aws_page.spend_data(month_spend, now + 86400, 3)['tiles']
                daily_chart, monthly_chart = day_tile.get('chart'), month_tile.get('chart')
                assert daily_chart is not None and monthly_chart is not None
                day_end = 12 + Decimal(fee)
                self.assertEqual(daily_chart['points'][-1], (12, day_end))
                self.assertEqual(daily_chart['forecast'], f'Forecast {day_forecast} at 24:00 UTC, over the limit')
                amounts = [amount for _, amount in monthly_chart['points']]
                self.assertEqual(amounts, sorted(amounts))
                self.assertEqual(monthly_chart['points'][1], (24, Decimal(prior_total)))
                month_total = Decimal(prior_total) + day_end + 6
                self.assertEqual(monthly_chart['points'][-1], (36, month_total))
                today_readout, month_readout = day_tile.get('readout'), month_tile.get('readout')
                assert today_readout is not None and month_readout is not None
                self.assertEqual(month_readout['total_usd'], f'${month_total:.2f}')
                self.assertEqual(today_readout['total_usd'], f'${day_end + 6:.2f}')
                self.assertEqual(day_tile['usd'], f'${day_end:.2f}')
                self.assertEqual(yesterday_tile['usd'], f'${Decimal(prior_total):.2f}')
                self.assertEqual(monthly_chart['forecast'], f'Forecast {month_forecast} at Dec 31')
        falling = [(0, Decimal('10.50')), (12 * 3600, Decimal('9.94'))]
        for end_hour, end_label, month_forecast in ((24, '24:00 UTC', None), (31 * 24, 'Dec 31', Decimal('9.94'))):
            with self.subTest(end_label=end_label):
                chart = aws_page.spend_chart(falling, end_hour, Decimal('9.94'), end_label, month_forecast=month_forecast)
                self.assertEqual(chart['trend_start'], 9.94)
                self.assertEqual(chart['trend_end'], chart['points'][-1][1])
                self.assertTrue(chart['over_limit'])
                self.assertEqual(chart['forecast'], f'Forecast $9.94 at {end_label}, over the limit')
        empty = aws_page.spend_data(aws_spend.NO_SPEND, now, 3)['tiles']
        self.assertEqual([(tile.get('period'), tile.get('status')) for tile in empty],
                         [('2026-12-01', 'no spend day yet'), ('2026-11-30', 'no spend day yet'),
                          ('2026-12', 'no billed day yet')])

    def test_month_chart_rounds_each_accrued_amount_to_cents(self) -> None:
        start = ledger_test_support.instant('2026-12-01T00:00:00Z')
        end, now = start + 2 * 3600, start + 4 * 3600
        used, fixed, fee = Decimal('1.004'), Decimal('.004'), Decimal('.01')
        today = ledger.DailySpend('2026-12-01', 'estimate', (
            ledger.SpendGroupCost('compute', used), ledger.SpendGroupCost('storage', fixed),
        ), 0, query_usd=fee, parts=ledger.SpendParts(machine=used), intervals=(
            ledger.ChargedInterval(start, start + 3600, Decimal('.504'), 'gate:inside', 'instance'),
            ledger.ChargedInterval(start + 3600, end, Decimal('.500'), 'gate:inside', 'instance'),
            ledger.ChargedInterval(start, start + 3600, fixed, 'storage', 'fixed'),
            ledger.ChargedInterval(start + 1, start + 1, fee, 'query', 'explorer'),
        ))
        billed = ledger.DailySpend('2026-11-30', 'AWS bill', (ledger.SpendGroupCost('compute', Decimal(2)),), 1)
        spend = aws_spend.Spend((today, billed), Decimal(20), Decimal(400))

        _, _, month = aws_page.spend_data(spend, now, 3)['tiles']
        chart = month.get('chart')
        readout = month.get('readout')
        assert chart is not None and readout is not None
        self.assertEqual(readout['total_usd'], '$1.01')
        self.assertEqual(chart['points'], [(0, 0), (1, .51), (2, 1.01), (3, 1.01), (4, 1.01)])

    def test_forecast_uses_the_newest_past_days_with_a_bill(self) -> None:
        def day(name: str, source: str, usd: str, compute: str = '0') -> ledger.DailySpend:
            return ledger.DailySpend(name, source, (
                ledger.SpendGroupCost(ledger.SPEND_GROUPS[0], Decimal(compute)),
                ledger.SpendGroupCost('storage', Decimal(usd) - Decimal(compute)),
            ), 0)

        now = ledger_test_support.instant('2026-12-05T12:00:00Z')
        today = day('2026-12-05', 'AWS bill', '150', '30')
        estimate = day('2026-12-04', 'estimate', '5', '2')
        settled_zero = day('2026-12-03', 'AWS bill', '0')
        unsettled_zero = replace(day('2026-12-02', 'estimate', '8', '5'),
                                 bill_so_far=ledger.BillSoFar(Decimal(0), Decimal(0)))
        december = day('2026-12-01', 'estimate', '17.55', '10')
        unsettled = replace(december, bill_so_far=ledger.BillSoFar(Decimal('45.41'), Decimal('14.27')))
        settled = day('2026-11-30', 'AWS bill', '14.59', '8')
        older = day('2026-11-29', 'AWS bill', '40', '12')
        small_bill = replace(december, bill_so_far=ledger.BillSoFar(Decimal(4), Decimal(2)))
        december_days = (today, estimate, settled_zero, unsettled_zero)
        outside = replace(day('2026-12-31', 'estimate', '25'),
                          outside_daily_limit=ledger.OutsideDailyLimitSpend(1, Decimal('19.50')),
                          parts=ledger.SpendParts(machine=Decimal('19.50'), booked_outside=Decimal('10.50')))
        for case, instant, days, forecast, pace, share, sample in (
            ('mixed bills', now, (*december_days, unsettled, settled, older),
             '860.41', '30.00', '30%', 'last 2 days with a bill'),
            ('one bill', now, (*december_days, small_bill), '159.00', '4.00', '100%', 'last day with a bill'),
            ('outside booking', ledger_test_support.instant('2026-12-31T12:00:00Z'), (outside, settled),
             '35.50', '14.59', '55%', 'last day with a bill'),
        ):
            with self.subTest(case=case):
                data = aws_page.spend_data(aws_spend.Spend(days, Decimal(20), Decimal(400)), instant, 2)
                self.assertEqual(data['forecast'], f'Month forecast: ${forecast} at ${pace} a day, the average of the {sample}. '
                                 + f'32-CPU gate compute is {share} of the spend on the {sample}.')
                chart = data['tiles'][2].get('chart')
                assert chart is not None
                self.assertEqual(chart['trend_end'], float(forecast))
                self.assertGreaterEqual(chart['trend_end'], chart['points'][-1][1])


class AwsPageSettledAmountsTests(ledger_test_support.CostFixture):
    def test_finished_run_cost_stays_equal_through_the_first_utc_day(self) -> None:
        self.replace("cost_explorer_interval_seconds", "1")
        start = ledger_test_support.instant('2026-12-01T00:00:00Z')
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start - 86400, (), 'fixture', builder_removed=True))
        bill = ledger.ChargeRead('2026-11-30', start + 1, start - 86400, start, Decimal(2), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost('USE1-EBS:VolumeUsage.gp3', Decimal(2)),))
        ledger_test_support.write_settled_bill(self.state, bill, self.settings)

        def run(name: str, offset: int, seconds: int) -> ledger.GateReservation:
            at = start + offset
            return ledger.GateReservation(name, at, at + seconds, Decimal('3.60'), Decimal(0),
                                          ledger.GateTerminated(at + seconds, 'i-' + name), region='us-east-1')

        inside = run('inside', 60, 120)
        _ = book.launch_history_path.write_text(json.dumps({
            'attempt': inside.attempt, 'time': inside.at, 'instance_type': 'm7a.8xlarge', 'result': 'launched',
        }) + '\n')
        for case, clock, booked, runs in (
            ('early booking', '00:10', '3.30', (replace(inside, at=start - 30),)),
            ('early booking', '16:50', '0', (replace(inside, at=start - 30),)),
            ('future end', '00:10', '3.30', (inside, run('later', 300, 301))),
        ):
            with self.subTest(case=case, clock=clock):
                with book.transaction() as evidence:
                    evidence.gate_reservations[:] = [
                        run('yesterday', -120, 180), *runs,
                        replace(run('outside', 120, 240), daily_limit=OutsideDailyLimit('compare machines')),
                        replace(run('open', 300, 3600), state=ledger.GateRunning('i-open')),
                    ]
                now = ledger_test_support.instant(f'2026-12-01T{clock}:00Z')
                spend = aws_spend.read_spend(self.settings, self.state, now, '2026-12-01')
                assert isinstance(spend, aws_spend.Spend), spend
                day = spend.days[0]
                card = aws_spend.day_card(day, bill_so_far=False)
                self.assertEqual((card.fixed, card.booked), (Decimal(2), Decimal(booked)))
                self.assertEqual(sum(charge.usd for charge in day.intervals if charge.source == 'gate:yesterday'),
                                 Decimal('.06'))
                today, _, month = aws_page.spend_data(spend, now, 1)['tiles']
                for tile in (today, month):
                    readout = tile.get('readout')
                    assert readout is not None
                    with self.subTest(tile=tile['label']):
                        self.assertEqual(readout['per_run'], '$0.180')

    def test_month_to_date_uses_past_bills_and_todays_estimate(self) -> None:
        self.replace('cost_explorer_interval_seconds', '1')
        self.replace('cost_explorer_lookback_days', '3')
        self.replace('cost_explorer_watch_days', '3')
        december = ledger_test_support.instant('2026-12-01T00:00:00Z')
        today = ledger_test_support.instant('2026-12-02T00:00:00Z')
        now = ledger_test_support.instant('2026-12-02T12:00:00Z')
        zero = Decimal(0)
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(december - 86400, (), 'fixture', builder_removed=True))
        path = self.state / 'charges' / '2026-12-01.json'

        for settled, prior_storage, machine, api, storage, day_totals, month_total, amounts in (
            (False, '17.55', '14.27', '30.84', '.30', ('$0.30', '$45.41'), '$45.71', ('45.71', '45.41', '1407.71')),
            (True, '17.55', '14.27', '30.84', '.30', ('$0.30', '$45.41'), '$45.71', ('45.71', '45.41', '1407.71')),
            (False, '.006', '.008', '0', '.006', ('$0.01', '$0.02'), '$0.03', ('.03', '.02', '.62')),
        ):
            with self.subTest(settled=settled, storage=storage):
                november_bill = ledger.ChargeRead(
                    '2026-11-30', december + 1, december - 86400, december, Decimal(3) + Decimal(prior_storage), zero, zero, (
                        ledger.UsageTypeCost('USE1-SpotUsage:m7a.8xlarge', Decimal(3)),
                        ledger.UsageTypeCost('USE1-EBS:VolumeUsage.gp3', Decimal(prior_storage)),
                    ))
                ledger_test_support.write_settled_bill(self.state, november_bill, self.settings)
                december_bill = ledger.ChargeRead(
                    '2026-12-01', today + 1, december, today, Decimal(machine) + Decimal(api) + Decimal(storage),
                    Decimal(prior_storage), zero, (
                        ledger.UsageTypeCost('USE1-SpotUsage:m7a.8xlarge', Decimal(machine)),
                        ledger.UsageTypeCost('USE1-APIRequest', Decimal(api)),
                        ledger.UsageTypeCost('USE1-EBS:VolumeUsage.gp3', Decimal(storage)),
                    ))
                if settled:
                    ledger_test_support.write_settled_bill(self.state, replace(december_bill, provisional=False), self.settings)
                else:
                    _ = path.write_text(json.dumps(ledger.charge_record(december_bill)))
                spend = aws_spend.read_spend(self.settings, self.state, now, '2026-12-02')
                assert isinstance(spend, aws_spend.Spend), spend
                past = next(day for day in spend.days if day.day == december_bill.day)
                self.assertEqual((past.usd, past.bill_so_far), (december_bill.actual_usd, None) if settled else (
                    december_bill.estimated_usd, ledger.BillSoFar(december_bill.actual_usd, Decimal(machine))))
                data = aws_page.spend_data(spend, now, 1)
                today_tile, yesterday_tile, month_tile = data['tiles']
                self.assertEqual((today_tile['usd'], yesterday_tile['usd']), day_totals)
                with self.subTest(check='month card'):
                    self.assertEqual(month_tile['usd'], month_total)
                    self.assertGreaterEqual(Decimal(month_tile['usd'].removeprefix('$')),
                                            Decimal(yesterday_tile['usd'].removeprefix('$')))
                month = aws_spend.month_spend(spend.days, datetime.fromtimestamp(now, UTC).date(), pace_days=1)
                assert month is not None
                with self.subTest(check='month forecast'):
                    self.assertEqual((month.to_date, month.pace, month.forecast),
                                     tuple(map(Decimal, amounts)))
                    self.assertEqual(month.to_date, month.card.total())
                    self.assertGreaterEqual(month.forecast, month.to_date)

    def test_malformed_charge_file_keeps_the_page_and_valid_billed_hours(self) -> None:
        self.replace('cost_explorer_interval_seconds', '1')
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        end = ledger_test_support.instant('2026-01-15T00:00:00Z')
        start = end - 86400
        size = 'm7a.8xlarge'
        retired = ('ap-south-1', 'ca-central-1', 'sa-east-1')
        candidates = ('us-east-1', 'eu-north-1')
        self.configure_gate(f'regions={" ".join((*candidates, *retired))}\n'
                            + f'spot_candidate_regions={" ".join(candidates)}')
        ledger.CostLedger(self.state).record_inventory(ledger.ResourceInventory(start, (), 'fixture', builder_removed=True))
        usage = tuple(ledger.UsageTypeCost(f'{prefix}-SpotUsage:{size}', Decimal(1), Decimal(2), 'Hrs')
                      for prefix in ('USE1', 'APS3', 'CAN1', 'SAE1'))
        charge = ledger.ChargeRead('2026-01-14', end + 1, start, end, Decimal(4), Decimal(0), Decimal(0), usage)
        ledger_test_support.write_settled_bill(self.state, charge, self.settings)
        request = ledger.SpotPlacementRequest(ledger.SpotPlacementScope.REGION,
            ledger.SpotPlacementTypeSet.ALL_GATE_TYPES, 8, (size,), retired)
        ledger.write_spot_placement_scores(self.state, (ledger.SpotPlacementSample(request, now, (
            ledger.SpotPlacementScore(ledger.SpotPlacementRegion(retired[0]), 9),
        )),), now)
        requests = [quota_requests.OpenQuotaRequest(region, 'L-FIXTURE', 'Fixture Spot', '32', 'PENDING', '', '')
                    for region in (*candidates, *retired)]
        quota_requests.save(self.state, {row.quota: (row,) for row in requests}, now, complete=True)

        tables = spot_table.spot_tables(self.state, now, cloud_gate.settings(), settings_path=self.settings)
        self.assertGreaterEqual(tables.hours.checked_regions, frozenset(retired))
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                if malformed:
                    _ = (self.state / 'charges' / '2026-01-13.json').write_text('{bad json\n')
                page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
                source = page.read_text()
                payload = source.split('<script id="aws-prices-data" type="application/json">', 1)[1]
                data = cast(aws_page.PageData, json.loads(payload.split('</script>', 1)[0]))
                for region in retired:
                    self.assertNotIn(region, source)
                self.assertEqual(data['regions'], list(candidates))
                self.assertEqual(set(data['region_names']), set(candidates))
                self.assertIn(['eu-north-1', 'Region', 'Missing', 'Missing', 'Missing'], data['placement_scores']['rows'])
                if not malformed:
                    self.assertEqual(data['spend']['tiles'][1]['usd'], '$4.00')
                hours = data['hours']
                self.assertEqual(hours['kind'], 'comparison')
                assert hours['kind'] == 'comparison', hours
                self.assertEqual([(row['kind'], row['cells'][:4]) for row in hours['rows']],
                                 [('compared', [size, 'us-east-1', '2.0', '0.0'])])

    def test_late_bill_changes_go_to_their_own_section_and_spend_names_only_a_day_over_the_limit(self) -> None:
        self.text_setting('accounting_zone', 'America/Los_Angeles')
        checked = ledger_test_support.instant('2026-11-19T00:15:00Z')
        start = ledger_test_support.instant('2026-11-04T00:00:00Z')
        end = start + 9 * 86400
        charges = self.state / 'charges'
        charges.mkdir()
        settled = Decimal('7.73')
        unsettled = ledger.ChargeRead('2026-11-13', checked, end, end + 86400, settled, Decimal(0), Decimal(0))
        _ = (charges / '2026-11-13.json').write_text(json.dumps(ledger.charge_record(unsettled)))

        def late_bill() -> tuple[aws_page.LateBillData, list[str]]:
            page = aws_page.publish(self.state, checked, self.root / 'page', settings_path=self.settings)
            payload = page.read_text().split('<script id="aws-prices-data" type="application/json">', 1)[1]
            data = cast(aws_page.PageData, json.loads(payload.split('</script>', 1)[0]))
            return data['late_bill'], data['limit_notes']

        self.assertEqual(late_bill(), (aws_page.NO_LATE_BILL, []))
        reads = ledger_test_support.charge_readings(start, end, settled, Decimal(0))
        for bill in reads:
            record = ledger.charge_record(replace(bill, at=checked - 86400))
            record['amount_reads'] = [
                {'at': checked - 2 * 86400, 'actual_usd': '7.73'},
                {'at': checked - 86400, 'actual_usd': '7.73'},
            ]
            _ = (charges / (bill.day + '.json')).write_text(json.dumps(record))
        # No settled day changed, so the page hides the section.
        self.assertEqual(late_bill(), (aws_page.NO_LATE_BILL, []))

        def change(day: str, usd: str) -> None:
            path = charges / f'{day}.json'
            changed = ledger.mapping(cast(object, json.loads(path.read_text())))
            changed.update(at=checked, actual_usd=usd)
            changed['amount_reads'] = [*ledger.rows(changed, 'amount_reads'), {'at': checked, 'actual_usd': usd}]
            _ = path.write_text(json.dumps(changed))

        change('2026-11-12', '7.81')
        change('2026-11-05', '7.60')
        self.assertEqual(late_bill(), ({
            'summary': '2 of 9 settled days changed later: -0.05 in total, the largest -0.13 on 2026-11-05.',
            'rows': [['2026-11-05', '7.73', '7.60', '-0.13'], ['2026-11-12', '7.73', '7.81', '+0.08']]}, []))
        # A late change that puts a day over the daily limit is the one line in Spend.
        limit = Decimal(conf.read(self.settings).text('daily_limit_usd'))
        change('2026-11-06', f'{limit + 1:.2f}')
        self.assertEqual(late_bill()[1], [f'2026-11-06 went over the daily limit after AWS settled it: USD {limit + 1:.2f} '
                                          + f'against {limit:.2f}. Look at the AWS bill for that day.'])


@unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the AWS table checks")
class AwsCombinedTableTests(PageCostFixture):
    def test_unavailable_settlement_policy_keeps_recorded_hours_on_the_page(self) -> None:
        self.replace('cost_explorer_interval_seconds', '1')
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        end = ledger_test_support.instant('2026-01-15T00:00:00Z')
        start = end - 86400
        size, region = 'm7a.8xlarge', 'us-east-1'
        with ledger.CostLedger(self.state).transaction() as evidence:
            evidence.gate_reservations.append(ledger.GateReservation(
                'fixture', start, start + 7200, Decimal(2), Decimal(0),
                ledger.GateTerminated(start + 7200, 'i-fixture'), instance_type=size, region=region))
        charge = ledger.ChargeRead('2026-01-14', end + 1, start, end, Decimal(1), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost(f'USE1-SpotUsage:{size}', Decimal(1), Decimal(1), 'Hrs'),))
        ledger_test_support.write_settled_bill(self.state, charge, self.settings)

        def hours() -> aws_page.HoursComparisonData:
            page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
            raw = page.read_text().split('<script id="aws-prices-data" type="application/json">', 1)[1]
            data = cast(aws_page.PageData, json.loads(raw.split('</script>', 1)[0]))['hours']
            assert data['kind'] == 'comparison', data
            return data

        missing_home = {'HOME': str(self.root / 'no-account'), 'BUILD_TARGETS_STATE_DIR': str(self.state.parent)}
        with mock.patch.dict(os.environ, missing_home):
            self.assertEqual([row['kind'] for row in hours()['rows']], ['compared'])
            self.remove('cost_explorer_interval_seconds')
            errors = StringIO()
            with redirect_stderr(errors):
                data = hours()
        self.assertEqual(data['rows'], [{'kind': 'unbilled', 'region': region,
                                       'cells': [size, region, '—', '2.0', '—']}])
        self.assertIn('AWS bill settlement unavailable', errors.getvalue())
        self.assertIn('cost_explorer_interval_seconds', errors.getvalue())

    def fixture_page(self, *, blocked: bool = False, quota_history: tuple[dict[str, object], ...] = (),
                     no_offer: str = '', extra_regions: tuple[str, ...] = ()) -> Path:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        regions = ('us-east-1', 'us-east-2', 'eu-west-1')
        standard = ('c7a.4xlarge', 'm7a.8xlarge')
        gpu = 'g6.2xlarge'
        config = self.root / 'cloud_gate.conf'
        self.configure_gate('max_gate_minutes=60\n')
        for key, value in (
            ('spot_candidate_regions', ' '.join(reversed((*regions, *extra_regions)))),
            ('machines', machine_entries(standard)),
            ('test_machines', machine_entries((gpu,), 'gpu')),
        ):
            ledger_test_support.text_setting(config, key, value)
        prices = [
            {'region': region, 'instance_type': size, 'zone': region + 'a', 'usd_per_hour': usd, 'read_at': now - 240}
            for region, row in zip(regions, (('0.1', '0.6', '0.7'), ('0.2', '0.5', '0.8'), ('0.3', '', '0.9')), strict=True)
            for size, usd in zip((*standard, gpu), row, strict=True) if usd and region != no_offer
        ]
        _ = (self.state / 'gate-deployment.json').write_text(json.dumps({'regions': [
            {'region': region, 'subnets': [{'id': 'subnet-' + region, 'zone': region + 'a'}]} for region in regions
        ]}))
        readings = [
            {'region': region, 'read_at': now - age, 'standard_vcpus': '137',
             'gpu_vcpus': '8' if quota_history and region != 'us-east-2' else '32', 'requested_types': (*standard, gpu)}
            for region, age in zip(regions, (240, 7201, 240), strict=True)
        ]
        failures = [{'region': regions[0], 'at': now - 120, 'read': 'price', 'error': 'FixtureError'}]
        _ = (self.state / 'spot-prices.json').write_text(json.dumps({
            'prices': prices, 'regions': readings, 'failures': failures,
            **({'quota_requests': quota_history} if quota_history else {}),
        }))
        events: list[dict[str, object]] = []
        for mode, times in (('gate', (3600, 360)), ('test-affected', (600, 1800))):
            for index, (size, seconds) in enumerate(zip(standard, times, strict=True)):
                run = {'attempt': f'{mode}-{index}', 'instance_type': size, 'mode': mode, 'region': regions[0],
                       'gate_job': {'step': 'test-all' if mode == 'gate' else mode}}
                events.extend(({**run, 'time': now - 60 - seconds, 'result': 'launched'},
                               {**run, 'time': now - 60, 'result': 'finished', 'gate_s': seconds - 60}))
        if blocked:
            events.append({'attempt': 'blocked-fixture', 'instance_type': standard[0], 'mode': 'gate',
                           'region': regions[0], 'time': now - 30, 'result': 'refused', 'error_code': 'Blocked'})
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in events))
        placement_regions = (regions[0], 'us-west-1')
        request = ledger.SpotPlacementRequest(ledger.SpotPlacementScope.REGION,
            ledger.SpotPlacementTypeSet.ALL_GATE_TYPES, 8, standard, placement_regions)
        ledger.write_spot_placement_scores(self.state, (ledger.SpotPlacementSample(request, now,
            (ledger.SpotPlacementScore(ledger.SpotPlacementRegion(regions[0]), 9),)),), now)
        return aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)

    def run_browser_checks(self, query: str, checks: str, *, blocked: bool = False,
                           quota_history: tuple[dict[str, object], ...] = (), no_offer: str = '',
                           extra_regions: tuple[str, ...] = (),
                           window_size: tuple[int, int] = (760, 1000)) -> None:
        page = self.fixture_page(blocked=blocked, quota_history=quota_history, no_offer=no_offer,
                                 extra_regions=extra_regions)
        check_aws_page_in_browser(page, query, checks, window_size)

    def test_spend_tiles_show_the_breakdown_and_limit_notes(self) -> None:
        start = ledger_test_support.instant('2026-01-15T00:00:00Z')
        today = ledger.DailySpend(
            '2026-01-15', 'estimate', (ledger.SpendGroupCost('compute', Decimal(2)),), 4,
            intervals=(ledger.ChargedInterval(start, start + 43200, Decimal('1.5'), 'gate:fixture', 'instance'),),
            outside_daily_limit=ledger.OutsideDailyLimitSpend(1, Decimal('.5')),
            parts=ledger.SpendParts(Decimal('1.5'), Decimal('.2'), Decimal('.25')))
        yesterday = ledger.DailySpend(
            '2026-01-14', 'estimate', (ledger.SpendGroupCost('compute', Decimal(4)),), 2,
            bill_so_far=ledger.BillSoFar(Decimal('3.62'), Decimal(3)))
        spend = aws_spend.Spend((today, yesterday), Decimal(20), Decimal(400))
        limit_changes = (aws_spend.LimitChange(start - 3600, Decimal(70), Decimal(20)),)
        with (mock.patch.object(aws_page, '_read_spend', return_value=spend),
              mock.patch.object(aws_spend, 'daily_limit_changes', return_value=limit_changes)):
            self.run_browser_checks('', """
    const [today, yesterday, month] = document.querySelectorAll("#spend-tiles .tile");
    const breakdown = tile => [...tile.querySelectorAll(".tile-row")]
      .map(row => [...row.children].map(cell => cell.innerText).join(" ")).join("|");
    const note = tile => tile.querySelector(".tile-note").innerText;
    check(breakdown(today) === "Used $1.00|Fixed $0.50|Hana storage $0.20|Booked rest of running machines $0.25|Total $1.75",
          "Today shows the cost breakdown inside the limit");
    check(breakdown(yesterday) === "Used $3.00|Fixed $0.62|Hana storage $0.00|Booked rest of running machines $0.00|Total $3.62",
          "Yesterday shows the AWS bill breakdown");
    check(breakdown(month) === "Used $4.00|Fixed $1.12|Hana storage $0.20|Booked rest of running machines $0.25|"
          + "outside the daily limit $0.50|Total $5.87", "The month breakdown includes the outside spend");
    const cents = cell => Math.round(Number(cell.innerText.slice(1)) * 100);
    const monthCosts = [...month.querySelectorAll(".tile-row:not(.sub, .total) .n")].map(cents);
    const monthTotal = cents(month.querySelector(".tile-row.total .n"));
    check(monthCosts.reduce((sum, cost) => sum + cost, 0) === monthTotal, "The month costs add up to the Total row");
    check(monthTotal === cents(month.querySelector(".tile-total .tile-usd")), "The month Total row matches the headline");
    const monthLabels = [...month.querySelectorAll(".tile-parts .tile-part")].map(label => label.innerText);
    check(monthLabels.join("|") === "6 runs", "The month headline shows the run count without a daily limit label");
    check(note(today).includes("estimate of the $20.00 daily limit"), "Today gives the estimate and daily limit");
    check(note(yesterday).includes("AWS bill so far (it can still change), of the $70.00 daily limit (the highest limit that day)"),
          "Yesterday gives the bill so far and that day's highest limit");
    check(note(month).includes("The monthly limit counts both amounts."), "The month explains its limit");
    const todayOutside = today.querySelector(".tile-outside .tile-usd");
    const monthOutside = month.querySelector(".tile-row.outside .n");
    check(todayOutside.innerText === "$0.50", "Today shows the outside spend");
    check(getComputedStyle(monthOutside).color === getComputedStyle(todayOutside).color,
          "The month and day use the same color for outside spend");
    for (const tile of [today, month]) {
      check(tile.querySelector(".tile-note + .spend-chart .spend-forecast-line"), "The note appears above the chart");
    }
    check(document.getElementById("spend-note").hidden, "The separate Month forecast line hides when a chart appears");
""")

    def test_a_column_header_sorts_the_price_rows_and_a_second_click_reverses_them(self) -> None:
        self.run_browser_checks('?show=spot', """
    const order = () => [...document.querySelectorAll("#price-table tbody tr")].map(row => row.cells[0].firstChild.textContent).join("|");
    const header = text => [...document.querySelectorAll("#price-table thead th")]
      .find(cell => cell.textContent.startsWith(text));
    check(order() === "us-east-1|us-east-2|eu-west-1", "No sort keeps the region order");
    check(header("m7a.8xlarge").getAttribute("aria-sort") === "none", "An unsorted column");
    header("m7a.8xlarge").click();
    check(order() === "us-east-2|us-east-1|eu-west-1", "Cheapest first; the region with no price is last");
    check(header("m7a.8xlarge").getAttribute("aria-sort") === "ascending", "The sorted column");
    header("m7a.8xlarge").click();
    check(order() === "us-east-1|us-east-2|eu-west-1", "Dearest first; the region with no price stays last");
    check(header("m7a.8xlarge").getAttribute("aria-sort") === "descending", "The reversed column");
    header("region").dispatchEvent(new KeyboardEvent("keydown", {key: "Enter"}));
    check(order() === "eu-west-1|us-east-1|us-east-2", "Enter sorts the regions by name");
    check(header("m7a.8xlarge").getAttribute("aria-sort") === "none", "One sorted column at a time");
""")

    def test_disabled_cloud_gates_replace_the_launch_status(self) -> None:
        config = self.root / 'build_targets.conf'
        for switch, lane, reason in (
            ('off', '', 'enabled.claude-aws=off in build_targets.conf'),
            ('on', '0', 'lanes.claude-aws.claude_commands=0 in build_targets.conf'),
            ('on', '', 'no lane set for lanes.claude-aws.claude_commands in build_targets.conf'),
        ):
            with self.subTest(switch=switch, lane=lane):
                self.configure_targets(f'enabled.claude-aws={switch}\nlanes.claude-aws.claude_commands=0')
                if not lane:
                    _ = config.write_text(re.sub(r'(?m)^lanes\.claude-aws\.claude_commands=.*\n', '', config.read_text()))
                expected = json.dumps(f'Cloud gates are off ({reason}). Gates run on natedev.')
                self.run_browser_checks('', """
    const block = document.getElementById("launch-state");
    check(block.dataset.kind === "off" && !block.hidden, "Disabled cloud gate state shows");
    check(getComputedStyle(block).borderInlineStartWidth === "3px", "The off alert has the red edge");
    check(block.innerText === """ + expected + """, "The notice gives the cause and says where gates run");
""", blocked=True)

    def test_invalid_cloud_gate_switch_keeps_the_other_page_blocks(self) -> None:
        self.configure_targets('enabled.claude-aws=invalid')
        at = ledger_test_support.instant('2026-01-15T11:59:00Z')
        with ledger.CostLedger(self.state).transaction() as evidence:
            evidence.observations.append(ledger.InstanceObservation(at, 'stopped', 'fixture'))
            evidence.inventories.append(ledger.ResourceInventory(at, (), 'fixture', builder_removed=True))
        self.run_browser_checks('?show=quota', """
    const block = document.getElementById("launch-state");
    check(block.innerText === "The cloud gate switch in build_targets.conf is invalid. Gates run on natedev.",
          "The invalid switch explains where gates run");
    check(getComputedStyle(block).borderInlineStartWidth === "3px", "The invalid alert has the red edge");
    check(document.querySelectorAll("#spend-tiles .tile").length === 3, "Spend still renders");
    check(document.querySelector("#price-table tbody tr"), "Quotas still render");
    const hours = document.getElementById("hours");
    check(hours.querySelector("h2").textContent === "Did AWS bill more machine hours than we used?", "Hours still render");
    check(hours.querySelector("p").textContent === "No AWS bill is available yet for the last 5 days.",
          "The answer explains that no bill is available");
    check(!hours.querySelector("table, details"), "No table or disclosure without a bill");
""", blocked=True)

    def test_billed_hours_filters_sizes_by_activity_in_the_selected_regions(self) -> None:
        self.replace('cost_explorer_interval_seconds', '1')
        start = ledger_test_support.instant('2026-01-14T00:00:00Z')
        end = start + 86400
        with ledger.CostLedger(self.state).transaction() as evidence:
            evidence.hana_compute.append(ledger.HanaComputeExposure(
                start, start + 3600, 1, Decimal('.25'), ledger.HanaExposureClosed(start + 3600),
                'm7a.2xlarge', region='us-east-2'))
        charge = ledger.ChargeRead(
            '2026-01-14', end + 1, start, end, Decimal(1), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE1-SpotUsage:c7a.4xlarge', Decimal('.75'), Decimal(1), 'Hrs'),
             ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('.25'), Decimal('.01'), 'Hrs')))
        ledger_test_support.write_settled_bill(self.state, charge, self.settings)
        self.run_browser_checks('', """
    const sizes = () => [...document.querySelectorAll("#hours details tbody tr")].map(row => row.cells[0].textContent);
    check(sizes().includes("c7a.4xlarge") && sizes().includes("m7a.8xlarge"), "Both active sizes show");
    document.getElementById("region-toggle").click();
    const east = document.querySelector("#regions [data-region='us-east-1']");
    document.querySelector("#region-actions button:last-child").click();
    document.querySelector("#regions [data-region='us-east-2']").click();
    check(sizes().join() === "m7a.8xlarge", "The hidden region's size row is absent");
    const cells = [...document.querySelector("#hours details tbody tr").cells];
    check(cells.slice(1, 5).map(cell => cell.textContent).join("|") === "us-east-2|0.0|0.0|less than 0.1 hours",
          "A marked difference still shows when the hours round to zero");
    check(document.querySelector("#hours p").textContent
          === "Yes. AWS billed less than 0.1 hours more than our records, in 1 row.",
          "The answer and row show the same small difference");
    east.click();
    check(sizes().includes("c7a.4xlarge"), "The row returns when its region is selected");
""")

    def test_launch_alert_sits_above_spend_and_hides_after_a_good_launch(self) -> None:
        self.run_browser_checks('', """
    const block = document.getElementById("launch-state");
    const message = () => block.querySelector("[role='status']").textContent;
    check(block.nextElementSibling.id === "spend", "Launch state sits above spend");
    check(block.dataset.kind === "refused" && !block.hidden, "Refusal shows");
    check(getComputedStyle(block).borderInlineStartWidth === "3px", "The refusal has the red edge");
    check(!block.innerText.includes("Cloud gates are off"), "The notice is absent when gates are on");
    check(message().includes("AWS refuses launches (Blocked). The account is blocked."),
          "Refusal includes the code and plain reason");
    const {first_at, last_good_at, latest_attempt_at} = data.launch_state;
    check(message().includes(`First refusal: ${launchTime.format(first_at * 1000)}.`)
          && message().includes(`1 refusal since the last good launch (${launchTime.format(last_good_at * 1000)}).`),
          "Refusal times and count");
    check(Number.isFinite(latest_attempt_at)
          && message().includes(`Latest attempt: ${launchTime.format(latest_attempt_at * 1000)}.`),
          "Latest attempt appears in the refused state");
    document.getElementById("region-toggle").click();
    document.querySelector("#region-actions button:last-child").click();
    check(block.dataset.kind === "refused", "Region filters leave launch state intact");
    const next = JSON.stringify({...data, launch_state: {kind: "working", last_good_at: first_at + 1,
      latest_attempt_at: first_at + 61}});
    const gateTime = document.getElementById("aws-gate-time-data").outerHTML;
    window.fetch = async () => ({ok: true, text: async () =>
      `<script type="application/json" id="aws-prices-data">${next}</scr` + "ipt>" + gateTime});
    await loadAws();
    check(block.dataset.kind === "working" && block.hidden && getComputedStyle(block).display === "none",
          "Working launches hide the alert");
    data.launch_state = {kind: "no-evidence"};
    drawLaunchState();
    check(block.hidden, "An unknown launch state hides the alert");
""", blocked=True)

    def test_a_region_with_no_spot_offer_is_hidden_until_the_filter_is_off(self) -> None:
        self.run_browser_checks('?show=spot', """
    const regions = () => [...document.querySelectorAll("#price-table tbody tr")].map(row => row.cells[0].firstChild.textContent).join("|");
    const chip = document.querySelector("#offers button");
    check(regions() === "us-east-1|us-east-2" && chip.getAttribute("aria-pressed") === "true",
          "By default a region with no offer is hidden");
    check(!new URLSearchParams(location.search).has("offers"), "The default is not in the URL");
    chip.click();
    check(regions() === "us-east-1|us-east-2|eu-west-1" && chip.getAttribute("aria-pressed") === "false",
          "With the filter off, every region shows");
    check(new URLSearchParams(location.search).get("offers") === "all", "The URL keeps the choice");
    check(document.querySelector("#price-table tbody tr .region-name").textContent === "US East (N. Virginia)",
          "Each row shows the AWS region name");
""", no_offer='eu-west-1')

    def test_one_pencil_opens_every_wanted_cell_and_save_keeps_whole_numbers(self) -> None:
        gpu = {'state': 'requested', 'requested_vcpus': '32', 'created_at': '2026-01-11T10:00:00Z',
               'updated_at': '2026-01-15T10:00:00Z', 'status': 'CASE_OPENED'}
        self.run_browser_checks('?types=gpu&show=quota', """
    const rows = () => [...document.querySelectorAll("#price-table tbody tr")];
    const wanted = region => rows().find(row => row.cells[0].firstChild.textContent === region).cells[2];
    const pencil = () => document.querySelector("#price-table .amount-edit button");
    const save = () => [...document.querySelectorAll("#price-table .amount-edit button")].find(node => node.textContent === "Save");
    // The page DOM is read at the load event. A timer runs after it, so wait only on promise steps.
    const settle = async () => { for (let step = 0; step < 20; step += 1) await null; };
    check(wanted("eu-west-1").textContent === "32" && !save(), "Before an edit the cell shows the open AWS request");
    data.quota_amounts = {standard: {}, gpu: {"eu-west-1": 40}};
    drawPrices();
    check(wanted("eu-west-1").textContent === "40 (AWS 32)", "A saved amount never hides another AWS amount");
    data.quota_amounts = {standard: {}, gpu: {}};
    const sent = [];
    window.fetch = async (path, options) => {
      if (options?.method !== "POST") return {ok: true, json: async () => ({token: "fixture"})};
      const body = new URLSearchParams(options.body);
      sent.push(JSON.parse(body.get("amounts")));
      return {ok: true, json: async () => ({amounts: sent.at(-1).amounts})};
    };
    pencil().click();
    check(rows().every(row => row.cells[2].querySelector("input")) && save(), "One pencil opens every cell");
    check(wanted("eu-west-1").querySelector("input").placeholder === "32", "The field hints the AWS amount");
    const field = wanted("us-east-1").querySelector("input");
    field.value = "2x56";
    field.dispatchEvent(new Event("input"));
    check(field.value === "256", "A field keeps only digits");
    save().click();
    await settle();
    check(sent.length === 1 && JSON.stringify(sent[0]) === JSON.stringify(
      {version: 1, amounts: {standard: {}, gpu: {"us-east-1": 256}}}), "Save sends every field of the group");
    check(wanted("us-east-1").textContent === "256" && !save(), "After Save the cells show the saved amounts");
    pencil().click();
    wanted("us-east-1").querySelector("input").value = "0";
    wanted("us-east-1").querySelector("input").dispatchEvent(new Event("input"));
    save().click();
    await settle();
    check(sent.length === 1 && document.querySelector("#amount-status").textContent
          === "Use a whole number of 1 or more for us-east-1.", "Zero is refused before a send");
    pencil().click();
    data.quota_amounts = {standard: {"us-east-1": 8}, gpu: {"us-west-2": 64, "eu-west-1": 32, "us-east-1": 256}};
    pencil().click();
    for (const [region, value] of [["us-east-1", "128"], ["eu-west-1", ""]]) {
      const input = wanted(region).querySelector("input");
      input.value = value;
      input.dispatchEvent(new Event("input"));
    }
    save().click();
    await settle();
    check(sent.length === 2 && sent[1].amounts.gpu["us-west-2"] === 64, "Save keeps the removed region's amount");
    check(sent[1].amounts.gpu["us-east-1"] === 128, "Save keeps the edited amount");
    check(!Object.hasOwn(sent[1].amounts.gpu, "eu-west-1"), "Save removes the cleared amount");
    check(sent[1].amounts.standard["us-east-1"] === 8, "Save keeps the other group's amount");
""", quota_history=(
            {'region': 'eu-west-1', 'standard': {'state': 'no_request'}, 'gpu': gpu},
        ))

    def test_wanted_amounts_stay_closed_until_the_reply(self) -> None:
        """The page keeps no copy of a typed amount, so no field changes while the save waits."""
        self.run_browser_checks('?types=gpu&show=quota', """
    const row = region => [...document.querySelectorAll("#price-table tbody tr")]
      .find(node => node.cells[0].firstChild.textContent === region);
    const field = region => row(region).cells[2].querySelector("input");
    const buttons = () => [...document.querySelectorAll("#price-table .amount-edit button, #types button")];
    const save = () => buttons().find(node => node.textContent === "Save");
    const settle = async () => { for (let step = 0; step < 20; step += 1) await null; };
    Object.defineProperty(window, "localStorage", {get() { throw new Error("Storage unavailable."); }});
    data.quota_amounts = {standard: {}, gpu: {}};
    let posts = 0, reply, lose;
    window.fetch = async (path, options) => {
      if (options?.method !== "POST") return {ok: true, json: async () => ({token: "fixture"})};
      posts += 1;
      return new Promise((resolve, reject) => { reply = resolve; lose = reject; });
    };
    document.querySelector("#price-table .amount-edit button").click();
    field("us-east-1").value = "256";
    field("us-east-1").dispatchEvent(new Event("input"));
    save().click();
    await settle();
    const closed = () => field("us-east-1").readOnly && field("us-east-1").value === "256"
      && buttons().every(button => button.disabled);
    check(posts === 1 && closed(), "The fields and the buttons are closed while the save waits");
    drawPrices();
    check(closed(), "A new drawing of the table keeps them closed");
    for (const button of buttons()) button.click();
    await settle();
    check(posts === 1 && closed(), "No second press starts a save or closes the edit");
    reply({ok: false, status: 503, json: async () => ({reason: "The amounts did not save."})});
    await settle();
    check(!field("us-east-1").readOnly && field("us-east-1").value === "256"
          && buttons().every(button => !button.disabled), "A refusal opens the fields with the same amounts");
    save().click();
    await settle();
    check(posts === 2 && closed(), "The next save closes the fields again");
    lose(new TypeError("The connection broke."));
    await settle();
    check(!field("us-east-1").readOnly && field("us-east-1").value === "256"
          && buttons().every(button => !button.disabled), "A lost connection opens the fields with the same amounts");
    check(data.quota_amounts.gpu["us-east-1"] === undefined && data.quota_amounts.standard["us-east-1"] === undefined,
          "No amount shows as saved without a reply");
""")

    def test_empty_price_table_names_the_region_filter_and_restores_all(self) -> None:
        self.run_browser_checks("", """
    const click = selector => document.querySelector(selector).click();
    const toggle = document.querySelector("#region-toggle");
    const popup = document.querySelector("#regions");
    const summary = () => document.querySelector("#region-summary").textContent;
    const count = () => document.querySelector("#region-count").textContent;
    const open = () => !popup.hidden && toggle.getAttribute("aria-expanded") === "true";
    check(popup.hidden && summary() === "All 3 regions", "The region button summarizes the default choice");
    toggle.click();
    check(open() && count() === "3 of 3 chosen", "The button opens the region popup with the count");
    click("#region-actions button:last-child");
    check(open() && summary() === "0 of 3 regions" && count() === "0 of 3 chosen",
          "None updates the count and keeps the popup open");
    const table = () => document.querySelector("#price-table table");
    const empty = () => table().querySelector("[data-empty-result]");
    const message = () => empty().querySelector('[role="status"]').textContent;
    check(message() === "No item matches Regions: none.",
          "The empty table names the region filter");
    click("#show [data-measure='quota']");
    check(popup.hidden && toggle.getAttribute("aria-expanded") === "false", "Outside clicks close the region popup");
    click("#runs-chips [data-scope='both']");
    check(message().includes("Show:") && message().includes("Runs: Both"),
          "The empty Standard table names the Show and Runs filters");
    click("#types [data-types='gpu']");
    check(message().includes("Types: GPU") && !message().includes("Runs:"),
          "The empty GPU table omits the Runs filter");
    check(localStorage.getItem("aws-prices-regions") === "[]", "None saves an empty selection");
    empty().querySelector("[data-reset-empty-filters]").click();
    check(!table().querySelector("[data-empty-result]") && table().tBodies[0].rows.length === 3,
          "Show all items restores the price rows");
    check(document.activeElement === document.querySelector("#geographies button"),
          "Show all items focuses the first filter");
    check(localStorage.getItem("aws-prices-regions") === null, "Show all items clears the saved selection");
    const params = new URLSearchParams(location.search);
    check([...params.keys()].sort().join() === "runs,show,types", "The URL has no region selection");
    check(params.get("show") === "spot,cost,quota", "Show all items restores all Show choices");
    check(params.get("types") === "standard", "Show all items restores Standard types");
    check(params.get("runs") === "gate", "Show all items restores the Gates run scope");
    toggle.click();
    const region = popup.querySelector("[data-region='us-east-1']");
    region.focus();
    region.click();
    check(summary() === "2 of 3 regions" && count() === "2 of 3 chosen", "A region chip updates the count");
    region.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
    check(popup.hidden && document.activeElement === toggle, "Escape closes the popup and focuses the region button");
    toggle.click();
    click("#region-actions button:first-child");
    check(summary() === "All 3 regions" && table().tBodies[0].rows.length === 3,
          "All in the popup restores the regions");
    region.focus();
    const none = document.querySelector("#region-actions button:last-child");
    none.focus();
    check(open() && document.activeElement === none, "The popup stays open as focus moves inside it");
    const outside = document.querySelector("#types button");
    outside.focus();
    check(popup.hidden && toggle.getAttribute("aria-expanded") === "false" && document.activeElement === outside,
          "Focus moving outside closes the popup and stays on the next control");
""")

    def test_region_popup_scrolls_the_chips_and_keeps_the_footer_in_view(self) -> None:
        self.run_browser_checks("", """
    const payload = document.getElementById("aws-gate-time-data");
    const refreshed = JSON.parse(payload.textContent);
    refreshed.regions.push("us-west-2", "eu-central-1", "eu-north-1", "eu-south-1", "eu-south-2", "eu-west-2",
      "eu-west-3", "ap-northeast-1", "ap-northeast-2", "ap-northeast-3", "ap-south-1",
      "ap-southeast-1", "ap-southeast-2", "ca-central-1", "sa-east-1");
    payload.textContent = JSON.stringify(refreshed);
    window.fetch = async () => ({ok: true, text: async () => document.documentElement.outerHTML});
    await loadAws();
    measurePageActions();
    const header = document.querySelector(".page-top .page-title");
    const anchor = document.querySelector("nav.regions .filter-row");
    const rect = element => element.getBoundingClientRect();
    const viewportBottom = document.documentElement.clientHeight;
    const targetTop = (viewportBottom - rect(anchor).height + rect(header).bottom / 2) / 2;
    scrollBy(0, rect(anchor).top - targetTop);
    const below = viewportBottom - rect(anchor).bottom;
    check(rect(anchor).top > below && rect(anchor).top - rect(header).bottom < below,
          "Only the space below the anchor is larger when the frozen header is excluded");
    document.getElementById("region-toggle").click();
    const popup = document.getElementById("regions");
    const chips = document.getElementById("region-chips");
    const footer = document.querySelector(".region-footer");
    const last = chips.lastElementChild;
    const bottom = element => rect(element).bottom;
    const footerBottom = bottom(footer);
    check(rect(popup).top >= bottom(anchor) && bottom(popup) <= viewportBottom,
          "The popup fits below the anchor in the short viewport");
    for (const control of popup.querySelectorAll("h3, #region-count, #region-actions button")) {
      const box = rect(control);
      const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
      check(box.top >= bottom(header) && box.bottom <= viewportBottom && control.contains(hit),
            `${control.textContent} is visible below the frozen header`);
    }
    check(chips.scrollHeight > chips.clientHeight && bottom(last) > bottom(chips),
          "The last chip starts below the scroll area");
    check(chips.scrollWidth === chips.clientWidth, "The chips fit without horizontal scrolling");
    chips.scrollTop = chips.scrollHeight;
    check(chips.scrollTop > 0 && bottom(last) <= bottom(chips) + 1 && bottom(footer) === footerBottom,
          "Scrolling reaches the last chip while the footer stays in place");
""", window_size=(390, 330))

    def test_region_chips_show_an_outside_focus_ring_in_both_selection_states(self) -> None:
        self.run_browser_checks("", """
    document.getElementById("region-toggle").click();
    const chips = document.getElementById("region-chips");
    const first = chips.firstElementChild;
    const last = chips.lastElementChild;
    last.click();
    const checkRing = (chip, selected) => {
      chip.focus();
      check(chip.matches(":focus-visible") && chip.getAttribute("aria-pressed") === selected,
            `The chip has keyboard focus with aria-pressed=${selected}`);
      const style = getComputedStyle(chip);
      const offset = parseFloat(style.outlineOffset);
      const width = parseFloat(style.outlineWidth);
      const ring = offset + width;
      check(style.outlineStyle === "solid" && width >= 2 && offset > 0 &&
            style.outlineColor === getComputedStyle(document.body).color,
            "Keyboard focus uses the page text color outside the chip");
      const box = chip.getBoundingClientRect();
      const clip = chips.getBoundingClientRect();
      check(box.left - ring >= clip.left && box.right + ring <= clip.right &&
            box.top - ring >= clip.top && box.bottom + ring <= clip.bottom,
            "The chip scroll area shows the full focus ring");
    };
    for (const theme of ["light", "dark", "contrast"]) {
      document.documentElement.dataset.theme = theme;
      checkRing(first, "true");
      checkRing(last, "false");
    }
""", window_size=(1400, 1100))

    def test_region_refresh_keeps_focus_in_the_open_popup(self) -> None:
        self.run_browser_checks("", """
    const toggle = document.getElementById("region-toggle");
    const popup = document.getElementById("regions");
    const region = () => popup.querySelector("[data-region='us-east-1']");
    const payload = document.getElementById("aws-gate-time-data");
    const refreshed = JSON.parse(payload.textContent);
    const refresh = async regions => {
      payload.textContent = JSON.stringify({...refreshed, regions});
      window.fetch = async () => ({ok: true, text: async () => document.documentElement.outerHTML});
      await loadAws();
    };
    toggle.click();
    const original = region();
    original.focus();
    await refresh([...refreshed.regions, "us-west-2"]);
    check(!popup.hidden && !original.isConnected && document.activeElement === region(),
          "Refresh focuses the replacement for the same region");
    await refresh(refreshed.regions.filter(name => name !== "us-east-1"));
    check(!popup.hidden && toggle.getAttribute("aria-expanded") === "true" && document.activeElement === popup,
          "Refresh focuses the open popup when the region disappears");
""")

    def test_default_table_marks_and_shared_filters(self) -> None:
        self.run_browser_checks('?prices=cost', """
    check(scope === null && scopeCosts().scope === "gate", "The default scope shows gate prices");
    const table = () => document.querySelector("#price-table table");
    const click = selector => document.querySelector(selector).click();
    const spot = () => table().tBodies[0].rows[0].cells[5];
    const gate = () => table().tBodies[0].rows[0].cells[6];
    const params = () => new URLSearchParams(location.search);
    const placement = document.querySelector("#placement-scores");
    const placementRows = () => [...placement.querySelectorAll("tbody tr")];
    check(placement.previousElementSibling.id === "prices-quotas", "Placement follows Prices and quotas");
    check(placementRows()[0].cells[3].textContent === "9 / 9 / 1", "Placement sample renders");
    check(!placementRows().some(row => row.cells[0].textContent === "us-west-1")
          && table().tBodies[0].rows.length === 3, "An unconfigured region shows in neither table");
    check(table().tHead.rows.length === 2, "Default grouped headers");
    check(table().tHead.rows[0].cells[5].textContent === "c7a.4xlarge (16 vCPUs)", "Type vCPU count");
    check(table().tHead.rows[1].cells[0].textContent === "Spot USD/h", "Spot unit");
    check(table().tHead.rows[1].cells[1].textContent === "Gate USD", "Gate unit");
    check(table().tHead.rows[1].cells[2].textContent === "Fit boxes", "Fit unit");
    const first = table().tBodies[0].rows[0];
    check(first.cells[1].textContent === "137" && first.cells[7].textContent === "8", "Quota and Fit numbers");
    check([...table().querySelectorAll(".quota-request")].map(cell => cell.textContent).join(",")
          === "not measured,not measured,not measured", "Legacy snapshots have no request history");
    check(document.querySelector("#quota-request-note").textContent === "The snapshot has no quota request history.",
          "One note for the legacy table");
    check(first.cells[1].className === "n edge region-quota" && first.cells[7].className === "n", "No quota marks");
    check(spot().textContent === "0.1000" && spot().classList.contains("cheapest"), "Lowest Spot price");
    check(first.querySelector(".spot-status").textContent === "read failed: other", "Visible failed read");
    check(table().tBodies[0].rows[1].querySelector(".spot-status").textContent === "old", "Visible old read");
    check(first.cells[8].classList.contains("dearest"), "Highest Spot price");
    check(table().tBodies[0].rows[1].cells[9].classList.contains("cheapest"), "Lowest Gate cost in another cell");
    check(table().tBodies[0].rows[2].cells[6].classList.contains("dearest"), "Highest Gate cost");
    check(table().tBodies[0].rows[2].cells[5].classList.contains("end"), "Column box");
    check(table().tBodies[0].rows[2].cells[8].title === "Not sold here", "Unavailable type icon");
    const missingGate = table().tBodies[0].rows[2].cells[9];
    check(missingGate.title === "no current gate price"
          && missingGate.getAttribute("aria-label") === missingGate.title, "Unavailable Gate price note");
    const merge = gate().textContent;
    click("#runs-chips [data-scope='test-affected']");
    check(gate().textContent !== merge, "Runs chips change the Gate values");
    check(document.querySelector("#filter [data-scope='test-affected']").getAttribute("aria-pressed") === "true",
          "Runs chips update Cost per run");
    document.getElementById("region-toggle").click();
    click("#regions [data-region='us-east-1']");
    check(table().tBodies[0].rows.length === 2 && spot().classList.contains("cheapest"), "Marks use the filtered regions");
    check(!placementRows().some(row => row.cells[0].textContent === "us-east-1"), "The region filter applies to placement scores");
    check(gate().classList.contains("cheapest") && table().tBodies[0].rows[0].cells[9].classList.contains("dearest"),
          "Gate marks use the filtered regions");
    click("#show [data-measure='cost']");
    check(document.querySelector("#runs-label").hidden && document.querySelector("#runs-chips").hidden, "Hide Runs");
    check(params().get("show") === "spot,quota" && params().get("runs") === "test-affected", "Show and Runs URL");
    click("#show [data-measure='spot']");
    check(table().tHead.rows.length === 1 && table().tBodies[0].rows[0].cells.length === 7, "Fit alone");
    click("#show [data-measure='quota']");
    check(table().tBodies[0].rows[0].cells.length === 5 && params().get("show") === "", "Quota remains with all chips off");
    click("#show [data-measure='cost']");
    const gateOnly = table().tBodies[0].rows[0].cells;
    check(gateOnly[5].classList.contains("cheapest") && gateOnly[6].classList.contains("dearest"), "Gate marks with Gate alone");
    click("#show [data-measure='spot']");
    document.head.appendChild(element("style", "#price-table table { min-width: 1000px; }"));
    const scroller = () => document.querySelector("#price-table .scroll");
    check(innerWidth === 760 && scroller().scrollWidth > scroller().clientWidth, "Narrow scroll container");
    scroller().scrollLeft = 150;
    check(scroller().scrollLeft === 150, "Set scroll position before refresh");
    const limits = document.getElementById("limit-notes");
    const late = document.getElementById("late-bill");
    check(limits.children.length === 0 && late.hidden, "No limit notes and no late bill section on the first render");
    const notes = ["2026-11-12 went over the daily limit after AWS settled it: USD 21.00 against 20.00. Look at the AWS bill for that day."];
    const lateBill = {summary: "1 of 9 settled days changed later: +13.27 in total, the largest +13.27 on 2026-11-12.",
                      rows: [["2026-11-12", "7.73", "21.00", "+13.27"]]};
    const prices = JSON.parse(document.getElementById("aws-prices-data").textContent);
    let refreshed = JSON.stringify({...prices, render_seconds: 12, limit_notes: notes, late_bill: lateBill});
    const gateTime = document.getElementById("aws-gate-time-data").textContent;
    window.fetch = async () => ({ok: true, text: async () =>
      `<script type="application/json" id="aws-prices-data">${refreshed}</scr` + "ipt>"
      + `<script type="application/json" id="aws-gate-time-data">${gateTime}</scr` + "ipt>"});
    const status = await loadAws();
    check(status.renderSeconds === 12 && scroller().scrollLeft === 150, "Refresh keeps scroll position");
    check(limits.innerHTML === notes.map(note => '<p class="note">' + note + '</p>').join(""),
          "Refresh renders the limit notes in Spend");
    const days = document.getElementById("late-bill-days");
    const cells = [...document.querySelectorAll("#late-bill-table td")].map(cell => cell.textContent);
    check(!late.hidden && !days.open && document.getElementById("late-bill-summary").textContent === lateBill.summary
          && cells.join(",") === lateBill.rows[0].join(","), "Refresh renders the late bill section, closed");
    refreshed = JSON.stringify({...data, limit_notes: [], late_bill: {summary: "", rows: []}});
    await loadAws();
    check(limits.children.length === 0 && late.hidden, "Refresh removes obsolete limit notes and the late bill section");
    check(params().get("show") === "spot,cost" && params().get("types") === "standard"
          && params().get("runs") === "test-affected", "Refresh keeps the filter URL");
    const pressed = id => [...document.querySelectorAll(`#${id} [aria-pressed='true']`)].map(chip => chip.textContent).join(",");
    check(pressed("show") === "Spot price,Cost per gate" && pressed("types") === "Standard" && pressed("runs-chips") === "Targeted runs",
          "Refresh keeps the selected chips");
    for (const [values, indices, color] of [[[0.1, 0.1, 0.3], [0, 1], "low"], [[0.1, 0.3, 0.3], [1, 2], "high"]]) {
      const {colors} = scaleCells({values: values.map(value => [null, value])}, {rows: [0, 1, 2], columns: [1]});
      check(indices.every(index => colors.get(`${index},1`) === `var(--scale-${color})`), `Tied ${color} endpoint`);
    }
""")

    def test_run_url_selects_the_saved_scope(self) -> None:
        for scope_name in ("gate", "test-affected"):
            with self.subTest(scope=scope_name):
                self.run_browser_checks(f'?prices=cost&runs={scope_name}', f"""
    check(scope === "{scope_name}" && scopeCosts().scope === "{scope_name}", "The URL selects the run scope");
""")

    def test_cost_switch_uses_the_configured_gate_name_without_standard_types(self) -> None:
        ledger_test_support.text_setting(self.root / 'build_steps.conf', 'names.gate', 'fixture gate')
        with mock.patch.object(machines, 'listed', return_value=()):
            self.run_browser_checks('?prices=cost', """
    check(scopeCosts().tables.length === 0, "The gate scope has no tables");
    check(document.querySelector("#show [data-measure='cost']").textContent === "Cost per fixture gate",
          "The switch uses the configured gate name");
""")

    def test_quota_cells_and_gpu_summary_use_the_latest_request(self) -> None:
        gpu = {'state': 'requested', 'requested_vcpus': '32', 'created_at': '2026-01-11T10:00:00Z',
               'updated_at': '2026-01-15T10:00:00Z'}
        not_measured = {'state': 'not_measured',
                        'reason': 'The AWS plan key is locked. Run github-warmup in a terminal on natedev.'}
        self.run_browser_checks('?types=gpu&show=quota', """
    const summary = document.querySelector("#gpu-quota-summary");
    const cells = region => [...document.querySelectorAll("#price-table tbody tr")]
      .find(row => row.cells[0].firstChild.textContent === region).cells;
    const request = region => [...cells(region)].slice(1, 5).map(cell => cell.textContent).join("|");
    const headers = [...document.querySelectorAll("#price-table thead th")].slice(2, 5);
    check(headers.map(cell => cell.textContent).join("|") === "wanted|request|request age", "Request headings");
    check(summary?.textContent === "G and VT quota (32 vCPUs): 2 open", "Only the open requests count");
    check(request("us-east-2") === "32|32|granted|4 days", "The applied quota meets an open request");
    check(request("us-east-1") === "8|—|—|—", "A closed request does not show");
    check(cells("us-east-2")[0].querySelector(".region-name").textContent === "US East (Ohio)", "The AWS region name");
    check(request("eu-west-1") === "8|32|open|2 hours", "Age uses the update time without a creation time");
    check([1, 2, 4].every(index => getComputedStyle(cells("us-east-2")[index]).textAlign === "right"),
          "Quota, wanted, and request age align right");
    document.getElementById("region-toggle").click();
    const grantRegion = document.querySelector("#regions [data-region='us-east-2']");
    grantRegion.click();
    check(summary.textContent === "G and VT quota (32 vCPUs): 2 open", "A hidden row still counts");
    grantRegion.click();
    document.querySelector("#types [data-types='standard']").click();
    check(request("us-east-2") === "137|—|not measured|—" && request("us-east-1") === "137|—|not measured|—",
          "Standard has its own request history");
    check(request("eu-west-1") === "137|—|—|—", "Empty history remains distinct");
    check(document.querySelector("#quota-request-note").textContent
          === "The plan identity is locked. Run github-warmup on natedev.", "One note for the locked identity");
    check(document.querySelectorAll("#price-table td").length === 21, "Three added columns for each region");
""", quota_history=(
            {'region': 'us-east-2', 'standard': not_measured, 'gpu': {**gpu, 'status': 'CASE_OPENED'}},
            {'region': 'us-east-1', 'standard': not_measured, 'gpu': {**gpu, 'status': 'APPROVED'}},
            {'region': 'eu-west-1', 'standard': {'state': 'no_request'},
             'gpu': {**gpu, 'status': 'PENDING', 'created_at': None}},
        ))

    def test_summary_says_when_request_history_is_missing(self) -> None:
        self.run_browser_checks('?types=gpu&show=quota', """
    const summary = document.querySelector("#gpu-quota-summary");
    const prefix = "G and VT quota (32 vCPUs): ";
    check(summary.textContent === prefix + "request history not measured yet", "The summary has no count");
    const requests = [...document.querySelectorAll("#price-table .quota-request")];
    check(requests.length === 3 && requests.every(cell => cell.textContent === "not measured"),
          "All three request cells show that history is missing");
    const note = document.querySelector("#quota-request-note");
    check(!note.hidden && note.textContent === "The snapshot has no quota request history.", "One history note");
    document.getElementById("region-toggle").click();
    document.querySelector("#region-actions button:last-child").click();
    check(summary.textContent === prefix + "request history not measured yet",
          "The summary omits the grant count when no grant is visible");
""")

    def test_missing_history_note_requires_every_visible_row_to_lack_history(self) -> None:
        self.run_browser_checks('?types=gpu&show=quota', """
    const note = document.querySelector("#quota-request-note");
    const requests = [...document.querySelectorAll("#price-table .quota-request")];
    check(requests.some(cell => cell.textContent === "not measured"), "A missing history cell says not measured");
    check(requests.some(cell => cell.textContent === "—"), "An empty history has a record");
    check(note.hidden && note.textContent === "", "Mixed history has no whole-snapshot note");
    document.getElementById("region-toggle").click();
    document.querySelector("#regions [data-region='us-east-1']").click();
    check(!note.hidden && note.textContent === "The snapshot has no quota request history.",
          "The note appears when all visible rows lack history");
""", quota_history=(
            {'region': 'us-east-1', 'standard': {'state': 'no_request'}, 'gpu': {'state': 'no_request'}},
        ))

    def test_url_selects_gpu_and_omits_gate(self) -> None:
        self.run_browser_checks('?show=spot,cost,quota&types=gpu&runs=both', """
    const table = document.querySelector("#price-table table");
    check(table.tHead.rows[0].cells[1].textContent === "G and VT quota vCPUs", "GPU quota");
    check(table.tHead.rows[0].cells[5].textContent === "g6.2xlarge (8 vCPUs)", "GPU type");
    check([...table.tHead.rows[1].cells].map(cell => cell.textContent).join(",") === "Spot USD/h,Fit boxes", "GPU omits Gate");
    check(table.tBodies[0].rows[0].cells[6].textContent === "4", "GPU Fit uses the GPU quota and vCPUs");
    check(document.querySelector("#runs-chips [data-scope='both']").getAttribute("aria-pressed") === "true", "Runs URL");
    document.querySelector("#show [data-measure='spot']").click();
    document.querySelector("#show [data-measure='quota']").click();
    const gateNote = document.querySelector("#gpu-gate-note");
    check(!gateNote.hidden && gateNote.textContent === "GPU types have no gate runs.", "GPU Gate-only note");
    document.querySelector("#types [data-types='standard']").click();
    check(new URLSearchParams(location.search).get("types") === "standard", "Types URL");
""")

    def test_hours_answer_and_disclosure_use_the_existing_rule(self) -> None:
        self.costs({'billed_hours_gap_max_ratio': '0.15'})
        checks = {
            ('c7a.4xlarge', 'us-east-1'): run_cost.hours_check(Decimal('1.5'), Decimal('1'), Decimal('.15')),
            ('c7a.4xlarge', 'us-east-2'): run_cost.hours_check(Decimal('1.1'), Decimal('1'), Decimal('.15')),
            ('m7a.8xlarge', 'us-west-1'): run_cost.hours_check(Decimal('0'), Decimal('2.1'), Decimal('.15')),
            ('c7a.4xlarge', 'eu-west-1'): run_cost.hours_check(Decimal('5.7'), Decimal('2'), Decimal('.15')),
        }
        with mock.patch.object(run_cost, 'hours_checks', return_value=checks):
            self.run_browser_checks('', """
    const section = document.getElementById("hours");
    const table = () => section.querySelector(":scope > .scroll table");
    const rows = () => table() ? [...table().tBodies[0].rows] : [];
    const answer = () => section.querySelector("p").textContent;
    const details = () => section.querySelector("details");
    const cells = row => [...row.cells].map(cell => cell.textContent).join("|");
    document.getElementById("region-toggle").click();
    const toggleRegion = region => document.querySelector(`#regions [data-region='${region}']`).click();
    check(answer() === "Yes. AWS billed 4.2 hours more than our records, in 2 rows.", "Sum marked higher bills");
    const reported = answer().match(/billed ([0-9.]+) hours more than our records, in ([0-9]+) rows/);
    const visibleSum = rows().reduce((sum, row) => sum + Number(row.cells[4].textContent), 0);
    check(reported && visibleSum.toFixed(1) === reported[1] && rows().length === Number(reported[2]),
          "The amount and count in the answer match the visible rows");
    check(cells(table().tHead.rows[0]) === "type|region|AWS billed|our records|difference", "Hours headings");
    check(rows().map(cells).join("\\n") === [
      "c7a.4xlarge|eu-west-1|5.7|2.0|+3.7",
      "c7a.4xlarge|us-east-1|1.5|1.0|+0.5"
    ].join("\\n"), "The visible rows are the marked higher bills");
    check([2, 3, 4].every(index => getComputedStyle(rows()[0].cells[index]).textAlign === "right"),
          "Hours align right");
    check(!details().open && details().querySelector("summary").textContent === "All rows (4)", "Closed by default");
    details().querySelector("summary").click();
    check(details().open && details().querySelectorAll("tbody tr").length === 4, "Open to see all rows");
    toggleRegion("eu-west-1");
    check(answer() === "Yes. AWS billed 0.5 hours more than our records, in 1 row.", "One marked higher bill");
    toggleRegion("us-east-1");
    toggleRegion("us-west-1");
    check(answer() === "No. AWS billed 1.1 hours and our records show 1.0 hours. "
          + "No row is more than 15% above its recorded hours.",
          "An in-limit higher bill explains the configured limit");
    check(!table() && details().open, "The region filter leaves only the disclosure open");
    check(cells(details().querySelector("tbody tr")) === "c7a.4xlarge|us-east-2|1.1|1.0|+0.1", "The in-limit row stays in all rows");
    toggleRegion("us-east-2");
    toggleRegion("us-west-1");
    check(answer() === "No. AWS billed 2.1 hours less than our records, in 1 row.", "One marked lower bill");
    check(!table(), "A marked lower bill stays out of the visible table");
    check(cells(details().querySelector("tbody tr")) === "m7a.8xlarge|us-west-1|0.0|2.1|-2.1",
          "All rows shows the marked lower bill and its negative difference");
""", extra_regions=('us-west-1',))

    def test_hours_answer_sums_the_displayed_differences(self) -> None:
        limit = Decimal('.15')
        self.costs({'billed_hours_gap_max_ratio': str(limit)})
        checks = {
            ('c7a.4xlarge', 'us-east-1'): run_cost.hours_check(Decimal('1.24'), Decimal('1.06'), limit),
            ('c7a.4xlarge', 'us-east-2'): run_cost.hours_check(Decimal('1.16'), Decimal('1.00'), limit),
        }
        with mock.patch.object(run_cost, 'hours_checks', return_value=checks):
            self.run_browser_checks('', """
    const section = document.getElementById("hours");
    const answer = () => section.querySelector("p").textContent;
    const rows = () => [...section.querySelectorAll(":scope > .scroll tbody tr")];
    const amounts = row => [...row.cells].slice(2, 5).map(cell => cell.textContent).join("|");
    check(rows().map(amounts).join(";") === "1.2|1.1|+0.2;1.2|1.0|+0.2",
          "Each difference rounds after subtraction");
    check(answer() === "Yes. AWS billed 0.4 hours more than our records, in 2 rows.",
          "The answer sums the displayed differences");
    document.getElementById("region-toggle").click();
    document.querySelector("#regions [data-region='us-east-2']").click();
    check(answer() === "Yes. AWS billed 0.2 hours more than our records, in 1 row.",
          "The filtered row still matches the answer");
""")

    def test_hours_keep_unbilled_rows_and_filters_follow_configuration(self) -> None:
        limit = Decimal('.2')
        checks = {
            ('c7a.4xlarge', 'us-west-2'): run_cost.hours_check(None, Decimal('1.25'), limit),
            ('c7a.4xlarge', 'ca-west-1'): run_cost.hours_check(None, Decimal(0), limit),
        }
        with mock.patch.object(run_cost, 'hours_checks', return_value=checks):
            self.run_browser_checks('', """
    const section = document.getElementById("hours");
    const details = section.querySelector("details");
    check(section.querySelector("p").textContent === "No AWS bill is available yet for the recorded hours.",
          "The answer explains that every row is unbilled");
    check(!section.querySelector(":scope > .scroll"), "No unbilled row is marked");
    check(!details.open && details.querySelector("summary").textContent === "All rows (1)",
          "The closed disclosure includes the unbilled row");
    details.querySelector("summary").click();
    const cells = [...details.querySelector("tbody tr").cells].map(cell => cell.textContent);
    check(cells.join("|") === "c7a.4xlarge|us-west-2|—|1.2|—", "The unbilled row keeps its recorded hours");
    check(document.querySelector("#regions [data-region='us-west-2']"), "The filter includes the unbilled region");
    const chips = id => [...document.querySelectorAll(`#${id} button`)].map(chip => chip.textContent);
    check(chips("geographies").join() === "us,eu", "Geography shows only the configured geographies");
    check(chips("region-chips").join() === "us-east-1,us-east-2,us-west-2,eu-north-1,eu-west-1",
          "The filter includes a configured region without a check and excludes an unconfigured region with a check");
""", extra_regions=('us-west-2', 'eu-north-1'))


class AwsPagePlacementScoresTests(ledger_test_support.CostFixture):
    def test_first_failed_zonal_read_shows_the_cause(self) -> None:
        region = 'us-east-2'
        request = ledger.SpotPlacementRequest(ledger.SpotPlacementScope.ZONE,
            ledger.SpotPlacementTypeSet.GATE_32_VCPU, 8, ('m7a.8xlarge',), (region,))
        failed = ledger.SpotPlacementFailure(request, 100, 'missing permission (ec2:GetSpotPlacementScores)')
        table = aws_page.placement_score_table((region,), (failed,), 100)
        self.assertEqual(table.rows, (
            (region, 'Region', 'Missing', 'Missing', 'Missing'),
            (region, 'Zones', 'Missing. Spot placement score read failed: missing permission (ec2:GetSpotPlacementScores).',
             'Missing', 'Not sampled'),
        ))

    def test_multi_region_placement_request_sends_one_outage_and_one_recovery(self) -> None:
        regions = ('us-west-2', 'us-east-2', 'eu-north-1')
        request = ledger.SpotPlacementRequest(ledger.SpotPlacementScope.REGION,
            ledger.SpotPlacementTypeSet.ALL_GATE_TYPES, 8, ('m7a.8xlarge',), regions)
        failed = ledger.SpotPlacementFailure(request, 100, 'no credentials')
        other_request = replace(request, regions=('us-east-2',))
        other_sample = ledger.SpotPlacementSample(other_request, 101, ())
        recovered = ledger.SpotPlacementSample(replace(request, regions=regions[::-1]), 102, ())
        notices: list[tuple[str, str]] = []

        def send(key: str, message: str, _settings: conf.ConfigRead) -> Literal['sent']:
            notices.append((key, message))
            return 'sent'

        def publish_reads(readings: tuple[ledger.SpotPlacementReading, ...]) -> None:
            observed_reads: dict[str, str | None] = {}
            _ = aws_page.placement_score_table(regions, readings, 102, observed_reads=observed_reads)
            aws_reads.record(self.state, observed_reads)
            aws_reads.deliver(self.state, conf.read(self.settings), notice_sender=send)

        with mock.patch.object(aws_reads, '_live_state_directory', return_value=self.state):
            publish_reads((failed,))
            publish_reads((failed, other_sample))
            self.assertEqual(len(notices), 1)
            publish_reads((failed, other_sample, recovered))
            publish_reads((failed, other_sample, recovered))
        failure, recovery = notices
        name = 'Spot placement score read (region, all_gate_types, 8 boxes, m7a.8xlarge) in eu-north-1, us-east-2, us-west-2'
        self.assertEqual(failure[1], f'{name} failed: no credentials (AwsUnavailable).')
        self.assertEqual(recovery, (f'{failure[0]}:clear', f'{name} works again.'))

    def test_page_shows_latest_median_count_and_missing_or_stale_scores(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        region, missing_region = 'us-east-2', 'eu-north-1'
        location = ledger.SpotPlacementRegion(region)
        zone = ledger.SpotPlacementZone(region, 'use2-az1')
        sizes = ('c7a.8xlarge', 'm7a.8xlarge')
        request = ledger.SpotPlacementRequest(ledger.SpotPlacementScope.REGION,
            ledger.SpotPlacementTypeSet.GATE_32_VCPU, 8, sizes, (region, missing_region))
        all_types = replace(request, type_set=ledger.SpotPlacementTypeSet.ALL_GATE_TYPES,
                            instance_types=(*sizes, 'c7a.4xlarge', 'm7a.4xlarge'))
        zonal = replace(request, scope=ledger.SpotPlacementScope.ZONE)
        failed = ledger.SpotPlacementFailure(replace(all_types, boxes=20), now, 'MaxConfigLimitExceededException')
        readings = (
            ledger.SpotPlacementSample(replace(all_types, boxes=4, instance_types=('c7a.4xlarge',)), now, ()),
            ledger.SpotPlacementSample(replace(request, boxes=20, regions=('retired-region',)), now, ()),
            ledger.SpotPlacementSample(replace(request, instance_types=sizes[::-1]), now - 3600,
                (ledger.SpotPlacementScore(location, 6),)),
            ledger.SpotPlacementSample(request, now, (ledger.SpotPlacementScore(location, 9),)),
            ledger.SpotPlacementSample(all_types, now - 3600, (ledger.SpotPlacementScore(location, 10),)),
            ledger.SpotPlacementSample(all_types, now, ()),
            ledger.SpotPlacementSample(zonal, now - 2 * 3600, (ledger.SpotPlacementScore(zone, 5),)),
            failed,
        )
        ledger.write_spot_placement_scores(self.state, readings, now)
        source = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings).read_text()
        payload = source.split('<script id="aws-prices-data" type="application/json">', 1)[1].split('</script>', 1)[0]
        data = cast(aws_page.PageData, json.loads(payload))
        scores = data['placement_scores']
        self.assertEqual(scores['title'], 'Spot placement scores')
        self.assertEqual(scores['region_axis'], 'rows')
        self.assertEqual(scores['headers'], ['Region', 'Location', '32 vCPU (8 boxes)', 'All types (8 boxes)',
                                             'All types (20 boxes)'])
        rows = {tuple(row[:2]): row[2:] for row in scores['rows']}
        refused = 'Missing (MaxConfigLimitExceededException). Spot placement score read failed: other.'
        self.assertEqual(rows[region, 'Region'], ['9 / 7.5 / 2', 'Stale: 10 / 10 / 1', refused])
        self.assertEqual(rows[missing_region, 'Region'], ['Missing', 'Missing', refused])
        self.assertEqual(rows[region, 'use2-az1'], ['Stale: 5 / 5 / 1', 'Missing', 'Not sampled'])
        self.assertNotIn(('retired-region', 'Region'), rows)
        self.assertIn('<section class="card" id="placement-scores"></section>', source)
        self.assertIn('data.placement_scores', source)
        self.assertIn('AWS scores a request with fewer than three instance types lower. '
                      + 'Compare the 32-vCPU column with recorded launch results.', source)


class AwsPageGateTimePriceTests(ledger_test_support.CostFixture):
    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the AWS table checks")
    def test_machine_sizes_show_each_step_and_the_full_run_threshold(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        east, west = 'us-east-2', 'us-west-2'
        small, large = 'c7a.4xlarge', 'c7a.8xlarge'
        self.configure_gate(f'machines={machine_entries((large, small))}\nmin_runs_per_instance_type=2\n')
        regions = [{'region': region, 'subnets': [{'id': region, 'zone': region + 'a'}]} for region in (east, west)]
        cloud_gate.save(self.state / 'gate-deployment.json', {'regions': regions})
        ledger.write_spot_prices(self.state, [
            ledger.RegionalSpotPrice(east, east + 'a', small, Decimal('.72'), now),
            ledger.RegionalSpotPrice(west, west + 'a', small, Decimal('.36'), now),
        ])
        for index, (size, step, seconds, finished) in enumerate((
                (small, 'test-all', 420, now - 7 * 86400 + 1), (small, 'test-nightly', 660, now - 900),
                (small, 'test-affected', 240, now - 800), (small, 'test-modules', 60, now - 600),
                (large, 'test-all', 900, now - 1400), (large, 'test-modules', 30, now - 210),
                (large, '', 60, now - 200), (large, 'test-all', 60, now - 7 * 86400 - 1))):
            row = {'attempt': str(index), 'mode': 'gate', 'region': east, 'instance_type': size}
            job = StepJob(step) if step else GATE_JOB_NOT_RECORDED
            cloud_gate.append_launch(self.state, {**row, 'time': finished - seconds, 'result': 'launched'}, gate_job=job)
            cloud_gate.append_launch(self.state, {**row, 'time': finished, 'result': 'finished', 'gate_s': seconds},
                                     gate_job=GATE_JOB_NOT_RECORDED)

        page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
        result = chrome_page_dom('google-chrome', page.as_uri(), (1400, 1000),
                                 arguments=('--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND'))
        result.check_returncode()
        dom = result.stdout
        section = dom.split('<section id="machine-sizes"', 1)[1].split('</section>', 1)[0]
        for label in ('Test all', 'Test affected', 'Test named', 'Total'):
            self.assertIn(f'scope="colgroup">{label}</th>', section)
        rows = [match[1] for match in re.finditer(r'<tr>(.*?)</tr>', section.split('<tbody>', 1)[1])]
        self.assertEqual(len(rows), 2)
        summary = [[unescape(re.sub('<[^>]+>', '', match[1])) for match in re.finditer(r'<td[^>]*>(.*?)</td>', row)]
                   for row in rows]
        self.assertEqual(summary, [
            ['2', '9m 00s', '$0.0540', '1', '4m 00s', '$0.0240', '1', '1m 00s', '$0.0060', '4', '5m 30s', '$0.0330'],
            ['1', '15m 00s', '—', '0', '—', '—', '1', '0m 30s', '—', '2', '7m 45s', '—'],
        ])
        self.assertIn('class="evidence enough" title="2 test all runs. 2 are needed to judge this size."', rows[0])
        self.assertIn('class="evidence" title="1 test all runs. 2 are needed to judge this size."', rows[1])
        self.assertIn('title="7 days: 18 min">9m 00s', rows[0])
        self.assertIn('title="7 days: $0.11">$0.0540', rows[0])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the gate mark check")
    def test_gate_now_marks_the_next_size_after_a_capacity_refusal(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        region, zone = 'us-east-2', 'us-east-2a'
        small, large = 'c7a.4xlarge', 'c7a.8xlarge'
        self.configure_targets('enabled.claude-aws=on\nlanes.claude-aws.claude_commands=1\n')
        self.configure_gate(f'machines={machine_entries((large, small))}\n')
        cloud_gate.save(self.state / 'gate-deployment.json', {
            'regions': [{'region': region, 'subnets': [{'id': 'subnet-fixture', 'zone': zone}]}],
        })
        ledger.write_spot_prices(self.state, [
            ledger.RegionalSpotPrice(region, zone, small, Decimal('.05'), now),
            ledger.RegionalSpotPrice(region, zone, large, Decimal('.06'), now),
        ])
        row = {'region': region, 'availability_zone': zone, 'instance_type': small, 'mode': 'gate'}
        cloud_gate.append_launch(self.state, {**row, 'attempt': 'last', 'time': now - 300, 'result': 'launched'},
                                 gate_job=StepJob('test-all'))
        cloud_gate.append_launch(self.state, {**row, 'attempt': 'last', 'time': now - 60,
                                 'result': 'finished', 'gate_s': 240}, gate_job=GATE_JOB_NOT_RECORDED)
        cloud_gate.append_launch(self.state, {**row, 'attempt': 'refusal', 'time': now - 1, 'result': 'refused',
                                 'error_code': 'InsufficientInstanceCapacity'}, gate_job=GATE_JOB_NOT_RECORDED)

        page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
        check_aws_page_in_browser(page, '', """
    const marks = [...document.querySelectorAll("#machine-sizes tbody .latest")];
    check(marks.length === 1 && marks[0].textContent === "gate now", "One row has the gate mark");
    check(marks[0].parentElement.firstChild.textContent === "c7a.8xlarge",
          "The next gate uses the size without a capacity pause");
""", (1400, 1000))

    def test_page_compares_the_lowest_run_cost_for_each_size_in_each_region(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        east, west, north = 'us-east-2', 'us-west-2', 'eu-north-1'
        candidate_only = 'eu-south-2'
        undeployed_type = 'c7i.4xlarge'
        unmeasured_type = 'c7a.2xlarge'
        slow_type = 'm7a.4xlarge'
        deployed_types = ('c7a.4xlarge', 'c7a.8xlarge', slow_type, 'm7a.8xlarge', unmeasured_type)
        _ = (self.root / 'build_steps.conf').write_text('names.gate=gate\n')
        self.text_setting('region', east)
        config = self.root / 'cloud_gate.conf'
        ledger_test_support.override_fixture_settings(config,
            f'regions={east} {west} {north}\nspot_candidate_regions={west} {east} {candidate_only}\n'
            + f'machines={machine_entries((*deployed_types, undeployed_type))}\n'
            + 'gate_wait_usd_per_minute=0.02\nmax_gate_minutes=12\n'
            + f'region_transfer_usd={json.dumps({east: 0.30, west: 0.08})}\n'
            + f'region_extra_gate_seconds={json.dumps({west: 30})}\n')
        deployment = self.state / 'gate-deployment.json'
        deployed_regions = [
            {'region': east, 'subnets': [{'id': 'subnet-east-a', 'zone': east + 'a'},
                                         {'id': 'subnet-east-c', 'zone': east + 'c'}]},
            {'region': west, 'subnets': [{'id': 'subnet-west', 'zone': west + 'a'}]},
        ]
        _ = deployment.write_text(json.dumps({'instance_types': deployed_types, 'regions': deployed_regions}))
        history: list[dict[str, object]] = []
        prices: list[ledger.RegionalSpotPrice] = []
        for size, rate, seconds, step in (('c7a.4xlarge', '0.6', 600, 'test-all'),
                                         (slow_type, '0.6', 780, 'test-nightly'),
                                         ('c7a.8xlarge', '2.4', 360, 'test-all'),
                                         ('m7a.8xlarge', '1.8', 300, 'test-all')):
            base = {'attempt': size, 'instance_type': size, 'region': east, 'mode': 'gate',
                    'gate_job': {'step': step}}
            history.extend(({**base, 'result': 'launched', 'time': now - 1000},
                            {**base, 'result': 'finished', 'time': now - 1000 + seconds, 'gate_s': seconds - 60}))
            prices.append(ledger.RegionalSpotPrice(east, east + 'a', size, Decimal(rate), now))
        full_history = tuple(history)
        for attempt, size, seconds, job in (
            ('named', slow_type, 90, {'step': 'test-modules'}),
            ('old', 'c7a.4xlarge', 900, {'kind': 'GateJobNotRecorded'}),
        ):
            base = {'attempt': attempt, 'instance_type': size, 'region': east, 'mode': 'gate', 'gate_job': job}
            history.extend(({**base, 'result': 'launched', 'time': now - 1600},
                            {**base, 'result': 'finished', 'time': now - 1600 + seconds, 'gate_s': seconds - 60}))
        prices.extend((
            ledger.RegionalSpotPrice(east, east + 'b', 'c7a.4xlarge', Decimal('0.006'), now),
            ledger.RegionalSpotPrice(east, east + 'c', 'c7a.4xlarge', Decimal('0.72'), now),
            ledger.RegionalSpotPrice(east, east + 'a', undeployed_type, Decimal('0.012'), now),
            ledger.RegionalSpotPrice(east, east + 'a', unmeasured_type, Decimal('0.1'), now),
            ledger.RegionalSpotPrice(east, east + 'b', 'm7a.4xlarge', Decimal('0.01'), now - 99999),
            ledger.RegionalSpotPrice(east, east + 'b', 'c7a.8xlarge', Decimal('0.01'), now),
            ledger.RegionalSpotPrice(east, east + 'b', 'm7a.8xlarge', Decimal('2'), now),
            ledger.RegionalSpotPrice(west, west + 'a', 'c7a.4xlarge', Decimal('0.6'), now),
            ledger.RegionalSpotPrice(west, west + 'a', 'm7a.8xlarge', Decimal('0.01'), now - 99999),
            ledger.RegionalSpotPrice(north, north + 'a', 'c7a.4xlarge', Decimal('0.01'), now),
        ))
        ledger.write_spot_prices(self.state, prices)
        history_path = self.state / 'cloud-gate-launches.jsonl'
        _ = history_path.write_text(
            ''.join(json.dumps(row) + '\n' for row in sorted(history, key=lambda row: int(str(row['time'])))))
        def publish() -> str:
            return aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings).read_text()

        def payload(source: str, name: str) -> object:
            raw = source.split(f'<script id="{name}" type="application/json">', 1)[1].split('</script>', 1)[0]
            return cast(object, json.loads(raw))

        source = publish()
        data = ledger.mapping(payload(source, 'aws-gate-time-data'))
        table = cast(aws_page.TableData, data['table'])
        self.assertEqual(table['title'], '32-vCPU gate break-even')
        self.assertEqual(table['region_axis'], 'rows')
        self.assertEqual(data['regions'], [east, west, candidate_only])
        self.assertEqual([row[0] for row in table['rows']], [east, west])
        self.assertEqual(table['rows'][0], [east, 'c7a.4xlarge', '0.6000', '10.0', '0.1000',
                                           'm7a.8xlarge', '1.8000', '5.0', '0.1500', '0.0100 or more'])
        self.assertEqual(table['rows'][1], [west, 'c7a.4xlarge', '0.6000', '10.0', '0.1900',
                                           *(['—'] * 4), 'no current price'])
        self.assertNotIn(north, source)

        page = cast(aws_page.PageData, payload(source, 'aws-prices-data'))
        gates = next(costs for costs in page['runs'] if costs['scope'] == 'gate')
        gate_prices = gates['prices'][0]
        size = 'c7a.4xlarge'
        column = gate_prices['headers'].index(size)
        prices_by_region = {row[0]: row[column] for row in gate_prices['rows']}
        end = datetime.fromtimestamp(now, UTC)
        days = conf.read(self.settings).whole('run_cost_days')
        evidence = run_cost.run_evidence(full_history, end - timedelta(days=days), end, east)
        pricing = run_cost.GateRunPricing.from_config(conf.read(config), evidence, east, ('gate',))
        for row in table['rows'][:2]:
            region = row[0]
            with self.subTest(region=region):
                self.assertEqual(prices_by_region[region], row[4])
                self.assertEqual(prices_by_region[region], f'{pricing.expected_usd(Decimal("0.6"), size, region):.4f}')
                self.assertIn({'region': region, 'summary': f'Cheapest gate: {size} in {region}, {row[4]} USD (estimate)'},
                              gates['estimates'])
        spot_prices = page['prices'][0]
        for region, instance_type, spot, gate in (
            (east, size, 0.006, '0.1000'),
            (east, undeployed_type, 0.012, 'no current gate price'),
            (west, 'm7a.8xlarge', 0.01, 'no current gate price'),
        ):
            with self.subTest(region=region, instance_type=instance_type):
                index = next(index for index, row in enumerate(spot_prices['rows']) if row[0] == region)
                self.assertEqual(spot_prices['values'][index][spot_prices['headers'].index(instance_type)], spot)
                self.assertEqual(gate_prices['rows'][index][gate_prices['headers'].index(instance_type)], gate)
        for region, instance_type in ((east, undeployed_type), (west, 'm7a.8xlarge')):
            self.assertFalse(any(entry['region'] == region and instance_type in entry['summary']
                                 for entry in gates['estimates']))
        self.assertLess(source.index('id="placement-scores"'), source.index('id="gate-time-price"'))
        self.assertIn('fill(document.getElementById("gate-time-price"), data.gateTimePrice,', source)

        east_index = next(index for index, row in enumerate(gate_prices['rows']) if row[0] == east)
        with self.subTest(gate='13 minutes above the 12-minute limit'):
            slow_column = gate_prices['headers'].index(slow_type)
            self.assertEqual(gate_prices['rows'][east_index][slow_column], 'too slow')
            self.assertIsNone(gate_prices['values'][east_index][slow_column])
            self.assertFalse(any(slow_type in entry['summary'] for entry in gates['estimates']))
        with self.subTest(gate='current price with no run history'):
            empty_column = gate_prices['headers'].index(unmeasured_type)
            self.assertEqual(gate_prices['rows'][east_index][empty_column], 'no runs')
            self.assertIsNone(gate_prices['values'][east_index][empty_column])
            self.assertNotIn([east_index, empty_column], gate_prices['not_sold'])

        with self.subTest(prices='snapshot changes between reads'):
            updated_prices = tuple(replace(price, usd_per_hour=price.usd_per_hour * Decimal('1.5'))
                                   for price in prices)
            with mock.patch.object(ledger, 'read_spot_prices', side_effect=(tuple(prices), updated_prices)) as read:
                updated_source = publish()
            updated_page = cast(aws_page.PageData, payload(updated_source, 'aws-prices-data'))
            updated_gate = updated_page['runs'][0]['prices'][0]['rows'][east_index][column]
            updated_data = ledger.mapping(payload(updated_source, 'aws-gate-time-data'))
            updated_card = cast(aws_page.TableData, updated_data['table'])
            self.assertEqual(updated_gate, '0.1000')
            self.assertEqual(updated_card['rows'][0][4], updated_gate)
            read.assert_called_once_with(self.state)

        original_config = config.read_text()
        read_inputs = run_cost.read_gate_pricing_inputs

        def record_gate_config(message: str) -> None:
            _ = ledger_test_support.git_only(['git', '-C', str(self.root), 'add', config.name], check=True)
            _ = ledger_test_support.git_only(['git', '-C', str(self.root), 'commit', '-qm', message], check=True)
            self.configure_gate('spot_candidate_regions=')

        for recovery in (False, True):
            with self.subTest(regions='configuration changes during publication', recovery=recovery):
                def read_before_config_change(directory: Path, stamp: int, values: conf.ConfigRead,
                                              policy: conf.ConfigRead, *, journal: ledger.GateLaunchHistory
                                              ) -> run_cost.GatePricingInputs:
                    inputs = read_inputs(directory, stamp, values, policy, journal=journal)
                    self.configure_gate(f'spot_candidate_regions={north}')
                    if recovery:
                        record_gate_config('Record the changed regions')
                    return inputs

                try:
                    if recovery:
                        self.commit_settings()
                        record_gate_config('Record the original regions')
                    with mock.patch.object(run_cost, 'read_gate_pricing_inputs', side_effect=read_before_config_change):
                        changed_source = publish()
                    next_page = cast(aws_page.PageData, payload(publish(), 'aws-prices-data'))
                finally:
                    _ = config.write_text(original_config)
                changed_page = cast(aws_page.PageData, payload(changed_source, 'aws-prices-data'))
                changed_gate = ledger.mapping(payload(changed_source, 'aws-gate-time-data'))
                self.assertEqual(changed_page['regions'], page['regions'])
                self.assertEqual(changed_page['prices'], page['prices'])
                self.assertEqual(changed_page['quotas'], page['quotas'])
                self.assertEqual(changed_gate, data)
                self.assertEqual(next_page['regions'], [north])

        values, policy = conf.read(config), conf.read(self.settings)
        with self.subTest(deployment='valid types with a null entry'):
            _ = deployment.write_text(json.dumps({'instance_types': [None, *deployed_types], 'regions': deployed_regions}))
            comparisons = run_cost.gate_comparisons(self.state, now, values, policy)
            small = comparisons[0].small
            self.assertIsInstance(small, run_cost.GateRunEstimate)
            assert isinstance(small, run_cost.GateRunEstimate)
            self.assertEqual(small.instance_type, size)
            self.assertEqual(small.usd_per_run, Decimal('0.1'))
            gates = spot_table.spot_tables(self.state, now, cloud_gate.settings(), settings_path=self.settings).runs[0]
            self.assertEqual(next(row[column] for row in gates.gate_prices.rows if row[0] == east), '0.1000')
        _ = deployment.write_text(json.dumps({'instance_types': deployed_types, 'regions': deployed_regions}))

        with self.subTest(history='launch before the cutoff and finish inside it'):
            cutoff = now - days * 86400
            crossing = {'attempt': 'cutoff', 'instance_type': size, 'region': east, 'mode': 'gate',
                        'gate_job': {'step': 'test-nightly'}}
            recent = [{**row, 'time': now - 460, 'gate_s': 480}
                      if row['attempt'] == slow_type and row['result'] == 'finished' else row for row in history]
            ordered = sorted(recent, key=lambda row: int(str(row['time'])))
            _ = history_path.write_text(
                json.dumps({**crossing, 'result': 'launched', 'time': cutoff - 120}) + '\n'
                + json.dumps({**crossing, 'result': 'finished', 'time': cutoff + 180, 'gate_s': 240}) + '\n'
                + ''.join(json.dumps(row) + '\n' for row in ordered))
            api = AwsCli('fixture', east, 1, execute=mock.Mock(side_effect=AssertionError('Unexpected AWS call')))
            worker = cloud_gate.GateWorker(api, ledger.CostLedger(self.state), self.settings, self.root / 'sidecar',
                                           clock=lambda: now)
            variants = run_cost.read_deployed_gate_variants(self.state, deployed_types, east)
            ranked = worker.rank_variants([row for row in variants if row.region == east
                                           and row.instance_type in (size, slow_type)], 'gate')
            self.assertEqual(ranked[0].instance_type, size)
            gates = spot_table.spot_tables(self.state, now, cloud_gate.settings(), settings_path=self.settings).runs[0]
            east_prices = next(row for row in gates.gate_prices.rows if row[0] == east)
            self.assertEqual(east_prices[column], '0.0750')
            self.assertEqual(east_prices[gates.gate_prices.headers.index(slow_type)], '0.0900')
            cheapest = next(entry for entry in gates.estimates if entry.region == east)
            self.assertEqual((cheapest.size, cheapest.usd), (ranked[0].instance_type, Decimal('0.075')))
            small = run_cost.gate_comparisons(self.state, now, values, policy)[0].small
            self.assertIsInstance(small, run_cost.GateRunEstimate)
            assert isinstance(small, run_cost.GateRunEstimate)
            self.assertEqual((small.instance_type, small.median_minutes, small.usd_per_run),
                             (cheapest.size, Decimal('7.5'), cheapest.usd))
            recorded = next(table for table in gates.tables if table.title == size)
            self.assertEqual(next(row[2:5] for row in recorded.rows if row[0] == east), ('7.5', '2', '0.0750'))

        deployment.unlink()
        unpriced = run_cost.NoPricedGateVariant()
        expected = tuple(run_cost.GateTimeComparison(region, unpriced, unpriced) for region in (east, west, north))
        for label in ('missing', 'malformed'):
            with self.subTest(deployment=label):
                if label == 'malformed':
                    _ = deployment.write_text('{"regions":[{"region":"us-east-2","subnets":"invalid"}]}')
                tables = spot_table.spot_tables(self.state, now, cloud_gate.settings(), settings_path=self.settings)
                self.assertFalse(tables.runs[0].estimates)
                self.assertTrue(all(cell == 'no current gate price' for row in tables.runs[0].gate_prices.rows
                                    for cell in row[1:]))
                comparisons = run_cost.gate_comparisons(self.state, now, conf.read(config), conf.read(self.settings))
                self.assertEqual(comparisons, expected)

    def test_expiry_keeps_measured_times_in_both_reports(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        region, small, large = 'us-east-2', 'c7a.4xlarge', 'c7a.8xlarge'
        self.text_setting('region', region)
        self.configure_gate(f'regions={region}\nspot_candidate_regions={region}\nmachines={machine_entries((small, large))}\n'
                            + 'max_gate_minutes=20\ngate_wait_usd_per_minute=0\n')
        zone = region + 'a'
        _ = (self.state / 'gate-deployment.json').write_text(json.dumps({'regions': [
            {'region': region, 'subnets': [{'id': 'subnet-fixture', 'zone': zone}]},
        ]}))
        ledger.write_spot_prices(self.state, [ledger.RegionalSpotPrice(region, zone, size, Decimal(rate), now)
                                             for size, rate in ((small, '.2'), (large, '.6'))])
        policy = conf.read(self.settings)
        start = now - 86400 * policy.whole('run_cost_days')
        rows: list[dict[str, object]] = []
        for attempt, size, launched, duration, result, job_fields in (
            ('small-finished', small, start + 30, 900, 'finished', {'gate_job': {'step': 'test-all'}}),
            ('large-finished', large, now - 2300, 600, 'finished', {'gate_job': {'step': 'test-nightly'}}),
            ('small-expired', small, start - 60, 1170, run_cost.EXPIRED_RESULT, {'gate_job': {'step': 'test-all'}}),
            ('small-named', small, now - 1800, 120, 'finished', {'gate_job': {'step': 'test-modules'}}),
            ('large-old', large, now - 1700, 900, 'finished', {}),
        ):
            launch: dict[str, object] = {'attempt': attempt, 'instance_type': size, 'region': region, 'mode': 'gate',
                                        'time': launched, 'result': 'launched', **job_fields}
            outcome = {**launch, 'time': launched + duration, 'result': result}
            if result == 'finished':
                outcome['gate_s'] = duration - 60
            rows.extend((launch, outcome))
        book = ledger.CostLedger(self.state)
        _ = book.launch_history_path.write_text(''.join(json.dumps(row) + '\n'
                                               for row in sorted(rows, key=lambda row: int(str(row['time'])))))
        values = conf.read(self.root / 'cloud_gate.conf')
        inputs = run_cost.read_gate_pricing_inputs(self.state, now, values, policy)
        api = AwsCli('fixture', region, 1, execute=mock.Mock(side_effect=AssertionError('Unexpected AWS call')))
        worker = cloud_gate.GateWorker(api, book, self.settings, self.root / 'sidecar', clock=lambda: now)
        self.assertEqual([variant.instance_type for variant in worker.rank_variants(inputs.deployed, 'gate')], [large])

        comparisons = run_cost.gate_comparisons(self.state, now, values, policy, gate_pricing=inputs)
        comparison_row, = aws_page.gate_time_price_table(comparisons).rows
        gates = spot_table.spot_tables(self.state, now, cloud_gate.settings(),
            settings_path=self.settings, gate_pricing=inputs).runs[0]
        small_runs = next(table for table in gates.tables if table.title == small)
        self.assertEqual(small_runs.rows[0][2:5], ('17.2', '2', '0.0575'))
        self.assertEqual(comparison_row[3:5], (small_runs.rows[0][2], small_runs.rows[0][4]))
        self.assertEqual(comparison_row[7:], ('10.0', '0.1000', '0.0059 or more'))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the AWS refresh check")
    def test_page_refresh_redraws_prices_regions_and_saved_quota_requests(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        self.configure_gate('spot_candidate_regions=us-east-2 us-west-2')
        before = spot_table.Table('Break-even', ('Region', 'USD/min'), frozenset({1}),
                                  (('us-east-2', '0.0100'),), 'rows')
        after = replace(before, rows=(('us-east-2', '0.0900'), ('test-new-region', 'no current price')))
        with mock.patch.object(aws_page, 'gate_time_price_table', side_effect=(before, after)):
            first = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
            request = quota_requests.OpenQuotaRequest('us-east-2', 'L-FIXTURE', 'Fixture Spot',
                '32', 'PENDING', '', '')
            quota_requests.save(self.state, {request.quota: (request,)}, now + 1, complete=True)
            self.configure_gate('spot_candidate_regions=us-east-2 test-new-region')
            second = aws_page.publish(self.state, now + 1, self.root / 'next-page',
                                      settings_path=self.settings).read_text()
        browser = Chrome(self.root)
        self.addCleanup(browser.close)
        session = browser.session
        _ = browser.command('Network.enable', {}, session)
        _ = browser.command('Network.setBlockedURLs', {'urls': ['http://*', 'https://*']}, session)
        browser.navigate(first.as_uri())
        expression = """
(async second => {
    function check(condition, message) { if (!condition) throw new Error(message); }
    const submitted = [];
    window.fetch = async (path, options) => {
      if (path === location.pathname) return {ok: true, text: async () => second};
      if (options.method !== "POST") return {ok: true, json: async () => ({token: "fixture"})};
      const {amounts} = JSON.parse(options.body.get("amounts"));
      submitted.push(amounts);
      return {ok: true, json: async () => ({amounts})};
    };
    const table = document.getElementById("gate-time-price");
    const requests = document.getElementById("quota-requests");
    const status = document.getElementById("amount-status");
    check(table.textContent.includes("0.0100"), "The first price is visible");
    check(requests.textContent.includes("No saved quota requests"), "The first page has no requests");
    document.getElementById("region-toggle").click();
    editAmounts();
    amountDrafts.set("us-east-2", "32");
    amountDrafts.set("us-west-2", "0");
    await saveAmounts();
    check(status.textContent.includes("us-west-2"), "The invalid amount names the region");

    const result = await loadAws();
    check(result.readAt === data.read_at, "The refresh reports the new read time");
    check(!table.textContent.includes("0.0100") && table.textContent.includes("0.0900")
          && table.textContent.includes("test-new-region"), "The price table shows the new data");
    const regions = document.getElementById("regions");
    const chips = document.getElementById("region-chips");
    check(!regions.hidden && chips.querySelector("[data-region='test-new-region']")
          && !chips.querySelector("[data-region='us-west-2']"), "The open popup shows the new regions");
    check(requests.textContent.includes("Fixture Spot") && requests.textContent.includes("PENDING"),
          "The open quota request appears");
    check(!status.textContent.includes("us-west-2"), "The old validation message clears");
    await saveAmounts();
    check(JSON.stringify(submitted) === JSON.stringify([{standard: {"us-east-2": 32}, gpu: {}}]),
          "Save sends the remaining region's amount");
    return true;
})(""" + json.dumps(second) + ')'
        result = browser.command('Runtime.evaluate', {'expression': expression, 'awaitPromise': True,
                                                       'returnByValue': True}, session)
        self.assertNotIn('exceptionDetails', result, result)
        self.assertIs(cast(dict[str, object], result['result']).get('value'), True)


class AwsWaitingQuotaTests(ledger_test_support.CostFixture):
    def test_page_shows_open_requests_and_links_from_the_saved_record(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        request = quota_requests.OpenQuotaRequest('us-east-1', 'L-FIXTURE', 'Fixture Spot & GPU',
            '32', 'CASE_OPENED', 'fixture-case-id', '2026-01-15T10:00:00+00:00')
        quota_requests.save(self.state, {request.quota: (request,)}, now, complete=True)
        with mock.patch.dict(os.environ, {'USER_ZONE': 'America/New_York'}):
            page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
        html = page.read_text(encoding='utf-8')
        block = html.split('<h3 id="waiting-quota-title">Waiting on you</h3>', 1)[1].split('</section>', 1)[0]
        self.assertIn('Record updated 2026-01-15 07:00:00 EST.', block)
        self.assertIn('See the case list for the case status.', unescape(re.sub(r'<[^>]+>', '', block)))
        self.assertIn('<td>us-east-1</td>', block)
        self.assertIn(f'<a href="{console_help.quota_page_url(request.region, request.quota_code)}">Fixture Spot &amp; GPU</a>', block)
        self.assertIn('<td class="n">32</td><td>CASE_OPENED</td><td>2026-01-15 05:00:00 EST</td>', block)
        self.assertIn(f'<a href="{console_help.CASE_LIST_URL}">case list</a>', block)
        self.assertNotIn('fixture-case-id', html)

    def test_waiting_requests_are_visible_before_closed_quota_help(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        request = quota_requests.OpenQuotaRequest('us-east-1', 'L-FIXTURE', 'Fixture Spot',
            '32', 'PENDING', '', '')
        quota_requests.save(self.state, {request.quota: (request,)}, now, complete=True)
        page = aws_page.publish(self.state, now, self.root / 'page', settings_path=self.settings)
        section = page.read_text(encoding='utf-8').split('<section class="card" id="prices-quotas">', 1)[1]
        visible, details = section.split('<details id="quota-help">', 1)
        self.assertIn('id="quota-requests"', visible)
        self.assertIn('Waiting on you', visible)
        self.assertNotIn('Waiting on you', details.split('</details>', 1)[0])

    def test_waiting_requests_use_shared_words_and_one_case_link(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        request = quota_requests.OpenQuotaRequest('us-east-1', 'L-FIXTURE', 'Fixture Spot',
            '32', 'PENDING', '', '')
        quota_requests.save(self.state, {request.quota: (request, request)}, now, complete=True)
        with (mock.patch.object(console_help, 'WAITING_QUOTA_HEADING', 'Fixture heading', create=True),
              mock.patch.object(console_help, 'QUOTA_CASE_STATUS', 'Open {case_list} for details.', create=True),
              mock.patch.object(console_help, 'CASE_LIST_LABEL', 'fixture cases', create=True)):
            block = aws_page.waiting_quota_requests(self.state, configured_regions={'us-east-1'})
        self.assertIn('>Fixture heading</h3>', block)
        self.assertIn(f'Open <a href="{console_help.CASE_LIST_URL}">fixture cases</a> for details.', block)
        self.assertEqual(block.count(console_help.CASE_LIST_URL), 1)
        self.assertNotIn('<th>Cases</th>', block)

    def test_page_has_no_list_without_open_requests(self) -> None:
        now = ledger_test_support.instant('2026-01-15T12:00:00Z')
        folder = self.root / 'page'
        page = aws_page.publish(self.state, now, folder, settings_path=self.settings)
        missing = page.read_text(encoding='utf-8')
        self.assertIn('No saved quota requests.', missing)
        self.assertNotIn('Waiting on you', missing)
        quota_requests.save(self.state, {}, now, complete=True)
        page = aws_page.publish(self.state, now, folder, settings_path=self.settings)
        closed = page.read_text(encoding='utf-8')
        self.assertNotIn('Waiting on you', closed)
        self.assertIn('<div id="quota-requests"></div>', closed)
