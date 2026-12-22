from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import cast
import unittest

from scripts.build_queue import remote_use


class RemoteUseTests(unittest.TestCase):
    def sidecar(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory())) / "run.sidecar.json"

    def test_a_published_record_reads_back_with_each_known_and_unknown_field(self) -> None:
        sidecar = self.sidecar()
        for use in (remote_use.RemoteUse(8, 3 << 30, 4242, 10.0, region="eu-south-2"),
                    remote_use.RemoteUse(8, 3 << 30, 4242, 10.0),
                    remote_use.RemoteUse(remote_use.UnknownVcpus(), remote_use.UnknownUse(), remote_use.PidNotReported(), 11.0)):
            with self.subTest(use=use):
                remote_use.publish(sidecar, use)
                self.assertEqual(remote_use.read(sidecar), use)

    def test_a_spot_retry_reads_back_with_each_lost_machine(self) -> None:
        sidecar = self.sidecar()
        spot = remote_use.SpotRetry((remote_use.LostMachine(100.0, 820.0, True), remote_use.LostMachine(900.0, 0.0, False)),
                                    1000.0)
        use = remote_use.RemoteUse(8, 3 << 30, 4242, 1500.0, region="us-east-2", spot=spot)
        remote_use.publish(sidecar, use)
        self.assertEqual(remote_use.read(sidecar), use)

    def test_a_record_without_a_spot_retry_reads_as_no_spot_retry(self) -> None:
        sidecar = self.sidecar()
        remote_use.publish(sidecar, remote_use.RemoteUse(8, 3 << 30, 4242, 10.0, region="eu-south-2"))
        record = cast(dict[str, object], json.loads(remote_use.use_path(sidecar).read_text()))
        _ = record.pop("spot", None)
        _ = remote_use.use_path(sidecar).write_text(json.dumps(record))
        self.assertEqual(remote_use.read(sidecar), remote_use.RemoteUse(8, 3 << 30, 4242, 10.0, region="eu-south-2"))

    def test_a_record_without_a_region_reads_as_region_not_reported(self) -> None:
        sidecar = self.sidecar()
        remote_use.publish(sidecar, remote_use.RemoteUse(8, 3 << 30, 4242, 10.0, region="eu-south-2"))
        record = cast(dict[str, object], json.loads(remote_use.use_path(sidecar).read_text()))
        del record["region"]
        _ = remote_use.use_path(sidecar).write_text(json.dumps(record))
        self.assertEqual(remote_use.read(sidecar), remote_use.RemoteUse(8, 3 << 30, 4242, 10.0))

    def test_a_box_cpu_reads_back_and_an_older_record_reads_as_cpu_not_reported(self) -> None:
        sidecar = self.sidecar()
        use = remote_use.RemoteUse(32, 3 << 30, 4242, 10.0, region="us-east-2", cpu=remote_use.BoxCpu(88.5, 63.25))
        remote_use.publish(sidecar, use)
        self.assertEqual(remote_use.read(sidecar), use)
        record = cast(dict[str, object], json.loads(remote_use.use_path(sidecar).read_text()))
        del record["cpu"]
        _ = remote_use.use_path(sidecar).write_text(json.dumps(record))
        self.assertEqual(remote_use.read(sidecar), remote_use.RemoteUse(32, 3 << 30, 4242, 10.0, region="us-east-2"))

    def test_a_missing_or_unreadable_record_reads_as_no_use_with_its_reason(self) -> None:
        sidecar = self.sidecar()
        self.assertEqual(remote_use.read(sidecar), remote_use.NoRemoteUse("the remote run has not reported its use"))
        _ = remote_use.use_path(sidecar).write_text('{"kind":"RemoteUse","vcpus":"eight"}')
        self.assertEqual(remote_use.read(sidecar), remote_use.NoRemoteUse("the remote use record is unreadable"))
        remote_use.clear(sidecar)
        self.assertFalse(remote_use.use_path(sidecar).exists())


if __name__ == "__main__":
    _ = unittest.main()
