"""Test the revision that the page server reports."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.buildlog.repository import checkout_git_environment
from scripts.lib.git_test_support import fixture_git_environment
from scripts.review_links import loaded_revision, serve
from scripts.review_links.review_links_test_support import (
    ReviewLinksServerFixture, setUpModule as setUpModule,
)


class RevisionRouteTests(ReviewLinksServerFixture):
    def test_loaded_revision(self) -> None:
        checkout = Path(serve.__file__).resolve().parents[2]
        commit = subprocess.check_output(
            ["git", "log", "-1", "--format=%H"], cwd=checkout, text=True, env=checkout_git_environment(),
        ).strip()
        status, headers, body = self.head("/console/loaded-revision")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["content-type"])
        answer = cast(dict[str, object], json.loads(body))
        self.assertEqual(answer["revision"], commit)
        self.assertEqual(answer["reason"], "")
        self.assertIs(answer["files_changed"], False)
        started = datetime.fromisoformat(str(answer["started"]))
        self.assertIsNotNone(started.utcoffset())
        self.assertAlmostEqual(started.timestamp(), serve.STARTED_NS / 1_000_000_000, places=5)

        late_module = self.root / "late_module.py"
        self.assertNotIn(late_module, self.server.module_stamps)
        with patch.object(serve, "loaded_module_stamps", return_value={late_module: (serve.STARTED_NS + 1, 10)}):
            status, headers, body = self.head("/console/loaded-revision")
        self.assertEqual(status, 200)
        self.assertIs(cast(dict[str, object], json.loads(body))["files_changed"], True)


class LoadedRevisionTests(unittest.TestCase):
    def test_git_failure(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            answer = loaded_revision.read(Path(folder), time.time_ns()).response(False)
        self.assertIsNone(answer["revision"])
        self.assertTrue(answer["reason"])

    def test_checkout_moves(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            _ = cast(object, self.enterContext(patch.dict(os.environ, {
                "GIT_DIR": str(checkout / "missing"), "GIT_COMMON_DIR": str(checkout / "missing-common"),
            })))
            environment = fixture_git_environment(checkout)

            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", *args], cwd=checkout, text=True, env=environment,
                ).strip()

            _ = git("init", "-q")
            _ = git("commit", "--allow-empty", "--no-gpg-sign", "-m", "First")
            first = git("log", "-1", "--format=%H")
            loaded = loaded_revision.read(checkout, time.time_ns())
            _ = git("commit", "--allow-empty", "--no-gpg-sign", "-m", "Second")
            self.assertEqual(loaded.response(False)["revision"], first)
            self.assertEqual(loaded_revision.read(checkout, time.time_ns()).response(False)["revision"],
                             git("log", "-1", "--format=%H"))

    def test_module_changes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            module = Path(folder) / "example.py"
            _ = module.write_text("value = 1\n")
            before_start = serve.STARTED_NS - 1_000_000_000

            def scan() -> dict[Path, serve.ModuleStamp]:
                os.utime(module, ns=(before_start, before_start))
                stat = module.stat()
                return {module: (stat.st_mtime_ns, stat.st_size)}

            stamps = scan()
            changed = serve.first_changed_module(scan(), stamps)
            self.assertIs(serve.LOADED_REVISION.response(changed is not None)["files_changed"], False)
            _ = module.write_text("value = 200\n")
            changed = serve.first_changed_module(scan(), stamps)
            self.assertIs(serve.LOADED_REVISION.response(changed is not None)["files_changed"], True)
