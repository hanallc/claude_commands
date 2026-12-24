"""Test the gate cost estimate and the price of saved time."""

from dataclasses import replace
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import sqlite3
from typing import override
from unittest.mock import patch

from scripts.aws_target import config as aws_config, ledger, ledger_test_support, run_cost
from scripts.lib import conf


class SettledSpotHoursTests(ledger_test_support.CostFixture):
    day: datetime = datetime(2026, 1, 15, tzinfo=UTC)
    midnight: datetime = day + timedelta(days=1)
    size: str = 'c7a.8xlarge'
    region: str = 'us-east-2'

    @override
    def setUp(self) -> None:
        super().setUp()
        self.replace('cost_explorer_lookback_days', '2')
        self.replace('cost_explorer_watch_days', '2')
        self.replace('cost_explorer_interval_seconds', '3600')
        self.replace('cost_explorer_unchanged_reads', '2')
        start = int(self.day.timestamp())
        with ledger.CostLedger(self.state).transaction() as snapshot:
            snapshot.gate_reservations.append(ledger.GateReservation(
                'gate', start, start + 7200, Decimal(2), Decimal(0),
                state=ledger.GateTerminated(start + 7200, 'i-fixture'), instance_type=self.size, region=self.region))

    def save_bill(self, *read_hours: int, usd: str = '1') -> None:
        end = int(self.midnight.timestamp())
        times = [end + hour * 3600 for hour in read_hours]
        amount = Decimal(usd)
        bill = ledger.ChargeRead(self.day.date().isoformat(), times[-1], int(self.day.timestamp()), end,
                                 amount, Decimal(0), Decimal(0), (
                                     ledger.UsageTypeCost('USE2-SpotUsage:' + self.size, amount, Decimal(1), 'Hrs'),
                                 ))
        document = ledger.charge_record(bill)
        document['amount_reads'] = [{'at': at, 'actual_usd': usd} for at in times]
        folder = self.state / 'charges'
        folder.mkdir(exist_ok=True)
        _ = (folder / (bill.day + '.json')).write_text(json.dumps(document))

    def check(self, end: datetime) -> run_cost.HoursCheck:
        scope = run_cost.SpotHoursScope((self.size,))
        checks = run_cost.day_hours_checks(ledger.CostLedger(self.state), self.day, end, self.region,
                                          'm7a.4xlarge', scope, Decimal('0.15'),
                                          settlement=aws_config.read_settings(self.settings))
        return checks[self.size, self.region, self.day.date().isoformat()]

    def test_first_provisional_bill_read_leaves_the_day_unbilled(self) -> None:
        self.save_bill(1)
        self.assertEqual(self.check(self.midnight + timedelta(hours=1)),
                         run_cost.HoursCheck(None, Decimal(2), None, False))

    def test_unchanged_bill_reads_add_the_day_to_the_hours_check(self) -> None:
        self.save_bill(1)
        self.assertIsNone(self.check(self.midnight + timedelta(hours=1)).billed_hours)
        self.save_bill(1, 2)
        self.assertEqual(self.check(self.midnight + timedelta(hours=2)),
                         run_cost.HoursCheck(Decimal(1), Decimal(2), Decimal('0.5'), True))

    def test_bill_older_than_the_lookback_counts_with_one_read(self) -> None:
        self.save_bill(1)
        self.assertIsNone(self.check(self.midnight + timedelta(days=1)).billed_hours)
        self.assertEqual(self.check(self.midnight + timedelta(days=2)),
                         run_cost.HoursCheck(Decimal(1), Decimal(2), Decimal('0.5'), True))

    def test_settled_bill_that_rounds_to_one_cent_counts_in_the_hours_check(self) -> None:
        self.save_bill(1, 2, usd='.006')
        end = self.midnight + timedelta(hours=2)
        self.assertEqual(self.check(end), run_cost.HoursCheck(Decimal(1), Decimal(2), Decimal('0.5'), True))
        settings = aws_config.read_settings(self.settings)
        self.assertEqual(ledger.CostLedger(self.state).read_complete_day_amounts(settings, int(end.timestamp())), ())

    def test_short_gate_counts_from_launch_to_stop_request(self) -> None:
        gate = ledger.GateReservation('short', 0, 180, Decimal(1), Decimal(0),
            ledger.GateTerminated(140, 'i-short'), running_started_at=35, termination_observed_at=150)
        self.assertEqual(run_cost.counted_gate_running_interval(gate), (0, 140))

    def test_archive_counts_launch_before_first_running_record_across_midnight(self) -> None:
        split = int(self.midnight.timestamp())
        book = ledger.CostLedger(self.state)
        with book.transaction() as evidence:
            evidence.gate_reservations = [
                ledger.GateReservation('short', split - 20, split + 160, Decimal(1), Decimal(0),
                    ledger.GateTerminated(split + 120, 'i-short'), instance_type=self.size, region=self.region,
                    running_started_at=split + 15, termination_observed_at=split + 130),
                ledger.GateReservation('recovered', split - 90, split + 180, Decimal(1), Decimal(0),
                    ledger.GateTerminated(split + 60, 'i-recovered'), instance_type='c7a.4xlarge', region=self.region,
                    running_started_at=split - 80, termination_observed_at=split - 10),
            ]
        book.record_inventory(ledger.ResourceInventory(split - 86400, (), 'fixture', builder_removed=True))
        directory = self.root / 'compact'
        book.stage_gate_start(directory, self.settings, split + 3600)
        compact = ledger.CostLedger(directory)
        for day, seconds, recovered in ((self.day, 20, 80), (self.midnight, 120, 0)):
            with self.subTest(day=day):
                hours = run_cost.box_hours(compact, day, day + timedelta(days=1), self.region, 'm7a.4xlarge')
                expected = {(self.size, self.region, day.date().isoformat()): Decimal(seconds) / 3600}
                if recovered:
                    expected['c7a.4xlarge', self.region, day.date().isoformat()] = Decimal(recovered) / 3600
                self.assertEqual(hours, expected)

    def test_stop_request_before_midnight_excludes_later_termination_time(self) -> None:
        split = int(self.midnight.timestamp())
        book = ledger.CostLedger(self.state)
        with book.transaction() as evidence:
            evidence.gate_reservations = [
                ledger.GateReservation('gate', split - 3600, split + 3600, Decimal(1), Decimal(0),
                    ledger.GateTerminated(split - 60, 'i-fixture'), instance_type=self.size, region=self.region,
                    running_started_at=split - 900, termination_observed_at=split + 900),
                ledger.GateReservation('absent', split - 3600, split, Decimal(1), Decimal(0),
                    ledger.GateAbsent(split), instance_type=self.size, region=self.region),
            ]
        hours = run_cost.box_hours(book, self.day, self.midnight + timedelta(days=1), self.region, 'm7a.4xlarge')
        self.assertEqual(hours, {
            (self.size, self.region, self.day.date().isoformat()): Decimal(3540) / 3600,
        })
        book.record_inventory(ledger.ResourceInventory(split - 86400, (), 'fixture', builder_removed=True))
        directory = self.root / 'compact'
        book.stage_gate_start(directory, self.settings, split + 3600)
        compact = ledger.CostLedger(directory)
        expected: dict[run_cost.DayKey, Decimal] = {}
        end = self.midnight + timedelta(days=1)
        self.assertEqual(run_cost.box_hours(compact, self.midnight, end, self.region, 'm7a.4xlarge'), expected)
        # Older archives can still have the observation index.
        with closing(sqlite3.connect(directory / ledger.GATE_BOOKING_HISTORY_NAME)) as db, db:
            db.execute("""CREATE INDEX booking_box_hours_end ON bookings
                       (epoch, coalesce(json_extract(reservation, '$.termination_observed_at'), usage_end))
                       WHERE outcome = 'terminated'""").close()
        self.assertEqual(run_cost.box_hours(compact, self.midnight, end, self.region, 'm7a.4xlarge'), expected)

    def test_first_hour_exemption_requires_an_aws_spot_stop(self) -> None:
        start = int(self.midnight.timestamp()) - 1800
        cases = (
            ('Server.SpotInstanceTermination', 3599, False),
            ('Server.SpotInstanceShutdown', 3599, False),
            ('Server.SpotInstanceTermination', 3600, True),
            ('Server.SpotInstanceTermination', 3601, True),
            ('Client.UserInitiatedShutdown', 3599, True),
            ('', 3599, True),
        )
        for reason, seconds, billable in cases:
            with self.subTest(reason=reason, seconds=seconds):
                end = start + seconds
                reservation = ledger.GateReservation(
                    'gate', start - 60, end, Decimal(1), Decimal(0), ledger.GateTerminated(end, 'i-fixture'),
                    running_started_at=start).with_runtime_observation(
                        ledger.GateRuntimeObservation(end, 'terminated', reason))
                self.assertEqual(run_cost.counted_gate_running_interval(reservation), (start - 60, end) if billable else None)

    def test_saved_spot_stop_without_an_interruption_time_uses_the_termination_time(self) -> None:
        start = int(self.day.timestamp())
        end = start + 3599
        book = ledger.CostLedger(self.state)
        with book.transaction() as evidence:
            prior, = evidence.gate_reservations
            evidence.gate_reservations = [replace(
                prior, state=ledger.GateTerminated(end, 'i-fixture'), running_started_at=start,
                termination_observed_at=end, termination_reason_code='Server.SpotInstanceTermination')]

        saved, = book.read_snapshot().gate_reservations
        self.assertIsNone(saved.spot_interruption_observed_at)
        self.assertIsNone(run_cost.counted_gate_running_interval(saved))

    def test_controller_stop_counts_time_after_an_earlier_spot_stop_observation(self) -> None:
        start = int(self.day.timestamp())
        interrupted = start + 1800
        end = start + 3599
        reservation = ledger.GateReservation(
            'gate', start - 60, end, Decimal(1), Decimal(0), ledger.GateTerminated(end, 'i-fixture'),
            running_started_at=start)
        reservation = reservation.with_runtime_observation(
            ledger.GateRuntimeObservation(interrupted, 'shutting-down', 'Server.SpotInstanceTermination'))
        reservation = reservation.with_runtime_observation(
            ledger.GateRuntimeObservation(end, 'terminated', 'Client.UserInitiatedShutdown'))

        self.assertEqual(reservation.spot_interruption_observed_at, interrupted)
        self.assertEqual(reservation.termination_reason_code, 'Client.UserInitiatedShutdown')
        self.assertEqual(run_cost.counted_gate_running_interval(reservation), (start - 60, end))


class GateRunPricingTests(ledger_test_support.CostFixture):
    def test_ranked_cost_includes_transfer_and_wait(self) -> None:
        config = self.root / 'cloud_gate.conf'
        ledger_test_support.override_fixture_settings(config,
            'remote_region_transfer_usd=0.01\n'
            + 'region_transfer_usd={"us-west-2":0.03}\n'
            + 'gate_wait_usd_per_minute=0.06\n'
            + 'region_extra_gate_seconds={"us-west-2":60}\n'
            + 'unmeasured_region_extra_seconds={"us-east-2":120}\n')
        size, home, west, mode = 'c7a.4xlarge', 'us-east-2', 'us-west-2', 'gate'
        seconds = [Decimal(600)]
        evidence = run_cost.RunEvidence({(size, west, mode): seconds}, {(size, mode): seconds}, {mode: seconds},
                                        {(size, west, mode): 2}, {(size, west, mode): 1}, Decimal(30))
        pricing = run_cost.GateRunPricing.from_config(conf.read(config), evidence, home, (mode,))
        price = Decimal('0.6')
        self.assertEqual(pricing.expected_usd(price, size, west), Decimal('0.25'))
        self.assertEqual(pricing.expected_usd(price, size, home), Decimal('0.12'))
        self.assertEqual(pricing.estimate(price, size, home),
                         run_cost.GateRunEstimate(size, price, Decimal(10), Decimal('0.12')))

    def test_a_type_with_no_box_time_gets_a_default_that_scales_with_its_vcpus(self) -> None:
        config = self.root / 'cloud_gate.conf'
        ledger_test_support.override_fixture_settings(config,
            'machines=c7a.4xlarge cpu 16, c7a.8xlarge cpu 32\nlifetime_minutes=20\ngate_wait_usd_per_minute=0\n')
        evidence = run_cost.RunEvidence({}, {}, {}, {}, {}, Decimal(0))
        home = 'us-east-2'
        pricing = run_cost.GateRunPricing.from_config(conf.read(config), evidence, home, ('gate',))
        self.assertEqual(pricing.default_box_seconds('c7a.4xlarge'), Decimal(1200))
        self.assertEqual(pricing.default_box_seconds('c7a.8xlarge'), Decimal(600))
        # Twice the price per hour on twice the vCPUs costs the same for each run.
        self.assertEqual(pricing.expected_usd(Decimal('0.36'), 'c7a.4xlarge', home), Decimal('0.12'))
        self.assertEqual(pricing.expected_usd(Decimal('0.72'), 'c7a.8xlarge', home), Decimal('0.12'))

    def test_latest_expiry_excludes_only_its_type_region_and_mode(self) -> None:
        self.configure_gate('max_gate_minutes=20\n')
        values = conf.read(self.root / 'cloud_gate.conf')
        home, mode = 'us-east-2', 'test-affected'
        small = run_cost.GateLaunchVariant(home, 'c7a.4xlarge', 'subnet-fixture', 'zone-a')
        large = replace(small, instance_type='c7a.8xlarge')
        variants = (small, large)
        # The request starts at 1000. The launch starts 30 seconds later and expires at 2200.
        launched: dict[str, object] = {'time': 1030, 'attempt': 'small', 'instance_type': small.instance_type,
                                      'result': 'launched', 'mode': mode, 'region': home}
        expired: dict[str, object] = {**launched, 'time': 2200, 'result': run_cost.EXPIRED_RESULT}
        large_launch = {**launched, 'time': 1200, 'attempt': 'large', 'instance_type': large.instance_type}
        finished = {**large_launch, 'time': 1800, 'result': 'finished', 'gate_s': 550}
        start, end = datetime.fromtimestamp(0, UTC), datetime.fromtimestamp(3000, UTC)
        without = run_cost.run_evidence((launched,), start, end, home)
        self.assertEqual(without.median_box_seconds(small.instance_type, home, (mode,)), run_cost.NoBoxTimeMeasurement())
        self.assertEqual(run_cost.slow_gate_types(variants, without, (mode,), 20), {})
        book = ledger.CostLedger(self.state)
        rows = (launched, large_launch, finished, expired)
        _ = book.launch_history_path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        placement = run_cost.read_placement_run_history(self.state, end.timestamp(), values, conf.read(self.settings), home)
        evidence = placement.run_history.evidence
        pricing = run_cost.GateRunPricing.from_config(values, evidence, home, (mode,))
        self.assertLess(pricing.expected_usd(Decimal('.2'), small.instance_type, home),
                        pricing.expected_usd(Decimal('.6'), large.instance_type, home))
        eligible = run_cost.gate_variant_eligibility(variants, evidence, mode, max_gate_minutes=20)
        self.assertEqual(eligible.variants, (large,))
        self.assertEqual(eligible.expired_types, frozenset({(small.instance_type, home)}))
        self.assertEqual(eligible.slow_box_seconds, {})
        self.assertEqual(evidence.median_box_seconds(small.instance_type, home, (mode,)), Decimal(1170))
        self.assertEqual(evidence.median_box_seconds(large.instance_type, home, (mode,)), Decimal(600))
        other_choices = (replace(small, instance_type='m7a.4xlarge'), replace(small, region='us-west-2'))
        self.assertEqual(run_cost.gate_variant_eligibility(other_choices, evidence, mode, max_gate_minutes=20).variants,
                         other_choices)
        self.assertEqual(run_cost.gate_variant_eligibility(variants, evidence, 'gate', max_gate_minutes=20).variants,
                         variants)
        unmatched = run_cost.run_evidence((expired,), start, end, home)
        self.assertEqual(unmatched.median_box_seconds(small.instance_type, home, (mode,)), run_cost.NoBoxTimeMeasurement())
        self.assertEqual(run_cost.gate_variant_eligibility(variants, unmatched, mode, max_gate_minutes=20).variants, (large,))
        history = run_cost.read_gate_run_history(book, start, end, home)
        self.assertEqual(history.evidence.median_box_seconds(small.instance_type, home, (mode,)), Decimal(1170))
        self.assertEqual([run.instance_type for run in history.report.runs], [large.instance_type])

    def test_finish_after_expiry_restores_eligibility(self) -> None:
        region, size, mode = 'us-east-2', 'c7a.4xlarge', 'gate'
        variant = run_cost.GateLaunchVariant(region, size, 'subnet-fixture', 'zone-a')
        launch: dict[str, object] = {'time': 1030, 'attempt': 'first', 'instance_type': size,
                                    'result': 'launched', 'mode': mode, 'region': region}
        expiry = {**launch, 'time': 2200, 'result': run_cost.EXPIRED_RESULT}
        next_launch = {**launch, 'time': 2300, 'attempt': 'next'}
        finish = {**next_launch, 'time': 3200, 'result': 'finished', 'gate_s': 800}
        start, end = datetime.fromtimestamp(0, UTC), datetime.fromtimestamp(4000, UTC)
        for completed, expected in (((), ()), ((finish,), (variant,))):
            with self.subTest(expected=expected):
                # The expiry can appear after the finish in the log.
                evidence = run_cost.run_evidence((launch, next_launch, *completed, expiry), start, end, region)
                eligible = run_cost.gate_variant_eligibility((variant,), evidence, mode, max_gate_minutes=20)
                self.assertEqual(eligible.variants, expected)

    def test_expiry_from_a_launch_before_the_window_keeps_a_slow_type_ineligible(self) -> None:
        self.configure_gate('max_gate_minutes=20\n')
        values, policy = conf.read(self.root / 'cloud_gate.conf'), conf.read(self.settings)
        region, mode = 'us-east-2', 'gate'
        small = run_cost.GateLaunchVariant(region, 'c7a.4xlarge', 'subnet-fixture', 'zone-a')
        large = replace(small, instance_type='c7a.8xlarge')
        start = 1_800_000_000
        now = start + 86400 * policy.whole('run_cost_days')
        launch: dict[str, object] = {'attempt': 'small-expired', 'instance_type': small.instance_type,
                                    'region': region, 'mode': mode, 'time': start - 60, 'result': 'launched'}
        expiry = {**launch, 'time': start + 1240, 'result': run_cost.EXPIRED_RESULT}
        small_launch = {**launch, 'attempt': 'small-finished', 'time': start + 1600}
        small_finish = {**small_launch, 'time': start + 2750, 'result': 'finished', 'gate_s': 1090}
        large_launch = {**launch, 'attempt': 'large-finished', 'instance_type': large.instance_type, 'time': start - 600}
        large_finish = {**large_launch, 'time': start, 'result': 'finished', 'gate_s': 540}
        # A worker can append an older row after an outcome from another attempt.
        rows = (large_launch, large_finish, launch, expiry, small_launch, small_finish)
        book = ledger.CostLedger(self.state)
        _ = book.launch_history_path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        placement = run_cost.read_placement_run_history(self.state, now, values, policy, region)
        evidence = placement.run_history.evidence
        self.assertEqual(evidence.median_box_seconds(small.instance_type, region, (mode,)), Decimal(1225))
        self.assertEqual(evidence.median_box_seconds(large.instance_type, region, (mode,)), Decimal(600))
        eligible = run_cost.gate_variant_eligibility((small, large), evidence, mode,
                                                    max_gate_minutes=values.whole('max_gate_minutes'))
        self.assertEqual(eligible.variants, (large,))
        self.assertEqual(eligible.expired_types, frozenset())
        self.assertEqual(eligible.slow_box_seconds, {(small.instance_type, region): Decimal(1225)})

    def capacity_event(self, at: int, *, result: str = 'refused',
                       size: str = 'c7a.4xlarge', zone: str = 'us-east-2a', attempt: str = '') -> None:
        row = {'time': at, 'attempt': attempt or f'capacity-{at}-{size}-{zone}', 'mode': 'gate', 'result': result,
               'region': 'us-east-2', 'instance_type': size, 'availability_zone': zone,
               'error_code': 'InsufficientInstanceCapacity' if result == 'refused' else ''}
        with ledger.CostLedger(self.state).launch_history_path.open('a') as stream:
            _ = stream.write(json.dumps(row) + '\n')

    def paused_pairs(self, now: int) -> set[ledger.GateCapacityPair]:
        values = conf.read(self.root / 'cloud_gate.conf')
        return set(run_cost.read_placement_run_history(
            self.state, now, values, conf.read(self.settings), 'us-east-2').capacity_pauses)

    def test_capacity_pause_stays_at_the_limit_until_a_launch(self) -> None:
        self.configure_gate('capacity_pause.initial_seconds=30\ncapacity_pause.maximum_seconds=1800\n')
        at = 100
        pair = ('us-east-2', 'c7a.4xlarge', 'us-east-2a')
        for refusal, seconds in enumerate((30, 60, 120, 240, 480, 960, *(1800,) * 8), start=1):
            with self.subTest(refusal=refusal):
                self.capacity_event(at)
                self.assertEqual(self.paused_pairs(at + seconds - 1), {pair})
                self.assertEqual(self.paused_pairs(at + seconds), set())
                at += seconds + 1
        self.capacity_event(at, result='launched')
        self.capacity_event(at + 1)
        self.assertEqual(self.paused_pairs(at + 30), {pair})
        self.assertEqual(self.paused_pairs(at + 31), set())

    def test_capacity_launch_resets_only_its_zone_and_type(self) -> None:
        self.configure_gate('capacity_pause.initial_seconds=60\ncapacity_pause.maximum_seconds=1800\n')
        pair = ('us-east-2', 'c7a.4xlarge', 'us-east-2a')
        other_type = ('us-east-2', 'c7a.8xlarge', 'us-east-2a')
        other_zone = ('us-east-2', 'c7a.4xlarge', 'us-east-2b')
        self.capacity_event(100)
        self.capacity_event(110)
        self.capacity_event(110, size='c7a.8xlarge')
        self.capacity_event(110, zone='us-east-2b')
        self.assertEqual(self.paused_pairs(110), {pair, other_type, other_zone})
        self.capacity_event(115, result='launched')
        self.assertEqual(self.paused_pairs(115), {other_type, other_zone})
        self.capacity_event(130)
        self.assertEqual(self.paused_pairs(189), {pair})
        self.assertEqual(self.paused_pairs(190), set())

    def test_capacity_pause_uses_older_refusals_when_the_cap_increases(self) -> None:
        self.configure_gate('capacity_pause.initial_seconds=1\ncapacity_pause.maximum_seconds=4\n')
        pair = ('us-east-2', 'c7a.4xlarge', 'us-east-2a')
        for at in range(100, 110):
            self.capacity_event(at)
        self.assertEqual(self.paused_pairs(113), set())

        self.configure_gate('capacity_pause.initial_seconds=1\ncapacity_pause.maximum_seconds=512\n')
        self.assertEqual(self.paused_pairs(620), {pair})
        self.assertEqual(self.paused_pairs(621), set())

    def test_capacity_events_use_time_order_when_a_launch_row_arrives_late(self) -> None:
        self.configure_gate('capacity_pause.initial_seconds=60\ncapacity_pause.maximum_seconds=1800\n')
        self.capacity_event(100)
        self.capacity_event(200)
        self.capacity_event(150, result='launched')
        self.assertEqual(self.paused_pairs(259), {('us-east-2', 'c7a.4xlarge', 'us-east-2a')})
        self.assertEqual(self.paused_pairs(260), set())

    def test_capacity_pause_counts_old_refusals_until_a_launch(self) -> None:
        self.configure_gate('capacity_pause.initial_seconds=60\ncapacity_pause.maximum_seconds=1800\n')
        pair = ('us-east-2', 'c7a.4xlarge', 'us-east-2a')
        self.capacity_event(99)
        self.capacity_event(100)
        self.capacity_event(9100)
        self.assertEqual(self.paused_pairs(9339), {pair})
        self.assertEqual(self.paused_pairs(9340), set())

    def test_duplicate_launch_rows_do_not_clear_later_refusals(self) -> None:
        self.configure_gate('capacity_pause.initial_seconds=60\ncapacity_pause.maximum_seconds=1800\n')
        self.capacity_event(100, result='launched', attempt='recovered')
        self.capacity_event(110)
        self.capacity_event(120)
        pair = ('us-east-2', 'c7a.4xlarge', 'us-east-2a')
        self.assertEqual(self.paused_pairs(120), {pair})
        self.capacity_event(130, result='launched', attempt='recovered')
        self.assertEqual(self.paused_pairs(239), {pair})
        self.assertEqual(self.paused_pairs(240), set())

    def test_placement_history_reuses_decoded_rows_and_pairs_a_late_launch(self) -> None:
        self.configure_gate('max_gate_minutes=20\n')
        values, policy = conf.read(self.root / 'cloud_gate.conf'), conf.read(self.settings)
        home, region, size, mode = 'us-east-2', 'us-west-2', 'c7a.4xlarge', 'gate'
        start = 1_800_000_000
        now = start + 86400 * policy.whole('run_cost_days')
        expiry: dict[str, object] = {'attempt': 'late-launch', 'time': start + 245,
                                    'instance_type': size, 'mode': mode, 'result': run_cost.EXPIRED_RESULT}
        launch = {**expiry, 'time': start - 55, 'result': 'launched', 'region': region}
        path = ledger.CostLedger(self.state).launch_history_path
        _ = path.write_text(json.dumps(expiry) + '\n')
        # Count journal line decodes. The index rows are read again for each window.
        journal_row = ledger._journal_row  # pyright: ignore[reportPrivateUsage]
        with patch.object(ledger, '_journal_row', wraps=journal_row) as decode:
            unmatched = run_cost.read_placement_run_history(self.state, now, values, policy, home)
            self.assertEqual(decode.call_count, 1)
            self.assertIn((size, home, mode), unmatched.run_history.evidence.latest_expiries)
            with path.open('a') as stream:
                _ = stream.write(json.dumps(launch) + '\n')
            matched = run_cost.read_placement_run_history(self.state, now, values, policy, home)
            self.assertEqual(decode.call_count, 2)
            self.assertEqual(matched.run_history.evidence.launched, {})
            self.assertEqual(matched.run_history.evidence.latest_expiries,
                             {(size, region, mode): run_cost.ExpiredGateRun(Decimal(start + 245), Decimal(300))})
            self.assertEqual(run_cost.read_placement_run_history(self.state, now + 1, values, policy, home), matched)
            self.assertEqual(decode.call_count, 2)

    def test_placement_history_keeps_its_result_until_a_row_leaves_the_window(self) -> None:
        self.configure_gate('max_gate_minutes=20\n')
        values, policy = conf.read(self.root / 'cloud_gate.conf'), conf.read(self.settings)
        home, size = 'us-east-2', 'c7a.4xlarge'
        start = 1_800_000_000
        days = 86400 * policy.whole('run_cost_days')
        expiry: dict[str, object] = {'attempt': 'kept', 'time': start + 100, 'instance_type': size,
                                    'mode': 'gate', 'result': run_cost.EXPIRED_RESULT}
        _ = ledger.CostLedger(self.state).launch_history_path.write_text(json.dumps(expiry) + '\n')
        first = run_cost.read_placement_run_history(self.state, start + 200, values, policy, home).run_history
        self.assertIn((size, home, 'gate'), first.evidence.latest_expiries)
        later = run_cost.read_placement_run_history(self.state, start + 300, values, policy, home).run_history
        self.assertIs(later, first)
        gone = run_cost.read_placement_run_history(self.state, start + 101 + days, values, policy, home).run_history
        self.assertIsNot(gone, first)
        self.assertEqual(gone.evidence.latest_expiries, {})

    def test_placement_history_reindexes_a_rewritten_journal(self) -> None:
        self.configure_gate('max_gate_minutes=20\n')
        values, policy = conf.read(self.root / 'cloud_gate.conf'), conf.read(self.settings)
        home, size = 'us-east-2', 'c7a.4xlarge'
        expiry: dict[str, object] = {'attempt': 'first', 'time': 100, 'instance_type': size,
                                    'mode': 'gate', 'result': run_cost.EXPIRED_RESULT}
        path = ledger.CostLedger(self.state).launch_history_path
        _ = path.write_text(json.dumps(expiry) + '\n')
        first = run_cost.read_placement_run_history(self.state, 600, values, policy, home)
        self.assertIn((size, home, 'gate'), first.run_history.evidence.latest_expiries)
        replacement = {**expiry, 'attempt': 'replacement', 'time': 200, 'instance_type': 'c7a.8xlarge'}
        _ = path.write_text(json.dumps(replacement) + '\n')
        replaced = run_cost.read_placement_run_history(self.state, 600, values, policy, home)
        self.assertEqual(replaced.run_history.evidence.latest_expiries,
                         {('c7a.8xlarge', home, 'gate'):
                          run_cost.ExpiredGateRun(Decimal(200), run_cost.NoBoxTimeMeasurement())})

    def test_break_even_uses_measured_box_times(self) -> None:
        small = run_cost.GateRunEstimate('c7a.4xlarge', Decimal('0.6'), Decimal(10), Decimal('0.10'))
        large = run_cost.GateRunEstimate('c7a.8xlarge', Decimal('1.8'), Decimal(5), Decimal('0.15'))
        outcomes = (
            (large, run_cost.BreakEvenRate(Decimal('0.01'), True)),
            (replace(large, usd_per_run=Decimal('0.10')), run_cost.BreakEvenCondition.ALWAYS),
            (replace(large, median_minutes=Decimal(10)), run_cost.BreakEvenCondition.NEVER),
            (replace(large, median_minutes=run_cost.NoBoxTimeMeasurement()),
             run_cost.BreakEvenCondition.NO_MEASUREMENT),
            (replace(large, median_minutes=Decimal(15), usd_per_run=Decimal('0.05')),
             run_cost.BreakEvenRate(Decimal('0.01'), False)),
            (run_cost.NoPricedGateVariant(), run_cost.BreakEvenCondition.NO_CURRENT_PRICE),
        )
        for estimate, expected in outcomes:
            with self.subTest(estimate=estimate):
                self.assertEqual(run_cost.gate_break_even(small, estimate), expected)
        self.assertEqual(run_cost.gate_break_even(replace(small, median_minutes=run_cost.NoBoxTimeMeasurement()), large),
                         run_cost.BreakEvenCondition.NO_MEASUREMENT)
