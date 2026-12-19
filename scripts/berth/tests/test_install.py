#!/usr/bin/env python3
"""Check that install.sh runs the installed-hook check as its last step."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

INSTALL_SCRIPT = Path(__file__).resolve().parents[1] / "install/install.sh"
CHECK_MODULE = "scripts.berth.tests.check_installed_hooks"
FAKE_CARGO = """#!/usr/bin/env bash
mkdir -p "$CARGO_TARGET_DIR/release"
printf '#!/bin/sh\\n' > "$CARGO_TARGET_DIR/release/cargo-berth"
"""
FAKE_PY = """#!/usr/bin/env bash
printf '%s\\n' "$PWD" "$@" > "$CHECK_CALL_FILE"
if [[ -n ${CHECK_FAILS-} ]]; then
    printf 'FAIL: test_fixture (berth.tests.check_installed_hooks.HookWrapperTests)\\n' >&2
    exit 1
fi
printf 'OK\\n' >&2
"""


def write_executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class InstallCheckTests(unittest.TestCase):
    """Run a copy of install.sh with a fake build and a fake check."""

    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temporary_directory: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
            prefix="cargo-berth-install-test.")
        self.root: Path = Path(self.temporary_directory.name)
        self.scripts: Path = self.root / "claude/scripts"
        self.installer: Path = self.scripts / "berth/install/install.sh"
        self.repository: Path = self.root / "cargo-liner"
        self.cargo_home: Path = self.root / "cargo"
        self.call_file: Path = self.root / "check-call"

    @override
    def setUp(self) -> None:
        self.installer.parent.mkdir(parents=True)
        _ = shutil.copy2(INSTALL_SCRIPT, self.installer)
        write_executable(self.scripts / "lib/py", FAKE_PY)
        write_executable(self.root / "bin/cargo", FAKE_CARGO)
        self.repository.mkdir()
        _ = (self.repository / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")

    @override
    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def install(self, *, check_fails: bool) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "CARGO_HOME": str(self.cargo_home),
            "PATH": os.pathsep.join([str(self.root / "bin"), str(self.cargo_home / "bin"), os.environ["PATH"]]),
            "TMPDIR": str(self.root),
            "CHECK_CALL_FILE": str(self.call_file),
        }
        _ = environment.pop("CHECK_FAILS", None)
        if check_fails:
            environment["CHECK_FAILS"] = "1"
        return subprocess.run(["bash", str(self.installer), str(self.repository)], env=environment,
                              capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def test_install_runs_the_installed_hook_check_last(self) -> None:
        result = self.install(check_fails=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith("Checking the installed hooks\n"))
        self.assertEqual(self.call_file.read_text(encoding="utf-8").splitlines(),
                         [str(self.scripts.parent.resolve()), "-m", "unittest", CHECK_MODULE])

    def test_the_check_module_name_loads_from_the_checkout_root(self) -> None:
        # The fake check above takes any name, so prove the real name loads; "berth" alone is no package.
        self.assertIsNotNone(importlib.util.find_spec(CHECK_MODULE))
        self.assertIsNone(importlib.util.find_spec("berth"))

    def test_a_failed_check_shows_in_the_install_output_and_fails_the_install(self) -> None:
        result = self.install(check_fails=True)

        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL: test_fixture (berth.tests.check_installed_hooks.HookWrapperTests)", result.stderr)
        self.assertTrue(result.stderr.endswith(
            "cargo-berth install failed during installed hook check: the new engine stays installed\n"))
        self.assertTrue((self.cargo_home / "bin/cargo-berth").is_file())


if __name__ == "__main__":
    _ = unittest.main()
