"""Real verify.sh Mac local arguments with disposable tools."""
from __future__ import annotations

import unittest
from typing import final
from scripts.direct.verify_machine_pin_test_support import FIXTURE_PRODUCER, PIN_ENVIRONMENT, machine_pin
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture


@final
class VerifyMacLocalArgumentsTests(VerifyMacOffloadFixture):
    def test_local_flag_accepts_linux_reasons_that_contain_reservation_letters(self) -> None:
        for reason in ("uses a threshold only Linux reports", "needs Wayland; the household fixture is Linux only"):
            with self.subTest(reason=reason):
                result = self.verify("test", "sample", "--local", reason, "--no-cache")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(self.local_runs()), 1)
                self.clear_observations()

    def test_local_flag_parses_before_and_after_filter(self) -> None:
        reason = "uses Linux filesystem semantics"
        cases = (
            ("test", "sample", "--local", reason, "--filter", "alpha"),
            ("test", "sample", "--filter", "alpha", "--local", reason),
        )

        conversions = [machine_pin((*arguments, "--no-cache")) for arguments in cases]
        for arguments, (command, permission) in zip(cases, conversions, strict=True):
            with self.subTest(arguments=arguments):
                self.assertEqual(command, ("test", "sample", "--filter", "alpha", "--no-cache"))
                self.assertEqual(permission, {PIN_ENVIRONMENT: f"natedev\t{FIXTURE_PRODUCER}\t{reason}"})

        self.clear_observations()
        command, permission = conversions[0]
        result = self.verify(*command, extra=permission)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.runner_events(), [])
        local = self.local_runs()
        self.assertEqual(len(local), 1)
        self.assertNotIn("--local", local[0]["args"])
        self.assertNotIn(reason, local[0]["args"])
        record = self.last_call()
        self.assertEqual(record["command"], "test sample --filter alpha")
        self.assertEqual(record["mac_reason"], "local_flag")
        # List 2602: the reason comes from the producer's run pin.
        self.assertEqual(record["local_reason"], f"producer {FIXTURE_PRODUCER}: {reason}")


if __name__ == "__main__":
    _ = unittest.main()
