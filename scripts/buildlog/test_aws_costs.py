"""Check the costs shown for AWS runs."""

from dataclasses import replace
from decimal import Decimal

from scripts.aws_target import config, ledger
from scripts.aws_target.ledger_test_support import CostFixture, instant
from scripts.buildlog import aws_costs


class AwsCostsTests(CostFixture):
    def test_gpu_run_includes_the_transfer_on_estimated_and_billed_days(self) -> None:
        start = instant('2026-01-15T00:00:00+00:00')
        midnight = start + 86400
        box_start = midnight - 900
        box = ledger.GateReservation('gpu', box_start, midnight + 900, Decimal('.48'), Decimal(0),
            state=ledger.GateTerminated(midnight + 900, 'i-gpu'), instance_type='g6.2xlarge', region='eu-south-2',
            gpu_bundle_transfer=ledger.GpuBundleTransfer(10_000_000_000, Decimal('.20')))
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (), 'fixture', builder_removed=True))
        book.observe(ledger.InstanceObservation(start, 'stopped', 'fixture'))
        with book.transaction() as state:
            state.gate_reservations = [box]
        settings = config.read_settings(self.settings)
        state = book.read_snapshot()
        now = midnight + 1800
        bill = ledger.ChargeRead('2026-01-15', midnight, start, midnight, Decimal('.35'), Decimal(0), Decimal(0), (
            ledger.UsageTypeCost('EUS2-SpotUsage:g6.2xlarge', Decimal('.12'), Decimal('.25'), 'Hrs'),
            ledger.UsageTypeCost('USE2-EUS2-AWS-Out-Bytes', Decimal('.20'), Decimal(10), 'GB'),
            ledger.UsageTypeCost('TimedStorage-ByteHrs', Decimal('.03'))))
        for bills in ((), (bill,)):
            with self.subTest(billed=bool(bills)):
                days = ledger.gate_spend_days(state, settings, bills, now)
                today, yesterday = aws_costs.day_rows(state, days, bills, (), settings, {}, 'us-east-2', now)
                self.assertEqual(yesterday['amount_usd'], '0.35' if bills else '0.32')
                self.assertEqual(yesterday['runs_list'][0]['cost_usd'], '0.32')
                self.assertEqual(yesterday['no_run_usd'], '0.03' if bills else '0.00')
                self.assertEqual(yesterday['unrecorded_compute_usd'], '0.00')
                self.assertEqual(today['runs_list'][0]['cost_usd'], '0.12')

    def test_billed_gpu_runs_split_the_billed_transfer(self) -> None:
        start = instant('2026-01-15T00:00:00+00:00')
        midnight = start + 86400
        box = ledger.GateReservation('first', start, start + 900, Decimal('.48'), Decimal(0),
            state=ledger.GateTerminated(start + 900, 'i-first'), instance_type='g6.2xlarge', region='eu-south-2',
            gpu_bundle_transfer=ledger.GpuBundleTransfer(10_000_000_000, Decimal('.20')))
        second = replace(box, attempt='second', gpu_bundle_transfer=ledger.GpuBundleTransfer(
            20_000_000_000, Decimal('.40')))
        state = ledger.LedgerEvidence(gate_reservations=[box, second])
        bill = ledger.ChargeRead('2026-01-15', midnight, start, midnight, Decimal('.34'), Decimal(0), Decimal(0), (
            ledger.UsageTypeCost('EUS2-SpotUsage:g6.2xlarge', Decimal('.24'), Decimal('.50'), 'Hrs'),
            ledger.UsageTypeCost('USE2-EUS2-AWS-Out-Bytes', Decimal('.10'), Decimal(30), 'GB')))
        _today, billed = aws_costs.day_rows(state, (), (bill,), (), None, {}, 'us-east-2', midnight)
        self.assertEqual([row['cost_usd'] for row in billed['runs_list']], ['0.15', '0.19'])
        self.assertEqual(billed['unrecorded_compute_usd'], '0.00')
        self.assertEqual(billed['no_run_usd'], '0.00')
        self.assertEqual(billed['amount_usd'], '0.34')
