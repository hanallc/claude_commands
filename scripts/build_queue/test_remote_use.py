from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from scripts.build_queue import remote_use


class RemoteUseTests(unittest.TestCase):
    def sidecar(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory())) / "run.sidecar.json"

    def test_a_published_record_reads_back_with_each_known_and_unknown_field(self) -> None:
        sidecar = self.sidecar()
        for use in (remote_use.RemoteUse(8, 3 << 30, 4242, 10.0),
                    remote_use.RemoteUse(remote_use.UnknownVcpus(), remote_use.UnknownUse(), remote_use.PidNotReported(), 11.0)):
            with self.subTest(use=use):
                remote_use.publish(sidecar, use)
                self.assertEqual(remote_use.read(sidecar), use)

    def test_a_missing_or_unreadable_record_reads_as_no_use_with_its_reason(self) -> None:
        sidecar = self.sidecar()
        self.assertEqual(remote_use.read(sidecar), remote_use.NoRemoteUse("the remote run has not reported its use"))
        _ = remote_use.use_path(sidecar).write_text('{"kind":"RemoteUse","vcpus":"eight"}')
        self.assertEqual(remote_use.read(sidecar), remote_use.NoRemoteUse("the remote use record is unreadable"))
        remote_use.clear(sidecar)
        self.assertFalse(remote_use.use_path(sidecar).exists())


if __name__ == "__main__":
    _ = unittest.main()
