"""Tests for the machine names that come from configuration."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast, final, override
from unittest.mock import patch

from scripts.lib import machines

MACHINES = "aliases=home laptop\nhome.platform=linux\nhome.hosts=home-host\nlaptop.platform=darwin\nlaptop.hosts=Laptop-Host\n"


@final
class MachinesTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.configuration = Path()

    @override
    def setUp(self) -> None:
        self.configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(self.configuration)})))
        _ = (self.configuration / "machines.conf").write_text(MACHINES, encoding="utf-8")

    def write_targets(self, text: str) -> None:
        _ = (self.configuration / "build_targets.conf").write_text(text, encoding="utf-8")

    def test_this_and_other_machine_follow_the_platform(self) -> None:
        with patch.object(sys, "platform", "linux"):
            self.assertEqual(machines.this_machine(), "home")
            self.assertEqual(machines.other_machine(), "laptop")
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(machines.this_machine(), "laptop")
            self.assertEqual(machines.other_machine(), "home")

    def test_machine_alias_reads_aliases_and_host_names_without_case(self) -> None:
        for name, alias in (("laptop", "laptop"), ("LAPTOP", "laptop"), ("laptop-host", "laptop"),
                            ("HOME-HOST", "home"), ("Home", "home")):
            with self.subTest(name=name):
                self.assertEqual(machines.machine_alias(name), machines.MachineAlias(alias))
        refused = machines.machine_alias("other-host")
        assert isinstance(refused, machines.MachineNameRefused)
        for name in ("other-host", "home", "laptop", "Laptop-Host"):
            self.assertIn(name, refused.reason)

    def test_home_machine_is_the_one_local_target(self) -> None:
        self.write_targets("targets=laptop,home\nkind.laptop=ssh\nkind.home=local\n")
        self.assertEqual(machines.home_machine(), "home")

    def test_home_machine_refuses_zero_or_two_local_targets(self) -> None:
        for text, count in (("targets=laptop,home\nkind.laptop=ssh\nkind.home=ssh\n", 0),
                            ("targets=laptop,home\nkind.laptop=local\nkind.home=local\n", 2)):
            with self.subTest(count=count):
                self.write_targets(text)
                with self.assertRaisesRegex(machines.MachineConfigError, f"found {count}"):
                    _ = machines.home_machine()

    def test_home_machine_must_be_a_machine_alias(self) -> None:
        self.write_targets("targets=laptop,builder\nkind.laptop=ssh\nkind.builder=local\n")
        with self.assertRaisesRegex(machines.MachineConfigError, "'builder' is not an alias"):
            _ = machines.home_machine()


if __name__ == "__main__":
    _ = unittest.main()
