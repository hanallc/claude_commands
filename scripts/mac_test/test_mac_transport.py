"""Check the status printed by a command over SSH."""
from __future__ import annotations

import subprocess
import unittest

from scripts.mac_test import mac_transport


class MacCommandTests(unittest.TestCase):
    def test_only_one_complete_printed_status_confirms_the_command(self) -> None:
        for output, expected in (
            ("data\nrc=0\n", 0), ("data\nrc=7\n", 7), ("rc=255\r\n", 255),
            ("", -1), ("rc=bad\n", -1), ("rc=256\n", -1), ("rc=0tail\n", -1),
            ("rc=0\nrc=0\n", -1), ("rc=0", -1), ("rc=00\n", -1),
        ):
            with self.subTest(output=output):
                result = mac_transport.run_mac_command(["ssh", "mac"], "unused",
                    lambda argv: subprocess.CompletedProcess(argv, 0, output, ""),
                    marker=mac_transport.MacStatusMarker.RC)
                if expected == -1:
                    self.assertIsInstance(result, mac_transport.MacCommandUnconfirmed)
                else:
                    assert isinstance(result, mac_transport.MacCommandExited)
                    self.assertEqual(result.status, expected)
                    self.assertEqual(result.output, "data\n" if output.startswith("data") else "")

        def capture(argv: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["/bin/sh", "-c", argv[-1]], capture_output=True, text=True, check=False, timeout=5)

        result = mac_transport.run_mac_command(["ssh", "mac"], "exit 42", capture)
        assert isinstance(result, mac_transport.MacCommandExited)
        self.assertEqual(result.status, 42)
