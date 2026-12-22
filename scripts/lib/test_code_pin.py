"""A run that promotes its own checkout keeps importing the code version it started with."""
from __future__ import annotations

from contextlib import redirect_stderr
import importlib
import io
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib import code_pin, waiting_rows
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import promotion

OLD_LIMITS = "LIMIT = 1\n"
NEW_LIMITS = "LIMIT = 1\nTIER_LIMIT = 2\n"


class CodePinTests(unittest.TestCase):
    root: Path = Path()
    checkout: Path = Path()
    package: str = ""
    old: str = ""
    new: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="code-pin-")))
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                           GIT_AUTHOR_NAME="Pin Test", GIT_AUTHOR_EMAIL="pin@example.invalid",
                           GIT_COMMITTER_NAME="Pin Test", GIT_COMMITTER_EMAIL="pin@example.invalid")
        environment.update(NO_DETACHED_MAINTENANCE)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        self.package = "pinfix_" + secrets.token_hex(4)
        self.checkout = self.root / "checkout"
        folder = self.checkout / self.package
        folder.mkdir(parents=True)
        _ = self.git("init", "-q", "-b", "main")
        _ = (folder / "limits.py").write_text(OLD_LIMITS)
        _ = (folder / "reader.py").write_text(f"from {self.package}.limits import LIMIT\n")
        self.old = self.commit("start")
        # The promoted commit adds a name in one module and imports it from another, like live_settings did.
        _ = (folder / "limits.py").write_text(NEW_LIMITS)
        _ = (folder / "reader.py").write_text(f"from {self.package}.limits import LIMIT, TIER_LIMIT\n")
        self.new = self.commit("promoted")
        _ = self.git("reset", "-q", "--hard", self.old)
        sys.path.insert(0, str(self.checkout))
        self.addCleanup(self.forget_fixture)
        _ = self.enterContext(mock.patch.object(code_pin, "CODE_ROOT", self.checkout))
        _ = self.enterContext(mock.patch.object(code_pin, "PACKAGE", self.package))

    def forget_fixture(self) -> None:
        sys.path.remove(str(self.checkout))
        sys.meta_path[:] = [finder for finder in sys.meta_path
                            if not (isinstance(finder, code_pin.PinnedCode) and finder.package == self.package)]
        for name in [name for name in sys.modules if name.split(".")[0] == self.package]:
            del sys.modules[name]
        importlib.invalidate_caches()

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.checkout), *arguments], check=True, capture_output=True,
                              text=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    def commit(self, message: str) -> str:
        _ = self.git("add", ".")
        _ = self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def fast_forward(self, checkout: Path, target: str, *, fast_forward: bool = False, expected_head: str = "") -> None:
        self.assertEqual((checkout, fast_forward, expected_head), (self.checkout, True, self.old))
        _ = self.git("merge", "-q", "--ff-only", target)

    def promote(self) -> None:
        with mock.patch.object(waiting_rows, "move_to", side_effect=self.fast_forward):
            promotion.ApprovedPromotion(self.new).install(self.checkout, self.old)
        importlib.invalidate_caches()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)

    def test_a_module_imported_after_promotion_comes_from_the_start_commit(self) -> None:
        limits = importlib.import_module(f"{self.package}.limits")
        self.promote()
        self.assertIn("TIER_LIMIT", (self.checkout / self.package / "reader.py").read_text())
        reader = importlib.import_module(f"{self.package}.reader")
        self.assertEqual(cast(int, getattr(reader, "LIMIT")), 1)
        self.assertFalse(hasattr(reader, "TIER_LIMIT"))
        self.assertEqual(reader.__file__, str(self.checkout / self.package / "reader.py"))
        self.assertIs(sys.modules[f"{self.package}.limits"], limits)

    def test_without_the_pin_the_same_import_mixes_versions(self) -> None:
        _ = importlib.import_module(f"{self.package}.limits")
        with mock.patch.object(code_pin, "pin_before_move", return_value=None):
            self.promote()
        with self.assertRaisesRegex(ImportError, "cannot import name 'TIER_LIMIT'"):
            _ = importlib.import_module(f"{self.package}.reader")

    def test_a_group_run_keeps_its_start_commit_when_another_run_moves_the_checkout(self) -> None:
        limits = importlib.import_module(f"{self.package}.limits")
        pin = code_pin.pin_code()
        self.assertIsNotNone(pin)
        self.assertIs(code_pin.pin_code(), pin)
        _ = self.git("merge", "-q", "--ff-only", self.new)
        importlib.invalidate_caches()
        reader = importlib.import_module(f"{self.package}.reader")
        self.assertFalse(hasattr(reader, "TIER_LIMIT"))
        self.assertIs(sys.modules[f"{self.package}.limits"], limits)
        self.assertEqual([finder for finder in sys.meta_path if isinstance(finder, code_pin.PinnedCode)], [pin])

    def test_a_checkout_with_local_changes_is_not_pinned(self) -> None:
        _ = (self.checkout / self.package / "limits.py").write_text("LIMIT = 3\n")
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertIsNone(code_pin.pin_before_move(self.checkout))
        self.assertIn("code pin: off", stderr.getvalue())

    def test_another_checkout_is_not_pinned(self) -> None:
        before = list(sys.meta_path)
        self.assertIsNone(code_pin.pin_before_move(self.root))
        self.assertEqual(sys.meta_path, before)


if __name__ == "__main__":
    _ = unittest.main()
