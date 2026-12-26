#!/usr/bin/env python3
"""Check that install.sh runs the real installed-hook check as its last step."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import override

from scripts.lib import copy_record, session_folder
from scripts.lib.checkout_test_support import (copy_runtime, direct_test_fixture_environment,
                                               without_user_test_manager)
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

SOURCE = Path(__file__).resolve().parents[3]
INSTALL_SCRIPT = SOURCE / "scripts/berth/install/install.sh"
CHECK_CLASS = "scripts.berth.tests.check_installed_hooks.HookWrapperTests"
# Log each folder that mktemp makes for the install, then make it with the real mktemp.
LOGGED_MKTEMP = """#!/usr/bin/env bash
set -o pipefail
{mktemp} "$@" | tee -a {log}
"""
# Log the TMPDIR of the check when it holds the scratch record.
CHECK_PYTHON = """#!/usr/bin/env bash
if [[ "${{@: -1}}" == scripts.berth.tests.check_installed_hooks ]]; then
    test -f "$TMPDIR/{record}" || exit 1
    echo "$TMPDIR" > {log}
fi
exec {python} "$@"
"""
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
        real_mktemp = shutil.which("mktemp")
        assert real_mktemp is not None
        mktemp = cargo.with_name("mktemp")
        _ = mktemp.write_text(LOGGED_MKTEMP.format(
            mktemp=shlex.quote(real_mktemp), log=shlex.quote(str(self.root / "mktemp-folders"))), encoding="utf-8")
        mktemp.chmod(0o755)
        python = cargo.with_name("python")
        _ = python.write_text(CHECK_PYTHON.format(
            record=copy_record.RECORD, log=shlex.quote(str(self.root / "folder")),
            python=shlex.quote(sys.executable)), encoding="utf-8")
        python.chmod(0o755)
        self.home.mkdir()
        self.repository.mkdir()
        _ = (self.repository / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")

    @override
    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_the_real_check_loads_runs_last_and_fails_the_install_without_an_engine(self) -> None:
        self.assert_the_check_runs_last(INSTALL_SCRIPT, {**os.environ, "TMPDIR": str(self.root)})

    def test_the_check_runs_from_the_temporary_folder_of_a_detached_run(self) -> None:
        # The installed checkout has no build output, so its tests use the temporary folder of the caller.
        checkout = self.root / "checkout"
        copy_runtime(checkout)
        session = self.root / "session"
        detached = session / "unit/t/0123456789ab/tmp"
        detached.mkdir(parents=True)
        environment = without_user_test_manager(self.root, direct_test_fixture_environment(self.root))
        _ = write_config_fixture(self.root / "config/scratch.conf")
        # The check is a separate direct test, so it needs a different caller from this test.
        self.assert_the_check_runs_last(checkout / "scripts/berth/install/install.sh", {
            **environment, "TMPDIR": str(detached), session_folder.ROOT_ENV: str(session),
            "CODEX_THREAD_ID": str(uuid.uuid4())})
        self.assertEqual(list(detached.iterdir()), [])

    def assert_the_check_runs_last(self, install_script: Path, environment: dict[str, str]) -> None:
        """Install with an empty home: the real check loads its module, finds no engine there and stops."""
        environment = {
            **environment,
            "SCRATCH_ROOT": str(self.root / "scratch"),
            "CLAUDE_PYTHON": str(self.root / "bin/python"),
            "HOME": str(self.home),
            "CARGO_HOME": str(self.cargo_home),
            "PATH": os.pathsep.join([str(self.root / "bin"), str(self.cargo_home / "bin"), os.environ["PATH"]]),
        }
        result = subprocess.run(["bash", str(install_script), str(self.repository)], env=environment,
                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(result.stdout.endswith("Checking the installed hooks\n"), result.stderr)
        self.assertNotIn("Failed to import", result.stderr)
        self.assertIn(f"setUpClass ({CHECK_CLASS})", result.stderr)
        self.assertIn("this suite never installs anything", result.stderr)
        self.assertTrue(result.stderr.endswith(
            "cargo-berth install failed during installed hook check: the new engine stays installed\n"))
        self.assertTrue((self.cargo_home / "bin/cargo-berth").is_file())
        staging, = (self.root / "mktemp-folders").read_text(encoding="utf-8").splitlines()
        self.assertTrue(Path(staging).name.startswith("cargo-berth-install."), staging)
        check_directory = Path((self.root / "folder").read_text(encoding="utf-8").strip())
        self.assertEqual(check_directory.parent, self.root / "scratch")
        self.assertTrue(check_directory.name.startswith("cargo-berth-check-"), check_directory)
        self.assertFalse(check_directory.exists(), "the check folder is gone")


if __name__ == "__main__":
    _ = unittest.main()
