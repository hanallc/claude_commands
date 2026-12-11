"""Real verify.sh Mac copy results with disposable tools."""
from __future__ import annotations

import unittest
from typing import final

from scripts.direct.verify_mac_offload_test_support import CARGO_STUB, VerifyMacOffloadFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class VerifyMacCopyResultsTests(VerifyMacOffloadFixture):
    def test_copy_waits_for_the_cargo_start_record(self) -> None:
        # Fail if the fixture frees the Mac before Cargo publishes its start record.
        code = CARGO_STUB.replace(
            '    os.replace(root / "cargo-compiling.new", root / "cargo-compiling")',
            '''    assert not (root / "mac-free").exists(), "The Mac became free before Cargo reported its start"
    os.replace(root / "cargo-compiling.new", root / "cargo-compiling")''',
        )
        self.assertNotEqual(code, CARGO_STUB)
        self.write_executable(self.bin_directory / "cargo", code)
        process, _, cargo_fd = self.start_copy_call(
            "--filter", "alpha", copy={"TEST_COPY_MAC": "passed", "TEST_COPY_STATUS": "0"})
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_natedev_cargo_stopped(cargo_fd)
        self.assert_copy_record("won", "mac")

    def test_copy_failure_first_stops_natedev_and_exits_with_the_copy_status(self) -> None:
        process, _, cargo_fd = self.start_copy_call(copy={"TEST_COPY_MAC": "failed", "TEST_COPY_STATUS": "42"})
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 42, output + errors)
        self.assert_natedev_cargo_stopped(cargo_fd)
        self.assertEqual(self.saved_results(), [])
        self.assert_copy_record("won", "mac")
        record = self.last_call()
        self.assertEqual((record["status"], record["mac"], record["mac_reason"], record["mac_s"]),
                         (42, "failed", "", 2.5))

    def test_copy_filtered_pass_first_stops_natedev_and_records_a_mac_pass(self) -> None:
        process, _, cargo_fd = self.start_copy_call(
            "--filter", "alpha", copy={"TEST_COPY_MAC": "passed", "TEST_COPY_STATUS": "0"})
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertIn("PASS on the Mac (macOS), so nothing ran on natedev.", output)
        self.assert_natedev_cargo_stopped(cargo_fd)
        saved = self.saved_results()
        self.assertEqual(len(saved), 1)
        self.assertIn("host=mac\n", saved[0].read_text())
        self.assert_copy_record("won", "mac")
        record = self.last_call()
        self.assertEqual((record["status"], record["mac"], record["mac_s"]), (0, "passed_filter", 2.5))

    def test_copy_full_pass_first_stops_natedev_and_ends_the_call(self) -> None:
        process, _, cargo_fd = self.start_copy_call(copy={"TEST_COPY_MAC": "passed", "TEST_COPY_STATUS": "0"})
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertIn("PASS on the Mac (macOS), so nothing ran on natedev.", output)
        self.assert_natedev_cargo_stopped(cargo_fd)
        saved = self.saved_results()
        self.assertEqual(len(saved), 1)
        self.assertIn("host=mac\n", saved[0].read_text())
        self.assert_copy_record("won", "mac")
        record = self.last_call()
        self.assertEqual((record["status"], record["mac"], record["mac_s"]), (0, "passed_full", 2.5))


if __name__ == "__main__":
    _ = unittest.main()
