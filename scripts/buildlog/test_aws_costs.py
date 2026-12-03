"""Check the costs shown for AWS runs."""

from dataclasses import replace
from decimal import Decimal

from scripts.aws_target import config, ledger
from scripts.aws_target.ledger_test_support import CostFixture, instant
from scripts.buildlog import aws_costs
from scripts.buildlog.test_index import use_test_log

use_test_log()


class AwsCostsTests(CostFixture):
    def test_only_the_remote_gpu_run_has_a_transfer_estimate(self) -> None:
        start = instant('2026-01-15T00:00:00+00:00')
        midnight = start + 86400
        box_start = midnight - 900
        box = ledger.GateReservation('remote', box_start, midnight + 900, Decimal('.48'), Decimal(0),
            state=ledger.GateTerminated(midnight + 900, 'i-remote'), instance_type='g6.2xlarge', region='eu-south-2',
            gpu_bundle_transfer=ledger.GpuBundleTransfer(10_000_000_000, Decimal('.20')))
        home = replace(box, attempt='home', region='us-east-2', state=ledger.GateTerminated(midnight + 900, 'i-home'),
                       gpu_bundle_transfer=ledger.NoGpuBundleTransfer())
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (), 'fixture', builder_removed=True))
        book.observe(ledger.InstanceObservation(start, 'stopped', 'fixture'))
        with book.transaction() as state:
            state.gate_reservations = [box, home]
        settings = config.read_settings(self.settings)
        state = book.read_snapshot()
        now = midnight + 1800
        bill = ledger.ChargeRead('2026-01-15', midnight, start, midnight, Decimal('.37'), Decimal(0), Decimal(0), (
            ledger.UsageTypeCost('EUS2-SpotUsage:g6.2xlarge', Decimal('.12'), Decimal('.25'), 'Hrs'),
            ledger.UsageTypeCost('USE2-SpotUsage:g6.2xlarge', Decimal('.12'), Decimal('.25'), 'Hrs'),
            ledger.UsageTypeCost('USE2-EUS2-AWS-Out-Bytes', Decimal('.10'), Decimal(10), 'GB'),
            ledger.UsageTypeCost('TimedStorage-ByteHrs', Decimal('.03'))))
        for bills in ((), (bill,)):
            with self.subTest(billed=bool(bills)):
                days = ledger.gate_spend_days(state, settings, bills, now)
                today, yesterday = aws_costs.day_rows(state, days, bills, (), settings, {}, 'us-east-2', now)
                self.assertEqual(yesterday['amount_usd'], '0.37' if bills else '0.24')
                home_run, remote_run = yesterday['runs_list']
                self.assertEqual((home_run['id'], home_run['cost_usd']), ('home', '0.12'))
                self.assertNotIn('gpu_bundle_transfer_estimate', home_run)
                self.assertEqual((remote_run['id'], remote_run['cost_usd']), ('remote', '0.12'))
                self.assertEqual(remote_run.get('gpu_bundle_transfer_estimate'),
                                 {'size_bytes': 10_000_000_000, 'usd': '0.20'})
                self.assertEqual(yesterday['no_run_usd'], '0.13' if bills else '0.00')
                self.assertEqual(yesterday['unrecorded_compute_usd'], '0.00')
                self.assertEqual([row['cost_usd'] for row in today['runs_list']], ['0.12', '0.12'])
                self.assertTrue(all('gpu_bundle_transfer_estimate' not in row for row in today['runs_list']))
