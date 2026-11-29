"""Test the gate cost estimate and the price of saved time."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from scripts.aws_target import ledger_test_support, run_cost
from scripts.lib import conf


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
            'instance_types=c7a.4xlarge c7a.8xlarge\nlifetime_minutes=20\ngate_wait_usd_per_minute=0\n')
        evidence = run_cost.RunEvidence({}, {}, {}, {}, {}, Decimal(0))
        home = 'us-east-2'
        pricing = run_cost.GateRunPricing.from_config(conf.read(config), evidence, home, ('gate',))
        self.assertEqual(pricing.default_box_seconds('c7a.4xlarge'), Decimal(1200))
        self.assertEqual(pricing.default_box_seconds('c7a.8xlarge'), Decimal(600))
        # Twice the price per hour on twice the vCPUs costs the same for each run.
        self.assertEqual(pricing.expected_usd(Decimal('0.36'), 'c7a.4xlarge', home), Decimal('0.12'))
        self.assertEqual(pricing.expected_usd(Decimal('0.72'), 'c7a.8xlarge', home), Decimal('0.12'))

    def test_an_expired_box_counts_its_life_as_box_time_so_the_slow_type_is_skipped(self) -> None:
        home, size, mode = 'us-east-2', 'c7a.4xlarge', 'test-affected'
        launched: dict[str, object] = {'time': 1000, 'attempt': 'a', 'instance_type': size, 'result': 'launched', 'mode': mode, 'region': home}
        expired: dict[str, object] = {**launched, 'time': 2260, 'result': run_cost.EXPIRED_RESULT}
        start, end = datetime.fromtimestamp(0, UTC), datetime.fromtimestamp(3000, UTC)
        variants = (run_cost.GateLaunchVariant(home, size, 'subnet-fixture', 'zone-a'),)
        without = run_cost.run_evidence((launched,), start, end, home)
        self.assertEqual(without.median_box_seconds(size, home, (mode,)), run_cost.NoBoxTimeMeasurement())
        self.assertEqual(run_cost.slow_gate_types(variants, without, (mode,), 12), {})
        evidence = run_cost.run_evidence((launched, expired), start, end, home)
        self.assertEqual(evidence.median_box_seconds(size, home, (mode,)), Decimal(1260))
        self.assertEqual(run_cost.slow_gate_types(variants, evidence, (mode,), 12), {(size, home): Decimal(1260)})
        # The same vCPU count borrows the time, so the next 16 vCPU type is skipped too.
        self.assertEqual(evidence.median_box_seconds('m7a.4xlarge', home, (mode,)), Decimal(1260))
        # An expired row without its launch row gives no box time.
        self.assertEqual(run_cost.run_evidence((expired,), start, end, home).median_box_seconds(size, home, (mode,)),
                         run_cost.NoBoxTimeMeasurement())
        # The billed run list keeps only finished runs.
        self.assertEqual(run_cost.runs_from_rows((launched, expired), start, end, home).runs, [])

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
