"""Render AWS costs, wait estimates, and peer exchange evidence."""
from __future__ import annotations
from scripts.lint.memory_test_support import write_config_fixture

from contextlib import closing, redirect_stderr
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
import time
from typing import cast, override
from unittest import mock
import unittest

from scripts.buildlog import aws_report, index
from scripts.buildlog import mac_outcome
from scripts.buildlog import report
from scripts.buildlog import record
from scripts.buildlog import store
from scripts.buildlog import sync
from scripts.buildlog.test_index import use_test_log

use_test_log()

from scripts.aws_target import aws_page, config as aws_config, ledger, measurement, run_cost
from scripts.aws_target.ledger_test_support import account_fixture_path, numeric_settings, write_settled_bill
from scripts.aws_target.measurement_test_support import DAY, MIDNIGHT, NOW, MeasurementFixture, narrow, read_only_evidence
from scripts.aws_target.spend import Spend


class AwsReportTests(MeasurementFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(
            registry.read_text()
            + "# whole: 0..10\nvault.lock_retries=5\n"
            + "# range: 0..5\nvault.lock_retry_delay_s=3\n")
        self.state: Path = self.root / ".local/state/build-targets/aws"
        self.seed_cost()
        _ = write_config_fixture(self.root / "build_steps.conf", "names.gate=gate\n")
        mac_settings = self.root / "mac_test.conf"
        source = mac_settings.read_text().splitlines()
        _ = mac_settings.write_text("\n".join(
            "host=fixture-mac" if line.startswith("host=") else line for line in source) + "\n")
        _ = (self.root / "max_test.conf").write_text("host=fixture-max\n")
        _ = cast(object, self.enterContext(mock.patch.object(store, "host_name", return_value="natedev")))
        _ = cast(object, self.enterContext(mock.patch.object(time, "time", return_value=float(NOW))))

    def render(self, day: str = DAY, *, allow_private_history: bool = False) -> str:
        _ = index.update()
        with (closing(index.read_only()) as connection,
              read_only_evidence(self, self.root, allow_private_history=allow_private_history)):
            output = report.report(connection, day)
        return output

    def add_spare_peer(self) -> None:
        path = self.root / 'build_targets.conf'
        _ = path.write_text(path.read_text().replace('targets=natedev,mac', 'targets=natedev,mac,spare')
            + 'kind.spare=ssh\nplatform.spare=linux\nsettings.spare=spare.conf\n')
        _ = (self.root / 'spare.conf').write_text('host=fixture-spare\n')

    def exchange(self, target: str, *, ok: bool, at: int) -> None:
        host = "fixture-spare" if target == "spare" else "fixture-mac"
        with mock.patch.object(time, "time", return_value=float(at)):
            sync.write_status(host, ok, target)

    def peer_line(self, output: str, target: str) -> str:
        return next(line for line in output.splitlines() if f"{target} (" in line)

    def test_read_only_evidence_rejects_changes_outside_index_wal_sidecars(self) -> None:
        _ = index.update()
        database = index.index_path()
        paths = (database, self.root / "evidence", Path(str(database) + index.INDEX_SIDECAR_SUFFIXES[0]),
                 self.root / (database.name + index.INDEX_SIDECAR_SUFFIXES[1]))
        for path in paths:
            with self.subTest(path=path.relative_to(self.root)), self.assertRaises(AssertionError):
                with read_only_evidence(self, self.root):
                    with path.open("ab") as handle:
                        _ = handle.write(b"x")

    def test_legacy_local_hosts_match_sql_and_python_classification(self) -> None:
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(registry.read_text().replace(
            "sync.hosts.natedev=natedev", "sync.hosts.natedev=natedev,local-alias")
            + "kind.worker=local\nplatform.worker=linux\nsync.hosts.worker=worker-host\n")
        _ = registry.write_text(registry.read_text().replace("targets=natedev,mac", "targets=natedev,worker,mac"))
        identity = record.local_step_identity()
        self.assertEqual(set(identity.hosts), {"natedev", "local-alias", "worker-host"})
        for number, host in enumerate((*identity.hosts, "aws-build")):
            self.write_records(self.local_step(f"legacy-{number}", 60, 10, host=host, target=""))
        _ = index.update()
        with closing(index.read_only()) as connection:
            selected = {row[0] for row in cast(list[tuple[str]], connection.execute(
                "SELECT host FROM steps WHERE " + mac_outcome.natedev_step_predicate()).fetchall())}
        expected = {host for host in (*identity.hosts, "aws-build") if record.is_local_step("", host, "verify")}
        self.assertEqual(selected, expected)
        self.assertEqual(selected, set(identity.hosts))
        for number, host in enumerate(identity.hosts):
            self.write_records(self.local_step(f"legacy-linux-{number}", 60, 10,
                                               host=host, target="", caller="verify-linux"))
        _ = index.update()
        with closing(index.read_only()) as connection:
            linux_selected = {row[0] for row in cast(list[tuple[str]], connection.execute(
                "SELECT host FROM steps WHERE caller='verify-linux' AND "
                + mac_outcome.natedev_step_predicate()).fetchall())}
        linux_expected = {host for host in identity.hosts if record.is_local_step("", host, "verify-linux")}
        self.assertEqual(linux_selected, linux_expected)
        self.assertEqual(linux_selected, set())

    def test_report_prints_each_mac_peer_state_once(self) -> None:
        self.exchange("mac", ok=True, at=NOW - 180)
        output = self.render()
        self.assertEqual(sum(line.startswith("- mac (fixture-mac):") for line in output.splitlines()), 1)
        self.assertNotIn("Mac rows as of", output)

    def test_report_renders_one_aws_section_without_target_registration(self) -> None:
        registry = self.root / "build_targets.conf"
        fixture = registry.read_text()
        shipped = (Path(__file__).resolve().parents[2] / 'config/build_targets.conf').read_text()
        for source, configuration in (('fixture', fixture), ('shipped', shipped)):
            with self.subTest(configuration=source):
                _ = registry.write_text(configuration)
                original = self.render()
                self.assertIn("### AWS\n", original)
                self.assertIn("**Today (UTC 2026-01-15, estimate): $2.00", original)
                self.assertEqual(original.count("**Today (UTC"), 1)
                self.assertLess(original.index("### Mac\n"), original.index("### AWS\n"))
                self.assertLess(original.index("### AWS\n"), original.rindex("Mac copies: none started."))
        account_home = self.root / 'account'
        account = account_fixture_path(account_home)
        account.parent.mkdir(parents=True)
        _ = account.write_bytes(self.settings.read_bytes())
        numeric_settings(account, {'daily_limit_usd': '7'})
        numeric_settings(self.root / 'aws_target.conf', {'daily_limit_usd': '1'})
        account_environment = {'HOME': str(account_home), 'BUILD_TARGETS_STATE_DIR': str(self.state.parent)}
        with self.subTest(settings='installed account'), mock.patch.dict(os.environ, account_environment):
            output = self.render()
            self.assertIn('of the $7.00 daily limit', output)
            self.assertIn('**Today (UTC 2026-01-15, estimate):', output)
            self.assertNotIn('AWS measurement unavailable', output)

    def test_instrument_counts_use_targets_while_samples_use_local_hosts(self) -> None:
        self.write_records(
            self.local_step("local-target", 0, 10, host="elsewhere", slice="none"),
            self.local_step("remote-target", 0, 10, host="natedev", target="aws", slice="fallback"),
            self.call("local-kill", host="elsewhere", target="natedev", mem_kills=1, mem_kill_stopped=0),
            self.call("remote-kill", host="natedev", target="aws", mem_kills=1, mem_kill_stopped=0),
            {"kind": "sample", "v": 1, "host": "natedev", "at": store.utc_iso(NOW),
             "mem_used_bytes": 1024, "swap_used_bytes": 0, "sccache_in_service": False},
            {"kind": "sample", "v": 1, "host": "elsewhere", "at": store.utc_iso(NOW),
             "mem_used_bytes": 1024, "swap_used_bytes": 0, "sccache_in_service": False},
        )
        output = self.render()
        self.assertIn("unsliced steps: 1 never tried a scope", output)
        self.assertNotIn("fell back to a plain run", output)
        self.assertIn("memory kills: 1 calls passed after a re-run", output)
        self.assertIn("sccache outside its service: 1 min", output)

    def test_aws_call_with_empty_mac_outcome_stays_out_of_local_summaries(self) -> None:
        self.write_records(
            self.call("local", build_s=10, token_wait_s=60, cached=False),
            self.call("remote", target="aws", mac="", build_s=90000, token_wait_s=90000, cached=False),
        )
        _ = index.update()
        with closing(index.read_only()) as connection:
            output = "\n".join(report.test_builds_section(connection, DAY))
            token, _ = report.build_folder_waits(connection, DAY)
        self.assertIn("10.0 s", output)
        self.assertEqual([row[0] for row in token.waits], [60.0])

    def test_mixed_host_report_uses_the_required_lead_and_preserves_negative_run_savings(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', 'sync.hosts.aws=aws-build\n')
        self.comparison_rows()
        self.write_records(self.attempt(), self.call("fallback-call"), self.remote_step(target=""))
        output = self.render()
        self.assertIn("### AWS", output)
        self.assertIn("- AWS: up 2.00 h, 1 steps, about 0.08 h of queue wait saved for $2.00 ($24.00 per saved hour, estimated).", output)
        self.assertIn("- Estimated run time saved: -0.01 h", output)
        self.assertNotIn("go-live", output)

    def test_missing_comparisons_show_unavailable_instead_of_a_saving(self) -> None:
        self.write_records(self.attempt(), self.call("fallback-call"), self.remote_step())
        output = self.render()
        self.assertIn("queue wait saved unavailable", output)
        self.assertIn("cost per saved hour unavailable", output)
        self.assertIn("Estimated run time saved: unavailable", output)

    def test_missing_remote_duration_shows_an_unavailable_comparison(self) -> None:
        self.comparison_rows()
        self.write_records(self.attempt(), self.call("fallback-call"), self.remote_step(duration_s=None))
        output = self.render()
        self.assertIn("AWS: up 2.00 h, 1 steps", output)
        self.assertIn("Estimated run time saved: unavailable", output)

    def test_empty_usage_handles_zero_saved_hours_without_a_ratio(self) -> None:
        output = self.render()
        self.assertNotIn('AWS: up ', output)
        self.assertNotIn('Estimated run time saved:', output)
        self.assertIn('**Today (UTC 2026-01-15, estimate): $2.00 of the $20.00 daily limit. 0 gate runs.**', output)

    def test_spend_report_reads_archived_gate_cost(self) -> None:
        book = ledger.CostLedger(self.state)
        closed = ledger.GateReservation('closed-report-gate', NOW - 3600, NOW + 1, Decimal(1), Decimal(0),
                                        ledger.GateTerminated(NOW, 'i-report'), 'm7a.4xlarge', region='us-east-2')
        with book.transaction() as state:
            state.gate_reservations.append(closed)
        before = self.render()
        self.assertIn('1 gate runs.', before)
        staging = self.root / 'compact'
        book.stage_gate_start(staging, self.settings, NOW)
        for name in (ledger.GATE_BOOKING_HISTORY_NAME, book.path.name):
            _ = (staging / name).replace(self.state / name)
        self.assertEqual(self.render(), before)

    def test_aws_section_groups_bill_and_today_estimate_with_notes(self) -> None:
        numeric_settings(self.settings, {'cost_explorer_interval_seconds': '1'})
        spends = (
            ledger.DailySpend('2026-01-14', 'AWS bill', (
                ledger.SpendGroupCost('gate compute at 32 CPU', Decimal('.30')),
                ledger.SpendGroupCost('compute at 16 CPU', Decimal('.20')),
                ledger.SpendGroupCost('storage', Decimal('.40')),
                ledger.SpendGroupCost('public IPv4', Decimal('.10')),
                ledger.SpendGroupCost('data transfer', Decimal('.05')),
                ledger.SpendGroupCost('other', Decimal('.05'))), 2, Decimal('.02')),
            ledger.DailySpend(DAY, 'estimated from the newest bill', (
                ledger.SpendGroupCost('gate compute at 32 CPU', Decimal('.10')),
                ledger.SpendGroupCost('storage', Decimal('.20')),
                ledger.SpendGroupCost('public IPv4', Decimal('.03')),
                ledger.SpendGroupCost('other', Decimal('.02'))), 2, Decimal('.04')))
        reading = ledger.ChargeRead('2026-01-14', NOW, MIDNIGHT - 86400, MIDNIGHT,
            Decimal('1.10'), Decimal(0), Decimal('.02'), (
                # A us-east-1 usage type has no region prefix; the runs have no region, so they ran in the home region.
                ledger.UsageTypeCost('SpotUsage:m7a.8xlarge', Decimal('.30'), Decimal('.1'), 'Hrs'),))
        write_settled_bill(self.state, reading, self.settings)
        events: list[dict[str, object]] = []
        for attempt, mode, at, box_s, gate_s in (
            ('merge-bill', 'gate', MIDNIGHT - 3600, 120, 60),
            ('target-bill', 'test-affected', MIDNIGHT - 3600, 60, 30),
            ('merge-today', 'gate', NOW, 90, 45),
            ('target-today', 'test-affected', NOW, 30, 15),
        ):
            row: dict[str, object] = {'attempt': attempt, 'instance_type': 'm7a.8xlarge', 'mode': mode}
            events.extend(({**row, 'time': at - box_s, 'result': 'launched'},
                           {**row, 'time': at, 'result': 'finished', 'gate_s': gate_s}))
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in events))
        with mock.patch.object(ledger.CostLedger, 'spend_days', return_value=spends), \
             mock.patch.dict(os.environ, {'USER_ZONE': 'America/New_York'}):
            output = self.render()
        section = output.split('### AWS\n', 1)[1].split('Mac copies:', 1)[0]
        self.assertTrue(section.startswith('\n**Today (UTC 2026-01-15, estimate): $0.39 of the $20.00 daily limit. 2 gate runs.**\n\n'))
        today = '| 2026-01-15 | $0.39 | $0.10 | $0.00 | $0.00 | $0.20 | $0.09 | 2 | estimate |'
        bill = '| 2026-01-14 | $1.10 | $0.30 | $0.20 | $0.00 | $0.40 | $0.20 | 2 | bill |'
        self.assertIn(today, section)
        self.assertIn(bill, section)
        self.assertLess(section.index(today), section.index(bill))
        self.assertEqual(section.count('\n|---'), 3)
        self.assertIn('| All shown days | 2 | 0m 52s | 1m 45s | 2 | 0m 22s | 0m 45s | $0.1500 |', section)
        self.assertIn('\n\n- Bill read 2026-01-15 07:00 EST. Ledger query fees for these days: $0.06.\n', section)
        self.assertEqual(section.count('- Spot compute can include the older Spot builder.'), 1)
        self.assertNotIn('Spot cost can include the older builder', section)
        self.assertEqual(section.count('- Source:'), 1)
        self.assertNotIn('AWS: up ', section)
        self.assertNotIn('Median test time:', section)
        self.assertNotIn('daily allocation', section)
        self.assertEqual(aws_report.daily_spend_lines([], Decimal(20), DAY), ['No spend days.', ''])
        with mock.patch.object(ledger, 'SPEND_GROUPS', ('renamed compute', *ledger.SPEND_GROUPS[1:])):
            renamed = ledger.DailySpend(DAY, 'AWS bill', (
                ledger.SpendGroupCost(ledger.SPEND_GROUPS[0], Decimal('.30')),), 1)
            self.assertIn('| 2026-01-15 | $0.30 | $0.30 | $0.00 | $0.00 | $0.00 | $0.00 | 1 | bill |',
                          aws_report.daily_spend_lines([renamed], Decimal(20), DAY))
        print('AWS layout fixture:\n### AWS\n' + section)

    def test_daily_spend_headline_and_details_include_the_estimated_fee(self) -> None:
        spend = ledger.DailySpend(DAY, 'estimated from configured prices', (
            ledger.SpendGroupCost(ledger.SPEND_GROUPS[0], Decimal('0.10')),
            ledger.SpendGroupCost('storage', Decimal('0.20')),
            ledger.SpendGroupCost('other', Decimal('0.05')),), 2, Decimal('0.04'))
        lines = aws_report.daily_spend_lines([spend], Decimal(20), DAY)
        with self.subTest(line='headline'):
            self.assertEqual(lines[0], f'**Today (UTC {DAY}, estimate): $0.39 of the $20.00 daily limit. 2 gate runs.**')
        with self.subTest(line='row'):
            self.assertEqual(lines[4], f'| {DAY} | $0.39 | $0.10 | $0.00 | $0.00 | $0.20 | $0.09 | 2 | estimate |')

    def test_spend_analysis_forecasts_the_month_from_billed_days(self) -> None:
        def spend(day: str, source: str, gate: str, storage: str) -> ledger.DailySpend:
            return ledger.DailySpend(day, source, (ledger.SpendGroupCost(ledger.SPEND_GROUPS[0], Decimal(gate)),
                                                   ledger.SpendGroupCost('storage', Decimal(storage))), 1)
        spends = [spend('2026-01-15', 'estimated from the newest bill', '1', '0'),
                  spend('2026-01-14', 'AWS bill', '3', '1'), spend('2026-01-13', 'AWS bill', '1', '1'),
                  spend('2025-12-31', 'AWS bill', '9', '1')]
        booked = replace(spends[1], parts=ledger.SpendParts(booked_outside=Decimal('.50')))
        with_booking = [spends[0], booked, *spends[2:]]
        today = date(2026, 1, 15)
        limit = Decimal(100)
        for case, days, pace_days, total, forecast, pace, share, sample in (
            ('two billed days', spends, 2, '7.00', '57.00', '3.00', '67%', 'the last 2 days with a bill'),
            ('outside booking', with_booking, 2, '7.50', '61.75', '3.25', '62%', 'the last 2 days with a bill'),
            ('one billed day', spends, 1, '7.00', '74.00', '4.00', '75%', 'the last day with a bill'),
        ):
            with self.subTest(case=case):
                lines = report.spend_analysis(days, limit, today, pace_days)
                data = aws_page.spend_data(Spend(tuple(days), Decimal(20), limit), NOW, pace_days)
                month_tile = data['tiles'][2]
                shown_total = month_tile['usd']
                with self.subTest(check='same month total'):
                    self.assertIn(f'**Month to date (UTC 2026-01): {shown_total} of ', lines[0])
                    self.assertIn({'label': 'Total', 'usd': shown_total, 'kind': 'total'}, month_tile.get('breakdown', []))
                self.assertEqual(lines[0], f'**Month to date (UTC 2026-01): ${total} of the $100.00 monthly limit. '
                                 + f'Month forecast: ${forecast} at ${pace} a day, the average of {sample}.**')
                self.assertIn(f'32-CPU gate compute is {share} of the spend on those days.', lines)
        self.assertEqual(report.spend_analysis(spends[:1], limit, today, 2), [])

    def test_daily_totals_include_outside_bookings_and_sum_to_month_to_date(self) -> None:
        spends = (
            ledger.DailySpend(DAY, 'estimated from configured prices', (
                ledger.SpendGroupCost('storage', Decimal('2.00')),), 1,
                parts=ledger.SpendParts(booked_outside=Decimal('0.50'))),
            ledger.DailySpend('2026-01-14', 'AWS bill', (
                ledger.SpendGroupCost('storage', Decimal('1.00')),), 1),
        )
        with mock.patch.object(ledger.CostLedger, 'spend_days', return_value=spends):
            output = self.render()
        table = output.split('| Source |\n', 1)[1].split('\n\n', 1)[0]
        totals = [Decimal(line.split('|')[2].strip().removeprefix('$'))
                  for line in table.splitlines() if line.startswith('| 2026-01-')]
        self.assertEqual(totals, [Decimal('2.50'), Decimal('1.00')])
        self.assertIn(f'| {DAY} | $2.50 | $0.00 | $0.00 | $0.00 | $2.00 | $0.50 | 1 | estimate |', table)
        self.assertIn(f'**Month to date (UTC 2026-01): ${sum(totals):.2f} of ', output)

    def test_daily_spend_shows_every_month_estimate_day(self) -> None:
        spends = tuple(
            ledger.DailySpend(day, source, (ledger.SpendGroupCost('storage', Decimal('1')),), 1, Decimal(0))
            for day, source in (
                ('2026-01-12', 'AWS bill'),
                ('2026-01-14', 'estimated from the newest bill'),
                ('2026-01-10', 'estimated from the newest bill'),
                ('2025-12-30', 'estimated from the newest bill'),
                ('2026-01-15', 'estimated from the newest bill'),
                ('2026-01-13', 'AWS bill'),
            ))
        with mock.patch.object(ledger.CostLedger, 'spend_days', return_value=spends):
            for day, expected_days in (
                (DAY, ('2026-01-15', '2026-01-14', '2026-01-13', '2026-01-12', '2026-01-10')),
                ('2026-01-14', ('2026-01-14', '2026-01-13', '2026-01-12', '2026-01-10')),
            ):
                with self.subTest(day=day):
                    output = self.render(day)
                    table = output.split('| Source |\n', 1)[1].split('\n\n', 1)[0]
                    rows = [line for line in table.splitlines() if line.startswith('| 2026-')]
                    self.assertEqual(rows, [
                        f'| {at} | $1.00 | $0.00 | $0.00 | $0.00 | $1.00 | $0.00 | 1 | '
                        + ('bill' if at in ('2026-01-12', '2026-01-13') else 'estimate') + ' |'
                        for at in expected_days])
                    self.assertNotIn('2025-12-30', table)
                    self.assertEqual(output.count('Spot compute can include the older Spot builder.'), 1)
                    self.assertNotIn('Spot cost can include the older builder', output)
                    if day == DAY:
                        self.assertIn('**Today (UTC 2026-01-15, estimate): $1.00', output)

    def test_gate_type_comparison_uses_finished_times_and_billed_days_in_the_window(self) -> None:
        numeric_settings(self.root / 'aws_target.conf', {'gate_type_window_days': '2'})
        numeric_settings(self.settings, {'cost_explorer_interval_seconds': '1'})
        launches: list[dict[str, object]] = []
        for attempt, size, mode, at, box_s, gate_s in (
            ('merge-m', 'm7a.8xlarge', 'gate', MIDNIGHT - 3600, 100, 60),
            ('target-m', 'm7a.8xlarge', 'test-affected', MIDNIGHT - 3600, 200, 30),
            ('merge-c', 'c7a.8xlarge', 'gate', MIDNIGHT - 3600, 300, 180),
            ('target-c', 'c7a.8xlarge', 'test-affected', MIDNIGHT - 3600, 100, 90),
            ('unbilled-m', 'm7a.8xlarge', 'gate', NOW, 600, 120),
            ('unbilled-c', 'c7a.8xlarge', 'test-affected', NOW, 400, 150),
            ('old', 'old.8xlarge', 'gate', MIDNIGHT - 86401, 100, 90),
            ('future', 'future.8xlarge', 'test-affected', MIDNIGHT + 86400, 100, 90),
        ):
            launches.extend((
                {'time': at - box_s, 'attempt': attempt, 'instance_type': size, 'mode': mode, 'result': 'launched',
                 'region': 'us-east-2'},
                {'time': at, 'attempt': attempt, 'instance_type': size, 'mode': mode, 'result': 'finished', 'gate_s': gate_s}))
        launches.extend((
            {'time': NOW, 'instance_type': 'legacy.8xlarge', 'result': 'finished', 'gate_s': 10},
            {'time': NOW, 'attempt': 'orphan', 'instance_type': 'orphan.8xlarge', 'mode': 'gate', 'result': 'finished', 'gate_s': 30},
            {'time': NOW - 60, 'attempt': 'legacy-launch', 'instance_type': 'orphan.8xlarge', 'result': 'launched'},
            {'time': NOW, 'attempt': 'legacy-launch', 'instance_type': 'orphan.8xlarge', 'mode': 'test-affected', 'result': 'finished', 'gate_s': 30},
            {'time': NOW, 'instance_type': 'refused.8xlarge', 'mode': 'test-affected', 'result': 'refused',
             'error_code': 'InsufficientSpotCapacity', 'region': 'us-east-2'},
            {'time': NOW, 'instance_type': 'refused.8xlarge', 'mode': 'test-affected', 'result': 'refused',
             'error_code': 'InsufficientSpotCapacity', 'region': 'us-east-2'}))
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in reversed(launches)))
        usage = (ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('.20'), Decimal('.25'), 'Hrs'),
                 ledger.UsageTypeCost('USW2-SpotUsage:m7a.8xlarge', Decimal('.10'), Decimal('.25'), 'Hrs'),
                 ledger.UsageTypeCost('USE2-SpotUsage:c7a.8xlarge', Decimal('.90'), Decimal('.5'), 'Hrs'),
                 ledger.UsageTypeCost('USE2-SpotUsage:excluded.8xlarge', Decimal('10'), Decimal('5'), 'Hrs'))
        for days_ago in (1, 2):
            at = MIDNIGHT - days_ago * 86400
            day = datetime.fromtimestamp(at, UTC).date().isoformat()
            reading = ledger.ChargeRead(day, NOW, at, at + 86400, Decimal('11.20'), Decimal(0), Decimal(0), usage)
            write_settled_bill(self.state, reading, self.settings)
        output = self.render()
        # The runs launched in us-east-2, so the USW2 bill goes to no run.
        self.assertIn('| Machine type | Gates | Targeted tests | All runs |', output)
        self.assertIn('| m7a.8xlarge | $0.0667 per run (2) | $0.1333 per run (1) | $0.1000 per run (3) |', output)
        self.assertIn('| c7a.8xlarge | $0.6750 per run (1) | $0.2250 per run (2) | $0.4500 per run (3) |', output)
        self.assertIn('| All types | $0.3708 per run (3) | $0.1792 per run (3) | $0.2750 per run (6) |', output)
        self.assertNotIn('Median test time:', output)
        self.assertIn('| All shown days | 3 | 2m 0s | 5m 0s | 3 | 1m 30s | 3m 20s | $0.2750 |', output)
        self.assertIn('| 2026-01-15 | 1 | 2m 0s | 10m 0s | 1 | 2m 30s | 6m 40s | not billed yet |', output)
        self.assertIn('| 2026-01-14 | 2 | 2m 0s | 3m 20s | 2 | 1m 0s | 2m 30s | $0.2750 |', output)
        self.assertLess(output.index('| 2026-01-15 |'), output.index('| 2026-01-14 |'))
        for size in ('legacy.8xlarge', 'old.8xlarge', 'future.8xlarge', 'refused.8xlarge', 'orphan.8xlarge', 'excluded.8xlarge'):
            self.assertNotIn(f'| {size} |', output)
        self.assertIn('Source: cloud-gate-launches.jsonl and charges/<day>.json; UTC 2026-01-14 through 2026-01-15 (2 days)', output)
        self.assertIn('billed days only; 4 rows omitted with no kind or matching launch.', output)

        start = datetime.fromtimestamp(MIDNIGHT - 86400, UTC)
        end = datetime.fromtimestamp(NOW + 1, UTC)
        evidence = run_cost.run_evidence(launches, start, end, 'us-east-2')
        box_seconds, _ = evidence.box_seconds('m7a.8xlarge', 'us-east-2', ('gate',))
        self.assertEqual(box_seconds, [Decimal(100), Decimal(600)])
        box_seconds, _ = evidence.box_seconds('m7a.8xlarge', 'us-east-2', ('gate', 'test-affected'))
        self.assertEqual(box_seconds, [Decimal(100), Decimal(600), Decimal(200)])
        self.assertEqual(evidence.refusals_per_launch('m7a.8xlarge', 'us-east-2', ('test-affected',))[1:], (0, 1))
        self.assertEqual(evidence.refusals_per_launch('refused.8xlarge', 'us-east-2', ('test-affected',))[1:], (2, 0))

    def test_billed_allocations_include_new_modes_and_skip_zero_box_time(self) -> None:
        region = 'us-east-2'
        unknown_only = ('c7a.4xlarge', region, DAY)
        mixed_modes = ('m7a.8xlarge', region, DAY)
        zero_box_time = ('m7a.8xlarge', 'us-west-2', DAY)
        bills: dict[run_cost.DayKey, tuple[Decimal, Decimal]] = {
            key: (Decimal('0.60'), Decimal(1)) for key in (unknown_only, mixed_modes, zero_box_time)
        }
        runs = [
            run_cost.FinishedGateRun(*unknown_only[:2], 'gpu-size-trial', DAY, Decimal(60), Decimal(100)),
            run_cost.FinishedGateRun(*mixed_modes[:2], 'gate', DAY, Decimal(60), Decimal(100)),
            run_cost.FinishedGateRun(*mixed_modes[:2], 'gpu-size-trial', DAY, Decimal(60), Decimal(200)),
            run_cost.FinishedGateRun(*zero_box_time[:2], 'test-affected', DAY, Decimal(0), Decimal(0)),
        ]
        self.assertEqual(run_cost.billed_allocations(bills, runs), {
            (*unknown_only, 'gpu-size-trial'): Decimal('0.60'),
            (*mixed_modes, 'gate'): Decimal('0.20'),
            (*mixed_modes, 'gpu-size-trial'): Decimal('0.40'),
        })

    def test_gate_fallback_lines_show_one_short_reason_per_event_in_the_window(self) -> None:
        events: list[dict[str, object]] = [
            {'time': NOW, 'attempt': 'gpu', 'mode': 'gpu-size-trial', 'result': 'fallback'},
            {'time': NOW, 'attempt': 'fixture-attempt', 'mode': 'test-affected', 'result': 'fallback',
             'reason': 'The checkout changed after the test selection\nfixture traceback'},
            {'time': NOW - 1, 'attempt': '', 'mode': 'gate', 'result': 'fallback',
             'reason': 'image or stack is absent'},
            {'time': MIDNIGHT - 86401, 'attempt': 'old', 'mode': 'gate', 'result': 'fallback',
             'reason': 'fixture old reason'},
            {'time': MIDNIGHT + 86400, 'attempt': 'future', 'mode': 'gate', 'result': 'fallback',
             'reason': 'fixture future reason'},
        ]
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in events))
        numeric_settings(self.root / 'aws_target.conf', {'gate_type_window_days': '1'})
        output = self.render()
        lines = [line for line in output.splitlines() if line.startswith('- Cloud gate uses natedev:')]
        self.assertEqual(len(lines), 2)
        at = datetime.fromtimestamp(NOW, UTC).strftime('%Y-%m-%d %H:%M:%S UTC')
        self.assertEqual(lines[0], '- Cloud gate uses natedev: The checkout changed after the test selection '
                         + f'({at}, test-affected).')
        self.assertIn('image or stack is absent', lines[1])
        for hidden in ('fixture traceback', 'fixture old reason', 'fixture future reason'):
            self.assertNotIn(hidden, output)

    def test_gate_fallback_line_handles_missing_and_long_reasons(self) -> None:
        events: list[dict[str, object]] = [
            {'time': NOW, 'attempt': '', 'result': 'fallback'},
            {'time': NOW - 1, 'attempt': '', 'mode': 'gate', 'result': 'fallback',
             'reason': 'fixture ' * 100},
        ]
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in events))
        comparison = aws_report.gate_type_report(self.state, DAY, 1, settlement=aws_config.read_settings(self.settings))
        lines = [line for line in comparison.tables if line.startswith('- Cloud gate uses natedev:')]
        self.assertEqual(len(lines), 2)
        self.assertIn('Reason unavailable', lines[0])
        self.assertIn('unknown mode', lines[0])
        self.assertIn('...', lines[1])
        self.assertLess(len(lines[1]), len(str(events[1]['reason'])))

    def test_gate_type_comparison_shows_unbilled_and_empty_cells_for_one_type(self) -> None:
        launches = [
            {'time': NOW - 120, 'attempt': 'one', 'instance_type': 'm7a.8xlarge', 'mode': 'test-affected', 'result': 'launched'},
            {'time': NOW, 'attempt': 'one', 'instance_type': 'm7a.8xlarge', 'mode': 'test-affected', 'result': 'finished', 'gate_s': 60}]
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in launches))
        comparison = aws_report.gate_type_report(self.state, DAY, 14, settlement=aws_config.read_settings(self.settings))
        lines = comparison.tables
        self.assertIn('| m7a.8xlarge | — | not billed yet (1) | not billed yet (1) |', lines)
        self.assertFalse(any(line.startswith('| All types |') for line in lines))
        self.assertIn('| 2026-01-15 | 0 | — | — | 1 | 1m 0s | 2m 0s | not billed yet |', lines)
        self.assertIn('| All shown days | 0 | — | — | 1 | 1m 0s | 2m 0s | not billed yet |', lines)

    def test_gate_type_comparison_uses_shared_files_without_a_steps_query(self) -> None:
        with read_only_evidence(self, self.root):
            comparison = aws_report.gate_type_report(self.state, DAY, 14,
                                                   settlement=aws_config.read_settings(self.settings))
        lines = comparison.tables
        self.assertIn('| Machine type | Gates | Targeted tests | All runs |', lines)
        self.assertIn('| All shown days | 0 | — | — | 0 | — | — | — |', lines)
        self.assertIn('UTC 2026-01-02 through 2026-01-15 (14 days)', comparison.source)

    def test_gate_type_comparison_keeps_unbilled_rows_when_account_settings_are_unreadable(self) -> None:
        numeric_settings(self.root / 'aws_target.conf', {'gate_type_window_days': '2'})
        numeric_settings(self.settings, {'cost_explorer_interval_seconds': '1'})
        size = 'm7a.8xlarge'
        run = {'attempt': 'fixture', 'instance_type': size, 'region': 'us-east-2', 'mode': 'gate'}
        launches = [{**run, 'time': MIDNIGHT - 3600, 'result': 'launched'},
                    {**run, 'time': MIDNIGHT - 3480, 'result': 'finished', 'gate_s': 60}]
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in launches))
        bill = ledger.ChargeRead('2026-01-14', MIDNIGHT + 1, MIDNIGHT - 86400, MIDNIGHT,
                                 Decimal(1), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost(f'USE2-SpotUsage:{size}', Decimal(1), Decimal(1), 'Hrs'),))
        write_settled_bill(self.state, bill, self.settings)
        self.assertIn(f'| {size} | $1.0000 per run (1) |', self.render())

        missing_home = self.root / 'no-account'
        account_environment = {'HOME': str(missing_home), 'BUILD_TARGETS_STATE_DIR': str(self.state.parent)}
        errors = StringIO()
        with mock.patch.dict(os.environ, account_environment), redirect_stderr(errors):
            output = self.render(allow_private_history=True)
        self.assertIn(f'| {size} | not billed yet (1) | — | not billed yet (1) |', output)
        self.assertIn('| 2026-01-14 | 1 | 1m 0s | 2m 0s | 0 | — | — | not billed yet |', output)
        self.assertNotIn('Gate type comparison unavailable', output)
        self.assertIn('AWS bill settlement unavailable', errors.getvalue())
        self.assertIn(str(account_fixture_path(missing_home)), errors.getvalue())

    def test_gate_type_comparison_with_malformed_evidence_preserves_the_report(self) -> None:
        self.write_records(self.local_step('comparison-evidence', 60, 10))
        launched = {'time': NOW - 60, 'attempt': 'missing-time', 'instance_type': 'm7a.8xlarge',
                    'mode': 'gate', 'result': 'launched'}
        finished = {**launched, 'time': NOW, 'result': 'finished'}
        missing_time = json.dumps(launched) + '\n' + json.dumps(finished) + '\n'
        for filename, content, reason in (
            (f'charges/{DAY}.json', '{bad json\n', 'Expecting property name enclosed in double quotes'),
            ('cloud-gate-launches.jsonl', '{bad json\n', 'Expecting property name enclosed in double quotes'),
            ('cloud-gate-launches.jsonl', missing_time, "'gate_s'"),
        ):
            with self.subTest(filename=filename, reason=reason):
                path = self.state / filename
                path.parent.mkdir(exist_ok=True)
                _ = path.write_text(content)
                output = self.render()
                self.assertIn(f'- Gate type comparison unavailable: {reason}', output)
                self.assertEqual(output.count('Gate type comparison unavailable:'), 1)
                self.assertIn('### AWS\n', output)
                self.assertNotIn('AWS: up ', output)
                self.assertIn('Mac copies: none started.', output)
                self.assertIn('### Summary: all', output)
                path.unlink()

    def test_report_prices_pending_requests_without_confirmed_uptime_and_keeps_resolved_costs(self) -> None:
        request = self.pending_request()
        output = self.render()
        self.assertIn('**Today (UTC 2026-01-15, estimate):', output)
        self.assertIn('$22.00 of the $20.00 daily limit', output)
        saved = self.book().path.read_bytes()
        for resolution in (ledger.ComputeInstanceConfirmed(NOW, 'i-fixture'), ledger.ComputeResourcesAbsent(NOW)):
            with self.subTest(resolution=resolution):
                _ = self.book().path.write_bytes(saved)
                later = self.resolve_request(request, resolution)
                with mock.patch.object(time, 'time', return_value=float(later)):
                    output = self.render()
                self.assertIn('**Today (UTC 2026-01-15, estimate):', output)
                self.assertIn('$22.00 of the $20.00 daily limit', output)

    def test_daily_charge_reconciliation_changes_cost_once_and_shows_its_difference(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', 'sync.hosts.aws=aws-build\n')
        # One read settles the bill here; the test is about the bill row, not the settle rule.
        numeric_settings(self.settings, {'cost_explorer_unchanged_reads': '1'})
        at = NOW + 86400
        result = measurement.read_charges(self.settings, self.state, at, self.charge_fetch(Decimal(3)))
        reading = narrow(self, result, measurement.ChargeRead)
        launches = [
            {'time': MIDNIGHT, 'instance_type': 'm7a.8xlarge', 'result': 'launched'},
            {'time': NOW, 'instance_type': 'm7a.8xlarge', 'result': 'launched'},
            {'time': NOW, 'instance_type': 'm7a.4xlarge', 'result': 'launched'},
            {'time': NOW, 'instance_type': 'm7a.4xlarge', 'result': 'refused'},
            {'time': NOW, 'instance_type': 'm7a.8xlarge', 'result': 'finished', 'gate_s': 10},
            {'time': MIDNIGHT + 86400, 'instance_type': 'm7a.4xlarge', 'result': 'launched'},
        ]
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in launches))
        usage = (ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal('0.06'), Decimal('.1'), 'Hrs'),
                 ledger.UsageTypeCost('USW2-SpotUsage:m7a.8xlarge', Decimal('0.02'), Decimal('.1'), 'Hrs'),
                 ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', Decimal('0.03'), Decimal('.1'), 'Hrs'),
                 ledger.UsageTypeCost('USE2-EBS:VolumeUsage.gp3', Decimal('2.29')),
                 ledger.UsageTypeCost('USE2-PublicIPv4:InUseAddress', Decimal('.1')),
                 ledger.UsageTypeCost('USE2-DataTransfer-Out-Bytes', Decimal('.2')),
                 ledger.UsageTypeCost('USE2-Lambda-Request', Decimal('.3')))
        for provisional in (False, True):
            with self.subTest(provisional=provisional):
                label = 'provisional bill' if provisional else 'bill'
                reading = ledger.ChargeRead(reading.day, at, reading.period_start, reading.period_end,
                                           Decimal(3), reading.estimated_usd, reading.query_usd, usage, provisional)
                _ = (self.state / 'charges' / f'{reading.day}.json').write_text(json.dumps(ledger.charge_record(reading)))
                with mock.patch.object(time, 'time', return_value=float(at)):
                    output = self.render()
                read_at = datetime.fromtimestamp(at, UTC).strftime('%Y-%m-%d %H:%M UTC')
                self.assertIn(f'- Bill read {read_at}. Ledger query fees for these days: $0.00.', output)
                self.assertIn(f'| 2026-01-15 | $3.00 | $0.08 | $0.03 | $0.00 | $2.29 | $0.60 | 3 | {label} |', output)
                self.assertIn(f'**Latest day (UTC 2026-01-15, {label}): $3.00 of the $20.00 daily limit. 3 gate runs.**', output)
                self.assertEqual(output.count('- Spot compute can include the older Spot builder.'), 1)
                self.assertNotIn('| Spend group |', output)
                self.assertNotIn('daily allocation', output)
                self.assertNotIn('**Today (UTC', output)
                with mock.patch.object(time, 'time', return_value=float(at)):
                    current = self.render('2026-01-16')
                self.assertIn('**Today (UTC 2026-01-16, estimate): $2.89 of the $20.00 daily limit. 1 gate runs.**', current)
                self.assertIn(f'| 2026-01-15 | $3.00 | $0.08 | $0.03 | $0.00 | $2.29 | $0.60 | 3 | {label} |', current)
        bill_so_far = ledger.DailySpend(DAY, 'estimated from configured prices', (
            ledger.SpendGroupCost(ledger.SPEND_GROUPS[0], Decimal('10.00')),
            ledger.SpendGroupCost(ledger.SPEND_GROUPS[1], Decimal('2.00')),
            ledger.SpendGroupCost('kept-machine compute', Decimal('1.00')),
            ledger.SpendGroupCost('storage', Decimal('3.00')),
            ledger.SpendGroupCost('other', Decimal('1.55')),
        ), 3, bill_so_far=ledger.BillSoFar(Decimal('45.41'), Decimal('14.27')))
        for today, heading, row_total in ((DAY, 'Today', '17.55'), ('2026-01-16', 'Latest day', '45.41')):
            with self.subTest(heading=heading):
                lines = aws_report.daily_spend_lines([bill_so_far], Decimal(20), today)
                self.assertEqual((lines[0], lines[4]), (
                    f'**{heading} (UTC {DAY}, provisional bill): ${row_total} of the $20.00 daily limit. 3 gate runs.**',
                    f'| {DAY} | ${row_total} | — | — | — | — | — | 3 | provisional bill |',
                ))
        for amount in (Decimal('-0.0000036'), Decimal('0.0000036')):
            with self.subTest(amount=amount):
                dust = ledger.ChargeRead(reading.day, at, reading.period_start, reading.period_end,
                    amount, reading.estimated_usd, reading.query_usd, (ledger.UsageTypeCost('storage', amount),))
                _ = (self.state / 'charges' / f'{dust.day}.json').write_text(json.dumps(ledger.charge_record(dust)))
                with mock.patch.object(time, 'time', return_value=float(at)):
                    output = self.render('2026-01-16')
                self.assertNotIn(f'AWS bill (account, UTC {DAY},', output)
                self.assertIn('| estimate |', output)

    def test_aws_failure_preserves_mac_success_without_an_aws_data_sync_line(self) -> None:
        self.add_spare_peer()
        self.exchange("mac", ok=True, at=NOW - 180)
        self.exchange("spare", ok=True, at=NOW - 120)
        self.exchange("spare", ok=False, at=NOW - 60)
        output = self.render()
        spare, mac = self.peer_line(output, "spare"), self.peer_line(output, "mac")
        self.assertIn("failed", spare)
        self.assertIn("last successful exchange", spare)
        self.assertIn("latest failure", spare)
        self.assertIn("buildlog sync", spare)
        self.assertIn("current", mac)
        self.assertIn("latest failure none", mac)
        self.assertNotIn("AWS report data synchronized at", output)
        self.assertNotIn("AWS report data never synchronized", output)

    def test_natedev_day_report_names_no_peer_for_the_mac_linux_guest(self) -> None:
        path = self.root / 'build_targets.conf'
        _ = path.write_text(path.read_text().replace('targets=natedev,mac', 'targets=natedev,mac,mac-linux')
            + 'kind.mac-linux=ssh\nplatform.mac-linux=linux\nsettings.mac-linux=mac_linux.conf\n')
        _ = (self.root / 'mac_linux.conf').write_text('ssh.hops=mac linux-guest\nguest.user=gate-runner\n')
        self.exchange("mac", ok=True, at=NOW - 60)
        output = self.render()
        self.assertIn("current", self.peer_line(output, "mac"))
        self.assertNotIn("mac-linux (", output)

    def test_mac_failure_does_not_mark_the_aws_exchange_as_failed(self) -> None:
        self.add_spare_peer()
        self.exchange("spare", ok=True, at=NOW - 120)
        self.exchange("mac", ok=True, at=NOW - 180)
        self.exchange("mac", ok=False, at=NOW - 60)
        output = self.render()
        self.assertIn("failed", self.peer_line(output, "mac"))
        self.assertIn("current", self.peer_line(output, "spare"))
        self.assertIn("latest failure none", self.peer_line(output, "spare"))

    def test_first_failure_and_never_synchronized_peers_show_the_recovery_action(self) -> None:
        self.add_spare_peer()
        self.exchange("spare", ok=False, at=NOW - 60)
        output = self.render()
        spare = self.peer_line(output, "spare")
        self.assertIn("last successful exchange never", spare)
        self.assertIn("latest failure", spare)
        self.assertIn("buildlog sync", spare)
        self.assertIn("never synchronized; run buildlog sync", self.peer_line(output, "mac"))
        self.assertNotIn("AWS report data never synchronized", output)

    def test_global_pause_names_resume_for_each_active_peer(self) -> None:
        self.add_spare_peer()
        self.exchange("spare", ok=True, at=NOW - 120)
        paused = self.root / "buildlog" / store.SYNC_PAUSED_NAME
        _ = paused.write_text(json.dumps({"since": store.utc_iso(NOW - 60), "why": "fixture maintenance"}))
        output = self.render()
        for target in ("mac", "spare"):
            line = self.peer_line(output, target)
            self.assertIn("globally paused", line)
            self.assertIn("fixture maintenance", line)
            self.assertIn("buildlog sync resume", line)

    def test_recovery_keeps_the_latest_failure_and_the_legacy_mac_status(self) -> None:
        self.add_spare_peer()
        self.exchange("mac", ok=True, at=NOW - 180)
        self.exchange("spare", ok=False, at=NOW - 120)
        self.exchange("spare", ok=True, at=NOW - 60)
        output = self.render()
        line = self.peer_line(output, "spare")
        self.assertIn("recovered", line)
        self.assertNotIn("latest failure none", line)
        expected = sync.sync_time(store.utc_iso(NOW - 120), datetime.now())
        self.assertIn(f"latest failure {expected}", line)
        legacy = sync.read_status()
        legacy = narrow(self, legacy, sync.SyncStatus)
        self.assertEqual(legacy.peer, "fixture-mac")
        self.assertTrue(legacy.ok)


if __name__ == "__main__":
    _ = unittest.main()
