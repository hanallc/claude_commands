#!/usr/bin/env python3
"""Exercise doc verification against real Git trees and fake Cargo."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from collections.abc import Callable

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.doc_index import MARK_PREFIX

from scripts.direct.verify_doc_test_support import CARGO_STUB, PrivateVerifyDocFixture
from scripts.lib import build_folders


class VerifyDocRecoveryTests(PrivateVerifyDocFixture):
    def check_search_recovery(self, launch: Callable[[], subprocess.CompletedProcess[str]]) -> None:
        self.environment["TEST_DOC_SEARCH"] = "stop"
        stopped = launch()
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        doc = Path(self.cargo_calls()[-1]["target"]) / "doc"
        self.assertEqual((doc / "search.index/broken").read_text(), "missing column")
        mark, = doc.glob(MARK_PREFIX + "*")
        self.assertTrue(mark.read_bytes())
        self.assertEqual(mark.name, MARK_PREFIX + mark.read_text())
        self.environment["TEST_DOC_SEARCH"] = "resume"
        result = launch()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("removed the search index of a documentation build that did not complete",
                      result.stdout + result.stderr)
        self.assertEqual((doc / "search.index/entry").read_text(), "new column")
        self.assertEqual((doc / "other.html").read_text(), "other crate")
        self.assertEqual(list(doc.glob(MARK_PREFIX + "*")), [])

    def test_verify_doc_repairs_the_search_index_after_a_signal(self) -> None:
        self.check_search_recovery(self.verify)

    def test_lint_doc_repairs_the_search_index_after_a_signal(self) -> None:
        def launch() -> subprocess.CompletedProcess[str]:
            return subprocess.run(["bash", self.root / "home/.claude/scripts/lint/lint", "doc", "--workspace"],
                                  cwd=self.repo, env=self.environment, capture_output=True, text=True,
                                  check=False, timeout=TEST_HANG_GUARD_SECS)

        self.check_search_recovery(launch)

    def test_doc_replaces_a_checkout_with_a_missing_or_damaged_private_index(self) -> None:
        probe = '''
    index = Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "index"],
                                capture_output=True, text=True, check=True).stdout.strip())
    assert index.is_file()
    damage = os.environ.get("TEST_DOC_INDEX_DAMAGE")
    if damage:
        if damage == "missing":
            index.unlink()
        else:
            index.write_text("damaged index\\n")
        Path("beta/src/lib.rs").write_text("damaged checkout\\n")
'''
        self.executable(self.root / "bin/cargo", CARGO_STUB.replace(
            '    raise SystemExit(int(os.environ.get("TEST_DOC_STATUS", "0")))',
            probe + '    raise SystemExit(int(os.environ.get("TEST_DOC_STATUS", "0")))'))
        for damage in ("missing", "corrupt"):
            with self.subTest(damage=damage):
                self.environment["TEST_DOC_INDEX_DAMAGE"] = damage
                before = self.verify()
                self.assertEqual(before.returncode, 0, before.stdout + before.stderr)
                checkout = Path(self.cargo_calls()[-1]["cwd"])
                self.assertTrue(checkout.exists())
                self.assertEqual(build_folders.build_folder_state(checkout), "free")
                del self.environment["TEST_DOC_INDEX_DAMAGE"]
                result = self.verify()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                call = self.cargo_calls()[-1]
                self.assertEqual(call["cwd"], str(checkout))
                self.assertTrue(Path(call["cwd"]).exists())
                self.assertEqual(build_folders.build_folder_state(Path(call["cwd"])), "free")
                self.assertEqual(call["sources"]["beta/src/lib.rs"], "pub fn value() {}\n")


if __name__ == "__main__":
    _ = unittest.main()
