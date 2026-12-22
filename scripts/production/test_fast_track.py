"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import tempfile
from typing import cast, final, override
from unittest.mock import patch
import shutil
import unittest

from scripts.lib import conf
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.production import fast_track
from scripts.production.checkpoint_run_test_support import FastTrackFixture, MODULE
from scripts.production.cli_fixture import process_boundary


@final
class FastTrackTests(FastTrackFixture):
    def test_post_push_ref_lock_retries_then_restores_and_promotes(self) -> None:
        self.enable_promotion()
        self.change_module()
        lock = self.arrange_fetch_failures("after-push", ["lock"])
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        fetches = self.director_fetches()
        self.assertEqual(len(fetches), 2, fetches)
        self.assertNotEqual(fetches[0]["returncode"], 0)
        self.assertIn("cannot lock ref", str(fetches[0]["stderr"]))
        self.assertEqual(fetches[1]["returncode"], 0)
        self.assertFalse(lock.exists())
        tip = self.git("rev-parse", "main", cwd=self.origin)
        self.assertNotEqual(tip, self.initial)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.events("ssh"), [])
        row, = self.records()
        self.assertEqual(row["commit"], tip)

    def test_pre_push_ref_lock_retries_before_the_patch_is_published(self) -> None:
        self.enable_promotion()
        self.change_module()
        _ = self.arrange_fetch_failures("before-push", ["lock"])
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        fetches = self.director_fetches()
        self.assertIn("cannot lock ref", str(fetches[0]["stderr"]))
        self.assertEqual(fetches[1]["returncode"], 0)
        tip = self.git("rev-parse", "main", cwd=self.origin)
        self.assertNotEqual(tip, self.initial)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)

    def test_persistent_post_push_ref_lock_stops_at_the_fetch_attempt_limit(self) -> None:
        self.enable_promotion()
        self.change_module()
        self.settings["fetch_lock_attempts"] = 2
        self.save_config()
        lock = self.arrange_fetch_failures("after-push", ["lock", "lock"], persistent=True)
        result = self.fast_track()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        fetches = self.director_fetches()
        self.assertEqual(len(fetches), 2, fetches)
        self.assertTrue(all(row["returncode"] != 0 and "cannot lock ref" in str(row["stderr"])
                            for row in fetches), fetches)
        self.assertIn(str(fetches[-1]["stderr"]).strip(), result.stderr)
        self.assertTrue(lock.exists())
        self.assertNotEqual(self.git("rev-parse", "main", cwd=self.origin), self.initial)
        self.assertIn('VALUE = "after"', (self.unit / "scripts/sample/item.py").read_text())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), self.initial)
        self.assertEqual(self.events("ssh"), [])

    def test_transport_failure_after_a_ref_lock_is_not_retried(self) -> None:
        self.enable_promotion()
        self.change_module()
        _ = self.arrange_fetch_failures("after-push", ["lock", "other"])
        result = self.fast_track()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        fetches = self.director_fetches()
        self.assertEqual(len(fetches), 2, fetches)
        self.assertIn("cannot lock ref", str(fetches[0]["stderr"]))
        self.assertIn("fatal: fixture fetch transport failed", result.stderr)
        self.assertNotIn("cannot lock ref", result.stderr)
        self.assertNotEqual(self.git("rev-parse", "main", cwd=self.origin), self.initial)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), self.initial)

    def test_pre_push_transport_failure_refuses_without_retry_or_publication(self) -> None:
        self.change_module()
        _ = self.arrange_fetch_failures("before-push", ["other"])
        result = self.fast_track()
        self.assert_refused(result, "fatal: fixture fetch transport failed")
        self.assertEqual(len(self.director_fetches()), 1)
        self.assertIn('VALUE = "after"', (self.unit / "scripts/sample/item.py").read_text())

    def test_fetch_retry_keys_missing_or_invalid_refuse_before_publication(self) -> None:
        self.change_module()
        valid = self.settings.copy()
        for key, invalid in {
            "fetch_lock_attempts": [0, -1, 1.5, "many", True],
            "fetch_lock_wait_seconds": [-1, "soon", True, "nan", "inf"],
        }.items():
            for value in [None, *invalid]:
                with self.subTest(key=key, value=value):
                    self.settings = valid.copy()
                    if value is None:
                        del self.settings[key]
                    else:
                        self.settings[key] = value
                    self.save_config()
                    self.assert_refused(self.fast_track(), key)
        self.assertEqual(self.observations("types"), [])

    @process_boundary
    def test_deleted_python_module_still_runs_its_direct_importing_tests(self) -> None:
        (self.unit / "scripts/sample/item.py").unlink()
        result = self.fast_track()
        self.assert_refused(result, "test_item")
        self.assertIn("ImportError", result.stdout)
        self.assertEqual(self.observations("types"), [])
        self.assertFalse((self.unit / "scripts/sample/item.py").exists())

    def test_replacing_a_directory_counts_every_deleted_and_added_path(self) -> None:
        shutil.rmtree(self.unit / "folder")
        self.write(self.unit, "folder", "replacement\n")
        self.settings["max_files"] = 5
        self.save_config()
        self.assert_refused(self.fast_track("folder"), "max_files")
        self.assertEqual(self.observations("types"), [])

    def test_directory_replacement_restores_the_tracked_children_after_push(self) -> None:
        shutil.rmtree(self.unit / "folder")
        self.write(self.unit, "folder", "replacement\n")
        result = self.fast_track("folder")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertEqual(self.git("show", f"{tip}:folder", cwd=self.origin), "replacement")
        self.assertTrue((self.unit / "folder").is_dir())
        self.assertEqual({p.name: p.read_text() for p in (self.unit / "folder").iterdir()},
                         {f"file{number}.txt": "before\n" for number in range(6)})
        row, = self.records()
        self.assertEqual(len(cast(list[str], row["paths"])), 7)

    def test_replacing_a_directory_checks_refusals_for_its_deleted_children(self) -> None:
        shutil.rmtree(self.unit / "folder")
        self.write(self.unit, "folder", "replacement\n")
        self.settings["refused_paths"] = [*cast(list[str], self.settings["refused_paths"]), "folder/file0.txt"]
        self.save_config()
        self.assert_refused(self.fast_track("folder"), "folder/file0.txt")

    def test_python_imports_of_refused_repo_modules_are_accepted(self) -> None:
        sources = ("from scripts.production.add_unit import VALUE\n",
                   "from .bridge import VALUE\n",
                   "from scripts.production import add_unit\n",
                   "import scripts.production.add_unit\n")
        files = {f"scripts/sample/entry{index}.py": source for index, source in enumerate(sources)}
        for path, source in files.items():
            self.write(self.unit, path, source)
        result = self.fast_track(*files)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for path, source in files.items():
            with self.subTest(source=source):
                self.assertEqual(self.git("show", f"main:{path}", cwd=self.origin), source.strip())
        self.assertEqual(self.observations("types"), [])

    def test_agents_cannot_bypass_the_staff_writer_refusal(self) -> None:
        path = "scripts/agents/shutdown.py"
        self.write(self.unit, path, "from add_unit import VALUE\n")
        self.assert_refused(self.fast_track(path), "refused path")


@final
class PatchTests(unittest.TestCase):
    repo: Path = Path()
    runner: fast_track.GitRunner = fast_track.GitRunner()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(root)
        env["FAST_TRACK_STATE_DIR"] = str(root / "state")
        _ = cast(object, self.enterContext(patch.dict(os.environ, env, clear=True)))
        self.repo = root / "repo"
        self.runner = fast_track.GitRunner()
        _ = self.runner.git(root, "init", "--quiet", "repo")

    def test_pending_shows_files_outside_the_current_folder(self) -> None:
        folder = self.repo / "sub"
        folder.mkdir()
        _ = (self.repo / "outside").write_text("root file\n")
        _ = (folder / "inside").write_text("nested file\n")
        commit = commit_repository(self.repo, "Add both files")
        _ = self.runner.git(self.repo, "config", "diff.relative", "true")
        with fast_track.record_lock():
            fast_track.save_records([fast_track.PushRecord(
                unit="alpha", commit=commit, review="pending", why="test", time="", patch_sha256="",
                repo=str(self.repo), paths=["outside", "sub/inside"], review_pass="")])
        with redirect_stdout(io.StringIO()) as review:
            fast_track.pending(self.runner, folder, "alpha", conf.read("fast_track"))
        self.assertIn("+++ b/outside", review.getvalue())
        self.assertIn("+++ b/sub/inside", review.getvalue())

    def test_patch_bytes_ignore_git_settings(self) -> None:
        folder = self.repo / "sub"
        folder.mkdir()
        order = self.repo / "order"
        _ = order.write_text("sub/z\n")
        _ = (folder / ".gitattributes").write_text("a diff=sample\n")
        _ = (folder / "a").write_text("b\na\nc\na\n\na\nc\nc\nb\na\n\nc\nc\na\na\n\n")
        _ = (folder / "z").write_text("old\n\n1\n2\n3\n4\n5\n6\n7\nold\n")
        _ = (folder / "é").write_text("old\n")
        nested = folder / "nested"
        _ = self.runner.git(folder, "init", "--quiet", "nested")
        _ = commit_repository(nested, "Start nested repository", allow_empty=True)
        _ = commit_repository(self.repo, "Start patch")
        _ = commit_repository(nested, "Move nested HEAD", allow_empty=True)
        _ = (folder / "a").write_text("a\na\n\nc\na\nc\nc\n\nc\na\nc\n\n\nb\nc\na\n")
        _ = (folder / "z").write_text("new\n\n1\n2\n3\n4\n5\n6\n7\nnew\n")
        _ = (folder / "é").write_text("new\n")
        paths = ["a", "z", "é", "nested"]
        _ = self.runner.git(folder, "add", "--", *paths)
        original = self.runner.run_bytes(folder, "diff", "--cached", "--binary", "--full-index",
                                         "--no-renames", "HEAD", "--", *paths)
        self.assertEqual(original.returncode, 0, original.stderr)
        expected = fast_track.patch_for(self.runner, folder, paths)
        self.assertEqual(expected, original.stdout)
        self.assertIn(b"diff --git a/sub/a b/sub/a", expected)
        self.assertIn(b"Subproject commit", expected)
        for key, value in {
            "diff.noPrefix": "true", "diff.mnemonicPrefix": "true", "diff.srcPrefix": "old/",
            "diff.dstPrefix": "new/", "diff.external": "true", "color.ui": "always",
            "diff.context": "0", "diff.algorithm": "histogram", "diff.relative": "true",
            "diff.orderFile": str(order), "diff.sample.textconv": "true", "core.quotePath": "false",
            "diff.suppressBlankEmpty": "true", "diff.interHunkContext": "5", "diff.indentHeuristic": "false",
            "diff.ignoreSubmodules": "all", "diff.submodule": "log",
            "GIT_DIFF_OPTS": "-u0", "GIT_EXTERNAL_DIFF": "true",
        }.items():
            settings = {key: value} if key.startswith("GIT_") else {
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": value,
            }
            with self.subTest(setting=key), patch.dict(os.environ, settings):
                self.assertEqual(fast_track.patch_for(self.runner, folder, paths), expected)


if __name__ == "__main__":
    _ = unittest.main()
