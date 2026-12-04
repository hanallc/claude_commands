"""Check gate refusals for missing target settings."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.build_targets import gate_targets, target_config
from scripts.lib import conf


class ScalerGateExclusionTests(unittest.TestCase):
    def test_names_each_missing_scaler_setting(self) -> None:
        entries = {
            "enabled.claude-aws": "on",
            "lanes.claude-aws.claude_commands": "8",
            "needs.claude-aws.claude_commands": "cpu",
            "cap.claude-aws.claude_commands": "0.80",
        }
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            target = target_config.ScalerTarget("claude-aws", path.with_name("cloud_gate.conf"))
            for missing in entries:
                with self.subTest(missing=missing):
                    _ = path.write_text("".join(f"{key}={value}\n" for key, value in entries.items() if key != missing))
                    self.assertIn(missing, gate_targets.scaler_gate_exclusion(conf.read(path), target))
