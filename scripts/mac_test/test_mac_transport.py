"""Check the status printed by a command over SSH."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr
import io
import subprocess
import sys
import unittest

from scripts.mac_test import mac_transport


class MacCommandTests(unittest.TestCase):
    def test_only_one_complete_printed_status_confirms_the_command(self) -> None:
        for output, expected in (
            ("data\nrc=0\n", 0), ("data\nrc=7\n", 7), ("rc=255\r\n", 255),
            ("", -1), ("rc=bad\n", -1), ("rc=256\n", -1), ("rc=0tail\n", -1),
            ("rc=0\nrc=0\n", -1), ("rc=0", -1), ("rc=00\n", -1),
            ("diagnostic\vrc=0\n", -1), ("diagnostic\rrc=0\n", -1), ("rc=0\r\r\n", -1),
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

    def test_final_status_must_follow_the_size_record(self) -> None:
        body = "fetch_kib=12\n"
        self.assertIsInstance(mac_transport.read_mac_status(0, "rc=0\n" + body, "", final_marker=True),
                              mac_transport.MacCommandUnconfirmed)
        result = mac_transport.read_mac_status(0, body + "rc=0\n", "", final_marker=True)
        self.assertIsInstance(result, mac_transport.MacCommandExited)
        assert isinstance(result, mac_transport.MacCommandExited)
        self.assertEqual(result.output, body)

    def test_stream_requires_a_complete_status_line(self) -> None:
        for reply, expected in ((b"notice\rmac_exit=0\n", 255), (b"mac_exit=0\r", 255),
                                (b"mac_exit=0", 255), (b"notice\r\nmac_exit=0\r\n", 0)):
            with self.subTest(reply=reply), ExitStack() as ssh, redirect_stderr(io.StringIO()):
                command = [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({reply!r})"]
                remote = mac_transport.RemoteRun()
                output: list[str] = []
                self.assertEqual(mac_transport.stream_remote(command, remote, ssh, write=output.append), expected)
                self.assertIs(remote.state, mac_transport.RemoteState.LIVE if expected else mac_transport.RemoteState.EXITED)
                self.assertEqual("".join(output), reply.decode().replace("\r\n", "\n"))
