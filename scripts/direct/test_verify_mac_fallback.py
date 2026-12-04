"""Real verify.sh Mac fallback with disposable tools."""
from __future__ import annotations

import unittest
from scripts.lint.memory_test_support import write_config_fixture
from pathlib import Path
from typing import final
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture


@final
class VerifyMacFallbackTests(VerifyMacOffloadFixture):
    def test_excluded_mac_reason_is_recorded_without_calling_offload(self) -> None:
        for lanes, reason in ((0, "repo"), (1, "linux_only")):
            with self.subTest(reason=reason):
                self.clear_observations()
                _ = write_config_fixture(self.root / "build_targets.conf", f"lanes.mac.{self.root.name}={lanes}\n")
                Path(self.environment["MAC_TEST_CONFIG"]).unlink()
                _ = write_config_fixture(Path(self.environment["MAC_TEST_CONFIG"]),
                                         f"linux_only.{self.root.name}=sample\n", template="mac_test")
                result = self.verify("test", "sample", "--no-cache")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.runner_events(), [])
                self.assertEqual(self.last_call()["local_reason"], reason)
                self.assertEqual(self.routing_record()["target"], "natedev")


if __name__ == "__main__":
    _ = unittest.main()
