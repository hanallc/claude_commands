"""Test the gate cost estimate and the price of saved time."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from typing import override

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
        scope = run_cost.SpotHoursScope((self.size,), {})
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
