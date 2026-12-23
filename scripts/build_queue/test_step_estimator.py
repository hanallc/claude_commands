"""Check the lifetime, directory, and cwd of cached Git identities."""
from __future__ import annotations

import unittest
from contextlib import closing
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from unittest import mock
from typing import final, override

from scripts.build_queue import step_estimator
from scripts.build_queue.admission_records import ExpectedPeak, GIB, RepositoryIdentity
from scripts.buildlog import index
from scripts.buildlog import record, repository
from scripts.buildlog import store


@final
class FilteredNextestHistoryTests(unittest.TestCase):
    root: Path = Path()
    host = "test-host"
    repository = RepositoryIdentity("https://example.org/test/workspace", "workspace", "workspace")
    now = datetime(2026, 11, 26, 18, tzinfo=UTC)
    earlier = "2026-11-25T18:00:00+00:00"

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "admission").mkdir()

    def test_progress_mode_does_not_filter_a_package_list(self) -> None:
        command = ["cargo", "nextest", "run", "--workspace", "-E", "(package(=a) | package(=b))",
                   "--status-level", "pass", "--show-progress", "none", "--no-tests=warn"]
        self.assertEqual(step_estimator.test_selection(command).scope, "full")
        self.assertEqual(step_estimator.test_selection(command + ["smoke"]).scope, "filtered")

    def sample(self, step: str, gib: float, *, package: str = "", filtered: bool = False,
               call_id: str = "") -> None:
        with (self.root / "admission/anon_peaks.jsonl").open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps({
                "host": self.host, "repo": self.repository.name, "repo_identity": self.repository.key,
                "step": step, "test_scope": "filtered" if filtered else "full",
                "filters": ["one_test"] if filtered else [], "anon_peak_bytes": int(gib * GIB),
                "ended_at": self.earlier, "call_id": call_id,
                **({"package": package} if package else {}),
            }) + "\n")

    def index_sample(self, step: str, gib: int, arguments: list[str], repo: str,
                     identity: str, *, call_id: str = "", crates: int = 2) -> None:
        with closing(sqlite3.connect(index.index_path_in(self.root))) as database, database:
            _ = database.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                                 + "peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER, repo_identity TEXT, "
                                 + "call_id TEXT)")
            _ = database.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                self.host, repo, step, self.earlier, gib * GIB, json.dumps(arguments), crates, identity, call_id,
            ))

    def estimate(self, package: str, identity: RepositoryIdentity = repository) -> ExpectedPeak:
        args = ["cargo", "nextest", "run", "--workspace", "--lib", "--bins", "--tests",
                "-E", f"package({package}) & test(one_test)", "--test-threads", "32"]
        selection = step_estimator.test_selection(args)
        return step_estimator.expected_peak(
            identity, "nextest", self.host, self.now, self.root,
            scope=selection.scope, package=selection.package, filters=selection.filters,
            first_peak_bytes=12 * GIB, share_percent=10)

    def test_new_package_uses_the_higher_repository_compile_or_nextest_peak(self) -> None:
        self.sample("check", 4)
        self.sample("build", 9)
        self.sample("nextest", 6)
        with self.subTest(higher="build"):
            self.assertEqual(self.estimate("new"), ExpectedPeak(9 * GIB, "measured", 1))
        self.sample("nextest", 14)
        with self.subTest(higher="nextest"):
            self.assertEqual(self.estimate("new"), ExpectedPeak(14 * GIB, "measured", 2))

    def test_only_the_new_package_uses_repository_history(self) -> None:
        self.sample("check", 4, package="compile-only")
        self.sample("build", 9)
        self.sample("nextest", 3, package="measured", filtered=True)
        self.sample("nextest", 5)
        self.sample("nextest", 14)
        self.assertEqual((self.estimate("measured"), self.estimate("compile-only"), self.estimate("new")), (
            ExpectedPeak(3 * GIB, "measured", 1),
            ExpectedPeak(4 * GIB, "measured", 1),
            ExpectedPeak(14 * GIB, "measured", 2),
        ))

    def test_package_full_test_history_does_not_block_the_workspace_fallback(self) -> None:
        self.sample("nextest", 20, package="full-only")
        self.sample("build", 12)
        self.sample("nextest", 14)
        self.assertEqual(self.estimate("full-only"), ExpectedPeak(14 * GIB, "measured", 1))

    def test_new_package_uses_repository_buildlog_when_anonymous_peaks_are_missing(self) -> None:
        arguments = ["cargo", "nextest", "run", "--workspace"]
        self.index_sample("nextest", 10, arguments, self.repository.name, self.repository.key)
        self.index_sample("build", 30, ["cargo", "build", "--workspace"],
                          self.repository.name, self.repository.key, crates=0)
        self.index_sample("nextest", 40, arguments, self.repository.name, "https://example.org/other/workspace")
        self.assertEqual(self.estimate("new"),
                         ExpectedPeak(int(10 * GIB * step_estimator.ANON_SHARE), "buildlog", 1))

    def test_a_new_schema_uses_the_older_index_until_its_own_is_complete(self) -> None:
        self.index_sample("nextest", 10, ["cargo", "nextest", "run", "--workspace"],
                          self.repository.name, self.repository.key)
        with closing(sqlite3.connect(index.index_path_in(self.root))) as database, database:
            database.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)").close()
            database.execute("INSERT INTO meta VALUES ('updated_at', '100')").close()
        changed = {"fixture_rows": ([("src", "TEXT", "source")], "", "fixture")}
        with mock.patch.dict(index.TABLES, changed):
            self.assertEqual(self.estimate("new"),
                             ExpectedPeak(int(10 * GIB * step_estimator.ANON_SHARE), "buildlog", 1))

    def test_renamed_checkout_uses_the_repository_key_for_indexed_workspace_peaks(self) -> None:
        renamed = RepositoryIdentity(self.repository.key, self.repository.name)
        arguments = ["cargo", "nextest", "run", "--workspace"]
        self.index_sample("nextest", 16, arguments, "old-checkout", renamed.key)
        self.index_sample("nextest", 32, arguments, renamed.name, store.UNKNOWN_IDENTITY)
        self.assertEqual(self.estimate("new", renamed),
                         ExpectedPeak(int(16 * GIB * step_estimator.ANON_SHARE), "buildlog", 1))

    def test_workspace_check_does_not_supply_the_repository_namesake_package_estimate(self) -> None:
        self.sample("nextest", 14)
        self.index_sample("check", 1, ["cargo", "check", "--workspace"],
                          self.repository.name, self.repository.key, call_id="workspace-check")
        expected = ExpectedPeak(14 * GIB, "measured", 1)
        with self.subTest(source="indexed"):
            self.assertEqual(self.estimate(self.repository.name), expected)
        self.sample("check", 0.5, package=self.repository.name, call_id="workspace-check")
        with self.subTest(source="anonymous"):
            self.assertEqual(self.estimate(self.repository.name), expected)

    def test_workspace_estimate_keeps_the_filtered_floor(self) -> None:
        self.index_sample("nextest", 1, ["cargo", "nextest", "run", "--workspace"],
                          self.repository.name, self.repository.key)
        expected = ExpectedPeak(step_estimator.FILTERED_FLOOR, "fallback", 0)
        with self.subTest(source="indexed"):
            self.assertEqual(self.estimate("new"), expected)
        self.sample("nextest", 0.5)
        with self.subTest(source="anonymous"):
            self.assertEqual(self.estimate("new"), expected)

    def test_anonymous_workspace_build_does_not_supply_a_package_estimate(self) -> None:
        self.sample("nextest", 14)
        self.sample("build", 0.5, call_id="workspace-build")
        self.index_sample("build", 1, ["cargo", "build", "--workspace"],
                          self.repository.name, self.repository.key, call_id="workspace-build")
        self.assertEqual(self.estimate(self.repository.name), ExpectedPeak(14 * GIB, "measured", 1))

    def test_compile_arguments_recover_the_measured_package_peak(self) -> None:
        self.sample("nextest", 14)
        for step, package in (("build", self.repository.name), ("check", "member")):
            with self.subTest(step=step):
                self.index_sample(step, 8, ["cargo", step, "-p", package],
                                  self.repository.name, self.repository.key, call_id=step)
                self.sample(step, 8, call_id=step)
                self.assertEqual(self.estimate(package), ExpectedPeak(8 * GIB, "measured", 1))


class GitIdentityCacheTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        step_estimator.clear_git_identity_cache()
        self.addCleanup(step_estimator.clear_git_identity_cache)

    def test_matching_directory_and_cwd_reuse_identity_but_either_change_reads_git(self) -> None:
        with mock.patch.object(record, "git_directory", side_effect=["/first", "/first/../first", "/second", "/first"]), \
                mock.patch.object(record, "git_facts", return_value={"worktree": None, "repo_path": None}) as facts, \
                mock.patch.object(repository, "repository_key", side_effect=["git-root:first", "git-root:second", "git-root:first"]) as key:
            first = step_estimator.git_identity(["cargo", "build"], "/caller")
            repeated = step_estimator.git_identity(["cargo", "test"], "/caller")
            second = step_estimator.git_identity(["cargo", "build", "--manifest-path", "/second/Cargo.toml"], "/caller")
            other_cwd = step_estimator.git_identity(["cargo", "build", "--manifest-path", "/first/Cargo.toml"], "/other")
        self.assertEqual(first, (RepositoryIdentity("git-root:first", "caller"), "caller"))
        self.assertEqual(repeated, first)
        self.assertEqual(second, (RepositoryIdentity("git-root:second", "caller"), "caller"))
        self.assertEqual(other_cwd, (RepositoryIdentity("git-root:first", "other"), "other"))
        self.assertEqual(facts.call_args_list, [mock.call("/first"), mock.call("/second"), mock.call("/first")])
        self.assertEqual(key.call_args_list, facts.call_args_list)

    def test_clearing_after_origin_or_root_changes_reads_the_new_identity(self) -> None:
        for before, after in (("https://example.org/old", "https://example.org/new"),
                              ("git-root:old", "git-root:new")):
            with self.subTest(before=before):
                step_estimator.clear_git_identity_cache()
                with mock.patch.object(record, "git_facts", return_value={"worktree": "/repo", "repo_path": "/repo"}), \
                        mock.patch.object(repository, "repository_key", side_effect=[before, after]) as key:
                    old = step_estimator.git_identity(["cargo", "build"], "/repo")
                    self.assertEqual(step_estimator.git_identity(["cargo", "test"], "/repo"), old)
                    step_estimator.clear_git_identity_cache()
                    new = step_estimator.git_identity(["cargo", "build"], "/repo")
                self.assertNotEqual(old, new)
                identity = new[0]
                self.assertIsInstance(identity, RepositoryIdentity)
                assert isinstance(identity, RepositoryIdentity)
                self.assertEqual(identity.key, after)
                self.assertEqual(key.call_count, 2)


class ManifestIdentityTests(unittest.TestCase):
    base: Path = Path()

    @override
    def setUp(self) -> None:
        step_estimator.clear_git_identity_cache()
        self.addCleanup(step_estimator.clear_git_identity_cache)
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(temporary).resolve()
        self.enterContext(mock.patch.dict(os.environ, {
            "GIT_CEILING_DIRECTORIES": str(self.base.parent), "MANIFEST_PATH": "",
        }))
        is_file = Path.is_file
        def fixture_file(path: Path) -> bool:
            if path.name == "Cargo.toml" and not path.is_relative_to(self.base):
                return False
            return is_file(path)
        _ = self.enterContext(mock.patch.object(Path, "is_file", fixture_file))

    def package(self, directory: Path) -> Path:
        directory.mkdir(parents=True)
        source = directory / "src"
        source.mkdir()
        _ = (source / "lib.rs").write_text("")
        manifest = directory / "Cargo.toml"
        _ = manifest.write_text('[package]\nname = "sample"\nversion = "0.1.0"\n')
        return manifest.resolve()

    def test_gitless_steps_use_the_nearest_real_manifest(self) -> None:
        single = self.package(self.base / "single")
        selected = self.package(self.base / "selected")
        alias = self.base / "alias"
        alias.symlink_to(single.parent, target_is_directory=True)
        cases: tuple[tuple[Path, list[str], Path], ...] = (
            (single.parent / "src", [], single),
            (alias, [], single),
            (single.parent, ["--manifest-path", str(selected)], selected),
            (single.parent, ["--manifest-path=../selected/Cargo.toml"], selected),
        )
        for cwd, options, manifest in cases:
            with self.subTest(cwd=cwd, options=options):
                step_estimator.clear_git_identity_cache()
                identity, _ = step_estimator.git_identity(["cargo", "build", *options], str(cwd))
                self.assertEqual(identity, RepositoryIdentity("manifest-path:" + str(manifest), manifest.parent.name))
                self.assertEqual(record.repository_key(record.git_directory(["cargo", "build", *options], str(cwd))),
                                 "manifest-path:" + str(manifest))

    def test_gitless_identity_needs_no_cargo_or_subprocess(self) -> None:
        manifest = self.package(self.base / "single")
        empty_path = self.base / "empty-path"
        empty_path.mkdir()
        for ceiling in (self.base.parent, manifest.parent):
            with self.subTest(ceiling=ceiling), \
                    mock.patch.dict(os.environ, {"PATH": str(empty_path), "GIT_CEILING_DIRECTORIES": str(ceiling)}), \
                    mock.patch.object(subprocess, "run", side_effect=AssertionError("identity started a command")):
                self.assertEqual(repository.repository_key(str(manifest.parent / "src")), "manifest-path:" + str(manifest))

    def test_gitless_folder_without_a_manifest_keeps_unknown_identity(self) -> None:
        empty = self.base / "empty"
        empty.mkdir()
        self.assertEqual(repository.repository_key(str(empty)), store.UNKNOWN_IDENTITY)

    def test_git_keys_remain_separate_from_manifest_keys(self) -> None:
        manifest = self.package(self.base / "gitless")
        git = self.package(self.base / "git").parent
        environment = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
                       "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_EMAIL": "test@example.invalid"}
        def command(*arguments: str) -> str:
            return subprocess.run(["git", "-C", str(git), *arguments], env=environment,
                                  capture_output=True, text=True, check=True, timeout=5).stdout.strip()
        _ = command("init", "-q", "--template=")
        self.assertEqual(repository.repository_key(str(git)), store.UNKNOWN_IDENTITY)
        _ = command("-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
                    "commit", "--allow-empty", "-qm", "first")
        root = command("rev-parse", "HEAD")
        self.assertEqual(repository.repository_key(str(git)), "git-root:" + root)
        _ = command("remote", "add", "origin", "git@example.org:owner/project.git")
        self.assertEqual((repository.repository_key(str(git)), repository.repository_key(str(manifest.parent))),
                         ("https://example.org/owner/project", "manifest-path:" + str(manifest)))

if __name__ == "__main__":
    _ = unittest.main()
