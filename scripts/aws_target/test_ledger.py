"""Cost evidence must survive retries and refuse unsafe spending."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import closing, contextmanager, redirect_stderr
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
import fcntl
import functools
from functools import partial
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import time
from types import SimpleNamespace
from typing import Literal, cast, override
from unittest import mock
import unittest
from zoneinfo import ZoneInfo

from scripts.alerts import active, switch
from scripts.aws_target import (
    aws_target, aws_trial, cloud_gate_run, config, key_refusal, ledger, measurement, paid_calls, run_cost, spend, teardown,
)
from scripts.aws_target.controller_lock import control_lock
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope, OutsideDailyLimit
from scripts.aws_target.ledger import send_limit_event
from scripts.aws_target.ledger_test_support import (
    AwsSettingsFixture, CostFixture, account_reply, charge_readings, git_only, instant, write_settled_bill,
)
from scripts.build_queue import aws_bill_categories, memory_feed
from scripts.build_targets import target_config
from scripts.buildlog import aws_costs, store
from scripts.lib import atomic_file, conf, process_stop
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, sync_folder, write_text_atomic
from scripts.lib.file_lock import LockAvailability, LockResult, exclusive, probe_existing_exclusive
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message import send
from scripts.production import duty_alert, staff
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.test_times import show

COST_HOLDER = duty_holder_fixture(staff.Duty.AWS_COST_CHANGES, "cost-holder")
LIMIT_HOLDER = duty_holder_fixture(staff.Duty.AWS_NOTICES, "limit-holder")


class FixtureEnvironmentTests(unittest.TestCase):
    def test_the_fixture_hides_the_live_run_slice(self) -> None:
        live = "builds-detached-live.slice"
        with mock.patch.dict(os.environ, {process_stop.DETACHED_SLICE_ENV: live}):
            fixture = AwsSettingsFixture()
            fixture.setUp()
            try:
                self.assertNotIn(process_stop.DETACHED_SLICE_ENV, os.environ)
            finally:
                fixture.doCleanups()
            self.assertEqual(os.environ[process_stop.DETACHED_SLICE_ENV], live)


class AccountRevisionTests(unittest.TestCase):
    directory: Path = Path()
    path: Path = Path()

    @override
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.directory / ledger.GATE_BOOKING_HISTORY_NAME
        history = ledger._GateBookingHistory(self.directory)  # pyright: ignore[reportPrivateUsage]
        history.write('epoch', ())

    def save(self, document: dict[str, object]) -> str:
        history = ledger._GateBookingHistory(self.directory)  # pyright: ignore[reportPrivateUsage]
        return history.write_account('epoch', document)

    def test_revisions_keep_exact_json_and_reuse_previous_values(self) -> None:
        allowance = {'27': '12.5000'}
        first: dict[str, object] = {'archive_allowances': allowance, 'name': '雪🎵', 'large': 2**100,
                                    'float': -1.2345678901234567e-123, 'empty': None, 'nested': [True, False, -0.0]}
        documents: list[dict[str, object]] = [first, dict(reversed(first.items())), {'name': 'other'}, {},
                                             first, {'clé': '東京', 'a.b': 1, 'quote"': 'value'}]
        revisions = [self.save(document) for document in documents]
        with closing(sqlite3.connect(self.path)) as db:
            for revision, document in zip(revisions, documents, strict=True):
                expected = json.dumps(document, separators=(',', ':'))
                sql = 'SELECT evidence FROM account_revisions WHERE epoch=? AND revision=?'
                row = cast(tuple[str] | None, db.execute(sql, ('epoch', revision)).fetchone())
                self.assertEqual(row, (expected,))
            self.assertEqual(db.execute("SELECT json_extract(evidence, '$.archive_allowances') FROM account_revisions "
                                        + "WHERE epoch=? AND revision=?", ('epoch', revisions[0])).fetchone(),
                             (json.dumps(allowance, separators=(',', ':')),))
            self.assertEqual(db.execute("SELECT type FROM sqlite_schema WHERE name='account_revisions'").fetchone(), ('view',))
            self.assertEqual(db.execute('SELECT count(*) FROM account_parts').fetchone(), (10,))

    def test_full_table_keeps_working(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE account_revisions (epoch TEXT NOT NULL, revision TEXT NOT NULL, '
                       + 'evidence TEXT NOT NULL, PRIMARY KEY (epoch, revision))').close()
            revision = self.save({'n': 1})
            self.assertEqual(db.execute('SELECT * FROM account_revisions').fetchall(), [('epoch', revision, '{"n":1}')])
            self.assertEqual(db.execute("SELECT type FROM sqlite_schema WHERE name='account_revisions'").fetchone(), ('table',))

    def test_duplicate_revision_keeps_the_original(self) -> None:
        revision = self.save({'n': 1})
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute('INSERT INTO account_revisions VALUES (?, ?, ?)', ('epoch', revision, '{"n":2}')).close()
            self.assertEqual(db.execute('SELECT * FROM account_revisions').fetchall(), [('epoch', revision, '{"n":1}')])

    def test_old_and_new_processes_write_the_same_view(self) -> None:
        seed = self.save({})
        script = """
import json, sqlite3, sys
from pathlib import Path
from scripts.aws_target import ledger
path, writer = Path(sys.argv[1]), sys.argv[2]
history = ledger._GateBookingHistory(path.parent)
db = sqlite3.connect(path)
print('ready', flush=True)
input()
for number in range(40):
    epoch = 'epoch'
    document = {'writer': writer, 'number': number}
    if writer == 'old':
        revision = str(number)
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS account_revisions (
                epoch TEXT NOT NULL, revision TEXT NOT NULL, evidence TEXT NOT NULL,
                PRIMARY KEY (epoch, revision)
            )''').close()
            db.execute('INSERT INTO account_revisions VALUES (?, ?, ?)',
                       (epoch, revision, json.dumps(document, separators=(',', ':')))).close()
    else:
        revision = history.write_account(epoch, document)
    print(revision)
"""
        def start(writer: str) -> subprocess.Popen[str]:
            return subprocess.Popen([sys.executable, '-c', script, str(self.path), writer],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        expected = {seed: '{}'}
        with start('old') as old, start('new') as new:
            for process in (old, new):
                assert process.stdout is not None
                self.assertEqual(cast(str, process.stdout.readline()).strip(), 'ready')
            for process in (old, new):
                assert process.stdin is not None
                _ = process.stdin.write('go\n')
                process.stdin.flush()
            for writer, process in (('old', old), ('new', new)):
                assert process.stdout is not None
                self.assertEqual(process.wait(timeout=30), 0)
                revisions = cast(str, process.stdout.read()).splitlines()
                self.assertEqual(len(revisions), 40)
                for number, revision in enumerate(revisions):
                    expected[revision] = json.dumps({'writer': writer, 'number': number}, separators=(',', ':'))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(len(expected), 81)
            self.assertEqual(db.execute("SELECT type FROM sqlite_schema WHERE name='account_revisions'").fetchone(), ('view',))
            self.assertCountEqual(db.execute("SELECT revision,evidence FROM account_revisions WHERE epoch='epoch'").fetchall(),
                                  list(expected.items()))

    def test_process_exit_in_mapping_insert_rolls_back_all_three_tables(self) -> None:
        revision = self.save({'n': 1})
        script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.create_function('stop_now', 0, lambda: os._exit(74))
db.execute('CREATE TEMP TRIGGER stop_insert AFTER INSERT ON account_revision_parts BEGIN SELECT stop_now(); END')
db.execute('INSERT INTO account_revisions VALUES (?, ?, ?)', ('epoch', 'lost', '{"n":2,"extra":3}'))
"""
        result = subprocess.run([sys.executable, '-c', script, str(self.path)], timeout=30, check=False)
        self.assertEqual(result.returncode, 74)
        with closing(sqlite3.connect(self.path)) as db:
            for table in ('account_revision_ids', 'account_parts', 'account_revision_parts'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone(), (1,), table)
            self.assertEqual(db.execute('SELECT * FROM account_revisions').fetchall(), [('epoch', revision, '{"n":1}')])


@contextmanager
def history_statements() -> Generator[list[str]]:
    """Record each SQL statement that reads the ended booking history."""
    statements: list[str] = []
    history_type = ledger._GateBookingHistory  # pyright: ignore[reportPrivateUsage]
    read = history_type._reader  # pyright: ignore[reportPrivateUsage]

    @contextmanager
    def traced(history: ledger._GateBookingHistory) -> Generator[sqlite3.Connection]:  # pyright: ignore[reportPrivateUsage]
        with read(history) as db:
            db.set_trace_callback(statements.append)
            yield db

    with mock.patch.object(history_type, '_reader', traced):
        yield statements


FULL_BOOKING_COUNT = 'count(DISTINCT booking_number)'
SAVED_SUMMARY = 'SELECT bookings, last_number, longest_seconds, checksum FROM ended_booking_summary'
OLDER_BOOKING_INSERT = '''INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(booking_id) DO UPDATE SET usage_start = excluded.usage_start,
        usage_end = excluded.usage_end, seconds = excluded.seconds,
        region = excluded.region, instance_type = excluded.instance_type,
        outcome = excluded.outcome, reservation = excluded.reservation
    WHERE coalesce(json_extract(bookings.reservation, '$.close_revision'), -1)
        < json_extract(excluded.reservation, '$.close_revision')
    AND json_extract(bookings.reservation, '$.close_identity')
        IS NOT json_extract(excluded.reservation, '$.close_identity')'''


class EndedBookingSummaryTests(CostFixture):
    """Each day before today has a bill. Only the first day also has a floor above its bill."""

    day: int = 86400
    start: int = instant('2026-01-15T00:00:00+00:00')
    now: int = start + 4 * day + 3600
    longest: int = 30 * 3600
    path: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.text_setting('accounting_zone', 'UTC')
        self.path = self.state / ledger.GATE_BOOKING_HISTORY_NAME
        absent = self.box(3, 'absent', self.start + 200, 0)
        absent = replace(absent, reservation=replace(absent.reservation, state=ledger.GateAbsent(self.start + 3 * self.day)))
        self.write(
            # The longest box starts in the last second of the floor period.
            self.box(1, 'crossing', self.start + self.day - 1, self.longest),
            self.box(2, 'backwards', self.start + 100, -50), absent,
            self.box(4, 'later', self.start + 2 * self.day, 60),
            self.box(5, 'today', self.start + 4 * self.day + 60, 60))

    def box(self, number: int, attempt: str, at: int, seconds: int, *,
            claim: str = '') -> ledger._GateStartBooking:  # pyright: ignore[reportPrivateUsage]
        return ledger._GateStartBooking(number, ledger.GateReservation(  # pyright: ignore[reportPrivateUsage]
            attempt, at, at + 600, Decimal(1), Decimal(0), ledger.GateTerminated(at + seconds, 'i-' + attempt),
            instance_type='m7a.4xlarge', region='us-east-2', placement_claim=claim))

    def open_box(self, number: int, attempt: str, instance: str) -> ledger._GateStartBooking:  # pyright: ignore[reportPrivateUsage]
        booking = self.box(number, attempt, self.start + self.day - 1, 0)
        return replace(booking, reservation=replace(booking.reservation, state=ledger.GateRunning(instance)))

    def write(self, *bookings: ledger._GateStartBooking,  # pyright: ignore[reportPrivateUsage]
              source: tuple[int, ledger._GateStartBooking] | None = None) -> None:  # pyright: ignore[reportPrivateUsage]
        ledger._GateBookingHistory(self.state).write('epoch', bookings, source=source)  # pyright: ignore[reportPrivateUsage]

    def spending(self, last: int, *opened: ledger._GateStartBooking) -> list[str]:  # pyright: ignore[reportPrivateUsage]
        """Name the ended bookings that a cost check selects."""
        bills = tuple(ledger.ChargeRead(datetime.fromtimestamp(at, UTC).date().isoformat(), self.now, at, at + self.day,
                                        Decimal(10), Decimal(0), Decimal(0))
                      for at in range(instant('2026-01-01T00:00:00+00:00'), self.start + 4 * self.day, self.day))
        floor = ledger.CostReconciliation(self.now, self.start, self.start + self.day, Decimal(10), 'Cost Explorer',
            established_days=(ledger.EstablishedDayCost('2026-01-15', Decimal(21)),))
        record = ledger._GateStartRecord('epoch', 0, last, 'inputs', self.now, opened, {}, {}, {})  # pyright: ignore[reportPrivateUsage]
        selected = ledger._GateBookingHistory(self.state).for_spending(  # pyright: ignore[reportPrivateUsage]
            record, config.read_settings(self.settings), self.now, bills, set(), (floor,))
        return [row.reservation.attempt for row in selected]

    def assert_spending(self, expected: list[str], last: int, *opened: ledger._GateStartBooking,  # pyright: ignore[reportPrivateUsage]
                        full_count: bool) -> None:
        with history_statements() as statements:
            self.assertEqual(self.spending(last, *opened), expected)
        self.assertEqual(any(FULL_BOOKING_COUNT in statement for statement in statements), full_count)

    def change(self, statement: str, *values: object) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(statement, values).close()

    def summaries(self) -> list[tuple[int, int, int, str]]:
        with closing(sqlite3.connect(self.path)) as db:
            return cast(list[tuple[int, int, int, str]], db.execute(SAVED_SUMMARY).fetchall())

    def test_floor_period_keeps_the_longest_box_across_midnight(self) -> None:
        (bookings, last_number, longest, _), = self.summaries()
        self.assertEqual((bookings, last_number, longest), (5, 5, self.longest))
        with history_statements() as statements:
            self.assertEqual(self.spending(5), ['crossing', 'backwards', 'today'])
        period_end = self.start + self.day
        floor_reads = [statement for statement in statements if f'usage_start < {period_end}' in statement]
        self.assertEqual(len(floor_reads), 1)
        self.assertIn(f'usage_end < {period_end + self.longest}', floor_reads[0])
        self.assertFalse(any(FULL_BOOKING_COUNT in statement for statement in statements))

    def test_absent_or_damaged_summary_gives_the_full_count(self) -> None:
        for damage in ('DELETE FROM ended_booking_summary',
                       "UPDATE ended_booking_summary SET epoch = 'other'",
                       'UPDATE ended_booking_summary SET bookings = 4',
                       "UPDATE ended_booking_summary SET bookings = 'five'",
                       'UPDATE ended_booking_summary SET last_number = 4',
                       'UPDATE ended_booking_summary SET longest_seconds = 0',
                       'UPDATE ended_booking_summary SET longest_seconds = 1.5',
                       "UPDATE ended_booking_summary SET checksum = 'damaged'",
                       'DROP TABLE ended_booking_summary'):
            with self.subTest(damage=damage):
                self.write()
                self.assert_spending(['crossing', 'backwards', 'today'], 5, full_count=False)
                self.change(damage)
                self.assert_spending(['crossing', 'backwards', 'today'], 5, full_count=True)

    def test_close_after_a_lost_summary_table_saves_it_again(self) -> None:
        self.change('DROP TABLE ended_booking_summary')
        self.write(self.box(6, 'last', self.start + 4 * self.day + 200, 60))
        (bookings, last_number, longest, _), = self.summaries()
        self.assertEqual((bookings, last_number, longest), (6, 6, self.longest))
        self.assert_spending(['crossing', 'backwards', 'today', 'last'], 6, full_count=False)

    def test_absent_trigger_gives_the_full_count(self) -> None:
        healthy = self.path.read_bytes()
        later_end = f'usage_end + {self.longest}'
        # SQLite does not start the DELETE trigger for a row that REPLACE removes.
        replacement = ('INSERT OR REPLACE INTO bookings SELECT booking_id, epoch, booking_number, attempt, placement_claim, '
                       + f'usage_start, {later_end}, seconds, region, instance_type, outcome, reservation '
                       + "FROM bookings WHERE attempt = 'crossing'")
        for trigger, change in (
                ('ended_booking_insert', replacement),
                ('ended_booking_update', f"UPDATE bookings SET usage_end = {later_end} WHERE attempt = 'crossing'")):
            with self.subTest(trigger=trigger):
                _ = self.path.write_bytes(healthy)
                self.change(f'DROP TRIGGER {trigger}')
                self.change(change)
                self.assertEqual(len(self.summaries()), 1)
                self.assert_spending(['crossing', 'backwards', 'today'], 5, full_count=True)
        with self.subTest(trigger='ended_booking_delete'):
            _ = self.path.write_bytes(healthy)
            self.change('DROP TRIGGER ended_booking_delete')
            self.change("DELETE FROM bookings WHERE attempt = 'later'")
            self.assertEqual(len(self.summaries()), 1)
            with self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended bookings'):
                _ = self.spending(5)

    def test_summary_does_not_hide_a_lost_booking_or_an_older_history(self) -> None:
        older = self.path.read_bytes()
        self.write(self.box(6, 'last', self.start + 4 * self.day + 200, 60))
        self.assert_spending(['crossing', 'backwards', 'today', 'last'], 6, full_count=False)
        # The start record can name fewer bookings than the history holds.
        self.assert_spending(['crossing', 'backwards', 'today'], 5, full_count=True)
        self.change("DELETE FROM bookings WHERE attempt = 'later'")
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended bookings'):
            _ = self.spending(6)
        _ = self.path.write_bytes(older)
        self.assert_spending(['crossing', 'backwards', 'today'], 5, full_count=False)
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended bookings'):
            _ = self.spending(6)

    def test_insert_by_an_older_program_removes_the_summary(self) -> None:
        other = self.state / 'other'
        other.mkdir()
        longer = self.box(6, 'longer', self.start + self.day - 1, 2 * self.longest)
        ledger._GateBookingHistory(other).write('epoch', (longer,))  # pyright: ignore[reportPrivateUsage]
        with closing(sqlite3.connect(other / ledger.GATE_BOOKING_HISTORY_NAME)) as db:
            row = cast(tuple[object, ...], db.execute('SELECT * FROM bookings').fetchone())
        self.change(OLDER_BOOKING_INSERT, *row)
        self.assertEqual(self.summaries(), [])
        self.assert_spending(['crossing', 'backwards', 'today', 'longer'], 6, full_count=True)
        self.write()
        self.assert_spending(['crossing', 'backwards', 'today', 'longer'], 6, full_count=False)

    def test_new_close_evidence_updates_the_longest_time(self) -> None:
        at = self.start + self.day - 1
        for revision, seconds in ((1, 60), (2, 2 * self.longest)):
            self.write(self.box(6, 'closed', at, seconds), source=(revision, self.open_box(6, 'closed', f'i-{revision}')))
            (bookings, last_number, longest, _), = self.summaries()
            self.assertEqual((bookings, last_number, longest), (6, 6, max(self.longest, seconds)))
            self.assert_spending(['crossing', 'backwards', 'today', 'closed'], 6, full_count=False)

    def test_error_before_the_summary_keeps_the_previous_history(self) -> None:
        previous = self.summaries()
        with (mock.patch.object(ledger, '_report_digest', side_effect=sqlite3.OperationalError('fixture')),
              self.assertRaisesRegex(ledger.LedgerUnavailable, 'fixture')):
            self.write(self.box(6, 'lost', self.start, 60))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM bookings WHERE attempt = 'lost'").fetchone(), (0,))
        self.assertEqual(self.summaries(), previous)
        self.assert_spending(['crossing', 'backwards', 'today'], 5, full_count=False)

    def test_booking_in_history_and_open_in_json_counts_once(self) -> None:
        both = self.open_box(5, 'today', 'i-today')
        self.assert_spending(['crossing', 'backwards'], 5, both, full_count=False)
        self.assert_spending(['crossing', 'backwards'], 6, both, self.open_box(6, 'new', 'i-new'), full_count=False)
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended bookings'):
            _ = self.spending(6, both)

    def test_claim_lookup_uses_an_index_for_each_name(self) -> None:
        self.write(self.box(6, 'claim', self.start, 60, claim='claim'),
                   self.box(7, 'retry', self.start, 60, claim='claim'))
        record = ledger._GateStartRecord('epoch', 0, 7, 'inputs', self.now, (), {}, {}, {})  # pyright: ignore[reportPrivateUsage]
        history = ledger._GateBookingHistory(self.state)  # pyright: ignore[reportPrivateUsage]
        with history_statements() as statements:
            self.assertEqual([row.number for row in history.ended_claims(record, 'claim')], [6, 7])
            self.assertEqual([row.number for row in history.ended_claims(record, 'retry')], [7])
        self.assertEqual(len(statements), 2)
        with closing(sqlite3.connect(self.path)) as db:
            for statement in statements:
                steps = cast(list[tuple[int, int, int, str]], db.execute('EXPLAIN QUERY PLAN ' + statement).fetchall())
                reads = [step[3] for step in steps if 'bookings' in step[3]]
                self.assertEqual(len(reads), 2, reads)
                self.assertTrue(any('(epoch=? AND attempt=?)' in read for read in reads), reads)
                self.assertTrue(any('(epoch=? AND placement_claim=?)' in read for read in reads), reads)


class LedgerTests(CostFixture):
    book: ledger.CostLedger = ledger.CostLedger(Path())
    notices: list[ledger.LimitEvent] = []
    start: int = instant("2026-01-15T00:00:00+00:00")

    @override
    def setUp(self) -> None:
        super().setUp()
        self.configure_targets('enabled.claude-aws=on\n')
        _ = self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((COST_HOLDER, LIMIT_HOLDER))))
        self.book = ledger.CostLedger(self.state)
        self.notices = []
        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=git_only))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(self.state)})))

    def inventory(self, at: int, monthly: str = "0") -> None:
        self.book.record_inventory(ledger.ResourceInventory(
            at, (ledger.PricedResource("retained-storage", Decimal(monthly)),), "priced fixture inventory"))

    def test_spend_report_names_the_source_of_today_and_an_unreadable_bill(self) -> None:
        today = '2026-01-15'
        now = self.start + 3600
        yesterday = self.start - 86400
        self.inventory(yesterday, '31')
        self.observe(yesterday, 'terminated')
        bill = ledger.ChargeRead('2026-01-14', self.start, yesterday, self.start,
                                 Decimal(3), Decimal(0), Decimal(0))
        with mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state):
            for source in ('estimated from configured prices', 'estimated from the newest bill'):
                with self.subTest(source=source):
                    if source == 'estimated from the newest bill':
                        self.write_complete_bill_fixture(bill)
                    full = spend.read_spend(self.settings, self.state, now, today)
                    assert isinstance(full, spend.Spend), full
                    day = next(day for day in full.days if day.day == today)
                    self.assertEqual(day.source, source)
            _ = (self.state / 'charges' / '2026-01-14.json').write_text('invalid')
            full = spend.read_spend(self.settings, self.state, now, today)
            self.assertIsInstance(full, config.MeasurementUnavailable)

    def test_spend_days_read_only_the_bookings_and_launches_in_scope(self) -> None:
        first = instant('2026-02-01T00:00:00Z')
        now = first + 86400 + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        settings = config.read_settings(self.settings)
        recent = ledger.GateReservation('recent', first + 3600, first + 7200, Decimal(1), Decimal('.08'),
            ledger.GateTerminated(first + 7200, 'i-recent'), 'm7a.4xlarge', region='us-east-2')
        crossing = replace(recent, attempt='crossing', at=first - 1800,
                           state=ledger.GateTerminated(first + 1800, 'i-crossing'))
        old = replace(recent, attempt='old', at=self.start, expires=self.start + 3600,
                      state=ledger.GateTerminated(self.start + 3600, 'i-old'))
        with self.book.transaction() as state:
            state.gate_reservations.extend((old, crossing, recent))
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        for row in (old, crossing, recent):
            store.append_line(book.launch_history_path, {'attempt': row.attempt, 'time': row.at,
                'result': 'launched', 'instance_type': row.instance_type})
        _ = ledger.GateSpendingReader(staging).read_pricing_launch_history()

        history_type = ledger._GateBookingHistory  # pyright: ignore[reportPrivateUsage]

        def full_history(history: ledger._GateBookingHistory, record: ledger._GateStartRecord,  # pyright: ignore[reportPrivateUsage]
                         _since: int, _attempts: Sequence[str], *, page: object = None
                         ) -> tuple[ledger._GateStartBooking, ...]:  # pyright: ignore[reportPrivateUsage]
            self.assertIsNone(page)
            return history.read(record)

        with mock.patch.object(history_type, 'for_report', autospec=True, side_effect=full_history):
            expected = book.spend_days(settings, now)
        self.assertEqual((expected[0].day, expected[0].runs, expected[0].parts.machine),
                         ('2026-02-01', 1, Decimal('1.5')))

        decode = ledger._decode_gate_reservation  # pyright: ignore[reportPrivateUsage]

        def decode_booking(item: dict[str, object], attempt: str) -> ledger.GateReservation:
            self.assertNotEqual(attempt, old.attempt)
            return decode(item, attempt)

        with (ThreadPoolExecutor(max_workers=1) as worker,
              mock.patch.object(history_type, 'read', side_effect=AssertionError('full booking history')),
              mock.patch.object(ledger, '_decode_gate_reservation', side_effect=decode_booking),
              mock.patch.object(ledger._GateJournalIndex, 'history',  # pyright: ignore[reportPrivateUsage]
                                side_effect=AssertionError('full launch index')),
              mock.patch.object(ledger._JournalAppend, 'rows',  # pyright: ignore[reportPrivateUsage]
                                side_effect=AssertionError('full launch journal'))):
            self.assertEqual(worker.submit(book.spend_days, settings, now).result(), expected)

    def test_kept_report_days_match_full_reads_and_reprice_a_corrected_bill(self) -> None:
        start = instant('2026-03-08T00:00:00Z')
        end = start + 86400
        now = end + 86400
        self.text_setting('accounting_zone', 'America/New_York')
        self.inventory(start - 86400)
        self.observe(start - 86400, 'terminated')
        past = ledger.GateReservation('past', start + 1800, start + 3600, Decimal('.47'), Decimal(0),
            ledger.GateTerminated(start + 3600, 'i-past'), 'm7a.4xlarge', region='us-east-2')
        crossing = replace(past, attempt='crossing', at=end - 120, expires=end + 120,
                           state=ledger.GateTerminated(end + 120, 'i-crossing'))
        absent = replace(past, attempt='absent', state=ledger.GateAbsent(start + 3600))
        opened = replace(past, attempt='open', at=now - 10, expires=now + 600, state=ledger.GateLaunchPending())
        with self.book.transaction() as state:
            state.gate_reservations.extend((past, crossing, absent, opened))
        book = ledger.CostLedger(self.root / 'staging')
        self.book.stage_gate_start(book.directory, self.settings, now)
        for row in (past, crossing, absent):
            store.append_line(book.launch_history_path, {'attempt': row.attempt, 'time': row.at,
                'result': 'launched', 'instance_type': row.instance_type})
        bill = ledger.ChargeRead('2026-03-08', now, start, end, Decimal('.235'), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal('.235'), Decimal(1), 'Hrs'),), False)
        settings = config.read_settings(self.settings)
        archive = book.directory / ledger.GATE_BOOKING_HISTORY_NAME
        for amount in (Decimal('.235'), Decimal('.785')):
            usage = replace(bill.usage_types[0], usd=amount)
            write_settled_bill(book.directory, replace(bill, actual_usd=amount, usage_types=(usage,)), self.settings)
            with (mock.patch.object(aws_costs, 'ssh_target_state_directory', return_value=book.directory),
                  mock.patch.object(aws_costs, 'job_names', return_value={}),
                  mock.patch.object(config, 'account_settings_path', return_value=self.settings)):
                with mock.patch.object(ledger.CostLedger, '_render_kept_report',
                                       return_value=ledger.ReportDaysNeedFullRead()):
                    full_spend = book.spend_days(settings, now)
                    full_builds = aws_costs.read_saved_costs(now)
                self.assertEqual(book.spend_days(settings, now), full_spend)
                self.assertEqual(aws_costs.read_saved_costs(now), full_builds)
                with closing(sqlite3.connect(archive)) as db, closing(db.execute(
                        'SELECT kind FROM kept_report_day WHERE day = ?', (bill.day,))) as cursor:
                    self.assertCountEqual(tuple(cursor), (('spend',), ('builds',)))
                decode = ledger._decode_gate_reservation  # pyright: ignore[reportPrivateUsage]

                def decode_unkept(doc: dict[str, object], attempt: str) -> ledger.GateReservation:
                    self.assertNotEqual(attempt, past.attempt)
                    return decode(doc, attempt)

                with mock.patch.object(ledger, '_decode_gate_reservation', side_effect=decode_unkept):
                    self.assertEqual(book.spend_days(settings, now), full_spend)
                    self.assertEqual(aws_costs.read_saved_costs(now), full_builds)
        with closing(sqlite3.connect(archive)) as db, db:
            db.execute("UPDATE kept_report_day SET body = '{}' WHERE kind = 'spend'").close()
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'invalid kept report day'):
            _ = book.spend_days(settings, now)
        prices = book.directory / 'spot-prices.json'
        _ = prices.write_text('invalid')
        with self.assertRaises(ledger.LedgerUnavailable):
            _ = book.spend_days(settings, now)
        prices.unlink()
        with closing(sqlite3.connect(archive)) as db, db:
            db.execute("DELETE FROM bookings WHERE attempt = 'past'").close()
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended bookings'):
            _ = book.spend_days(settings, now)

    def test_kept_report_scope_follows_the_bill_period_of_the_allowance_floor(self) -> None:
        start = instant('2026-03-08T00:00:00Z')
        next_day = start + 86400
        now = next_day + 2 * 86400
        self.text_setting('accounting_zone', 'America/New_York')
        self.inventory(start)
        self.observe(start, 'terminated')
        first = ledger.GateReservation('floor-day', start + 3600, start + 7200, Decimal('.47'), Decimal(0),
            ledger.GateTerminated(start + 7200, 'i-floor'), 'm7a.4xlarge', region='us-east-2')
        second = replace(first, attempt='separate-day', at=next_day + 3600, expires=next_day + 7200,
                         state=ledger.GateTerminated(next_day + 7200, 'i-separate'))
        floor = ledger.CostReconciliation(next_day, start, next_day, Decimal(1), 'Cost Explorer',
            established_days=(ledger.EstablishedDayCost('2026-03-07', Decimal(2)),))
        with self.book.transaction() as state:
            state.gate_reservations.extend((first, second))
            state.reconciliations.append(floor)
        book = ledger.CostLedger(self.root / 'staging')
        self.book.stage_gate_start(book.directory, self.settings, now)
        settings = config.read_settings(self.settings)
        for day, at in (('2026-03-08', start), ('2026-03-09', next_day)):
            write_settled_bill(book.directory, ledger.ChargeRead(day, now, at, at + 86400,
                Decimal(1), Decimal(0), Decimal(0),
                (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(1), Decimal(1), 'Hrs'),)), self.settings)
        archive = book.directory / ledger.GATE_BOOKING_HISTORY_NAME

        def keys() -> dict[tuple[str, str], str]:
            with closing(sqlite3.connect(archive)) as db, closing(db.execute(
                    'SELECT kind, day, digest FROM kept_report_day')) as cursor:
                return {(kind, day): digest for kind, day, digest in cast(Iterable[tuple[str, str, str]], cursor)}

        def reports() -> tuple[tuple[ledger.DailySpend, ...], aws_costs.AwsCosts]:
            return book.spend_days(settings, now), aws_costs.read_saved_costs(now)

        def full_reports() -> tuple[tuple[ledger.DailySpend, ...], aws_costs.AwsCosts]:
            with mock.patch.object(ledger.CostLedger, '_render_kept_report',
                                   return_value=ledger.ReportDaysNeedFullRead()):
                return reports()

        with (mock.patch.object(aws_costs, 'ssh_target_state_directory', return_value=book.directory),
              mock.patch.object(aws_costs, 'job_names', return_value={}),
              mock.patch.object(config, 'account_settings_path', return_value=self.settings)):
            full = full_reports()
            self.assertEqual(reports(), full)
            initial = keys()
            self.assertCountEqual(initial, (('spend', '2026-03-09'), ('builds', '2026-03-09')))
            decode = ledger._decode_gate_reservation  # pyright: ignore[reportPrivateUsage]
            decoded: list[str] = []

            def record_decode(row: dict[str, object], attempt: str) -> ledger.GateReservation:
                decoded.append(attempt)
                return decode(row, attempt)

            with mock.patch.object(ledger, '_decode_gate_reservation', side_effect=record_decode):
                self.assertEqual(reports(), full)
            self.assertIn(first.attempt, decoded)
            self.assertNotIn(second.attempt, decoded)

            floor_day_digests: set[str] = set()
            for amount in (Decimal('.50'), Decimal('.75')):
                with book.transaction() as state:
                    state.reconciliations[:] = [replace(floor, established_days=(
                        ledger.EstablishedDayCost('2026-03-07', amount),))]
                self.assertEqual(reports(), full_reports())
                saved = keys()
                for key, digest in initial.items():
                    self.assertEqual(saved[key], digest)
                floor_day_digests.add(saved['spend', '2026-03-08'])
                floor_day_digests.add(saved['builds', '2026-03-08'])
            self.assertEqual(len(floor_day_digests), 4)

    def test_priced_trial_reads_match_the_full_history_filter(self) -> None:
        now = self.start + 7200
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        kept = ledger.GateReservation('trial', self.start, self.start + 3600, Decimal('.47'), Decimal(0),
            ledger.GateTerminated(self.start + 3600, 'i-trial'), 'm7a.4xlarge', region='us-east-2', mode='cpu-scope')
        other = replace(kept, attempt='other', mode='gate')
        absent = replace(kept, attempt='absent', state=ledger.GateAbsent(self.start + 20))
        with self.book.transaction() as state:
            state.gate_reservations.extend((kept, other, absent))
        book = ledger.CostLedger(self.root / 'staging')
        self.book.stage_gate_start(book.directory, self.settings, now)
        full = book.priced_snapshot(now).gate_reservations
        for selection in (ledger.CpuTrialScope('cpu-scope'), ledger.TrialAttempts(frozenset(('trial', 'absent')))):
            with self.subTest(selection=selection), mock.patch.object(
                    ledger._GateBookingHistory, 'read',  # pyright: ignore[reportPrivateUsage]
                    side_effect=AssertionError('full booking history')):
                self.assertEqual(book.priced_trial_snapshot(selection, now).gate_reservations,
                                 [row for row in full if selection.includes(row)])

        with closing(sqlite3.connect(book.directory / ledger.GATE_BOOKING_HISTORY_NAME)) as db, db:
            db.execute("DELETE FROM bookings WHERE attempt = 'trial'").close()
        for selection in (ledger.CpuTrialScope('cpu-scope'), ledger.TrialAttempts(frozenset(('trial',)))):
            with self.subTest(selection=selection), self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended'):
                _ = book.priced_trial_snapshot(selection, now)

    def test_builds_booking_overrides_a_journal_finish_across_midnight(self) -> None:
        midnight = instant('2026-03-09T00:00:00Z')
        now = midnight + 2 * 86400
        self.inventory(midnight - 3600)
        self.observe(midnight - 3600, 'terminated')
        row = ledger.GateReservation('crossing', midnight - 120, midnight + 600, Decimal('.47'), Decimal(0),
            ledger.GateTerminated(midnight - 30, 'i-crossing'), 'm7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(row)
        book = ledger.CostLedger(self.root / 'staging')
        self.book.stage_gate_start(book.directory, self.settings, now)
        store.append_line(book.launch_history_path, {'attempt': row.attempt, 'time': row.at,
            'result': 'launched', 'instance_type': row.instance_type})
        store.append_line(book.launch_history_path, {'attempt': row.attempt, 'time': midnight + 300, 'result': 'finished'})
        bill = ledger.ChargeRead('2026-03-09', now, midnight, midnight + 86400, Decimal(1), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(1), Decimal(1), 'Hrs'),))
        write_settled_bill(book.directory, bill, self.settings)
        record = book.read_open_gate_evidence().gate_start_record
        assert record is not None
        with (mock.patch.object(aws_costs, 'ssh_target_state_directory', return_value=book.directory),
              mock.patch.object(aws_costs, 'job_names', return_value={}),
              mock.patch.object(config, 'account_settings_path', return_value=self.settings)):
            # First keep the journal run before the booking appears in the published record.
            _ = book.path.write_text(json.dumps(replace(record, last_booking_number=0).encode()))
            _ = aws_costs.read_saved_costs(now)
            _ = book.path.write_text(json.dumps(record.encode()))
            for delta in (-30, 120, -30):
                end = midnight + delta
                with closing(sqlite3.connect(book.directory / ledger.GATE_BOOKING_HISTORY_NAME)) as db, db:
                    db.execute("UPDATE bookings SET usage_end = ?, seconds = ?, "
                               + "reservation = json_set(reservation, '$.state.at', ?)", (end, end - row.at, end)).close()
                with mock.patch.object(ledger.CostLedger, '_render_kept_report',
                                       return_value=ledger.ReportDaysNeedFullRead()):
                    full = aws_costs.read_saved_costs(now)
                day = next(day for day in full['days'] if day['day'] == bill.day)
                self.assertEqual(len(day['runs_list']), int(delta > 0))
                self.assertEqual(aws_costs.read_saved_costs(now), full)
                self.assertEqual(aws_costs.read_saved_costs(now), full)

    def test_builds_prices_use_the_checked_launch_rows_of_the_report(self) -> None:
        start = self.start + 2 * 86400
        now = start + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation(
                'box', start, now, Decimal(1), Decimal(0), ledger.GateTerminated(now, 'i-box'),
                'm7a.4xlarge', region='us-east-2'))
        launch = {'attempt': 'box', 'time': now - 600, 'result': 'launched', 'instance_type': 'm7a.4xlarge',
                  'unit': 'tools', 'availability_zone': 'us-east-2a'}
        for report in (aws_costs.read_saved_costs, aws_bill_categories.read_report):
            directory = self.root / report.__name__
            self.book.stage_gate_start(directory, self.settings, now)
            book = ledger.CostLedger(directory)
            with (mock.patch.object(aws_costs, 'ssh_target_state_directory', return_value=directory),
                  mock.patch.object(aws_bill_categories, 'ssh_target_state_directory', return_value=directory),
                  mock.patch.object(aws_costs, 'job_names', return_value={}),
                  mock.patch.object(config, 'account_settings_path', return_value=self.settings)):

                snapshot = ledger.CostLedger.read_snapshot

                def append_before_pricing(source: ledger.CostLedger) -> ledger.LedgerEvidence:
                    store.append_line(source.launch_history_path, launch)
                    return snapshot(source)

                with self.subTest(report=report, change='append'):
                    before = report(now)['days']
                    with mock.patch.object(ledger.CostLedger, 'read_snapshot', new=append_before_pricing):
                        self.assertEqual(report(now)['days'], before)

                with self.subTest(report=report, change='older index row'):
                    store.append_line(book.launch_history_path, {'attempt': 'box', 'time': now, 'result': 'finished'})
                    bill = ledger.ChargeRead('2026-01-15', now, self.start, self.start + 86400,
                                             Decimal(1), Decimal(0), Decimal(0), ())
                    write_settled_bill(directory, bill, self.settings)
                    _ = book.report_launch_rows(0)
                    index = book.launch_history_path.with_suffix('.index.sqlite').resolve()
                    with closing(sqlite3.connect(index)) as db, db:
                        db.execute('UPDATE rows SET launch_at = ? WHERE position = 0', (now - 1800,)).close()
                    run, = report(now)['days'][0]['runs_list']
                    self.assertEqual(run['cost_usd'], '0.17')

    def test_report_retries_a_bill_replacement_once(self) -> None:
        now = self.start + 2 * 86400
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        book = ledger.CostLedger(self.root / 'staging')
        self.book.stage_gate_start(book.directory, self.settings, now)
        settings = config.read_settings(self.settings)
        bill = ledger.ChargeRead('2026-01-15', now, self.start, self.start + 86400, Decimal(1), Decimal(0), Decimal(0), ())
        write_settled_bill(book.directory, bill, self.settings)
        original = book.spend_days(settings, now)
        check = ledger._spending_versions_match  # pyright: ignore[reportPrivateUsage]
        calls = 0

        def replace_bill(versions: Iterable[tuple[Path, ledger._SpendingFileVersion | ledger._SpendingFileMissing]]) -> bool:  # pyright: ignore[reportPrivateUsage]
            nonlocal calls
            calls += 1
            if calls in replacements:
                write_settled_bill(book.directory, replace(bill, actual_usd=Decimal(replacements[calls])), self.settings)
            return check(versions)

        replacements = {2: 12}
        with mock.patch.object(ledger, '_spending_versions_match', side_effect=replace_bill):
            corrected = book.spend_days(settings, now)
        self.assertNotEqual(original, corrected)
        self.assertEqual(corrected, book.spend_days(settings, now))

        def saved_days() -> list[tuple[str, str]]:
            with closing(sqlite3.connect(book.directory / ledger.GATE_BOOKING_HISTORY_NAME)) as db:
                with closing(db.execute("SELECT digest, body FROM kept_report_day WHERE kind = 'spend'")) as rows:
                    return cast(list[tuple[str, str]], rows.fetchall())

        saved = saved_days()
        calls = 0
        replacements = {2: 23, 4: 34}
        with mock.patch.object(ledger, '_spending_versions_match', side_effect=replace_bill):
            days = book.spend_days(settings, now)
        self.assertEqual(next(day.usd for day in days if day.day == bill.day), Decimal(23))
        self.assertEqual(saved_days(), saved)
        newest = book.spend_days(settings, now)
        self.assertEqual(next(day.usd for day in newest if day.day == bill.day), Decimal(34))
        with mock.patch.object(book, 'report_day_inputs', side_effect=ledger.SpendingInputsChanged('changed')) as read:
            with self.assertRaises(ledger.SpendingInputsChanged):
                _ = book.spend_days(settings, now)
            self.assertEqual(read.call_count, 2)

    def test_full_reports_retry_when_a_bill_changes_before_pricing_with_an_open_booking(self) -> None:
        now = self.start + 2 * 86400
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        # The open booking prevents both reports from keeping the only bill day.
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation(
                'open', self.start + 1800, now + 600, Decimal('.47'), Decimal(0),
                ledger.GateLaunchPending(), 'm7a.4xlarge', region='us-east-2'))
        book = ledger.CostLedger(self.root / 'staging')
        self.book.stage_gate_start(book.directory, self.settings, now)
        settings = config.read_settings(self.settings)
        bill = ledger.ChargeRead('2026-01-15', now, self.start, self.start + 86400, Decimal(1), Decimal(0), Decimal(0), ())
        path = book.directory / 'charges' / f'{bill.day}.json'
        read = ledger.CostLedger.report_day_inputs
        reads = 0

        def replace_after_read(source: ledger.CostLedger, policy: config.SpendingSettings,
                               at: int) -> ledger.ReportDayInputs:
            nonlocal reads
            inputs = read(source, policy, at)
            self.assertNotIn(bill.day, inputs.estimate_days)
            reads += 1
            if reads == 1:
                corrected = replace(bill, actual_usd=Decimal(12))
                replacement = path.with_suffix('.new')
                _ = replacement.write_text(json.dumps(ledger.charge_record(corrected)))
                _ = replacement.replace(path)
            return inputs

        with (mock.patch.object(aws_costs, 'ssh_target_state_directory', return_value=book.directory),
              mock.patch.object(aws_costs, 'job_names', return_value={}),
              mock.patch.object(config, 'account_settings_path', return_value=self.settings)):
            for report in ('builds', 'spend'):
                with self.subTest(report=report):
                    reads = 0
                    write_settled_bill(book.directory, bill, self.settings)

                    def run() -> aws_costs.AwsCosts | tuple[ledger.DailySpend, ...]:
                        return aws_costs.read_saved_costs(now) if report == 'builds' else book.spend_days(settings, now)

                    original = run()
                    with mock.patch.object(ledger.CostLedger, 'report_day_inputs', new=replace_after_read):
                        result = run()
                    self.assertEqual(reads, 2)
                    self.assertNotEqual(result, original)
                    self.assertEqual(result, run())

    def test_compact_cap_keeps_the_valid_floor_after_a_late_bill(self) -> None:
        day_end = self.start + 86400
        now = day_end + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '100', 'monthly_limit_usd': '1000'})
        booking = ledger.GateReservation('next', now, now + 600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        closed = replace(booking, attempt='old', at=self.start, expires=self.start + 3600,
                         state=ledger.GateTerminated(self.start + 3600, 'i-old'))
        valid_floor = (ledger.EstablishedDayCost('2026-01-15', Decimal(5)),)
        obsolete_floor = (ledger.EstablishedDayCost('2026-01-15', Decimal(21)),)
        with self.book.transaction() as state:
            state.gate_reservations.append(replace(closed, attempt='before', at=closed.at + 1))
            state.gate_reservations.append(closed)
            state.gate_reservations.append(replace(booking, attempt='unbilled', at=day_end, expires=now,
                usd_per_hour=Decimal(2), state=ledger.GateTerminated(now, 'i-unbilled')))
            state.reconciliations.extend((
                ledger.CostReconciliation(now, self.start, day_end, Decimal(10), 'Cost Explorer',
                                          established_days=obsolete_floor),
                ledger.CostReconciliation(now - 1, self.start, day_end, Decimal(10), 'Cost Explorer',
                                          established_days=valid_floor),
            ))
        store.append_line(self.book.launch_history_path, {'attempt': closed.attempt, 'time': closed.at,
            'result': 'launched', 'instance_type': closed.instance_type})
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        self.assertEqual([row.established_days for row in book.read_snapshot().reconciliations],
                         [obsolete_floor, valid_floor])
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', now, self.start, day_end,
            Decimal(10), Decimal(0), Decimal(0), (ledger.UsageTypeCost('Requests-Tier1', Decimal(10)),)))
        bill, = self.book.bill_paths()
        (staging / 'charges').mkdir()
        write_text_atomic(staging / 'charges' / bill.name, bill.read_text())
        store.append_line(book.launch_history_path, {'attempt': closed.attempt, 'time': closed.at,
            'result': 'launched', 'instance_type': closed.instance_type})

        # The launch cuts the unbilled hour in half. The other half costs one dollar.
        for target in (self.book, book):
            store.append_line(target.launch_history_path, {'attempt': 'unbilled', 'time': day_end + 1800,
                'result': 'launched', 'instance_type': 'm7a.8xlarge'})

        def totals(group_size: int) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
            with mock.patch.object(ledger, '_BOOKING_GROUP_SIZE', group_size):
                priced = book.priced_snapshot(now)
                self.assertEqual([row.attempt for row in priced.gate_reservations], ['before', 'old', 'unbilled'])
                last = priced.gate_reservations[-1]
                self.assertEqual((last.at, last.instance_type), (day_end + 1800, 'm7a.8xlarge'))
                self.assertEqual([row.established_days for row in priced.reconciliations], [(), valid_floor])
                policy = config.read_settings(self.settings)
                days = ledger.gate_spend_days(priced, policy, book.read_bills(), now, reserve=True)
                charges = tuple(cost for day in days if day.day >= '2026-01-15' for cost in day.intervals)
                self.assertEqual(ledger.spending_periods(charges, policy.accounting_zone),
                    ({'2026-01-15': Decimal(10), '2026-01-16': Decimal(11)}, {'2026-01': Decimal(21)}))
                return ledger.spending_periods(tuple(cost for day in days for cost in day.intervals), policy.accounting_zone)

        self.assertEqual(totals(1), totals(3))
        self.assertEqual(book.reserve_gate(self.settings, booking), self.book.reserve_gate(self.settings, booking))
        corrected, unchanged = ledger.CostLedger(staging).read_snapshot().reconciliations
        self.assertEqual((corrected.at, corrected.established_days), (now, ()))
        self.assertEqual((unchanged.at, unchanged.established_days), (now - 1, valid_floor))

    def test_a_floor_above_its_bill_reads_only_the_boxes_of_its_period(self) -> None:
        """List 2697: one floor of November made each start read each box since that day."""
        day = 86400
        today = self.start + 4 * day
        now = today + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '100', 'monthly_limit_usd': '1000'})
        request = ledger.GateReservation('preview', now, now + 600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')

        def box(attempt: str, at: int, end: int) -> ledger.GateReservation:
            return replace(request, attempt=attempt, at=at, expires=end, state=ledger.GateTerminated(end, 'i-' + attempt))

        floor_day = box('floor', self.start + 60, self.start + 3660)
        middle = self.start + 2 * day
        with self.book.transaction() as state:
            state.gate_reservations.extend((
                floor_day, box('over-midnight', self.start + day - 1800, self.start + day + 1800),
                replace(request, attempt='old-open', at=self.start + day + 7200, expires=now + 600,
                        state=ledger.GateRunning('i-old-open')),
                box('middle', middle, middle + 3600),
                replace(box('outside', middle + 60, middle + 3660), daily_limit=OutsideDailyLimit('run the ten box trials')),
                box('today', today + 60, today + 1860)))
            state.reconciliations.append(ledger.CostReconciliation(now, self.start, self.start + day, Decimal(10),
                'Cost Explorer', established_days=(ledger.EstablishedDayCost('2026-01-15', Decimal(21)),)))
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        (staging / 'charges').mkdir()
        # Each day of the month before today has a complete bill.
        first = int(datetime.fromtimestamp(now, UTC).replace(day=1, hour=0, minute=0, second=0).timestamp())
        for start in range(first, today, day):
            name = datetime.fromtimestamp(start, UTC).date().isoformat()
            write_text_atomic(staging / 'charges' / (name + '.json'), json.dumps(ledger.charge_record(ledger.ChargeRead(
                name, start + day, start, start + day, Decimal(10), Decimal(0), Decimal(0),
                (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(8), Decimal(10), 'Hrs'),
                 ledger.UsageTypeCost('Requests-Tier1', Decimal(2), Decimal(1), 'Requests'))))))
        # A bill gives a share of its request cost only for a day with recorded launches.
        for reservation in book.read_snapshot().gate_reservations:
            store.append_line(book.launch_history_path, {'attempt': reservation.attempt, 'time': reservation.at,
                'result': 'launched', 'instance_type': reservation.instance_type})
        history_type = ledger._GateBookingHistory  # pyright: ignore[reportPrivateUsage]
        history = history_type(staging)

        def read_each_box(target: ledger._GateBookingHistory, record: ledger._GateStartRecord,  # pyright: ignore[reportPrivateUsage]
                          *_: object, **_options: object) -> tuple[ledger._GateStartBooking, ...]:  # pyright: ignore[reportPrivateUsage]
            return target.read(record)

        def check() -> tuple[ledger._GateBookingProjection, dict[str, ledger.GateReservation]]:  # pyright: ignore[reportPrivateUsage]
            with mock.patch.object(ledger, '_gate_spending_cache', ledger._GateSpendingCache()):  # pyright: ignore[reportPrivateUsage]
                reader = ledger.GateSpendingReader(staging)
                snapshot = reader.read_snapshot()
                record = snapshot.start_record
                assert record is not None
                projection = reader.project_start_reservation(snapshot, self.settings, request)
            state = history.account(record)
            readings = book.read_bills()
            ended = history.for_spending(record, config.read_settings(self.settings), now, readings, set(), state.reconciliations)
            state.gate_reservations = [row.reservation for row in sorted((*record.bookings, *ended), key=lambda row: row.number)]
            book.price_gates(state, readings, now)
            self.assertEqual([row.established_days for row in state.reconciliations], [()])
            return projection, {row.attempt: row for row in state.gate_reservations}

        for daily, reason in (('100', ''), ('1', 'daily_limit')):
            with self.subTest(daily=daily):
                self.costs({'daily_limit_usd': daily})
                projection, prices = check()
                with mock.patch.object(history_type, 'for_spending', read_each_box):
                    expected, every_price = check()
                self.assertEqual((projection.reason, expected.reason), (reason, reason))
                self.assertEqual(projection.breach, expected.breach)
                # Each save gives its cost readings a new random revision name.
                self.assertEqual(projection.record is None, expected.record is None)
                if projection.record is not None and expected.record is not None:
                    self.assertEqual(replace(projection.record, account_revision=''),
                                     replace(expected.record, account_revision=''))
                    self.assertEqual(history.account(projection.record).reconciliations,
                                     history.account(expected.record).reconciliations)
                self.assertEqual(set(every_price), {'floor', 'over-midnight', 'old-open', 'middle', 'outside', 'today'})
                self.assertEqual(prices, {name: every_price[name] for name in ('floor', 'over-midnight', 'old-open', 'today')})

    def test_saved_booking_summary_keeps_the_limit_totals(self) -> None:
        day = 86400
        today = self.start + 4 * day
        now = today + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        trial = ledger.GateTrialBudget('trial', Decimal(1000))
        request = ledger.GateReservation('preview', now, now + 600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')

        def box(attempt: str, at: int, end: int) -> ledger.GateReservation:
            return replace(request, attempt=attempt, at=at, expires=end, state=ledger.GateTerminated(end, 'i-' + attempt))

        with self.book.transaction() as state:
            state.gate_reservations.extend((
                box('floor', self.start + 60, self.start + 3660),
                box('crossing', self.start + day - 1800, self.start + day + 4 * 3600),
                replace(box('trial-part', self.start + day + 60, self.start + day + 1860), trial=trial, mode='gpu-size-trial'),
                box('middle', self.start + 2 * day, self.start + 2 * day + 3600),
                box('today', today + 60, today + 1860),
                replace(request, attempt='open', at=now - 600, state=ledger.GateRunning('i-open'), trial=trial,
                        mode='gpu-size-trial')))
            state.reconciliations.append(ledger.CostReconciliation(now, self.start, self.start + day, Decimal(10),
                'Cost Explorer', established_days=(ledger.EstablishedDayCost('2026-01-15', Decimal(21)),)))
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        (staging / 'charges').mkdir()
        for start in range(instant('2026-01-01T00:00:00Z'), today, day):
            name = datetime.fromtimestamp(start, UTC).date().isoformat()
            write_text_atomic(staging / 'charges' / (name + '.json'), json.dumps(ledger.charge_record(ledger.ChargeRead(
                name, start + day, start, start + day, Decimal(10), Decimal(0), Decimal(0),
                (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(10), Decimal(10), 'Hrs'),)))))
        for reservation in book.read_snapshot().gate_reservations:
            store.append_line(book.launch_history_path, {'attempt': reservation.attempt, 'time': reservation.at,
                'result': 'launched', 'instance_type': reservation.instance_type})
        history_type = ledger._GateBookingHistory  # pyright: ignore[reportPrivateUsage]
        select = history_type.for_spending
        selected: list[set[str]] = []

        def record_selection(target: ledger._GateBookingHistory, *arguments: object,  # pyright: ignore[reportPrivateUsage]
                             **options: object) -> tuple[ledger._GateStartBooking, ...]:  # pyright: ignore[reportPrivateUsage]
            ended = cast(Callable[..., tuple[ledger._GateStartBooking, ...]], select)(  # pyright: ignore[reportPrivateUsage]
                target, *arguments, **options)
            selected.append({row.reservation.attempt for row in ended})
            return ended

        def read_each_box(target: ledger._GateBookingHistory, record: ledger._GateStartRecord,  # pyright: ignore[reportPrivateUsage]
                          *_: object, **_options: object) -> tuple[ledger._GateStartBooking, ...]:  # pyright: ignore[reportPrivateUsage]
            return target.read(record)

        def check() -> tuple[str, object, object]:
            with mock.patch.object(ledger, '_gate_spending_cache', ledger._GateSpendingCache()):  # pyright: ignore[reportPrivateUsage]
                reader = ledger.GateSpendingReader(staging)
                snapshot = reader.read_snapshot()
                assert snapshot.start_record is not None
                projection = reader.project_start_reservation(snapshot, self.settings, request)
            # Each save gives its cost readings a new random revision name.
            record = None if projection.record is None else replace(projection.record, account_revision='')
            return projection.reason, projection.breach, record

        billed = {'floor', 'crossing', 'trial-part', 'today'}
        for bills, expected in (('complete', billed), ('missing', billed | {'middle'})):
            if bills == 'missing':
                (staging / 'charges' / '2026-01-17.json').unlink()
            for daily, reason in (('100', ''), ('.5', 'daily_limit')):
                with self.subTest(bills=bills, daily=daily):
                    self.costs({'daily_limit_usd': daily, 'monthly_limit_usd': '1000'})
                    record = book.read_open_gate_evidence().gate_start_record
                    assert record is not None
                    history_type(staging).write(record.epoch, ())
                    selected.clear()
                    with (mock.patch.object(history_type, 'for_spending', record_selection),
                          history_statements() as statements):
                        saved = check()
                        self.assertFalse(any(FULL_BOOKING_COUNT in statement for statement in statements))
                        with closing(sqlite3.connect(history_type(staging).path)) as db, db:
                            db.execute('DELETE FROM ended_booking_summary').close()
                        counted = check()
                        self.assertTrue(any(FULL_BOOKING_COUNT in statement for statement in statements))
                    self.assertEqual(selected, [expected, expected])
                    with mock.patch.object(history_type, 'for_spending', read_each_box):
                        full = check()
                    self.assertEqual(saved[0], reason)
                    self.assertEqual(saved, counted)
                    self.assertEqual(saved, full)

    def test_an_aws_start_reads_no_ended_booking_only_to_count_it(self) -> None:
        book, request, _, _ = self.compact_availability_fixture()
        self.costs({'daily_limit_usd': '24'})
        history_type = ledger._GateBookingHistory  # pyright: ignore[reportPrivateUsage]
        with (mock.patch.object(history_type, 'ended_bookings', side_effect=AssertionError('full booking history')),
              mock.patch.object(book, 'start_limit_notice_delivery') as notice,
              history_statements() as statements):
            self.assertIsInstance(book.saved_charges(self.settings), ledger.ChargeRead)
            self.assertIsInstance(book.reserve_gate(self.settings, request), ledger.GateReserved)
            self.assertEqual(book.recheck_gate_booking(self.settings, request.attempt, request.at), '')
            self.costs({'daily_limit_usd': '.3'})
            self.assertEqual(book.recheck_gate_booking(self.settings, request.attempt, request.at), 'daily_limit')
            event, = book.read_account_evidence().events
            self.assertEqual((event.event_id, event.delivery), ('daily:2026-01-16', ledger.DeliveryState.PENDING))
            self.assertEqual(book.reserve_gate(self.settings, replace(request, attempt='refused')),
                             ledger.GateCapReached('daily_limit'))
            self.assertEqual(notice.call_count, 2)
        self.assertTrue(any(SAVED_SUMMARY in statement for statement in statements))
        self.assertFalse(any(FULL_BOOKING_COUNT in statement for statement in statements))
        self.assertEqual([row.attempt for row in book.read_snapshot().gate_reservations], ['ended', 'preview'])

    def test_saved_bill_read_refuses_a_missing_ended_booking(self) -> None:
        book, _, _, _ = self.compact_availability_fixture()
        with closing(sqlite3.connect(book.directory / ledger.GATE_BOOKING_HISTORY_NAME)) as db, db:
            self.assertEqual(db.execute("DELETE FROM bookings WHERE attempt = 'ended'").rowcount, 1)
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended bookings'):
            _ = book.saved_charges(self.settings)

    def test_a_close_reads_only_the_boxes_that_affect_spending(self) -> None:
        """List 2697: each close decoded every ended box and kept it until the end of the run."""
        day = 86400
        today = self.start + 4 * day
        now = today + 7200
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '100', 'monthly_limit_usd': '1000'})
        trial = ledger.GateTrialBudget('trial', Decimal(1000))
        closing_box = ledger.GateReservation('closing', now - 3600, now + 600, Decimal(1), Decimal(0),
            ledger.GateRunning('i-closing'), instance_type='m7a.4xlarge', region='us-east-2', trial=trial, mode='gpu-size-trial')

        def box(attempt: str, at: int) -> ledger.GateReservation:
            return replace(closing_box, attempt=attempt, at=at, expires=at + 1800,
                           state=ledger.GateTerminated(at + 1800, 'i-' + attempt), trial=ledger.NoGateTrial(), mode='')

        billed = box('billed', self.start + day)
        with self.book.transaction() as state:
            state.gate_reservations.extend((
                billed, replace(box('trial-part', self.start + day + 60), trial=trial, mode='gpu-size-trial'),
                box('today', today + 60), closing_box,
                replace(closing_box, attempt='open', trial=ledger.NoGateTrial(), mode='', state=ledger.GateRunning('i-open'))))
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        (staging / 'charges').mkdir()
        first = int(datetime.fromtimestamp(now, UTC).replace(day=1, hour=0, minute=0, second=0).timestamp())
        for start in range(first, today, day):
            name = datetime.fromtimestamp(start, UTC).date().isoformat()
            write_text_atomic(staging / 'charges' / (name + '.json'), json.dumps(ledger.charge_record(ledger.ChargeRead(
                name, start + day, start, start + day, Decimal(10), Decimal(0), Decimal(0),
                (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(10), Decimal(10), 'Hrs'),)))))
        for reservation in ledger.CostLedger(staging).read_snapshot().gate_reservations:
            store.append_line(ledger.CostLedger(staging).launch_history_path, {'attempt': reservation.attempt,
                'time': reservation.at, 'result': 'launched', 'instance_type': reservation.instance_type})
        whole = self.root / 'whole'
        _ = shutil.copytree(staging, whole)
        history_type = ledger._GateBookingHistory  # pyright: ignore[reportPrivateUsage]
        priced: list[set[str]] = []
        price_gates = ledger.CostLedger.price_gates

        def record_prices(book: ledger.CostLedger, state: ledger.LedgerEvidence, *arguments: object, **options: object) -> object:
            priced.append({row.attempt for row in state.gate_reservations})
            return cast(Callable[..., object], price_gates)(book, state, *arguments, **options)

        def read_each_box(target: ledger._GateBookingHistory, record: ledger._GateStartRecord,  # pyright: ignore[reportPrivateUsage]
                          *_: object, **_options: object) -> tuple[ledger._GateStartBooking, ...]:  # pyright: ignore[reportPrivateUsage]
            return target.read(record)

        def close(folder: Path) -> dict[str, object]:
            priced.clear()
            with mock.patch.object(ledger.CostLedger, 'price_gates', record_prices):
                ledger.CostLedger(folder).resolve_gate('closing', ledger.GateTerminated(now, 'i-closing'),
                                                       settings_path=self.settings)
            saved = cast(dict[str, object], json.loads(ledger.CostLedger(folder).path.read_text()))
            # The file stamps and the random revision name differ between two folders.
            return {name: value for name, value in saved.items() if name not in ('spending_inputs', 'account_revision')}

        small = close(staging)
        self.assertEqual(priced[-1], {'trial-part', 'today', 'closing', 'open'})
        with mock.patch.object(history_type, 'for_spending', read_each_box):
            every = close(whole)
        self.assertEqual(priced[-1], {'billed', 'trial-part', 'today', 'closing', 'open'})
        self.assertEqual(small, every)

    def test_compact_close_keeps_the_launch_day_and_spot_price(self) -> None:
        midnight = self.start + 86400
        now = midnight + 3605
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '100', 'monthly_limit_usd': '5'})
        booking = ledger.GateReservation('cleanup', midnight - 1800, now + 600, Decimal(2), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(booking)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        launch = {'attempt': booking.attempt, 'time': midnight + 5,
                  'result': 'launched', 'instance_type': booking.instance_type}
        store.append_line(book.launch_history_path, launch)

        def write_rate(usd: str) -> None:
            ledger.write_spot_prices(staging, [ledger.RegionalSpotPrice(
                booking.region, booking.region + 'a', booking.instance_type, Decimal(usd), now)])

        write_rate('1')
        outcome = ledger.GateTerminated(now, 'i-cleanup')
        book.resolve_gate(booking.attempt, outcome, settings_path=self.settings)
        closed = book.read_gate_booking(booking.attempt)
        assert closed is not None
        self.assertEqual((closed.state, closed.at, closed.rate.usd_per_hour), (outcome, midnight + 5, Decimal(1)))
        self.assertEqual(book.read_open_gate_evidence().gate_reservations, [])

        book.launch_history_path.unlink()
        write_rate('10')
        request = replace(booking, attempt='next', at=now, expires=now + 360)
        reader = ledger.GateSpendingReader(staging)
        with mock.patch.object(ledger, 'read_spot_prices', side_effect=AssertionError('closed price read')):
            priced, = book.priced_snapshot(now).gate_reservations
            self.assertEqual(priced.rate, closed.rate)
            for _ in range(2):
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, request), '')
            self.assertIsInstance(book.reserve_gate(self.settings, request), ledger.GateReserved)
        self.assertEqual(book.read_gate_booking(booking.attempt), closed)
        self.assertIsInstance(book.reserve_gate(self.settings, booking), ledger.GateAttemptEnded)

    def test_compact_cap_uses_a_delayed_launch_across_midnight(self) -> None:
        midnight = self.start + 86400
        now = midnight + 720
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '100', 'monthly_limit_usd': '1.75'})
        pending = ledger.GateReservation('open', midnight + 600, midnight + 3060, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        closed = replace(pending, attempt='old', at=self.start, expires=self.start + 3000,
                         state=ledger.GateTerminated(self.start + 3000, 'i-old'))
        with self.book.transaction() as state:
            state.gate_reservations.extend((closed, pending))
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        self.assertEqual(book.recheck_gate_booking(self.settings, pending.attempt, now), '')
        row = {'attempt': pending.attempt, 'time': midnight - 600, 'result': 'launched',
               'instance_type': pending.instance_type}
        store.append_line(self.book.launch_history_path, row)
        with book.gate_launch_transaction(pending.attempt, pending.region, self.settings) as launch:
            store.append_line(book.launch_history_path, row)
            self.assertEqual(launch.check_launch_booking(self.settings, pending.attempt, now), 'monthly_limit')
        self.assertEqual(self.book.recheck_gate_booking(self.settings, pending.attempt, now), 'monthly_limit')

    def test_compact_close_prices_history_under_both_locks(self) -> None:
        now = self.start + 86400 + 120
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.costs({'daily_limit_usd': '100', 'monthly_limit_usd': '1000'})
        pending = ledger.GateReservation('open', now - 3600, now + 600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        closed = replace(pending, attempt='old', at=self.start, expires=self.start + 3000,
                         state=ledger.GateTerminated(self.start + 3000, 'i-old'))
        with self.book.transaction() as state:
            state.gate_reservations.extend((closed, pending))
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        price = ledger.CostLedger.price_gates

        def price_under_locks(target: ledger.CostLedger, state: ledger.LedgerEvidence,
                              readings: Sequence[ledger.ChargeRead], at: int, **_options: object) -> None:
            for name in ('cost-ledger.lock', ledger.LAUNCH_JOURNAL_LOCK):
                self.assertIs(probe_existing_exclusive(staging / name), LockAvailability.HELD)
            price(target, state, readings, at)

        with book.gate_launch_transaction(pending.attempt, 'us-west-2', self.settings) as launch:
            self.assertEqual(launch.check_launch_booking(self.settings, pending.attempt, now + 1), '')
        with mock.patch.object(ledger.CostLedger, 'price_gates', price_under_locks):
            book.resolve_gate(pending.attempt, ledger.GateTerminated(now + 1, 'i-open'), settings_path=self.settings)
        ended = book.read_gate_booking(pending.attempt)
        assert ended is not None
        self.assertEqual(ended.region, 'us-west-2')

    def test_gate_lock_times_measure_wait_and_hold_through_a_failed_step(self) -> None:
        samples: list[ledger.GateCostLedgerLock] = []
        events: list[str] = []
        ticks = iter((7.0, 9.0, 14.0))

        def clock() -> float:
            events.append('clock')
            return next(ticks)

        def flock(handle: io.TextIOWrapper, operation: int) -> None:
            events.append('acquire' if operation == fcntl.LOCK_EX else 'release')
            self.assertEqual(samples, [])
            fcntl.flock(handle, operation)

        with (mock.patch.object(ledger, 'time', SimpleNamespace(monotonic=clock)),
              mock.patch.object(ledger, 'fcntl', SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX, LOCK_UN=fcntl.LOCK_UN))):
            with self.assertRaisesRegex(ValueError, 'Fixture failure'):
                with self.book.measure_gate_locks('reconcile', samples), self.book.locked_snapshot():
                    events.append('work')
                    raise ValueError('Fixture failure')
            self.assertEqual(events, ['clock', 'acquire', 'clock', 'work', 'release', 'clock'])
        self.assertEqual(samples, [ledger.GateCostLedgerLock('reconcile', 2, 5)])

    def test_gate_launch_saves_region_cap_and_copy_updates_with_one_write(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        booking = ledger.GateReservation('launch', self.start, self.start + 3600, Decimal(1), Decimal(0))
        copy = ledger.GpuClosureCopy('copy', ledger.GateTrialBudget('trial', Decimal(2)), 'bucket', 'key',
            ledger.GpuBundleTransfer(100, Decimal('.10')), self.start, COUNTED_IN_DAILY_LIMIT,
            state=ledger.GpuClosureCopyPending(100))
        for daily, monthly, reason in (('2', '2', ''), ('.5', '2', 'daily_limit'), ('2', '.5', 'monthly_limit')):
            with self.subTest(reason=reason):
                self.costs({'daily_limit_usd': daily, 'monthly_limit_usd': monthly})
                with self.book.transaction() as state:
                    state.gate_reservations = [booking]
                    state.gpu_closure_copies = [copy]
                    state.events.clear()
                with (mock.patch.object(Path, 'open', autospec=True, side_effect=Path.open) as open_path,
                      mock.patch.object(ledger, 'write_text_atomic', wraps=write_text_atomic) as save,
                      mock.patch.object(self.book, 'start_limit_notice_delivery') as dispatch):
                    with self.book.gate_launch_transaction(booking.attempt, 'us-east-2') as launch:
                        self.assertEqual(launch.check_launch_booking(self.settings, booking.attempt, self.start), reason)
                        save.assert_not_called()
                        dispatch.assert_not_called()
                    self.assertEqual(sum(call.args[0] == self.book.path for call in open_path.call_args_list), 1)
                    save.assert_called_once()
                    self.assertEqual(save.call_args.args[0], self.book.path)
                state = self.book.read_snapshot()
                if reason:
                    dispatch.assert_called_once_with(self.settings, self.start, daemon=False)
                    event, = state.events
                    self.assertEqual(event.period, reason.removesuffix('_limit'))
                    self.assertIs(event.delivery, ledger.DeliveryState.PENDING)
                else:
                    dispatch.assert_not_called()
                    self.assertEqual(state.events, [])
                saved, = state.gate_reservations
                self.assertEqual(saved.region, 'us-east-2')
                self.assertEqual(saved.state, ledger.GateAbsent(self.start) if reason else booking.state)
                settled, = state.gpu_closure_copies
                self.assertEqual(settled.state, ledger.GpuClosureCopyCompleted(self.start))

    def test_gate_lock_report_reads_only_the_last_block_when_it_reaches_an_old_row(self) -> None:
        old_rows = b'{"time": 1}\n' * 12_000
        recent_row = b'{"time": 2, "cost_ledger_locks": [{"step": "charges", "wait_s": 1, "hold_s": 2}]}\n'
        stream = io.BytesIO(old_rows + recent_row)
        with (mock.patch.object(Path, 'open', return_value=stream),
              mock.patch.object(stream, 'read', wraps=stream.read) as read):
            self.assertEqual(tuple(ledger.gate_cost_ledger_locks(self.state, 2, 3)),
                             (ledger.GateCostLedgerLock('charges', 1, 2),))
        read.assert_called_once_with(65536)

    def test_spending_memory_matches_at_day_month_expiry_and_observation_boundaries(self) -> None:
        start = instant('2026-01-30T00:00:00+00:00')
        midnight = start + 86400
        month = midnight + 86400
        self.inventory(start)
        self.observe(start, 'running')
        self.observe(midnight - 660, 'stopped')
        self.costs({'daily_limit_usd': '2', 'monthly_limit_usd': '4', 'observation_max_age_seconds': '600'})
        ended = ledger.GateReservation('ended', midnight - 3600, midnight + 3600, Decimal(2), Decimal('.02'),
            ledger.GateTerminated(midnight + 120, 'fixture'), 'm7a.8xlarge', region='us-east-2')
        opened = ledger.GateReservation('open', midnight - 300, midnight + 300, Decimal(2), Decimal('.02'),
            instance_type='c7a.4xlarge')
        with self.book.transaction() as state:
            state.gate_reservations.extend((ended, opened))
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-30', midnight + 1, start, midnight,
            Decimal(3), Decimal(0), Decimal('.01'),
            (ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal(3), Decimal(2)),)))
        _ = self.book.launch_history_path.write_text(json.dumps({
            'attempt': ended.attempt, 'time': ended.at, 'instance_type': ended.instance_type, 'result': 'launched',
        }) + '\n')
        memory = ledger.GateSpendingReader(self.state)
        decisions: set[str] = set()
        for zone in ('UTC', 'America/New_York'):
            self.text_setting('accounting_zone', zone)
            local_month = month if zone == 'UTC' else month + 5 * 3600
            for boundary in (midnight, midnight + 120, opened.expires, month, local_month,
                             midnight - 60):
                for now in (boundary - 1, boundary, boundary + 1):
                    with self.subTest(zone=zone, now=now):
                        offered = ledger.GateReservation('preview', now, now + 1200, Decimal('.8'), Decimal('.02'),
                                                        instance_type='c7a.4xlarge')
                        expected = self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, offered)
                        decisions.add(expected)
                        for _repeat in range(2):
                            self.assertEqual(memory.gate_booking_refusal(memory.read_snapshot(), self.settings, offered),
                                             expected)
        self.assertGreater(len(decisions), 1)

    def closed_gate_spot_fixture(self) -> tuple[ledger.GateSpendingReader, ledger.GateReservation, ledger.RegionalSpotPrice]:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.costs({'daily_limit_usd': '1.5'})
        today = self.start + 86400
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', today, self.start, today,
            Decimal('.1'), Decimal(0), Decimal(0)))
        closed = ledger.GateReservation('closed', today, today + 3600, Decimal('3'), Decimal(0),
            ledger.GateTerminated(today + 3600, 'fixture'), 'm7a.8xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(closed)
        now = today + 7200
        offered = ledger.GateReservation('preview', now, now + 3600, Decimal('.25'), Decimal(0),
                                         instance_type='m7a.8xlarge', region='us-east-2')
        price = ledger.RegionalSpotPrice('us-east-2', 'us-east-2a', 'm7a.8xlarge', Decimal('.25'), now)
        reader = ledger.GateSpendingReader(self.state)
        ledger.write_spot_prices(self.state, (price,))
        return reader, offered, price

    def test_compact_admission_keeps_the_cap_after_a_failed_spot_read(self) -> None:
        _, offered, price = self.closed_gate_spot_fixture()
        (self.state / 'spot-prices.json').unlink()
        staging = self.root / 'compact'
        self.book.stage_gate_start(staging, self.settings, offered.at)
        bill, = self.book.bill_paths()
        (staging / 'charges').mkdir()
        write_text_atomic(staging / 'charges' / bill.name, bill.read_text())
        ledger.write_spot_prices(staging, (price,))
        reader = ledger.GateSpendingReader(staging)
        read = ledger._read_spending_bytes  # pyright: ignore[reportPrivateUsage]
        attempts = 0

        def fail_once(path: Path, version: ledger._SpendingFileVersion) -> bytes:  # pyright: ignore[reportPrivateUsage]
            nonlocal attempts
            if path == staging / 'spot-prices.json':
                attempts += 1
                if attempts == 1:
                    raise OSError('temporary read failure')
            return read(path, version)

        with mock.patch.object(ledger, '_read_spending_bytes', fail_once):
            for _ in range(2):
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), 'daily_limit')
            self.assertEqual(attempts, 1)
            ledger.write_spot_prices(staging, (price,))
            self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), '')
            self.assertEqual(attempts, 2)

    def test_spending_memory_uses_the_new_saved_spot_price_for_a_closed_gate(self) -> None:
        reader, offered, price = self.closed_gate_spot_fixture()
        self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), '')

        ledger.write_spot_prices(self.state, (replace(price, usd_per_hour=Decimal('2')),))
        self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, offered), 'daily_limit')
        self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), 'daily_limit')

    def test_spending_memory_keeps_the_closed_gate_when_the_spot_file_has_the_same_prices(self) -> None:
        reader, offered, price = self.closed_gate_spot_fixture()
        path = self.state / 'spot-prices.json'
        before = path.stat()
        self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), '')
        ledger.write_spot_prices(self.state, (price,))
        self.assertNotEqual(path.stat().st_ino, before.st_ino)
        with mock.patch.object(ledger, 'day_compute_intervals', wraps=ledger.day_compute_intervals) as charges:
            self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), '')
        sources = [call.kwargs.get('source') for call in charges.call_args_list]
        self.assertIn('gate:preview', sources)
        self.assertNotIn('gate:closed', sources)

    def test_spending_memory_follows_bill_changes_launch_appends_and_shorter_replacements(self) -> None:
        start = self.start
        today = start + 86400
        now = today + 7200
        self.inventory(start)
        self.observe(start, 'terminated')
        self.costs({'daily_limit_usd': '1.5'})
        ended = ledger.GateReservation('ended', today, today + 3600, Decimal(3), Decimal(0),
            ledger.GateTerminated(today + 3600, 'fixture'), 'm7a.8xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(ended)
        bill = ledger.ChargeRead('2026-01-15', today, start, today, Decimal(1), Decimal(0), Decimal(0), (
            ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('.4'), Decimal(1)),
            ledger.UsageTypeCost('USE2-SpotUsage:c7a.4xlarge', Decimal('.1'), Decimal(1)),
        ))
        self.write_complete_bill_fixture(bill)
        memory = ledger.GateSpendingReader(self.state)
        offered = ledger.GateReservation('preview', now, now + 1200, Decimal('.8'), Decimal(0),
                                        instance_type='c7a.4xlarge')
        launches = self.book.launch_history_path
        unrelated = json.dumps({
            'attempt': 'other', 'time': today, 'instance_type': 'm7a.8xlarge', 'result': 'launched',
        }) + '\n'
        _ = launches.write_text(unrelated)

        def check(expected: str) -> None:
            self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, offered), expected)
            self.assertEqual(memory.gate_booking_refusal(memory.read_snapshot(), self.settings, offered), expected)

        check('')
        self.write_complete_bill_fixture(replace(bill, actual_usd=Decimal('2.1'), usage_types=(
            replace(bill.usage_types[0], usd=Decimal(2)), bill.usage_types[1])))
        check('daily_limit')
        launch = json.dumps({
            'attempt': ended.attempt, 'time': today, 'instance_type': 'c7a.4xlarge', 'result': 'launched',
        }) + '\n'
        with launches.open('a') as stream:
            _ = stream.write(launch)
        check('')
        # Rewrite an earlier row and grow the same file in one change.
        _ = launches.write_text(unrelated + launch.replace('c7a.4xlarge', 'm7a.8xlarge') + unrelated)
        check('daily_limit')
        _ = launches.write_text(unrelated + launch)
        check('')
        write_text_atomic(launches, unrelated)
        check('daily_limit')

        with self.subTest(change='an older snapshot after a new booking'):
            write_text_atomic(launches, unrelated + launch)
            check('')
            before_booking = memory.read_snapshot()
            with self.book.transaction() as state:
                state.gate_reservations.append(ledger.GateReservation('new-booking', now, now + 3600,
                    Decimal(25), Decimal(0), region='us-east-2'))
            after_booking = memory.read_snapshot()
            self.assertEqual(memory.gate_booking_refusal(after_booking, self.settings, offered), 'daily_limit')
            with self.assertRaisesRegex(ledger.LedgerUnavailable, 'Cost files changed during the spending check'):
                _ = memory.gate_booking_refusal(before_booking, self.settings, offered)

        with self.subTest(change='ledger rows after a rewrite'):
            before = memory.read_snapshot().evidence
            observation, booking = before.observations[0], before.gate_reservations[0]
            before.observations.clear()
            before.gate_reservations.clear()
            with self.book.transaction() as state:
                state.charge_refresh_at = now
            after = memory.read_snapshot().evidence
            self.assertIs(after.observations[0], observation)
            self.assertIs(after.gate_reservations[0], booking)
            self.assertEqual(after, self.book.read_snapshot())

        original = self.book.path.read_text()
        for key, field in (('observations', 'at'), ('gate_reservations', 'expires')):
            with self.subTest(change=f'{key}.{field} becomes a float'):
                document = ledger.mapping(cast(object, json.loads(original)))
                record = ledger.rows(document, key)[0]
                record[field] = float(ledger.instant(record, field))
                write_text_atomic(self.book.path, json.dumps(document))
                with self.assertRaisesRegex(ledger.LedgerUnavailable, f'{field}: expected nonnegative integer'):
                    _ = memory.read_snapshot()
        write_text_atomic(self.book.path, original)
        self.assertEqual(memory.read_snapshot().evidence, self.book.read_snapshot())

    def test_snapshot_skips_decode_until_replacement_and_returns_private_evidence(self) -> None:
        booking = ledger.GateReservation('first', self.start, self.start + 600, Decimal(1), Decimal(0))
        with self.book.transaction() as evidence:
            evidence.gate_reservations.append(booking)
            evidence.decision['limits'] = ['first limit']
        original = self.book.path.read_text()
        inode = self.book.path.stat().st_ino
        reader = ledger.GateSpendingReader(self.state)
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            first = reader.read_snapshot().evidence
            first.gate_reservations.clear()
            cast(list[str], first.decision['limits']).clear()
            second = reader.read_snapshot().evidence
            self.assertEqual(second.gate_reservations, [booking])
            self.assertEqual(second.decision, {'limits': ['first limit']})
            decode.assert_called_once()

            write_text_atomic(self.book.path, original.replace('"first"', '"other"'))
            self.assertNotEqual(self.book.path.stat().st_ino, inode)
            self.assertEqual(reader.read_snapshot().evidence.gate_reservations, [replace(booking, attempt='other')])
            self.assertEqual(decode.call_count, 2)

    def test_spending_history_keeps_midnight_sums_and_refusal_text(self) -> None:
        midnight = self.start + 86400
        self.inventory(self.start)
        self.observe(self.start, 'running')
        self.observe(self.start + 3600, 'stopped')
        self.costs({'daily_limit_usd': '20'})
        _ = (self.root / 'cloud_gate.conf').write_text('regions=us-east-2\nroot_gib=30\n')
        closed = ledger.GateReservation('closed', self.start + 120, self.start + 600, Decimal('2'), Decimal('.1'),
            ledger.GateTerminated(self.start + 360, 'i-closed'), 'm7a.4xlarge', region='us-east-2')
        crossing = replace(closed, attempt='crossing', at=midnight - 120, expires=midnight + 600,
                          state=ledger.GateTerminated(midnight + 120, 'i-crossing'))
        running = replace(crossing, attempt='running', state=ledger.GateRunning('i-running'))
        with self.book.transaction() as state:
            state.gate_reservations.extend((closed, crossing, running))
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', midnight, self.start, midnight,
            Decimal(2), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(2), Decimal(1)),)))
        settings = config.read_settings(self.settings)
        reader = ledger.GateSpendingReader(self.state)

        def costs_and_refusal(now: int) -> tuple[tuple[ledger.DailySpend, ...], str]:
            days = ledger.gate_spend_days(self.book.priced_snapshot(now), settings, self.book.read_bills(), now)
            proposal = ledger.GateReservation('proposal', now, now + 600, Decimal(5), Decimal(30),
                instance_type='m7a.4xlarge', region='us-east-2')
            refusal = self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, proposal)
            self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, proposal), refusal)
            return days, refusal

        before, after = midnight - 1, midnight + 121
        cold_before = costs_and_refusal(before)
        self.assertEqual(costs_and_refusal(before), cold_before)
        warm_after = costs_and_refusal(after)
        self.assertEqual(costs_and_refusal(after), warm_after)
        write_text_atomic(self.book.path, self.book.path.read_text())
        self.assertEqual(costs_and_refusal(after), warm_after)
        self.assertEqual(costs_and_refusal(before), cold_before)
        self.assertEqual((cold_before[1], warm_after[1]), ('daily_limit', 'daily_limit'))
        self.assertNotEqual(cold_before[0], warm_after[0])

    def test_replaced_ledger_recalculates_closed_gate_costs(self) -> None:
        self.inventory(self.start)
        booking = ledger.GateReservation('closed', self.start, self.start + 3600, Decimal(1), Decimal(0),
            ledger.GateTerminated(self.start + 900, 'i-closed'), 'm7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(booking)
        now = self.start + 1800
        reader = ledger.GateSpendingReader(self.state)
        first = ledger.gate_compute_intervals(reader.read_snapshot().evidence, now, 60)
        self.assertEqual(ledger.gate_compute_intervals(reader.read_snapshot().evidence, now + 1, 60), first)
        write_text_atomic(self.book.path, self.book.path.read_text())
        self.assertEqual(ledger.gate_compute_intervals(reader.read_snapshot().evidence, now + 1, 60), first)
        with self.book.transaction() as state:
            state.gate_reservations[0] = replace(booking, state=ledger.GateTerminated(now, 'i-closed'))
        changed = ledger.gate_compute_intervals(reader.read_snapshot().evidence, now + 1, 60)
        self.assertEqual((first[0].usd, changed[0].usd), (Decimal('.25'), Decimal('.5')))

        with self.subTest(launch='recovered after the billing stop'):
            recovered = replace(booking, attempt='recovered', state=ledger.GateRunning('i-recovered'))
            with self.book.transaction() as state:
                state.gate_reservations.append(recovered)
            self.book.record_gate_runtime(recovered.attempt, 'i-recovered', ledger.GateRuntimeObservation(now, 'shutting-down'))
            store.append_line(self.book.launch_history_path, {'attempt': recovered.attempt, 'time': now + 398,
                              'result': 'launched', 'instance_type': recovered.instance_type})
            self.book.resolve_gate(recovered.attempt, ledger.GateTerminated(now + 398, 'i-recovered'))
            priced = self.book.read_gate_booking(recovered.attempt)
            assert priced is not None and isinstance(priced.state, ledger.GateTerminated)
            with mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state):
                cost = show.gate_costs()['gate-recovered']
            assert isinstance(cost, Decimal)
            self.assertEqual((priced.state.at - priced.at, cost), (0, Decimal(0)))

    def test_bill_change_restores_the_reconciliation_floor_for_the_daily_cap(self) -> None:
        self.costs({'daily_limit_usd': '20'})
        self.replace('accounting_zone', 'America/New_York')
        end = self.start + 86400
        now = end + 60
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.observe(now, 'terminated')
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation('closed', end - 3600, end,
                Decimal('8.15'), Decimal(0), ledger.GateTerminated(end, 'i-closed'),
                'm7a.4xlarge', region='us-east-2'))
            state.reconciliations.append(ledger.CostReconciliation(end, self.start, end, Decimal(0),
                'Cost Explorer', established_days=(ledger.EstablishedDayCost('2026-01-15', Decimal(21)),)))
        saved = self.book.path.read_bytes()
        bill = ledger.ChargeRead('2026-01-15', end, self.start, end, Decimal('8.15'), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE2-PublicIPv4:InUseAddress', Decimal(0), Decimal(1), 'Hrs'),))
        self.write_complete_bill_fixture(bill)
        with mock.patch.object(self.book, '_save'):
            first = self.guard(now)
            self.assertIs(type(first), ledger.SpendingAllowed)
            assert isinstance(first.evidence.costs, ledger.CostEstimate)
            self.assertEqual(first.evidence.costs.daily.usd, Decimal('8.15'))

            self.write_complete_bill_fixture(replace(bill, at=now, actual_usd=Decimal(21)))
            second = self.guard(now)
        self.assertEqual(self.book.path.read_bytes(), saved)
        assert isinstance(second.evidence.costs, ledger.CostEstimate)
        self.assertEqual((type(second), second.evidence.costs.daily.usd), (ledger.SpendingRefused, Decimal(21)))
        assert isinstance(second, ledger.SpendingRefused)
        self.assertEqual(second.reason, 'daily_limit')

    def test_charge_read_caches_refresh_after_file_replacement(self) -> None:
        end = self.start + 86400
        usage = ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(2), Decimal(1), 'Hrs')
        bill = ledger.ChargeRead('2026-01-15', end, self.start, end, Decimal(2), Decimal(0), Decimal(0), (usage,))
        self.write_complete_bill_fixture(bill)
        path = self.state / 'charges' / '2026-01-15.json'
        check = self.bill_limit_check(end)
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            self.assertEqual(check(), '')
            reads = decode.call_count
            self.assertEqual(check(), '')
            self.assertEqual(decode.call_count, reads)
            replacement = replace(bill, actual_usd=Decimal(3), usage_types=(replace(usage, usd=Decimal(3)),))
            write_text_atomic(path, json.dumps(ledger.charge_record(replacement)))
            self.assertEqual(check(), 'daily_limit')
            self.assertGreater(decode.call_count, reads)

    def test_charge_read_caches_refresh_after_a_rewrite_with_the_same_mtime(self) -> None:
        end = self.start + 86400
        usage = ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(2), Decimal(1), 'Hrs')
        bill = ledger.ChargeRead('2026-01-15', end, self.start, end, Decimal(2), Decimal(0), Decimal(0), (usage,))
        self.write_complete_bill_fixture(bill)
        path = self.state / 'charges' / '2026-01-15.json'
        check = self.bill_limit_check(end)
        self.assertEqual(check(), '')
        before = path.stat()
        replacement = replace(bill, actual_usd=Decimal(3), usage_types=(replace(usage, usd=Decimal(3)),))
        self.write_complete_bill_fixture(replacement)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns))
        self.assertEqual(check(), 'daily_limit')

    def bill_limit_check(self, bill_end: int) -> Callable[[], str]:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.costs({'daily_limit_usd': '2.5'})
        ended = bill_end + 3600
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation('closed', bill_end, ended, Decimal(1), Decimal(0),
                ledger.GateTerminated(ended, 'fixture'), 'm7a.4xlarge', region='us-east-2'))
        reader = ledger.GateSpendingReader(self.state)
        proposal = ledger.GateReservation('preview', ended, ended + 60, Decimal(0), Decimal(0), region='us-east-2')
        return lambda: reader.gate_booking_refusal(reader.read_snapshot(), self.settings, proposal)

    def test_november_20_carries_storage_when_the_dispatch_record_proves_refusal(self) -> None:
        bill_start = instant('2026-11-18T00:00:00+00:00')
        today = bill_start + 2 * 86400
        now = today + 7200
        self.book.record_inventory(ledger.ResourceInventory(bill_start, (), 'fixture', builder_removed=True))
        self.observe(bill_start, 'terminated')
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-11-18', now, bill_start, bill_start + 86400,
            Decimal('7.73'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:c7a.4xlarge', Decimal('6.00'), Decimal(2), 'Hrs'),
                ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('1.16')),
                ledger.UsageTypeCost('USE2-EBS:SnapshotUsage', Decimal('.01')),
                ledger.UsageTypeCost('USE2-TimedStorage-ByteHrs', Decimal('.01')),
                ledger.UsageTypeCost('USE2-Requests-Tier1', Decimal('.20')),
                ledger.UsageTypeCost('USE2-DataTransfer-Out-Bytes', Decimal('.07')),
                ledger.UsageTypeCost('USE2-PublicIPv4:InUseAddress', Decimal('.26')),
                ledger.UsageTypeCost('CostExplorer-APIRequest', Decimal('.02')),
            )))
        journal = self.state / 'hana' / 'provider'
        journal.mkdir(parents=True)
        starts: list[tuple[Path, dict[str, object]]] = []
        with self.book.transaction() as evidence:
            for generation in range(1, 27):
                at = today + 142 * generation
                evidence.hana_compute.append(ledger.HanaComputeExposure(at, at + 600, generation,
                    Decimal('.288'), ledger.HanaExposureClosed(at + 136), region='us-east-2'))
                _ = (journal / f'bootstrap-{generation}.json').write_text(json.dumps({
                    'version': 1, 'token': f'bootstrap-{generation}', 'deployment': 'fixture',
                    'action': 'bootstrap', 'generation': generation, 'dispatched': True,
                    'dispatched_at': at, 'accepted': True, 'accepted_at': at + 1, 'acceptance_source': 'direct',
                    'bootstrap_puts': 3, 'descriptor': {},
                }))
                path = journal / f'start-{generation}.json'
                start: dict[str, object] = {'version': 1, 'token': f'start-{generation}', 'deployment': 'fixture',
                         'action': 'start', 'generation': generation, 'dispatched': True,
                         'dispatched_at': at + 2, 'cancelled': True,
                         'cancellation_at': at + 122, 'cancelled_at': float(at + 122)}
                starts.append((path, start))
                _ = path.write_text(json.dumps(start))
            evidence.gate_reservations.append(ledger.GateReservation('refused', today, today + 600,
                Decimal(3), Decimal(1), state=ledger.GateAbsent(today + 60), region='us-east-2'))

        legacy = spend.read_spend(self.settings, self.state, now, '2026-11-20')
        assert isinstance(legacy, spend.Spend)
        # Each dispatch without a refusal record adds its compute estimate.
        self.assertEqual(legacy.days[0].usd, Decimal('1.99288'))

        for path, record in starts:
            _ = path.write_text(json.dumps({**record, 'start_refusal_code': 'Blocked'}))

        published = spend.read_spend(self.settings, self.state, now, '2026-11-20')
        assert isinstance(published, spend.Spend)
        self.assertEqual([(day.day, day.usd) for day in published.days], [
            ('2026-11-20', Decimal('1.18')),
            ('2026-11-19', Decimal('1.18')),
            ('2026-11-18', Decimal('7.73')),
            *((f'2026-11-{day:02d}', Decimal('1.71')) for day in range(17, 0, -1)),
        ])
        self.assertEqual(published.days[0].runs, 0)
        costs = self.guard(now).evidence.costs
        assert isinstance(costs, ledger.CostEstimate)
        self.assertEqual((costs.daily.usd, costs.monthly.usd), (Decimal('1.18'), Decimal('10.09')))

    def test_run_related_usage_stays_on_run_days_and_unknown_usage_stays_on_idle_days(self) -> None:
        self.costs({'cost_explorer_read_usd': '.01', 'cost_explorer_interval_seconds': '86400'})
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        end = self.start + 86400
        bill = ledger.ChargeRead('2026-01-15', end, self.start, end,
            Decimal(21), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal(1)),
                ledger.UsageTypeCost('USE2-EBS:VolumeP-IOPS.gp3', Decimal(3)),
                ledger.UsageTypeCost('USE2-PublicIPv4:InUseAddress', Decimal(5)),
                ledger.UsageTypeCost('UnknownUsage', Decimal(9)),
                ledger.UsageTypeCost('USE2-Requests-Tier1', Decimal(3)),
            ))
        now = end + 2 * 86400 + 7200
        with self.book.transaction() as evidence:
            evidence.cost_explorer_request_fees.extend(
                ledger.CostExplorerRequestFee(at, Decimal('.01')) for at in range(end, now, 86400))
            evidence.gate_reservations.append(ledger.GateReservation(
                'completed', end, end + 86400, Decimal(2), Decimal(0),
                state=ledger.GateTerminated(end + 86400, 'fixture'), region='us-east-2'))
        settings = config.read_settings(self.settings)
        for extra_usage, extra_carry in (
            ((), Decimal(0)),
            ((
                ledger.UsageTypeCost('USE1-APIRequest', Decimal('30.84'), Decimal(3084), 'Requests'),
                ledger.UsageTypeCost('APIRequest', Decimal('.01')),
                ledger.UsageTypeCost('USE2-AWSSecretsManagerAPIRequest', Decimal('.25')),
            ), Decimal('.25')),
        ):
            with self.subTest(extra_usage=extra_usage):
                self.write_complete_bill_fixture(replace(bill,
                    actual_usd=bill.actual_usd + sum(row.usd for row in extra_usage),
                    usage_types=(*bill.usage_types, *extra_usage)))
                days = {row.day: row for row in self.book.spend_days(settings, now)}
                for day, base_usd in (('2026-01-16', 69), ('2026-01-17', 21), ('2026-01-18', 13)):
                    spend_day = days[day]
                    expected = Decimal(base_usd) + extra_carry
                    self.assertEqual(spend_day.usd, expected, day)
                    self.assertEqual(spend_day.query_usd, Decimal('.01'), day)
                    self.assertEqual(sum(row.usd for row in spend_day.intervals), expected + Decimal('.01'), day)

    def test_legacy_start_cancellation_keeps_the_base_exposure(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        now = self.start + 3600
        journal = self.state / 'hana' / 'provider'
        journal.mkdir(parents=True)
        _ = (journal / 'start.json').write_text(json.dumps({
            'action': 'start', 'generation': 1, 'cancelled': True, 'cancelled_at': self.start + 1,
        }))
        _ = (journal / 'stop.json').write_text(json.dumps({
            'action': 'stop', 'generation': 1, 'dispatched': True, 'accepted': True, 'accepted_at': now - 1,
        }))
        with self.book.transaction() as state:
            state.hana_compute.append(ledger.HanaComputeExposure(
                self.start, now, 1, Decimal(2), ledger.HanaExposureClosed(now), region='us-east-2'))

        published = spend.read_spend(self.settings, self.state, now, '2026-01-15')
        assert isinstance(published, spend.Spend)
        self.assertEqual(published.days[0].usd, Decimal(2))
        preview = self.book.placement_spending_preview(self.book.read_snapshot(), self.settings, now)
        self.assertIsInstance(preview, ledger.SpendingAllowed)
        costs = preview.evidence.costs
        assert isinstance(costs, ledger.CostEstimate)
        self.assertEqual((costs.daily.usd, costs.monthly.usd), (Decimal(2), Decimal(2)))

    def test_active_builder_at_utc_midnight_keeps_the_base_estimate(self) -> None:
        midnight = self.start + 86400
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.observe(midnight - 3600, 'running')
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', midnight, self.start, midnight,
            Decimal('.50'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('.40')),
                ledger.UsageTypeCost('USE2-Requests-Tier1', Decimal('.10')),
            )))

        published = spend.read_spend(self.settings, self.state, midnight, '2026-01-16')
        assert isinstance(published, spend.Spend)
        self.assertEqual(published.days[0].usd, Decimal('.50'))
        preview = self.book.placement_spending_preview(self.book.read_snapshot(), self.settings, midnight)
        self.assertIsInstance(preview, ledger.SpendingAllowed)
        costs = preview.evidence.costs
        assert isinstance(costs, ledger.CostEstimate)
        self.assertEqual((costs.daily.usd, costs.monthly.usd), (Decimal(0), Decimal(1)))

    def test_unconfirmed_expiry_at_utc_midnight_keeps_base_admission(self) -> None:
        self.costs({'daily_limit_usd': '.45'})
        midnight = self.start + 86400
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', midnight, self.start, midnight,
            Decimal('.50'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('.40')),
                ledger.UsageTypeCost('USE2-Requests-Tier1', Decimal('.10')),
            )))
        for kind in ('Hana permit', 'gate reservation'):
            with self.subTest(kind=kind):
                with self.book.transaction() as state:
                    state.gate_reservations = []
                    state.hana_compute = []
                    if kind == 'Hana permit':
                        state.hana_compute.append(ledger.HanaComputeExposure(
                            midnight - 3600, midnight, 1, Decimal(0), region='us-east-2'))
                    else:
                        state.gate_reservations.append(ledger.GateReservation(
                            'fixture', midnight - 3600, midnight, Decimal(0), Decimal(0),
                            ledger.GateRunning('fixture'), region='us-east-2'))

                published = spend.read_spend(self.settings, self.state, midnight, '2026-01-16')
                assert isinstance(published, spend.Spend)
                self.assertEqual(published.days[0].usd, Decimal('.50'))
                preview = self.book.placement_spending_preview(self.book.read_snapshot(), self.settings, midnight)
                assert isinstance(preview, ledger.SpendingRefused)
                self.assertEqual(preview.reason, 'daily_limit')
                costs = preview.evidence.costs
                assert isinstance(costs, ledger.CostEstimate)
                self.assertEqual((costs.daily.usd, costs.monthly.usd), (Decimal(0), Decimal(0)))

    def test_idle_carry_uses_new_run_exposures_without_a_kind_check(self) -> None:
        midnight = self.start + 86400
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', midnight, self.start, midnight,
            Decimal('.50'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('.40')),
                ledger.UsageTypeCost('USE2-Requests-Tier1', Decimal('.10')),
            )))
        for end, amount in (
                (ledger.RunEndUnconfirmed(), Decimal('.50')),
                (ledger.RunEndConfirmed(midnight), Decimal('.50')),
                (ledger.RunEndConfirmed(midnight - 1), Decimal('.40'))):
            with self.subTest(end=end):
                exposure = ledger.RunExposure(midnight - 60, end)
                with mock.patch.object(ledger.LedgerEvidence, 'run_exposures', return_value=(exposure,)):
                    published = spend.read_spend(self.settings, self.state, midnight, '2026-01-16')
                assert isinstance(published, spend.Spend)
                self.assertEqual(published.days[0].usd, amount)

    def test_pending_gate_keeps_the_base_estimate_with_retained_volume_usage(self) -> None:
        self.costs({})
        day = self.start + 86400
        now = day + 3600
        self.inventory(self.start, '744')
        self.observe(self.start, 'terminated')
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', now, self.start, day,
            Decimal('.50'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('.20')),
                ledger.UsageTypeCost('USE2-EBS:VolumeP-IOPS.gp3', Decimal('.20')),
                ledger.UsageTypeCost('USE2-Requests-Tier1', Decimal('.10')),
            )))
        pending = ledger.GateReservation('pending', day, now + 3600, Decimal(1), Decimal('.25'), region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(pending)
        published = spend.read_spend(self.settings, self.state, now, '2026-01-16')
        assert isinstance(published, spend.Spend)
        # Base 740aae528 includes the previous bill's retained volume usage.
        self.assertEqual(published.days[0].usd, Decimal('1.50'))
        proposed = ledger.GateReservation('next', now, now + 3600, Decimal(1), Decimal('.25'), region='us-east-2')
        self.costs({'daily_limit_usd': '4'})
        self.assertEqual(self.book.reserve_gate(self.settings, proposed), ledger.GateCapReached('daily_limit'))

    def test_gap_between_bills_keeps_the_base_guard_total(self) -> None:
        self.costs({'cost_explorer_unchanged_reads': '1'})
        second = self.start + 86400
        third = second + 86400
        now = third + 86400
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.observe(second, 'running')
        self.observe(second + 10800, 'terminated')
        self.write_complete_bill_fixture(ledger.ChargeRead(
            '2026-01-15', now, self.start, second, Decimal(2), Decimal(0), Decimal(0)))
        self.write_complete_bill_fixture(ledger.ChargeRead(
            '2026-01-17', now, third, now, Decimal(5), Decimal(0), Decimal(0)))
        published = spend.read_spend(self.settings, self.state, now, '2026-01-18')
        assert isinstance(published, spend.Spend)
        self.assertEqual(sum((day.usd for day in published.days if day.day < '2026-01-18'), Decimal(0)),
                         Decimal('83.449'))
        self.assertEqual([day.usd for day in published.days if day.source == 'AWS bill'], [Decimal(5), Decimal(2)])
        gap = next(day for day in published.days if day.day == '2026-01-16')
        self.assertEqual(gap.source, 'estimated from the newest bill')
    def test_month_keeps_an_unsettled_day_older_than_a_settled_day(self) -> None:
        self.replace('cost_explorer_interval_seconds', '1')
        self.replace('cost_explorer_lookback_days', '5')
        self.replace('cost_explorer_watch_days', '5')
        self.replace('cost_explorer_unchanged_reads', '2')
        november_bill = instant('2026-11-29T00:00:00+00:00')
        december_bill = instant('2026-12-02T00:00:00+00:00')
        now = december_bill + 86401
        self.inventory(november_bill)
        self.observe(november_bill, 'terminated')
        write_settled_bill(self.state, ledger.ChargeRead(
            '2026-11-29', now, november_bill, november_bill + 86400, Decimal(3), Decimal(0), Decimal(0)), self.settings)
        write_settled_bill(self.state, ledger.ChargeRead(
            '2026-12-02', now, december_bill, december_bill + 86400, Decimal(5), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal(3), Decimal(1), 'Hrs'),
                ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal(2)),
            )), self.settings)

        published = spend.read_spend(self.settings, self.state, now, '2026-12-02')
        assert isinstance(published, spend.Spend), published
        self.assertEqual([(day.day, day.source, day.usd) for day in published.days], [
            ('2026-12-02', 'AWS bill', Decimal(5)),
            ('2026-12-01', 'estimated from the newest bill', Decimal(2)),
            ('2026-11-29', 'AWS bill', Decimal(3)),
        ])
        month = spend.month_spend(published.days, date(2026, 12, 2), pace_days=7)
        assert month is not None
        self.assertEqual(month.to_date, Decimal(7))
        self.assertEqual((month.pace, month.billed_days), (Decimal(3), 1))

        read = ledger.ChargeRead('2026-12-01', now, december_bill - 86400, december_bill,
                                 Decimal(17), Decimal(2), Decimal(0))
        _ = (self.state / 'charges' / '2026-12-01.json').write_text(json.dumps(ledger.charge_record(read)))
        for cutoff, expected in (
            ('2026-11-29', [('2026-12-02', None), ('2026-11-29', None)]),
            ('2026-12-01', [('2026-12-02', None), ('2026-12-01', ledger.BillSoFar(Decimal(17), Decimal(0))),
                            ('2026-11-29', None)]),
        ):
            with self.subTest(cutoff=cutoff):
                shown = spend.read_spend(self.settings, self.state, now, cutoff)
                assert isinstance(shown, spend.Spend), shown
                self.assertEqual([(day.day, day.bill_so_far) for day in shown.days], expected)

    def test_quota_refusal_without_saved_time_is_expired(self) -> None:
        pool = ledger.SpotQuotaPool('us-west-2', ledger.SpotQuotaClass.STANDARD)
        self.book.record_gate_quota_refusal(pool, self.start)
        document = ledger.mapping(cast(object, json.loads(self.book.path.read_text())))
        row, = ledger.rows(document, 'gate_quota_refusals')
        del row['at']
        _ = self.book.path.write_text(json.dumps(document))
        self.assertEqual(self.book.read_snapshot().gate_quota_refusals, [])

    def test_quota_refusal_requires_a_finite_send_after_the_latest_refusal(self) -> None:
        pool = ledger.SpotQuotaPool('us-west-2', ledger.SpotQuotaClass.STANDARD)
        for case, refusal_times, sent_at in (
            ('older write', (102, 100), self.start + 101),
            ('NaN', (102,), float('nan')),
            ('positive infinity', (102,), float('inf')),
            ('negative infinity', (102,), float('-inf')),
        ):
            with self.subTest(case=case):
                with self.book.transaction() as evidence:
                    evidence.gate_reservations.append(ledger.GateReservation(
                        case, self.start, self.start + 1200, Decimal('.8'), Decimal('.02'),
                        instance_type='m7a.8xlarge', region=pool.region))
                for seconds in refusal_times:
                    self.book.record_gate_quota_refusal(pool, self.start + seconds)
                with mock.patch.object(time, 'time', return_value=self.start + 103):
                    self.book.resolve_gate(case, ledger.GateRunning('fixture'), launch_sent_at=sent_at)
                refusal, = self.book.read_snapshot().gate_quota_refusals
                self.assertEqual((refusal.pool, refusal.at), (pool, self.start + 102))

    def observe(self, at: int, state: ledger.InstanceState) -> None:
        self.book.observe(ledger.InstanceObservation(at, state, "fake DescribeInstances"))

    def notice(self, event: ledger.LimitEvent) -> bool:
        document = cast(dict[str, object], json.loads(self.book.path.read_text()))
        decision = cast(dict[str, object], document["decision"])
        self.assertEqual(decision["status"], "refused", "Publish refusal before delivery")
        self.notices.append(event)
        return True

    def guard(self, at: int, purpose: ledger.SpendingPurpose = "admission") -> ledger.SpendingDecision:
        return self.book.guard(self.settings, purpose, at, self.notice, clock=lambda: 0.0)

    def estimate(self, at: int) -> ledger.CostEstimate:
        return self.book.estimate(config.read_settings(self.settings), at)

    def running(self, at: int) -> None:
        self.inventory(at)
        self.observe(at, "running")

    def test_spot_quota_classes_use_the_machine_lists(self) -> None:
        configuration = conf.read('cloud_gate')
        self.assertEqual(ledger.spot_quota_class('g6.2xlarge', configuration), ledger.SpotQuotaClass.G_AND_VT)
        self.assertEqual(ledger.spot_quota_class('m7a.8xlarge', configuration), ledger.SpotQuotaClass.STANDARD)
        self.assertEqual(ledger.gate_vcpus('unlisted.2xlarge', configuration), 0)

    def test_spot_quota_snapshot_can_omit_the_p_limit(self) -> None:
        path = self.state / 'spot-prices.json'
        region = {'region': 'us-east-2', 'read_at': self.start, 'standard_vcpus': '128', 'gpu_vcpus': '32'}
        p_limits: tuple[dict[str, str], ...] = ({}, {'p_vcpus': '96'})
        for p_limit in p_limits:
            with self.subTest(p_limit=p_limit):
                _ = path.write_text(json.dumps({'regions': [{**region, **p_limit}]}))
                quota, = ledger.read_spot_quotas(self.state)
                self.assertEqual(quota.limit(ledger.SpotQuotaClass.STANDARD), Decimal(128))
                self.assertEqual(quota.limit(ledger.SpotQuotaClass.G_AND_VT), Decimal(32))
                self.assertEqual(quota.limit(ledger.SpotQuotaClass.P), Decimal(96) if p_limit else ledger.NoSpotQuota())

    def test_gpu_trial_budget_counts_booked_cost_and_open_maximum(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        limits = conf.read('cloud_gate')
        limit = conf.decimal(limits.text('gpu_size_trial_limit_usd'))
        scope = ledger.GateTrialBudget('gpu-trial', limit)
        first = ledger.GateReservation('gpu-first', self.start, self.start + 3600, limit / 3, Decimal(0),
                                       region='us-east-2', mode='gpu-size-trial', trial=scope)
        second = replace(first, attempt='gpu-second')
        self.assertIsInstance(self.book.reserve_gate(self.settings, first), ledger.GateReserved)
        self.book.resolve_gate(first.attempt, ledger.GateTerminated(self.start + 3600, 'i-first'))
        self.assertIsInstance(self.book.reserve_gate(self.settings, second), ledger.GateReserved)
        next_box = replace(first, attempt='gpu-third', usd_per_hour=limit / 2)
        decision = self.book.reserve_gate(self.settings, next_box)
        self.assertEqual(decision, ledger.GateCapReached('gpu_size_trial_limit_usd'))
        rows = self.book.read_snapshot().gate_reservations
        self.assertEqual(len(rows), 2)
        self.assertIsInstance(rows[0].state, ledger.GateTerminated)
        self.assertIsInstance(rows[1].state, ledger.GateLaunchPending)

        at = self.start + 10
        destination = 'eu-central-1'
        copy = ledger.GpuClosureCopy('copy', scope, 'gpu-bucket', 'closure.export',
            ledger.GpuBundleTransfer(75_000_000_000, Decimal('1.50')), at, COUNTED_IN_DAILY_LIMIT,
            route=ledger.GpuClosureCopyRoute('us-east-2', destination))
        with self.book.gpu_input_uploads(destination, copy.key, trial=scope.trial_id, action='copy', clock=lambda: at):
            admitted = self.book.reserve_gpu_closure_copy(self.settings, copy)
            self.assertEqual(admitted, copy)
            for state in ('pending', 'complete'):
                with self.subTest(copy=state):
                    proposed = replace(next_box, at=at, usd_per_hour=limit / 6)
                    self.assertEqual(self.book.reserve_gate(self.settings, proposed),
                                     ledger.GateCapReached('gpu_size_trial_limit_usd'))
                    _ = self.book.complete_gpu_closure_copy(copy.identity, at)
        charge, = self.book.read_snapshot().gpu_closure_copies
        self.assertEqual(charge, replace(copy, state=ledger.GpuClosureCopyCompleted(at)))
        days = self.book.spend_days(config.read_settings(self.settings), at + 1)
        day = next(row for row in days if row.day == datetime.fromtimestamp(at, UTC).date().isoformat())
        transfer, = (row for row in day.groups if row.group == 'data transfer')
        self.assertEqual(transfer.usd, copy.transfer.usd)

    def test_gpu_trial_reserves_the_cap_and_reprices_the_closed_box(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        request = ledger.GateReservation('gpu-first', self.start, self.start + 3600, Decimal('.8'), Decimal('.052'),
            instance_type='g6.2xlarge', region='eu-south-2', mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('gpu-trial', Decimal(1)),
            gpu_bundle_transfer=ledger.GpuBundleTransfer(9_750_000_000, Decimal('.195')))
        ledger.write_spot_prices(self.state, (ledger.RegionalSpotPrice(
            request.region, 'eu-south-2a', request.instance_type, Decimal('.32'), self.start),))
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        self.book.resolve_gate(request.attempt, ledger.GateRunning('i-gpu'))
        open_box, = self.book.priced_snapshot(self.start + 900).gate_reservations
        minimum = config.read_settings(self.settings).box_minimum_seconds
        self.assertEqual(open_box.rate, ledger.cap_rate(Decimal('.8')))
        self.assertEqual(ledger.trial_gate_cost(open_box, minimum), Decimal('.852'))

        self.book.resolve_gate(request.attempt, ledger.GateTerminated(self.start + 900, 'i-gpu'))
        closed, = self.book.priced_snapshot(self.start + 900).gate_reservations
        self.assertEqual(closed.rate, ledger.BoxRate(Decimal('.32'), ledger.SAVED_SPOT_PRICE))
        self.assertEqual(ledger.trial_gate_cost(closed, minimum), Decimal('.132'))

        midnight = self.start + 86400
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', midnight, self.start, midnight,
            Decimal('.06'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('EUS2-SpotUsage:g6.2xlarge', Decimal('.06'), Decimal('.25'), 'Hrs'),)))
        billed, = self.book.priced_snapshot(midnight).gate_reservations
        self.assertEqual(billed.rate, ledger.BoxRate(Decimal('.24'), 'AWS bill 2026-01-15'))
        self.assertEqual(ledger.trial_gate_cost(billed, minimum), Decimal('.112'))

    def test_gpu_trial_restart_cannot_increase_its_budget(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        limit = conf.decimal(conf.read('cloud_gate').text('gpu_size_trial_limit_usd'))
        first = ledger.GateReservation('gpu-first', self.start, self.start + 3600, limit / 3, Decimal(0),
            region='us-east-2', mode='gpu-size-trial', trial=ledger.GateTrialBudget('same-trial', limit / 2))
        self.assertIsInstance(self.book.reserve_gate(self.settings, first), ledger.GateReserved)
        restarted = ledger.CostLedger(self.state)
        second = replace(first, attempt='gpu-second', trial=ledger.GateTrialBudget('same-trial', limit))
        self.assertEqual(restarted.reserve_gate(self.settings, second), ledger.GateCapReached('gpu_size_trial_limit_usd'))
        self.assertEqual(restarted.read_snapshot().gate_reservations[0].trial, first.trial)

    def test_gpu_trial_still_obeys_the_daily_limit(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        limit = conf.decimal(conf.read('cloud_gate').text('gpu_size_trial_limit_usd'))
        self.costs({'daily_limit_usd': str(limit / 3)})
        request = ledger.GateReservation('gpu-daily', self.start, self.start + 3600, limit / 2, Decimal(0),
            mode='gpu-size-trial', region='us-east-2', trial=ledger.GateTrialBudget('trial', limit))
        self.assertEqual(self.book.reserve_gate(self.settings, request), ledger.GateCapReached('daily_limit'))
        destination = 'eu-central-1'
        copy = ledger.GpuClosureCopy('copy', ledger.GateTrialBudget('trial', limit), 'gpu-bucket', 'closure.export',
            ledger.GpuBundleTransfer(150_000_000_000, limit / 2), self.start, COUNTED_IN_DAILY_LIMIT,
            route=ledger.GpuClosureCopyRoute('us-east-2', destination))
        for cap, daily, monthly in (('daily_limit', limit / 3, limit), ('monthly_limit', limit, limit / 3)):
            with self.subTest(cap=cap):
                self.costs({'daily_limit_usd': str(daily), 'monthly_limit_usd': str(monthly)})
                self.assertEqual(self.book.reserve_gpu_closure_copy(self.settings, copy), ledger.GateCapReached(cap))
                self.assertEqual(self.book.read_snapshot().gpu_closure_copies, [])

        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '.30', 'monthly_limit_usd': '2', 'cost_explorer_read_usd': '0'})
        self.observe(self.start + 1, 'terminated')
        self.book.record_inventory(ledger.ResourceInventory(self.start + 1, (), 'fixture', builder_removed=True))
        midnight = instant('2026-02-01T00:00:00+00:00')
        crossing = replace(copy, reserved_at=midnight - 1, transfer=ledger.GpuBundleTransfer(10**10, Decimal('.20')))
        competing = ledger.GateReservation('new-month', midnight + 1, midnight + 3601, Decimal('.15'), Decimal(0))
        with self.book.gpu_input_uploads(destination, crossing.key, trial=crossing.trial.trial_id,
                                        action='copy', clock=lambda: midnight - 1):
            self.assertEqual(self.book.reserve_gpu_closure_copy(self.settings, crossing), crossing)
            for cap, daily, monthly in (('daily_limit', '.30', '2'), ('monthly_limit', '2', '.30')):
                with self.subTest(crossing_month=cap):
                    self.costs({'daily_limit_usd': daily, 'monthly_limit_usd': monthly})
                    self.assertEqual(self.book.reserve_gate(self.settings, competing), ledger.GateCapReached(cap))
            _ = self.book.complete_gpu_closure_copy(crossing.identity, midnight + 2)
        self.assertEqual(self.book.reserve_gate(self.settings, replace(competing, at=midnight + 3)),
                         ledger.GateCapReached('monthly_limit'))
        costs = ledger.costs_from_evidence(self.book.read_snapshot(), config.read_settings(self.settings), midnight + 3)
        charge, = (row for row in costs.intervals if row.kind == 'transfer')
        self.assertEqual((charge.start, charge.usd), (midnight + 2, crossing.transfer.usd))
        self.assertEqual(self.book.read_snapshot().gate_reservations, [])

        day = 86400
        for name, progress, expected, lock_region, lock_key in (
            ('before first part', 0, None, destination, 'another.export'),
            ('lost part reply', 2_500_000_000, Decimal('.05'), 'us-west-2', crossing.key),
            ('retry the same copy', 2_500_000_000, Decimal('.05'), destination, crossing.key),
            ('older copy still holds the controller', 2_500_000_000, Decimal('.05'), destination, crossing.key),
        ):
            with self.subTest(abandoned_copy=name):
                abandoned = replace(crossing, copy_id=name, reserved_at=midnight + day)
                later = midnight + 36 * day
                booking = replace(competing, attempt=name, at=later, expires=later + 3600)
                self.costs({'monthly_limit_usd': '2'})
                with self.book.gpu_input_uploads(destination, abandoned.key, trial=abandoned.trial.trial_id,
                                                action='copy', clock=lambda: abandoned.reserved_at):
                    self.assertEqual(self.book.reserve_gpu_closure_copy(self.settings, abandoned), abandoned)
                    if progress:
                        self.book.start_gpu_closure_copy_part(abandoned.identity, progress, abandoned.reserved_at + 1)
                    self.costs({'monthly_limit_usd': '.30'})
                    self.assertEqual(self.book.reserve_gate(self.settings, booking), ledger.GateCapReached('monthly_limit'))
                if name == 'older copy still holds the controller':
                    with control_lock(self.state / 'gpu-size-trial' / 'uploads'):
                        decision = self.book.reserve_gate(self.settings, booking)
                        self.assertEqual(decision, ledger.GateCapReached('monthly_limit'))
                        pending, = (row for row in self.book.read_snapshot().gpu_closure_copies
                                    if row.identity == abandoned.identity)
                        self.assertIsInstance(pending.state, ledger.GpuClosureCopyPending)
                action = 'copy' if (lock_region, lock_key) == (destination, crossing.key) else 'upload'
                with self.book.gpu_input_uploads(lock_region, lock_key, trial='another-trial', action=action,
                                                clock=lambda: later):
                    self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
                charges = [row for row in self.book.read_snapshot().gpu_closure_copies if row.identity == abandoned.identity]
                if expected is None:
                    self.assertEqual(charges, [])
                else:
                    archived, = charges
                    self.assertEqual(archived.transfer, ledger.GpuBundleTransfer(progress, expected))
                    interval, = archived.charge(later, reserve=False)
                    self.assertEqual((interval.start, interval.usd), (abandoned.reserved_at + 1, expected))
                self.book.resolve_gate(booking.attempt, ledger.GateAbsent(later))

    def test_a_refused_gate_booking_sends_one_limit_notice_each_day(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '1'})
        with mock.patch.object(self.book, 'start_limit_notice_delivery') as dispatch:
            for attempt in ('first', 'second'):
                request = ledger.GateReservation(attempt, self.start, self.start + 3600, Decimal(2), Decimal(0),
                                                 region='us-east-2')
                self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, request),
                                 'daily_limit')
                self.assertEqual(self.book.reserve_gate(self.settings, request), ledger.GateCapReached('daily_limit'))
        self.assertEqual(dispatch.call_count, 4)
        events = self.book.read_snapshot().events
        self.assertEqual([event.event_id for event in events], ['daily:2026-01-15'])
        self.assertIs(events[0].delivery, ledger.DeliveryState.PENDING)
        self.assertEqual(self.limit_notices, [])
        self.book.deliver_limit_notices(self.settings, self.start)
        self.assertIs(self.book.read_snapshot().events[0].delivery, ledger.DeliveryState.DELIVERED)
        self.assertEqual([notice.event_id for notice in self.limit_notices], ['daily:2026-01-15'])

    def test_repeated_observations_and_restart_charge_each_running_second_once(self) -> None:
        self.running(self.start)
        sample = ledger.PriceSample(self.start, Decimal("0.75"), "Spot fixture")
        self.book.record_price(sample)
        self.book.record_price(sample)
        self.observe(self.start + 1800, "running")
        self.observe(self.start + 1800, "running")
        self.observe(self.start + 3600, "stopped")
        before = self.estimate(self.start + 3600)
        self.book = ledger.CostLedger(self.state)
        self.observe(self.start + 3600, "stopped")
        after = self.estimate(self.start + 3600)
        self.assertEqual(before.monthly.usd, Decimal("0.75"))
        self.assertEqual(after, before)
        self.assertEqual(sum(r.end - r.start for r in after.intervals if r.kind == "instance"), 3600)

    def test_shutting_down_persists_without_compute_charges(self) -> None:
        self.running(self.start)
        self.book.record_price(ledger.PriceSample(self.start, Decimal("0.75"), "Spot fixture"))
        self.observe(self.start + 60, "shutting-down")
        self.book = ledger.CostLedger(self.state)
        self.assertEqual(self.book.read_snapshot().observations[-1].state, "shutting-down")
        self.observe(self.start + 120, "terminated")
        costs = self.estimate(self.start + 120)
        self.assertEqual(sum(r.end - r.start for r in costs.intervals if r.kind == "instance"), 60)
        self.assertEqual(costs.monthly.usd, Decimal("0.0125"))
        self.assertEqual(self.estimate(self.start + 86400).monthly.usd, costs.monthly.usd)

    def test_unknown_observation_rejection_keeps_evidence_and_allows_later_charging(self) -> None:
        self.running(self.start)
        before = self.book.path.read_bytes()
        with self.assertRaises(ledger.ObservationRejected):
            self.observe(self.start + 1800, "unknown")
        self.assertEqual(self.book.path.read_bytes(), before)
        self.observe(self.start + 3600, "stopped")
        self.assertEqual(self.estimate(self.start + 3600).monthly.usd, Decimal("1"))
        self.assertIsInstance(self.guard(self.start + 3600), ledger.SpendingAllowed)
        self.assertEqual(self.notices, [])

    def test_first_resource_requires_a_priced_inventory(self) -> None:
        for purpose in ("deployment", "start", "admission"):
            with self.subTest(purpose=purpose):
                self.assertIsInstance(self.guard(self.start, purpose), ledger.SpendingUnavailable)
        self.inventory(self.start)
        self.assertIsInstance(self.guard(self.start, "deployment"), ledger.SpendingAllowed)
        self.assertIsInstance(self.guard(self.start, "start"), ledger.SpendingUnavailable)
        self.observe(self.start, "stopped")
        self.assertIsInstance(self.guard(self.start, "start"), ledger.SpendingAllowed)

    def test_first_resource_reserves_known_fixed_costs(self) -> None:
        self.inventory(self.start, "400")
        self.observe(self.start, "stopped")
        for purpose in ("deployment", "start", "admission"):
            with self.subTest(purpose=purpose):
                self.assertIsInstance(self.guard(self.start, purpose), ledger.SpendingRefused)

    def test_stopped_instance_keeps_storage_charges_without_instance_time(self) -> None:
        start = instant("2026-01-15T00:00:00+00:00")
        self.inventory(start, "31")
        self.observe(start, "stopped")
        total = self.estimate(start + 43200)
        self.assertEqual(total.daily.usd, Decimal("0.5"))
        self.assertEqual(total.monthly.usd, Decimal("0.5"))
        self.assertFalse(any(r.kind == "instance" for r in total.intervals))

    def test_public_storage_components_remain_charged_after_stop(self) -> None:
        self.costs({"retained_storage_usd_per_month": "15", "root_storage_usd_per_month": "5",
                    "ipv4_usd_per_month": "3", "gp3_iops_usd_per_month": "4",
                    "gp3_throughput_usd_per_month": "4"})
        self.inventory(self.start)
        self.observe(self.start, "stopped")
        self.assertEqual(self.estimate(self.start + 43200).monthly.usd, Decimal("0.5"))

        self.book.record_inventory(ledger.ResourceInventory(self.start + 43200,
            (ledger.PricedResource('gate-shared', Decimal(1)),), 'builder removed', builder_removed=True))
        self.observe(self.start + 43200, 'terminated')
        self.book = ledger.CostLedger(self.state)
        self.assertTrue(self.book.read_snapshot().inventories[-1].builder_removed)
        self.assertEqual(self.estimate(self.start + 86400).monthly.usd, Decimal('0.5') + Decimal(1) / Decimal(62))
        self.book.record_inventory(ledger.ResourceInventory(self.start + 86400, (), 'no resources', builder_removed=True))
        self.assertEqual(self.estimate(self.start + 90000).monthly.usd, self.estimate(self.start + 86400).monthly.usd)

    def test_price_history_splits_time_and_uses_fallback_after_expiry(self) -> None:
        self.running(self.start)
        self.replace("price_max_age_seconds", "3600")
        self.book.record_price(ledger.PriceSample(self.start, Decimal("0.5"), "first Spot sample"))
        self.book.record_price(ledger.PriceSample(self.start + 1800, Decimal("0.25"), "second Spot sample"))
        total = self.estimate(self.start + 7200)
        self.assertEqual(total.monthly.usd, Decimal("1.00"))
        self.assertTrue(any("fallback_usd_per_hour" in row.source for row in total.intervals))

    def test_no_price_history_uses_the_configured_fallback(self) -> None:
        self.replace("fallback_usd_per_hour", "0.625")
        self.running(self.start)
        self.assertEqual(self.estimate(self.start + 3600).monthly.usd, Decimal("0.625"))

    def test_daily_spend_preserves_provisional_bill_state(self) -> None:
        aws_state = self.root / 'aws'
        self.book = ledger.CostLedger(aws_state)
        # One read settles each fixture bill, so the spend days show it as the bill.
        self.replace('cost_explorer_unchanged_reads', '1')
        self.inventory(self.start - 86400)
        self.observe(self.start - 86400, 'stopped')
        self.observe(self.start - 60, 'stopped')
        reading = ledger.ChargeRead('2026-01-14', self.start, self.start - 86400, self.start,
            Decimal(1), Decimal(0), Decimal(0), (ledger.UsageTypeCost('storage', Decimal(1)),))
        directory = aws_state / 'charges'
        directory.mkdir()
        for provisional, billed_fee, total in ((True, '0', '1.00'), (False, '0', '1.00'), (False, '0.01', '1.01')):
            with self.subTest(provisional=provisional, billed_fee=billed_fee):
                fee = Decimal(billed_fee)
                bill = replace(reading, provisional=provisional)
                if fee:
                    with self.book.transaction() as state:
                        state.cost_explorer_request_fees.append(ledger.CostExplorerRequestFee(self.start - 1, fee))
                    bill = replace(bill, actual_usd=bill.actual_usd + fee,
                                   usage_types=(*bill.usage_types, ledger.UsageTypeCost('USE1-APIRequest', fee)))
                _ = (directory / '2026-01-14.json').write_text(json.dumps(
                    ledger.charge_record(bill)))
                days = {row.day: row for row in self.book.spend_days(config.read_settings(self.settings), self.start + 120)}
                self.assertEqual(days['2026-01-14'].provisional_bill, provisional)
                self.assertEqual(days['2026-01-14'].source, 'AWS bill')
                self.assertEqual(days['2026-01-14'].usd, Decimal(total))
                self.assertFalse(days['2026-01-15'].provisional_bill)
                self.assertEqual(days['2026-01-15'].source, 'estimated from the newest bill')

        destination = 'eu-central-1'
        old_copy = ledger.GpuClosureCopy('old', ledger.GateTrialBudget('old', Decimal('6')), 'frankfurt', 'closure',
            ledger.GpuBundleTransfer(10**10, Decimal('.20')), self.start - 20, COUNTED_IN_DAILY_LIMIT,
            route=ledger.GpuClosureCopyRoute('us-east-2', destination))
        gate = ledger.GateReservation('active', self.start, self.start + 3600, Decimal(0), Decimal(0))
        self.assertIsInstance(self.book.reserve_gate(self.settings, gate), ledger.GateReserved)
        new_copy = replace(old_copy, copy_id='new', trial=ledger.GateTrialBudget('new', Decimal('6')),
                           reserved_at=self.start + 140)
        settings = config.read_settings(self.settings)
        cases = (('legacy', (), -10, Decimal('.20'), Decimal(0)),
                 ('recovered after midnight', ((10**10, -10, -9),), 10, Decimal('.20'), Decimal(0)),
                 ('abandoned after transfer', ((10**10, -10, -9),), 10, Decimal('.20'), Decimal(0)),
                 ('parts on both days', ((5 * 10**9, -10, -9), (10**10, -5, 5)), 10, Decimal('.10'), Decimal('.10')))
        for timing, parts, settle_offset, billed, today in cases:
            with self.subTest(timing=timing):
                with self.book.gpu_input_uploads(destination, old_copy.key, trial=old_copy.trial.trial_id,
                                                action='copy', clock=lambda: old_copy.reserved_at):
                    self.assertEqual(self.book.reserve_gpu_closure_copy(self.settings, old_copy), old_copy)
                    for end_byte, requested, finished in parts:
                        self.book.start_gpu_closure_copy_part(old_copy.identity, end_byte, self.start + requested)
                        self.book.finish_gpu_closure_copy_part(old_copy.identity, end_byte, self.start + finished)
                if timing == 'abandoned after transfer':
                    usage = (ledger.UsageTypeCost('USE2-EUC1-AWS-Out-Bytes', billed),)
                    _ = (directory / '2026-01-14.json').write_text(json.dumps(ledger.charge_record(
                        replace(reading, actual_usd=billed, usage_types=usage))))
                    saved = self.book.path.read_bytes()
                    now = self.start + 120
                    with mock.patch.dict(os.environ, {'BUILD_TARGETS_STATE_DIR': str(self.root)}):
                        page = {day['day']: day for day in aws_costs.read_saved_costs(now)['days']}
                    self.assertEqual(page['2026-01-14']['amount_usd'], '0.20')
                    self.assertEqual(page['2026-01-15']['amount_usd'], '0.00')
                    cli = next(day for day in self.book.spend_days(settings, now) if day.day == '2026-01-15')
                    transfer, = (row.usd for row in cli.groups if row.group == 'data transfer')
                    self.assertEqual(transfer, Decimal('0.00'))
                    pending, = self.book.read_snapshot().gpu_closure_copies
                    self.assertIsInstance(pending.state, ledger.GpuClosureCopyPending)
                    self.assertEqual(self.book.path.read_bytes(), saved)
                original = self.book.complete_gpu_closure_copy(old_copy.identity, self.start + settle_offset)
                _ = self.book.complete_gpu_closure_copy(old_copy.identity, self.start + 120)
                copies = self.book.read_snapshot().gpu_closure_copies
                self.assertEqual(copies, [original])
                self.assertEqual(ledger.period_cost(tuple(original.charge(self.start + 120, reserve=False)),
                                                   self.start, self.start + 120), today)

                with self.book.gpu_input_uploads(destination, new_copy.key, trial=new_copy.trial.trial_id,
                                                action='copy', clock=lambda: new_copy.reserved_at):
                    self.assertEqual(self.book.reserve_gpu_closure_copy(self.settings, new_copy), new_copy)
                    self.book.start_gpu_closure_copy_part(new_copy.identity, new_copy.transfer.size_bytes, self.start + 141)
                    self.book.finish_gpu_closure_copy_part(new_copy.identity, new_copy.transfer.size_bytes, self.start + 145)
                    _ = self.book.complete_gpu_closure_copy(new_copy.identity, self.start + 150)
                for unrelated in (Decimal(0), Decimal('.07')):
                    usage = (ledger.UsageTypeCost('USE2-EUC1-AWS-Out-Bytes', billed),
                             ledger.UsageTypeCost('USE2-DataTransfer-Out-Bytes', unrelated))
                    _ = (directory / '2026-01-14.json').write_text(json.dumps(
                        ledger.charge_record(replace(reading, actual_usd=billed + unrelated, usage_types=usage))))
                    for case, offset, expected in (('reuse', 120, Decimal(0)), ('new copy', 180, Decimal('.20'))):
                        with self.subTest(estimate=case, unrelated=unrelated):
                            day = next(row for row in self.book.spend_days(settings, self.start + offset) if row.day == '2026-01-15')
                            transfer, = (row.usd for row in day.groups if row.group == 'data transfer')
                            self.assertEqual(transfer, today + expected + unrelated)
                with self.book.transaction() as state:
                    state.gpu_closure_copies.clear()

    def rate_bill(self, day: str, rate: str) -> ledger.ChargeRead:
        start = instant(day + 'T00:00:00+00:00')
        reading = ledger.ChargeRead(day, start + 86400, start, start + 86400,
            Decimal(rate), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal(rate), Decimal(1), 'Hrs'),))
        directory = self.state / 'charges'
        directory.mkdir(exist_ok=True)
        _ = (directory / (day + '.json')).write_text(json.dumps(ledger.charge_record(reading)))
        return reading

    def allowance_bill(self, day: str, prefix: str = 'USE2-', *, multiplier: Decimal | int = 1) -> ledger.ChargeRead:
        start = instant(day + 'T00:00:00+00:00')
        reading = ledger.ChargeRead(day, start + 86400, start, start + 86400,
            Decimal('1.554') * multiplier, Decimal(0), Decimal(0), (
                ledger.UsageTypeCost(prefix + 'SpotUsage:m7a.8xlarge', Decimal('.8'), Decimal(1), 'Hrs'),
                ledger.UsageTypeCost(prefix + 'PublicIPv4:InUseAddress', Decimal('.6') * multiplier, Decimal(100), 'Hrs'),
                ledger.UsageTypeCost(prefix + 'EBS:VolumeUsage.gp3', Decimal('148.8') * multiplier, Decimal(200), 'GB-Month'),
                ledger.UsageTypeCost('Requests-Tier1', Decimal('.001') * multiplier, Decimal(1), 'Requests'),
                ledger.UsageTypeCost('USE2-Requests-Tier2', Decimal('.001') * multiplier, Decimal(1), 'Requests'),
                ledger.UsageTypeCost('TimedStorage-ByteHrs', Decimal('.001') * multiplier, Decimal(1), 'GB-Month'),
                ledger.UsageTypeCost('USW2-DataTransfer-Out-Bytes', Decimal('.001') * multiplier, Decimal(1), 'GB')))
        directory = self.state / 'charges'
        directory.mkdir(exist_ok=True)
        _ = (directory / (day + '.json')).write_text(json.dumps(ledger.charge_record(reading)))
        return reading

    def allowance_gate(self, *, region: str = 'us-east-2') -> ledger.GateReservation:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        _ = (self.root / 'cloud_gate.conf').write_text('regions=us-east-2 us-west-2\n# whole: 1..\nroot_gib=40\n')
        request = ledger.GateReservation('allowance', self.start + 3600, self.start + 7200, Decimal('.8'), Decimal('.02'),
                                         instance_type='m7a.8xlarge', region=region)
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(
            {'attempt': 'allowance' if number == 0 else str(number), 'time': request.at,
             'instance_type': request.instance_type, 'region': region, 'result': 'launched'}) + '\n'
            for number in range(4)))
        return request

    def test_bill_does_not_remove_the_open_allowance_from_admission(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '.28', 'monthly_limit_usd': '400'})
        _ = self.rate_bill('2026-01-14', '.8')
        request = ledger.GateReservation('open', self.start, self.start + 1200, Decimal('.8'), Decimal('.02'),
                                         instance_type='m7a.8xlarge', region='us-east-2')
        self.assertEqual(self.book.reserve_gate(self.settings, request), ledger.GateCapReached('daily_limit'))

    def test_run_outside_the_daily_limit_starts_at_the_daily_limit_and_keeps_the_words(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '.28', 'monthly_limit_usd': '400'})
        _ = self.rate_bill('2026-01-14', '.8')
        outside = OutsideDailyLimit('run the ten box trials')
        request = ledger.GateReservation('open', self.start, self.start + 1200, Decimal('.8'), Decimal('.02'),
                                         instance_type='m7a.8xlarge', region='us-east-2', daily_limit=outside)
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        saved, = self.book.read_snapshot().gate_reservations
        self.assertEqual(saved.daily_limit, outside)

    def test_monthly_limit_counts_a_run_outside_the_daily_limit(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '.28', 'monthly_limit_usd': '.28'})
        _ = self.rate_bill('2026-01-14', '.8')
        request = ledger.GateReservation('open', self.start, self.start + 1200, Decimal('.8'), Decimal('.02'),
                                         instance_type='m7a.8xlarge', region='us-east-2',
                                         daily_limit=OutsideDailyLimit('run the ten box trials'))
        self.assertEqual(self.book.reserve_gate(self.settings, request), ledger.GateCapReached('monthly_limit'))

    def daily_booking_after(self, first: DailyLimitScope) -> ledger.GateReserved | ledger.GateCapReached | ledger.GateAttemptEnded:
        """Book a counted run after a first run of the given scope; each run alone fits the daily limit."""
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '.5', 'monthly_limit_usd': '400'})
        booking = ledger.GateReservation('first', self.start, self.start + 1200, Decimal('.8'), Decimal('.02'),
                                         instance_type='m7a.8xlarge', region='us-east-2', daily_limit=first)
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        return self.book.reserve_gate(self.settings, replace(booking, attempt='second', daily_limit=COUNTED_IN_DAILY_LIMIT))

    def test_daily_limit_counts_a_counted_run(self) -> None:
        self.assertEqual(self.daily_booking_after(COUNTED_IN_DAILY_LIMIT), ledger.GateCapReached('daily_limit'))

    def test_daily_limit_leaves_out_a_run_outside_it(self) -> None:
        self.assertIsInstance(self.daily_booking_after(OutsideDailyLimit('run the ten box trials')), ledger.GateReserved)

    def test_spend_day_shows_the_runs_outside_the_daily_limit_with_their_words(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '20', 'monthly_limit_usd': '400'})
        words = 'run the ten box trials'
        for attempt, scope in (('counted', COUNTED_IN_DAILY_LIMIT), ('outside', OutsideDailyLimit(words)),
                               ('outside-2', OutsideDailyLimit(words))):
            booking = ledger.GateReservation(attempt, self.start, self.start + 1200, Decimal('.8'), Decimal('.02'),
                                             instance_type='m7a.8xlarge', region='us-east-2', daily_limit=scope)
            self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
            self.book.resolve_gate(attempt, ledger.GateTerminated(self.start + 600, 'i-' + attempt))
        day = {row.day: row for row in self.book.spend_days(config.read_settings(self.settings), self.start + 900)}
        outside = day['2026-01-15'].outside_daily_limit
        self.assertEqual((day['2026-01-15'].runs, outside.runs, outside.words), (3, 2, (words,)))
        self.assertGreater(outside.usd, Decimal(0))
        self.assertLess(outside.usd, day['2026-01-15'].usd)

    def billed_day_with_outside_run(self, estimated_seconds: int, *, run_offset_seconds: int = 0) -> int:
        start = self.start
        end = start + 86400
        now = end + 10
        self.inventory(start)
        self.observe(start, 'terminated')
        self.text_setting('accounting_zone', 'Etc/GMT+6')
        self.costs({'cost_explorer_interval_seconds': '1', 'cost_explorer_read_usd': '0',
                    'monthly_limit_usd': '400'})
        run_start = start + run_offset_seconds
        outside = ledger.GateReservation(
            'outside', run_start, run_start + estimated_seconds, Decimal(2), Decimal(0),
            ledger.GateTerminated(run_start + estimated_seconds, 'i-outside'), 'm7a.8xlarge', region='us-east-2',
            daily_limit=OutsideDailyLimit('run a fixture comparison'), running_started_at=run_start,
            termination_observed_at=run_start + 3600)
        counted = replace(outside, attempt='counted', expires=run_start + 10800,
                          state=ledger.GateTerminated(run_start + 10800, 'i-counted'),
                          daily_limit=COUNTED_IN_DAILY_LIMIT, termination_observed_at=run_start + 10800)
        with self.book.transaction() as state:
            state.gate_reservations.extend((outside, counted))
        day = datetime.fromtimestamp(start, UTC).date().isoformat()
        reading = ledger.ChargeRead(day, now, start, end, Decimal(12), Decimal(0), Decimal(0), (
            ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal(8), Decimal(4), 'Hrs'),
            ledger.UsageTypeCost('USW2-SpotUsage:m7a.8xlarge', Decimal(4), Decimal(1), 'Hrs')), False)
        write_settled_bill(self.state, reading, self.settings)
        return now

    def test_billed_day_splits_counted_and_outside_spend(self) -> None:
        now = self.billed_day_with_outside_run(3600)
        settings = config.read_settings(self.settings)
        days = self.book.spend_days(settings, now)
        with mock.patch.object(ledger, '_gate_fits_settled_days', return_value=False):
            self.assertEqual(days, self.book.spend_days(settings, now))
        day = next(row for row in days if row.day == '2026-01-15')
        self.assertEqual(day.source, 'AWS bill')
        self.assertEqual(day.outside_daily_limit.usd, Decimal(2))
        self.assertEqual(day.usd - day.outside_daily_limit.usd, Decimal(10))

    def test_billed_day_caps_the_outside_estimate_to_its_billed_share(self) -> None:
        self.start = instant('2026-01-01T00:00:00+00:00')
        now = self.billed_day_with_outside_run(14400)
        settings = config.read_settings(self.settings)
        day = next(row for row in self.book.spend_days(settings, now) if row.day == '2026-01-01')
        self.assertEqual(day.outside_daily_limit.usd, Decimal(2))
        self.assertEqual(day.usd - day.outside_daily_limit.usd, Decimal(10))

        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        bill, = self.book.bill_paths()
        (staging / 'charges').mkdir()
        write_text_atomic(staging / 'charges' / bill.name, bill.read_text())
        compact = ledger.GateSpendingReader(staging)
        reader = ledger.GateSpendingReader(self.state)
        offered = ledger.GateReservation('next', now, now + 60, Decimal(0), Decimal(0), region='us-east-2')
        # The current accounting day includes 18 hours of the billed UTC day.
        for limit, reason in (('7', 'daily_limit'), ('8', '')):
            with self.subTest(limit=limit):
                self.replace('daily_limit_usd', limit)
                self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, offered), reason)
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), reason)
                self.assertEqual(compact.gate_booking_refusal(compact.read_snapshot(), self.settings, offered), reason)

    def test_incomplete_spot_hours_cover_counted_compute_before_outside_runs(self) -> None:
        now = self.billed_day_with_outside_run(3600)
        self.text_setting('instance_type', 'm7a.8xlarge')
        self.replace('daily_limit_usd', '8.5')
        settings = config.read_settings(self.settings)
        evidence = self.book.read_snapshot()
        readings = self.book.read_bills()
        offered = ledger.GateReservation('next', now, now + 60, Decimal(0), Decimal(0), region='us-east-2')
        start, end = self.start, self.start + 3600
        builder = [ledger.InstanceObservation(start, 'running', 'fixture'),
                   ledger.InstanceObservation(end, 'terminated', 'fixture')]
        request = ledger.ComputeRequest(start, 'fixture', 'us-east-2', Decimal(2),
                                        resolution=ledger.ComputeResourcesAbsent(end))
        hana = ledger.HanaComputeExposure(start, end, 1, Decimal(2), ledger.HanaExposureClosed(end),
                                         'm7a.8xlarge', region='us-east-2')
        for name, state in (('builder', replace(evidence, observations=builder)),
                            ('compute request', replace(evidence, compute_requests=[request])),
                            ('Hana compute', replace(evidence, hana_compute=[hana]))):
            with self.subTest(source=name):
                self.book.price_gates(state, readings, now)
                days = ledger.gate_spend_days(state, settings, readings, now)
                day = next(row for row in days if row.day == '2026-01-15')
                self.assertEqual(day.outside_daily_limit.runs, 1)
                self.assertEqual(day.outside_daily_limit.usd, Decimal(0))
                self.assertEqual(day.usd, Decimal(12))
                self.assertEqual(self.book.gate_booking_refusal(state, self.settings, offered), 'daily_limit')

    def test_guard_caps_the_outside_estimate_on_a_billed_part_of_its_day(self) -> None:
        now = self.billed_day_with_outside_run(14400, run_offset_seconds=21600)
        self.replace('daily_limit_usd', '8')
        decision = self.guard(now)
        self.assertIsInstance(decision, ledger.SpendingRefused)
        assert isinstance(decision, ledger.SpendingRefused)
        self.assertEqual(decision.reason, 'daily_limit')

    def test_reservation_rejects_closed_attempt_ids(self) -> None:
        request = self.allowance_gate()
        for outcome in (ledger.GateAbsent(request.expires), ledger.GateTerminated(request.expires, 'i-allowance')):
            with self.subTest(outcome=outcome):
                self.book.resolve_gate(request.attempt, outcome)
                before = self.book.path.read_bytes()
                self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateAttemptEnded)
                self.assertEqual(self.book.path.read_bytes(), before)

    def test_confirmed_termination_preserves_its_end_and_cost_for_every_later_outcome(self) -> None:
        request = self.allowance_gate()
        ended = ledger.GateTerminated(request.expires, 'i-allowance')
        self.book.resolve_gate(request.attempt, ended)
        before = self.book.path.read_bytes()
        cost = aws_trial.trial_cost(self.book, {request.attempt}, self.settings, request.expires + 120)
        self.assertGreater(cost[0], Decimal(0))
        for outcome in (ledger.GateRunning('i-other'), ledger.GateTerminated(request.expires + 60, 'i-other'),
                        ledger.GateTerminated(request.expires - 60, 'i-allowance'), ledger.GateAbsent(request.expires + 60)):
            with self.subTest(outcome=outcome):
                self.book.resolve_gate(request.attempt, outcome, instance_type='m7a.4xlarge')
                self.assertEqual(self.book.path.read_bytes(), before)
                self.assertEqual(aws_trial.trial_cost(self.book, {request.attempt}, self.settings, request.expires + 120), cost)

    def test_stale_absence_preserves_confirmed_termination_and_cost(self) -> None:
        request = self.allowance_gate()
        ended = ledger.GateTerminated(request.expires, 'i-allowance')
        self.book.resolve_gate(request.attempt, ended)
        before = self.book.read_snapshot().gate_reservations[0]
        cost = aws_trial.trial_cost(self.book, {request.attempt}, self.settings, request.expires + 60)
        self.assertGreater(cost[0], Decimal(0))
        self.book.resolve_gate(request.attempt, ledger.GateAbsent(request.expires + 60))
        after = self.book.read_snapshot().gate_reservations[0]
        self.assertEqual(after, before)
        self.assertEqual(after.state, ended)
        self.assertEqual(aws_trial.trial_cost(self.book, {request.attempt}, self.settings, request.expires + 60), cost)

    def test_gate_closure_saves_allowance_after_a_launch_appears_during_pricing(self) -> None:
        request = self.allowance_gate()
        path = self.book.launch_history_path
        end = self.start + 86400
        bill = ledger.ChargeRead('2026-01-15', end, self.start, end, Decimal(60), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost('Requests-Tier1', Decimal(60)),))
        _ = ledger.GateSpendingReader(self.state).read_launch_history()
        read_history = ledger.GateSpendingReader.read_launch_history

        def append_before_read(reader: ledger.GateSpendingReader) -> ledger.GateLaunchHistory:
            store.append_line(path, {'attempt': 'new-launch', 'time': request.at,
                'instance_type': request.instance_type, 'result': 'launched'})
            return read_history(reader)

        with (mock.patch.object(self.book, 'read_bills', return_value=(bill,)),
              mock.patch.object(ledger.GateSpendingReader, 'read_launch_history', autospec=True,
                                side_effect=append_before_read) as read):
            self.book.resolve_gate(request.attempt, ledger.GateTerminated(end, 'i-allowance'))
        read.assert_called_once()
        saved, = self.book.read_snapshot().gate_reservations
        self.assertEqual(saved.booked_allowance, ledger.GateAllowance(Decimal(12), 'AWS bill 2026-01-15'))

    def test_launch_index_is_read_only_and_preserves_the_next_allowance(self) -> None:
        request = self.allowance_gate()
        day = '2026-01-15'
        end = self.start + 86400
        self.book.resolve_gate(request.attempt, ledger.GateTerminated(request.expires, 'i-allowance'))
        with self.book.launch_history_path.open('a') as stream:
            _ = stream.write(json.dumps({'attempt': 'fifth', 'time': request.at,
                'instance_type': request.instance_type, 'result': 'launched'}) + '\n')
        bill = ledger.ChargeRead(day, end, self.start, end, Decimal(60), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost('Requests-Tier1', Decimal(60)),))
        self.write_complete_bill_fixture(bill)
        offered = replace(request, attempt='preview', at=end + 60, expires=end + 120)
        reader = ledger.GateSpendingReader(self.state)
        before = reader.read_snapshot()
        reason = reader.gate_booking_refusal(before, self.settings, offered)
        expected = ledger.GateAllowance(Decimal(12), 'AWS bill 2026-01-15')
        self.assertEqual(ledger.gate_allowance(before.evidence.gate_reservations[0]), expected)

        launches = before.launches
        assert isinstance(launches, ledger._SpendingFileRead)  # pyright: ignore[reportPrivateUsage]
        counts = cast(MutableMapping[str, int], launches.value.index.counts)
        with self.assertRaises(TypeError):
            counts[day] = 10
        rows = cast(MutableMapping[str, object], cast(object, launches.value.index.rows))
        with self.assertRaises(TypeError):
            del rows[request.attempt]

        after = reader.read_snapshot()
        self.assertIs(after.launches, launches)
        self.assertEqual(reader.gate_booking_refusal(after, self.settings, offered), reason)
        self.assertEqual(ledger.gate_allowance(after.evidence.gate_reservations[0]), expected)

    def test_bill_allowance_corrects_the_saved_estimate_once(self) -> None:
        request = self.allowance_gate()
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(json.dumps(
            {'attempt': request.attempt, 'time': request.at, 'instance_type': request.instance_type,
             'result': 'launched'}) + '\n')
        self.book.resolve_gate(request.attempt, ledger.GateTerminated(request.expires, 'i-allowance'))
        end = self.start + 86400
        now = end + 60
        self.observe(end, 'stopped')
        self.observe(now, 'stopped')
        self.book.reconcile(ledger.CostReconciliation(now, self.start, end, Decimal('.801'), 'Cost Explorer'))
        self.assertEqual(self.estimate(now).monthly.usd, Decimal('.82'))
        self.assertEqual(self.book.read_snapshot().reconciliations[0].established_days,
                         (ledger.EstablishedDayCost('2026-01-15', Decimal('.82')),))
        own = replace(self.rate_bill('2026-01-15', '.8'), actual_usd=Decimal('.801'),
            usage_types=(ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('.8'), Decimal(1), 'Hrs'),
                         ledger.UsageTypeCost('Requests-Tier1', Decimal('.001'), Decimal(1), 'Requests')))
        _ = (self.state / 'charges' / '2026-01-15.json').write_text(json.dumps(ledger.charge_record(own)))
        for repeat in range(2):
            with self.subTest(repeat=repeat):
                self.assertEqual(self.estimate(now).monthly.usd, Decimal('.801'))
                self.assertEqual(self.book.read_snapshot().reconciliations[0].established_days,
                                 (ledger.EstablishedDayCost('2026-01-15', Decimal('.801')),))
        _ = self.rate_bill('2026-01-16', '8')
        later = now + 86400
        self.observe(later, 'stopped')
        self.assertEqual(self.estimate(later).monthly.usd, Decimal('.801'))

    def test_completed_gate_books_its_own_bill_and_keeps_it_after_a_later_bill(self) -> None:
        request = self.allowance_gate()
        self.book.resolve_gate(request.attempt, ledger.GateTerminated(request.expires, 'i-allowance'))
        self.assertEqual(ledger.gate_allowance(self.book.read_snapshot().gate_reservations[0]),
                         ledger.GateAllowance(Decimal('.02'), 'attempt_allowance_usd'))
        own = self.allowance_bill('2026-01-15')
        now = own.period_end + 60
        self.observe(now, 'stopped')
        estimate = self.estimate(now)
        saved = self.book.read_snapshot().gate_reservations[0]
        self.assertEqual(saved.allowance_usd, Decimal('.02'))
        expected = ledger.GateAllowance(Decimal('.047'), 'AWS bill 2026-01-15')
        self.assertEqual(ledger.gate_allowance(saved), expected)
        self.assertEqual(sum((row.usd for row in estimate.intervals if row.source.startswith('gate storage and transfer:')),
                             Decimal(0)), expected.usd)
        cost, complete = aws_trial.trial_cost(self.book, {request.attempt}, self.settings, now)
        self.assertTrue(complete)
        self.assertEqual(cost, Decimal('.847'))
        later = self.allowance_bill('2026-01-16', multiplier=Decimal(10))
        self.assertEqual(ledger.gate_allowance(self.book.priced_snapshot(later.period_end).gate_reservations[0]), expected)

    def test_period_cost_counts_only_charges_inside_the_period(self) -> None:
        def charge(start: int, end: int) -> ledger.ChargedInterval:
            return ledger.ChargedInterval(start, end, Decimal(10), 'test', 'instance')

        inside = [charge(100, 100), charge(150, 250)]
        outside = [charge(200, 200), charge(99, 99), charge(0, 100), charge(200, 300)]
        self.assertEqual(ledger.period_cost([*outside, *inside], 100, 200), Decimal(15))
        self.assertEqual(ledger.period_cost(outside, 100, 200), Decimal(0))

    def test_gate_allowance_uses_the_day_rule_and_retains_the_open_reserve(self) -> None:
        request = self.allowance_gate()
        old = self.allowance_bill('2026-01-14')
        # The S3 share uses the bill day's launches.
        with (self.state / 'cloud-gate-launches.jsonl').open('a') as stream:
            for number in range(4):
                _ = stream.write(json.dumps({'attempt': 'old' + str(number), 'time': old.period_start + 3600,
                    'instance_type': request.instance_type, 'result': 'launched'}) + '\n')
        self.assertEqual(ledger.gate_allowance(self.book.priced_snapshot(self.start + 60).gate_reservations[0]).usd,
                         Decimal('.02'))
        self.book.resolve_gate(request.attempt, ledger.GateTerminated(request.expires, 'i-allowance'))
        # Base 740aae528 prices the closed gate from the previous bill.
        expected = ledger.GateAllowance(Decimal('.047'), 'AWS bill 2026-01-14')
        self.assertEqual(ledger.gate_allowance(self.book.read_snapshot().gate_reservations[0]), expected)
        before = replace(request, attempt='before', at=old.period_start - 3600, expires=old.period_start,
                         state=ledger.GateTerminated(old.period_start, 'i-before'))
        with mock.patch.object(self.book, 'read_snapshot', return_value=ledger.LedgerEvidence(gate_reservations=[before])):
            self.assertEqual(ledger.gate_allowance(self.book.priced_snapshot(old.period_end).gate_reservations[0]), expected)

    def test_gate_allowance_uses_west_region_rates_and_shared_s3_costs(self) -> None:
        request = self.allowance_gate(region='us-west-2')
        reading = self.allowance_bill('2026-01-15', 'USW2-')
        reading = replace(reading, usage_types=(*reading.usage_types,
            ledger.UsageTypeCost('USE2-PublicIPv4:InUseAddress', Decimal(1000), Decimal(1), 'Hrs'),
            ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal(1000), Decimal(1), 'GB-Month')))
        self.book.resolve_gate(request.attempt, ledger.GateTerminated(request.expires, 'i-west'))
        with mock.patch.object(self.book, 'read_bills', return_value=(reading,)):
            saved = self.book.priced_snapshot(reading.period_end).gate_reservations[0]
        self.assertEqual(ledger.gate_allowance(saved), ledger.GateAllowance(Decimal('.047'), 'AWS bill 2026-01-15'))

    def test_gate_allowance_missing_rows_cost_zero_or_use_the_configured_fallback(self) -> None:
        request = self.allowance_gate()
        self.book.resolve_gate(request.attempt, ledger.GateTerminated(request.expires, 'i-allowance'))
        reading = self.allowance_bill('2026-01-15')
        for rows, expected in (((), '.02'), ((ledger.UsageTypeCost('USE2-PublicIPv4:InUseAddress',
                Decimal('.006'), Decimal(1), 'Hrs'),), '.006'),
                ((ledger.UsageTypeCost('Requests-Tier1', Decimal(0), Decimal(1), 'Requests'),), '0')):
            with self.subTest(expected=expected), mock.patch.object(self.book, 'read_bills',
                    return_value=(replace(reading, usage_types=rows),)):
                saved = self.book.priced_snapshot(reading.period_end).gate_reservations[0]
                self.assertEqual(ledger.gate_allowance(saved).usd, Decimal(expected))

    def test_gate_allowance_splits_hours_at_midnight_and_uses_the_bill_month(self) -> None:
        request = self.allowance_gate()
        january = self.allowance_bill('2026-01-31')
        february = self.allowance_bill('2026-02-01')
        crossing = replace(request, attempt='crossing', at=january.period_end - 1800,
                           expires=january.period_end + 1800,
                           state=ledger.GateTerminated(january.period_end + 1800, 'i-crossing'))
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(
            {'attempt': str(number), 'time': crossing.at, 'instance_type': request.instance_type,
             'result': 'launched'}) + '\n' for number in range(4)))
        with mock.patch.object(self.book, 'read_snapshot', return_value=ledger.LedgerEvidence(gate_reservations=[crossing])):
            saved = self.book.priced_snapshot(february.period_end).gate_reservations[0]
        expected = Decimal('.006') + Decimal('.744') * Decimal(40) / Decimal(744) / 2
        expected += Decimal('.744') * Decimal(40) / Decimal(672) / 2 + Decimal('.001')
        allowance = ledger.gate_allowance(saved)
        self.assertEqual(allowance.usd, expected)
        self.assertEqual(allowance.source, 'AWS bill 2026-01-31, AWS bill 2026-02-01')

    def test_day_rate_keeps_its_bill_and_replaces_only_unbilled_estimates(self) -> None:
        older = self.rate_bill('2026-01-14', '.1')
        newer = self.rate_bill('2026-01-16', '.8')
        now = self.start + 3 * 86400
        def rate(readings: Sequence[ledger.ChargeRead], day: str) -> ledger.BoxRate:
            return ledger.box_rate(readings, 'm7a.8xlarge', Decimal('.9'), now, day, region='us-east-2')
        for day in ('2026-01-13', '2026-01-14', '2026-01-15'):
            with self.subTest(day=day):
                self.assertEqual(rate((older, newer), day), ledger.BoxRate(Decimal('.1'), 'AWS bill 2026-01-14'))
        own = self.rate_bill('2026-01-15', '.3')
        self.assertEqual(rate((older, own, newer), '2026-01-15'), ledger.BoxRate(Decimal('.3'), 'AWS bill 2026-01-15'))
        self.assertEqual(rate((older, own, newer), '2026-01-17'), ledger.BoxRate(Decimal('.8'), 'AWS bill 2026-01-16'))
        self.assertEqual(rate((), '2026-01-15'), ledger.BoxRate(Decimal('.9'), 'spot_max_usd_per_hour'))

    def test_saved_gate_day_keeps_its_rate_after_a_newer_bill(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        _ = self.rate_bill('2026-01-14', '.1')
        request = ledger.GateReservation('old', self.start, self.start + 3600, Decimal('.9'), Decimal(0),
                                         instance_type='m7a.8xlarge', region='us-east-2')
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        self.book.resolve_gate('old', ledger.GateTerminated(self.start + 3600, 'i-old'))
        for number, day, price in ((1, '2026-01-15', '.3'), (2, '2026-01-16', '.8')):
            with self.subTest(bill_day=day):
                reading = self.rate_bill(day, price)
                now = reading.period_end + 1
                refresh = ledger.GateReservation('refresh' + str(number), now, now + 60, Decimal('.9'), Decimal(0),
                                                 instance_type='m7a.8xlarge', region='us-east-2')
                self.assertIsInstance(self.book.reserve_gate(self.settings, refresh), ledger.GateReserved)
                saved = ledger.CostLedger(self.state).read_snapshot().gate_reservations[0]
                self.assertEqual(saved.rate, ledger.BoxRate(Decimal('.3'), 'AWS bill 2026-01-15'))
                self.assertEqual(dict(saved.day_rates)['2026-01-15'], saved.rate)
                days = {row.day: row for row in self.book.spend_days(config.read_settings(self.settings), now)}
                self.assertEqual(days['2026-01-15'].usd, Decimal('.3'))

    def test_future_gate_reserves_compute_before_its_start(self) -> None:
        settings = replace(config.read_settings(self.settings), accounting_zone=ZoneInfo('UTC'))
        expected = Decimal('.8') / Decimal(3)
        for delay in (60, 86400):
            with self.subTest(delay=delay):
                at = self.start + delay
                request = ledger.GateReservation('future', at, at + 1200, Decimal('.8'), Decimal(0))
                state = ledger.LedgerEvidence(gate_reservations=[request])
                intervals = ledger.gate_compute_intervals(state, self.start, 60, reserve=True)
                self.assertEqual([(row.start, row.end) for row in intervals], [(at, at + 1200)])
                self.assertEqual(sum((row.usd for row in intervals), Decimal(0)), expected)
                self.assertEqual(ledger.gate_compute_intervals(state, self.start, 60), ())
                self.assertEqual(ledger.gate_future_costs(state, settings, self.start),
                                 (expected if delay < 86400 else Decimal(0), expected))

    def test_midnight_uses_each_days_rate_and_one_lifetime_minimum(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        first = self.rate_bill('2026-01-15', '.6')
        second = self.rate_bill('2026-01-16', '1.2')
        midnight = self.start + 86400
        request = ledger.GateReservation('crossing', midnight - 5, midnight + 5, Decimal('.9'), Decimal(0),
                                         instance_type='m7a.8xlarge', region='us-east-2')
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        self.book.resolve_gate('crossing', ledger.GateTerminated(midnight + 5, 'i-crossing'))
        refresh = ledger.GateReservation('refresh', second.period_end, second.period_end + 60, Decimal('.9'), Decimal(0))
        self.assertIsInstance(self.book.reserve_gate(self.settings, refresh), ledger.GateReserved)
        saved = self.book.read_snapshot().gate_reservations[0]
        state = ledger.LedgerEvidence(gate_reservations=[saved])
        gate_intervals = ledger.gate_compute_intervals(state, second.period_end, 60)
        builder = ledger.older_compute_intervals((ledger.ChargedInterval(midnight - 5, midnight + 5,
            Decimal(0), 'fixture', 'instance'),), (first, second),
            replace(config.read_settings(self.settings), instance_type='m7a.8xlarge'), second.period_end)
        for name, intervals in (('gate', gate_intervals), ('builder', builder)):
            with self.subTest(kind=name):
                self.assertEqual(len(intervals), 2)
                self.assertEqual(ledger.period_cost(intervals, midnight - 86400, midnight), Decimal('.005'))
                self.assertEqual(ledger.period_cost(intervals, midnight, midnight + 86400), Decimal('.010'))
                self.assertEqual(sum((row.usd for row in intervals), Decimal(0)), Decimal('.015'))
        self.assertEqual([row.source for row in builder], ['AWS bill 2026-01-15', 'AWS bill 2026-01-16'])

    def test_pricing_reuses_bill_history_and_reads_new_bills_on_the_next_pass(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        _ = (self.root / 'cloud_gate.conf').write_text('regions=us-east-2 us-west-2\n')
        state = self.book.read_snapshot()
        for number in range(1000):
            state.gate_reservations.append(ledger.GateReservation(str(number), self.start, self.start + 1200,
                Decimal('.8') if number % 2 else Decimal('.9'), Decimal(0),
                instance_type='m7a.8xlarge' if number % 3 else 'm7a.4xlarge',
                region=('', 'us-east-2', 'us-west-2')[number % 3]))
        for price in ('.1', '.2'):
            with self.subTest(price=price):
                _ = self.rate_bill('2026-01-14', price)
                with mock.patch.object(self.book, '_read', return_value=state), mock.patch.object(
                        ledger, 'is_billed_day', wraps=ledger.is_billed_day) as bill_checks:
                    _ = self.book.spend_days(config.read_settings(self.settings), self.start + 60)
                self.assertLess(bill_checks.call_count, 20)
                for reservation in state.gate_reservations:
                    expected = Decimal(price) if reservation.region == 'us-east-2' else reservation.usd_per_hour
                    self.assertEqual(reservation.rate.usd_per_hour, expected)

    def test_gate_prices_use_the_saved_region_and_highest_unknown_region_rate(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        _ = (self.root / 'cloud_gate.conf').write_text('regions=us-east-2 us-west-2\n')
        reading = ledger.ChargeRead('2026-01-14', self.start, self.start - 86400, self.start,
            Decimal('.6'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('.1'), Decimal(1), 'Hrs'),
                ledger.UsageTypeCost('USW2-SpotUsage:m7a.8xlarge', Decimal('.5'), Decimal(1), 'Hrs')))
        directory = self.state / 'charges'
        directory.mkdir()
        _ = (directory / '2026-01-14.json').write_text(json.dumps(ledger.charge_record(reading)))
        for region, expected in (('us-east-2', '.1'), ('us-west-2', '.5'), ('', '.5')):
            with self.subTest(region=region):
                reply = self.book.reserve_gate(self.settings, ledger.GateReservation(
                    region or 'unknown', self.start, self.start + 3600, Decimal('.8'), Decimal(0),
                    instance_type='m7a.8xlarge', region=region))
                self.assertIsInstance(reply, ledger.GateReserved)
                saved = self.book.read_snapshot().gate_reservations[-1]
                self.assertEqual(saved.rate.usd_per_hour, Decimal(expected))
        # A region without a usable bill retains the configured ceiling.
        self.assertEqual(ledger.gate_rate((reading,), 'm7a.8xlarge', Decimal('.8'), self.start, '2026-01-15', 'eu-north-1'),
                         ledger.BoxRate(Decimal('.8'), 'spot_max_usd_per_hour'))

    def test_an_early_bill_read_shows_as_an_estimate_until_equal_reads_settle_it(self) -> None:
        self.costs({'cost_explorer_unchanged_reads': '2', 'cost_explorer_lookback_days': '7',
                    'cost_explorer_watch_days': '7', 'observation_max_age_seconds': '259200',
                    'cost_explorer_interval_seconds': '3600'})
        start = self.start
        end = start + 86400
        self.running(end - 4 * 3600)
        self.observe(end, 'stopped')
        bill = ledger.ChargeRead('2026-01-15', end, start, end, Decimal(2), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost('storage', Decimal(2)),))
        settings = config.read_settings(self.settings)
        # The first read comes early and is low; the next two equal reads settle the bill.
        for offset, amount, source in ((1, '1.23', 'estimated from configured prices'),
                                        (2, '3.56', 'estimated from configured prices'),
                                        (3, '3.56', 'AWS bill')):
            at = end + offset * 3600
            with self.subTest(at=at), mock.patch.object(ledger, 'send_settled_changes', return_value=True):
                _ = self.book.refresh_charges(self.settings, at, lambda _start, _end: (
                    replace(bill, at=at, actual_usd=Decimal(amount)),))
                day = next(row for row in self.book.spend_days(settings, at) if row.day == bill.day)
                self.assertEqual(day.source, source)
                if source == 'AWS bill':
                    self.assertEqual(day.usd, Decimal(amount))
                else:
                    self.assertNotEqual(day.usd, Decimal(amount))

    def closed_box_rate(self, prices: Sequence[ledger.RegionalSpotPrice]) -> tuple[ledger.BoxRate, ledger.BoxRate]:
        """Price one closed box and one open box of a type and region that no bill names."""
        now = self.start + 3600
        ledger.write_spot_prices(self.state, prices)
        document = ledger.mapping(cast(object, json.loads(self.book.path.read_text())))
        document['gate_reservations'] = [
            {'attempt': attempt, 'at': self.start, 'expires': now + 600, 'usd_per_hour': '.8', 'allowance_usd': '0',
             'instance_type': 'c7a.8xlarge', 'region': 'eu-south-2', 'state': state}
            for attempt, state in (('closed', {'kind': 'terminated', 'at': self.start + 600, 'instance_id': 'i-closed'}),
                                   ('open', {'kind': 'running', 'instance_id': 'i-open'}))]
        _ = self.book.path.write_text(json.dumps(document))
        closed, open_box = self.book.priced_snapshot(now).gate_reservations
        return closed.rate, open_box.rate

    def test_a_closed_box_with_no_bill_rate_costs_its_saved_spot_price(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        prices = tuple(ledger.RegionalSpotPrice(region, zone, kind, Decimal(usd), self.start)
                       for region, zone, kind, usd in (('eu-south-2', 'eu-south-2a', 'c7a.8xlarge', '.35'),
                                                       ('eu-south-2', 'eu-south-2b', 'c7a.8xlarge', '.33'),
                                                       ('eu-north-1', 'eu-north-1a', 'c7a.8xlarge', '.30')))
        closed, open_box = self.closed_box_rate(prices)
        # The lowest zone price of the box type and region, never the bid ceiling.
        self.assertEqual(closed, ledger.BoxRate(Decimal('.33'), ledger.SAVED_SPOT_PRICE))
        # An open box keeps the ceiling as its reserve.
        self.assertEqual(open_box, ledger.BoxRate(Decimal('.8'), 'spot_max_usd_per_hour'))

    def test_a_closed_box_with_no_saved_spot_price_keeps_the_bid_ceiling(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        other = ledger.RegionalSpotPrice('eu-north-1', 'eu-north-1a', 'c7a.8xlarge', Decimal('.30'), self.start)
        for prices in ((), (other,)):
            with self.subTest(prices=len(prices)):
                closed, open_box = self.closed_box_rate(prices)
                self.assertEqual(closed, ledger.BoxRate(Decimal('.8'), 'spot_max_usd_per_hour'))
                self.assertEqual(open_box, ledger.BoxRate(Decimal('.8'), 'spot_max_usd_per_hour'))

    def test_gate_cap_uses_bills_and_reprices_existing_boxes(self) -> None:
        # One read settles each fixture bill, so the spend days show it as the bill.
        self.replace('cost_explorer_unchanged_reads', '1')
        _ = (self.root / 'cloud_gate.conf').write_text('regions=us-east-2\n')
        now = self.start + 120
        self.inventory(self.start - 86400)
        self.observe(self.start - 86400, 'stopped')
        self.observe(self.start, 'stopped')
        bills = (
            ledger.ChargeRead('2026-01-13', now, self.start - 2 * 86400, self.start - 86400,
                Decimal('.5'), Decimal(0), Decimal(0), (
                    ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal('.3'), Decimal(1), 'Hrs'),
                    ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('.2')))),
            ledger.ChargeRead('2026-01-14', now, self.start - 86400, self.start,
                Decimal(1), Decimal(0), Decimal(0), (
                    ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('.6'), Decimal(1), 'Hrs'),
                    ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('.4')))),
        )
        directory = self.state / 'charges'
        directory.mkdir()
        for bill in bills:
            _ = (directory / f'{bill.day}.json').write_text(json.dumps(ledger.charge_record(bill)))
        # These records use the existing ledger format and have no saved instance type.
        document = ledger.mapping(cast(object, json.loads(self.book.path.read_text())))
        document['gate_reservations'] = [
            {'attempt': attempt, 'at': start, 'expires': now + 60, 'usd_per_hour': '.9', 'allowance_usd': '.02', 'state': state}
            for attempt, start, state in (
                ('billed', self.start - 86400, {'kind': 'terminated', 'at': self.start - 86400 + 7200, 'instance_id': 'i-billed'}),
                ('short', self.start, {'kind': 'terminated', 'at': self.start + 10, 'instance_id': 'i-short'}),
                ('running', self.start + 60, {'kind': 'running', 'instance_id': 'i-running'}),
                ('unknown', self.start, {'kind': 'terminated', 'at': self.start + 10, 'instance_id': 'i-unknown'}))]
        _ = self.book.path.write_text(json.dumps(document))
        launches = (('short', self.start, 'm7a.8xlarge'), ('running', self.start + 60, 'm7a.4xlarge'),
                    ('unknown', self.start, 'm7a.16xlarge'))
        journal = self.state / 'cloud-gate-launches.jsonl'
        recovered = (('billed', self.start - 86400, 'm7a.8xlarge'), ('billed', self.start, 'm7a.8xlarge'),
                     ('short', self.start + 1, 'm7a.8xlarge'))
        anonymous = (('', self.start, 'm7a.8xlarge'), ('', self.start + 1, 'm7a.8xlarge'))
        # Leave the original journal for the cap checks below.
        for label, extra, today_runs in (('anonymous', anonymous, 5), ('recovered', recovered, 3), ('original', (), 3)):
            with self.subTest(journal=label):
                _ = journal.write_text(''.join(json.dumps(
                    {'attempt': attempt, 'time': start, 'instance_type': size, 'result': 'launched'}) + '\n'
                    for attempt, start, size in (*launches, *extra)))
                days = {row.day: row for row in self.book.spend_days(config.read_settings(self.settings), now)}
                self.assertEqual((days['2026-01-14'].usd, days['2026-01-14'].source, days['2026-01-14'].runs),
                                 (Decimal(1), 'AWS bill', 1))
                self.assertEqual((days['2026-01-15'].usd, days['2026-01-15'].source, days['2026-01-15'].runs),
                                 (Decimal('.430'), 'estimated from the newest bill', today_runs))
        request = ledger.GateReservation('next', now, now + 60, Decimal('.9'), Decimal('.02'), instance_type='m7a.8xlarge')
        # The passing daily cap includes both open allowances.
        for daily, monthly, reason in (('.445', '400', 'daily_limit'), ('.50', '6.745', 'monthly_limit')):
            with self.subTest(reason=reason):
                self.costs({'daily_limit_usd': daily, 'monthly_limit_usd': monthly})
                self.assertEqual(self.book.reserve_gate(self.settings, request), ledger.GateCapReached(reason))
                saved = self.book.read_snapshot().gate_reservations
                self.assertEqual([row.rate for row in saved], [
                    ledger.BoxRate(Decimal('.9'), 'spot_max_usd_per_hour'),
                    ledger.BoxRate(Decimal('.6'), 'AWS bill 2026-01-14'),
                    ledger.BoxRate(Decimal('.3'), 'AWS bill 2026-01-13'),
                    ledger.BoxRate(Decimal('.9'), 'spot_max_usd_per_hour')])
        self.costs({'monthly_limit_usd': '400'})
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        for seconds, usd in ((0, '.01'), (10, '.01'), (59, '.01'), (60, '.01'), (120, '.02')):
            with self.subTest(seconds=seconds):
                self.assertEqual(ledger.box_cost(ledger.BoxRate(Decimal('.6'), 'fixture'), seconds, 60), Decimal(usd))
        zero = ledger.ChargeRead('2026-01-15', self.start + 86400, self.start, self.start + 86400,
            Decimal(0), Decimal(10), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal(6), Decimal(1), 'Hrs'),
                ledger.UsageTypeCost('Credit', Decimal(-6))))
        self.assertEqual(ledger.box_rate((zero, *bills), 'm7a.8xlarge', Decimal('.9'), self.start + 86400, '2026-01-16'),
                         ledger.BoxRate(Decimal('.6'), 'AWS bill 2026-01-14'))
        boundary = self.start + 86400
        crossing = ledger.LedgerEvidence(gate_reservations=[ledger.GateReservation(
            'crossing', boundary - 5, boundary + 5, Decimal('.9'), Decimal(0),
            ledger.GateTerminated(boundary + 5, 'i-crossing'), 'm7a.8xlarge', ledger.BoxRate(Decimal('.6'), 'fixture'))])
        intervals = ledger.gate_compute_intervals(crossing, boundary + 5, 60)
        self.assertEqual(ledger.period_cost(intervals, boundary - 86400, boundary), Decimal('.005'))
        self.assertEqual(ledger.period_cost(intervals, boundary, boundary + 86400), Decimal('.005'))
        for spot_usd in (Decimal(0), Decimal(-1)):
            with self.subTest(spot_usd=spot_usd):
                invalid_rate = replace(zero, actual_usd=Decimal(1), usage_types=(
                    ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', spot_usd, Decimal(1), 'Hrs'),
                    ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal(1) - spot_usd)))
                self.assertEqual(ledger.box_rate((invalid_rate, *bills), 'm7a.8xlarge', Decimal('.9'), boundary, '2026-01-16'),
                                 ledger.BoxRate(Decimal('.6'), 'AWS bill 2026-01-14'))
                self.assertEqual(ledger.box_rate((invalid_rate,), 'm7a.8xlarge', Decimal('.9'), boundary, '2026-01-16'),
                                 ledger.BoxRate(Decimal('.9'), 'spot_max_usd_per_hour'))
        older = ledger.LedgerEvidence(
            observations=[ledger.InstanceObservation(self.start, 'stopped', 'fixture'),
                          ledger.InstanceObservation(boundary - 5, 'running', 'fixture'),
                          ledger.InstanceObservation(boundary + 5, 'stopped', 'fixture')],
            inventories=[ledger.ResourceInventory(self.start, (ledger.PricedResource('storage', Decimal(0)),), 'fixture')])
        older_settings = replace(config.read_settings(self.settings), instance_type='m7a.8xlarge')
        older_days = ledger.gate_spend_days(older, older_settings, bills, boundary + 5)
        for day in ('2026-01-15', '2026-01-16'):
            with self.subTest(older_day=day):
                spend = next(row for row in older_days if row.day == day)
                self.assertEqual(next(row.usd for row in spend.groups if row.group == 'gate compute at 32 CPU'), Decimal('.005'))
        for amount in (Decimal('-0.0000036'), Decimal('0.0000036'), Decimal('.0049')):
            with self.subTest(amount=amount):
                dust = replace(zero, actual_usd=amount, usage_types=(ledger.UsageTypeCost('storage', amount),))
                dust_days = ledger.gate_spend_days(older, older_settings, (*bills, dust), boundary + 5)
                for day in ('2026-01-15', '2026-01-16'):
                    spend = next(row for row in dust_days if row.day == day)
                    self.assertEqual(spend.source, 'estimated from the newest bill')
                    self.assertEqual(next(row.usd for row in spend.groups if row.group == 'storage'), Decimal('.4'))
        self.text_setting('accounting_zone', 'America/New_York')
        for stamp, daily, monthly, reason in (
                ('2026-01-16T02:00:00+00:00', '20', '400', 'daily_limit'),
                ('2026-02-01T02:00:00+00:00', '400', '20', 'monthly_limit')):
            with self.subTest(local_cap=reason):
                local_now = instant(stamp)
                self.costs({'daily_limit_usd': daily, 'monthly_limit_usd': monthly})
                local_book = ledger.CostLedger(self.state / reason)
                local_book.record_inventory(ledger.ResourceInventory(local_now - 12 * 3600,
                    (ledger.PricedResource('storage', Decimal(0)),), 'fixture'))
                local_book.observe(ledger.InstanceObservation(local_now - 12 * 3600, 'stopped', 'fixture'))
                document = ledger.mapping(cast(object, json.loads(local_book.path.read_text())))
                document['gate_reservations'] = [
                    {'attempt': str(hours), 'at': local_now - hours * 3600,
                     'expires': local_now - (hours - 5) * 3600, 'usd_per_hour': '2.2', 'allowance_usd': '0',
                     'state': {'kind': 'terminated', 'at': local_now - (hours - 5) * 3600, 'instance_id': str(hours)}}
                    for hours in (12, 5)]
                _ = local_book.path.write_text(json.dumps(document))
                local_request = ledger.GateReservation('local-next', local_now, local_now + 60, Decimal('.1'), Decimal(0))
                self.assertEqual(local_book.reserve_gate(self.settings, local_request), ledger.GateCapReached(reason))

    def test_late_bill_refuses_an_open_booking_at_the_monthly_cap(self) -> None:
        midnight = self.start + 86400
        now = midnight + 120
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.costs({'daily_limit_usd': '30', 'monthly_limit_usd': '5'})
        self.text_setting('accounting_zone', 'UTC')
        booking = ledger.GateReservation('open', midnight - 60, now + 3600, Decimal('.25'), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        ended = replace(booking, attempt='ended', at=self.start, expires=midnight,
                        state=ledger.GateTerminated(midnight, 'i-fixture'), usd_per_hour=Decimal('.01'))
        pool = ledger.SpotQuotaPool(booking.region, ledger.SpotQuotaClass.STANDARD)
        quota = ledger.GateQuotaRefusal(pool, 16, now)
        with self.book.transaction() as state:
            state.gate_reservations.extend((booking, ended))
            state.gate_quota_refusals.append(quota)

        self.assertEqual(self.book.recheck_gate_booking(self.settings, booking.attempt, now), '')
        before = self.root / 'before'
        self.book.stage_gate_start(before, self.settings, now)
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', now, self.start, midnight,
            Decimal(10), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(10), Decimal(24)),)))

        self.assertEqual(self.book.recheck_gate_booking(self.settings, booking.attempt, now), 'monthly_limit')
        after = self.root / 'after'
        self.book.stage_gate_start(after, self.settings, now)
        (after / 'charges').mkdir()
        bill, = self.book.bill_paths()
        _ = (after / 'charges' / bill.name).write_bytes(bill.read_bytes())
        proposal = replace(booking, attempt='next', at=now, expires=now + 600)
        for folder, allows in ((before, True), (after, False)):
            with self.subTest(allows=allows):
                document = ledger.mapping(cast(object, json.loads((folder / self.book.path.name).read_text())))
                totals = ledger.mapping(document['spending_totals'])
                amount = ledger.mapping(ledger.mapping(totals['monthly'])['2026-01'])
                count = Decimal(ledger.text(amount, 'adjusted_usage_usd')) + Decimal(ledger.text(amount, 'reserve_usd'))
                self.assertEqual(count < 5, allows)
                row, = ledger.rows(document, 'gate_reservations')
                self.assertEqual(row['attempt'], booking.attempt)
                self.assertEqual(row['booking_number'], 1)
                with mock.patch.object(sqlite3, 'connect', side_effect=AssertionError('the open read used history')):
                    snapshot = ledger.CostLedger(folder).read_open_gate_evidence()
                self.assertEqual([saved.attempt for saved in snapshot.gate_reservations], [booking.attempt])
                self.assertEqual(snapshot.gate_quota_refusals, [quota])
                with closing(sqlite3.connect(folder / 'cost-ledger-history.sqlite')) as db, db:
                    with closing(db.execute('SELECT booking_id, attempt, usage_start, usage_end, seconds, outcome '
                                            + 'FROM bookings')) as result:
                        self.assertEqual(result.fetchall(), [(f"{document['epoch']}:2", ended.attempt,
                            self.start, midnight, 86400, 'terminated')])
                reader = ledger.GateSpendingReader(folder)
                expected = '' if allows else 'monthly_limit'
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, proposal), expected)
                ledger.CostLedger(folder).refresh_gate_start(self.settings, now)
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, proposal), expected)

    def test_gate_start_staging_refuses_a_changed_spending_revision(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        staging = self.root / 'staging'

        def change_bill_revision(directory: Path) -> None:
            sync_folder(directory)
            if directory == staging:
                self.costs({'monthly_limit_usd': '5'})

        previous = self.book.path.read_bytes()
        with mock.patch.object(ledger, 'sync_folder', side_effect=change_bill_revision):
            with self.assertRaises(ledger.SpendingInputsChanged):
                self.book.stage_gate_start(staging, self.settings, self.start + 1)
        self.assertFalse((staging / self.book.path.name).exists())
        self.assertEqual(self.book.path.read_bytes(), previous)

    def test_migration_copies_booking_facts_without_writing_the_source(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        now = self.start + 600
        pending = ledger.GateReservation('pending', now, now + 3600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        ended = replace(pending, attempt='ended', at=self.start, state=ledger.GateTerminated(now, 'i-ended'))
        with self.book.transaction() as state:
            state.gate_reservations.extend((ended, pending))
        previous = self.book.path.read_bytes()
        source_files = set(self.state.iterdir())
        output = self.root / 'output'

        ledger.CostLedger.migrate_gate_start_copy(self.state, output, self.settings, now)

        self.assertEqual(self.book.path.read_bytes(), previous)
        self.assertEqual(set(self.state.iterdir()), source_files)
        migrated = ledger.CostLedger(output)
        self.assertEqual(migrated.read_snapshot(), self.book.read_snapshot())
        self.assertEqual([row.attempt for row in migrated.read_open_gate_evidence().gate_reservations], ['pending'])
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'unsupported ledger version'):
            ledger.CostLedger.migrate_gate_start_copy(output, self.root / 'second', self.settings, now)

    def test_compact_account_writes_keep_builder_state_and_invalidate_totals(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        before = book.path.read_bytes()
        at = self.start + 60
        request = ledger.ComputeRequest(at, 'test-stack', 'us-east-2', Decimal('0.5'), 'request')
        book.record_compute_request(request)
        self.assertEqual(book.pending_compute_requests(), (request,))
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'outstanding compute request'):
            book.record_compute_request(request)
        book.resolve_compute_request(request, ledger.ComputeInstanceConfirmed(at, 'i-test'))
        book.observe(ledger.InstanceObservation(at, 'running', 'fixture'))
        book.record_price(ledger.PriceSample(at, Decimal('0.1'), 'fixture'))
        book.record_inventory(ledger.ResourceInventory(at, (ledger.PricedResource('disk', Decimal(1)),), 'fixture'))
        saved = book.read_snapshot()
        self.assertEqual(saved.observations[-1].state, 'running')
        self.assertEqual(saved.prices[-1].usd_per_hour, Decimal('0.1'))
        self.assertEqual(saved.inventories[-1].resources[0].name, 'disk')
        self.assertEqual(book.pending_compute_requests(), ())
        record = book.read_open_gate_evidence().gate_start_record
        assert record is not None
        self.assertTrue(record.account_revision)
        self.assertEqual(record.spending_inputs, 'stale')
        self.assertIsNone(record.shared)
        self.assertNotEqual(book.path.read_bytes(), before)

    def test_compact_account_input_conflict_leaves_the_previous_revision_visible(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        original = book.read_snapshot()
        before = book.path.read_bytes()
        save = ledger._GateBookingHistory.write_account  # pyright: ignore[reportPrivateUsage]

        def change_prices(history: ledger._GateBookingHistory, epoch: str,  # pyright: ignore[reportPrivateUsage]
                          document: dict[str, object]) -> str:
            revision = save(history, epoch, document)
            write_text_atomic(folder / 'spot-prices.json', '{}')
            return revision

        with mock.patch('scripts.aws_target.ledger._GateBookingHistory.write_account', change_prices):
            with self.assertRaises(ledger.SpendingInputsChanged):
                book.record_price(ledger.PriceSample(self.start, Decimal('0.1'), 'fixture'))
        self.assertEqual(book.path.read_bytes(), before)
        self.assertEqual(book.read_snapshot(), original)
        book.record_price(ledger.PriceSample(self.start, Decimal('0.2'), 'fixture'))
        self.assertEqual(book.read_snapshot().prices[-1].usd_per_hour, Decimal('0.2'))

    def test_compact_account_keeps_hana_evidence_and_ends_archive_allowance_by_booking(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        at = self.start + 60
        ended = ledger.GateTerminated(at, 'i-hana')
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation('archive', self.start, at + 3600,
                Decimal(1), Decimal('0.03'), root_gib=20, region='us-east-2', state=ended))
        folder = self.root / 'compact'
        ledger.CostLedger.migrate_gate_start_copy(self.state, folder, self.settings, at)
        book = ledger.CostLedger(folder)
        before = book.read_open_gate_evidence().gate_start_record
        assert before is not None
        compute = ledger.HanaComputeExposure(at, at + 3600, 2, Decimal('0.5'), region='us-east-2')
        storage = ledger.HanaStorageExposure(at, Decimal(1))
        fence = ledger.HanaLifecycleFence(at, 2)
        key = ledger.HanaAttemptKey('episode', 'attempt', 'claim', ledger.HanaHostGeneration('deploy', 'start', 'boot'))
        attempt = ledger.HanaAttemptCharge(key, ledger.LogicalStepLink('call', 'episode'), 1, 2, 3, at, at + 1, ())
        with book.transaction() as state:
            state.hana_compute.append(compute)
            state.hana_storage.append(storage)
            state.hana_lifecycle_fence = fence
            state.hana_attempts.append(attempt)
        with self.assertRaisesRegex(ValueError, 'exceeds the booked root volume'):
            book.settle_archive_allowance('archive', 21 * 1024**3, Decimal('0.01'))
        book.settle_archive_allowance('archive', 1024, Decimal('0.01'))
        state = book.read_snapshot()
        self.assertEqual((state.hana_compute, state.hana_storage, state.hana_attempts), ([compute], [storage], [attempt]))
        self.assertEqual(state.hana_lifecycle_fence, fence)
        booking = book.read_gate_booking('archive')
        assert booking is not None
        self.assertEqual(booking.state, ended)
        self.assertEqual(booking.booked_allowance, ledger.GateAllowance(Decimal('0.01'), 'Hana archive measured size'))
        self.assertEqual(book.gate_claim_reservations('archive'), (booking,))
        previous = ledger._GateBookingHistory(folder).ended_attempt(before, 'archive')  # pyright: ignore[reportPrivateUsage]
        assert previous is not None
        self.assertEqual(previous.allowance_usd, Decimal('0.03'))

    def test_compact_gpu_copy_progress_and_abandoned_part_settlement(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        request = ledger.GpuClosureCopy('copy', ledger.GateTrialBudget('trial', Decimal(2)), 'bucket', 'key',
            ledger.GpuBundleTransfer(100, Decimal('0.10')), self.start, COUNTED_IN_DAILY_LIMIT,
            route=ledger.GpuClosureCopyRoute('us-west-2', 'us-east-2'))
        with book.gpu_input_uploads('us-east-2', 'key', trial='trial', action='copy', clock=lambda: self.start):
            saved = book.reserve_gpu_closure_copy(self.settings, request)
            self.assertIsInstance(saved, ledger.GpuClosureCopy)
            book.start_gpu_closure_copy_part(request.identity, 60, self.start + 1)
            book.finish_gpu_closure_copy_part(request.identity, 60, self.start + 2)
        with book.gpu_input_uploads('us-east-2', 'key', trial='trial', action='copy', clock=lambda: self.start + 3):
            settled, = book.read_snapshot().gpu_closure_copies
        self.assertEqual(settled.state, ledger.GpuClosureCopyCompleted(self.start + 3))
        self.assertEqual(settled.transfer, ledger.GpuBundleTransfer(60, Decimal('0.06')))
        self.assertEqual(settled.part_transfers, (ledger.GpuClosureCopyPartTransfer(self.start + 2, 60),))

    def test_compact_bill_retries_local_reconciliation_and_preserves_read_limit(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'paid_calls.cost_explorer.daily_limit': '1', 'cost_explorer_lookback_days': '1'})
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        now = self.start + 86401
        bill = ledger.ChargeRead('2026-01-15', now, self.start, self.start + 86400, Decimal(2), Decimal(0), Decimal('0.01'))
        save = ledger._GateBookingHistory.write_account  # pyright: ignore[reportPrivateUsage]
        changed = False

        def change_once(history: ledger._GateBookingHistory, epoch: str,  # pyright: ignore[reportPrivateUsage]
                        document: dict[str, object]) -> str:
            nonlocal changed
            revision = save(history, epoch, document)
            if book.bill_paths() and not changed:
                changed = True
                write_text_atomic(folder / 'spot-prices.json', '{}')
            return revision

        def fetch(_start: int, _end: int) -> tuple[ledger.ChargeRead, ...]:
            self.assertEqual(book.read_snapshot().cost_explorer_reads, [now])
            return (bill,)

        read = mock.Mock(wraps=fetch)
        with (mock.patch('scripts.aws_target.ledger._GateBookingHistory.write_account', change_once),
              mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as notice):
            _ = measurement.read_charges(self.settings, folder, now, read)
            _ = measurement.read_charges(self.settings, folder, now + 1, read)
            read.assert_called_once()
            notice.assert_called_once()
        self.assertTrue(changed)
        state = book.read_snapshot()
        self.assertEqual(state.cost_explorer_reads, [now])
        reconciliation, = state.reconciliations
        self.assertEqual((reconciliation.usd, reconciliation.query_usd), (Decimal(2), Decimal('0.01')))

    def test_compact_guard_and_booking_refusal_persist_their_decision_and_notice(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '1'})
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        decision = book.guard(self.settings, 'deployment', self.start)
        self.assertIsInstance(decision, ledger.SpendingAllowed)
        self.assertTrue(book.decision_is_current(decision))
        for attempt in ('first', 'second'):
            request = ledger.GateReservation(attempt, self.start, self.start + 3600, Decimal(2), Decimal(0),
                                             region='us-east-2')
            self.assertEqual(book.reserve_gate(self.settings, request), ledger.GateCapReached('daily_limit'))
        with book.locked_snapshot() as snapshot:
            self.assertEqual(snapshot.decision, ledger.decision_record(decision))
            event, = snapshot.events
        self.assertEqual(event.delivery, ledger.DeliveryState.DELIVERED)
        self.assertEqual([notice.event_id for notice in self.limit_notices], ['daily:2026-01-15'])

    def test_compact_recheck_saves_a_notice_for_the_open_booking(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.costs({'daily_limit_usd': '1.5', 'monthly_limit_usd': '100'})
        closed = ledger.GateReservation('closed', self.start, self.start + 600, Decimal(1), Decimal(0),
                                        ledger.GateTerminated(self.start + 600, 'i-closed'),
                                        region='us-east-2', instance_type='m7a.4xlarge')
        request = replace(closed, attempt='pending', at=self.start + 600, expires=self.start + 4200,
                          usd_per_hour=Decimal(2), state=ledger.GateLaunchPending())
        with self.book.transaction() as state:
            state.gate_reservations.extend((closed, request))
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, request.at)
        book = ledger.CostLedger(folder)

        opened = book.read_open_gate_evidence().gate_reservations
        self.assertEqual([row.attempt for row in opened], [request.attempt])
        ended = book.read_gate_booking(closed.attempt)
        assert ended is not None
        deliver = book.start_limit_notice_delivery

        def dispatch_notice(settings: Path, now: float, *, daemon: bool) -> None:
            for name in ('cost-ledger.lock', ledger.LAUNCH_JOURNAL_LOCK):
                with (folder / name).open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            event, = book.read_snapshot().events
            self.assertEqual(event.event_id, 'daily:2026-01-15')
            self.assertIs(event.delivery, ledger.DeliveryState.PENDING)
            deliver(settings, now, daemon=daemon)

        with (book.gate_launch_transaction(request.attempt, request.region, self.settings) as launch,
              mock.patch.object(book, 'start_limit_notice_delivery', side_effect=dispatch_notice) as dispatch):
            self.assertEqual(launch.check_launch_booking(self.settings, request.attempt, request.at,
                                                        close_before=lambda: False), 'daily_limit')
        dispatch.assert_called_once()
        self.assertEqual(book.read_open_gate_evidence().gate_reservations, opened)
        self.assertEqual(book.read_gate_booking(closed.attempt), ended)
        event, = book.read_snapshot().events
        self.assertEqual(event.event_id, 'daily:2026-01-15')
        self.assertIs(event.delivery, ledger.DeliveryState.DELIVERED)

    def test_shared_resource_writer_preserves_inventory_in_the_compact_account(self) -> None:
        self.inventory(self.start, '2')
        self.observe(self.start, 'stopped')
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, self.start)
        teardown.record_gate_shared_cost(folder, lambda: self.start + 1, Decimal(3), pause=lambda _seconds: None)
        previous, current = ledger.CostLedger(folder).read_snapshot().inventories
        self.assertEqual(previous.resources, (ledger.PricedResource('retained-storage', Decimal(2)),))
        self.assertEqual(current.resources, (*previous.resources, ledger.PricedResource('gate-shared', Decimal(3))))

    def test_spot_interruption_survives_the_start_record_and_booking_history(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        interrupted_at = self.start + 600
        instance = 'i-spot'
        running = ledger.GateReservation('spot', self.start, self.start + 3600, Decimal(1), Decimal(0),
            ledger.GateRunning(instance), instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, interrupted_at)
        book = ledger.CostLedger(staging)

        observation = ledger.GateRuntimeObservation(interrupted_at, 'shutting-down', 'Server.SpotInstanceTermination')
        book.record_gate_runtime(running.attempt, instance, observation)
        [saved] = book.read_open_gate_evidence().gate_reservations
        self.assertEqual(saved.spot_interruption_observed_at, interrupted_at)

        outcome = ledger.GateTerminated(interrupted_at + 60, instance)
        book.resolve_gate(running.attempt, outcome, settings_path=self.settings)
        self.assertEqual(book.read_open_gate_evidence().gate_reservations, [])
        ended = book.read_gate_booking(running.attempt)
        assert ended is not None
        self.assertEqual(ended.state, replace(outcome, at=interrupted_at))
        self.assertEqual(ended.termination_observed_at, outcome.at)
        self.assertEqual(ended.spot_interruption_observed_at, interrupted_at)

    def test_migration_refuses_source_live_and_existing_targets(self) -> None:
        live = self.root / 'targets' / 'aws'
        existing = self.root / 'existing'
        existing.mkdir()
        with mock.patch.dict(os.environ, {'BUILD_TARGETS_STATE_DIR': str(live.parent)}):
            for target in (self.state, self.state / 'nested', live, live / 'nested', existing):
                with self.subTest(target=target), self.assertRaises(ledger.LedgerUnavailable):
                    ledger.CostLedger.migrate_gate_start_copy(self.state, target, self.settings, self.start)
        self.assertFalse(live.exists())
        self.assertEqual(list(existing.iterdir()), [])

    def test_migration_preserves_pending_copy_records(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        transfer = ledger.GpuClosureCopy('copy', ledger.GateTrialBudget('trial', Decimal(5)),
            'bucket', 'key', ledger.GpuBundleTransfer(100, Decimal('0.1')), self.start,
            COUNTED_IN_DAILY_LIMIT)
        with self.book.transaction() as state:
            state.gpu_closure_copies.append(transfer)
        staging = self.root / 'migrated'
        ledger.CostLedger.migrate_gate_start_copy(self.state, staging, self.settings, self.start)
        self.assertEqual(ledger.CostLedger(staging).read_snapshot().gpu_closure_copies, [transfer])

    def test_migration_keeps_the_legacy_monthly_rounding_order(self) -> None:
        midnight = self.start + 86400
        now = midnight + 600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.costs({'daily_limit_usd': '200', 'monthly_limit_usd': '1000'})
        usage = (ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal(100), Decimal(1)),)
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', now, self.start, midnight,
                                                           Decimal(100), Decimal(0), Decimal(0), usage))
        request = ledger.GateReservation('request', now, now + 60, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.extend(replace(request, attempt=f'ended-{index}', at=midnight,
                state=ledger.GateTerminated(midnight + 60, f'i-{index}')) for index in range(2))
        migrated, grouped, legacy = (self.root / name for name in ('migrated', 'grouped', 'legacy-totals'))
        ledger.CostLedger.migrate_gate_start_copy(self.state, migrated, self.settings, now)
        self.book.stage_gate_start(grouped, self.settings, now)
        for folder in (migrated, grouped):
            (folder / 'charges').symlink_to(self.state / 'charges')
            self.assertIsInstance(ledger.CostLedger(folder).reserve_gate(self.settings, request), ledger.GateReserved)
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        self.book.stage_gate_start(legacy, self.settings, now)

        def monthly(folder: Path) -> object:
            document = ledger.mapping(cast(object, json.loads((folder / self.book.path.name).read_text())))
            return ledger.mapping(document['spending_totals'])['monthly']

        self.assertEqual(monthly(migrated), monthly(legacy))
        self.assertEqual(monthly(grouped), monthly(legacy))

    def test_migrated_admission_does_not_read_past_bookings(self) -> None:
        now = self.start + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        request = ledger.GateReservation('request', now, now + 60, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        recent = replace(request, attempt='recent', at=now - 60, state=ledger.GateTerminated(now, 'i-recent'))
        old = replace(recent, attempt='old', at=instant('2025-12-31T10:00:00+00:00'),
                      state=ledger.GateTerminated(instant('2025-12-31T11:00:00+00:00'), 'i-old'))
        with self.book.transaction() as state:
            state.gate_reservations.extend((old, recent))
        migrated = self.root / 'migrated'
        ledger.CostLedger.migrate_gate_start_copy(self.state, migrated, self.settings, now)
        book = ledger.CostLedger(migrated)
        reader = ledger.GateSpendingReader(migrated)
        with mock.patch('scripts.aws_target.ledger._GateBookingHistory.read',
                        side_effect=AssertionError('Admission read the ended history')):
            self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, request), '')
            self.costs({'daily_limit_usd': '200'})
            book.refresh_gate_start(self.settings, now)
            self.assertIsInstance(book.reserve_gate(self.settings, request), ledger.GateReserved)
            self.assertEqual(book.recheck_gate_booking(self.settings, request.attempt, now), '')

    def test_start_record_size_and_owner_lock_stay_bounded_with_ended_bookings(self) -> None:
        now = self.start + 7200
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        active = ledger.GateReservation('active', now, now + 3600, Decimal(1), Decimal(0),
            region='us-east-2', instance_type='m7a.4xlarge', mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('trial', Decimal(1000)))
        sizes: list[int] = []
        locks: list[ledger.GateCostLedgerLock] = []
        for count in (1, 4000):
            with self.book.transaction() as state:
                state.gate_reservations = [active, *(replace(active, attempt=f'ended-{number}',
                    at=self.start + number, expires=self.start + number + 60,
                    state=ledger.GateTerminated(self.start + number + 60, f'i-{number}'),
                    usd_per_hour=Decimal(number + 1) / Decimal(4000)) for number in range(count))]
            folder = self.root / f'compact-{count}'
            self.book.stage_gate_start(folder, self.settings, now)
            book = ledger.CostLedger(folder)
            owner = ledger.GateWorkerOwner(1, 'fixture', str(folder))
            with (mock.patch.object(sqlite3, 'connect', side_effect=AssertionError('The owner update read history')),
                  book.measure_gate_locks('owner', locks)):
                book.gate_owner(active.attempt, owner, now=now)
            sizes.append(book.path.stat().st_size)
        self.assertLessEqual(sizes[1], 32 * 1024)
        self.assertLessEqual(sizes[1], sizes[0] + 128)
        self.assertEqual(len(locks), 2)
        self.assertLess(locks[1].hold_s, locks[0].hold_s + 0.25)

    def test_migrated_trial_prices_existing_allowances_before_the_midnight_reserve(self) -> None:
        midnight = self.start + 86400
        now = midnight + 120
        self.inventory(self.start, '744')
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '24.5', 'monthly_limit_usd': '1000'})
        old = ledger.GateReservation('old', midnight - 60, now + 60, Decimal(0), Decimal('.50'),
                                     region='us-east-2', instance_type='m7a.4xlarge')
        request = replace(old, attempt='trial', at=now, allowance_usd=Decimal('.25'),
                          mode='gpu-size-trial', trial=ledger.GateTrialBudget('trial', Decimal(10)))
        with self.book.transaction() as state:
            state.gate_reservations.append(old)
        launch = {'time': midnight + 60, 'attempt': old.attempt, 'instance_type': old.instance_type, 'result': 'launched'}
        write_text_atomic(self.book.launch_history_path, json.dumps(launch) + '\n')
        migrated = self.root / 'migrated'
        ledger.CostLedger.migrate_gate_start_copy(self.state, migrated, self.settings, now)
        book = ledger.CostLedger(migrated)
        write_text_atomic(book.launch_history_path, json.dumps(launch) + '\n')
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        self.assertIsInstance(book.reserve_gate(self.settings, request), ledger.GateReserved)

    def test_refresh_refuses_history_from_before_a_confirmed_close(self) -> None:
        now = self.start + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        active = ledger.GateReservation('active', now, now + 3600, Decimal(1), Decimal(0),
            ledger.GateRunning('i-active'), region='us-east-2', instance_type='m7a.4xlarge')
        with self.book.transaction() as state:
            state.gate_reservations.append(active)
        folder = self.root / 'staging'
        self.book.stage_gate_start(folder, self.settings, now)
        book = ledger.CostLedger(folder)
        history = folder / ledger.GATE_BOOKING_HISTORY_NAME
        older = history.read_bytes()
        book.resolve_gate(active.attempt, ledger.GateTerminated(now + 60, 'i-active'), settings_path=self.settings)
        saved = book.path.read_bytes()
        _ = history.write_bytes(older)
        self.costs({'daily_limit_usd': '200'})
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'missing ended bookings'):
            book.refresh_gate_start(self.settings, now + 60)
        self.assertEqual(book.path.read_bytes(), saved)

    def test_spending_steps_hold_the_journal_lock_while_they_price(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '200', 'monthly_limit_usd': '1000'})
        now = self.start + 120
        pending = ledger.GateReservation('pending', self.start, now + 3600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(pending)
        steps = ('stage', 'migration', 'refresh', 'live close', 'staged close', 'first recheck', 'estimate')
        for step in steps:
            with self.subTest(step=step):
                folder = self.root / step
                book = ledger.CostLedger(folder)
                if step not in ('stage', 'migration'):
                    self.book.stage_gate_start(folder, self.settings, self.start)
                source = self.book if step in ('stage', 'migration', 'staged close') else book
                ledger.publish_spot_snapshot(source.directory, '{}')
                writer_ready = Event()
                pricing = Event()

                def write_peer() -> LockAvailability:
                    self.assertTrue(pricing.wait(TEST_HANG_GUARD_SECS))
                    access = probe_existing_exclusive(source.directory / ledger.LAUNCH_JOURNAL_LOCK)
                    if access is LockAvailability.HELD:
                        writer_ready.set()
                    ledger.publish_spot_snapshot(source.directory, '{}\n')
                    writer_ready.set()
                    return access

                price = ledger.CostLedger.price_gates

                def price_with_peer(target: ledger.CostLedger, *args: object, **kwargs: object) -> None:
                    price(target, *args, **kwargs)  # pyright: ignore[reportArgumentType]
                    if target.directory == source.directory:
                        self.assertIs(probe_existing_exclusive(source.directory / 'cost-ledger.lock'),
                                      LockAvailability.HELD)
                        if step in ('stage', 'staged close'):
                            for name in ('cost-ledger.lock', ledger.LAUNCH_JOURNAL_LOCK):
                                self.assertIs(probe_existing_exclusive(folder / name), LockAvailability.HELD)
                        pricing.set()
                        self.assertTrue(writer_ready.wait(TEST_HANG_GUARD_SECS))

                close = ledger.GateTerminated(now, 'i-fixture')
                operation: Callable[[], object]
                if step == 'stage':
                    operation = partial(self.book.stage_gate_start, folder, self.settings, now)
                elif step == 'migration':
                    operation = partial(ledger.CostLedger.migrate_gate_start_copy, self.state, folder, self.settings, now)
                elif step == 'refresh':
                    operation = partial(book.refresh_gate_start, self.settings, now)
                elif step == 'live close':
                    operation = partial(book.resolve_gate, pending.attempt, close, settings_path=self.settings)
                elif step == 'staged close':
                    operation = partial(self.book.close_staged_gate, folder, self.settings, pending.attempt, close, now)
                elif step == 'first recheck':
                    operation = partial(book.recheck_gate_booking, self.settings, pending.attempt, now)
                else:
                    operation = partial(book.estimate, config.read_settings(self.settings), now)

                with ThreadPoolExecutor(max_workers=1) as executor:
                    write = executor.submit(write_peer)
                    with mock.patch.object(ledger.CostLedger, 'price_gates', price_with_peer):
                        _ = operation()
                    self.assertIs(write.result(timeout=TEST_HANG_GUARD_SECS), LockAvailability.HELD)

    def test_account_update_holds_the_journal_lock_through_publication(self) -> None:
        self.inventory(self.start)
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        ledger.publish_spot_snapshot(folder, '{}')
        read = book.gate_start_inputs
        reading = Event()
        writer_ready = Event()

        def write_peer() -> LockAvailability:
            self.assertTrue(reading.wait(TEST_HANG_GUARD_SECS))
            access = probe_existing_exclusive(folder / ledger.LAUNCH_JOURNAL_LOCK)
            if access is LockAvailability.HELD:
                writer_ready.set()
            ledger.publish_spot_snapshot(folder, '{}\n')
            writer_ready.set()
            return access

        def read_with_peer(path: Path) -> object:
            inputs = read(path)
            reading.set()
            self.assertTrue(writer_ready.wait(TEST_HANG_GUARD_SECS))
            return inputs

        with ThreadPoolExecutor(max_workers=1) as executor:
            write = executor.submit(write_peer)
            with mock.patch.object(book, 'gate_start_inputs', side_effect=read_with_peer):
                book.record_price(ledger.PriceSample(self.start, Decimal('.1'), 'fixture'))
            self.assertIs(write.result(timeout=TEST_HANG_GUARD_SECS), LockAvailability.HELD)
        self.assertEqual(book.read_snapshot().prices[-1].usd_per_hour, Decimal('.1'))

    def test_compact_reserve_serializes_peer_ledger_and_spot_writes(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '200', 'monthly_limit_usd': '1000'})
        peer = ledger.GateReservation('peer', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                      instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(peer)
        pending = replace(peer, attempt='pending')

        for lock_name in ('cost-ledger.lock', ledger.LAUNCH_JOURNAL_LOCK):
            with self.subTest(lock=lock_name):
                folder = self.root / lock_name
                self.book.stage_gate_start(folder, self.settings, self.start)
                book = ledger.CostLedger(folder)
                other = ledger.CostLedger(folder)
                price_started = Event()
                writer_ready = Event()

                def write_peer() -> LockAvailability:
                    self.assertTrue(price_started.wait(TEST_HANG_GUARD_SECS))
                    access = probe_existing_exclusive(folder / lock_name)
                    if access is LockAvailability.HELD:
                        writer_ready.set()
                    if lock_name == 'cost-ledger.lock':
                        other.gate_region(peer.attempt, 'eu-north-1')
                    else:
                        ledger.publish_spot_snapshot(folder, '{}\n')
                    writer_ready.set()
                    return access

                price = ledger.CostLedger.priced_reservation_breach
                with ThreadPoolExecutor(max_workers=1) as executor:
                    write = executor.submit(write_peer)

                    def during_price(*_args: object, **_kwargs: object) -> object:
                        price_started.set()
                        self.assertTrue(writer_ready.wait(TEST_HANG_GUARD_SECS))
                        return cast(object, mock.DEFAULT)

                    with mock.patch.object(ledger.CostLedger, 'priced_reservation_breach',
                                           wraps=price, side_effect=during_price):
                        self.assertIsInstance(book.reserve_gate(self.settings, pending), ledger.GateReserved)
                    self.assertIs(write.result(timeout=TEST_HANG_GUARD_SECS), LockAvailability.HELD)
                self.assertIsNotNone(book.read_gate_booking(pending.attempt))
                if lock_name == 'cost-ledger.lock':
                    updated = book.read_gate_booking(peer.attempt)
                    assert updated is not None
                    self.assertEqual(updated.region, 'eu-north-1')
                else:
                    self.assertTrue((folder / 'spot-prices.json').is_file())

    def test_gate_worker_repeats_spending_checks_after_a_peer_launch(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        peer = ledger.GateReservation('peer', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                       instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(peer)
        pending = replace(peer, attempt='pending')
        price = ledger.CostLedger.priced_reservation_breach

        for step in ('reserve', 'recheck'):
            with self.subTest(step=step):
                folder = self.root / step
                self.book.stage_gate_start(folder, self.settings, self.start)
                book = ledger.CostLedger(folder)
                if step == 'recheck':
                    self.assertIsInstance(book.reserve_gate(self.settings, pending), ledger.GateReserved)

                def append_launch(*_args: object, **_kwargs: object) -> object:
                    if not book.launch_history_path.exists():
                        store.append_line(book.launch_history_path, {'result': 'launched', 'time': self.start + 1,
                            'attempt': peer.attempt, 'instance_type': 'c7a.8xlarge'})
                    return cast(object, mock.DEFAULT)

                with (book.gate_booking_transaction(self.settings) as transaction,
                      mock.patch.object(ledger.CostLedger, 'priced_reservation_breach', wraps=price,
                                        side_effect=append_launch) as check):
                    if step == 'reserve':
                        self.assertIsInstance(transaction.reserve_gate(self.settings, pending), ledger.GateReserved)
                    else:
                        self.assertEqual(transaction.check_launch_booking(self.settings, pending.attempt, self.start), '')
                    self.assertEqual(check.call_count, 2)

    def test_migrated_launch_recheck_keeps_the_booking_charge_position(self) -> None:
        now = self.start + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '1.033333333333333333333333334', 'monthly_limit_usd': '100'})
        pending = ledger.GateReservation('pending', now, now + 3600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        ended = replace(pending, at=now - 60, state=ledger.GateTerminated(now, 'i-ended'))
        with self.book.transaction() as state:
            state.gate_reservations.extend((pending, replace(ended, attempt='ended-1'), replace(ended, attempt='ended-2')))
        migrated = self.root / 'migrated'
        ledger.CostLedger.migrate_gate_start_copy(self.state, migrated, self.settings, now)
        self.assertEqual(self.book.recheck_gate_booking(self.settings, pending.attempt, now), 'daily_limit')
        self.assertEqual(ledger.CostLedger(migrated).recheck_gate_booking(self.settings, pending.attempt, now), 'daily_limit')

    def test_migrated_active_trial_keeps_gate_and_transfer_addition_order(self) -> None:
        now = self.start + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        full = ledger.GateTrialBudget('active', Decimal(10))
        cap = ledger.GateTrialBudget('transfer', Decimal('1.033333333333333333333333333'))
        active = ledger.GateReservation('active', now, now + 3600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2',
                                         mode='gpu-size-trial', trial=full)
        ended = replace(active, at=now - 60, state=ledger.GateTerminated(now, 'i-ended'))
        prior = replace(active, trial=cap, attempt='prior', expires=now + 60)
        copy = ledger.GpuClosureCopy('copy', cap, 'bucket', 'key', ledger.GpuBundleTransfer(100, Decimal(1)),
                                     now, COUNTED_IN_DAILY_LIMIT, state=ledger.GpuClosureCopyCompleted(now))
        with self.book.transaction() as state:
            state.gate_reservations.extend((active, replace(ended, attempt='ended-1'), replace(ended, attempt='ended-2'),
                                            prior))
            state.gpu_closure_copies.append(copy)
        migrated = self.root / 'migrated'
        ledger.CostLedger.migrate_gate_start_copy(self.state, migrated, self.settings, now)
        book = ledger.CostLedger(migrated)
        document = ledger.mapping(cast(object, json.loads(book.path.read_text())))
        saved = ledger.mapping(ledger.mapping(document['spending_totals'])['trials'])
        state = self.book.priced_snapshot(now)
        minimum = config.read_settings(self.settings).box_minimum_seconds
        for budget in (full, cap):
            limit, usd = ledger._gpu_trial_budget(state, budget, minimum)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(saved[budget.trial_id], {'limit_usd': str(limit), 'usd': str(usd)})
        proposal = replace(prior, attempt='proposal')
        refusal = ledger.GateCapReached('gpu_size_trial_limit_usd')
        self.assertEqual(self.book.reserve_gate(self.settings, proposal), refusal)
        self.assertEqual(book.reserve_gate(self.settings, proposal), refusal)

    def test_migration_leaves_no_output_if_the_bills_change(self) -> None:
        self.inventory(self.start)
        output = self.root / 'output'

        def change_settings_after_history(directory: Path) -> None:
            sync_folder(directory)
            if directory.name == 'ledger':
                self.costs({'monthly_limit_usd': '5'})

        with mock.patch.object(ledger, 'sync_folder', side_effect=change_settings_after_history):
            with self.assertRaises(ledger.SpendingInputsChanged):
                ledger.CostLedger.migrate_gate_start_copy(self.state, output, self.settings, self.start)
        self.assertFalse(output.exists())

    def test_staged_period_totals_keep_the_exemption_and_month_rollover(self) -> None:
        midnight = instant('2026-02-01T00:00:00+00:00')
        now = midnight - 1800
        self.inventory(now - 1)
        self.observe(now - 1, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '.4', 'monthly_limit_usd': '.4'})
        request = ledger.GateReservation('crossing', now, midnight + 1800, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, request), 'daily_limit')
        request = replace(request, daily_limit=OutsideDailyLimit('fixture exemption'))
        self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, request), 'monthly_limit')
        with self.book.transaction() as state:
            state.gate_reservations.append(request)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        path = staging / self.book.path.name
        document = ledger.mapping(cast(object, json.loads(path.read_text())))
        totals = ledger.mapping(document['spending_totals'])
        monthly = ledger.mapping(totals['monthly'])
        for month in ('2026-01', '2026-02'):
            self.assertEqual(Decimal(ledger.text(ledger.mapping(monthly[month]), 'adjusted_usage_usd')), Decimal('.5'))
        daily = ledger.mapping(totals['daily'])
        for day in ('2026-01-31', '2026-02-01'):
            self.assertEqual(Decimal(ledger.text(ledger.mapping(daily[day]), 'adjusted_usage_usd')), Decimal(0))

    def test_staged_close_retries_after_the_history_write_and_reprices_with_the_new_bill(self) -> None:
        midnight = self.start + 86400
        now = midnight + 120
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        open_row = ledger.GateReservation('open', midnight - 3600, midnight + 600, Decimal('.25'), Decimal(0),
            ledger.GateRunning('i-fixture'), instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(open_row)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        staged_book = ledger.CostLedger(staging)
        path = staging / self.book.path.name
        previous = path.read_bytes()
        outcome = ledger.GateTerminated(midnight, 'i-fixture')
        with mock.patch.object(ledger, 'write_text_atomic', side_effect=OSError('fixture interrupted the close')):
            with self.assertRaisesRegex(OSError, 'interrupted the close'):
                self.book.close_staged_gate(staging, self.settings, open_row.attempt, outcome, now)
        self.assertEqual(path.read_bytes(), previous)
        pending = staged_book.read_gate_booking(open_row.attempt)
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending.state, open_row.state)

        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-15', now, self.start, midnight,
            Decimal(10), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(10), Decimal(1)),)))
        self.book.close_staged_gate(staging, self.settings, open_row.attempt, outcome, now)
        saved = path.read_bytes()
        self.book.close_staged_gate(staging, self.settings, open_row.attempt, outcome, now)
        self.assertEqual(path.read_bytes(), saved)
        final = ledger.mapping(cast(object, json.loads(saved)))
        self.assertEqual(final['revision'], 1)
        self.assertEqual(ledger.rows(final, 'gate_reservations'), ())
        ended = staged_book.read_gate_booking(open_row.attempt)
        self.assertIsNotNone(ended)
        assert ended is not None
        self.assertEqual(ended.state, outcome)
        self.assertIsNone(staged_book.read_gate_booking('missing'))
        with closing(sqlite3.connect(staging / 'cost-ledger-history.sqlite')) as db:
            with closing(db.execute('SELECT booking_number, usage_end, outcome FROM bookings')) as result:
                self.assertEqual(result.fetchall(), [(1, midnight, 'terminated')])

        self.book.resolve_gate(open_row.attempt, outcome)
        reference = self.root / 'reference'
        self.book.stage_gate_start(reference, self.settings, now)
        expected = ledger.mapping(cast(object, json.loads((reference / path.name).read_text())))
        self.assertEqual(final['spending_totals'], expected['spending_totals'])

    def test_stale_absence_cannot_close_a_later_owners_running_booking(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        previous = ledger.GateWorkerOwner(1, 'first', str(self.root))
        current = ledger.GateWorkerOwner(2, 'second', str(self.root))
        request = ledger.GateReservation('pending', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2', owner=previous)
        with self.book.transaction() as state:
            state.gate_reservations.append(request)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, self.start)
        book = ledger.CostLedger(staging)

        publication_locks = book._gate_start_publication_locks  # pyright: ignore[reportPrivateUsage]

        @contextmanager
        def move_owner_before_publish(wait: ledger.LedgerLockDeadline | Literal['until available']) -> Generator[None]:
            book.gate_owner(request.attempt, current)
            with publication_locks(wait):
                yield

        with mock.patch.object(book, '_gate_start_publication_locks', side_effect=move_owner_before_publish):
            with self.assertRaises(ledger.GateCleanupSuperseded):
                book.resolve_gate(request.attempt, ledger.GateAbsent(self.start + 1), expected_owner=previous,
                                  settings_path=self.settings)
        with self.assertRaises(ledger.GateCleanupSuperseded):
            book.resolve_gate(request.attempt, ledger.GateAbsent(self.start + 2), expected_owner=previous,
                              settings_path=self.settings)
        book.resolve_gate(request.attempt, ledger.GateRunning('i-current'))
        outcome = ledger.GateTerminated(self.start + 1800, 'i-current')
        book.resolve_gate(request.attempt, outcome, expected_owner=current, settings_path=self.settings)
        ended = book.read_gate_booking(request.attempt)
        assert ended is not None
        self.assertEqual((ended.owner, ended.state), (current, outcome))
        with closing(sqlite3.connect(staging / 'cost-ledger-history.sqlite')) as db:
            with closing(db.execute('SELECT outcome, seconds FROM bookings')) as rows:
                self.assertEqual(rows.fetchall(), [('terminated', 1800)])

    def test_delayed_booking_keeps_the_full_closed_charge_at_the_daily_cap(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '2.25', 'monthly_limit_usd': '100'})
        now = self.start + 7200
        running = ledger.GateReservation('running', self.start, now, Decimal(1), Decimal(0),
            ledger.GateRunning('i-running'), instance_type='m7a.4xlarge', region='us-east-2')
        delayed = replace(running, attempt='delayed', state=ledger.GateLaunchPending(), at=self.start + 3600,
                          expires=now + 3600, usd_per_hour=Decimal(0))
        next_request = replace(delayed, attempt='next', at=now, expires=now + 1800, usd_per_hour=Decimal(1))
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, delayed.at)
        book = ledger.CostLedger(staging)
        outcome = ledger.GateTerminated(now, 'i-running')
        book.resolve_gate(running.attempt, outcome, settings_path=self.settings)
        self.assertIsInstance(book.reserve_gate(self.settings, delayed), ledger.GateReserved)
        self.book.resolve_gate(running.attempt, outcome)
        with self.book.transaction() as state:
            state.gate_reservations.append(delayed)
        expected = self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, next_request)
        self.assertEqual(expected, 'daily_limit')
        reader = ledger.GateSpendingReader(staging)
        self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, next_request), expected)

    def test_compact_refresh_checks_prices_at_replace(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, self.start)
        book = ledger.CostLedger(staging)
        self.costs({'daily_limit_usd': '200'})
        previous = book.path.read_bytes()

        def change_price_during_preparation(path: Path, content: str, *, before_replace: Callable[[], None] | None = None) -> None:
            def replace_after_price_change() -> None:
                # Replace the fixture directly because a Spot writer must take the journal lock.
                write_text_atomic(staging / 'spot-prices.json', '{}')
                assert before_replace is not None
                before_replace()

            write_text_atomic(path, content, before_replace=replace_after_price_change if path == book.path else None)

        with mock.patch.object(ledger, 'write_text_atomic', side_effect=change_price_during_preparation):
            with self.assertRaises(ledger.SpendingInputsChanged):
                book.refresh_gate_start(self.settings, self.start)
        self.assertEqual(book.path.read_bytes(), previous)

        with (staging / 'spot-prices.lock').open('a') as refresh:
            fcntl.flock(refresh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            book.refresh_gate_start(self.settings, self.start)
        self.assertNotEqual(book.path.read_bytes(), previous)

    def publish_test_reservation(self, book: ledger.CostLedger, reader: ledger.GateSpendingReader,
                                 snapshot: ledger.GateSpendingSnapshot, request: ledger.GateReservation) -> None:
        projection = reader.project_start_reservation(snapshot, self.settings, request)
        assert snapshot.start_record is not None
        assert projection.record is not None and projection.inputs is not None
        with book._gate_start_publication_locks('until available'):  # pyright: ignore[reportPrivateUsage]
            book._publish_gate_start_locked(  # pyright: ignore[reportPrivateUsage]
                projection.record, snapshot.start_record, projection.inputs, self.settings)

    def test_compact_start_merges_heartbeats_and_refuses_changes_to_spending(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        running = ledger.GateReservation('running', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                         ledger.GateRunning('i-running'), 'm7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        proposal = replace(running, attempt='proposal', state=ledger.GateLaunchPending())
        lock = ledger.CostLedger._gate_start_publication_locks  # pyright: ignore[reportPrivateUsage]

        for change in ('heartbeat', 'new booking', 'total'):
            with self.subTest(change=change):
                folder = self.root / change
                self.book.stage_gate_start(folder, self.settings, self.start)
                book = ledger.CostLedger(folder)
                reader = ledger.GateSpendingReader(folder)
                snapshot = reader.read_snapshot()
                book.record_gate_runtime(running.attempt, 'i-running', ledger.GateGuestRuntime(self.start, self.start + 1))

                @contextmanager
                def before_publish(target: ledger.CostLedger, wait: ledger.LedgerLockDeadline | Literal['until available']
                                   ) -> Generator[None]:
                    if change == 'heartbeat':
                        book.record_gate_runtime(running.attempt, 'i-running',
                                                 ledger.GateGuestRuntime(self.start, self.start + 2))
                    elif change == 'new booking':
                        with mock.patch.object(ledger.CostLedger, '_gate_start_publication_locks', lock):
                            self.assertIsInstance(book.reserve_gate(self.settings, replace(proposal, attempt='other')),
                                                  ledger.GateReserved)
                    else:
                        document = ledger.mapping(cast(object, json.loads(book.path.read_text())))
                        totals = ledger.mapping(document['spending_totals'])
                        monthly = next(iter(ledger.mapping(totals['monthly']).values()))
                        ledger.mapping(monthly)['reserve_usd'] = '9'
                        document['revision'] = ledger.nonnegative_integer(document, 'revision') + 1
                        write_text_atomic(book.path, json.dumps(document))
                    with lock(target, wait):
                        yield

                with mock.patch.object(ledger.CostLedger, '_gate_start_publication_locks', before_publish):
                    if change == 'heartbeat':
                        self.publish_test_reservation(book, reader, snapshot, proposal)
                    else:
                        with self.assertRaisesRegex(ledger.SpendingInputsChanged, 'Cost files changed'):
                            self.publish_test_reservation(book, reader, snapshot, proposal)

                saved = reader.read_snapshot().start_record
                assert saved is not None
                self.assertEqual(saved.revision, 3 if change == 'heartbeat' else 2)
                self.assertEqual(saved.bookings[0].reservation.instance_last_seen_at,
                                 self.start + (2 if change == 'heartbeat' else 1))
                self.assertEqual([row.reservation.attempt for row in saved.bookings],
                                 ['running', 'proposal'] if change == 'heartbeat' else
                                 ['running', 'other'] if change == 'new booking' else ['running'])

    def test_compact_start_rechecks_bookings_changed_during_calculation(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '2.50', 'monthly_limit_usd': '100'})
        running = ledger.GateReservation('running', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                         ledger.GateRunning('i-running'), 'm7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        proposal = replace(running, attempt='proposal', state=ledger.GateLaunchPending())
        price = ledger.CostLedger.priced_reservation_breach

        for change in ('heartbeat', 'new booking', 'ended booking'):
            with self.subTest(change=change):
                folder = self.root / change
                self.book.stage_gate_start(folder, self.settings, self.start)
                book = ledger.CostLedger(folder)
                reader = ledger.GateSpendingReader(folder)
                snapshot = reader.read_snapshot()

                def during_calculation(*_args: object, **_kwargs: object) -> object:
                    with mock.patch.object(ledger.CostLedger, 'priced_reservation_breach', staticmethod(price)):
                        if change == 'heartbeat':
                            book.record_gate_runtime(running.attempt, 'i-running',
                                                     ledger.GateGuestRuntime(self.start, self.start + 1))
                        elif change == 'new booking':
                            other = replace(proposal, attempt='other')
                            self.assertIsInstance(book.reserve_gate(self.settings, other), ledger.GateReserved)
                        else:
                            book.resolve_gate(running.attempt, ledger.GateTerminated(self.start + 1, 'i-running'),
                                              settings_path=self.settings)
                    return cast(object, mock.DEFAULT)

                with mock.patch.object(ledger.CostLedger, 'priced_reservation_breach', wraps=price,
                                       side_effect=during_calculation):
                    if change == 'heartbeat':
                        self.publish_test_reservation(book, reader, snapshot, proposal)
                        saved = book.read_gate_booking(running.attempt)
                        assert saved is not None
                        self.assertEqual(saved.instance_last_seen_at, self.start + 1)
                    else:
                        with self.assertRaises(ledger.SpendingInputsChanged):
                            self.publish_test_reservation(book, reader, snapshot, proposal)
                        self.assertIsNone(book.read_gate_booking(proposal.attempt))
                if change == 'new booking':
                    self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, proposal),
                                     'daily_limit')

    def test_compact_start_checks_launch_prices_during_calculation_and_publication(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        running = ledger.GateReservation('other', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                         ledger.GateRunning('i-other'), 'm7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        proposal = replace(running, attempt='proposal', at=self.start + 1, state=ledger.GateLaunchPending())
        lock = ledger.CostLedger._gate_start_publication_locks  # pyright: ignore[reportPrivateUsage]

        for change in ('outcome', 'same terms', 'new price'):
            with self.subTest(change=change):
                folder = self.root / change
                self.book.stage_gate_start(folder, self.settings, self.start)
                book = ledger.CostLedger(folder)
                reader = ledger.GateSpendingReader(folder)
                snapshot = reader.read_snapshot()
                store.append_line(book.launch_history_path, {'result': 'finished', 'time': self.start + 1, 'attempt': 'other'})

                @contextmanager
                def before_publish(target: ledger.CostLedger, wait: ledger.LedgerLockDeadline | Literal['until available']
                                   ) -> Generator[None]:
                    result = 'finished' if change == 'outcome' else 'launched'
                    size = 'c7a.8xlarge' if change == 'new price' else running.instance_type
                    store.append_line(book.launch_history_path, {'result': result, 'time': self.start,
                                                                 'attempt': 'other', 'instance_type': size})
                    with lock(target, wait):
                        yield

                with mock.patch.object(ledger.CostLedger, '_gate_start_publication_locks', before_publish):
                    if change == 'new price':
                        with self.assertRaises(ledger.SpendingInputsChanged):
                            self.publish_test_reservation(book, reader, snapshot, proposal)
                        self.assertIsNone(book.read_gate_booking(proposal.attempt))
                    else:
                        self.publish_test_reservation(book, reader, snapshot, proposal)

    def test_compact_start_checks_launch_counts_used_for_s3_prices(self) -> None:
        day_end = self.start + 86400
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        trial = ledger.GateTrialBudget('trial', Decimal(10))
        ended = ledger.GateReservation('ended', self.start, self.start + 3600, Decimal(1), Decimal(0),
            ledger.GateTerminated(self.start + 1800, 'i-ended'), 'm7a.4xlarge', region='us-east-2',
            mode='gpu-size-trial', trial=trial)
        with self.book.transaction() as state:
            state.gate_reservations.append(ended)
        bill = ledger.ChargeRead('2026-01-15', day_end, self.start, day_end, Decimal(1), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost('Requests-Tier1', Decimal(1)),))
        self.write_complete_bill_fixture(bill)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, day_end)
        bill_path, = self.book.bill_paths()
        (staging / 'charges').mkdir()
        write_text_atomic(staging / 'charges' / bill_path.name, bill_path.read_text())
        book = ledger.CostLedger(staging)
        launch = {'attempt': 'ended', 'time': self.start, 'instance_type': ended.instance_type, 'result': 'launched'}
        store.append_line(book.launch_history_path, launch)
        reader = ledger.GateSpendingReader(staging)
        snapshot = reader.read_snapshot()
        proposal = replace(ended, attempt='proposal', at=day_end, expires=day_end + 3600, state=ledger.GateLaunchPending())

        store.append_line(book.launch_history_path, {**launch, 'attempt': 'another-day', 'time': day_end})
        self.assertEqual(reader.gate_booking_refusal(snapshot, self.settings, proposal), '')
        store.append_line(book.launch_history_path, {**launch, 'attempt': 'same-day'})
        with self.assertRaises(ledger.SpendingInputsChanged):
            self.publish_test_reservation(book, reader, snapshot, proposal)
        self.assertIsNone(book.read_gate_booking(proposal.attempt))

    def test_compact_availability_prices_before_it_locks_the_input_versions(self) -> None:
        now = self.start + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.costs({'daily_limit_usd': '100', 'monthly_limit_usd': '1000'})
        request = ledger.GateReservation('preview', now, now + 600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        ended = [replace(request, attempt=f'ended-{number}', at=self.start + number, expires=now,
                         state=ledger.GateTerminated(now - 1, f'i-{number}')) for number in range(8)]
        with self.book.transaction() as state:
            state.gate_reservations.extend(ended)
        bill = ledger.ChargeRead('2026-01-14', now, self.start - 86400, self.start, Decimal(1), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost('Requests-Tier1', Decimal(1)),))
        self.write_complete_bill_fixture(bill)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        bill_path, = self.book.bill_paths()
        (staging / 'charges').mkdir()
        write_text_atomic(staging / 'charges' / bill_path.name, bill_path.read_text())
        book = ledger.CostLedger(staging)
        for row in ended:
            store.append_line(book.launch_history_path, {'result': 'launched', 'time': row.at,
                              'attempt': row.attempt, 'instance_type': row.instance_type})
        reader = ledger.GateSpendingReader(staging)
        _ = reader.read_pricing_launch_history()
        input_versions = ledger.CostLedger.gate_start_inputs
        read_snapshot = reader.read_snapshot
        first_launches = ledger._FirstLaunches  # pyright: ignore[reportPrivateUsage]
        select = first_launches.select
        phases: list[tuple[str, LockAvailability]] = []

        def record_phase(name: str) -> None:
            access = probe_existing_exclusive(staging / ledger.LAUNCH_JOURNAL_LOCK)
            self.assertIs(probe_existing_exclusive(staging / 'cost-ledger.lock'), access)
            phases.append((name, access))

        def check_versions(target: ledger.CostLedger, path: Path) -> ledger._GateStartInputs:  # pyright: ignore[reportPrivateUsage]
            record_phase('versions')
            return input_versions(target, path)

        def snapshot() -> ledger.GateSpendingSnapshot:
            record_phase('snapshot')
            return read_snapshot()

        def select_launches(launches: ledger._FirstLaunches, attempts: Iterable[str],  # pyright: ignore[reportPrivateUsage]
                            ) -> dict[str, ledger._GateLaunch]:  # pyright: ignore[reportPrivateUsage]
            record_phase('launches')
            requested = set(attempts)
            self.assertEqual(requested, {request.attempt, *(row.attempt for row in ended)})
            return select(launches, requested)

        with (mock.patch.object(ledger.CostLedger, 'gate_start_inputs', check_versions),
              mock.patch.object(reader, 'read_snapshot', snapshot),
              mock.patch.object(first_launches, 'select', select_launches),
              mock.patch.object(first_launches, '__getitem__', side_effect=AssertionError('Individual launch read'))):
            self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
        self.assertEqual(phases, [('versions', LockAvailability.AVAILABLE), ('snapshot', LockAvailability.AVAILABLE),
                                 ('launches', LockAvailability.AVAILABLE), ('versions', LockAvailability.HELD)])

    def compact_availability_fixture(self, *, region: str = 'us-east-2'
                                     ) -> tuple[ledger.CostLedger, ledger.GateReservation, ledger.GateReservation, ledger.ChargeRead]:
        day_end = self.start + 86400
        now = day_end + 3600
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '2', 'monthly_limit_usd': '100'})
        request = ledger.GateReservation('preview', now, now + 600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        ended = replace(request, attempt='ended', at=now - 3600, expires=now - 1800,
                        state=ledger.GateTerminated(now - 1800, 'i-ended'), region=region)
        with self.book.transaction() as state:
            state.gate_reservations.append(ended)
        bill = ledger.ChargeRead('2026-01-15', day_end, self.start, day_end, Decimal(1), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        bill_path, = self.book.bill_paths()
        (staging / 'charges').mkdir()
        write_text_atomic(staging / 'charges' / bill_path.name, bill_path.read_text())
        return book, request, ended, bill

    def test_queue_spending_reads_only_changed_ledger_files(self) -> None:
        book, request, ended, _ = self.compact_availability_fixture()
        history = book.directory / ledger.GATE_BOOKING_HISTORY_NAME
        document = ledger.mapping(cast(object, json.loads(book.path.read_bytes())))
        _ = document.pop('shared_resources', None)
        write_text_atomic(book.path, json.dumps(document))

        def check(shift: int) -> str:
            reader = ledger.GateSpendingReader(book.directory)
            preview = replace(request, at=request.at + shift, expires=request.expires + shift)
            with reader.locked_snapshot() as snapshot:
                return reader.gate_booking_refusal(snapshot, self.settings, preview, ledger_locked=True)

        self.assertEqual(check(0), '')
        with (mock.patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opens,
              mock.patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connections):
            self.assertEqual(check(1), '')
            self.assertEqual(sum(call.args[0] == book.path for call in opens.call_args_list), 0)
            self.assertEqual(sum(history.name in str(cast(object, call.args[0])) for call in connections.call_args_list), 0)

            with closing(sqlite3.connect(history)) as db, db:
                db.execute("UPDATE bookings SET reservation = json_set(reservation, '$.usd_per_hour', '8') "
                           + 'WHERE attempt = ?', (ended.attempt,)).close()
            self.assertEqual(check(2), 'daily_limit')
            self.assertEqual(sum(call.args[0] == book.path for call in opens.call_args_list), 0)
        document['last_booking_number'] = 0
        write_text_atomic(book.path, json.dumps(document))
        self.assertEqual(check(3), '')

    def test_compact_availability_reuses_totals_until_its_inputs_change(self) -> None:
        book, request, ended, bill = self.compact_availability_fixture()
        staging = book.directory
        staged_bill, = book.bill_paths()
        now = request.at
        reader = ledger.GateSpendingReader(staging)
        history = ledger._GateBookingHistory  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(history, 'for_spending', autospec=True, side_effect=history.for_spending) as read_history:
            def check(shift: int, expected: str, reads: int) -> None:
                preview = replace(request, at=request.at + shift, expires=request.expires + shift)
                self.assertEqual(reader.availability_booking_refusal(self.settings, preview), expected)
                self.assertEqual(read_history.call_count, reads)
                fresh = ledger.GateSpendingReader(staging)
                self.assertEqual(fresh.gate_booking_refusal(fresh.read_snapshot(), self.settings, preview), expected)
                read_history.reset_mock()

            check(0, '', 1)
            check(1, '', 0)

            original = book.path.read_bytes()
            with closing(sqlite3.connect(staging / ledger.GATE_BOOKING_HISTORY_NAME)) as db, db:
                db.execute("UPDATE bookings SET reservation = json_set(reservation, '$.usd_per_hour', ?) "
                           + 'WHERE attempt = ?', ('8', ended.attempt)).close()
            self.assertEqual(book.path.read_bytes(), original)
            check(2, 'daily_limit', 1)
            check(3, 'daily_limit', 0)

            ledger.write_spot_prices(staging, (ledger.RegionalSpotPrice(
                'us-east-2', 'us-east-2a', request.instance_type, Decimal(1), now),))
            check(4, '', 1)

            usage = ledger.UsageTypeCost('USE2-SpotUsage:' + request.instance_type, Decimal(10), Decimal(1), 'Hrs')
            write_text_atomic(staged_bill, json.dumps(ledger.charge_record(
                replace(bill, actual_usd=Decimal(10), usage_types=(usage,)))))
            check(5, 'daily_limit', 1)
            check(6, 'daily_limit', 0)
            check(self.start + 2 * 86400 - now, '', 1)

    def test_compact_availability_checks_the_resolved_wal_before_and_under_locks(self) -> None:
        book, request, ended, _ = self.compact_availability_fixture()
        link = book.directory / ledger.GATE_BOOKING_HISTORY_NAME
        target = book.directory / 'db' / 'history.sqlite'
        target.parent.mkdir()
        _ = link.rename(target)
        link.symlink_to(target.relative_to(book.directory))
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        reader = ledger.GateSpendingReader(book.directory)
        main = target.stat()
        lock = ledger.CostLedger._gate_start_publication_locks  # pyright: ignore[reportPrivateUsage]

        with closing(sqlite3.connect(target)) as writer:
            def commit_price(rate: str) -> None:
                writer.execute("UPDATE bookings SET reservation = json_set(reservation, '$.usd_per_hour', ?) "
                               + 'WHERE attempt = ?', (rate, ended.attempt)).close()
                writer.commit()
                self.assertGreater(target.with_name(target.name + '-wal').stat().st_size, 0)

            with mock.patch.object(reader, 'read_snapshot', wraps=reader.read_snapshot) as reads:
                self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
                self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
                self.assertEqual(reads.call_count, 1)

                commit_price('8')
                self.assertEqual(target.stat().st_mtime_ns, main.st_mtime_ns)
                self.assertEqual(reader.availability_booking_refusal(self.settings, request), 'daily_limit')
                self.assertEqual(reads.call_count, 2)

                commit_price('1')
                self.assertEqual(writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
                self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
                self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
                self.assertEqual(reads.call_count, 3)

                @contextmanager
                def commit_under_locks(target_book: ledger.CostLedger,
                                       wait: ledger.LedgerLockDeadline | Literal['until available', 'no wait'], *,
                                       read_only: bool = False) -> Generator[None]:
                    with lock(target_book, wait, read_only=read_only):
                        commit_price('8')
                        yield

                with mock.patch.object(ledger.CostLedger, '_gate_start_publication_locks', commit_under_locks):
                    with self.assertRaisesRegex(ledger.SpendingInputsChanged, 'Cost files changed'):
                        _ = reader.availability_booking_refusal(self.settings, request)
                self.assertEqual(reads.call_count, 3)
                self.assertEqual(reader.availability_booking_refusal(self.settings, request), 'daily_limit')

    def test_compact_availability_rejects_a_checkpoint_between_version_reads(self) -> None:
        book, request, ended, _ = self.compact_availability_fixture()
        history = (book.directory / ledger.GATE_BOOKING_HISTORY_NAME).resolve()
        wal = history.with_name(history.name + '-wal')
        version = ledger._spending_file_version  # pyright: ignore[reportPrivateUsage]
        reader = ledger.GateSpendingReader(book.directory)

        with closing(sqlite3.connect(history)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))

            def checkpoint_price(rate: str) -> None:
                writer.execute("UPDATE bookings SET reservation = json_set(reservation, '$.usd_per_hour', ?) "
                               + 'WHERE attempt = ?', (rate, ended.attempt)).close()
                writer.commit()
                self.assertEqual(writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
                self.assertEqual(wal.stat().st_size, 0)

            for checkpoint_read in (1, 2):
                with self.subTest(checkpoint_read=checkpoint_read):
                    checkpoint_price('1')
                    wal_reads = 0

                    def sampled(path: Path) -> ledger._SpendingFileVersion | ledger._SpendingFileMissing:  # pyright: ignore[reportPrivateUsage]
                        nonlocal wal_reads
                        if path == wal:
                            wal_reads += 1
                            if wal_reads == checkpoint_read:
                                checkpoint_price('8')
                        return version(path)

                    with mock.patch.object(reader, 'read_snapshot', wraps=reader.read_snapshot) as reads:
                        self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
                        self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
                        self.assertEqual(reads.call_count, 1)

                        with mock.patch.object(ledger, '_spending_file_version', side_effect=sampled):
                            if checkpoint_read == 1:
                                self.assertEqual(reader.availability_booking_refusal(self.settings, request), 'daily_limit')
                                self.assertEqual(reads.call_count, 2)
                            else:
                                with self.assertRaisesRegex(ledger.SpendingInputsChanged, 'Cost files changed'):
                                    _ = reader.availability_booking_refusal(self.settings, request)
                                self.assertEqual(reads.call_count, 1)
                        self.assertEqual(reader.availability_booking_refusal(self.settings, request), 'daily_limit')
                        self.assertEqual(reads.call_count, 2)

    def test_compact_availability_reprices_when_recovered_regions_change(self) -> None:
        book, request, _, _ = self.compact_availability_fixture(region='')
        cloud = self.root / 'cloud_gate.conf'
        source = 'regions=invalid\n'
        write_text_atomic(cloud, '# one of: us-east-2, us-west-2\n' + source)
        ledger.write_spot_prices(book.directory, (
            ledger.RegionalSpotPrice('us-east-2', 'us-east-2a', request.instance_type, Decimal(1), request.at),
            ledger.RegionalSpotPrice('us-west-2', 'us-west-2a', request.instance_type, Decimal(8), request.at),
        ))
        region = 'us-east-2'

        def committed(path: Path) -> Iterator[str]:
            self.assertEqual(path, cloud)
            yield 'regions=' + region + '\n'

        reader = ledger.GateSpendingReader(book.directory)
        versions = book.gate_start_inputs(self.settings)
        with (mock.patch.object(conf, '_committed_files', side_effect=committed),
              mock.patch.object(reader, 'read_snapshot', wraps=reader.read_snapshot) as reads):
            self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
            self.assertEqual(reader.availability_booking_refusal(self.settings, request), '')
            self.assertEqual(reads.call_count, 1)
            region = 'us-west-2'
            self.assertEqual(book.gate_start_inputs(self.settings), versions)
            self.assertEqual(reader.availability_booking_refusal(self.settings, request), 'daily_limit')
            self.assertEqual(reads.call_count, 2)

    def test_compact_availability_keeps_totals_over_an_open_gate_heartbeat(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '2.50', 'monthly_limit_usd': '100'})
        running = ledger.GateReservation('running', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                         ledger.GateRunning('i-running'), 'm7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        proposal = replace(running, attempt='proposal', state=ledger.GateLaunchPending())
        folder = self.root / 'heartbeat'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        reader = ledger.GateSpendingReader(folder)

        def heartbeat(last_seen: int) -> None:
            book.record_gate_runtime(running.attempt, 'i-running', ledger.GateGuestRuntime(self.start, last_seen))

        heartbeat(self.start + 1)
        with mock.patch.object(reader, 'read_snapshot', wraps=reader.read_snapshot) as reads:
            self.assertEqual(reader.availability_booking_refusal(self.settings, proposal), '')
            self.assertEqual(reads.call_count, 1)
            ledger_file = book.path.read_bytes()
            heartbeat(self.start + 2)
            self.assertNotEqual(book.path.read_bytes(), ledger_file)
            self.assertEqual(reader.availability_booking_refusal(self.settings, proposal), '')
            self.assertEqual(reads.call_count, 1)

            self.assertIsInstance(book.reserve_gate(self.settings, replace(proposal, attempt='other')), ledger.GateReserved)
            self.assertEqual(reader.availability_booking_refusal(self.settings, proposal), 'daily_limit')
            self.assertEqual(reads.call_count, 2)

    def test_spending_check_keeps_totals_over_an_open_gate_heartbeat(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        self.costs({'daily_limit_usd': '2.50', 'monthly_limit_usd': '100'})
        running = ledger.GateReservation('running', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                         ledger.GateRunning('i-running'), 'm7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        proposal = replace(running, attempt='proposal', state=ledger.GateLaunchPending())
        folder = self.root / 'heartbeat'
        self.book.stage_gate_start(folder, self.settings, self.start)
        book = ledger.CostLedger(folder)
        reader = ledger.GateSpendingReader(folder)

        def heartbeat(last_seen: int) -> None:
            book.record_gate_runtime(running.attempt, 'i-running', ledger.GateGuestRuntime(self.start, last_seen))

        def check(*added: ledger.GateReservation) -> str:
            with reader.locked_snapshot() as snapshot:
                snapshot.evidence.gate_reservations.extend(added)
                return reader.gate_booking_refusal(snapshot, self.settings, proposal, ledger_locked=True, added=added)

        project = ledger.GateSpendingReader._project_booking  # pyright: ignore[reportPrivateUsage]
        heartbeat(self.start + 1)
        with mock.patch.object(ledger.GateSpendingReader, '_project_booking', autospec=True,
                               side_effect=project) as priced:
            self.assertEqual(check(), '')
            self.assertEqual(priced.call_count, 1)
            heartbeat(self.start + 2)
            self.assertEqual(check(), '')
            self.assertEqual(priced.call_count, 1)

            # A granted gate that the check adds prices again.
            self.assertEqual(check(replace(proposal, attempt='granted')), 'daily_limit')
            self.assertEqual(priced.call_count, 2)
            self.assertIsInstance(book.reserve_gate(self.settings, replace(proposal, attempt='other')), ledger.GateReserved)
            booked = priced.call_count
            self.assertEqual(check(), 'daily_limit')
            self.assertEqual(priced.call_count, booked + 1)

    def test_spending_check_keeps_totals_for_each_daily_limit_scope_and_moves_its_grants(self) -> None:
        book, request, ended, _ = self.compact_availability_fixture()
        outside = replace(request, daily_limit=OutsideDailyLimit('fixture exemption'))
        project = ledger.GateSpendingReader._project_booking  # pyright: ignore[reportPrivateUsage]
        reader = ledger.GateSpendingReader(book.directory)

        def periods(checker: ledger.GateSpendingReader, preview: ledger.GateReservation, shift: int, grants: int
                    ) -> tuple[str, tuple[object, ...]]:
            preview = replace(preview, at=preview.at + shift, expires=preview.expires + shift)
            added = tuple(replace(preview, attempt=f'granted-{number}', daily_limit=request.daily_limit)
                          for number in range(grants))
            with checker.locked_snapshot() as snapshot:
                snapshot.evidence.gate_reservations.extend(added)
                reason = checker.gate_booking_refusal(snapshot, self.settings, preview, ledger_locked=True, added=added)
            _, totals = checker._spending_totals[type(preview.daily_limit)]  # pyright: ignore[reportPrivateUsage]
            return reason, totals.periods

        def check(shift: int, calculations: int, grants: int = 1) -> None:
            with mock.patch.object(ledger.GateSpendingReader, '_project_booking', autospec=True, side_effect=project) as priced:
                answers = [periods(reader, preview, shift, grants) for preview in (request, outside)]
                self.assertEqual(priced.call_count, calculations)
            self.assertEqual(answers, [periods(ledger.GateSpendingReader(book.directory), preview, shift, grants)
                                       for preview in (request, outside)])

        check(0, 2)
        check(1, 0)
        check(30, 0)
        check(31, 2, grants=2)
        check(32, 0, grants=2)

        # A changed ended booking and a changed bill give new prices to both scopes.
        with closing(sqlite3.connect(book.directory / ledger.GATE_BOOKING_HISTORY_NAME)) as db, db:
            db.execute("UPDATE bookings SET reservation = json_set(reservation, '$.usd_per_hour', '8') "
                       + 'WHERE attempt = ?', (ended.attempt,)).close()
        check(33, 2, grants=2)
        self.assertEqual(periods(reader, request, 33, 2)[0], 'daily_limit')
        bill_path, = book.bill_paths()
        bill, = book.read_bills()
        usage = ledger.UsageTypeCost('USE2-SpotUsage:' + request.instance_type, Decimal(3), Decimal(1), 'Hrs')
        write_text_atomic(bill_path, json.dumps(ledger.charge_record(replace(bill, usage_types=(usage,), actual_usd=Decimal(3)))))
        check(34, 2, grants=2)
        check(35, 0, grants=2)

        # A preview or a grant that passes midnight is priced again.
        check(self.start + 2 * 86400 - request.at - 300, 2, grants=2)

    def test_spending_check_prices_only_changed_ended_bookings(self) -> None:
        book, request, ended, _ = self.compact_availability_fixture()
        history = book.directory / ledger.GATE_BOOKING_HISTORY_NAME
        reader = ledger.GateSpendingReader(book.directory)
        rates = ledger._bill_rates  # pyright: ignore[reportPrivateUsage]

        def check(shift: int, expected: str) -> set[str]:
            preview = replace(request, at=request.at + shift, expires=request.expires + shift, instance_type='m7a.8xlarge')
            with (mock.patch.object(ledger, '_bill_rates', side_effect=rates) as priced,
                  reader.locked_snapshot() as snapshot):
                self.assertEqual(reader.gate_booking_refusal(snapshot, self.settings, preview, ledger_locked=True, added=()),
                                 expected)
            return {cast(str, call.args[1]) for call in priced.call_args_list}

        both = {ended.instance_type, 'm7a.8xlarge'}
        self.assertEqual(check(0, ''), both)
        os.utime(history, ns=(1, 1))
        self.assertEqual(check(1, ''), {'m7a.8xlarge'})
        with closing(sqlite3.connect(history)) as db, db:
            db.execute("UPDATE bookings SET reservation = json_set(reservation, '$.usd_per_hour', '8') "
                       + 'WHERE attempt = ?', (ended.attempt,)).close()
        self.assertEqual(check(2, 'daily_limit'), both)

    def test_compact_snapshot_releases_legacy_decoded_rows(self) -> None:
        compact, _, ended, _ = self.compact_availability_fixture()
        reader = ledger.GateSpendingReader(self.book.directory)
        self.assertEqual(reader.read_snapshot().evidence.gate_reservations[0].attempt, ended.attempt)
        self.assertTrue(reader._ledger_rows.reservations)  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(reader._ledger_rows.observations)  # pyright: ignore[reportPrivateUsage]
        for name in ('cost-ledger.json', ledger.GATE_BOOKING_HISTORY_NAME):
            os.replace(compact.directory / name, self.book.directory / name)
        self.assertEqual(reader.read_snapshot().evidence.gate_reservations, [])
        self.assertFalse(reader._ledger_rows.reservations)  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(reader._ledger_rows.observations)  # pyright: ignore[reportPrivateUsage]

    def test_compact_publish_holds_the_launch_writer_lock_during_replace(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, self.start)
        book = ledger.CostLedger(staging)
        pending = ledger.GateReservation('pending', self.start, self.start + 3600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        replace_at = os.replace

        def check_replace(source: Path, target: Path) -> None:
            if target == book.path:
                with (staging / ledger.LAUNCH_JOURNAL_LOCK).open('a') as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            replace_at(source, target)

        with mock.patch.object(os, 'replace', side_effect=check_replace):
            self.assertIsInstance(book.reserve_gate(self.settings, pending), ledger.GateReserved)

    def test_compact_close_releases_the_launch_lock_while_the_ledger_is_busy(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        now = self.start + 1800
        running = ledger.GateReservation('running', self.start, now, Decimal(1), Decimal(0),
            ledger.GateRunning('i-running'), instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.append(running)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        outcome = ledger.GateTerminated(now, 'i-running')
        publish_close = partial(book.resolve_gate, running.attempt, outcome, settings_path=self.settings)
        before = book.path.read_bytes()
        with (staging / 'cost-ledger.lock').open('a') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release_during_wait(seconds: float) -> None:
                self.assertEqual(seconds, 1)
                with (staging / ledger.LAUNCH_JOURNAL_LOCK).open('a') as launch:
                    fcntl.flock(launch, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(holder, fcntl.LOCK_UN)

            wait = mock.Mock(side_effect=release_during_wait)
            clock = SimpleNamespace(monotonic=lambda: 1, sleep=wait)
            with mock.patch('scripts.aws_target.ledger.time', clock):
                with self.assertRaises(ledger.LedgerLockBusy):
                    publish_close(lock_wait=ledger.LedgerLockDeadline(1, 1))
                self.assertEqual(book.path.read_bytes(), before)
                publish_close(lock_wait=ledger.LedgerLockDeadline(2, 1))
            wait.assert_called_once_with(1)
        closed = book.read_gate_booking(running.attempt)
        assert closed is not None
        self.assertEqual(closed.state, outcome)

    def test_compact_gate_reserves_once_and_counts_the_ended_trial_charge(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        now = self.start + 3600
        trial = ledger.GateTrialBudget('trial', Decimal(1))
        ended = ledger.GateReservation('ended', self.start, now, Decimal('.4'), Decimal(0),
            ledger.GateTerminated(now, 'i-ended'), instance_type='m7a.4xlarge', region='us-east-2',
            mode='gpu-size-trial', trial=trial)
        with self.book.transaction() as state:
            state.gate_reservations.append(ended)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        request = replace(ended, attempt='next', at=now, expires=now + 3600, state=ledger.GateLaunchPending())
        owner = ledger.GateWorkerOwner(1, 'fixture', str(staging))
        with book.gate_booking_transaction(self.settings) as transaction:
            booked = transaction.reserve_gate(self.settings, request)
            transaction.gate_owner(request.attempt, owner, now)
            self.assertEqual(transaction.check_launch_booking(self.settings, request.attempt, now), '')
        self.assertIsInstance(booked, ledger.GateReserved)
        assert isinstance(booked, ledger.GateReserved)
        self.assertEqual(book.reserve_gate(self.settings, request),
                         ledger.GateReserved(replace(booked.reservation, owner=owner), created=False))
        self.assertEqual(book.reserve_gate(self.settings, replace(request, attempt=ended.attempt)), ledger.GateAttemptEnded())
        self.assertEqual(book.reserve_gate(self.settings, replace(request, attempt='last')),
                         ledger.GateCapReached('gpu_size_trial_limit_usd'))
        document = ledger.mapping(cast(object, json.loads(book.path.read_text())))
        self.assertEqual(document['revision'], 2)
        self.assertEqual(document['last_booking_number'], 2)
        self.assertEqual([row['attempt'] for row in ledger.rows(document, 'gate_reservations')], [request.attempt])

        with book.gate_launch_transaction(request.attempt, request.region, self.settings, client_token='next-0') as launch:
            self.assertEqual(launch.check_launch_booking(self.settings, request.attempt, now), '')
        self.assertEqual(book.read_open_gate_evidence().gate_reservations[0].client_token, 'next-0')
        book.resolve_gate(request.attempt, ledger.GateRunning('i-next'))
        book.resolve_gate(request.attempt, ledger.GateTerminated(now + 600, 'i-next'), settings_path=self.settings)
        self.assertEqual(book.read_open_gate_evidence().gate_reservations, [])
        self.assertEqual([row.attempt for row in book.read_snapshot().gate_reservations], [ended.attempt, request.attempt])
        document = ledger.mapping(cast(object, json.loads(book.path.read_text())))
        self.assertEqual(ledger.mapping(document['spending_totals'])['trials'], {})
        self.assertNotIn('closed_trials', ledger.mapping(document['spending_totals']))
        restarted = replace(request, attempt='restarted', at=now + 600, expires=now + 4200, usd_per_hour=Decimal('.55'))
        self.assertEqual(book.reserve_gate(self.settings, restarted),
                         ledger.GateCapReached('gpu_size_trial_limit_usd'))

    def test_long_lived_programs_and_aws_starts_do_not_read_every_ended_booking(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        now = self.start + 3600
        trial = ledger.GateTrialBudget('trial', Decimal(1))
        ended = ledger.GateReservation('ended', self.start, now, Decimal('.4'), Decimal(0),
            ledger.GateTerminated(now, 'i-ended'), instance_type='m7a.4xlarge', region='us-east-2',
            mode='gpu-size-trial', trial=trial)
        other = replace(ended, attempt='other', trial=ledger.GateTrialBudget('other', Decimal(1)))
        with self.book.transaction() as state:
            state.gate_reservations.extend((ended, other))
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        request = replace(ended, attempt='open', at=now, expires=now + 3600, usd_per_hour=Decimal('.2'),
                          state=ledger.GateLaunchPending())
        self.assertIsInstance(book.reserve_gate(self.settings, request), ledger.GateReserved)
        full = book.read_snapshot()
        saved = {row.attempt: row for row in full.gate_reservations}
        self.assertEqual(sorted(saved), ['ended', 'open', 'other'])
        refused = AssertionError('a long-lived program or an AWS start read the full past record')
        memory_feed.running_cost_bookings.cache_clear()
        with (mock.patch.object(ledger._GateBookingHistory, 'read', side_effect=refused),  # pyright: ignore[reportPrivateUsage]
              mock.patch.object(ledger.CostLedger, 'launches', side_effect=refused)):
            self.assertEqual(memory_feed.running_cost_bookings(staging, conf.ConfigurationStamp(0, 0, 0, 0)),
                             (saved['open'],))
            self.assertEqual(book.read_open_gate_evidence().gate_reservations, [saved['open']])
            self.assertEqual(book.read_account_evidence().gate_reservations, [])
            for attempt in saved:
                self.assertEqual(cloud_gate_run.saved_booking(book, attempt), saved[attempt])
            self.assertIsNone(cloud_gate_run.saved_booking(book, 'absent'))
            self.assertEqual(book.read_trial_bookings('trial'), (saved['ended'], saved['open']))
            self.assertEqual(book.pending_compute_requests(), ())
            book.deliver_limit_notices(self.settings, now, lambda _event: True)
            self.assertEqual(book.report_launch_rows(0), ())

    def test_a_failed_ledger_read_fails_each_bounded_read(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        now = self.start + 3600
        trial = ledger.GateTrialBudget('trial', Decimal(1))
        ended = ledger.GateReservation('ended', self.start, now, Decimal('.4'), Decimal(0),
            ledger.GateTerminated(now, 'i-ended'), instance_type='m7a.4xlarge', region='us-east-2',
            mode='gpu-size-trial', trial=trial)
        with self.book.transaction() as state:
            state.gate_reservations.append(ended)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        reads: dict[str, Callable[[], object]] = {
            'open bookings': book.read_open_gate_evidence,
            'account': book.read_account_evidence,
            'one booking': lambda: book.read_gate_booking('ended'),
            'saved booking': lambda: cloud_gate_run.saved_booking(book, 'ended'),
            'trial bookings': lambda: book.read_trial_bookings('trial'),
            'compute requests': book.pending_compute_requests,
        }
        history = ledger._GateBookingHistory(staging).path  # pyright: ignore[reportPrivateUsage]
        for damaged in (book.path, history):
            saved = damaged.read_bytes()
            _ = damaged.write_bytes(b'damaged')
            for name, read in reads.items():
                if damaged == history and name in ('open bookings', 'account', 'compute requests'):
                    continue
                with self.subTest(damaged=damaged.name, read=name), self.assertRaises(ledger.LedgerUnavailable):
                    _ = read()
            _ = damaged.write_bytes(saved)
        restored = book.read_gate_booking('ended')
        self.assertEqual(restored.attempt if restored is not None else None, 'ended')
        memory_feed.running_cost_bookings.cache_clear()
        _ = book.path.write_bytes(b'damaged')
        with self.assertRaises(ledger.LedgerUnavailable):
            _ = memory_feed.running_cost_bookings(staging, conf.ConfigurationStamp(0, 0, 0, 1))

    def test_active_trial_cap_counts_ended_bookings_after_resume_and_close(self) -> None:
        self.inventory(self.start)
        self.observe(self.start, 'terminated')
        now = self.start + 3600
        trial = ledger.GateTrialBudget('trial', Decimal(1))
        ended = ledger.GateReservation('ended', self.start, now, Decimal('.4'), Decimal(0),
            ledger.GateTerminated(now, 'i-ended'), instance_type='m7a.4xlarge', region='us-east-2',
            mode='gpu-size-trial', trial=trial)
        with self.book.transaction() as state:
            state.gate_reservations.append(ended)
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        book = ledger.CostLedger(staging)
        request = replace(ended, attempt='resumed', at=now, expires=now + 3600, usd_per_hour=Decimal('.2'),
                          state=ledger.GateLaunchPending())
        self.assertIsInstance(book.reserve_gate(self.settings, request), ledger.GateReserved)
        second = replace(request, attempt='second')
        above_cap = replace(request, attempt='above-cap', usd_per_hour=Decimal('.5'))
        self.assertIsInstance(book.reserve_gate(self.settings, second), ledger.GateReserved)
        self.assertEqual(book.reserve_gate(self.settings, above_cap), ledger.GateCapReached('gpu_size_trial_limit_usd'))

        book.resolve_gate(request.attempt, ledger.GateRunning('i-resumed'))
        book.resolve_gate(request.attempt, ledger.GateTerminated(now + 1800, 'i-resumed'), settings_path=self.settings)
        above_cap = replace(above_cap, at=now + 1800, expires=now + 5400, usd_per_hour=Decimal('.35'))
        reader = ledger.GateSpendingReader(staging)
        self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, above_cap),
                         'gpu_size_trial_limit_usd')

    def test_compact_start_keeps_shared_costs_and_fits_ten_open_bookings(self) -> None:
        self.inventory(self.start, '744')
        self.observe(self.start, 'terminated')
        self.text_setting('accounting_zone', 'UTC')
        self.costs({'daily_limit_usd': '24.5', 'monthly_limit_usd': '1000'})
        now = self.start + 7200
        request = ledger.GateReservation('next', now, now + 3600, Decimal(1), Decimal(0),
                                         instance_type='m7a.4xlarge', region='us-east-2')
        with self.book.transaction() as state:
            state.gate_reservations.extend(replace(request, attempt=f'pending-{index}', usd_per_hour=Decimal(0))
                                           for index in range(10))
            state.gate_reservations.extend(replace(request, attempt=f'ended-{index}', at=self.start, expires=now,
                state=ledger.GateTerminated(now, f'i-{index}'), usd_per_hour=Decimal(0), mode='gpu-size-trial',
                trial=ledger.GateTrialBudget(f'trial-{index}', Decimal(1))) for index in range(400))
        expected = self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, request)
        self.assertEqual(expected, 'daily_limit')
        staging = self.root / 'staging'
        self.book.stage_gate_start(staging, self.settings, now)
        self.assertLessEqual((staging / self.book.path.name).stat().st_size, 32 * 1024)
        document = ledger.mapping(cast(object, json.loads((staging / self.book.path.name).read_text())))
        self.assertEqual(ledger.mapping(document['spending_totals'])['trials'], {})
        self.assertNotIn('closed_spending', document)
        reader = ledger.GateSpendingReader(staging)
        with mock.patch.object(sqlite3, 'connect', side_effect=AssertionError('the open read used history')):
            snapshot = reader.read_snapshot()
        self.assertEqual(len(snapshot.evidence.gate_reservations), 10)
        self.assertEqual(reader.gate_booking_refusal(snapshot, self.settings, request), expected)

    def test_price_refresh_uses_the_configured_interval_across_restart(self) -> None:
        calls: list[int] = []

        def prices(now: int) -> tuple[ledger.PriceSample, ...]:
            calls.append(now)
            return (ledger.PriceSample(now, Decimal("0.25"), "fake price history"),)

        self.assertTrue(self.book.refresh_prices(self.settings, self.start, prices))
        self.book = ledger.CostLedger(self.state)
        self.assertFalse(self.book.refresh_prices(self.settings, self.start + 3599, prices))
        self.assertTrue(self.book.refresh_prices(self.settings, self.start + 3600, prices))
        self.assertEqual(calls, [self.start, self.start + 3600])
        self.replace("price_refresh_seconds", "60")
        self.assertTrue(self.book.refresh_prices(self.settings, self.start + 3660, prices))

    def test_day_and_month_boundaries_use_the_accounting_zone(self) -> None:
        self.text_setting("accounting_zone", "America/Los_Angeles")
        start = instant("2026-02-01T07:30:00+00:00")
        self.running(start)
        self.observe(start + 3600, "stopped")
        total = self.estimate(start + 3600)
        self.assertEqual(total.daily.day, "2026-02-01")
        self.assertEqual(total.monthly.month, "2026-02")
        self.assertEqual(total.daily.usd, Decimal("0.5"))
        self.assertEqual(total.monthly.usd, Decimal("0.5"))
        earlier = [r.usd for r in total.intervals if r.kind == "instance" and r.start == start]
        self.assertEqual(earlier, [Decimal("0.5")])

    def test_daylight_saving_day_uses_elapsed_seconds_without_duplicate_charges(self) -> None:
        self.text_setting("accounting_zone", "America/New_York")
        start = instant("2026-03-08T00:00:00-05:00")
        self.running(start)
        end = instant("2026-03-08T23:00:00-04:00")
        self.observe(end, "stopped")
        total = self.estimate(end)
        self.assertEqual(total.daily.usd, Decimal("22"))
        self.assertEqual(sum(r.end - r.start for r in total.intervals if r.kind == "instance"), 22 * 3600)

    def test_exact_daily_limit_refuses_every_entry_with_live_evidence(self) -> None:
        self.running(self.start)
        now = self.start + 20 * 3600
        self.observe(now, "stopped")
        for purpose in ("deployment", "start", "admission"):
            with self.subTest(purpose=purpose):
                result = self.guard(now, purpose)
                self.assertIsInstance(result, ledger.SpendingRefused)
                self.assertEqual(result.at, now)
                self.assertEqual(result.evidence.purpose, purpose)
                self.assertEqual({r.key: r.origin for r in result.evidence.limits},
                                 {"daily_limit_usd": "live", "monthly_limit_usd": "live"})
                if isinstance(result, ledger.SpendingRefused):
                    self.assertEqual(result.reason, "daily_limit")
                    self.assertEqual(result.action, "drain")
        self.assertEqual(len(self.notices), 1)

    def test_exact_monthly_limit_refuses_when_the_daily_limit_has_capacity(self) -> None:
        self.replace("monthly_limit_usd", "5")
        self.running(self.start)
        self.observe(self.start + 5 * 3600, "stopped")
        for purpose in ("deployment", "start", "admission"):
            with self.subTest(purpose=purpose):
                result = self.guard(self.start + 5 * 3600, purpose)
                self.assertIsInstance(result, ledger.SpendingRefused)
                if isinstance(result, ledger.SpendingRefused):
                    self.assertEqual(result.reason, "monthly_limit")

    def write_complete_bill_fixture(self, reading: ledger.ChargeRead, name: str = '') -> None:
        directory = self.state / 'charges'
        directory.mkdir(exist_ok=True)
        path = directory / (name or reading.day + '.json')
        _ = path.write_text(json.dumps(ledger.charge_record(reading)))

    def test_guard_matches_the_old_path_without_a_complete_day(self) -> None:
        self.replace('observation_max_age_seconds', '345600')
        start = self.start
        end = start + 86400
        now = end + 2 * 86400
        self.running(end - 4 * 3600)
        self.observe(end, 'stopped')
        bill = ledger.ChargeRead('2026-01-15', now, start, end, Decimal(2), Decimal(0), Decimal(0))
        settings = config.read_settings(self.settings)
        for cause, saved, name in (
                ('no file', bill, ''),
                ('bad name', bill, 'wrong.json'),
                ('bad label', replace(bill, day='2026-01-14'), '2026-01-15.json'),
                ('bad bounds', replace(bill, period_start=start + 1), '2026-01-15.json'),
                ('future read', replace(bill, at=now + 1), '2026-01-15.json'),
                ('damaged read', bill, '2026-01-15.json'),
                ('one read', replace(bill, day='2026-01-17', period_start=now - 86400, period_end=now),
                 '2026-01-17.json'),
                ('subcent amount', replace(bill, actual_usd=Decimal('.006')), '2026-01-15.json'),
                ('not an account bill', replace(bill, account_bill=False), '2026-01-15.json')):
            with self.subTest(cause=cause):
                path = self.state / 'charges' / name
                if name:
                    self.write_complete_bill_fixture(saved, name)
                    if cause == 'damaged read':
                        record = ledger.charge_record(saved)
                        record['at'] = 'invalid'
                        _ = path.write_text(json.dumps(record))
                with mock.patch.object(self.book, 'read_complete_day_amounts', return_value=()):
                    old = self.book.placement_spending_preview(self.book.read_snapshot(), self.settings, now)
                self.assertEqual(self.book.read_complete_day_amounts(settings, now), ())
                actual = self.book.placement_spending_preview(self.book.read_snapshot(), self.settings, now)
                self.assertEqual(actual, old)
                if name:
                    path.unlink()

    def test_complete_bill_replaces_the_estimate_with_the_newest_amount(self) -> None:
        self.costs({'observation_max_age_seconds': '345600', 'monthly_limit_usd': '5'})
        start = self.start
        end = start + 86400
        now = end + 2 * 86400 + 3600
        self.running(end - 4 * 3600)
        self.observe(end, 'stopped')
        for amount, at, outcome in (('6', now - 3600, ledger.SpendingRefused),
                                    ('3', now - 1800, ledger.SpendingAllowed),
                                    ('2', now, ledger.SpendingAllowed)):
            with self.subTest(amount=amount):
                bill = ledger.ChargeRead('2026-01-15', at, start, end, Decimal(amount), Decimal(0), Decimal(0))
                self.write_complete_bill_fixture(bill)
                decision = self.guard(now)
                self.assertIsInstance(decision, outcome)
                costs = decision.evidence.costs
                assert isinstance(costs, ledger.CostEstimate)
                self.assertEqual(costs.monthly.usd, Decimal(amount))
                self.assertEqual(costs.daily.usd, Decimal(0))

    def test_complete_bill_rejects_a_duplicate_timestamp(self) -> None:
        start = self.start
        end = start + 86400
        now = end + 2 * 86400
        day = '2026-01-15'
        bill = ledger.ChargeRead(day, now, start, end, Decimal('.50'), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        settings = config.read_settings(self.settings)
        self.assertEqual(self.book.read_complete_day_amounts(settings, now),
                         (ledger.CompleteDayAmount(start, end, Decimal('.50')),))
        path = self.state / 'charges' / (day + '.json')
        _ = path.write_text(path.read_text().replace('{', '{"at": "invalid", ', 1))
        self.assertEqual(self.book.read_bills(), (bill,))
        self.assertEqual(self.book.read_complete_day_amounts(settings, now), ())

    def test_complete_bill_keeps_pending_gate_compute(self) -> None:
        self.replace('observation_max_age_seconds', '345600')
        start = self.start
        end = start + 86400
        now = end + 2 * 86400
        self.inventory(start)
        self.observe(start, 'stopped')
        pending = ledger.GateReservation('pending', end - 2 * 3600, now, Decimal('.02'), Decimal(0),
                                         region='us-east-2')
        self.assertIsInstance(self.book.reserve_gate(self.settings, pending), ledger.GateReserved)
        self.write_complete_bill_fixture(ledger.ChargeRead(
            '2026-01-15', now, start, end, Decimal('.50'), Decimal(0), Decimal(0)))
        evidence = self.guard(now).evidence
        costs = evidence.costs
        assert isinstance(costs, ledger.CostEstimate)
        # Base 740aae528 keeps the open gate charge in the monthly total.
        self.assertEqual((costs.daily.usd, costs.monthly.usd), (Decimal(0), Decimal('1.50')))
        self.assertEqual((evidence.reserved_daily_fixed_usd, evidence.reserved_monthly_fixed_usd),
                         (Decimal(0), Decimal(0)))

    def test_complete_bill_keeps_open_allowance_and_query_fees(self) -> None:
        self.costs({'observation_max_age_seconds': '345600', 'cost_explorer_read_usd': '.01'})
        start = self.start
        end = start + 86400
        now = end + 2 * 86400
        self.inventory(start)
        self.observe(start, 'stopped')
        with self.book.transaction() as state:
            state.cost_explorer_request_fees.extend(
                ledger.CostExplorerRequestFee(at, Decimal('.01')) for at in range(start, now, 86400))
        opened = ledger.GateReservation('open', start, now + 3600, Decimal(0), Decimal(3), region='us-east-2')
        self.assertIsInstance(self.book.reserve_gate(self.settings, opened), ledger.GateReserved)
        bill = ledger.ChargeRead('2026-01-15', now, start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        evidence = self.guard(now).evidence
        costs = evidence.costs
        assert isinstance(costs, ledger.CostEstimate)
        # Base 740aae528 keeps the allowance and the query fees.
        self.assertEqual((costs.daily.usd, costs.monthly.usd), (Decimal(0), Decimal('5.03')))
        self.assertEqual((evidence.reserved_daily_fixed_usd, evidence.reserved_monthly_fixed_usd),
                         (Decimal(0), Decimal(0)))

    def test_spend_days_give_the_card_parts(self) -> None:
        """List 1023: bill machine time by usage type, the bill so far of an unsettled day, and the booked rest."""
        first = instant('2026-01-01T00:00:00+00:00')
        second = first + 86400
        third = second + 86400
        now = third + 3600
        self.running(first)
        self.observe(first + 4 * 3600, 'stopped')
        self.observe(second, 'running')
        self.observe(second + 3 * 3600, 'stopped')
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation(
                'open', third, third + 3 * 3600, Decimal(1), Decimal(0), ledger.GateRunning('open'), region='us-east-2'))
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-01', now, first, second, Decimal(2), Decimal(0),
            Decimal(0), (ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('1.5')),
                         ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('.5')))))
        self.write_complete_bill_fixture(ledger.ChargeRead('2026-01-02', now, second, third, Decimal(5), Decimal(0),
            Decimal(0), (ledger.UsageTypeCost('USE2-BoxUsage:m7a.8xlarge', Decimal(4)),), provisional=False))

        days = {day.day: day for day in self.book.spend_days(config.read_settings(self.settings), now)}
        billed, unsettled, today = days['2026-01-01'], days['2026-01-02'], days['2026-01-03']
        self.assertEqual((billed.source, billed.parts.machine, billed.bill_so_far), ('AWS bill', Decimal('1.5'), None))
        self.assertNotEqual(unsettled.source, 'AWS bill')
        self.assertEqual(unsettled.bill_so_far, ledger.BillSoFar(Decimal(5), Decimal(4)))
        # The open gate ran one hour of three at 1 USD an hour.
        self.assertEqual((today.parts.machine, today.parts.booked, today.parts.booked_outside),
                         (Decimal(1), Decimal(2), Decimal(0)))

    def test_a_damaged_charge_file_makes_spending_unavailable(self) -> None:
        start = self.start
        now = start + 3600
        self.running(start)
        directory = self.state / 'charges'
        directory.mkdir()
        _ = (directory / '2026-01-15.json').write_text('{')

        self.assertIsInstance(self.guard(now), ledger.SpendingUnavailable)

    def test_bill_counts_when_its_day_leaves_the_lookback_at_utc_midnight(self) -> None:
        self.replace('cost_explorer_lookback_days', '2')
        self.replace('cost_explorer_watch_days', '2')
        self.replace('observation_max_age_seconds', '345600')
        start = self.start
        end = start + 86400
        midnight = end + 2 * 86400
        self.running(end - 4 * 3600)
        self.observe(end, 'stopped')
        self.write_complete_bill_fixture(ledger.ChargeRead(
            '2026-01-15', end, start, end, Decimal(2), Decimal(0), Decimal(0)))
        for now, day, monthly in ((midnight - 1, '2026-01-17', '4'), (midnight, '2026-01-18', '2')):
            with self.subTest(day=day):
                costs = self.guard(now).evidence.costs
                assert isinstance(costs, ledger.CostEstimate)
                self.assertEqual(costs.daily, ledger.DailyTotal(day, Decimal(0)))
                self.assertEqual(costs.monthly, ledger.MonthlyTotal('2026-01', Decimal(monthly)))

    def test_complete_bill_leaves_the_month_total_at_rollover(self) -> None:
        self.replace('observation_max_age_seconds', '345600')
        start = instant('2026-01-28T00:00:00+00:00')
        end = start + 86400
        month_start = instant('2026-02-01T00:00:00+00:00')
        self.running(end - 4 * 3600)
        self.observe(end, 'stopped')
        self.write_complete_bill_fixture(ledger.ChargeRead(
            '2026-01-28', end + 2 * 86400, start, end, Decimal(2), Decimal(0), Decimal(0)))
        for now, month, total in ((month_start - 1, '2026-01', '2'), (month_start, '2026-02', '0')):
            with self.subTest(month=month):
                costs = self.guard(now).evidence.costs
                assert isinstance(costs, ledger.CostEstimate)
                self.assertEqual(costs.monthly, ledger.MonthlyTotal(month, Decimal(total)))

    def test_eastern_guard_adjusts_only_complete_utc_days_inside_the_month(self) -> None:
        self.text_setting('accounting_zone', 'America/New_York')
        self.replace('observation_max_age_seconds', '518400')
        start = instant('2026-02-01T00:00:00+00:00')
        end = start + 86400
        now = end + 3 * 86400
        self.running(start + 5 * 3600)
        self.observe(start + 9 * 3600, 'stopped')
        self.write_complete_bill_fixture(ledger.ChargeRead(
            '2026-02-01', now, start, end, Decimal(9), Decimal(0), Decimal(0)))
        costs = self.guard(now).evidence.costs
        assert isinstance(costs, ledger.CostEstimate)
        self.assertEqual(costs.monthly, ledger.MonthlyTotal('2026-02', Decimal(4)))
        self.write_complete_bill_fixture(ledger.ChargeRead(
            '2026-02-02', now, end, end + 86400, Decimal(2), Decimal(0), Decimal(0)))
        costs = self.guard(now).evidence.costs
        assert isinstance(costs, ledger.CostEstimate)
        self.assertEqual(costs.monthly, ledger.MonthlyTotal('2026-02', Decimal(6)))
        self.assertEqual(costs.daily.usd, Decimal(0))

    def test_account_reservation_adjusts_a_complete_day_and_keeps_the_open_allowance(self) -> None:
        self.costs({'observation_max_age_seconds': '345600', 'monthly_limit_usd': '6'})
        start = self.start
        end = start + 86400
        now = end + 2 * 86400
        self.inventory(start)
        self.observe(start, 'stopped')
        request = ledger.GateReservation('open', start, now + 3600, Decimal(0), Decimal(3), region='us-east-2')
        self.assertIsInstance(self.book.reserve_gate(self.settings, request), ledger.GateReserved)
        reading = ledger.ChargeRead('2026-01-15', now, start, end, Decimal(2), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(2)),))
        self.write_complete_bill_fixture(reading)
        self.write_complete_bill_fixture(replace(reading, actual_usd=Decimal(9), usage_types=(
            ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal(9)),)), 'previous.json')
        proposed = ledger.GateReservation('next', now, now + 60, Decimal(0), Decimal(0), region='us-east-2')
        with mock.patch.object(self.book, 'read_complete_day_amounts', return_value=()):
            self.assertEqual(self.book.reserve_gate(self.settings, proposed), ledger.GateCapReached('monthly_limit'))
        self.replace('monthly_limit_usd', '5')
        self.assertEqual(self.book.reserve_gate(self.settings, proposed), ledger.GateCapReached('monthly_limit'))
        self.replace('monthly_limit_usd', '6')
        reader = ledger.GateSpendingReader(self.state)
        for at, expected in ((now - 1, 'monthly_limit'), (now, '')):
            with self.subTest(at=at):
                offered = replace(proposed, at=at)
                self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, offered),
                                 expected)
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), expected)
        self.assertIsInstance(self.book.reserve_gate(self.settings, proposed), ledger.GateReserved)

    def test_bill_settles_after_configured_equal_reads_and_a_change_restores_the_estimate(self) -> None:
        self.costs({'cost_explorer_unchanged_reads': '3', 'cost_explorer_lookback_days': '7',
                    'cost_explorer_watch_days': '7',
                    'observation_max_age_seconds': '259200', 'monthly_limit_usd': '4',
                    'cost_explorer_interval_seconds': '3600'})
        start = self.start
        end = start + 86400
        self.running(end - 4 * 3600)
        self.observe(end, 'stopped')
        bill = ledger.ChargeRead('2026-01-15', end, start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        settings = config.read_settings(self.settings)
        self.assertEqual(self.book.read_complete_day_amounts(settings, end), ())

        log = io.StringIO()
        path = self.state / 'charges' / (bill.day + '.json')
        for offset, amount, state in ((1, '2', 'estimate'),
                                      (2, '2', 'billed_not_final'),
                                      (3, '3', 'estimate'),
                                      (4, '3', 'estimate'),
                                      (5, '3', 'billed_not_final')):
            at = end + offset * 3600
            with (self.subTest(at=at), redirect_stderr(log),
                  mock.patch.object(ledger, 'send_settled_changes', return_value=True)):
                _ = self.book.refresh_charges(self.settings, at, lambda _start, _end: (
                    replace(bill, at=at, actual_usd=Decimal(amount)),))
                decision = self.guard(at)
                self.assertIsInstance(decision, ledger.SpendingRefused if state == 'estimate'
                                      else ledger.SpendingAllowed)
        self.assertEqual(log.getvalue().splitlines(), [
            'aws_target: 2026-01-15 UTC bill no longer settled: USD 2 changed to USD 3',
        ])
        document = ledger.mapping(cast(object, json.loads(path.read_text())))
        self.assertEqual(document['amount_reads'], [
            {'at': end + offset * 3600, 'actual_usd': amount}
            for offset, amount in enumerate(('2', '2', '2', '3', '3', '3'))
        ])

    def test_bill_history_keeps_earlier_full_day_reads(self) -> None:
        self.costs({'cost_explorer_lookback_days': '2', 'cost_explorer_watch_days': '2',
                    'cost_explorer_interval_seconds': '1'})
        start = self.start
        end = start + 86400
        bill = ledger.ChargeRead('2026-01-15', end, start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(replace(bill, at=end - 1, period_end=end - 1))
        settings = config.read_settings(self.settings)
        path = self.state / 'charges' / (bill.day + '.json')
        for offset in range(4):
            now = end + offset
            with self.subTest(at=now):
                _ = self.book.refresh_charges(self.settings, now, lambda _start, _end: (replace(bill, at=now),))
                expected = (ledger.CompleteDayAmount(start, end, Decimal(2)),) if offset else ()
                self.assertEqual(self.book.read_complete_day_amounts(settings, now), expected)
        document = ledger.mapping(cast(object, json.loads(path.read_text())))
        self.assertEqual(document['amount_reads'], [
            {'at': end + offset, 'actual_usd': '2'} for offset in range(4)
        ])

    def test_late_charge_read_keeps_the_newest_fields_and_same_time_counts_once(self) -> None:
        self.replace('cost_explorer_lookback_days', '2')
        self.replace('cost_explorer_watch_days', '2')
        start = self.start
        end = start + 86400
        bill = ledger.ChargeRead('2026-01-15', end + 86400, start, end, Decimal(7), Decimal(3), Decimal(1),
            (ledger.UsageTypeCost('storage', Decimal(7)),), False)
        self.inventory(start)
        self.observe(start, 'stopped')
        self.write_complete_bill_fixture(bill)
        self.assertEqual(self.book.refresh_charges(self.settings, end, lambda _start, _end: (
            replace(bill, actual_usd=Decimal(6), provisional=True),)), bill)
        fetch = mock.Mock(return_value=(replace(bill, actual_usd=Decimal(8), provisional=True),))
        _ = self.book.refresh_charges(self.settings, end, fetch)
        fetch.assert_called_once()
        reconciliation, = self.book.read_snapshot().reconciliations
        self.assertEqual(reconciliation.usd, Decimal(7))

        path = self.state / 'charges' / (bill.day + '.json')
        record = ledger.charge_record(bill)
        record['amount_reads'] = [{'at': end, 'actual_usd': '6'}, {'at': bill.at, 'actual_usd': '7'}]
        self.assertEqual(cast(object, json.loads(path.read_text())), record)
        self.assertEqual(self.book.read_bills(), (bill,))

    def test_invalid_late_refresh_cannot_shorten_a_valid_charge_day(self) -> None:
        self.replace('cost_explorer_lookback_days', '2')
        self.replace('cost_explorer_watch_days', '2')
        start = self.start
        end = start + 86400
        latest = ledger.ChargeRead('2026-01-15', end + 2, start, end, Decimal(7), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(latest)
        path = self.state / 'charges' / (latest.day + '.json')
        original = path.read_bytes()
        fetch = mock.Mock(return_value=(replace(latest, period_end=end - 1, actual_usd=Decimal(3)),))
        with self.assertRaisesRegex(ledger.LedgerUnavailable, 'invalid completed account charge'):
            _ = self.book.refresh_charges(self.settings, end + 1, fetch)
        fetch.assert_called_once()
        self.assertEqual(path.read_bytes(), original)

    def test_equal_read_count_requires_the_refresh_interval(self) -> None:
        self.costs({'cost_explorer_lookback_days': '7', 'cost_explorer_watch_days': '7',
                    'cost_explorer_interval_seconds': '60'})
        start = self.start
        end = start + 86400
        bill = ledger.ChargeRead('2026-01-15', end + 1, start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        path = self.state / 'charges' / (bill.day + '.json')
        record = ledger.charge_record(bill)
        record['amount_reads'] = [
            {'at': end - 60, 'actual_usd': '2'},
            {'at': end, 'actual_usd': '2'},
            {'at': end + 1, 'actual_usd': '2'},
        ]
        _ = path.write_text(json.dumps(record))
        settings = config.read_settings(self.settings)
        self.assertEqual(self.book.read_complete_day_amounts(settings, end + 1), ())

        at = end + 61
        _ = self.book.refresh_charges(self.settings, at, lambda _start, _end: (bill,))
        self.assertEqual(self.book.read_complete_day_amounts(settings, at), (
            ledger.CompleteDayAmount(start, end, Decimal(2)),
        ))

    def test_a_failed_charge_read_keeps_the_last_good_bill_and_counts_its_fee(self) -> None:
        """List 947: a failed read keeps the last good bill; List 950: only the hourly refresh pays for a read."""
        self.costs({'cost_explorer_lookback_days': '1', 'cost_explorer_watch_days': '1',
                    'cost_explorer_interval_seconds': '60'})
        self.replace('price_refresh_seconds', '180')
        start = self.start
        end = start + 86400
        self.inventory(start)
        self.observe(start, 'stopped')
        bill = ledger.ChargeRead('2026-01-15', end + 1, start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        at = end + 61
        failing = mock.Mock(side_effect=ledger.ChargeReadError('Unit: expected nonempty text', Decimal('0.01')))
        notice = self.enterContext(mock.patch.object(ledger, 'send_read_failure_notice', return_value=True))
        with self.assertRaises(ledger.ChargeReadError):
            _ = self.book.refresh_charges(self.settings, at, failing)
        notice.assert_not_called()
        failure = ledger.ChargeReadFailure(at, 'Unit: expected nonempty text', Decimal('0.01'))
        self.assertEqual(self.book.read_snapshot().charge_read_failures, [failure])
        costs = ledger.costs_from_evidence(self.book.read_snapshot(), config.read_settings(self.settings), at + 1)
        self.assertIn(ledger.ChargedInterval(at, at, Decimal('0.01'), 'failed Cost Explorer read', 'explorer'),
                      costs.intervals)

        # A gate start uses the saved bill and makes no paid read.
        self.assertEqual(self.book.saved_charges(self.settings), bill)
        failing.assert_called_once()

        # The hourly refresh reads again when it is due.
        good = mock.Mock(return_value=(bill,))
        _ = self.book.refresh_charges(self.settings, at + 180, good)
        _ = self.book.refresh_charges(self.settings, at + 300, good)
        self.assertEqual(good.call_count, 2)
        self.assertEqual(self.book.read_snapshot().charge_read_failures, [failure])

    def test_cost_explorer_reads_stop_at_the_daily_limit_and_send_one_notice(self) -> None:
        """List 947: each read in a UTC day counts, good or failed; a read past the limit is refused."""
        self.costs({'cost_explorer_lookback_days': '1', 'cost_explorer_watch_days': '1',
                    'cost_explorer_interval_seconds': '60', 'paid_calls.cost_explorer.daily_limit': '3'})
        self.replace('price_refresh_seconds', '5')
        start = self.start
        end = start + 86400
        self.inventory(start)
        self.observe(start, 'stopped')
        bill = ledger.ChargeRead('2026-01-15', end + 1, start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        at = end + 61
        self.assertLess(at + 15, at - at % 86400 + 86400)
        failing = mock.Mock(side_effect=ledger.ChargeReadError('Unit: expected nonempty text', Decimal('0.01')))
        _ = self.enterContext(mock.patch.object(ledger, 'send_read_failure_notice', return_value=True))
        with mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as notice:
            for offset in (0, 5, 10):
                with self.assertRaises(ledger.ChargeReadError):
                    _ = self.book.refresh_charges(self.settings, at + offset, failing)
            self.assertEqual(self.book.refresh_charges(self.settings, at + 15, failing), bill)
        self.assertEqual(failing.call_count, 3)
        notice.assert_called_once_with(config.read_settings(self.settings), at + 10, 3, bill)
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at, at + 5, at + 10])

        # A new UTC day counts from zero.
        tomorrow = at - at % 86400 + 86400
        good = mock.Mock(return_value=(bill,))
        _ = self.book.refresh_charges(self.settings, tomorrow, good)
        good.assert_called_once()
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [tomorrow])

    def test_cost_explorer_reserves_each_page_and_discards_an_incomplete_bill(self) -> None:
        self.costs({'cost_explorer_lookback_days': '1', 'cost_explorer_watch_days': '1',
                    'cost_explorer_read_usd': '0.01'})
        at = self.start + 86460
        for cap, tokens in ((3, ['', 'second', 'third']), (2, ['', 'second'])):
            with self.subTest(cap=cap):
                self.costs({'paid_calls.cost_explorer.daily_limit': str(cap)})
                previous = self.book.read_bills()
                sent: list[str] = []

                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    token = arguments[arguments.index('--next-page-token') + 1] if '--next-page-token' in arguments else ''
                    sent.append(token)
                    self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at] * len(sent))
                    reply = account_reply(arguments, '1')
                    if token != 'third':
                        reply['NextPageToken'] = 'second' if not token else 'third'
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

                account = aws_target.AccountRefresh(self.settings, self.state, clock=lambda: at)
                api = aws_target.AwsCli('fixture', 'us-east-2', 5, execute)
                with (mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as limit,
                      mock.patch.object(ledger, 'send_read_failure_notice', return_value=True)):
                    if cap == 3:
                        result = account.refresh_charges(api, at)
                        assert isinstance(result, ledger.ChargeRead)
                        self.assertEqual((result.actual_usd, result.query_usd), (Decimal(3), Decimal('0.03')))
                        probe = mock.Mock()
                        with self.assertRaises(ledger.CostExplorerDailyLimit):
                            self.book.probe_charges(self.settings, lambda: at + 1, probe)
                        probe.assert_not_called()
                    else:
                        with self.assertRaisesRegex(ledger.ChargeReadError, 'daily read limit'):
                            _ = account.refresh_charges(api, at)
                        self.assertEqual(self.book.read_bills(), previous)
                        failure, = self.book.read_snapshot().charge_read_failures
                        self.assertEqual(failure.query_usd, Decimal('0.02'))
                limit.assert_called_once()
                self.assertEqual(sent, tokens)
                self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at] * len(tokens))
                at += 86400

    def test_refresh_uses_the_request_clock_at_utc_midnight(self) -> None:
        self.costs({'paid_calls.cost_explorer.daily_limit': '1', 'cost_explorer_watch_days': '1',
                    'cost_explorer_lookback_days': '1'})
        midnight = self.start + 86400
        now = midnight - 0.25
        elapsed = 0.0
        requests: list[int] = []

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal now, elapsed
            requests.extend(self.book.read_snapshot().cost_explorer_reads)
            now += 0.5
            elapsed += 0.5
            return subprocess.CompletedProcess(arguments, 0, json.dumps({
                **account_reply(arguments), 'NextPageToken': str(len(requests)),
            }), '')

        account = aws_target.AccountRefresh(self.settings, self.state, clock=lambda: now)
        api = aws_target.AwsCli('fixture', 'us-east-2', 5, execute)
        with (mock.patch.object(time, 'monotonic', side_effect=lambda: elapsed),
              mock.patch.object(ledger, 'send_read_limit_notice', return_value=True),
              mock.patch.object(ledger, 'send_read_failure_notice', return_value=True),
              self.assertRaisesRegex(ledger.ChargeReadError, 'daily read limit')):
            _ = account.refresh_charges(api, int(now))
        self.assertEqual(requests, [midnight - 1, midnight])
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [midnight])

    def test_cost_explorer_charges_each_page_on_its_request_day(self) -> None:
        self.costs({'cost_explorer_watch_days': '1', 'cost_explorer_lookback_days': '1',
                    'cost_explorer_read_usd': '0.01', 'cost_explorer_interval_seconds': '86400'})
        midnight = self.start + 2 * 86400
        settings = config.read_settings(self.settings)
        for source in ('refresh', 'probe'):
            with self.subTest(source=source):
                book = ledger.CostLedger(self.state / source)
                inventory_at = midnight - 2 * 86400 + 120
                book.record_inventory(ledger.ResourceInventory(inventory_at, (), 'fixture', builder_removed=True))
                book.observe(ledger.InstanceObservation(inventory_at, 'stopped', 'fixture'))
                now = midnight - 1

                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    nonlocal now
                    reply = account_reply(arguments)
                    if '--next-page-token' not in arguments:
                        reply['NextPageToken'] = 'next'
                        now = midnight
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

                api = aws_target.AwsCli('fixture', 'us-east-2', 5, execute)
                if source == 'refresh':
                    account = aws_target.AccountRefresh(self.settings, book.directory, clock=lambda: now)
                    _ = account.refresh_charges(api, now)
                else:
                    book.probe_charges(self.settings, lambda: now,
                        lambda start, end, at, fee: aws_target.fetch_account_charges(api, start, end, at, fee))
                costs = ledger.costs_from_evidence(book.read_snapshot(), settings, midnight + 1, current_window=False)
                fees = [row for row in costs.intervals if row.kind == 'explorer' and row.usd]
                self.assertEqual([ledger.period_cost(fees, day, day + 86400)
                                  for day in (midnight - 86400, midnight)], [Decimal('0.01'), Decimal('0.01')])

    def test_interrupted_cost_explorer_retry_keeps_both_request_fees(self) -> None:
        self.costs({'cost_explorer_read_usd': '0.01'})
        at = self.start + 60
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        execute = mock.Mock(side_effect=[
            subprocess.CompletedProcess[str]([], 255, '',
                'An error occurred (InternalError) when calling the GetCostAndUsage operation: try again'),
            SystemExit(2),
        ])
        account = aws_target.AccountRefresh(self.settings, self.state, clock=lambda: at)
        api = aws_target.AwsCli('fixture', 'us-east-2', 5, execute)

        with self.assertRaises(SystemExit):
            _ = account.refresh_charges(api, at)

        saved = ledger.CostLedger(self.state).read_snapshot()
        self.assertEqual(saved.cost_explorer_reads, [at, at])
        self.assertEqual(saved.cost_explorer_request_fees, [ledger.CostExplorerRequestFee(at, Decimal('0.01'))] * 2)
        self.assertEqual(saved.charge_read_failures, [])
        costs = ledger.costs_from_evidence(saved, config.read_settings(self.settings), at + 1)
        self.assertEqual(ledger.period_cost([row for row in costs.intervals if row.kind == 'explorer'], self.start, at + 1),
                         Decimal('0.02'))

    def test_invalid_refresh_settings_do_not_reserve_a_request(self) -> None:
        self.costs({'paid_calls.cost_explorer.daily_limit': '1', 'cost_explorer_read_usd': '0.01'})
        at = self.start + 60
        self.inventory(self.start)
        execute = mock.Mock()
        account = aws_target.AccountRefresh(self.settings, self.state, clock=lambda: at)
        api = aws_target.AwsCli('fixture', 'us-east-2', 5, execute)

        with (mock.patch.object(aws_target, 'read_settings', side_effect=config.SpendingConfigurationUnavailable(
                  'Invalid request settings', ())),
              mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as alert,
              self.assertRaisesRegex(config.SpendingConfigurationUnavailable, 'Invalid request settings')):
            _ = account.refresh_charges(api, at)

        execute.assert_not_called()
        alert.assert_not_called()
        saved = self.book.read_snapshot()
        self.assertEqual(saved.cost_explorer_reads, [])
        self.assertEqual(saved.cost_explorer_request_fees, [])

    def test_failed_reservation_sync_releases_the_slot_and_fee_before_launch(self) -> None:
        self.costs({'paid_calls.cost_explorer.daily_limit': '1', 'cost_explorer_read_usd': '0.01'})
        at = self.start + 60
        sync_folder = atomic_file.sync_folder
        for source in ('refresh', 'probe'):
            with self.subTest(source=source):
                book = ledger.CostLedger(self.state / source)
                execute = mock.Mock(return_value=subprocess.CompletedProcess[str]([], 0, '', ''))
                api = aws_target.AwsCli('fixture', 'us-east-2', 5, execute)
                account = aws_target.AccountRefresh(self.settings, book.directory, clock=lambda: at)
                sync_failed = False

                def fail_once(folder: Path) -> None:
                    nonlocal sync_failed
                    if folder == book.directory and not sync_failed:
                        sync_failed = True
                        raise OSError('fixture directory sync failure')
                    sync_folder(folder)

                with (mock.patch.object(atomic_file, 'sync_folder', side_effect=fail_once),
                      mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as notice,
                      self.assertRaisesRegex(AtomicDurabilityUnconfirmed, 'fixture directory sync failure')):
                    if source == 'probe':
                        book.probe_charges(self.settings, lambda: at, lambda start, end, now, fee:
                            aws_target.fetch_account_charges(api, start, end, now, fee))
                    else:
                        _ = account.refresh_charges(api, at)

                execute.assert_not_called()
                notice.assert_not_called()
                saved = book.read_snapshot()
                self.assertEqual(saved.cost_explorer_reads, [])
                self.assertEqual(saved.cost_explorer_request_fees, [])
                self.assertEqual(saved.charge_read_limit_notices, {})
                with mock.patch.object(ledger, 'send_read_limit_notice', return_value=True):
                    book.probe_charges(self.settings, lambda: at + 1, lambda _start, _end, _now, _fee: ())
                self.assertEqual(book.read_snapshot().cost_explorer_reads, [at + 1])

    def test_the_read_limit_notice_names_the_count_the_limit_and_the_last_good_read(self) -> None:
        settings = config.read_settings(self.settings)
        bill = ledger.ChargeRead('2026-01-15', 1768500000, 1768435200, 1768521600, Decimal(2), Decimal(0), Decimal(0))
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: ok', '')
        with mock.patch('scripts.aws_target.ledger.subprocess.run', return_value=sent) as run, \
                mock.patch('scripts.lib.user_zone.user_zone', return_value=ZoneInfo('America/New_York')):
            self.assertTrue(ledger.send_read_limit_notice(settings, 1768521600 + 60, 24, bill))
        argv = cast(list[str], run.call_args.args[0])
        self.assertEqual(argv[argv.index('--to') + 1], f'staff:{COST_HOLDER.id}')
        self.assertEqual(argv[argv.index('--key') + 1], 'aws-paid-calls-limit:2026-01-16')
        self.assertIn('--once-per-key', argv)
        self.assertNotIn('--repeat-minutes', argv)
        expected = ('AWS paid calls: get-cost-and-usage made 24 calls today (UTC), at the limit of 24. '
                    + 'Later calls today are refused; gate starts use the costs read at 13:00 EST.')
        self.assertEqual(argv[argv.index('--text') + 1], expected)

    def test_an_interrupted_cap_notice_retries_on_a_tick_without_a_paid_read(self) -> None:
        self.costs({'paid_calls.cost_explorer.daily_limit': '1'})
        at = self.start + 60
        pending = {self.start: ledger.ChargeReadLimitPending(at, 1)}
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: ok\n', '')
        sends: list[list[str]] = []

        def read(_start: int, _end: int) -> tuple[ledger.ChargeRead, ...]:
            self.assertEqual(self.book.read_snapshot().charge_read_limit_notices, pending)
            return ()

        fetch = mock.Mock(side_effect=read)

        def send_notice(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            with (self.state / 'cost-ledger.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.book.read_snapshot().charge_read_limit_notices, pending)
            self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at])
            sends.append(argv)
            if len(sends) == 1:
                raise SystemExit(45)
            return sent

        with self.book.transaction() as state:
            self.assertEqual(state.charge_read_limit_notices, {})
        with (mock.patch.object(subprocess, 'run', side_effect=send_notice),
              mock.patch.object(switch, 'allowed', return_value=True)):
            with self.assertRaises(SystemExit) as stopped:
                _ = self.book.refresh_charges(self.settings, at, fetch)
            self.assertEqual(stopped.exception.code, 45)
            self.assertEqual(self.book.read_snapshot().charge_read_limit_notices, pending)
            fresh = ledger.CostLedger(self.state)
            _ = fresh.refresh_charges(self.settings, at + 60, fetch)
            self.assertEqual(self.book.read_snapshot().charge_read_limit_notices,
                             {self.start: ledger.ChargeReadNoticeDelivered(at)})
            _ = fresh.refresh_charges(self.settings, at + 120, fetch)
        fetch.assert_called_once()
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[0], sends[1])
        self.assertEqual(sends[1][sends[1].index('--key') + 1], 'aws-paid-calls-limit:2026-01-15')

    def test_a_cap_notice_keeps_its_original_day_across_midnight(self) -> None:
        self.costs({'paid_calls.cost_explorer.daily_limit': '1'})
        at = self.start + 86399
        fetch = mock.Mock(return_value=())
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: ok\n', '')
        with (mock.patch.object(subprocess, 'run', side_effect=[SystemExit(45), sent, sent]) as sender,
              mock.patch.object(switch, 'allowed', return_value=True)):
            with self.assertRaises(SystemExit):
                _ = self.book.refresh_charges(self.settings, at, fetch)
            _ = self.book.refresh_charges(self.settings, at + 1, fetch)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at + 1])
        self.assertEqual(self.book.read_snapshot().charge_read_limit_notices,
                         {self.start: ledger.ChargeReadNoticeDelivered(at),
                          at + 1: ledger.ChargeReadNoticeDelivered(at + 1)})
        commands = [cast(list[str], call.args[0]) for call in sender.call_args_list]
        self.assertEqual([argv[argv.index('--key') + 1] for argv in commands],
                         ['aws-paid-calls-limit:2026-01-15'] * 2 + ['aws-paid-calls-limit:2026-01-16'])
        self.assertIn('on 2026-01-15 UTC', commands[1][commands[1].index('--text') + 1])

    def _scheduled_cost_read(self, book: ledger.CostLedger, at: int,
                             fetch: Callable[[int, int], Sequence[ledger.ChargeRead]]
                             ) -> ledger.ChargeRead | config.MeasurementUnavailable:
        def paid_fetch(start: int, end: int, _at: int, _fee: Decimal) -> Sequence[ledger.ChargeRead]:
            attempts = paid_calls.cost_explorer_attempts.get()
            assert attempts is not None
            attempts.start()
            return fetch(start, end)

        return book.refresh_account_charges(self.settings, at, clock=lambda: at, fetch=paid_fetch)

    def test_the_second_failed_tick_starts_the_cost_notice_outside_the_tick(self) -> None:
        self.replace('price_refresh_seconds', '60')
        at = self.start + 60
        failing = mock.Mock(side_effect=ledger.ChargeReadError('Fixture failure', Decimal(0)))

        def refresh() -> None:
            _ = self._scheduled_cost_read(self.book, at, failing)

        with (mock.patch.object(aws_target.AccountRefresh, 'tick', side_effect=refresh),
              mock.patch.object(aws_target, 'start_cpu_gate_image_check'),
              mock.patch.object(switch, 'allowed', return_value=True),
              mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as start):
            self.assertEqual(aws_target.controller_tick(self.settings, self.state, clock=lambda: at), 1)
            start.assert_not_called()
            at += 60
            self.assertEqual(aws_target.controller_tick(self.settings, self.state, clock=lambda: at), 1)
        start.assert_called_once()
        argv = cast(list[str], start.call_args.args[0])
        self.assertEqual(argv[:6], ['systemd-run', '--user', '--collect', '--no-block', '--quiet', '--'])
        self.assertEqual(argv[-5:], ['deliver-cost-read-notice', '--settings', str(self.settings),
                                    '--directory', str(self.state)])

    def test_failed_reads_send_one_notice_for_each_failure_streak(self) -> None:
        self.costs({'cost_explorer_lookback_days': '1', 'cost_explorer_watch_days': '1',
                    'cost_explorer_interval_seconds': '60'})
        self.replace('price_refresh_seconds', '60')
        end = self.start + 86400
        self.inventory(self.start)
        self.observe(self.start, 'stopped')
        bill = ledger.ChargeRead('2026-01-15', end + 1, self.start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        at = end + 61
        failing = mock.Mock(side_effect=ledger.ChargeReadError('Private fixture diagnostic', Decimal('0.01')))
        good = mock.Mock(return_value=(bill,))
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: ok', '')
        recipient = f'staff:{LIMIT_HOLDER.id}'
        with (mock.patch.object(subprocess, 'run',
                                side_effect=[subprocess.TimeoutExpired('send', 1), sent, sent]) as sender,
              mock.patch.object(switch, 'allowed', return_value=True)):
            for offset, count, delivery_count, status in (
                    (0, 1, 0, ''), (60, 2, 1, 'Pending'), (120, 3, 2, recipient), (180, 4, 2, recipient)):
                book = ledger.CostLedger(self.state)
                with self.assertRaises(ledger.ChargeReadError):
                    _ = self._scheduled_cost_read(book, at + offset, failing)
                if not offset:
                    _ = self._scheduled_cost_read(book, at + 1, good)
                    good.assert_not_called()
                book.deliver_cost_read_notice(self.settings)
                expected = (ledger.ChargeReadNoticeDelivered(at, recipient, count) if status == recipient
                            else ledger.ChargeReadNoticePending(at, count))
                self.assertEqual(book.read_snapshot().charge_read_notice, expected)
                self.assertEqual(sender.call_count, delivery_count)
                alert = active.active(now=at + offset).get(73)
                if status:
                    assert alert is not None
                    self.assertEqual((alert.since, alert.sent_to), (at, status))
                    self.assertNotIn('Private fixture diagnostic', alert.notice)
                else:
                    self.assertIsNone(alert)

            _ = self._scheduled_cost_read(self.book, at + 240, good)
            self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.NoChargeReadNotice())
            self.assertNotIn(73, active.active(now=at + 240))
            for offset in (300, 360):
                with self.assertRaises(ledger.ChargeReadError):
                    _ = self._scheduled_cost_read(self.book, at + offset, failing)
                self.book.deliver_cost_read_notice(self.settings)
            self.assertEqual(active.active(now=at + 360)[73].since, at + 300)
        commands = [cast(list[str], call.args[0]) for call in sender.call_args_list]
        for command in commands:
            self.assertIn('--urgent', command)
            self.assertNotIn('--once-per-key', command)
            self.assertNotIn('--repeat-minutes', command)
        self.assertEqual([cmd[cmd.index('--key') + 1] for cmd in commands],
                         [f'aws-cost-read-failed:{at}'] * 2 + [f'aws-cost-read-failed:{at + 300}'])
        self.assertEqual([failure.at for failure in self.book.read_snapshot().charge_read_failures],
                         [at + offset for offset in (0, 60, 120, 180, 300, 360)])

    def test_cost_read_alert_recovers_from_record_and_clear_errors(self) -> None:
        self.replace('price_refresh_seconds', '1')
        self.replace('cost_explorer_interval_seconds', '1')
        at = self.start + 60
        error = ledger.ChargeReadError('The read failed', Decimal(0))
        fetch = mock.Mock(side_effect=error)
        for when in (at, at + 1):
            with (mock.patch.object(active, 'record', side_effect=OSError('disk full')),
                  self.assertRaises(ledger.ChargeReadError) as raised):
                _ = self._scheduled_cost_read(self.book, when, fetch)
            self.assertIs(raised.exception, error)
        self.assertNotIn(73, active.active(now=at + 1))

        with self.assertRaises(ledger.ChargeReadError):
            _ = self._scheduled_cost_read(self.book, at + 2, fetch)
        self.assertEqual(active.active(now=at + 2)[73].since, at)
        status = self.state / 'cost-read-status.json'
        self.assertIs(ledger.mapping(cast(object, json.loads(status.read_bytes())))['failure_streak'], True)

        with mock.patch.object(active, 'clear', side_effect=OSError('permission denied')):
            _ = self._scheduled_cost_read(self.book, at + 3,
                                          lambda start, end: charge_readings(start, end, Decimal(1), Decimal(0)))
        self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.NoChargeReadNotice())
        self.assertIn(73, active.active(now=at + 3))
        saved_status = ledger.mapping(cast(object, json.loads(status.read_bytes())))
        self.assertIs(saved_status['failure_streak'], False)

        _ = self._scheduled_cost_read(self.book, at + 60,
                                     lambda start, end: charge_readings(start, end, Decimal(1), Decimal(0)))
        self.assertNotIn(73, active.active(now=at + 60))

    def test_interrupted_read_failure_notice_retries_across_accounting_boundaries(self) -> None:
        self.replace('price_refresh_seconds', '1')
        boundaries = ('2026-01-31T00:00:00+00:00', '2026-02-01T00:00:00+00:00')
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: fixture', '')
        failure = mock.Mock(side_effect=ledger.ChargeReadError('Fixture failure', Decimal(0)))
        for boundary in boundaries:
            midnight = instant(boundary)
            for recovered in (False, True):
                with (self.subTest(boundary=boundary, recovered=recovered),
                      mock.patch.object(subprocess, 'run', side_effect=[KeyboardInterrupt, sent]) as sender):
                    book = ledger.CostLedger(self.state / f'{midnight}-{recovered}')
                    for at in (midnight - 2, midnight - 1):
                        with self.assertRaises(ledger.ChargeReadError):
                            _ = self._scheduled_cost_read(book, at, failure)
                    with self.assertRaises(KeyboardInterrupt):
                        book.deliver_cost_read_notice(self.settings)
                    self.assertEqual(book.read_snapshot().charge_read_notice,
                                     ledger.ChargeReadNoticePending(midnight - 2, 2))

                    book = ledger.CostLedger(book.directory)
                    if recovered:
                        _ = self._scheduled_cost_read(book, midnight + 1,
                            lambda start, end: charge_readings(start, end, Decimal(1), Decimal(0)))
                        book.deliver_cost_read_notice(self.settings)
                        sender.assert_called_once()
                        self.assertEqual(book.read_snapshot().charge_read_notice, ledger.NoChargeReadNotice())
                    else:
                        with self.assertRaises(ledger.ChargeReadError):
                            _ = self._scheduled_cost_read(book, midnight + 1, failure)
                        book.deliver_cost_read_notice(self.settings)
                        self.assertEqual(book.read_snapshot().charge_read_notice,
                            ledger.ChargeReadNoticeDelivered(midnight - 2, f'staff:{LIMIT_HOLDER.id}', 3))
                        self.assertEqual(sender.call_count, 2)
                        argv = cast(list[str], sender.call_args.args[0])
                        self.assertEqual(argv[argv.index('--key') + 1], f'aws-cost-read-failed:{midnight - 2}')

    def test_cost_read_alert_names_the_recipient_after_delivery(self) -> None:
        at = self.start + 60
        recipient = f'staff:{LIMIT_HOLDER.id}'
        for allowed, status, output, sent_to in (
                (True, 3, 'FAILED: fixture', 'Pending'),
                (False, 0, 'SENT: fixture', 'Off'),
                (True, 0, 'KEPT: fixture', recipient),
                (True, 0, 'SENT: fixture', recipient)):
            with self.subTest(allowed=allowed, output=output):
                book = ledger.CostLedger(self.state / f'{allowed}-{output.partition(":")[0]}')
                with book.transaction() as state:
                    state.charge_read_failures.append(ledger.ChargeReadFailure(at, 'Fixture', Decimal(0)))
                    state.charge_read_notice = ledger.ChargeReadNoticePending(at, 2)
                result = subprocess.CompletedProcess[str]([], status, output, '')
                with (mock.patch.object(switch, 'allowed', return_value=allowed),
                      mock.patch.object(subprocess, 'run', return_value=result) as sender):
                    book.deliver_cost_read_notice(self.settings)
                self.assertEqual(sender.call_count, int(allowed))
                if allowed and status == 0:
                    self.assertEqual(book.read_snapshot().charge_read_notice,
                                     ledger.ChargeReadNoticeDelivered(at, recipient, 2))
                else:
                    self.assertEqual(book.read_snapshot().charge_read_notice, ledger.ChargeReadNoticePending(at, 2))
                if sent_to != 'Pending':
                    self.assertEqual(active.active(now=at)[73].sent_to, sent_to)
                at += 60

    def test_skipped_cost_read_alert_recovers_the_recipient_without_an_active_record(self) -> None:
        at = self.start + 60
        recipient = f'staff:{COST_HOLDER.id}'
        with self.book.transaction() as state:
            state.charge_read_failures.append(ledger.ChargeReadFailure(at, 'Fixture', Decimal(0)))
            state.charge_read_notice = ledger.ChargeReadNoticePending(at, 2)

        def interrupt_confirmation(path: Path, content: str) -> None:
            if path == self.book.path and '"sent_to"' in content:
                raise SystemExit(124)
            write_text_atomic(path, content)

        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: fixture', '')
        with (mock.patch.object(switch, 'allowed', return_value=True),
              mock.patch.object(subprocess, 'run', return_value=sent),
              mock.patch.object(ledger, 'write_text_atomic', side_effect=interrupt_confirmation),
              mock.patch.object(active, 'record'), self.assertRaises(SystemExit)):
            self.book.deliver_cost_read_notice(self.settings)
        self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.ChargeReadNoticePending(at, 2))
        self.assertNotIn(73, active.active(at))

        self.text_setting('notification_recipient', staff.Duty.AWS_COST_CHANGES)
        skipped = subprocess.CompletedProcess[str]([], 0, 'SKIPPED: fixture', '')
        with (mock.patch.object(switch, 'allowed', return_value=True),
              mock.patch.object(subprocess, 'run', return_value=skipped) as retry):
            self.book.deliver_cost_read_notice(self.settings)
        retry.assert_called_once()
        self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.ChargeReadNoticeDelivered(at, recipient, 2))
        self.assertEqual(active.active(at + 1)[73].sent_to, recipient)

    def test_notice_error_preserves_the_aws_error_and_credential_hold(self) -> None:
        at = self.start + 60
        error = aws_target.AwsUnavailable(
            'An error occurred (InvalidClientTokenId) when calling the GetCostAndUsage operation: key refused')
        fetch = mock.Mock(side_effect=error)

        def refresh() -> None:
            try:
                _ = self.book.refresh_charges(self.settings, at, fetch)
            except Exception as raised:
                self.assertIs(raised, error)
                raise

        with (mock.patch.object(switch, 'allowed', return_value=True),
              mock.patch.object(ledger, 'send_read_failure_notice', side_effect=ValueError('fixture sender error')) as sender):
            self.assertEqual(aws_target.controller_tick(self.settings, self.state,
                             refresh=refresh, clock=lambda: at), 1)
            sender.assert_not_called()
        self.assertEqual(key_refusal.read(self.state), key_refusal.KeyRefused('InvalidClientTokenId', at, False))
        self.assertEqual(self.book.read_snapshot().charge_read_failures,
                         [ledger.ChargeReadFailure(at, str(error), Decimal(0))])
        self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.NoChargeReadNotice())
        partial = ledger.ChargeReadError(str(error), Decimal('0.01'))
        partial.__cause__ = error
        self.assertEqual(aws_target.refused_key_code(partial), 'InvalidClientTokenId')

    def test_account_refresh_saves_the_key_hold_before_either_notice(self) -> None:
        self.costs({'paid_calls.cost_explorer.daily_limit': '1', 'notification_timeout_s': '25',
                    'cost_explorer_read_usd': '0.01'})
        at = self.start + 60
        refusal = aws_target.AwsUnavailable(
            'An error occurred (InvalidClientTokenId) when calling the GetCostAndUsage operation: key refused')
        partial = ledger.ChargeReadError(str(refusal), Decimal('0.01'))
        partial.__cause__ = refusal
        expected = key_refusal.KeyRefused('InvalidClientTokenId', at + 20, False)
        self.replace('account_refresh_timeout_seconds', '45')
        tick_timeout = conf.read(self.settings).whole('account_refresh_timeout_seconds')
        api = aws_target.AwsCli('fixture', 'us-east-2', 30,
                                mock.Mock(return_value=subprocess.CompletedProcess([], 0, '{}', '')))
        cases = ((0, 0, 25, None), (0, 25, 19, None), (2, 25, 17, None), (44, 0, None, None),
                 (0, 25, 19, 'inf'), (0, 25, 19, str(tick_timeout + 10)))
        for startup_seconds, read_seconds, cap_timeout, deadline in cases:
            with self.subTest(startup_seconds=startup_seconds, read_seconds=read_seconds, deadline=deadline):
                directory = self.state / f'{startup_seconds}-{read_seconds}-{deadline}'
                book = ledger.CostLedger(directory)
                account = aws_target.AccountRefresh(self.settings, directory, clock=lambda: at + 20)
                saved_holds: list[key_refusal.KeyRefused | key_refusal.NoKeyRefusal] = []
                elapsed = 0.0

                def failed_read(cli: aws_target.AwsCli, *_args: object) -> Sequence[ledger.ChargeRead]:
                    nonlocal elapsed
                    _ = cli.call('get-cost-and-usage', service='ce')
                    elapsed += read_seconds
                    raise partial

                def send_limit(settings: config.SpendingSettings, *_args: object, **_options: object) -> bool:
                    saved_holds.append(key_refusal.read(directory))
                    self.assertEqual(book.read_snapshot().charge_read_failures,
                                     [ledger.ChargeReadFailure(at, str(refusal), Decimal('0.01'), Decimal('0.01'))])
                    self.assertNotIn(73, active.active(now=at))
                    self.assertEqual(settings.notification_timeout_s, cap_timeout)
                    return True

                def refresh() -> ledger.ChargeRead | config.MeasurementUnavailable:
                    return account.refresh_charges(api, at)

                tick = functools.partial(aws_target.controller_tick, refresh=refresh,
                                         clock=lambda: at)
                ran = False
                tick_statuses: list[int] = []

                def run_tick(arguments: list[str]) -> int:
                    with (mock.patch.object(sys, 'argv', arguments),
                          mock.patch.object(aws_target, 'controller_tick', side_effect=tick)):
                        return aws_target.main()

                def run(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    nonlocal elapsed, ran
                    self.assertEqual(options['timeout'], tick_timeout)
                    ran = True
                    elapsed += startup_seconds
                    status = run_tick(arguments[1:])
                    tick_statuses.append(status)
                    return subprocess.CompletedProcess(arguments, status)

                def run_case() -> int:
                    if deadline is not None:
                        return run_tick(['aws_target.py', 'tick', '--settings', str(self.settings),
                                         '--directory', str(directory),
                                         '--tick-deadline', deadline])
                    self.assertEqual(aws_target.serve(self.settings, directory, run=run, pause=lambda _: None,
                                                     keep_running=lambda: not ran, code_version=lambda: 'fixture'), 0)
                    status, = tick_statuses
                    return status

                with (mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(directory)}),
                      mock.patch.object(aws_target, 'monotonic', side_effect=lambda: elapsed),
                      mock.patch.object(aws_target, 'fetch_account_charges', side_effect=failed_read) as fetch,
                      mock.patch.object(ledger, 'send_read_failure_notice') as failure,
                      mock.patch.object(ledger, 'send_read_limit_notice', side_effect=send_limit) as limit):
                    if cap_timeout is None:
                        with book.transaction() as state:
                            state.cost_explorer_reads.append(at - 86400)
                        self.assertEqual(run_case(), 0)
                        fetch.assert_not_called()
                        failure.assert_not_called()
                        limit.assert_not_called()
                        state = book.read_snapshot()
                        self.assertEqual(state.cost_explorer_reads, [at - 86400])
                        self.assertEqual(state.cost_explorer_request_fees, [])
                        self.assertEqual(state.charge_read_limit_notices, {})
                        self.assertEqual(state.charge_read_failures, [])
                        self.assertNotIn(73, active.active(now=at))
                        continue
                    self.assertEqual(run_case(), 1)
                    self.assertNotIn(73, active.active(now=at))
                fetch.assert_called_once()
                failure.assert_not_called()
                limit.assert_called_once()
                self.assertEqual(saved_holds, [expected])
                self.assertEqual(key_refusal.read(directory), expected)

    def test_a_failed_key_hold_write_preserves_the_aws_error_and_partial_fee(self) -> None:
        self.costs({'cost_explorer_read_usd': '0.01'})
        at = self.start + 60
        code = 'InvalidClientTokenId'
        refusal = aws_target.AwsUnavailable(
            f'An error occurred ({code}) when calling the GetCostAndUsage operation: key refused')
        partial = ledger.ChargeReadError(str(refusal), Decimal('0.01'))
        partial.__cause__ = refusal
        failure = ledger.ChargeReadFailure(at, str(refusal), Decimal('0.01'), Decimal('0.01'))
        account = aws_target.AccountRefresh(self.settings, self.state, clock=lambda: at + 20)
        api = aws_target.AwsCli('fixture', 'us-east-2', 30,
                                mock.Mock(return_value=subprocess.CompletedProcess([], 0, '{}', '')))
        write = key_refusal.write
        expected = key_refusal.KeyRefused(code, at + 20, False)
        writes = 0

        def fail_after_request(api: aws_target.AwsCli, *_arguments: object) -> tuple[ledger.ChargeRead, ...]:
            _ = api.call('get-cost-and-usage', service='ce')
            raise partial

        def write_hold(directory: Path, hold: key_refusal.KeyRefused) -> None:
            nonlocal writes
            writes += 1
            if writes == 1:
                raise OSError('disk full')
            self.assertEqual(self.book.read_snapshot().charge_read_failures, [failure])
            write(directory, hold)

        def refresh() -> None:
            with self.assertRaises(ledger.ChargeReadError) as caught:
                _ = account.refresh_charges(api, at)
            self.assertIs(caught.exception, partial)
            self.assertIs(caught.exception.__cause__, refusal)
            raise caught.exception

        with (mock.patch.object(aws_target, 'fetch_account_charges', side_effect=fail_after_request) as fetch,
              mock.patch.object(ledger, 'send_read_failure_notice', return_value=True),
              mock.patch.object(key_refusal, 'write', side_effect=write_hold) as save,
              redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(aws_target.controller_tick(self.settings, self.state,
                             refresh=refresh, clock=lambda: at + 20), 1)
        fetch.assert_called_once()
        self.assertEqual(save.call_args_list, [mock.call(self.state, expected)] * 2)
        self.assertIn('cannot save the AWS key hold: disk full', stderr.getvalue())
        self.assertEqual(key_refusal.read(self.state), expected)
        self.assertEqual(self.book.read_snapshot().charge_read_failures, [failure])

    def test_queued_cost_read_notice_requires_a_durable_receipt(self) -> None:
        at = self.start + 60
        with self.book.transaction() as state:
            state.charge_read_failures.append(ledger.ChargeReadFailure(at, 'Fixture', Decimal(0)))
            state.charge_read_notice = ledger.ChargeReadNoticePending(at, 2)
        queued = subprocess.CompletedProcess[str]([], 1, 'QUEUED: retained for its session', '')
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: fixture', '')
        with (mock.patch.object(subprocess, 'run', side_effect=[queued, sent]) as sender,
              mock.patch.object(switch, 'allowed', return_value=True)):
            self.book.deliver_cost_read_notice(self.settings)
            self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.ChargeReadNoticePending(at, 2))
            self.book.deliver_cost_read_notice(self.settings)
            self.assertEqual(self.book.read_snapshot().charge_read_notice,
                             ledger.ChargeReadNoticeDelivered(at, f'staff:{LIMIT_HOLDER.id}', 2))
            self.book.deliver_cost_read_notice(self.settings)
        self.assertEqual(sender.call_count, 2)
        for call in sender.call_args_list:
            argv = cast(list[str], call.args[0])
            self.assertIn('--urgent', argv)
            self.assertNotIn('--once-per-key', argv)
            self.assertNotIn('--repeat-minutes', argv)
            self.assertEqual(argv[argv.index('--key') + 1], f'aws-cost-read-failed:{at}')

    def test_a_legacy_expired_cost_read_notice_retries_and_reaches_delivered(self) -> None:
        self.replace('price_refresh_seconds', '60')
        at = self.start + 60
        with self.book.transaction() as state:
            state.charge_read_failures.append(ledger.ChargeReadFailure(at, 'First failure', Decimal(0)))
        document = ledger.mapping(cast(object, json.loads(self.book.path.read_text())))
        document['charge_read_notice'] = {'at': at, 'delivery': 'expired'}
        write_text_atomic(self.book.path, json.dumps(document))
        self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.ChargeReadNoticePending(at))
        failure = ledger.ChargeReadError('New failure', Decimal(0))
        fetch = mock.Mock(side_effect=failure)
        recipient = f'staff:{LIMIT_HOLDER.id}'
        with (mock.patch.object(ledger, 'send_read_failure_notice', return_value=recipient) as sender,
              mock.patch.object(switch, 'allowed', return_value=True)):
            with self.assertRaises(ledger.ChargeReadError):
                _ = self._scheduled_cost_read(self.book, at + 60, fetch)
            self.book.deliver_cost_read_notice(self.settings)
            sender.assert_not_called()
            with self.assertRaises(ledger.ChargeReadError):
                _ = self._scheduled_cost_read(self.book, at + 120, fetch)
            self.book.deliver_cost_read_notice(self.settings)
        sender.assert_called_once_with(self.settings, at)
        self.assertEqual(self.book.read_snapshot().charge_read_notice, ledger.ChargeReadNoticeDelivered(at, recipient, 2))

    def test_setup_read_and_both_cost_notices_release_the_ledger_lock(self) -> None:
        self.costs({'paid_calls.cost_explorer.daily_limit': '1'})
        at = self.start + 60
        failure = ledger.ChargeReadError('Probe failed', Decimal('0.01'))
        notice_checks: list[bool] = []

        def check_lock() -> None:
            with (self.state / 'cost-ledger.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def fetch(_start: int, _end: int, _at: int, _fee: Decimal) -> Sequence[ledger.ChargeRead]:
            check_lock()
            self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at])
            raise failure

        def send_notice(*_args: object, **_options: object) -> bool:
            check_lock()
            self.inventory(at + len(notice_checks))
            notice_checks.append(True)
            return True

        with (mock.patch.object(ledger, 'send_read_failure_notice') as failed,
              mock.patch.object(ledger, 'send_read_limit_notice', side_effect=send_notice) as limit,
              self.assertRaises(ledger.ChargeReadError) as raised):
            self.book.probe_charges(self.settings, lambda: at, fetch)
        self.assertIs(raised.exception, failure)
        failed.assert_not_called()
        limit.assert_called_once()
        state = self.book.read_snapshot()
        self.assertEqual(state.charge_read_notice, ledger.NoChargeReadNotice())
        self.assertEqual(state.charge_read_limit_notices, {self.start: ledger.ChargeReadNoticeDelivered(at)})
        self.assertEqual([row.at for row in state.inventories], [at])

    def test_the_read_failure_notice_goes_to_the_configured_recipient_without_aws_ids(self) -> None:
        recipient = f'staff:{LIMIT_HOLDER.id}'
        at = self.start + 60
        with self.book.transaction() as state:
            state.charge_read_failures.append(ledger.ChargeReadFailure(
                at, 'AccessDenied: arn:aws:iam::123456789012:user/reader is not authorized.', Decimal(0)))
            state.charge_read_notice = ledger.ChargeReadNoticePending(at, 2)
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: ok', '')
        with (mock.patch('scripts.aws_target.ledger.subprocess.run', return_value=sent) as run,
              mock.patch.object(switch, 'allowed', return_value=True)):
            self.book.deliver_cost_read_notice(self.settings)
        argv = cast(list[str], run.call_args.args[0])
        self.assertEqual(argv[argv.index('--to') + 1], recipient)
        self.assertEqual(argv[argv.index('--key') + 1], f'aws-cost-read-failed:{at}')
        self.assertIn('--urgent', argv)
        self.assertNotIn('--once-per-key', argv)
        self.assertNotIn('--repeat-minutes', argv)
        expected = ('Two consecutive AWS cost reads failed. Switch AWS off now. '
                    'Check the aws-target.service journal.')
        self.assertEqual(argv[argv.index('--text') + 1], expected)

    def record_cost_read(self, at: int) -> ledger.ChargeRead:
        end = at - at % 86400
        day = end - 86400
        bill = ledger.ChargeRead(datetime.fromtimestamp(day, UTC).date().isoformat(), at, day, end,
                                 Decimal(2), Decimal(0), Decimal(0))
        self.assertEqual(self.book.refresh_charges(self.settings, at, lambda _start, _end: (bill,)), bill)
        return bill

    def test_overdue_read_notice_uses_the_latest_attempt_and_keeps_the_last_good_time(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        self.replace('price_refresh_seconds', '60')
        self.replace('account_refresh_interval_seconds', '45')
        good = instant('2026-01-15T18:00:00+00:00')
        failed = instant('2026-01-15T18:01:22+00:00')
        with self.book.transaction() as state:
            state.charge_read_failures.append(ledger.ChargeReadFailure(good - 60, 'fixture', Decimal(0)))
        _ = self.record_cost_read(good)

        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: ok', '')
        with mock.patch.object(subprocess, 'run', return_value=sent) as run, \
                mock.patch.object(send, 'STATE', self.root / 'message'), \
                mock.patch.dict(os.environ, {'USER_ZONE': 'America/New_York'}):
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, good + 149))
            run.assert_not_called()
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, good + 150))
            first = cast(list[str], run.call_args.args[0])
            self.assertEqual(first[first.index('--key') + 1], f'aws-cost-read-overdue:{good}')

            with (mock.patch.object(ledger, 'send_read_failure_notice', return_value=True),
                  self.assertRaises(ledger.ChargeReadError)):
                fetch = mock.Mock(side_effect=ledger.ChargeReadError('Fixture failure', Decimal(0)))
                _ = self.book.refresh_charges(self.settings, failed, fetch)
            saved = self.book.path.read_bytes()
            run.reset_mock()
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, failed + 149))
            run.assert_not_called()
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, failed + 150))
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, failed + 210))
        self.assertEqual(run.call_count, 2)
        for invocation in run.call_args_list:
            argv = cast(list[str], invocation.args[0])
            self.assertEqual(argv[argv.index('--to') + 1], f'staff:{LIMIT_HOLDER.id}')
            self.assertEqual(argv[argv.index('--key') + 1], f'aws-cost-read-overdue:{failed}')
            self.assertIn('--once-per-key', argv)
            self.assertNotIn('--repeat-minutes', argv)
            self.assertEqual(argv[argv.index('--text') + 1],
                'AWS costs were not read since 13:01 EST. A read was due by 13:03 EST. '
                + 'Gate starts use the costs read at 13:00 EST. Check that aws-target.service runs.')
        self.assertEqual(self.book.path.read_bytes(), saved)

    def test_overdue_read_notice_respects_the_aws_switch_daily_limit_and_key_hold(self) -> None:
        self.replace('account_refresh_interval_seconds', '5')
        self.costs({'cost_explorer_interval_seconds': '60', 'paid_calls.cost_explorer.daily_limit': '2'})
        now = self.start + 600
        _ = self.record_cost_read(self.start - 1)

        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: ok', '')
        with mock.patch.object(subprocess, 'run', return_value=sent) as run, \
                mock.patch.object(send, 'STATE', self.root / 'message'), \
                mock.patch.dict(os.environ, {'USER_ZONE': 'UTC'}):
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now))
            run.assert_called_once()
            run.reset_mock()

            _ = (self.root / 'alerts.conf').write_text('off=74\n')
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now))
            run.assert_not_called()
            (self.root / 'alerts.conf').unlink()

            self.configure_targets('enabled.claude-aws=off\nenabled.hana-gpu=off\n')
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, now))
            self.configure_targets('enabled.claude-aws=on\n')

            key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', self.start + 1, off_seen=False))
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, now))
            key_refusal.clear(self.state)

            with mock.patch.object(ledger, 'send_read_limit_notice', return_value=True):
                self.book.probe_charges(self.settings, lambda: self.start, lambda _start, _end, _at, _fee: ())
                self.book.probe_charges(self.settings, lambda: self.start + 1, lambda _start, _end, _at, _fee: ())
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, now))
            run.assert_not_called()
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, self.start + 86400))
            run.assert_called_once()

    def test_overdue_read_notice_sends_after_day_and_month_boundaries(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        self.replace('account_refresh_interval_seconds', '5')
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: fixture', '')
        for boundary in ('2026-01-31T00:00:00+00:00', '2026-02-01T00:00:00+00:00'):
            midnight = instant(boundary)
            at = midnight - 60
            _ = self.record_cost_read(at)
            with (self.subTest(boundary=boundary), mock.patch.object(send, 'STATE', self.root / 'message'),
                  mock.patch.object(subprocess, 'run', return_value=sent) as sender):
                self.assertFalse(self.book.check_cost_read_overdue(self.settings, midnight - 1))
                sender.assert_not_called()
                self.assertTrue(self.book.check_cost_read_overdue(self.settings, midnight + 10))
                sender.assert_called_once()
                argv = cast(list[str], sender.call_args.args[0])
                self.assertEqual(argv[argv.index('--key') + 1], f'aws-cost-read-overdue:{at}')

    def test_interrupted_overdue_read_notice_retries_after_day_and_month_boundaries(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        self.replace('account_refresh_interval_seconds', '5')
        sent = subprocess.CompletedProcess[str]([], 0, 'SENT: fixture', '')
        for boundary in ('2026-01-31T00:00:00+00:00', '2026-02-01T00:00:00+00:00'):
            midnight = instant(boundary)
            at = midnight - 120
            _ = self.record_cost_read(at)
            with (self.subTest(boundary=boundary), mock.patch.object(send, 'STATE', self.root / 'message'),
                  mock.patch.object(subprocess, 'run', side_effect=[KeyboardInterrupt, sent]) as sender):
                with self.assertRaises(KeyboardInterrupt):
                    _ = self.book.check_cost_read_overdue(self.settings, midnight - 1)
                book = ledger.CostLedger(self.state)
                self.assertTrue(book.check_cost_read_overdue(self.settings, midnight + 1))
                commands = [cast(list[str], call.args[0]) for call in sender.call_args_list]
                keys = [argv[argv.index('--key') + 1] for argv in commands]
                self.assertEqual(keys, [f'aws-cost-read-overdue:{at}'] * 2)

    def test_overdue_watch_observes_grace_during_an_interrupted_refresh(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        self.replace('account_refresh_interval_seconds', '5')
        now = self.start + 60
        good = self.start - 1
        _ = self.record_cost_read(good)

        def interrupted_fetch(*_period: int) -> Sequence[ledger.ChargeRead]:
            self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [now])
            self.assertFalse(ledger.CostLedger(self.state).check_cost_read_overdue(self.settings, now + 8))
            notice.assert_not_called()
            raise SystemExit(1)

        with (mock.patch.object(send, 'STATE', self.root / 'message'),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as notice):
            with self.assertRaises(SystemExit):
                _ = self.book.refresh_charges(self.settings, now, interrupted_fetch)
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now + 20))
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1], f'aws-cost-read-overdue:{good}')

    def test_refresh_publishes_the_cost_read_status_under_the_ledger_lock(self) -> None:
        self.replace('price_refresh_seconds', '60')
        self.costs({'cost_explorer_lookback_days': '1', 'cost_explorer_interval_seconds': '60'})
        status = self.state / 'cost-read-status.json'
        rename = os.replace
        publications: list[dict[str, object]] = []

        def replace_file(source: Path, target: Path) -> None:
            if target == status:
                self.assertEqual(source.parent, status.parent)
                self.assertNotEqual(source, status)
                for name in ('cost-ledger.lock', 'cost-refresh.lock'):
                    with (self.state / name).open('a') as lock, self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                saved = ledger.mapping(cast(object, json.loads(source.read_bytes())))
                evidence = self.book.read_snapshot()
                self.assertEqual(saved['last_attempt_at'], evidence.last_cost_read_at())
                self.assertEqual(saved['last_success_at'], evidence.charge_refresh_at)
                publications.append(saved)
            rename(source, target)

        failure = mock.Mock(side_effect=ledger.ChargeReadError('Fixture failure', Decimal('.01')))
        with (mock.patch.object(os, 'replace', side_effect=replace_file),
              mock.patch.object(ledger, 'send_read_failure_notice', return_value=True)):
            with self.assertRaises(ledger.ChargeReadError):
                _ = self._scheduled_cost_read(self.book, self.start, failure)
            self.assertEqual(json.loads(status.read_bytes()), {
                'last_attempt_at': self.start, 'last_success_at': 0, 'failure_streak': True,
                'utc_day_start': self.start, 'reads_in_day': 1,
            })
            good = self.start + 60
            bill = self._scheduled_cost_read(self.book, good,
                                             lambda start, end: charge_readings(start, end, Decimal(1), Decimal(0)))
            self.assertIsInstance(bill, ledger.ChargeRead)
            self.assertEqual(json.loads(status.read_bytes()), {
                'last_attempt_at': good, 'last_success_at': good, 'failure_streak': False,
                'utc_day_start': self.start, 'reads_in_day': 2,
            })
            self.assertEqual(len(publications), 5)
            status.unlink()
            fetch = mock.Mock(side_effect=AssertionError('The saved bill is current'))
            self.assertEqual(self.book.refresh_charges(self.settings, good + 1, fetch), bill)
            fetch.assert_not_called()
            self.assertEqual(publications[5], publications[4])

    def test_overdue_watch_does_not_open_or_stat_the_ledger(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        _ = self.record_cost_read(self.start)
        _ = self.book.path.write_text('invalid ledger')
        original_open = cast(Callable[..., object], Path.open)
        original_stat = Path.stat

        def open_without_ledger(path: Path, *args: object, **kwargs: object) -> object:
            self.assertNotEqual(path, self.book.path)
            return original_open(path, *args, **kwargs)

        def stat_without_ledger(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            self.assertNotEqual(path, self.book.path)
            return original_stat(path, follow_symlinks=follow_symlinks)

        with (mock.patch.object(Path, 'open', autospec=True, side_effect=open_without_ledger),
              mock.patch.object(Path, 'stat', autospec=True, side_effect=stat_without_ledger),
              mock.patch.object(send, 'once_accepted', return_value=False),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as notice):
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, self.start + 600))
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1], f'aws-cost-read-overdue:{self.start}')

    def test_overdue_watch_sends_when_the_status_write_fails(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        _ = self.record_cost_read(self.start)
        now = self.start + 600
        status = self.state / 'cost-read-status.json'
        lock = self.state / 'cost-refresh.lock'
        original_status = status.read_bytes()

        def save_without_status(path: Path, document: str) -> None:
            if path == status:
                raise OSError('fixture status write failed')
            write_text_atomic(path, document)

        with (mock.patch.object(ledger, 'write_text_atomic', side_effect=save_without_status),
              redirect_stderr(io.StringIO()) as errors):
            _ = self.record_cost_read(now)
        modified_at = lock.stat().st_mtime_ns
        os.utime(status, ns=(modified_at, modified_at))
        with (mock.patch.object(self.book, '_read', side_effect=AssertionError('The watch opened the ledger')),
              mock.patch.object(send, 'once_accepted', return_value=False),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as notice):
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now))
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1], f'aws-cost-read-overdue:status:{modified_at}')
        self.assertIn('status is missing or stale', cast(str, notice.call_args.args[2]))
        self.assertIn('cannot save the cost read status: fixture status write failed', errors.getvalue())
        self.assertEqual(status.read_bytes(), original_status)

    def test_overdue_watch_sends_with_the_refresh_lock_held(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        _ = self.record_cost_read(self.start)
        now = self.start + 600

        with ((self.state / 'cost-refresh.lock').open('a') as lock,
              mock.patch.object(send, 'once_accepted', return_value=False),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as notice):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now))
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1], f'aws-cost-read-overdue:{self.start}')

    def test_overdue_watch_sends_with_no_status_or_refresh_lock(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        now = self.start + 600
        status = self.state / 'cost-read-status.json'
        lock = self.state / 'cost-refresh.lock'

        with (mock.patch.object(self.book, '_read', side_effect=AssertionError('The watch opened the ledger')),
              mock.patch.object(send, 'once_accepted', return_value=False),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as notice):
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now))
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1], 'aws-cost-read-overdue:status:0')
        self.assertFalse(status.exists())
        self.assertFalse(lock.exists())

        _ = self.record_cost_read(now)
        self.assertTrue(status.is_file())
        with (mock.patch.object(send, 'once_accepted', return_value=False),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as notice):
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, now))
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now + 600))
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1], f'aws-cost-read-overdue:{now}')

    def test_overdue_watch_leaves_the_refresh_lock_free_for_receipts_and_sends(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        _ = self.record_cost_read(self.start)

        def check_refresh_lock() -> None:
            with (self.state / 'cost-refresh.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def read_receipt(_key: str) -> bool:
            check_refresh_lock()
            return False

        def send_notice(_settings: config.SpendingSettings, _key: str, _text: str, **_options: object) -> bool:
            check_refresh_lock()
            return True

        with (mock.patch.object(send, 'once_accepted', side_effect=read_receipt) as receipt,
              mock.patch.object(ledger, '_send_cost_notice', side_effect=send_notice) as notice):
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, self.start + 600))
        receipt.assert_called_once_with(f'aws-cost-read-overdue:{self.start}')
        notice.assert_called_once()

    def test_overdue_watch_cancels_the_notice_after_a_refresh_during_receipt_lookup(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        _ = self.record_cost_read(self.start)
        now = self.start + 600

        def read_receipt(_key: str) -> bool:
            _ = self.record_cost_read(now)
            return False

        with (mock.patch.object(send, 'once_accepted', side_effect=read_receipt) as receipt,
              mock.patch.object(send, 'STATE', self.root / 'message'),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as notice):
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, now))
        receipt.assert_called_once_with(f'aws-cost-read-overdue:{self.start}')
        notice.assert_not_called()

    def test_overdue_watch_cancels_an_interrupted_notice_after_a_read_succeeds(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        self.replace('account_refresh_interval_seconds', '5')
        midnight = instant('2026-02-01T00:00:00+00:00')
        at = midnight - 120
        _ = self.record_cost_read(at)
        with (mock.patch.object(send, 'STATE', self.root / 'message'),
              mock.patch.object(subprocess, 'run', side_effect=KeyboardInterrupt) as sender,
              self.assertRaises(KeyboardInterrupt)):
            _ = self.book.check_cost_read_overdue(self.settings, midnight - 1)
        sender.assert_called_once()

        configured = duty_alert.configured

        def refresh_before_send(settings: conf.ConfigRead, key: str) -> duty_alert.Recipient:
            _ = self.record_cost_read(midnight + 1)
            return configured(settings, key)

        with (mock.patch.object(send, 'STATE', self.root / 'message'),
              mock.patch.object(duty_alert, 'configured', side_effect=refresh_before_send),
              mock.patch.object(subprocess, 'run') as sender):
            book = ledger.CostLedger(self.state)
            self.assertFalse(book.check_cost_read_overdue(self.settings, midnight + 1))
            self.assertFalse(book.check_cost_read_overdue(self.settings, midnight + 2))
            self.assertTrue(send.once_accepted(f'aws-cost-read-overdue:{at}'))
        sender.assert_not_called()

    def test_overdue_watch_keeps_an_accepted_key_until_the_next_account_refresh(self) -> None:
        self.costs({'cost_explorer_interval_seconds': '60', 'paid_calls.cost_explorer.daily_limit': '3'})
        now = self.start + 600
        good = self.start - 1
        _ = self.record_cost_read(good)
        keys: list[str] = []

        def accept_notice(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            key = argv[argv.index('--key') + 1]
            keys.append(key)
            send.record_once(key)
            if len(keys) == 1:
                return subprocess.CompletedProcess(argv, 1, 'QUEUED: fixture', '')
            return subprocess.CompletedProcess(argv, 0, 'KEPT: fixture', '')

        with (mock.patch.object(send, 'STATE', self.root / 'message'),
              mock.patch.object(subprocess, 'run', side_effect=accept_notice) as run,
              redirect_stderr(io.StringIO()) as errors):
            self.assertTrue(self.book.check_cost_read_overdue(self.settings, now))
            self.book.probe_charges(self.settings, lambda: now + 1, lambda _start, _end, _at, _fee: ())
            self.assertTrue(ledger.CostLedger(self.state).check_cost_read_overdue(self.settings, now + 2))
            run.assert_called_once()

            _ = self.record_cost_read(now + 2)
            self.assertFalse(self.book.check_cost_read_overdue(self.settings, now + 2))
            self.assertTrue(ledger.CostLedger(self.state).check_cost_read_overdue(self.settings, now + 600))
        self.assertEqual(keys, [f'aws-cost-read-overdue:{good}', f'aws-cost-read-overdue:{now + 2}'])
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [now + 1, now + 2])

    def test_a_probe_read_counts_in_the_same_daily_limit(self) -> None:
        """List 947: the gate-setup probe read and the refresh reads share one daily count."""
        self.costs({'cost_explorer_lookback_days': '1', 'cost_explorer_watch_days': '1',
                    'cost_explorer_interval_seconds': '60', 'paid_calls.cost_explorer.daily_limit': '2',
                    'cost_explorer_read_usd': '0.01'})
        start = self.start
        end = start + 86400
        self.inventory(start)
        self.observe(start, 'stopped')
        bill = ledger.ChargeRead('2026-01-15', end + 1, start, end, Decimal(2), Decimal(0), Decimal(0))
        self.write_complete_bill_fixture(bill)
        at = end + 61
        good = mock.Mock(return_value=(bill,))
        with mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as notice:
            _ = self.book.refresh_charges(self.settings, at, good)
            probe = mock.Mock(return_value=())
            self.book.probe_charges(self.settings, lambda: at + 5, probe)
            with self.assertRaises(ledger.CostExplorerDailyLimit):
                self.book.probe_charges(self.settings, lambda: at + 10, probe)
        probe.assert_called_once_with(start, end, at + 5, Decimal('0.01'))
        notice.assert_called_once()
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at, at + 5])

    def test_refresh_makes_no_paid_read_when_the_count_write_fails(self) -> None:
        self.configure('paid_calls.cost_explorer.daily_limit=1')
        with self.book.transaction():
            pass
        fetch = mock.Mock()
        with (mock.patch.object(ledger, 'write_text_atomic', side_effect=OSError('fixture disk is full')),
              mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as notice):
            with self.assertRaisesRegex(OSError, 'fixture disk is full'):
                _ = self.book.refresh_charges(self.settings, self.start, fetch)
        fetch.assert_not_called()
        notice.assert_not_called()
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [])

    def test_probe_makes_no_paid_read_when_the_count_write_fails(self) -> None:
        at = self.start + 60
        fetch = mock.Mock(return_value=())
        with mock.patch.object(ledger, 'write_text_atomic', side_effect=OSError('disk full')) as save:
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.book.probe_charges(self.settings, lambda: at, fetch)
        save.assert_called_once()
        fetch.assert_not_called()
        self.assertFalse(self.book.path.exists())
        self.book.probe_charges(self.settings, lambda: at + 1, fetch)
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at + 1])
        fetch.assert_called_once()

    def test_spending_limit_notice_goes_to_the_configured_duty_holder(self) -> None:
        settings = config.read_settings(self.settings)
        event = ledger.LimitEvent("daily:2026-01-15", self.start, "daily", Decimal(3), Decimal(3),
                                  settings.notification_recipient, settings.notification_timeout_s)
        sent = subprocess.CompletedProcess[str]([], 0, "SENT: ok\n", "")
        with (mock.patch("scripts.aws_target.ledger.subprocess.run", return_value=sent) as sender,
              mock.patch.object(ledger, "record_limit_alert")):
            self.assertTrue(send_limit_event(event))
        command = cast(list[str], sender.call_args.args[0])
        self.assertEqual(command[command.index("--to") + 1], f"staff:{LIMIT_HOLDER.id}")

    def test_bill_settlement_requires_a_positive_whole_live_setting(self) -> None:
        key = 'cost_explorer_unchanged_reads'
        for value in ('0', '-1', '1.5'):
            self.replace(key, value)
            with self.subTest(value=value), self.assertRaisesRegex(config.SpendingConfigurationUnavailable, key):
                _ = config.read_settings(self.settings)
        self.remove(key)
        with self.assertRaisesRegex(config.SpendingConfigurationUnavailable, key):
            _ = config.read_settings(self.settings)

    def test_limit_equality_refuses_and_a_changed_limit_is_read_at_use(self) -> None:
        self.running(self.start)
        now = self.start + 20 * 3600
        self.observe(now, "stopped")
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.replace("daily_limit_usd", "20.01")
        self.assertIsInstance(self.guard(now), ledger.SpendingAllowed)
        self.replace("daily_limit_usd", "20")
        self.replace("monthly_limit_usd", "20")
        result = self.guard(now, "start")
        self.assertIsInstance(result, ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 2)

    def test_missing_and_malformed_live_limits_never_use_committed_permission(self) -> None:
        self.replace("daily_limit_usd", "20")
        self.replace("monthly_limit_usd", "400")
        self.commit_settings()
        self.replace("daily_limit_usd", "10")
        self.running(self.start)
        for key in ("daily_limit_usd", "monthly_limit_usd"):
            for fault in ("missing", "broken", "NaN", "Infinity", "-1"):
                with self.subTest(key=key, fault=fault):
                    if fault == "missing":
                        original = self.settings.read_text()
                        self.remove(key)
                    else:
                        original = self.settings.read_text()
                        self.replace(key, fault)
                    for purpose in ("deployment", "start", "admission"):
                        with redirect_stderr(io.StringIO()):
                            result = self.guard(self.start, purpose)
                        self.assertIsInstance(result, ledger.SpendingUnavailable)
                        if isinstance(result, ledger.SpendingUnavailable):
                            self.assertIn(key, result.reason)
                        self.assertTrue(any(r.key == key and r.origin != "live" for r in result.evidence.limits))
                    _ = self.settings.write_text(original)
        self.assertEqual(self.notices, [])

    def test_corrupted_ledger_preserves_its_evidence_and_refuses_all_entry_points(self) -> None:
        self.running(self.start)
        damaged = self.book.path.read_bytes()[:35] + b"\xff unfinished"
        _ = self.book.path.write_bytes(damaged)
        for purpose in ("deployment", "start", "admission"):
            with self.subTest(purpose=purpose):
                self.assertIsInstance(self.guard(self.start, purpose), ledger.SpendingUnavailable)
                self.assertEqual(self.book.path.read_bytes(), damaged)
        self.assertEqual(self.notices, [])

    def test_failed_decision_write_preserves_evidence_and_sends_no_notice(self) -> None:
        self.running(self.start)
        now = self.start + 20 * 3600
        self.observe(now, "stopped")
        before = self.book.path.read_bytes()
        with mock.patch.object(ledger, "write_text_atomic", side_effect=OSError("fixture disk full")):
            self.assertIsInstance(self.guard(now), ledger.SpendingUnavailable)
        self.assertEqual(self.book.path.read_bytes(), before)
        self.assertEqual(self.notices, [])
        self.book = ledger.CostLedger(self.state)
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)

    def test_limit_event_survives_restart_and_a_later_failed_write(self) -> None:
        self.running(self.start)
        now = self.start + 20 * 3600
        self.observe(now, "stopped")
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        first = self.notices[0]
        self.book = ledger.CostLedger(self.state)
        with mock.patch.object(ledger, "write_text_atomic", side_effect=OSError("fixture disk full")):
            self.assertIsInstance(self.guard(now), ledger.SpendingUnavailable)
        self.book = ledger.CostLedger(self.state)
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual(self.notices, [first])

    def test_scheduled_cost_explorer_reads_are_charged_once(self) -> None:
        self.replace("cost_explorer_read_usd", "0.01")
        self.replace("cost_explorer_interval_seconds", "3600")
        self.inventory(self.start)
        self.observe(self.start, "stopped")
        now = self.start + 7200

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(arguments, 0, json.dumps(account_reply(arguments)), '')

        api = aws_target.AwsCli('fixture', 'us-east-2', 5, execute)
        for at in (self.start, self.start + 3600):
            account = aws_target.AccountRefresh(self.settings, self.state, clock=lambda: at)
            _ = account.refresh_charges(api, at)
        first = self.estimate(now)
        self.book = ledger.CostLedger(self.state)
        self.assertEqual(self.estimate(now), first)
        self.assertEqual(first.monthly.usd, Decimal("0.02"))

        self.observe(self.start + 1, 'terminated')
        account = aws_target.AccountRefresh(self.settings, self.state, clock=lambda: now + 1)
        _ = account.refresh_charges(api, now + 1)
        self.costs({'daily_limit_usd': '.035'})
        prior_day = datetime.fromtimestamp(self.start - 86400, UTC).date().isoformat()
        self.write_complete_bill_fixture(ledger.ChargeRead(prior_day, self.start, self.start - 86400, self.start,
            Decimal('30.85'), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE1-APIRequest', Decimal('30.84'), Decimal(3084), 'Requests'),)))
        reader = ledger.GateSpendingReader(self.state)
        for at, expected in ((now, ''), (now + 1, 'daily_limit')):
            with self.subTest(at=at):
                offered = ledger.GateReservation('preview', at, at + 60, Decimal(0), Decimal(0), region='us-east-2')
                self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, offered),
                                 expected)
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), expected)

    def test_saved_cost_explorer_fees_are_charged_once(self) -> None:
        self.replace("cost_explorer_read_usd", "0.01")
        self.replace("cost_explorer_interval_seconds", "3600")
        self.inventory(self.start)
        self.observe(self.start, "stopped")
        now = self.start + 7200
        with self.book.transaction() as state:
            state.cost_explorer_request_fees.extend(
                ledger.CostExplorerRequestFee(at, Decimal('.01')) for at in (self.start, self.start + 3600))
        first = self.estimate(now)
        self.book = ledger.CostLedger(self.state)
        self.assertEqual(self.estimate(now), first)
        self.assertEqual(first.monthly.usd, Decimal("0.02"))

        self.observe(self.start + 1, 'terminated')
        self.costs({'daily_limit_usd': '.035'})
        prior_day = datetime.fromtimestamp(self.start - 86400, UTC).date().isoformat()
        self.write_complete_bill_fixture(ledger.ChargeRead(prior_day, self.start, self.start - 86400, self.start,
            Decimal('30.85'), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('USE1-APIRequest', Decimal('30.84'), Decimal(3084), 'Requests'),)))
        with self.book.transaction() as state:
            state.cost_explorer_request_fees.append(ledger.CostExplorerRequestFee(now + 1, Decimal('.01')))
        reader = ledger.GateSpendingReader(self.state)
        for at, expected in ((now, ''), (now + 1, 'daily_limit')):
            with self.subTest(at=at):
                offered = ledger.GateReservation('preview', at, at + 60, Decimal(0), Decimal(0), region='us-east-2')
                self.assertEqual(self.book.gate_booking_refusal(self.book.read_snapshot(), self.settings, offered),
                                 expected)
                self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, offered), expected)

    def test_placement_saves_its_notice_during_a_cost_explorer_request(self) -> None:
        self.costs({'daily_limit_usd': '1', 'cost_explorer_lookback_days': '1', 'cost_explorer_interval_seconds': '60'})
        now = self.reach_limit()
        reader = ledger.GateSpendingReader(self.state)
        proposed = ledger.GateReservation('preview', now, now + 60, Decimal(1), Decimal(0),
                                          region='us-east-2')

        def fetch(start: int, end: int) -> tuple[ledger.ChargeRead, ...]:
            with (self.state / 'cost-ledger.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, proposed), 'daily_limit')
            event, = self.book.read_snapshot().events
            self.assertEqual(event.event_id, 'daily:2026-01-15')
            self.assertIs(event.delivery, ledger.DeliveryState.PENDING)
            return charge_readings(start, end, Decimal(1), Decimal('0.01'))

        self.assertIsInstance(self.book.refresh_charges(self.settings, now, fetch), ledger.ChargeRead)
        saved = self.book.read_snapshot()
        self.assertEqual(saved.cost_explorer_reads, [now])
        self.assertEqual([event.event_id for event in saved.events], ['daily:2026-01-15'])
        self.assertEqual([row.query_usd for row in saved.reconciliations], [Decimal('0.01')])

        def send_notice(event: ledger.LimitEvent) -> bool:
            for name in ('cost-ledger.lock', 'cost-refresh.lock'):
                with (self.state / name).open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(event.event_id, 'daily:2026-01-15')
            return True

        fetch_again = mock.Mock()
        with mock.patch.object(ledger, 'send_limit_event', side_effect=send_notice) as notify:
            _ = self.book.refresh_charges(self.settings, now + 1, fetch_again)
        fetch_again.assert_not_called()
        notify.assert_called_once()
        event, = self.book.read_snapshot().events
        self.assertIs(event.delivery, ledger.DeliveryState.DELIVERED)

    def test_account_refresh_defers_the_paid_read_for_a_concurrent_notice(self) -> None:
        at = self.start + 60
        daily = ledger.LimitEvent('daily:2026-01-15', at, 'daily', Decimal(20), Decimal(10), 'builds', 10)
        for case in ('busy lock', 'notice saved after the delivery pass'):
            with self.subTest(case=case):
                directory = self.state / case
                directory.mkdir()
                book = ledger.CostLedger(directory)
                fetch = mock.Mock(return_value=())

                def save_notice_then_read_settings(source: Path | conf.ConfigRead) -> config.SpendingSettings:
                    self.assertTrue(book.save_limit_events((daily,)))
                    return config.read_settings(source)

                if case == 'busy lock':
                    self.assertTrue(book.save_limit_events((daily,)))
                    with (directory / 'cost-notice.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        _ = book.refresh_charges(self.settings, at, fetch)
                else:
                    with mock.patch.object(ledger, 'read_settings', side_effect=save_notice_then_read_settings):
                        _ = book.refresh_charges(self.settings, at, fetch)

                fetch.assert_not_called()
                state = book.read_snapshot()
                self.assertEqual(state.cost_explorer_reads, [])
                self.assertEqual(state.events, [daily])

    def test_account_refresh_reads_on_the_tick_after_spending_notices(self) -> None:
        at = self.start + 60
        daily = ledger.LimitEvent('daily:2026-01-15', at, 'daily', Decimal(20), Decimal(10), 'builds', 10)
        hana = replace(daily, event_id='daily Hana:2026-01-15', period='daily Hana')
        self.assertTrue(self.book.save_limit_events((daily, hana)))
        order: list[str] = []

        def send_spending_notice(event: ledger.LimitEvent) -> bool:
            order.append(event.event_id)
            return event.event_id == daily.event_id

        def fetch(_start: int, _end: int) -> Sequence[ledger.ChargeRead]:
            order.append('paid read')
            raise ledger.ChargeReadError('The read failed', Decimal(0))

        def send_failure_notice(*_args: object, **_kwargs: object) -> bool:
            order.append('read failure notice')
            return True

        with (mock.patch.object(ledger, 'send_limit_event', side_effect=send_spending_notice),
              mock.patch.object(ledger, 'send_read_failure_notice', side_effect=send_failure_notice)):
            _ = self.book.refresh_charges(self.settings, at, fetch)
            self.assertEqual(order, [daily.event_id, hana.event_id])
            self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [])
            with self.assertRaises(ledger.ChargeReadError):
                _ = self.book.refresh_charges(self.settings, at + 1, fetch)
        self.assertEqual(order, [daily.event_id, hana.event_id, 'paid read'])
        self.assertEqual(self.book.read_snapshot().cost_explorer_reads, [at + 1])

    def test_account_refresh_counts_the_read_on_the_utc_day_at_request_time(self) -> None:
        self.costs({'cost_explorer_lookback_days': '1', 'cost_explorer_watch_days': '1',
                    'cost_explorer_read_usd': '.01', 'paid_calls.cost_explorer.daily_limit': '1'})
        _ = (self.root / 'alerts.conf').write_text('off=25\n')
        midnight = self.start + 86400
        rename = os.replace

        def fetch(api: aws_target.AwsCli, start: int, end: int, _at: int,
                  fee: Decimal) -> tuple[ledger.ChargeRead, ...]:
            _ = api.call('get-cost-and-usage', service='ce')
            return charge_readings(start, end, Decimal(1), fee)

        for boundary in ('before count', 'during count write', 'deadline during count write', 'deadline after midnight'):
            with self.subTest(boundary=boundary):
                directory = self.state / boundary
                book = ledger.CostLedger(directory)
                after_midnight = boundary == 'deadline after midnight'
                deadline_during_write = boundary == 'deadline during count write' or after_midnight
                at = midnight + 1 if after_midnight else midnight - 1
                tick_started = False
                expired = False

                def clock() -> float:
                    nonlocal tick_started, at
                    if not tick_started:
                        tick_started = True
                        return at
                    with (directory / 'cost-refresh.lock').open('a') as lock, self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if boundary == 'before count':
                        at = midnight
                    return at

                def replace_file(source: Path, target: Path) -> None:
                    nonlocal at, expired
                    rename(source, target)
                    if target == book.path:
                        if deadline_during_write:
                            expired = True
                        else:
                            at = midnight

                execute = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '{}', ''))
                refresh = aws_target.AccountRefresh(self.settings, directory, clock=clock, execute=execute)
                if deadline_during_write:
                    reads = [midnight - 1] if after_midnight else []
                    fees = [ledger.CostExplorerRequestFee(read, Decimal('.01')) for read in reads]
                    notices = {self.start: ledger.ChargeReadNoticeDelivered(midnight - 1)} if after_midnight else {}
                    if after_midnight:
                        with book.transaction() as state:
                            state.cost_explorer_reads.extend(reads)
                            state.cost_explorer_request_fees.extend(fees)
                            state.charge_read_limit_notices.update(notices)
                    with (mock.patch.object(aws_target, '_account_refresh_seconds_left',
                                            side_effect=lambda: 0.0 if expired else 5.0),
                          mock.patch.object(os, 'replace', side_effect=replace_file)):
                        refresh.tick()
                    execute.assert_not_called()
                    state = ledger.CostLedger(directory).read_snapshot()
                    self.assertEqual(state.cost_explorer_reads, reads)
                    self.assertEqual(state.cost_explorer_request_fees, fees)
                    self.assertEqual(state.charge_read_limit_notices, notices)
                    self.assertEqual(state.charge_read_failures, [])
                    self.assertNotIn(73, active.active(now=at))
                    continue

                with (mock.patch.object(aws_target, 'fetch_account_charges', side_effect=fetch) as request,
                      mock.patch.object(os, 'replace', side_effect=replace_file)):
                    refresh.tick()
                state = book.read_snapshot()
                reservation = midnight if boundary == 'before count' else midnight - 1
                day = reservation - reservation % 86400
                self.assertEqual(state.cost_explorer_reads, [reservation])
                self.assertEqual(state.cost_explorer_request_fees,
                                 [ledger.CostExplorerRequestFee(reservation, Decimal('.01'))])
                self.assertEqual(state.charge_read_limit_notices, {day: ledger.ChargeReadNoticeDelivered(reservation)})
                request.assert_called_once_with(mock.ANY, day - 86400, day, reservation, Decimal('.01'))
                reading, = book.read_bills()
                self.assertEqual(reading.at, reservation)

    def test_repeated_bill_reconciliation_never_reduces_or_duplicates_charges(self) -> None:
        self.running(self.start)
        now = self.start + 3600
        self.observe(now, "stopped")
        reading = ledger.CostReconciliation(now, self.start, now, Decimal("2"), "fake Cost Explorer")
        self.book.reconcile(reading)
        self.book.reconcile(reading)
        self.assertEqual(self.estimate(now).monthly.usd, Decimal("2"))
        self.book.reconcile(ledger.CostReconciliation(now, self.start, now, Decimal("0.5"), "lower late bill"))
        self.assertEqual(self.estimate(now).monthly.usd, Decimal("2"))

    def test_stale_or_future_observations_refuse_new_spending(self) -> None:
        self.running(self.start)
        self.replace("observation_max_age_seconds", "60")
        self.assertIsInstance(self.guard(self.start + 61), ledger.SpendingUnavailable)
        self.assertIsInstance(self.guard(self.start - 1), ledger.SpendingUnavailable)

    def saved_decision(self) -> dict[str, object]:
        document = cast(dict[str, object], json.loads(self.book.path.read_text()))
        return cast(dict[str, object], document["decision"])

    def saved_events(self) -> list[dict[str, object]]:
        document = cast(dict[str, object], json.loads(self.book.path.read_text()))
        return cast(list[dict[str, object]], document["events"])

    def reach_limit(self) -> int:
        self.running(self.start)
        now = self.start + 20 * 3600
        self.observe(now, "stopped")
        return now

    def test_guard_publishes_unavailable_with_recovered_limit_evidence(self) -> None:
        self.commit_settings()
        self.running(self.start)
        self.assertIsInstance(self.guard(self.start), ledger.SpendingAllowed)
        self.replace("daily_limit_usd", "broken")
        self.assertIsInstance(self.guard(self.start + 1), ledger.SpendingUnavailable)
        saved = self.saved_decision()
        self.assertEqual(saved["status"], "unavailable")
        self.assertEqual(saved["at"], self.start + 1)
        self.assertIn("daily_limit_usd", str(saved["reason"]))
        limits = cast(list[dict[str, object]], saved["limits"])
        self.assertEqual(limits[0]["origin"], "recovered")

    def test_guard_publishes_unavailable_when_state_evidence_expires(self) -> None:
        self.running(self.start)
        self.assertIsInstance(self.guard(self.start), ledger.SpendingAllowed)
        self.replace("observation_max_age_seconds", "60")
        self.assertIsInstance(self.guard(self.start + 61), ledger.SpendingUnavailable)
        self.assertEqual(self.saved_decision()["status"], "unavailable")
        self.assertIn("stale", str(self.saved_decision()["reason"]))

    def test_guard_retries_pending_delivery_and_preserves_delivered_state(self) -> None:
        now = self.reach_limit()
        attempts: list[ledger.LimitEvent] = []

        def refused(event: ledger.LimitEvent) -> bool:
            attempts.append(event)
            return False

        self.assertIsInstance(self.book.guard(self.settings, "admission", now, refused, clock=lambda: 0.0),
                              ledger.SpendingRefused)
        self.assertEqual(self.saved_events()[0]["delivery"], "pending")
        self.book = ledger.CostLedger(self.state)
        now += config.read_settings(self.settings).notification_retry_s
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual([event.event_id for event in attempts], [event.event_id for event in self.notices])
        self.assertEqual(self.saved_events()[0]["delivery"], "delivered")
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)

    def test_guard_delivers_an_old_pending_record_with_live_settings(self) -> None:
        now = self.reach_limit()
        original = config.read_settings(self.settings)
        self.assertIsInstance(self.book.guard(self.settings, "admission", now, lambda _event: False),
                              ledger.SpendingRefused)
        saved, = self.saved_events()
        self.assertEqual(saved["delivery"], "pending")
        self.assertEqual(saved["recipient"], original.notification_recipient)
        self.assertEqual(saved["timeout_s"], original.notification_timeout_s)
        self.assertNotIn("expired", saved)

        self.book = ledger.CostLedger(self.state)
        pending, = self.book.read_snapshot().events
        self.assertEqual(pending.delivery, ledger.DeliveryState.PENDING)
        self.text_setting("notification_recipient", "backup-alerts")
        self.replace("notification_timeout_s", "23")
        sends: list[tuple[str, object, str]] = []

        def message(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] == "git":
                return git_only(arguments, **options)
            self.assertEqual(Path(arguments[1]).name, "send.py")
            sends.append((arguments[arguments.index("--to") + 1], options["timeout"],
                          arguments[arguments.index("--text") + 1]))
            return subprocess.CompletedProcess(list(arguments), 0, "SENT: fixture recipient\n", "")

        holder = duty_holder_fixture(staff.Duty.BACKUP_ALERTS, "new-limit-holder")
        with (staff.supplied_snapshot(staff.StaffSnapshot((COST_HOLDER, LIMIT_HOLDER, holder))),
              mock.patch.object(subprocess, "run", side_effect=message)):
            self.assertIsInstance(self.book.guard(self.settings, "admission", pending.retry_after),
                                  ledger.SpendingRefused)

        (recipient, timeout, message_text), = sends
        self.assertEqual((recipient, timeout), (f"staff:{holder.id}", 23))
        self.assertIn("daily limit for 2026-01-15", message_text)
        delivered, = self.saved_events()
        self.assertEqual(delivered["delivery"], "delivered")
        self.assertEqual(delivered["recipient"], saved["recipient"])
        self.assertEqual(delivered["timeout_s"], saved["timeout_s"])
        self.assertNotIn("expired", delivered)

    def test_guard_expires_pending_notices_at_accounting_boundaries(self) -> None:
        self.text_setting("accounting_zone", "America/New_York")
        midnight = instant("2026-01-31T00:00:00-05:00")
        month_ends = instant("2026-02-01T00:00:00-05:00")
        settings = config.read_settings(self.settings)
        daily = ledger.LimitEvent("daily:2026-01-30", midnight - 1, "daily", Decimal(20), Decimal(20),
                                  settings.notification_recipient, settings.notification_timeout_s,
                                  retry_after=month_ends + 1, owner=ledger.DeliveryOwner("interrupted"))
        monthly = replace(daily, event_id="monthly:2026-01", period="monthly")
        with self.book.transaction() as state:
            state.events.extend((daily, monthly))

        notify = mock.Mock(return_value=True)
        expired_daily = replace(daily, delivery=ledger.DeliveryState.EXPIRED, owner=ledger.DeliveryUnowned())
        expired_monthly = replace(monthly, delivery=ledger.DeliveryState.EXPIRED, owner=ledger.DeliveryUnowned())
        for at, expected in ((midnight - 0.25, [daily, monthly]), (midnight, [expired_daily, monthly]),
                             (month_ends - 0.25, [expired_daily, monthly]),
                             (month_ends, [expired_daily, expired_monthly])):
            with self.subTest(at=at):
                _ = ledger.spending_guard(self.settings, self.state, clock=lambda: at, notify=notify)
                self.assertEqual(self.book.read_snapshot().events, expected)
        notify.assert_not_called()
        for saved in self.saved_events():
            self.assertEqual(saved["delivery"], "delivered")
            self.assertIs(saved["expired"], True)
            self.assertEqual(saved["recipient"], settings.notification_recipient)
            self.assertTrue(saved["recipient"])
            for key in ("at", "timeout_s", "retry_after"):
                self.assertIs(type(saved[key]), int)
                self.assertGreaterEqual(cast(int, saved[key]), 0)

    def test_guard_expires_failed_notices_at_accounting_boundaries(self) -> None:
        self.text_setting("accounting_zone", "America/New_York")
        midnight = instant("2026-01-31T00:00:00-05:00")
        month_ends = instant("2026-02-01T00:00:00-05:00")
        settings = config.read_settings(self.settings)
        daily = ledger.LimitEvent("daily:2026-01-30", midnight - 1, "daily", Decimal(20), Decimal(20),
                                  settings.notification_recipient, settings.notification_timeout_s,
                                  retry_after=month_ends + 1)
        monthly = replace(daily, event_id="monthly:2026-01", period="monthly")
        with self.book.transaction() as state:
            state.events.extend((daily, monthly))

        notify = mock.Mock(return_value=True)
        expired_daily = replace(daily, delivery=ledger.DeliveryState.EXPIRED, owner=ledger.DeliveryUnowned())
        expired_monthly = replace(monthly, delivery=ledger.DeliveryState.EXPIRED, owner=ledger.DeliveryUnowned())
        for at, expected in ((midnight - 0.25, [daily, monthly]), (midnight, [expired_daily, monthly]),
                             (month_ends - 0.25, [expired_daily, monthly]),
                             (month_ends, [expired_daily, expired_monthly])):
            with self.subTest(at=at):
                _ = self.book.guard(self.settings, "admission", at, notify, clock=lambda: at)
                self.assertEqual(self.book.read_snapshot().events, expected)
        notify.assert_not_called()
        for saved in self.saved_events():
            self.assertEqual(saved["delivery"], "delivered")
            self.assertIs(saved["expired"], True)
            self.assertEqual(saved["recipient"], settings.notification_recipient)
            self.assertTrue(saved["recipient"])
            for key in ("at", "timeout_s", "retry_after"):
                self.assertIs(type(saved[key]), int)
                self.assertGreaterEqual(cast(int, saved[key]), 0)

    def test_compact_guard_expires_interrupted_notices_at_accounting_boundaries(self) -> None:
        self.text_setting("accounting_zone", "America/New_York")
        midnight = instant("2026-01-31T00:00:00-05:00")
        month_ends = instant("2026-02-01T00:00:00-05:00")
        self.inventory(self.start)
        self.observe(self.start, "terminated")
        settings = config.read_settings(self.settings)
        daily = ledger.LimitEvent("daily:2026-01-30", midnight - 1, "daily", Decimal(20), Decimal(20),
                                  settings.notification_recipient, settings.notification_timeout_s,
                                  retry_after=month_ends + 1, owner=ledger.DeliveryOwner("interrupted"))
        monthly = replace(daily, event_id="monthly:2026-01", period="monthly")
        with self.book.transaction() as state:
            state.events.extend((daily, monthly))
        staging = self.root / "staging"
        self.book.stage_gate_start(staging, self.settings, midnight - 1)
        book = ledger.CostLedger(staging)
        notify = mock.Mock(return_value=True)

        expired_daily = replace(daily, delivery=ledger.DeliveryState.EXPIRED, owner=ledger.DeliveryUnowned())
        expired_monthly = replace(monthly, delivery=ledger.DeliveryState.EXPIRED, owner=ledger.DeliveryUnowned())
        for at, expected in ((midnight - 0.25, [daily, monthly]), (midnight, [expired_daily, monthly]),
                             (month_ends - 0.25, [expired_daily, monthly]),
                             (month_ends, [expired_daily, expired_monthly]),
                             (month_ends + 1, [expired_daily, expired_monthly])):
            with self.subTest(at=at):
                _ = book.guard(self.settings, "admission", at, notify, clock=lambda: at)
                self.assertEqual(book.read_snapshot().events, expected)
        notify.assert_not_called()

    def test_notice_uses_the_accounting_zone_at_lock_acquisition(self) -> None:
        midnight = instant("2026-01-16T00:00:00+00:00")
        self.text_setting("accounting_zone", "UTC")
        original = config.read_settings(self.settings)
        pending = ledger.LimitEvent("daily:2026-01-15", midnight - 60, "daily", Decimal(20), Decimal(20),
                                    original.notification_recipient, original.notification_timeout_s,
                                    retry_after=midnight)
        self.assertTrue(self.book.save_limit_events((pending,)))

        def change_zone_after_read(source: Path | conf.ConfigRead) -> config.SpendingSettings:
            settings = config.read_settings(source)
            if settings.accounting_zone.key == "UTC":
                with (self.state / "cost-ledger.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.text_setting("accounting_zone", "America/New_York")
                    self.text_setting("notification_recipient", staff.Duty.BACKUP_ALERTS)
            return settings

        notify = mock.Mock(return_value=False)
        with mock.patch.object(ledger, "read_settings", side_effect=change_zone_after_read):
            self.book.deliver_limit_notices(self.settings, midnight, notify)

        notify.assert_called_once()
        sent = cast(ledger.LimitEvent, notify.call_args.args[0])
        self.assertEqual(sent.recipient, staff.Duty.BACKUP_ALERTS)
        event, = self.book.read_snapshot().events
        self.assertIs(event.delivery, ledger.DeliveryState.PENDING)
        self.assertIsInstance(event.owner, ledger.DeliveryUnowned)

    def test_notice_reloads_settings_outside_the_ledger_lock_and_bounds_retries(self) -> None:
        self.replace("notification_settings_read_attempts", "2")
        event = ledger.LimitEvent("daily:2026-01-15", self.start, "daily", Decimal(20), Decimal(20),
                                  "fixture-recipient", 10)
        self.assertTrue(self.book.save_limit_events((event,)))
        recipients: list[staff.Duty] = []
        duties = (staff.Duty.BACKUP_ALERTS, staff.Duty.AWS_COST_CHANGES)

        def change_settings_after_read(source: Path | conf.ConfigRead) -> config.SpendingSettings:
            with (self.state / "cost-ledger.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                settings = config.read_settings(source)
                recipients.append(settings.notification_recipient)
                self.text_setting("notification_recipient", duties[len(recipients) - 1])
            return settings

        notify = mock.Mock(return_value=True)
        with mock.patch.object(ledger, "read_settings", side_effect=change_settings_after_read):
            self.book.deliver_limit_notices(self.settings, self.start, notify)

        self.assertEqual(len(recipients), 2)
        self.assertEqual(self.book.read_snapshot().events, [event])
        notify.assert_not_called()
        self.book.deliver_limit_notices(self.settings, self.start, notify)
        notify.assert_called_once()
        sent = cast(ledger.LimitEvent, notify.call_args.args[0])
        self.assertEqual(sent.recipient, duties[-1])

    def test_failed_send_clears_its_owner_if_settings_become_invalid(self) -> None:
        midnight = instant("2026-01-16T00:00:00+00:00")
        self.text_setting("accounting_zone", "UTC")
        settings = config.read_settings(self.settings)
        event = ledger.LimitEvent("daily:2026-01-15", midnight - 1, "daily", Decimal(20), Decimal(20),
                                  settings.notification_recipient, settings.notification_timeout_s)
        self.assertTrue(self.book.save_limit_events((event,)))

        def invalidate_settings(_event: ledger.LimitEvent) -> bool:
            self.replace("daily_limit_usd", "invalid")
            return False

        self.book.deliver_limit_notices(self.settings, midnight - 1, invalidate_settings)

        failed, = self.book.read_snapshot().events
        self.assertIs(failed.delivery, ledger.DeliveryState.PENDING)
        self.assertIsInstance(failed.owner, ledger.DeliveryUnowned)
        self.assertGreaterEqual(failed.retry_after, midnight)
        self.replace("daily_limit_usd", str(settings.daily_limit_usd))
        notify = mock.Mock(return_value=True)
        self.book.deliver_limit_notices(self.settings, failed.retry_after, notify)
        notify.assert_not_called()
        expired, = self.book.read_snapshot().events
        self.assertIs(expired.delivery, ledger.DeliveryState.EXPIRED)

    def test_first_and_interrupted_notices_check_settings_after_claim_write(self) -> None:
        midnight = instant("2026-01-16T00:00:00+00:00")
        self.text_setting("accounting_zone", "UTC")
        settings = config.read_settings(self.settings)
        first = ledger.LimitEvent("daily:2026-01-16", midnight, "daily", Decimal(20), Decimal(20),
                                  settings.notification_recipient, settings.notification_timeout_s)
        interrupted = replace(first, event_id="monthly:2026-01", period="monthly", at=midnight - 1,
                              owner=ledger.DeliveryOwner("fixture-interruption"), retry_after=midnight)
        self.assertTrue(self.book.save_limit_events((first, interrupted)))
        edits: list[str] = []
        duties = (staff.Duty.BACKUP_ALERTS, staff.Duty.AWS_COST_CHANGES)

        def edit_after_claim(path: Path, text: str) -> None:
            write_text_atomic(path, text)
            events = ledger.rows(ledger.mapping(cast(object, json.loads(text))), "events")
            for event in events:
                event_id = cast(str, event["event_id"])
                if event["owner"] in ("", "fixture-interruption") or event_id in edits:
                    continue
                edits.append(event_id)
                self.text_setting("notification_recipient", duties[len(edits) - 1])
                self.replace("notification_timeout_s", str(10 + len(edits)))

        notify = mock.Mock(return_value=True)
        with mock.patch.object(ledger, "write_text_atomic", side_effect=edit_after_claim):
            self.book.deliver_limit_notices(self.settings, midnight, notify)

        self.assertEqual(edits, [first.event_id, interrupted.event_id])
        sent = [cast(ledger.LimitEvent, call.args[0]) for call in notify.call_args_list]
        self.assertEqual([(event.event_id, event.recipient, event.timeout_s) for event in sent],
                         [(first.event_id, duties[0], 11),
                          (interrupted.event_id, duties[1], 12)])
        self.assertEqual([event.delivery for event in self.book.read_snapshot().events],
                         [ledger.DeliveryState.DELIVERED, ledger.DeliveryState.DELIVERED])

    def test_guard_checks_expiry_again_after_saving_the_attempt(self) -> None:
        _ = self.reach_limit()
        midnight = instant("2026-01-16T00:00:00+00:00")
        clock = [midnight - 0.25]
        notify = mock.Mock(return_value=True)

        def save_then_cross_midnight(path: Path, text: str) -> None:
            write_text_atomic(path, text)
            document = ledger.mapping(cast(object, json.loads(text)))
            if any(event["owner"] for event in ledger.rows(document, "events")):
                clock[0] = float(midnight)

        with mock.patch.object(ledger, "write_text_atomic", side_effect=save_then_cross_midnight):
            self.assertIsInstance(self.book.guard(self.settings, "admission", clock[0], notify,
                                                  clock=lambda: clock[0]),
                                  ledger.SpendingRefused)

        notify.assert_not_called()
        event, = self.book.read_snapshot().events
        self.assertIs(event.delivery, ledger.DeliveryState.EXPIRED)
        self.assertIsInstance(event.owner, ledger.DeliveryUnowned)

    def test_guard_retries_delivery_after_notifier_exception(self) -> None:
        now = self.reach_limit()
        with mock.patch.object(self, "notice", side_effect=RuntimeError("fixture delivery failure")):
            self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual(self.saved_events()[0]["delivery"], "pending")
        now += config.read_settings(self.settings).notification_retry_s
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)

    def test_guard_retries_delivery_after_interruption(self) -> None:
        now = self.reach_limit()
        with mock.patch.object(self, "notice", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _ = self.guard(now)
        self.book = ledger.CostLedger(self.state)
        now += config.read_settings(self.settings).notification_retry_s
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)

    def test_interrupted_and_deferred_limit_notices_expire_after_midnight(self) -> None:
        midnight = instant("2026-01-16T00:00:00+00:00")
        self.text_setting("accounting_zone", "UTC")
        settings = config.read_settings(self.settings)
        event = ledger.LimitEvent("daily:2026-01-15", midnight - 1, "daily", Decimal(20), Decimal(20),
                                  settings.notification_recipient, settings.notification_timeout_s)
        for case in ('interrupted', 'too little time'):
            with self.subTest(case=case):
                directory = self.state / case
                book = ledger.CostLedger(directory)
                self.assertTrue(book.save_limit_events((event,)))

                if case == 'interrupted':
                    interrupt = mock.Mock(side_effect=KeyboardInterrupt)
                    with self.assertRaises(KeyboardInterrupt):
                        book.deliver_limit_notices(self.settings, midnight - 1, interrupt)
                    interrupt.assert_called_once()
                    pending, = ledger.CostLedger(directory).read_snapshot().events
                    self.assertIs(pending.delivery, ledger.DeliveryState.PENDING)
                    self.assertIsInstance(pending.owner, ledger.DeliveryOwner)
                    self.assertGreaterEqual(pending.retry_after, midnight)

                notify = mock.Mock(return_value=True)
                if case == 'too little time':
                    fetch = mock.Mock(side_effect=AssertionError('Unexpected Cost Explorer call'))
                    with mock.patch.object(ledger, 'send_limit_event', notify):
                        _ = book.refresh_account_charges(self.settings, midnight - 1, clock=lambda: midnight - 1,
                                                         fetch=fetch, seconds_left=lambda: 0.5)
                        notify.assert_not_called()
                        self.assertEqual(book.read_snapshot().events, [event])
                    fetch.assert_not_called()
                    book.deliver_limit_notices(self.settings, midnight, notify)
                else:
                    pending, = book.read_snapshot().events
                    ledger.CostLedger(directory).deliver_limit_notices(self.settings, pending.retry_after, notify)

                notify.assert_not_called()
                delivered, = book.read_snapshot().events
                self.assertIs(delivered.delivery, ledger.DeliveryState.EXPIRED)
                self.assertIsInstance(delivered.owner, ledger.DeliveryUnowned)

    def test_guard_retries_delivery_after_visible_unconfirmed_publication(self) -> None:
        now = self.reach_limit()
        def unconfirmed(path: Path, text: str) -> None:
            write_text_atomic(path, text)
            raise AtomicDurabilityUnconfirmed("fixture directory sync failure")

        with mock.patch.object(ledger, "write_text_atomic", side_effect=unconfirmed):
            self.assertIsInstance(self.guard(now), ledger.SpendingUnavailable)
        self.assertEqual(self.notices, [])
        self.assertEqual(self.saved_events()[0]["delivery"], "pending")
        self.book = ledger.CostLedger(self.state)
        now += config.read_settings(self.settings).notification_retry_s
        self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)

    def test_guard_sends_notices_without_holding_the_ledger_lock(self) -> None:
        now = self.reach_limit()

        def unlocked_notice(event: ledger.LimitEvent) -> bool:
            with (self.state / "cost-ledger.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.notices.append(event)
                fcntl.flock(lock, fcntl.LOCK_UN)
            return True

        self.assertIsInstance(self.book.guard(self.settings, "admission", now, unlocked_notice), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.saved_events()[0]["delivery"], "delivered")

    def test_concurrent_guards_deliver_a_pending_notice_once(self) -> None:
        now = self.reach_limit()
        entered, release = Event(), Event()
        competing_notices: list[ledger.LimitEvent] = []

        def blocked_notice(event: ledger.LimitEvent) -> bool:
            self.notices.append(event)
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("The test did not release the notifier")
            return True

        def competing_notice(event: ledger.LimitEvent) -> bool:
            competing_notices.append(event)
            return True

        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(self.book.guard, self.settings, "admission", now, blocked_notice)
            try:
                self.assertTrue(entered.wait(timeout=5), "The first guard did not enter the notifier")
                other = ledger.CostLedger(self.state)
                after_deadline = now + config.read_settings(self.settings).notification_retry_s + 1
                self.assertIsInstance(other.guard(self.settings, "start", after_deadline, competing_notice), ledger.SpendingRefused)
                self.assertEqual(competing_notices, [])
                self.assertEqual(self.saved_events()[0]["delivery"], "pending")
            finally:
                release.set()
            self.assertIsInstance(first.result(timeout=5), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.saved_events()[0]["delivery"], "delivered")

    def test_delivery_lock_holder_sends_notices_saved_during_each_send(self) -> None:
        settings = config.read_settings(self.settings)
        events = tuple(ledger.LimitEvent(f'daily:2026-01-{day}', self.start, 'daily', Decimal(2), Decimal(1),
                                         settings.notification_recipient, settings.notification_timeout_s)
                       for day in range(15, 21))
        entered = [Event() for _event in events[1:]]
        release = [Event() for _event in events[1:]]

        def blocked_notice(event: ledger.LimitEvent) -> bool:
            position = len(self.notices)
            self.notices.append(event)
            if position < len(entered):
                entered[position].set()
                return release[position].wait(timeout=5)
            return True

        other = ledger.CostLedger(self.state)
        self.assertTrue(self.book.save_limit_events(events[:1]))
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(self.book.deliver_limit_notices, self.settings, self.start, blocked_notice)
            try:
                for index, event in enumerate(events[1:]):
                    self.assertTrue(entered[index].wait(timeout=5), f'The sender did not reach notice {index + 1}')
                    self.assertTrue(other.save_limit_events((event,)))
                    other.deliver_limit_notices(self.settings, self.start)
                    saved = self.book.read_snapshot().events
                    self.assertEqual(saved[-1], event)
                    self.assertEqual(self.limit_notices, [])
                    release[index].set()
            finally:
                for ready in release:
                    ready.set()
            first.result(timeout=5)

        self.assertEqual([event.event_id for event in self.notices], [event.event_id for event in events])
        self.assertEqual([event.delivery for event in self.book.read_snapshot().events],
                         [ledger.DeliveryState.DELIVERED] * len(events))

    def test_failed_notice_waits_for_its_saved_retry_deadline_across_restart(self) -> None:
        now = self.reach_limit()
        attempts: list[ledger.LimitEvent] = []

        def failed_notice(event: ledger.LimitEvent) -> bool:
            attempts.append(event)
            return False

        self.assertIsInstance(self.book.guard(self.settings, "admission", now, failed_notice, clock=lambda: 0.0),
                              ledger.SpendingRefused)
        event_id = self.saved_events()[0]["event_id"]
        self.book = ledger.CostLedger(self.state)
        self.replace("notification_retry_s", "120")
        for at in (now, now + 59):
            self.assertIsInstance(self.book.guard(self.settings, "start", at, failed_notice), ledger.SpendingRefused)
        self.assertEqual(len(attempts), 1)
        self.assertIsInstance(self.book.guard(self.settings, "admission", now + 60, failed_notice, clock=lambda: 0.0),
                              ledger.SpendingRefused)
        self.assertEqual(len(attempts), 2)
        self.assertEqual([event.event_id for event in attempts], [event_id, event_id])
        self.book = ledger.CostLedger(self.state)
        self.assertIsInstance(self.guard(now + 179), ledger.SpendingRefused)
        self.assertEqual(self.notices, [])
        self.assertIsInstance(self.guard(now + 180), ledger.SpendingRefused)
        self.assertEqual([event.event_id for event in self.notices], [event_id])
        self.assertEqual(self.saved_events()[0]["delivery"], "delivered")

    def test_failed_delivery_state_write_does_not_allow_an_immediate_second_notice(self) -> None:
        now = self.reach_limit()

        def fail_delivery_commit(path: Path, text: str) -> None:
            document = cast(dict[str, object], json.loads(text))
            events = cast(list[dict[str, object]], document["events"])
            if any(event["delivery"] == "delivered" for event in events):
                raise OSError("The ledger disk is full")
            write_text_atomic(path, text)

        with mock.patch.object(ledger, "write_text_atomic", side_effect=fail_delivery_commit):
            self.assertIsInstance(self.guard(now), ledger.SpendingRefused)
        saved = self.saved_events()[0]
        self.book = ledger.CostLedger(self.state)
        with mock.patch.object(ledger, "write_text_atomic", side_effect=OSError("The ledger disk is full")):
            self.assertIsInstance(self.guard(now + 1), ledger.SpendingUnavailable)
        self.assertEqual(self.saved_events()[0], saved)
        self.assertIsInstance(self.guard(now + 59), ledger.SpendingRefused)
        self.assertEqual(len(self.notices), 1)

    def test_failed_delivery_state_write_does_not_strand_a_new_notice(self) -> None:
        settings = config.read_settings(self.settings)
        first = ledger.LimitEvent("daily:2026-01-15", self.start, "daily", Decimal(20), Decimal(10),
                                  settings.notification_recipient, settings.notification_timeout_s)
        second = replace(first, event_id="monthly:2026-01", period="monthly")
        other = ledger.CostLedger(self.state)
        attempted: list[str] = []

        def send(event: ledger.LimitEvent) -> bool:
            attempted.append(event.event_id)
            if event.event_id == first.event_id:
                _ = other.save_limit_events((second,))
                other.deliver_limit_notices(self.settings, self.start)
            return True

        def fail_first_confirmation(path: Path, text: str) -> None:
            document = ledger.mapping(cast(object, json.loads(text)))
            if any(event["event_id"] == first.event_id and event["delivery"] == "delivered"
                   for event in ledger.rows(document, "events")):
                raise OSError("The first confirmation write failed")
            write_text_atomic(path, text)

        with mock.patch.object(ledger, "write_text_atomic", side_effect=fail_first_confirmation):
            self.assertTrue(self.book.save_limit_events((first,)))
            self.book.deliver_limit_notices(self.settings, self.start, send)

        self.assertEqual(self.limit_notices, [])
        self.assertEqual(attempted, [first.event_id, second.event_id])
        saved_first, saved_second = self.book.read_snapshot().events
        self.assertIs(saved_first.delivery, ledger.DeliveryState.PENDING)
        self.assertIsInstance(saved_first.owner, ledger.DeliveryOwner)
        self.assertIs(saved_second.delivery, ledger.DeliveryState.DELIVERED)

    def test_message_key_prevents_duplicate_delivery_after_a_failed_confirmation_and_restart(self) -> None:
        self.replace('fallback_usd_per_hour', '1.00085190546553130761990698')
        now = self.reach_limit()
        retry_s = config.read_settings(self.settings).notification_retry_s
        clock = [now]
        received: list[str] = []
        attempts: list[str] = []
        replies: list[str] = []
        sent: set[str] = set()

        def message(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] == "git":
                return git_only(arguments, **options)
            self.assertEqual(Path(arguments[1]).name, "send.py")
            self.assertIn("--key", arguments)
            key = arguments[arguments.index("--key") + 1]
            self.assertTrue(key)
            notice = arguments[arguments.index("--text") + 1]
            self.assertTrue(notice.endswith("Estimate $20.02. Limit $20.00."), notice)
            self.assertIn("--once-per-key", arguments)
            self.assertNotIn("--repeat-minutes", arguments)
            attempts.append(key)
            if key in sent:
                reply = "SKIPPED: the earlier copy has durable acceptance\n"
            else:
                received.append(key)
                sent.add(key)
                reply = "SENT: fixture recipient\n"
            replies.append(reply)
            return subprocess.CompletedProcess(list(arguments), 0, reply, "")

        def fail_confirmation(path: Path, text: str) -> None:
            document = cast(dict[str, object], json.loads(text))
            events = cast(list[dict[str, object]], document["events"])
            if any(event["delivery"] == "delivered" for event in events):
                raise OSError("The confirmation write failed")
            write_text_atomic(path, text)

        with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "alert-state")}),
              mock.patch.object(subprocess, "run", side_effect=message)):
            with mock.patch.object(ledger, "write_text_atomic", side_effect=fail_confirmation):
                self.assertIsInstance(self.book.guard(self.settings, "admission", now,
                                                     clock=lambda: float(clock[0])), ledger.SpendingRefused)
            event_id = self.saved_events()[0]["event_id"]
            self.assertEqual(Decimal(str(self.saved_events()[0]["estimate_usd"])),
                             Decimal("20.01703810931062615239813960"))
            self.assertEqual(self.saved_events()[0]["delivery"], "pending")
            self.book = ledger.CostLedger(self.state)
            clock[0] += retry_s + 1
            self.assertIsInstance(self.book.guard(self.settings, "start", clock[0],
                                                 clock=lambda: float(clock[0])), ledger.SpendingRefused)
            self.assertEqual(self.saved_events()[0]["event_id"], event_id)
            self.assertEqual(self.saved_events()[0]["delivery"], "delivered")
            self.assertIsInstance(self.book.guard(self.settings, "admission", clock[0] + retry_s,
                                                 clock=lambda: float(clock[0] + retry_s)),
                                  ledger.SpendingRefused)
        self.assertEqual(len(received), 1)
        self.assertEqual(attempts, [f"aws-limit:{event_id}", f"aws-limit:{event_id}"])
        self.assertEqual(replies, ["SENT: fixture recipient\n", "SKIPPED: the earlier copy has durable acceptance\n"])

    def test_limit_notice_accepts_only_a_durable_queue_receipt(self) -> None:
        event = ledger.LimitEvent("daily:2026-01-15", self.start, "daily",
                                  Decimal(20), Decimal(10), staff.Duty.AWS_NOTICES, 10)
        cases = ((1, "QUEUED: mailbox unavailable", False),
                 (0, "QUEUED: durable acceptance. mailbox unavailable", False),
                 (1, "QUEUED: durable acceptance. mailbox unavailable", True))
        for code, output, delivered in cases:
            with (self.subTest(code=code, output=output),
                  mock.patch.object(switch, "allowed", return_value=True),
                  mock.patch.object(ledger, "record_limit_alert") as record,
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                      [], code, output + "\n", "")) as send):
                self.assertIs(send_limit_event(event), delivered)
                send.assert_called_once()
                argv = cast(list[str], send.call_args.args[0])
                self.assertEqual(argv[argv.index("--key") + 1], "aws-limit:daily:2026-01-15")
                self.assertIn("--once-per-key", argv)
                self.assertNotIn("--repeat-minutes", argv)
                self.assertEqual(record.call_count, int(delivered))

    def test_late_daily_notice_preserves_the_active_monthly_alert(self) -> None:
        midnight = self.start + 86400
        now = [midnight - 1]
        monthly = ledger.LimitEvent("monthly:2026-01", now[0], "monthly", Decimal(30), Decimal(20), "builds", 10)
        daily = replace(monthly, event_id="daily:2026-01-15", period="daily")
        sent: list[str] = []

        def send(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] == "git":
                return git_only(arguments, **options)
            key = arguments[arguments.index("--key") + 1]
            sent.append(key)
            if key == f"aws-limit:{daily.event_id}":
                now[0] = midnight
            return subprocess.CompletedProcess(list(arguments), 0, "SENT: fixture recipient\n", "")

        with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "alert-state")}),
              mock.patch.object(time, "time", side_effect=lambda: now[0]),
              mock.patch.object(switch, "allowed", return_value=True),
              mock.patch.object(subprocess, "run", side_effect=send)):
            self.assertTrue(self.book.save_limit_events((monthly,)))
            self.book.deliver_limit_notices(self.settings, now[0], send_limit_event)
            monthly_alert = active.active(now[0])[21]
            self.assertIn("monthly limit", monthly_alert.happened)
            self.assertTrue(self.book.save_limit_events((daily,)))
            self.book.deliver_limit_notices(self.settings, now[0], send_limit_event)
            self.assertEqual(now[0], midnight)
            self.assertEqual(active.active(now[0]), {21: monthly_alert})

        self.assertEqual(sent, [f"aws-limit:{monthly.event_id}", f"aws-limit:{daily.event_id}"])
        self.assertEqual([event.delivery for event in self.book.read_snapshot().events],
                         [ledger.DeliveryState.DELIVERED, ledger.DeliveryState.DELIVERED])

    def test_daily_alert_rechecks_expiry_and_monthly_priority_before_replacement(self) -> None:
        midnight = self.start + 86400
        monthly = ledger.LimitEvent('monthly:2026-01', midnight - 1, 'monthly', Decimal(30), Decimal(20), 'builds', 10)
        daily = replace(monthly, event_id='daily:2026-01-15', period='daily')
        now = midnight - 1
        fchmod = os.fchmod

        def cross_midnight(descriptor: int, mode: int) -> None:
            nonlocal now
            fchmod(descriptor, mode)
            now = midnight

        with mock.patch.object(time, 'time', side_effect=lambda: now):
            with self.subTest('midnight while writing'):
                with mock.patch.object(os, 'fchmod', side_effect=cross_midnight):
                    ledger.record_limit_alert(daily)
                self.assertEqual(now, midnight)
                self.assertFalse((active.folder() / '21.json').exists())

            with self.subTest('live monthly alert'):
                now = midnight - 1
                ledger.record_limit_alert(monthly)
                saved = active.active(now)[21]
                until = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp())
                self.assertIn(f"The monthly limit applies until [time:{until}].", saved.notice)
                ledger.record_limit_alert(daily)
                self.assertEqual(active.active(now)[21], saved)

    def test_saved_hana_limit_notice_uses_the_spending_alert_switch(self) -> None:
        event = ledger.LimitEvent("daily Hana:2026-01-15", self.start, "daily Hana",
                                  Decimal("3.456"), Decimal(3), staff.Duty.AWS_NOTICES, 10)
        calls: list[Sequence[str]] = []

        def message(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] == "git":
                return git_only(arguments, **options)
            calls.append(arguments)
            return subprocess.CompletedProcess(list(arguments), 0, "SENT: fixture recipient\n", "")

        with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "alert-state")}),
              mock.patch.object(time, "time", return_value=self.start),
              mock.patch.object(subprocess, "run", side_effect=message)):
            for off, sends in ((23, 1), (21, 0)):
                with self.subTest(off=off):
                    calls.clear()
                    write_text_atomic(conf.path("alerts"), f"off={off}\n")
                    self.assertTrue(send_limit_event(event))
                    self.assertEqual(len(calls), sends)
                    alert, = active.active(self.start).items()
                    self.assertEqual(alert[0], 21)
                    self.assertEqual(alert[1].sent_to, f"staff:{LIMIT_HOLDER.id}" if sends else event.recipient)
                    self.assertEqual(alert[1].until, self.start + 86400)
                    self.assertIn(f"The daily Hana limit applies until [time:{int(self.start) + 86400}].", alert[1].notice)
                    self.assertNotIn("limit for", alert[1].notice)
                    if calls:
                        arguments, = calls
                        self.assertEqual(arguments[arguments.index("--key") + 1], "aws-limit:daily Hana:2026-01-15")

    def test_each_pending_notice_uses_its_own_attempt_time_and_settings(self) -> None:
        self.replace("monthly_limit_usd", "20")
        now = self.reach_limit()
        settings = config.read_settings(self.settings)
        clock = [now + 0.25]
        attempts: list[ledger.LimitEvent] = []

        def slow_first_notice(event: ledger.LimitEvent) -> bool:
            attempts.append(event)
            if len(attempts) == 1:
                clock[0] += settings.notification_retry_s + 1
                self.text_setting("notification_recipient", "backup-alerts")
                self.replace("notification_timeout_s", "23")
                return True
            return False

        def current_time() -> float:
            return float(clock[0])

        self.assertIsInstance(self.book.guard(self.settings, "admission", current_time(), slow_first_notice,
                                              clock=current_time), ledger.SpendingRefused)
        self.assertEqual(len(attempts), 2)
        first, second = attempts
        self.assertNotEqual(first.event_id, second.event_id)
        self.assertIsInstance(self.book.guard(self.settings, "admission", current_time(), slow_first_notice,
                                              clock=current_time), ledger.SpendingRefused)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(first.retry_after, now + settings.notification_retry_s + 1)
        self.assertEqual(second.retry_after, now + 2 * settings.notification_retry_s + 2)
        self.assertEqual((first.recipient, first.timeout_s), (settings.notification_recipient, settings.notification_timeout_s))
        self.assertEqual((second.recipient, second.timeout_s), ("backup-alerts", 23))
        saved = next(event for event in self.saved_events() if event["event_id"] == second.event_id)
        self.assertEqual(saved["delivery"], "pending")
        self.assertEqual(saved["retry_after"], second.retry_after)
        self.assertEqual(saved["recipient"], settings.notification_recipient)
        self.assertEqual(saved["timeout_s"], settings.notification_timeout_s)

    def test_spending_guard_returns_while_the_notice_sender_is_blocked(self) -> None:
        now = self.reach_limit()
        sending, release, finished = Event(), Event(), Event()

        def send(event: ledger.LimitEvent) -> bool:
            self.notices.append(event)
            sending.set()
            return release.wait(timeout=10)

        deliver = ledger.CostLedger.deliver_limit_notices

        def track_delivery(book: ledger.CostLedger, settings: Path, at: float,
                           notify: Callable[[ledger.LimitEvent], bool]) -> None:
            try:
                deliver(book, settings, at, notify)
            finally:
                finished.set()

        with (self.background_limit_notices(),
              mock.patch.object(ledger.CostLedger, "deliver_limit_notices", autospec=True, side_effect=track_delivery),
              ThreadPoolExecutor(max_workers=1) as decisions):
            try:
                answer = decisions.submit(ledger.spending_guard, self.settings, self.state, clock=lambda: now, notify=send)
                self.assertTrue(sending.wait(timeout=5))
                self.assertIsInstance(answer.result(timeout=2), ledger.SpendingRefused)
                self.assertIs(self.book.read_snapshot().events[0].delivery, ledger.DeliveryState.PENDING)
            finally:
                release.set()
            self.assertTrue(finished.wait(timeout=5))
        self.assertEqual(len(self.notices), 1)
        self.assertIs(self.book.read_snapshot().events[0].delivery, ledger.DeliveryState.DELIVERED)

    def test_legacy_unknown_observations_do_not_block_later_confirmed_charging(self) -> None:
        self.running(self.start)
        document = cast(dict[str, object], json.loads(self.book.path.read_text()))
        observations = cast(list[dict[str, object]], document["observations"])
        observations.append({"at": self.start + 1800, "state": "unknown", "source": "legacy evidence"})
        _ = self.book.path.write_text(json.dumps(document))
        self.book = ledger.CostLedger(self.state)
        self.observe(self.start + 3600, "stopped")
        self.observe(self.start + 7200, "running")
        self.observe(self.start + 10800, "stopped")
        result = self.guard(self.start + 10800)
        self.assertIsInstance(result, ledger.SpendingAllowed)
        self.assertIsInstance(result.evidence.costs, ledger.CostEstimate)
        if isinstance(result.evidence.costs, ledger.CostEstimate):
            self.assertGreaterEqual(result.evidence.costs.monthly.usd, Decimal("1"))
            charged = [row for row in result.evidence.costs.intervals
                       if row.kind == "instance" and row.start >= self.start + 7200]
            self.assertEqual(sum(row.usd for row in charged), Decimal("1"))

    def test_guard_reconciles_only_the_overlapping_charge_seconds(self) -> None:
        self.replace("daily_limit_usd", "3.50")
        self.running(self.start)
        now = self.start + 7200
        self.observe(now, "stopped")
        self.book.reconcile(ledger.CostReconciliation(
            now, self.start, self.start + 3600, Decimal("3"), "first hour bill"))
        result = self.guard(now)
        self.assertIsInstance(result, ledger.SpendingRefused)
        self.assertIsInstance(result.evidence.costs, ledger.CostEstimate)
        if isinstance(result.evidence.costs, ledger.CostEstimate):
            self.assertEqual(result.evidence.costs.daily.usd, Decimal("4"))

    def test_guard_charges_stopped_evidence_gaps_at_the_fallback_price(self) -> None:
        self.replace("observation_max_age_seconds", "300")
        self.inventory(self.start)
        self.observe(self.start, "stopped")
        self.book.record_price(ledger.PriceSample(self.start, Decimal("0"), "stale cheap price"))
        now = self.start + 21 * 3600
        self.observe(now, "stopped")
        result = self.guard(now)
        self.assertIsInstance(result, ledger.SpendingRefused)
        if isinstance(result.evidence.costs, ledger.CostEstimate):
            expected = Decimal(21 * 3600 - 300) / Decimal(3600)
            self.assertEqual(result.evidence.costs.daily.usd, expected)

    def test_guard_keeps_close_stopped_observations_free_of_instance_charges(self) -> None:
        self.replace("observation_max_age_seconds", "300")
        self.inventory(self.start)
        self.observe(self.start, "stopped")
        self.observe(self.start + 299, "stopped")
        self.assertEqual(self.estimate(self.start + 299).daily.usd, Decimal(0))

    def test_guard_limits_published_intervals_without_changing_current_totals(self) -> None:
        old = instant("2025-12-31T23:30:00+00:00")
        current = instant("2026-01-01T00:00:00+00:00")
        now = current + 1800
        self.running(old)
        self.book.record_price(ledger.PriceSample(old, Decimal("0.5"), "carry-in price"))
        self.observe(now, "stopped")
        self.book.reconcile(ledger.CostReconciliation(
            now, old, now, Decimal("2"), "cross-month bill"))
        full = self.estimate(now)
        result = self.guard(now)
        if isinstance(result.evidence.costs, ledger.CostEstimate):
            self.assertEqual(result.evidence.costs.daily, full.daily)
            self.assertEqual(result.evidence.costs.monthly, full.monthly)
        else:
            self.fail("Current accounting evidence is unavailable")
        published = cast(list[dict[str, object]], self.saved_decision()["intervals"])
        self.assertTrue(published)
        self.assertTrue(all(cast(int, row["start"]) >= current for row in published))
        self.assertEqual(len(cast(list[object], json.loads(self.book.path.read_text())["observations"])), 2)


class SettledChargeWatchTests(CostFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(self.state)})))
        _ = self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((COST_HOLDER,))))

    def test_wider_watch_keeps_the_daily_query_interval_after_nine_days_of_reads(self) -> None:
        self.costs({'cost_explorer_lookback_days': '7', 'cost_explorer_watch_days': '7'})
        book = ledger.CostLedger(self.state)
        day = 86400
        first = instant('2026-01-15T00:00:00Z')

        def recent_reads(start: int, end: int) -> tuple[ledger.ChargeRead, ...]:
            return charge_readings(max(start, end - 7 * day), end, Decimal(2), Decimal('0.01'))

        for offset in range(9):
            _ = book.refresh_charges(self.settings, first + offset * day, recent_reads)
        last_read = first + 8 * day
        self.replace('cost_explorer_watch_days', '45')
        fetch = mock.Mock(side_effect=recent_reads)
        for offset in range(3):
            day_start = offset * day
            day_end = day_start + day
            for elapsed in (day_start + 5, day_end - 5, day_end):
                _ = book.refresh_charges(self.settings, last_read + elapsed, fetch)
                self.assertEqual(fetch.call_count, elapsed // day, f'{elapsed} seconds after the last seven-day query')

        self.assertEqual(fetch.call_args_list, [
            mock.call(last_read + (offset - 45) * day, last_read + offset * day)
            for offset in range(1, 4)
        ])

    def test_query_replaces_a_corrupt_older_watch_file_and_saves_the_other_days(self) -> None:
        self.costs({'cost_explorer_lookback_days': '7', 'cost_explorer_watch_days': '7'})
        book = ledger.CostLedger(self.state)
        day = 86400
        end = instant('2026-01-15T00:00:00Z')
        first = charge_readings(end - 7 * day, end, Decimal(2), Decimal('0.01'))
        _ = book.refresh_charges(self.settings, end, lambda _start, _end: first)
        older = self.state / 'charges' / '2026-01-07.json'
        _ = older.write_text('{invalid JSON')
        self.replace('cost_explorer_watch_days', '45')

        end += day
        readings = charge_readings(end - 10 * day, end, Decimal(2), Decimal('0.01'))
        fetch = mock.Mock(return_value=readings)
        self.assertEqual(book.refresh_charges(self.settings, end - day + 5, fetch), first[-1])
        fetch.assert_not_called()
        self.assertEqual(older.read_text(), '{invalid JSON')
        self.assertEqual(book.refresh_charges(self.settings, end, fetch), readings[-1])
        self.assertEqual(book.read_bills(), readings)

    def test_unreadable_older_bill_does_not_repeat_a_paid_query(self) -> None:
        self.costs({'cost_explorer_lookback_days': '7', 'cost_explorer_watch_days': '7'})
        book = ledger.CostLedger(self.state)
        day = 86400
        end = instant('2026-01-16T00:00:00Z')
        first = charge_readings(end - 8 * day, end - day, Decimal(2), Decimal('0.01'))
        _ = book.refresh_charges(self.settings, end - day, lambda _start, _end: first)
        older = self.state / 'charges' / '2026-01-04.json'
        older.mkdir()
        with self.assertRaises(OSError) as unreadable:
            _ = older.read_text()
        self.replace('cost_explorer_watch_days', '45')

        readings = charge_readings(end - 45 * day, end, Decimal(2), Decimal('0.01'))
        fetch = mock.Mock(return_value=readings)
        log = io.StringIO()
        with redirect_stderr(log):
            for elapsed in (0, 5, day // 2, day - 5, day - 1):
                self.assertEqual(book.refresh_charges(self.settings, end + elapsed, fetch), readings[-1])
                self.assertEqual(fetch.call_count, 1)
        fetch.assert_called_once_with(end - 45 * day, end)
        self.assertEqual(log.getvalue().splitlines(), [
            f'aws_target: cannot save watched bill for 2026-01-04: {unreadable.exception!r}',
        ])
        self.assertTrue(older.is_dir())
        self.assertEqual(tuple(ledger.read_charge(path) for path in book.bill_paths()[-7:]), readings[-7:])
        following = self.state / 'charges' / '2026-01-05.json'
        self.assertEqual(ledger.read_charge(following).at, end)

    def test_watch_uses_the_first_settlement_including_after_a_change_back(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        book = ledger.CostLedger(self.state)
        start = instant('2026-01-15T00:00:00Z')
        end = start + 86400
        settled = Decimal('7.73')
        reading = ledger.ChargeRead('2026-01-15', end, start, end, settled, Decimal(0), Decimal(0))
        path = self.state / 'charges' / '2026-01-15.json'
        path.parent.mkdir()
        _ = path.write_text(json.dumps(ledger.charge_record(reading)))
        settings = config.read_settings(self.settings)
        self.assertEqual(book.read_bills(), (reading,))
        self.assertEqual(book.read_charge_watch(settings, end), (
            ledger.WatchedChargeDay(reading.day, end, ledger.ChargeNotSettled()),))

        history: list[dict[str, object]] = [{'at': end, 'actual_usd': str(settled)}]
        changed = ledger.SettledChargeChanged(settled, Decimal('7.81'))
        self.assertEqual(changed.difference_usd, Decimal('0.08'))
        for seconds, amount, expected in (
            (1, '7.73', ledger.ChargeNotSettled()),
            (60, '7.73', ledger.SettledChargeUnchanged(settled)),
            (120, '7.81', changed),
            (180, '7.81', changed),
            (240, '7.73', ledger.SettledChargeUnchanged(settled)),
        ):
            at = end + seconds
            history.append({'at': at, 'actual_usd': amount})
            record = ledger.charge_record(replace(reading, at=at, actual_usd=Decimal(amount)))
            record['amount_reads'] = history
            _ = path.write_text(json.dumps(record))
            with self.subTest(seconds=seconds):
                self.assertEqual(book.read_charge_watch(settings, at), (
                    ledger.WatchedChargeDay(reading.day, at, expected),))

    def test_watch_does_not_extend_the_guard_lookback(self) -> None:
        self.costs({'cost_explorer_lookback_days': '7', 'cost_explorer_watch_days': '45'})
        settings = config.read_settings(self.settings)
        book = ledger.CostLedger(self.state)
        start = instant('2026-01-15T00:00:00Z')
        end = start + 86400
        reading = ledger.ChargeRead('2026-01-15', end, start, end, Decimal(2), Decimal(0), Decimal(0))
        path = self.state / 'charges' / '2026-01-15.json'
        path.parent.mkdir()
        _ = path.write_text(json.dumps(ledger.charge_record(reading)))
        self.assertEqual(book.read_complete_day_amounts(settings, end + 6 * 86400), ())
        now = end + 7 * 86400
        self.assertEqual(book.read_complete_day_amounts(settings, now), (
            ledger.CompleteDayAmount(start, end, Decimal(2)),))
        self.assertEqual(book.read_charge_watch(settings, now), (
            ledger.WatchedChargeDay(reading.day, end, ledger.ChargeNotSettled()),))

    def test_watch_refuses_a_short_window_and_a_user_recipient(self) -> None:
        self.replace('cost_explorer_lookback_days', '7')
        self.replace('cost_explorer_watch_days', '6')
        with self.assertRaisesRegex(config.SpendingConfigurationUnavailable, 'cost_explorer_watch_days'):
            _ = config.read_settings(self.settings)
        self.replace('cost_explorer_watch_days', '45')
        self.replace('cost_explorer_change_recipient', 'user')
        with self.assertRaisesRegex(config.SpendingConfigurationUnavailable, 'cost_explorer_change_recipient'):
            _ = config.read_settings(self.settings)

    def test_notice_batches_unsent_changes_and_retries_the_full_message(self) -> None:
        self.costs({'cost_explorer_interval_seconds': '60', 'cost_explorer_lookback_days': '2',
                    'cost_explorer_watch_days': '2'})
        start = instant('2026-01-15T00:00:00Z')
        end = start + 2 * 86400
        book = ledger.CostLedger(self.state)
        readings = charge_readings(start, end, Decimal('7.73'), Decimal(0))
        calls: list[list[str]] = []

        def send(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(arguments))
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(arguments, 1)
            return subprocess.CompletedProcess(arguments, 0, 'SENT: fixture', '')

        with mock.patch.object(subprocess, 'run', side_effect=send):
            for tick, (first_amount, second_amount, expected_calls, sent_amounts) in enumerate((
                ('7.73', '7.73', 0, ((), ())),
                ('7.73', '7.73', 0, ((), ())),
                ('7.81', '7.90', 1, ((), ())),
                ('7.81', '7.90', 2, (('7.81',), ('7.90',))),
                ('7.93', '7.900', 3, (('7.81', '7.93'), ('7.90',))),
                ('7.81', '7.90', 3, (('7.81', '7.93'), ('7.90',))),
            )):
                at = end + tick * 60
                fresh = tuple(replace(reading, at=at, actual_usd=Decimal(amount))
                              for reading, amount in zip(readings, (first_amount, second_amount), strict=True))
                with self.subTest(tick=tick):
                    self.assertEqual(book.refresh_charges(self.settings, at, lambda _start, _end: fresh), fresh[-1])
                    self.assertEqual(len(calls), expected_calls)
                    for reading, amounts in zip(readings, sent_amounts, strict=True):
                        path = self.state / 'charges' / (reading.day + '.json')
                        record = ledger.mapping(cast(object, json.loads(path.read_text())))
                        self.assertEqual(record.get('settled_change_notices_sent', []),
                                         [{'actual_usd': amount} for amount in amounts])

        first, retry, new = calls
        self.assertEqual(first, retry)
        for command in (first, new):
            self.assertEqual(Path(command[1]).name, 'send.py')
            self.assertEqual(command[command.index('--to') + 1], f'staff:{COST_HOLDER.id}')
        self.assertEqual(first[first.index('--text') + 1].splitlines(), [
            '2026-01-15 changed from USD 7.73 to USD 7.81 (+0.08).',
            '2026-01-16 changed from USD 7.73 to USD 7.90 (+0.17).',
        ])
        self.assertEqual(new[new.index('--text') + 1], '2026-01-15 changed from USD 7.73 to USD 7.93 (+0.20).')

    def test_notice_retries_after_the_day_leaves_the_watch(self) -> None:
        self.replace('cost_explorer_interval_seconds', '60')
        book = ledger.CostLedger(self.state)
        start = instant('2026-01-15T00:00:00Z')
        end = start + 86400
        reading = ledger.ChargeRead('2026-01-15', end, start, end, Decimal('7.73'), Decimal(0), Decimal(0))
        change = ledger.SettledChargeChanged(reading.actual_usd, Decimal('7.81'))
        with mock.patch.object(ledger, 'send_settled_changes', side_effect=(False, True)) as send:
            for at, amount in ((end, reading.actual_usd), (end + 60, reading.actual_usd),
                               (end + 120, change.newest_usd)):
                fresh = replace(reading, at=at, actual_usd=amount)
                _ = book.refresh_charges(self.settings, at, lambda _start, _end: (fresh,))
            send.assert_called_once()

            next_end = end + 86400
            fresh_days = charge_readings(end, next_end, Decimal(2), Decimal('0.01'))
            fetch = mock.Mock(return_value=fresh_days)
            _ = book.refresh_charges(self.settings, next_end, fetch)
            fetch.assert_called_once_with(end, next_end)
            first, retry = send.call_args_list
            self.assertEqual(first, retry)

        path = self.state / 'charges' / (reading.day + '.json')
        record = ledger.mapping(cast(object, json.loads(path.read_text())))
        self.assertEqual(record['at'], end + 120)
        self.assertEqual(record['settled_change_notices_sent'], [{'actual_usd': '7.81'}])


class SpotPlacementEvidenceTests(CostFixture):
    def test_request_type_order_is_canonical_in_storage_and_in_older_readings(self) -> None:
        now = 1768478400
        types = ('c7a.8xlarge', 'm7a.8xlarge')
        request = ledger.SpotPlacementRequest(ledger.SpotPlacementScope.REGION,
            ledger.SpotPlacementTypeSet.GATE_32_VCPU, 8, types[::-1], ('us-east-2',))
        path = self.state / ledger.SPOT_PLACEMENT_FILE
        reading = ledger.SpotPlacementSample(request, now, ())
        ledger.write_spot_placement_scores(self.state, (reading,), now)
        saved = path.read_text()
        self.assertIn(json.dumps(types), saved)
        _ = path.write_text(saved.replace(json.dumps(types), json.dumps(types[::-1])))
        self.assertEqual(ledger.read_spot_placement_scores(self.state), (reading,))

    def test_scores_and_failures_round_trip_with_only_the_last_72_hours(self) -> None:
        now = 1768478400
        first = now - 72 * 3600
        region = 'us-east-2'
        request = ledger.SpotPlacementRequest(ledger.SpotPlacementScope.REGION,
            ledger.SpotPlacementTypeSet.GATE_32_VCPU, 8, ('c7a.8xlarge', 'm7a.8xlarge'), (region,))
        sample = ledger.SpotPlacementSample(request, first,
            (ledger.SpotPlacementScore(ledger.SpotPlacementRegion(region), 5),))
        zone_sample = ledger.SpotPlacementSample(replace(request, scope=ledger.SpotPlacementScope.ZONE), now,
            (ledger.SpotPlacementScore(ledger.SpotPlacementZone(region, 'use2-az1'), 7),))
        failed = ledger.SpotPlacementFailure(request, now, 'UnauthorizedOperation')
        self.assertEqual(ledger.read_spot_placement_scores(self.state), ())
        ledger.write_spot_placement_scores(self.state, (replace(sample, at=first - 1), sample, zone_sample, failed), now)
        self.assertEqual(ledger.read_spot_placement_scores(self.state), (sample, zone_sample, failed))
        ledger.write_spot_placement_scores(self.state, (sample, zone_sample, failed), now + 1)
        self.assertEqual(ledger.read_spot_placement_scores(self.state), (zone_sample, failed))
        self.assertFalse((self.state / 'spot-prices.json').exists())


class SpotPriceEvidenceTests(CostFixture):
    def test_regional_reply_selects_the_latest_price_for_each_requested_zone_and_type(self) -> None:
        first: dict[str, object] = dict(InstanceType='m7a.8xlarge', AvailabilityZone='eu-south-2a',
            SpotPrice='.3', Timestamp='2026-01-15T00:00:00Z')
        reply: dict[str, object] = {'SpotPriceHistory': [
            {**first, 'SpotPrice': '.2', 'Timestamp': '2026-01-15T01:00:00Z'}, first,
            {**first, 'InstanceType': 'c7a.8xlarge'}, {**first, 'AvailabilityZone': 'eu-south-2b'}]}
        self.assertEqual(ledger.regional_spot_prices('eu-south-2', reply, ('m7a.8xlarge',), 123), (
            ledger.RegionalSpotPrice('eu-south-2', 'eu-south-2a', 'm7a.8xlarge', Decimal('.2'), 123),
            ledger.RegionalSpotPrice('eu-south-2', 'eu-south-2b', 'm7a.8xlarge', Decimal('.3'), 123)))

    def test_regional_reply_rejects_incomplete_pages_and_invalid_prices(self) -> None:
        first: dict[str, object] = dict(InstanceType='m7a.8xlarge', AvailabilityZone='eu-south-2a',
            SpotPrice='.3', Timestamp='2026-01-15T00:00:00Z')
        replies: tuple[dict[str, object], ...] = (
            {'SpotPriceHistory': [first], 'NextToken': 'next'},
            *({'SpotPriceHistory': [{**first, 'SpotPrice': price}]} for price in ('-1', 'NaN', 'Infinity')),
            {'SpotPriceHistory': [{**first, 'Timestamp': 'invalid'}]},
            {'SpotPriceHistory': [{**first, 'AvailabilityZone': ''}]})
        for reply in replies:
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                _ = ledger.regional_spot_prices('eu-south-2', reply, ('m7a.8xlarge',), 123)

    def test_regional_prices_round_trip_without_changing_cost_evidence(self) -> None:
        prices = (ledger.RegionalSpotPrice('us-east-2', 'us-east-2a', 'm7a.8xlarge', Decimal('.425'), 1700000000),)
        self.assertEqual(ledger.read_spot_prices(self.state), ())
        ledger.write_spot_prices(self.state, prices)
        self.assertEqual(ledger.read_spot_prices(self.state), prices)
        self.assertFalse((self.state / 'cost-ledger.json').exists())
        ledger.write_spot_prices(self.state, (prices[0], replace(prices[0], region='us-west-2', zone='us-west-2a')))
        self.assertEqual(len(ledger.read_spot_prices(self.state)), 2)

    def test_snapshot_rejects_replacement_after_a_concurrent_write(self) -> None:
        path = self.state / 'spot-prices.json'
        write_text_atomic(path, '{"prices": []}')
        concurrent = '{"prices": [], "regions": []}'
        prepare = atomic_file.prepared_replacement

        @contextmanager
        def prepare_after_write(target: Path, content: str | bytes, *, mode: int) -> Generator[Path]:
            with prepare(target, content, mode=mode) as temporary:
                write_text_atomic(path, concurrent)
                yield temporary

        with mock.patch.object(atomic_file, 'prepared_replacement', side_effect=prepare_after_write):
            with self.assertRaisesRegex(atomic_file.AtomicPublicationFailed, 'changed before replacement'):
                ledger.write_spot_prices(self.state, ())
        self.assertEqual(path.read_text(), concurrent)
        self.assertEqual(list(self.state.glob('.spot-prices.json.*.tmp')), [])

    def test_malformed_price_snapshots_are_rejected(self) -> None:
        for document in ('{', '{}', '{"prices": [{}]}', '{"prices": "invalid"}'):
            with self.subTest(document=document):
                _ = (self.state / 'spot-prices.json').write_text(document)
                with self.assertRaises(ValueError):
                    _ = ledger.read_spot_prices(self.state)

    def test_history_reads_only_the_tail_needed_for_the_window(self) -> None:
        path = self.state / 'cloud-gate-launches.jsonl'
        old = json.dumps(dict(time=1, result='finished', padding='x' * 100)) + '\n'
        recent = [dict(time=100 + number, result='refused') for number in range(3)]
        _ = path.write_text(old * 5000 + ''.join(json.dumps(row) + '\n' for row in recent))
        with path.open('rb') as stream:
            read = stream.read
            counts: list[int] = []
            def counted_read(size: int = -1) -> bytes:
                counts.append(size)
                return read(size)
            with (mock.patch.object(stream, 'read', side_effect=counted_read),
                  mock.patch.object(Path, 'open', return_value=stream)):
                self.assertEqual(ledger.recent_gate_launches(self.state, 100), tuple(reversed(recent)))
            self.assertEqual(counts, [65536])
        self.assertEqual(ledger.recent_gate_launches(self.root / 'absent', 100), ())

    def test_launch_cache_refreshes_the_window_and_returns_private_rows(self) -> None:
        book = ledger.CostLedger(self.state)
        with book.transaction():
            pass
        reader = ledger.GateSpendingReader(self.state)
        path = book.launch_history_path
        rows = [dict(time=at, notes=['original']) for at in (5, 10, 20, 40)]
        write_text_atomic(path, ''.join(json.dumps(row) + '\n' for row in rows))
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            first = tuple(reader.read_snapshot().recent_launches(15, 30))
            self.assertEqual(first, (rows[2],))
            cast(list[str], first[0]['notes']).clear()
            second = tuple(reader.read_snapshot().recent_launches(16, 41))
            self.assertEqual(second, (rows[3], rows[2]))
            self.assertEqual(decode.call_count, 8)

            self.assertEqual(tuple(reader.read_snapshot().recent_launches(0, 41)), tuple(reversed(rows)))
            self.assertEqual(decode.call_count, 12)

            inode = path.stat().st_ino
            replacement = dict(time=25, notes=['replacement'])
            write_text_atomic(path, json.dumps(replacement) + '\n')
            self.assertNotEqual(path.stat().st_ino, inode)
            self.assertEqual(tuple(reader.read_snapshot().recent_launches(16, 41)), (replacement,))
            self.assertEqual(decode.call_count, 14)

    def test_a_ledger_rewrite_during_the_snapshot_read_reports_the_changed_file(self) -> None:
        book = ledger.CostLedger(self.state)
        with book.transaction():
            pass
        reader = ledger.GateSpendingReader(self.state)
        read = ledger._read_spending_bytes  # pyright: ignore[reportPrivateUsage]

        def rewrite_before_read(path: Path,
                                version: ledger._SpendingFileVersion) -> bytes:  # pyright: ignore[reportPrivateUsage]
            # Another process publishes a new ledger between the version read and the content read.
            with book.transaction() as state:
                state.charge_refresh_at += 1
            return read(path, version)

        with mock.patch.object(ledger, '_read_spending_bytes', rewrite_before_read):
            with self.assertRaises(ledger.SpendingInputsChanged) as raised:
                _ = reader.read_snapshot()
        self.assertEqual(str(raised.exception), 'cost-ledger.json changed during the spending check')
        self.assertIsInstance(reader.read_snapshot(), ledger.GateSpendingSnapshot)

    def test_placement_launch_views_keep_cached_rows_private(self) -> None:
        book = ledger.CostLedger(self.state)
        with book.transaction():
            pass
        reader = ledger.GateSpendingReader(self.state)
        path = book.launch_history_path
        write_text_atomic(path, '{"time": 10, "notes": [{"message": "original"}]}\n')
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            first, = reader.read_snapshot().recent_launches(0, 10)
            self.assertNotIsInstance(first, MutableMapping)
            notes = cast(list[dict[str, str]], first['notes'])
            notes[0].clear()
            notes.clear()
            self.assertEqual(first['notes'], [{'message': 'original'}])
            second, = reader.read_snapshot().recent_launches(5, 11)
            # Each read decodes a new private row from the journal.
            self.assertEqual(second, {'time': 10, 'notes': [{'message': 'original'}]})
            self.assertEqual(tuple(reader.read_snapshot().recent_launches(11, 21)), ())
            self.assertEqual(decode.call_count, 4)
            write_text_atomic(path, '{"time": 20, "notes": ["new"]}\n')
            newest, = reader.read_snapshot().recent_launches(11, 21)
            self.assertEqual(newest['notes'], ['new'])
            self.assertEqual(decode.call_count, 6)

    def test_public_launches_read_fresh_rows_and_pricing_cache_detects_an_append(self) -> None:
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(0, (), 'fixture', builder_removed=True))
        reader = ledger.GateSpendingReader(self.state)
        path = book.launch_history_path
        first = dict(time=10, notes=['original'])
        second = dict(time=20, notes=['appended'])
        write_text_atomic(path, json.dumps(first) + '\n')
        inode = path.stat().st_ino
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            cast(list[str], book.launches()[0]['notes']).clear()
            self.assertEqual(book.launches(), (first,))
            self.assertEqual(decode.call_count, 2)
            before = reader.read_snapshot()
            self.assertEqual(tuple(before.recent_launches(0, 30)), (first,))
            self.assertEqual(tuple(reader.read_snapshot().recent_launches(0, 30)), (first,))
            self.assertEqual(decode.call_count, 6)

            store.append_line(path, second)
            self.assertEqual(path.stat().st_ino, inode)
            self.assertEqual(book.launches(), (first, second))
            self.assertEqual(tuple(reader.read_snapshot().recent_launches(0, 30)), (second, first))
            self.assertEqual(tuple(reader.read_snapshot().recent_launches(0, 30)), (second, first))
            self.assertEqual(decode.call_count, 13)
            self.assertEqual(tuple(before.recent_launches(0, 30)), (first,))
            offered = ledger.GateReservation('preview', 30, 90, Decimal(0), Decimal(0), region='us-east-2')
            with self.assertRaisesRegex(ledger.LedgerUnavailable, 'Cost files changed during the spending check'):
                _ = reader.gate_booking_refusal(before, self.settings, offered)

    def test_read_only_journal_can_supply_a_later_index_update(self) -> None:
        book = ledger.CostLedger(self.state)
        reader = ledger.GateSpendingReader(self.state)
        row = {'time': 20, 'attempt': 'first', 'result': 'launched', 'instance_type': 'm7a.4xlarge'}
        store.append_line(book.launch_history_path, row)
        index = book.launch_history_path.with_suffix('.index.sqlite')
        report = reader.read_launch_history()
        self.assertEqual(tuple(map(dict, report.records)), (row,))
        self.assertFalse(index.exists())
        self.assertIs(reader.read_pricing_launch_history(), report)
        self.assertTrue(index.is_file())

    def test_cold_page_and_run_report_leave_launch_history_read_only(self) -> None:
        book = ledger.CostLedger(self.state)
        now = instant('2026-01-15T12:00:00Z')
        row = {'time': now - 120, 'attempt': 'fixture', 'result': 'launched', 'region': 'us-east-2',
               'instance_type': 'm7a.4xlarge'}
        store.append_line(book.launch_history_path, row)
        before = set(self.state.rglob('*'))
        policy = conf.read(self.settings)
        values = conf.read(self.root / 'cloud_gate.conf')
        inputs = run_cost.read_gate_pricing_inputs(self.state, now, values, policy)
        self.assertEqual(tuple(map(dict, inputs.journal.records)), (row,))
        with ThreadPoolExecutor(max_workers=1) as pool:
            _ = pool.submit(run_cost.read_gate_run_history, book, datetime.fromtimestamp(now - 3600, UTC),
                            datetime.fromtimestamp(now, UTC), 'us-east-2').result()
        self.assertEqual(set(self.state.rglob('*')), before)

    def test_journal_tail_reuses_appended_rows_and_detects_a_rewrite(self) -> None:
        book = ledger.CostLedger(self.state)
        reader = ledger.GateSpendingReader(self.state)
        first = {'time': 20, 'attempt': 'first', 'result': 'launched', 'instance_type': 'm7a.4xlarge'}
        second = dict(first, time=10, attempt='second')
        third = dict(first, time=30, attempt='third')
        path = book.launch_history_path
        store.append_line(path, first)
        before = reader.read_launch_history()
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            store.append_line(path, second)
            store.append_line(path, third)
            current = reader.read_launch_history()
            self.assertEqual(decode.call_count, 2)
            self.assertEqual([row for _, row in current.window(0, 15)], [second])
            self.assertEqual(tuple(before.records), (first,))
            self.assertIs(ledger.GateSpendingReader(self.state).read_launch_history(), current)

            text = path.read_text().removesuffix(json.dumps(third, separators=(',', ':')) + '\n')
            _ = path.write_text(text + json.dumps(dict(third, instance_type='c7a.4xlarge')) + '\n')
            store.append_line(path, dict(first, time=40, attempt='fourth'))
            rewritten = reader.read_launch_history()
            self.assertEqual(decode.call_count, 8)
            self.assertEqual(rewritten.launches['third']['instance_type'], 'c7a.4xlarge')
            with self.assertRaises(ledger.SpendingInputsChanged):
                _ = current.launches['third']

    def test_journal_append_after_a_row_without_newline_rebuilds_the_index(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        reader = ledger.GateSpendingReader(self.state)
        first = dict(time=10, notes=['first'])
        second = dict(time=20, notes=['second'])
        before = json.dumps(first)
        _ = path.write_text(before)
        self.assertEqual(tuple(reader.read_launch_history().records), (first,))

        with path.open('a') as stream:
            _ = stream.write('\n' + json.dumps(second) + '\n')
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            updated = reader.read_launch_history()
            self.assertEqual(decode.call_count, 2)
            self.assertEqual(tuple(updated.records), (first, second))
            self.assertEqual(decode.call_count, 4)

        for read in (reader.read_page_launch_history, reader.read_report_launch_history):
            with self.subTest(read=read):
                _ = path.write_text(before + '\n' + '{"time":')
                self.assertEqual(tuple(read().records), (first,))
                with path.open('a') as stream:
                    _ = stream.write('20, "notes":["second"]}')
                self.assertEqual(tuple(read().records), (first, second))

    def test_journal_rebuilds_after_the_last_indexed_row_changes_before_growth(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        reader = ledger.GateSpendingReader(self.state)
        start = json.dumps({'time': 1, 'padding': 'x' * 5000}) + '\n'
        last = {'time': 2, 'attempt': 'changed', 'result': 'launched', 'instance_type': 'm7a.4xlarge',
                'padding': 'x' * 5000}
        _ = path.write_text(start + json.dumps(last) + '\n')
        before = reader.read_launch_history()
        inode = path.stat().st_ino

        with path.open('r+b') as stream:
            _ = stream.seek(len(start))
            _ = stream.write(json.dumps(dict(last, instance_type='c7a.4xlarge')).encode())
        store.append_line(path, {'time': 4, 'result': 'refused'})

        self.assertEqual(path.stat().st_ino, inode)
        with self.assertRaises(ledger.SpendingInputsChanged):
            _ = before.launches['changed']
        with ThreadPoolExecutor(max_workers=1) as pool:
            fresh = pool.submit(reader.read_launch_history).result()
        self.assertEqual(fresh.launches['changed']['instance_type'], 'c7a.4xlarge')
        self.assertEqual(tuple(reader.read_launch_history().records), tuple(reversed(ledger.all_gate_launches(self.state))))

    def test_journal_rebuilds_when_append_repairs_an_incomplete_tail(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        reader = ledger.GateSpendingReader(self.state)
        first = {'time': 10, 'attempt': 'first', 'result': 'launched'}
        discarded = dict(first, time=20, attempt='discarded')
        _ = path.write_text(json.dumps(first) + '\n' + json.dumps(discarded))
        before = reader.read_launch_history()
        version = path.stat()
        appended = dict(first, time=30, attempt='replacement-after-tail-repair')

        store.append_line(path, appended)

        self.assertEqual(tuple(before.records), (first, discarded))
        self.assertEqual(path.stat().st_ino, version.st_ino)
        self.assertGreater(path.stat().st_size, version.st_size)
        self.assertEqual(tuple(reader.read_launch_history().records), (first, appended))

    def test_concurrent_cold_readers_return_the_appended_journal_rows(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        first = {'time': 40, 'attempt': 'first', 'result': 'launched', 'instance_type': 'c7a.4xlarge',
                 ledger.GATE_CLI_CALLS_FIELD: [{'operation': 'run-instances'}]}
        appended = {**first, 'time': 20, 'attempt': 'second'}
        store.append_line(path, first)
        before = ledger.GateSpendingReader(self.state).read_launch_history()
        store.append_line(path, appended)
        expected = tuple(reversed(ledger.all_gate_launches(self.state)))
        ready = Barrier(3, timeout=TEST_HANG_GUARD_SECS)

        def read_history() -> ledger.GateLaunchHistory:
            _ = ready.wait()
            return ledger.GateSpendingReader(self.state).read_launch_history()

        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = [pool.submit(read_history) for _ in range(3)]
            snapshots = tuple(future.result() for future in pending)
        for snapshot in snapshots:
            self.assertEqual(tuple(snapshot.records), expected)
            self.assertEqual(snapshot.window(0, 30), [(20, expected[1])])
            self.assertEqual(set(snapshot.index.rows), {'first', 'second'})
        self.assertEqual(len(before.records), 1)

    def test_cold_launch_reader_uses_committed_index_during_an_update(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        index_path = path.with_suffix('.index.sqlite')
        first = {'time': 10, 'attempt': 'first', 'result': 'launched'}
        appended = dict(first, time=20, attempt='second')
        store.append_line(path, first)
        _ = ledger.GateSpendingReader(self.state).read_ranking_launch_history(60, lambda: 30)
        store.append_line(path, appended)
        lock_path = path.with_suffix('.index.lock')
        with (ThreadPoolExecutor(max_workers=1) as pool, lock_path.open('a') as lock,
              closing(sqlite3.connect(index_path.resolve())) as connection):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(connection.execute('PRAGMA journal_mode').fetchone(), ('wal',))
            connection.execute('UPDATE rows SET slim = ?', ('{"time": 15}',)).close()
            pending = pool.submit(ledger.GateSpendingReader(self.state).read_launch_history)
            snapshot = pending.result(timeout=2)

        expected = tuple(reversed(ledger.all_gate_launches(self.state)))
        self.assertEqual(tuple(snapshot.records), expected)
        self.assertEqual(set(snapshot.index.rows), {'first', 'second'})

    def test_ranking_history_keeps_capacity_streaks_when_rows_are_appended(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        reader = ledger.GateSpendingReader(self.state)
        pair = ('us-east-2', 'c7a.4xlarge', 'us-east-2a')
        offer = {'region': pair[0], 'instance_type': pair[1], 'availability_zone': pair[2]}
        launched = {**offer, 'time': 90, 'attempt': 'first-launch', 'result': 'launched'}
        refused = {**offer, 'result': 'refused', 'error_code': 'InsufficientInstanceCapacity'}
        store.append_line(path, launched)
        for at in range(100, 200):
            store.append_line(path, {**refused, 'time': at})
        before = reader.read_ranking_launch_history(300, lambda: 200)
        self.assertEqual(tuple(before.capacity_refusal_streaks(190, 200, 6)), ((pair, 199, 6),))
        self.assertEqual(tuple(before.capacity_refusal_streaks(190, 200, 18)), ((pair, 199, 18),))

        store.append_line(path, {**launched, 'time': 200, 'attempt': 'late-launch', 'launched_at': 197.5})
        store.append_line(path, {**refused, 'time': 201})
        store.append_line(path, {**launched, 'time': 202})
        with mock.patch.object(json, 'loads', wraps=json.loads) as decode:
            current = reader.read_ranking_launch_history(300, lambda: 202)
            self.assertEqual(decode.call_count, 3)

        expected = ((pair, 201, 3),)
        self.assertEqual(tuple(current.capacity_refusal_streaks(190, 202, 18)), expected)
        self.assertEqual(tuple(before.capacity_refusal_streaks(190, 200, 6)), ((pair, 199, 6),))
        with ThreadPoolExecutor(max_workers=1) as pool:
            cold = pool.submit(reader.read_ranking_launch_history, 300, lambda: 202).result()
        self.assertEqual(tuple(cold.capacity_refusal_streaks(190, 202, 18)), expected)

    def test_cold_report_reader_leaves_valid_and_damaged_launch_indexes_untouched(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        index_path = path.with_suffix('.index.sqlite')
        row = {'time': 10, 'attempt': 'first', 'result': 'launched'}
        store.append_line(path, row)
        reader = ledger.GateSpendingReader(self.state)
        _ = reader.read_ranking_launch_history(60, lambda: 30)
        database = index_path.resolve()
        with ThreadPoolExecutor(max_workers=1) as pool:
            saved = database.read_bytes()
            paths = set(self.state.rglob('*'))
            self.assertEqual(tuple(pool.submit(reader.read_launch_history).result().records), (row,))
            self.assertEqual(set(self.state.rglob('*')), paths)
            self.assertEqual(database.read_bytes(), saved)
        damaged = b'damaged launch index'
        _ = database.write_bytes(damaged)
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(tuple(pool.submit(reader.read_launch_history).result().records), (row,))
            self.assertEqual(set(self.state.rglob('*')), paths)
            self.assertEqual(database.read_bytes(), damaged)

    def test_recent_launch_reader_checks_only_the_rows_from_the_newest_launch(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        index_path = path.with_suffix('.index.sqlite')
        old = {'time': 10, 'attempt': 'old', 'result': 'launched'}
        newest = {'time': 20, 'attempt': 'new', 'result': 'launched'}
        refused = {'time': 30, 'attempt': 'next', 'result': 'refused'}
        for row in (old, newest, refused):
            store.append_line(path, row)
        _ = ledger.GateSpendingReader(self.state).read_ranking_launch_history(60, lambda: 30)
        database = index_path.resolve()

        def damage(position: int) -> None:
            with closing(sqlite3.connect(database)) as connection, connection:
                _ = connection.execute('UPDATE rows SET seal = seal + 1 WHERE position = ?', (position,))

        damage(0)
        recent = ledger.GateSpendingReader(self.state).read_recent_launch_history()
        self.assertTrue(recent.reads_index(database))
        self.assertEqual([row for _, row in recent.window(20, 30)], [newest, refused])
        damage(2)
        rebuilt = ledger.GateSpendingReader(self.state).read_recent_launch_history()
        self.assertFalse(rebuilt.reads_index(database))
        self.assertEqual(tuple(rebuilt.records), (old, newest, refused))

    def test_cap_pricing_publishes_index_updates_after_ledger_unlock(self) -> None:
        book = ledger.CostLedger(self.state)
        path = book.launch_history_path
        index = path.with_suffix('.index.sqlite')
        first = {'time': 10, 'attempt': 'first', 'result': 'launched'}
        second = dict(first, time=20, attempt='second')
        store.append_line(path, first)
        reader = ledger.GateSpendingReader(self.state)
        self.assertEqual(tuple(reader.read_launch_history().records), (first,))
        self.assertFalse(index.exists())

        with book.locked_snapshot() as state:
            book.price_gates(state, (), 30, publish_index=True)
            self.assertFalse(index.exists())

        original_size = path.stat().st_size
        self.assertTrue(index.exists())
        with closing(sqlite3.connect(index.resolve())) as connection:
            self.assertEqual(connection.execute('SELECT size FROM source').fetchone(), (original_size,))
        store.append_line(path, second)
        self.assertEqual(tuple(reader.read_launch_history().records), (first, second))
        with book.locked_snapshot() as state:
            book.price_gates(state, (), 30, publish_index=True)
            with closing(sqlite3.connect(index.resolve())) as connection:
                self.assertEqual(connection.execute('SELECT size FROM source').fetchone(), (original_size,))

        with closing(sqlite3.connect(index.resolve())) as connection:
            self.assertEqual(connection.execute('SELECT size FROM source').fetchone(), (path.stat().st_size,))

    def test_shared_launch_index_rebuilds_after_extended_corruption(self) -> None:
        path = ledger.CostLedger(self.state).launch_history_path
        index_path = path.with_suffix('.index.sqlite')
        first = {'time': 10, 'attempt': 'first', 'result': 'launched'}
        store.append_line(path, first)
        reader = ledger.GateSpendingReader(self.state)
        _ = reader.read_ranking_launch_history(60, lambda: 30)
        inode = index_path.stat().st_ino
        error = sqlite3.DatabaseError('damaged index')
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT_INDEX
        connect = sqlite3.connect

        def open_index(database: str | Path, *, timeout: float = 5, uri: bool = False,
                       check_same_thread: bool = True) -> sqlite3.Connection:
            if uri and database != ':memory:':
                raise error
            return connect(database, timeout=timeout, uri=uri, check_same_thread=check_same_thread)

        with (mock.patch.object(sqlite3, 'connect', side_effect=open_index),
              ThreadPoolExecutor(max_workers=1) as pool):
            snapshot = pool.submit(reader.read_ranking_launch_history, 60, lambda: 30).result()

        self.assertEqual(tuple(snapshot.records), (first,))
        self.assertNotEqual(index_path.stat().st_ino, inode)

    def test_shared_launch_index_rebuilds_after_replacement_cut_and_damage(self) -> None:
        book = ledger.CostLedger(self.state)
        path = book.launch_history_path
        index = path.with_suffix('.index.sqlite')
        old = {'time': 10, 'attempt': 'old', 'result': 'launched', 'instance_type': 'm7a.4xlarge'}
        new = dict(old, time=20, attempt='new', instance_type='c7a.4xlarge')
        reader = ledger.GateSpendingReader(self.state)
        with ThreadPoolExecutor(max_workers=1) as pool:
            for change in ('replace', 'cut', 'database', 'segment'):
                with self.subTest(change=change):
                    write_text_atomic(path, json.dumps(old) + '\n' + json.dumps(new) + '\n')
                    previous = reader.read_ranking_launch_history(60, lambda: 30)
                    if change == 'replace':
                        write_text_atomic(path, json.dumps(new) + '\n')
                    elif change == 'cut':
                        _ = path.write_text(json.dumps(new) + '\n')
                    elif change == 'database':
                        _ = index.write_bytes(b'damaged launch index')
                    else:
                        with closing(sqlite3.connect(index)) as connection, connection:
                            connection.execute('UPDATE rows SET slim = ?', ('{"time": 15}',)).close()
                    expected = tuple(reversed(ledger.all_gate_launches(self.state)))
                    snapshot = pool.submit(reader.read_ranking_launch_history, 60, lambda: 30).result()
                    self.assertEqual(tuple(snapshot.records), expected)
                    self.assertEqual(set(snapshot.launches), {row['attempt'] for row in expected})
                    if change in ('replace', 'cut'):
                        # Rows stay in the journal. A replaced or cut journal makes an old snapshot unreadable.
                        with self.assertRaises(ledger.SpendingInputsChanged):
                            _ = tuple(previous.records)
                    else:
                        self.assertEqual(tuple(previous.records), (old, new))
                    self.assertEqual(index.read_bytes()[:16], b'SQLite format 3\0')

    def write_launches(self, name: str, rows: Sequence[dict[str, object]], indexed: int) -> ledger.GateSpendingReader:
        """Write the rows to a new journal. Put only the first rows in the index file."""
        directory = self.state / name
        directory.mkdir()
        path = ledger.CostLedger(directory).launch_history_path
        reader = ledger.GateSpendingReader(directory)
        for row in rows[:indexed]:
            store.append_line(path, row)
        if indexed:
            _ = reader.read_pricing_launch_history()
        for row in rows[indexed:]:
            store.append_line(path, row)
        return reader

    def cold_history(self, read: Callable[[], ledger.GateLaunchHistory], indexed: int, count: int
                     ) -> ledger.GateLaunchHistory:
        """Read in a new thread, which has no saved history, and check the source of the rows."""
        with ThreadPoolExecutor(max_workers=1) as pool:
            history = pool.submit(read).result()
        base = history.records.store.base
        self.assertEqual((base.count if base is not None else 0, len(history.records)), (indexed, count))
        return history

    def test_span_matches_a_sort_of_the_journal_and_reads_the_time_index(self) -> None:
        times = (30, 10, None, 20, 10, 30, 20)
        rows: list[dict[str, object]] = [{'result': 'refused'} if at is None else {'time': at, 'result': 'refused'}
                                         for at in times]
        plans: list[str] = []
        query = ledger._LaunchStore.rows  # pyright: ignore[reportPrivateUsage]

        def explained(launches: ledger._LaunchStore, sql: str,  # pyright: ignore[reportPrivateUsage]
                      parameters: Mapping[str, object] | None = None) -> list[tuple[object, ...]]:
            plans.extend(str(step[3]) for step in query(launches, 'EXPLAIN QUERY PLAN ' + sql, parameters))
            return query(launches, sql, parameters)

        for count, indexed in ((0, 0), (len(rows), 0), (len(rows), 4), (len(rows), len(rows))):
            reader = self.write_launches(f'span-{count}-{indexed}', rows[:count], indexed)
            # The pricing read comes last: it adds the memory rows to the index file.
            for read in (reader.read_launch_history, reader.read_pricing_launch_history):
                history = self.cold_history(read, indexed, count)
                for since, before in ((0, 40), (10, 30), (11, 31), (20, 21), (15, 20), (40, 50)):
                    timed = sorted((at, position) for position, at in enumerate(times[:count])
                                   if at is not None and since <= at < before)
                    expected = (timed[0][1], timed[-1][1]) if timed else (-1, -1)
                    with self.subTest(count=count, indexed=indexed, read=read.__name__, since=since, before=before):
                        plans.clear()
                        with mock.patch.object(ledger._LaunchStore, 'rows', explained):  # pyright: ignore[reportPrivateUsage]
                            self.assertEqual(history.span(since, before), expected)
                            with history.report_queries():
                                self.assertEqual(history.span(since, before), expected)
                        searches = [plan for plan in plans if plan.startswith(('SCAN', 'SEARCH'))]
                        self.assertEqual(bool(searches), count > 0)
                        self.assertEqual([plan for plan in searches if 'INDEX rows_at' not in plan], [])
                        self.assertEqual([plan for plan in plans if 'TEMP B-TREE' in plan], [])

    # Each outcome in the window, in time order, with the time of its launch.
    OUTCOME_PAIRS: tuple[tuple[str, object], ...] = (
        ('no-launch', None), ('modules', 13), ('retried', '14.25'), ('no-step', 16), ('early', 5), ('nightly', 15))

    def outcome_rows(self) -> list[dict[str, object]]:
        def row(at: object, attempt: str, result: str, step: str = '', **fields: object) -> dict[str, object]:
            job = {'gate_job': {'step': step, 'unit': 'fixture'}} if step else {}
            return {'time': at, 'attempt': attempt, 'result': result, 'instance_type': 'm7a.4xlarge',
                    'notes': ['not saved'], **job, **fields}

        return [
            row(5, 'early', 'launched', 'test-all', region='us-west-2'),
            row(40.125, 'early', 'finished', 'test-all', gate_s=30),
            row(12, 'retried', 'launched', 'test-all'),
            row('14.25', 'retried', 'launched', 'test-affected', instance_type='c7a.8xlarge'),
            row(20, 'no-launch', 'finished', 'test-affected', region='us-east-1'),
            row(13, 'modules', 'launched', 'test-modules'),
            row(15, 'nightly', 'launched', 'test-nightly'),
            row(16, 'no-step', 'launched'),
            row(30, 'retried', 'expired', 'test-affected'),
            row(25, 'modules', 'finished', 'test-modules'),
            row(40.125, 'nightly', 'finished', 'test-nightly'),
            row(35, 'no-step', 'finished'),
            row(9, 'before', 'finished', 'test-all'),
            row(50, 'after', 'finished', 'test-all'),
            row(22, 'refused', 'refused', 'test-all'),
        ]

    def assert_outcomes_match_the_journal(self, history: ledger.GateLaunchHistory, *, opens_journal: bool) -> None:
        def outcomes() -> tuple[run_cost.RecordedGateOutcome, ...]:
            return tuple(run_cost.recorded_gate_outcomes(history, 10, 50, 'us-east-2'))

        with mock.patch.object(ledger._LaunchStore, 'has_outcomes', return_value=False):  # pyright: ignore[reportPrivateUsage]
            expected = outcomes()
        journal = ledger._JournalRows  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(journal, '_open', autospec=True,
                               side_effect=journal._open) as opened:  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(outcomes(), expected)
            pairs = tuple((row['attempt'], launch.get('time')) for row, launch in history.outcomes_with_launches(
                10, 50, ('finished', run_cost.EXPIRED_RESULT)))
        self.assertEqual(pairs, self.OUTCOME_PAIRS if len(history.records) else ())
        self.assertEqual(opened.called, opens_journal)

    def test_saved_outcomes_match_the_journal_without_opening_it(self) -> None:
        rows = self.outcome_rows()
        for count, indexed in ((0, 0), (len(rows), 0), (len(rows), 7), (len(rows), len(rows))):
            with self.subTest(count=count, indexed=indexed):
                reader = self.write_launches(f'outcomes-{count}-{indexed}', rows[:count], indexed)
                history = self.cold_history(reader.read_launch_history, indexed, count)
                self.assert_outcomes_match_the_journal(history, opens_journal=False)

    def test_outcomes_come_from_the_journal_when_the_outcome_table_cannot_supply_them(self) -> None:
        rows = self.outcome_rows()
        for name, change, current in (
                ('no-table', 'DROP TABLE report_outcomes', False),
                ('no-mark', 'DELETE FROM report_outcomes WHERE position = -1', False),
                ('missing-outcome', 'DELETE FROM report_outcomes WHERE position = 1', True),
                ('missing-launch', 'DELETE FROM report_outcomes WHERE position = 0', True),
                ('wrong-seal', 'UPDATE report_outcomes SET seal = seal + 1 WHERE position = 1', True)):
            with self.subTest(change=name):
                reader = self.write_launches(name, rows, len(rows))
                index = ledger.CostLedger(self.state / name).launch_history_path.with_suffix('.index.sqlite')
                with closing(sqlite3.connect(index.resolve())) as connection, connection:
                    connection.execute(change).close()
                history = self.cold_history(reader.read_launch_history, len(rows), len(rows))
                self.assertEqual(history.records.store.has_outcomes(), current)
                self.assert_outcomes_match_the_journal(history, opens_journal=True)

    # Rows out of time order, repeated launches, an early finish, and times that the report skips.
    REPORT_ROWS: tuple[dict[str, object], ...] = (
        {'time': 40, 'attempt': 'late', 'result': 'launched', 'unit': 'builds', 'mode': 'gate', 'notes': ['not saved'],
         'gate_job': {'unit': 'builds', 'step': 'test-all', 'kind': 'StepJob'}, 'instance_type': 'm7a.4xlarge'},
        {'time': 10, 'attempt': 'late', 'result': 'launched', 'instance_type': 'c7a.4xlarge'},
        {'time': '12.50', 'attempt': 'early', 'result': 'finished', 'gate_s': 3},
        {'time': 11, 'attempt': 'early', 'result': 'launched', 'region': 'us-east-2', 'availability_zone': 'us-east-2a'},
        {'time': 41.5, 'attempt': 'late', 'result': 'finished', 'reason': 'finish reason'},
        {'time': 20, 'attempt': 'lost', 'result': 'fallback', 'reason': 'lost reply', 'gate_job': {'step': '', 'unit': 'tools'}},
        {'time': 21, 'attempt': 'lost', 'result': 'fallback', 'reason': 'no unit', 'gate_job': {'step': '', 'unit': ''}},
        {'time': 22, 'attempt': 'lost', 'result': 'fallback', 'gate_job': None},
        {'attempt': 'no-time', 'result': 'refused', 'reason': 'no time'},
        {'time': None, 'attempt': 'late', 'result': 'finished', 'reason': 'null time'},
        {'time': 'nan', 'attempt': 'late', 'result': 'launched', 'reason': 'nan launch'},
        {'time': 'nan', 'attempt': 'early', 'result': 'finished', 'reason': 'nan finish'},
        {'time': 'inf', 'attempt': 'early', 'result': 'finished', 'reason': 'inf finish'},
        {'time': float('inf'), 'attempt': 'refused', 'result': 'refused', 'reason': 'inf refusal'},
        {'time': -5, 'attempt': 'early', 'result': 'finished', 'reason': 'old finish'},
        {'time': 30, 'result': 'launched'},
        {'time': 31, 'attempt': 7, 'result': 'finished', 'reason': {'text': 'number attempt', 'codes': [1, 2.5]}},
        {'time': 32, 'attempt': 'refused', 'result': 'refused'},
    )

    def report_book(self, name: str, rows: Sequence[dict[str, object]]) -> ledger.CostLedger:
        directory = self.state / name
        directory.mkdir()
        book = ledger.CostLedger(directory)
        _ = book.launch_history_path.write_bytes(self.journal_lines(rows))
        return book

    @staticmethod
    def journal_lines(rows: Sequence[dict[str, object]]) -> bytes:
        return b''.join(json.dumps(row).encode() + b'\n' for row in rows)

    def append_journal(self, book: ledger.CostLedger, rows: Sequence[dict[str, object]]) -> None:
        with book.launch_history_path.open('ab') as stream:
            _ = stream.write(self.journal_lines(rows))

    @staticmethod
    def expected_report(rows: Sequence[dict[str, object]], since: float = 0) -> str:
        """Select from the full rows. JSON text also compares the key order."""
        return json.dumps(ledger._select_report_rows(((True, row) for row in rows), since))  # pyright: ignore[reportPrivateUsage]

    @staticmethod
    def read_report(book: ledger.CostLedger, since: float = 0, during: Callable[[], None] = lambda: None
                    ) -> tuple[str, bytes]:
        """Read with a new ledger in a new thread. Return the report and the journal lines that the read decoded."""
        lines: list[bytes] = []
        decode = ledger._journal_row  # pyright: ignore[reportPrivateUsage]

        def record(line: bytes) -> dict[str, object]:
            during()
            lines.append(line)
            return decode(line)

        with mock.patch.object(ledger, '_journal_row', record), ThreadPoolExecutor(max_workers=1) as pool:
            report = pool.submit(ledger.CostLedger(book.directory).report_launch_rows, since).result()
        return json.dumps(report), b''.join(lines)

    @staticmethod
    def report_index(book: ledger.CostLedger) -> Path:
        return book.launch_history_path.with_suffix('.index.sqlite')

    def saved_report_positions(self, book: ledger.CostLedger) -> list[int]:
        """Return no position when the index or its report table is missing."""
        if not self.report_index(book).exists():
            return []
        with closing(sqlite3.connect(self.report_index(book).resolve())) as connection:
            try:
                return [position for position, in cast(Iterable[tuple[int]], connection.execute(
                    'SELECT position FROM report_rows ORDER BY position'))]
            except sqlite3.OperationalError:
                return []

    def test_report_launch_rows_match_the_selection_from_the_full_journal(self) -> None:
        rows = self.REPORT_ROWS
        # The index refuses a first launch with the time nan, so that read uses the full journal.
        refused: dict[str, object] = {'time': 'nan', 'attempt': 'new', 'result': 'launched'}
        cases: tuple[tuple[str, tuple[dict[str, object], ...], int], ...] = (
            ('empty', (), 0), ('rows', rows, len(rows)), ('nan-launch', (*rows, refused), 0))
        for name, journal, saved in cases:
            book = self.report_book(name, journal)
            for since in (-10, 0, 20, 41.5, float('inf')):
                for read in ('first', 'second'):
                    with self.subTest(journal=name, since=since, read=read):
                        self.assertEqual(self.read_report(book, since)[0], self.expected_report(journal, since))
            self.assertEqual(self.saved_report_positions(book), list(range(saved)))
        self.assertEqual(ledger.CostLedger(self.state / 'missing').report_launch_rows(0), ())
        self.assertFalse((self.state / 'missing').exists())

    def test_report_launch_rows_read_only_new_journal_rows_after_the_first_call(self) -> None:
        rows = self.REPORT_ROWS
        new: dict[str, object] = {'time': 50, 'attempt': 'next', 'result': 'launched', 'reason': 'new row'}
        book = self.report_book('append', rows)
        self.assertEqual(self.read_report(book)[0], self.expected_report(rows))
        self.assertEqual(self.read_report(book), (self.expected_report(rows), b''))
        with mock.patch.object(ledger, '_journal_row', side_effect=AssertionError('journal row')):
            self.assertEqual(json.dumps(book.report_launch_rows(0)), self.expected_report(rows))

        # Make the first row unreadable. A read of the old part then fails.
        with book.launch_history_path.open('r+b') as stream:
            _ = stream.write(b'damaged')
        self.append_journal(book, (new,))
        report, lines = self.read_report(book)
        self.assertEqual(report, self.expected_report((*rows, new)))
        self.assertEqual(set(lines.splitlines(keepends=True)), {self.journal_lines((new,))})
        self.assertEqual(self.read_report(book), (report, b''))

    def test_report_rows_heal_after_an_older_program_adds_index_rows(self) -> None:
        rows = self.REPORT_ROWS
        book = self.report_book('behind', rows[:3])
        _ = self.read_report(book)
        self.append_journal(book, rows[3:])
        # An index update by a pricing read leaves the report table behind, as in an older program.
        with ThreadPoolExecutor(max_workers=1) as pool:
            _ = pool.submit(ledger.GateSpendingReader(book.directory).read_pricing_launch_history).result()
        self.assertEqual(self.saved_report_positions(book), [0, 1, 2])
        self.assertEqual(self.read_report(book), (self.expected_report(rows), self.journal_lines(rows[3:])))
        self.assertEqual(self.saved_report_positions(book), list(range(len(rows))))
        self.assertEqual(self.read_report(book), (self.expected_report(rows), b''))

    def test_a_report_index_update_keeps_the_outcome_table_current_for_the_page(self) -> None:
        rows = self.REPORT_ROWS
        book = self.report_book('page', rows[:3])
        _ = self.read_report(book)
        database = self.report_index(book).resolve()
        self.append_journal(book, rows[3:])
        _ = self.read_report(book)
        reader = ledger.GateSpendingReader(book.directory)
        history = self.cold_history(reader.read_page_launch_history, len(rows), len(rows))
        self.assertTrue(history.records.store.has_outcomes())
        # A page read rebuilds the index in a new file when the outcome table is behind.
        self.assertEqual(self.report_index(book).resolve(), database)
        self.assertEqual(self.read_report(book), (self.expected_report(rows), b''))

    def test_report_rows_heal_after_damage_to_their_table(self) -> None:
        rows = self.REPORT_ROWS
        expected = self.expected_report(rows)
        for name, change, read in (
                ('no-table', 'DROP TABLE report_rows', rows),
                ('missing-row', 'DELETE FROM report_rows WHERE position = 1', rows[1:2]),
                ('damaged-body', "UPDATE report_rows SET body = '{}' WHERE position = 1", rows[1:2])):
            with self.subTest(change=name):
                book = self.report_book(name, rows)
                _ = self.read_report(book)
                with closing(sqlite3.connect(self.report_index(book).resolve())) as connection, connection:
                    connection.execute(change).close()
                self.assertEqual(self.read_report(book), (expected, self.journal_lines(read)))
                self.assertEqual(self.read_report(book), (expected, b''))

    def check_report_table_rebuild(self, book: ledger.CostLedger, database: Path) -> None:
        """Check that one call replaces the index, the next call fills the table, and later calls use it."""
        rows = self.REPORT_ROWS
        full_read = self.expected_report(rows), self.journal_lines(rows)
        self.assertEqual(self.read_report(book), full_read)
        self.assertNotEqual(self.report_index(book).resolve(), database)
        self.assertEqual(self.saved_report_positions(book), [])
        self.assertEqual(self.read_report(book), full_read)
        self.assertEqual(self.saved_report_positions(book), list(range(len(rows))))
        self.assertEqual(self.read_report(book), (self.expected_report(rows), b''))

    def test_report_rows_heal_after_damage_to_a_page_of_their_table(self) -> None:
        book = self.report_book('damaged-page', self.REPORT_ROWS)
        _ = self.read_report(book)
        database = self.report_index(book).resolve()
        with closing(sqlite3.connect(database)) as connection:
            # Move all saved pages from the WAL to the database file before the damage.
            connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').close()
            size, = cast(tuple[int], connection.execute('PRAGMA page_size').fetchone())
            page, = cast(tuple[int], connection.execute(
                "SELECT rootpage FROM sqlite_schema WHERE name = 'report_rows'").fetchone())
        with database.open('r+b') as stream:
            _ = stream.seek((page - 1) * size)
            _ = stream.write(b'\xff' * size)
        self.check_report_table_rebuild(book, database)

    def test_report_rows_heal_after_a_change_of_their_table_columns(self) -> None:
        for name, columns in (('one-column', 'position INTEGER PRIMARY KEY'),
                              ('other-name', 'position INTEGER PRIMARY KEY, stop INTEGER, body TEXT, digest INTEGER')):
            with self.subTest(columns=name):
                book = self.report_book(name, self.REPORT_ROWS)
                _ = self.read_report(book)
                database = self.report_index(book).resolve()
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute('DROP TABLE report_rows').close()
                    connection.execute(f'CREATE TABLE report_rows ({columns})').close()
                self.check_report_table_rebuild(book, database)

    def test_a_change_of_the_report_field_list_reads_all_old_rows_again(self) -> None:
        rows = self.REPORT_ROWS
        book = self.report_book('field-list', rows)
        _ = self.read_report(book)
        self.assertEqual(self.read_report(book), (self.expected_report(rows), b''))
        with mock.patch.object(ledger, '_REPORT_ROW_FIELDS_TEXT', 'changed field list'):
            self.assertEqual(self.read_report(book), (self.expected_report(rows), self.journal_lines(rows)))
            self.assertEqual(self.read_report(book), (self.expected_report(rows), b''))

    def test_report_launch_rows_survive_a_damaged_index(self) -> None:
        rows = self.REPORT_ROWS
        book = self.report_book('damaged-index', rows)
        _ = self.read_report(book)
        with closing(sqlite3.connect(self.report_index(book).resolve())) as connection, connection:
            connection.execute('DELETE FROM report_rows WHERE position = 1').close()
            connection.execute('UPDATE rows SET digest = digest + 1 WHERE position = 1').close()
        self.assertEqual(self.read_report(book), (self.expected_report(rows), self.journal_lines(rows)))
        _ = self.report_index(book).resolve().write_bytes(b'damaged launch index')
        self.assertEqual(self.read_report(book)[0], self.expected_report(rows))
        self.assertEqual(self.read_report(book), (self.expected_report(rows), b''))

    def test_report_launch_rows_save_nothing_while_a_lock_is_busy(self) -> None:
        rows = self.REPORT_ROWS
        cold, warm = self.report_book('cold', rows), self.report_book('warm', rows[:3])
        _ = self.read_report(warm)
        self.append_journal(warm, rows[3:])
        for book, saved in ((cold, []), (warm, [0, 1, 2])):
            with self.subTest(book=book.directory.name):
                with book.launch_history_path.with_suffix('.index.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.assertEqual(self.read_report(book)[0], self.expected_report(rows))
                    self.assertEqual(self.saved_report_positions(book), saved)
                _ = self.read_report(book)
                self.assertEqual(self.saved_report_positions(book), list(range(len(rows))))

        # A caller with the ledger lock does not wait for the save.
        locked = self.report_book('locked', rows)
        with locked.locked_snapshot():
            self.assertEqual(json.dumps(locked.report_launch_rows(0)), self.expected_report(rows))
        self.assertEqual(self.saved_report_positions(locked), [])

    def test_a_report_row_fill_holds_no_lock_and_saves_nothing_after_a_journal_change(self) -> None:
        rows = self.REPORT_ROWS
        new: dict[str, object] = {'time': 50, 'attempt': 'next', 'result': 'launched'}
        book = self.report_book('fill', rows)
        _ = ledger.GateSpendingReader(book.directory).read_pricing_launch_history()
        reads = 0

        def append_during_the_fill() -> None:
            nonlocal reads
            with exclusive(book.launch_history_path.with_suffix('.index.lock'), wait=False) as lock:
                self.assertIs(lock, LockResult.ACQUIRED)
            if not reads:
                self.append_journal(book, (new,))
            reads += 1

        self.assertEqual(self.read_report(book, during=append_during_the_fill),
                         (self.expected_report(rows), self.journal_lines(rows)))
        self.assertEqual(self.saved_report_positions(book), [])
        self.assertEqual(self.read_report(book)[0], self.expected_report((*rows, new)))
        self.assertEqual(self.saved_report_positions(book), list(range(len(rows) + 1)))

    def test_an_unreadable_new_row_fails_the_report_read_as_a_full_read(self) -> None:
        book = self.report_book('unreadable', self.REPORT_ROWS)
        _ = self.read_report(book)
        with book.launch_history_path.open('a') as stream:
            _ = stream.write('not json\n')
        with self.assertRaises(ValueError) as full:
            _ = book.launches()
        with self.assertRaises(ValueError) as report:
            _ = book.report_launch_rows(0)
        self.assertEqual((type(report.exception), str(report.exception)), (type(full.exception), str(full.exception)))

    def test_pricing_cache_detects_a_launch_time_rewritten_as_a_boolean(self) -> None:
        book = ledger.CostLedger(self.state)
        with book.transaction():
            pass
        reader = ledger.GateSpendingReader(self.state)
        row = {'time': 1, 'attempt': 'fixture', 'result': 'launched', 'instance_type': 'm7a.4xlarge'}
        write_text_atomic(book.launch_history_path, json.dumps(row) + '\n')
        _ = reader.read_snapshot()
        write_text_atomic(book.launch_history_path, json.dumps({**row, 'time': True}) + '\n')
        with self.assertRaisesRegex(ValueError, "could not convert string to float"):
            _ = reader.read_snapshot()

    def test_history_reassembles_rows_across_blocks_and_ignores_partial_rows(self) -> None:
        path = self.state / 'cloud-gate-launches.jsonl'
        recent = dict(time=100, result='finished', padding='x' * 70000)
        _ = path.write_text(json.dumps(dict(time=1)) + '\n' + json.dumps(recent) + '\n{"time":')
        self.assertEqual(ledger.recent_gate_launches(self.state, 100), (recent,))


    def test_all_gate_launches_reads_every_row_and_skips_a_damaged_row(self) -> None:
        rows = [dict(time=1, result='launched'), dict(time=100, result='refused')]
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(
            json.dumps(rows[0]) + '\n{"time":\n' + json.dumps(rows[1]) + '\n')
        self.assertEqual(ledger.all_gate_launches(self.state), tuple(reversed(rows)))
        self.assertEqual(ledger.all_gate_launches(self.root / 'absent'), ())

if __name__ == "__main__":
    _ = unittest.main()
