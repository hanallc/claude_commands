"""Check the lane limits and target switches with private fixture settings."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.build_queue import limits_view
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture


class LaneSettingsTests(unittest.TestCase):
    def test_mac_lanes_are_editable_down_to_zero(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"CONF_DIR": directory}):
            _ = write_config_fixture(Path(directory) / "build_targets.conf",
                "enabled.mac=on\n# whole: 0..1\nlanes.mac.bevy_brp=1\n# whole: 0..1\nlanes.mac.hana=0\n"
                + "enabled.mac-linux=off\n# whole: 0..1\nlanes.mac-linux.claude_commands=1\n")
            settings = limits_view.lane_settings(conf.read("build_targets"))
        self.assertEqual({key: settings[key] for key in ("lanes.mac.bevy_brp", "lanes.mac.hana",
                                                         "lanes.mac-linux.claude_commands")},
                         {"lanes.mac.bevy_brp": "1", "lanes.mac.hana": "0", "lanes.mac-linux.claude_commands": "1"})
