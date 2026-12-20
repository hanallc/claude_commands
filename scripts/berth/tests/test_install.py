#!/usr/bin/env python3
"""Check that install.sh runs the real installed-hook check as its last step."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

INSTALL_SCRIPT = Path(__file__).resolve().parents[1] / "install/install.sh"
CHECK_CLASS = "scripts.berth.tests.check_installed_hooks.HookWrapperTests"
FAKE_CARGO = """#!/usr/bin/env bash
mkdir -p "$CARGO_TARGET_DIR/release"
printf '#!/bin/sh\\n' > "$CARGO_TARGET_DIR/release/cargo-berth"
"""


class InstallCheckTests(unittest.TestCase):
    """Run install.sh with a fake build, then the real check in an empty home."""

    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temporary_directory: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
            prefix="cargo-berth-install-test.")
        self.root: Path = Path(self.temporary_directory.name)
        self.home: Path = self.root / "home"
        self.repository: Path = self.root / "cargo-liner"
        self.cargo_home: Path = self.root / "cargo"

    @override
    def setUp(self) -> None:
        cargo = self.root / "bin/cargo"
        cargo.parent.mkdir(parents=True)
        _ = cargo.write_text(FAKE_CARGO, encoding="utf-8")
        cargo.chmod(0o755)
        self.home.mkdir()
        self.repository.mkdir()
        _ = (self.repository / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")

    @override
    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_the_real_check_loads_runs_last_and_fails_the_install_without_an_engine(self) -> None:
        # The empty home has no installed engine, so the real check loads its module and then stops.
        environment = {
            **os.environ,
            "HOME": str(self.home),
            "CARGO_HOME": str(self.cargo_home),
            "PATH": os.pathsep.join([str(self.root / "bin"), str(self.cargo_home / "bin"), os.environ["PATH"]]),
            "TMPDIR": str(self.root),
        }
        result = subprocess.run(["bash", str(INSTALL_SCRIPT), str(self.repository)], env=environment,
                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(result.stdout.endswith("Checking the installed hooks\n"))
        self.assertNotIn("Failed to import", result.stderr)
        self.assertIn(f"setUpClass ({CHECK_CLASS})", result.stderr)
        self.assertIn("this suite never installs anything", result.stderr)
        self.assertTrue(result.stderr.endswith(
            "cargo-berth install failed during installed hook check: the new engine stays installed\n"))
        self.assertTrue((self.cargo_home / "bin/cargo-berth").is_file())


if __name__ == "__main__":
    _ = unittest.main()
