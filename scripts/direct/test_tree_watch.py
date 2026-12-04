"""Exercise the watcher's scope with actual Git trees and Cargo workspace inputs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest import mock
from typing import final

from scripts.direct import tree_watch
from scripts.lib.cargo_output import CargoOutputRoots, CargoOutputUnavailable

from scripts.direct.tree_watch_test_support import (
    WATCH_DEADLINE,
    EventWatcher,
    TreeWatchFixture,
    write_workspace as write_workspace,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class TreeWatchTests(TreeWatchFixture):
    def test_nested_workspace_build_identity_uses_its_own_output_roots(self) -> None:
        workspace = self.nested_workspace()
        output = self.root / "build-inputs"
        outer = CargoOutputRoots(self.root, self.root / "target", self.root / "build")
        nested = CargoOutputRoots(workspace, workspace / "target", workspace / "build")

        def resolve(checkout: Path) -> CargoOutputRoots:
            return nested if checkout == workspace else outer

        with mock.patch.dict(os.environ, {"VERIFY_COMPUTE_TEST_BUILD": "1",
                                         "VERIFY_TEST_BUILD_INPUTS_FILE": str(output)}), \
                mock.patch.object(tree_watch, "read_cargo_output_roots", side_effect=resolve):
            _ = tree_watch.TreeInputs(self.key_arguments(), json.dumps(self.metadata)).keys()
        self.assertEqual(output.read_text().splitlines()[1:],
                         [str(nested.target_directory), str(nested.build_directory)])

    def test_build_identity_saves_both_resolved_output_roots(self) -> None:
        output = self.root / "build-inputs"
        target = self.root / "target"
        build = self.root / "intermediates"
        with mock.patch.dict(os.environ, {"VERIFY_COMPUTE_TEST_BUILD": "1",
                                         "VERIFY_TEST_BUILD_INPUTS_FILE": str(output)}):
            def calculate(roots: CargoOutputRoots | CargoOutputUnavailable) -> list[str]:
                with mock.patch.object(tree_watch, "read_cargo_output_roots", return_value=roots):
                    _ = tree_watch.TreeInputs(self.key_arguments(), json.dumps(self.metadata)).keys()
                return output.read_text().splitlines()

            split = calculate(CargoOutputRoots(self.root, target, build))
            self.assertEqual(split[1:], [str(target), str(build)])
            same = calculate(CargoOutputRoots(self.root, target, target))
            self.assertEqual(same[1:], [str(target), str(target)])
            self.assertNotEqual(split[0], same[0])
            output.unlink()
            with mock.patch.object(tree_watch, "read_cargo_output_roots",
                                   return_value=CargoOutputUnavailable("metadata failed")):
                _ = tree_watch.TreeInputs(self.key_arguments(), json.dumps(self.metadata)).keys()
            self.assertFalse(output.exists())

    def test_lint_versions_reuse_the_call_reading_and_keep_failed_reads_disabled(self) -> None:
        saved = self.root / "lint-versions"
        formatter = self.root / "rustfmt-version"
        mend = b"cargo-mend 0.23.0-dev\ngit_hash: fixture\nbuild_id: first\nbuild_sysroot: fixture\n"
        with mock.patch.dict(os.environ, {"VERIFY_LINT_VERSIONS_FILE": str(saved),
                                         "VERIFY_LINT_RUSTFMT_VERSION_FILE": str(formatter)}):
            with mock.patch.object(subprocess, "check_output",
                                   side_effect=[mend, b"tool version\n", b"tool version\n", b"tool version\n"]) as probe:
                first = tree_watch.lint_tool_versions()
                self.assertEqual(tree_watch.lint_tool_versions(), first)
                self.assertEqual(probe.call_count, 4)
                self.assertEqual(formatter.read_bytes(), b"tool version")
            saved.unlink()
            with mock.patch.object(subprocess, "check_output", side_effect=OSError("tool missing")) as probe:
                with self.assertRaises(OSError):
                    _ = tree_watch.lint_tool_versions()
                self.assertEqual(saved.read_bytes(), b"")
                with self.assertRaises(ValueError):
                    _ = tree_watch.lint_tool_versions()
                probe.assert_called_once()

    def test_mend_build_info_requires_a_git_hash_and_build_id(self) -> None:
        header = b"cargo-mend 0.23.0-dev\n"
        git_hash, build_id = b"git_hash: fixture\n", b"build_id: first\n"
        with mock.patch.object(subprocess, "check_output", return_value=header + git_hash + build_id) as probe:
            self.assertEqual(tree_watch.cargo_mend_build_info(), (header + git_hash + build_id).strip())
            for fields in (git_hash, build_id, git_hash + b"build_id: unknown\n",
                           b"git_hash: unknown\n" + build_id, git_hash + b"build_id: \n",
                           b"git_hash: \n" + build_id):
                with self.subTest(fields=fields):
                    probe.return_value = header + fields
                    with self.assertRaises(ValueError):
                        _ = tree_watch.cargo_mend_build_info()

    def test_lint_keys_without_result_caching_do_not_probe_versions(self) -> None:
        import json

        with mock.patch.object(tree_watch, "lint_tool_versions", side_effect=AssertionError("unexpected probe")):
            key, watched = tree_watch.TreeInputs(["--", "lint"], json.dumps(self.metadata)).keys(lint_versions=False)
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        self.assertRegex(watched, r"^[0-9a-f]{64}$")

    def test_fired_path_names_the_changed_watched_file(self) -> None:
        process, fired, before = self.start_watcher(os.getpid())
        relative = "sample/src/lib.rs"
        _ = (self.root / relative).write_text("// changed input\n")
        self.assert_fires(process, fired, before)
        self.assertEqual(fired.with_name(fired.name + ".path").read_text(), relative + "\n")

    def test_in_scope_edit_table_fires(self) -> None:
        for relative in ("sample/src/lib.rs", "dep/src/lib.rs", "sample/fixtures/input.bin",
                         "Cargo.toml", "Cargo.lock", ".cargo/config.toml",
                         "rust-toolchain", "rust-toolchain.toml", "unrelated/Cargo.toml"):
            with self.subTest(path=relative):
                process, fired, before = self.start_watcher(os.getpid())
                path = self.root / relative
                _ = path.write_text(path.read_text() + "\n# changed\n")
                self.assert_fires(process, fired, before)

    def test_out_of_scope_edit_table_does_not_fire(self) -> None:
        for relative, sparse_size in (("docs/design.md", 0), ("plans/work.md", 0), ("scripts/helper.py", 0),
                                      ("unrelated/src/lib.rs", 0), ("session/board.log", 0),
                                      ("unrelated/trace.json", 2 * 1024**3)):
            with self.subTest(path=relative):
                process, fired, before = self.start_watcher(os.getpid())
                path = self.root / relative
                if sparse_size:
                    path.touch()
                    os.truncate(path, sparse_size)
                    limit = (
                        "import os, resource, sys\n"
                        "limit = 1024**3\n"
                        "resource.setrlimit(resource.RLIMIT_AS, (limit, limit))\n"
                        "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
                    )
                    for package in ("--workspace", "unrelated"):
                        arguments = [str(tree_watch.__file__), "--key", "--with-tree-content",
                                     *self.key_arguments(package)]
                        metadata = json.dumps(self.metadata)
                        limited = subprocess.run(
                            [sys.executable, "-c", limit, *arguments], input=metadata, env=self.environment,
                            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
                        )
                        self.assertEqual(limited.returncode, 0, limited.stdout + limited.stderr)
                        unlimited = subprocess.run(
                            [sys.executable, *arguments], input=metadata, env=self.environment,
                            capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS,
                        )
                        self.assertEqual(limited.stdout, unlimited.stdout)
                else:
                    _ = path.write_text(path.read_text() + "changed\n")
                self.assert_observes_without_firing(process)
                self.assertFalse(fired.exists(), "out-of-scope edit cancelled the run")
                self.assertEqual(self.key(), before)
                # Prove the watcher was alive and observing, rather than silently broken.
                source = self.root / "sample/src/lib.rs"
                _ = source.write_text(source.read_text() + "// in scope\n")
                self.assert_fires(process, fired, before)

    def test_added_deleted_and_staged_member_inputs_fire(self) -> None:
        for change in ("untracked", "deleted", "staged", "executable"):
            with self.subTest(change=change):
                process, fired, before = self.start_watcher(os.getpid())
                source = self.root / "sample/src/lib.rs"
                if change == "untracked":
                    _ = (source.parent / "new.rs").write_text("// new input\n")
                elif change == "deleted":
                    (source.parent / "removed.rs").unlink()
                elif change == "executable":
                    source.chmod(0o755)
                else:
                    _ = source.write_text(source.read_text() + "// staged input\n")
                    _ = subprocess.run(["git", "add", "sample/src/lib.rs"], env=self.environment, cwd=self.root,
                                       check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
                self.assert_fires(process, fired, before)

    def test_workspace_watch_includes_every_member_but_excludes_external_docs(self) -> None:
        before = self.key("--workspace")
        _ = (self.root / "docs/design.md").write_text("new external documentation\n")
        self.assertEqual(self.key("--workspace"), before)
        _ = (self.root / "unrelated/src/lib.rs").write_text("// workspace member input\n")
        self.assertNotEqual(self.key("--workspace"), before)

    def test_parent_exit_stops_watcher_without_firing(self) -> None:
        parent = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                  env=self.environment, stdin=subprocess.PIPE)
        try:
            watcher, fired, _ = self.start_watcher(parent.pid, real_process=True)
            parent.terminate()
            _ = parent.communicate(timeout=TEST_HANG_GUARD_SECS)
            try:
                output, errors = watcher.communicate(timeout=WATCH_DEADLINE)
            except subprocess.TimeoutExpired:
                self.fail("The watcher did not exit after its parent exited.")
            self.assertEqual(watcher.returncode, 3, output + errors)
            self.assertFalse(fired.exists())
        finally:
            if parent.poll() is None:
                parent.kill()
            _ = parent.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_unavailable_git_snapshot_keeps_running_until_a_readable_change(self) -> None:
        git = shutil.which("git")
        assert git is not None
        fault = self.root / "git-read-fault"
        observed = self.root / "git-read-failed"
        wrapper = self.root / "tools/git"
        # A shell wrapper avoids one Python start for each Git call.
        _ = wrapper.write_text("#!/bin/sh\n" +
            f"if [ -e {shlex.quote(str(fault))} ]; then\n" +
            "  for argument in \"$@\"; do\n" +
            "    if [ \"$argument\" = ls-tree ]; then\n" +
            f"      : > {shlex.quote(str(observed))}\n      exit 128\n" +
            "    fi\n  done\nfi\n" +
            f"exec {shlex.quote(git)} \"$@\"\n")
        wrapper.chmod(0o755)
        # Workspace mode used to turn a failed ls-tree into an empty key.
        process, fired, before = self.start_watcher(os.getpid(), "--workspace")
        fault.touch()
        self.assert_observes_without_firing(process)
        self.assertTrue(observed.exists(), "fault injection never reached Git")
        self.assert_observes_without_firing(process)
        self.assertFalse(fired.exists(), "an uncertain snapshot cancelled an unchanged tree")
        source = self.root / "sample/src/lib.rs"
        _ = source.write_text(source.read_text() + "// edit during unreadable snapshot\n")
        self.assert_observes_without_firing(process)
        self.assertFalse(fired.exists(), "an unreadable edit was treated as proven stale")
        fault.unlink()
        assert isinstance(process, EventWatcher)
        process.advance()
        try:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            self.fail("The watcher did not finish after Git could read the changed snapshot.")
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertNotEqual(fired.read_text().strip(), before)
        self.assertEqual(fired.read_text().strip(), self.key("--workspace"))

    def test_nested_cargo_workspace_watches_its_own_root_inputs(self) -> None:
        cargo_root = self.nested_workspace(committed=True)
        for relative in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml",
                         "rust-toolchain", "rust-toolchain.toml"):
            with self.subTest(path=relative):
                process, fired, before = self.start_watcher(os.getpid())
                path = cargo_root / relative
                _ = path.write_text(path.read_text() + "\n# changed nested root input\n")
                self.assert_fires(process, fired, before)

    def test_git_root_inputs_outside_nested_cargo_workspace_do_not_cancel(self) -> None:
        cargo_root = self.nested_workspace()
        process, fired, before = self.start_watcher(os.getpid())
        for relative in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml",
                         "rust-toolchain", "rust-toolchain.toml"):
            path = self.root / relative
            _ = path.write_text(path.read_text() + "\n# outside Cargo workspace\n")
        self.assert_observes_without_firing(process)
        self.assertFalse(fired.exists(), "Git root inputs were confused with Cargo root inputs")
        _ = (cargo_root / "Cargo.lock").write_text("# changed actual Cargo root input\n")
        self.assert_fires(process, fired, before)


if __name__ == "__main__":
    _ = unittest.main()
