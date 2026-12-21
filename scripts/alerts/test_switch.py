"""Test the Alerts page switches and that each switchable sender asks its switch."""
from __future__ import annotations

import ast
from contextlib import redirect_stderr
import io
import os
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import MagicMock, patch

from scripts.alerts import registry, switch
from scripts.review_links import alerts_page

REPOSITORY = Path(__file__).resolve().parents[2]
# The sender tests and Darwin eval cover these alerts.
NIX_ALERTS = frozenset({6, 7, 8})


def alert_constants(source: str) -> set[int]:
    """The values of the module-level constants whose names end in ALERT."""
    values: set[int] = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, int):
            if any(isinstance(target, ast.Name) and target.id.endswith("ALERT") for target in node.targets):
                values.add(node.value.value)
    return values


class SwitchTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        config = self.enterContext(tempfile.TemporaryDirectory(prefix="alerts-switch-test-"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": config})))

    def write(self, value: str) -> None:
        _ = (Path(os.environ["CONF_DIR"]) / f"{switch.FILE}.conf").write_text(f"{switch.KEY}={value}\n")

    def test_none_switches_no_alert_off(self) -> None:
        self.write(switch.NONE)
        self.assertEqual(switch.switched_off(), frozenset())
        self.assertTrue(switch.allowed(4))

    def test_a_listed_alert_is_off(self) -> None:
        self.write("4 12")
        self.assertEqual(switch.switched_off(), frozenset({4, 12}))
        self.assertFalse(switch.allowed(4))
        self.assertTrue(switch.allowed(5))

    def test_a_read_fault_never_silences_an_alert(self) -> None:
        self.assertIsNone(switch.switched_off())
        self.assertTrue(switch.allowed(4))
        self.write("4 four")
        self.assertIsNone(switch.switched_off())
        self.assertTrue(switch.allowed(4))

    def test_a_missing_file_or_key_writes_no_warning(self) -> None:
        error = io.StringIO()
        with redirect_stderr(error), patch("subprocess.run") as run:
            self.assertTrue(switch.allowed(4))
            _ = (Path(os.environ["CONF_DIR"]) / f"{switch.FILE}.conf").write_text("other=1\n")
            self.assertEqual(switch.switched_off(), frozenset())
        self.assertEqual(error.getvalue(), "")
        self.assertFalse(cast(MagicMock, run).called)

    def test_changed_adds_and_removes_one_number(self) -> None:
        self.assertEqual(switch.changed(frozenset({12}), 4, False), "4 12")
        self.assertEqual(switch.changed(frozenset({4, 12}), 4, True), "12")
        self.assertEqual(switch.changed(frozenset({4}), 4, True), switch.NONE)

    def test_main_exit_codes(self) -> None:
        self.write("4")
        self.assertEqual(switch.main(["allowed", "4"]), 3)
        self.assertEqual(switch.main(["allowed", "5"]), 0)
        with patch("sys.stderr"):
            self.assertEqual(switch.main(["allowed", "four"]), 2)


class SenderTests(unittest.TestCase):
    def test_each_switchable_sender_asks_its_switch(self) -> None:
        for alert in registry.alerts():
            if (not alerts_page.switchable(alert) or alert.number in alerts_page.OWN_SETTINGS
                    or alert.number in NIX_ALERTS):
                continue
            with self.subTest(alert=alert.number, program=alert.program):
                source = (REPOSITORY / alert.program).read_text()
                self.assertIn("switch.allowed(", source)
                self.assertIn(alert.number, alert_constants(source))


if __name__ == "__main__":
    _ = unittest.main()
