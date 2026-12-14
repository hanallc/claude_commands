"""Prove build folder removal with sandbox-exec on macOS."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.lib import removal_guard
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.removal_bwrap_test_support import RemovalSandbox
from scripts.lint import sweep, test_removal_bwrap
from scripts.lint.test_sweep_finished import OLD, cargo_profile, output, set_removal_mode, write_fixed_folder_claim


@unittest.skipUnless(sys.platform == "darwin", "requires macOS sandbox-exec")
class MacSweepSandboxTests(unittest.TestCase):
    def test_sweep_follows_removal_mode_after_proof(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mac-sweep-sandbox-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        outside = sandbox.outside.read_bytes()
        probe = sandbox.python("-c", test_removal_bwrap.PROBE_OUTSIDE, str(sandbox.outside))
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)

        finished = output(sandbox.build, "gone")
        kept = output(sandbox.build, "kept")
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/kept").mkdir(parents=True)
        (finished / "outside").symlink_to(sandbox.outside)
        fixed = sandbox.build / "proof/mac"
        target = fixed / "target"
        parts = cargo_profile(target / "debug")
        _ = (fixed / "Cargo.toml").write_text(test_removal_bwrap.CANARY)
        for path in (target / "debug", target, fixed):
            os.utime(path, (OLD, OLD))
        ssh = sandbox.fixture / "bin/ssh"
        _ = ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "${0%/*}/ssh.called"\nexit 1\n')
        proof = sandbox.home / "sweep" / sweep.MAC_SWEEP_PROOF
        removal_lists = sandbox.home / removal_guard.LIST_DIRECTORY
        config = sandbox.home / "config/build_folders.conf"

        for proved, mode, claimed in ((False, "remove", False), (True, "report", False),
                                      (True, "remove", True), (True, "remove", False)):
            with self.subTest(proved=proved, mode=mode, claimed=claimed):
                if proved and not proof.exists():
                    write_bytes_atomic(proof, b"a" * 40 + b"\n", mode=0o600)
                claim = write_fixed_folder_claim(sandbox) if claimed else None
                set_removal_mode(config, mode)
                result = sandbox.script(test_removal_bwrap.BUILD, "--unused-folders")
                printed = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, printed)
                if not claimed:
                    self.assertIn(f"would remove {finished}: ", printed)
                self.assertEqual("macOS sandbox-exec proof is missing or invalid" in printed, not proved, printed)
                self.assertEqual(removal_lists.exists(), proved, printed)
                removed = proved and mode == "remove" and not claimed
                self.assertEqual(finished.exists(), not removed, printed)
                for key in ("deps", "fingerprint", "older"):
                    path = parts[key]
                    self.assertIn(f"listed for removal: {path} (sweep, kind ", printed)
                    self.assertEqual(path.exists(), not removed, printed)
                    if claimed:
                        self.assertIn(f"kept {str(path)!r}: a Mac claim protects this folder", printed)
                for key in ("examples", "newest", "working", "unit"):
                    self.assertEqual((parts[key] / "output").read_text(), test_removal_bwrap.CANARY)
                self.assertEqual((fixed / "Cargo.toml").read_text(), test_removal_bwrap.CANARY)
                self.assertEqual((kept / "debug/output").read_text(), test_removal_bwrap.CANARY)
                self.assertEqual(sandbox.outside.read_bytes(), outside)
                self.assertFalse(ssh.with_name("ssh.called").exists(), printed)
                if claim is not None:
                    claim.unlink()


def load_tests(_loader: unittest.TestLoader, tests: unittest.TestSuite, _pattern: str | None) -> unittest.TestSuite:
    if sys.platform == "darwin":
        for name in (
            "test_build_sweep_removes_only_the_reviewed_build_form",
            "test_temporary_sweep_lists_for_manual_review",
            "test_cleanup_removes_only_the_approved_exact_folder",
            "test_host_path_refuses_parent_steps_and_links_outside_the_fixture",
        ):
            tests.addTest(test_removal_bwrap.RemovalProofTests(name))
    return tests


def clean_revision() -> bytes:
    checkout = Path(__file__).resolve().parents[2]
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=checkout, timeout=10)
    if status:
        raise SystemExit("Use a clean checkout to record the macOS sandbox proof.")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, timeout=10)


def main() -> int:
    """Record the proof when this file runs directly on macOS."""
    revision = clean_revision() if sys.platform == "darwin" else b""
    tests = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner().run(tests)
    if not result.wasSuccessful():
        return 1
    if sys.platform == "darwin":
        if result.skipped or clean_revision() != revision:
            raise SystemExit("The macOS sandbox proof needs all tests to pass on one commit.")
        write_bytes_atomic(sweep.mac_sweep_proof_path(), revision, mode=0o600)
        print(f"macOS sandbox proof recorded for {revision.decode().strip()}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
