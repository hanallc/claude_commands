"""Exercise the watcher's scope with actual Git trees and Cargo workspace inputs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from typing import final

from scripts.direct import tree_watch
from scripts.lib import module_budget, process_group, waits
from scripts.lib.cargo_output import CargoOutputRoots, CargoOutputUnavailable

from scripts.direct.tree_watch_test_support import (
    WATCH_DEADLINE,
    TreeWatchFixture,
    write_workspace as write_workspace,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

BASH32 = os.environ.get("TREE_WATCH_BASH32", "/bin/bash" if sys.platform == "darwin" else "")


@final
class ShellWatcher:
    def __init__(self, process: subprocess.Popen[str], ready: int, advance: int) -> None:
        self.process = process
        self.ready = ready
        self.permit = advance

    def observed(self) -> None:
        readable, _, _ = select.select([self.ready], [], [], WATCH_DEADLINE)
        if not readable or os.read(self.ready, 1) != b".":
            raise AssertionError("The shell did not finish its check.")

    def advance(self) -> None:
        _ = os.write(self.permit, b"\n")


@final
class TreeWatchTests(TreeWatchFixture):
    def shell_watcher(self, parent: int, package: str = "sample", *,
                      paced: bool = True, shell: str = "", python: str = sys.executable,
                      check_memory: bool = False) -> tuple[ShellWatcher, Path, str]:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root.parent)))
        start, fired, metadata = (folder / name for name in ("start", "fired", "metadata"))
        before = self.key(package, start=str(start))
        _ = metadata.write_text(json.dumps(self.metadata))
        ready, report = os.pipe()
        permit, advance = os.pipe()
        for fd in (ready, advance):
            self.addCleanup(os.close, fd)
        environment = dict(self.environment)
        if paced:
            startup = folder / "bash-env"
            _ = startup.write_text("""
if [[ "$0" == */tree_watch.sh ]]; then
    watch_pause() {
        printf '%s\n' "$1" > "$TREE_WAIT_INTERVAL_FILE"
        printf . >&"$TREE_READY_FD"
        builtin read -r -u "$TREE_WAIT_FD" _ || :
    }
    read() {
        if [[ "${2:-}" == -t ]]; then
            watch_pause "$3"
            return 1
        fi
        builtin read "$@"
    }
    sleep() { watch_pause "$1"; }
fi
""")
            environment.update(BASH_ENV=str(startup), TREE_READY_FD=str(report), TREE_WAIT_FD=str(permit),
                               TREE_WAIT_INTERVAL_FILE=str(folder / "interval-used"))
        tree = Path(tree_watch.__file__)
        command = [str(tree.with_suffix(".sh")), "--wait", python, str(tree), str(start), str(fired),
                   str(parent), str(metadata), *self.key_arguments(package)]
        try:
            process = subprocess.Popen([shell, *command] if shell else command,
                                       cwd=self.root, env=environment, pass_fds=(report, permit),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        finally:
            os.close(report)
            os.close(permit)
        self.addCleanup(self.stop_watcher, process)
        watcher = ShellWatcher(process, ready, advance)
        if paced:
            watcher.observed()
        if check_memory:
            self.assert_shell_waiter_memory(process)
        return watcher, fired, before

    def assert_shell_fires(self, watcher: ShellWatcher, fired: Path, before: str) -> None:
        watcher.advance()
        self.assert_fires(watcher.process, fired, before)

    def assert_shell_observes(self, watcher: ShellWatcher) -> None:
        for _ in range(2):
            watcher.advance()
            watcher.observed()
            self.assertIsNone(watcher.process.poll())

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
        process, fired, before = self.shell_watcher(os.getpid())
        relative = "sample/src/lib.rs"
        _ = (self.root / relative).write_text("// changed input\n")
        self.assert_shell_fires(process, fired, before)
        self.assertEqual(fired.with_name(fired.name + ".path").read_text(), relative + "\n")

    def test_startup_discards_details_that_omit_a_key_input(self) -> None:
        source = self.root / "sample/src/created.rs"
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root.parent)))
        start = folder / "start"
        prepare_stats = tree_watch.prepare_watch_stats

        def add_source(inputs: tree_watch.TreeInputs, start: Path) -> Path:
            state = prepare_stats(inputs, start)
            _ = source.write_text("// created during startup\n")
            return state

        with mock.patch.object(tree_watch, "prepare_watch_stats", side_effect=add_source):
            _ = self.key(start=str(start))
        self.assertIn("sample/src/created.rs", start.with_suffix(".paths").read_text())
        self.assertFalse((start.with_suffix(".stat") / "values").exists())

    def test_the_watcher_starts_and_detects_an_edit_under_bash_32(self) -> None:
        if not BASH32:
            self.skipTest("Bash 3.2 is unavailable. Set TREE_WATCH_BASH32 to its executable.")
        version = subprocess.check_output([BASH32, "-c", 'printf "%s\\n" "$BASH_VERSION"'], text=True,
                                          timeout=WATCH_DEADLINE)
        self.assertTrue(version.startswith("3.2."), version)
        watcher, fired, before = self.shell_watcher(os.getpid(), shell=BASH32, paced=False)
        _ = (self.root / "sample/src/lib.rs").write_text("// edit under Bash 3.2\n")
        self.assert_fires(watcher.process, fired, before)

    def test_the_watcher_retries_after_a_check_is_killed(self) -> None:
        marker = self.root / "kill-next-check"
        wrapper = self.root / "tools/check-python"
        _ = wrapper.write_text("#!/usr/bin/env bash\n"
            + f"if [[ -e {shlex.quote(str(marker))} ]]; then\n"
            + f"    unlink {shlex.quote(str(marker))}\n"
            + '    kill -KILL "$PPID"\n'
            + "    exit 0\n"
            + "fi\n"
            + f"exec {shlex.quote(sys.executable)} \"$@\"\n")
        wrapper.chmod(0o755)
        watcher, fired, before = self.shell_watcher(os.getpid(), python=str(wrapper))
        marker.touch()
        _ = (self.root / "sample/src/lib.rs").write_text("// edit before the killed check\n")
        watcher.advance()
        watcher.observed()
        self.assertFalse(marker.exists())
        self.assertFalse(fired.exists())
        self.assert_shell_fires(watcher, fired, before)

    def test_stopping_the_watcher_kills_a_stalled_git_check(self) -> None:
        git = shutil.which("git")
        assert git is not None
        blocked = self.root / "git-blocked"
        fifo = self.root / "git-wait"
        ready = self.root / "git-ready"
        os.mkfifo(fifo)
        os.mkfifo(ready)
        ready_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, ready_fd)
        wrapper = self.root / "tools/git"
        _ = wrapper.write_text("#!/usr/bin/env bash\n"
            + f"if [[ -e {shlex.quote(str(blocked))} ]]; then\n"
            + f'    printf "%s\\n" "$BASHPID" > {shlex.quote(str(ready))}\n'
            + f"    exec cat {shlex.quote(str(fifo))}\n"
            + "fi\n"
            + f"exec {shlex.quote(git)} \"$@\"\n")
        wrapper.chmod(0o755)
        watcher, fired, _ = self.shell_watcher(os.getpid())
        blocked.touch()
        watcher.advance()
        readable, _, _ = select.select([ready_fd], [], [], WATCH_DEADLINE)
        self.assertTrue(readable, "Git did not start the stalled check.")
        child = int(os.read(ready_fd, 64))
        with process_group.fixture_process_cleanup((child,)):
            watcher.process.terminate()
            # The stalled Git child also holds the output pipes open.
            output, errors = watcher.process.communicate(timeout=WATCH_DEADLINE)
        self.assertEqual(watcher.process.returncode, 0, output + errors)
        self.assertFalse(fired.exists())

    def test_watched_change_stops_the_workload_without_signalling_verify(self) -> None:
        signals: list[int] = []
        previous = signal.signal(signal.SIGUSR2, lambda received, _: signals.append(received))
        self.addCleanup(signal.signal, signal.SIGUSR2, previous)
        self.environment["VERIFY_TREE_WATCH_NOTIFY"] = "1"
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              env=self.environment, stdin=subprocess.PIPE) as workload:
            try:
                watcher, fired, before = self.shell_watcher(os.getpid())
                _ = fired.with_suffix(".workload").write_text(f"child {workload.pid}\n")
                _ = (self.root / "sample/src/lib.rs").write_text("// change the workload input\n")
                self.assert_shell_fires(watcher, fired, before)
                _ = workload.wait(timeout=WATCH_DEADLINE)
                self.assertEqual(workload.returncode, -signal.SIGTERM)
                self.assertEqual(signals, [])
            finally:
                if workload.poll() is None:
                    workload.kill()

    def test_a_global_excludes_change_updates_the_watch_key(self) -> None:
        config = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root.parent)))
        self.environment["XDG_CONFIG_HOME"] = str(config)
        relative = "sample/src/local.rs"
        source = self.root / relative
        _ = source.write_text("// local input\n")

        watcher, fired, before = self.shell_watcher(os.getpid())
        default = config / "git/ignore"
        default.parent.mkdir()
        _ = default.write_text(relative + "\n")
        self.assert_shell_fires(watcher, fired, before)

        excludes = config / "custom ignores"
        _ = excludes.write_text(relative + "\n")
        _ = subprocess.run(["git", "config", "--local", "core.excludesFile", str(excludes)], env=self.environment,
                           cwd=self.root, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        watcher, fired, before = self.shell_watcher(os.getpid())
        _ = excludes.write_text("")
        _ = source.write_text("// newly visible input\n")
        self.assert_shell_fires(watcher, fired, before)
        self.assertEqual(fired.with_suffix(".path").read_text(), relative + "\n")

    def test_exported_errexit_keeps_the_watcher_live_after_an_unchanged_key(self) -> None:
        self.environment["SHELLOPTS"] = "errexit"
        watcher, fired, before = self.shell_watcher(os.getpid())
        _ = (self.root / "unwatched").touch()
        self.assert_shell_observes(watcher)
        _ = (self.root / "sample/src/lib.rs").write_text("// a watched edit\n")
        self.assert_shell_fires(watcher, fired, before)

    def test_the_shell_uses_the_normalized_scientific_interval(self) -> None:
        self.environment["VERIFY_TREE_WATCH_S"] = "1e-2"
        watcher, fired, before = self.shell_watcher(os.getpid())
        self.assertEqual(fired.with_name("interval-used").read_text(), "0.01\n")
        _ = (self.root / "sample/src/lib.rs").write_text("// a watched edit\n")
        self.assert_shell_fires(watcher, fired, before)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux memory accounting")
    def test_shell_waiter_memory_stays_below_the_limit(self) -> None:
        # The fixture clears the environment. The limit comes from the settings of this checkout.
        settings = {"CONF_DIR": str(Path(__file__).resolve().parents[2] / "config")}
        with mock.patch.dict(os.environ, settings):
            _ = self.shell_watcher(os.getpid(), check_memory=True)

    def assert_shell_waiter_memory(self, process: subprocess.Popen[str]) -> None:
        pid = process.pid
        memory = module_budget.process_memory(pid)
        limit = waits.wait_memory_limit_kb()
        used = memory.pss_kb + memory.swap_kb
        print(f"tree watch Pss plus swap {used} kB, limit {limit} kB", file=sys.__stdout__)
        self.assertLessEqual(used, limit)
        proc = Path("/proc") / str(pid)
        self.assertIn(b"tree_watch.sh", (proc / "cmdline").read_bytes().split(b"\0")[1])
        self.assertEqual((proc / "task" / str(pid) / "children").read_text().strip(), "")

    def test_in_scope_edit_table_fires(self) -> None:
        for relative in ("sample/src/lib.rs", "dep/src/lib.rs", "sample/fixtures/input.bin",
                         "Cargo.toml", "Cargo.lock", ".cargo/config.toml",
                         "rust-toolchain", "rust-toolchain.toml", "unrelated/Cargo.toml"):
            with self.subTest(path=relative):
                process, fired, before = self.shell_watcher(os.getpid())
                path = self.root / relative
                _ = path.write_text(path.read_text() + "\n# changed\n")
                self.assert_shell_fires(process, fired, before)

    def test_out_of_scope_edit_table_does_not_fire(self) -> None:
        trace_size = 768 * 1024**2
        address_limit = 512 * 1024**2
        for relative, sparse_size in (("docs/design.md", 0), ("plans/work.md", 0), ("scripts/helper.py", 0),
                                      ("unrelated/src/lib.rs", 0), ("session/board.log", 0),
                                      ("unrelated/trace.json", trace_size)):
            with self.subTest(path=relative):
                process, fired, before = self.shell_watcher(os.getpid())
                path = self.root / relative
                if sparse_size:
                    path.touch()
                    limit = (
                        "import os, resource, sys\n"
                        f"limit = {address_limit}\n"
                        "resource.setrlimit(resource.RLIMIT_AS, (limit, limit))\n"
                        "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
                    )
                    for package in ("--workspace", "unrelated"):
                        arguments = [str(tree_watch.__file__), "--key", "--with-tree-content",
                                     *self.key_arguments(package)]
                        metadata = json.dumps(self.metadata)
                        os.truncate(path, 0)
                        empty = subprocess.run(
                            [sys.executable, *arguments], input=metadata, env=self.environment,
                            capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS,
                        )
                        os.truncate(path, sparse_size)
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
                        self.assertNotEqual(limited.stdout, empty.stdout, "the key must cover the large file")
                else:
                    _ = path.write_text(path.read_text() + "changed\n")
                self.assert_shell_observes(process)
                self.assertFalse(fired.exists(), "out-of-scope edit cancelled the run")
                self.assertEqual(self.key(), before)
                # Prove the watcher was alive and observing, rather than silently broken.
                source = self.root / "sample/src/lib.rs"
                _ = source.write_text(source.read_text() + "// in scope\n")
                self.assert_shell_fires(process, fired, before)

    def test_added_deleted_and_staged_member_inputs_fire(self) -> None:
        for change in ("untracked", "deleted", "staged", "executable"):
            with self.subTest(change=change):
                process, fired, before = self.shell_watcher(os.getpid())
                source = self.root / "sample/src/lib.rs"
                if change == "untracked":
                    added = source.parent / "new.rs"
                    _ = added.write_text("// new input\n")
                    blob_id = subprocess.check_output(
                        ["git", "hash-object", added], cwd=self.root, env=self.environment,
                        timeout=TEST_HANG_GUARD_SECS,
                    ).strip()
                    self.assertEqual(tree_watch.blob(os.fsencode(added)), b"100644 blob " + blob_id)
                elif change == "deleted":
                    (source.parent / "removed.rs").unlink()
                elif change == "executable":
                    source.chmod(0o755)
                else:
                    _ = source.write_text(source.read_text() + "// staged input\n")
                    _ = subprocess.run(["git", "add", "sample/src/lib.rs"], env=self.environment, cwd=self.root,
                                       check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
                self.assert_shell_fires(process, fired, before)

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
            watcher, fired, _ = self.shell_watcher(parent.pid, paced=False)
            parent.terminate()
            _ = parent.communicate(timeout=TEST_HANG_GUARD_SECS)
            try:
                output, errors = watcher.process.communicate(timeout=WATCH_DEADLINE)
            except subprocess.TimeoutExpired:
                self.fail("The watcher did not exit after its parent exited.")
            self.assertEqual(watcher.process.returncode, 3, output + errors)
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
        process, fired, before = self.shell_watcher(os.getpid(), "--workspace")
        fault.touch()
        self.assert_shell_observes(process)
        self.assertTrue(observed.exists(), "fault injection never reached Git")
        self.assert_shell_observes(process)
        self.assertFalse(fired.exists(), "an uncertain snapshot cancelled an unchanged tree")
        source = self.root / "sample/src/lib.rs"
        _ = source.write_text(source.read_text() + "// edit during unreadable snapshot\n")
        self.assert_shell_observes(process)
        self.assertFalse(fired.exists(), "an unreadable edit was treated as proven stale")
        fault.unlink()
        process.advance()
        try:
            output, errors = process.process.communicate(timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            self.fail("The watcher did not finish after Git could read the changed snapshot.")
        self.assertEqual(process.process.returncode, 0, output + errors)
        self.assertNotEqual(fired.read_text().strip(), before)
        self.assertEqual(fired.read_text().strip(), self.key("--workspace"))

    def test_nested_cargo_workspace_watches_its_own_root_inputs(self) -> None:
        cargo_root = self.nested_workspace(committed=True)
        for relative in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml",
                         "rust-toolchain", "rust-toolchain.toml"):
            with self.subTest(path=relative):
                process, fired, before = self.shell_watcher(os.getpid())
                path = cargo_root / relative
                _ = path.write_text(path.read_text() + "\n# changed nested root input\n")
                self.assert_shell_fires(process, fired, before)

    def test_git_root_inputs_outside_nested_cargo_workspace_do_not_cancel(self) -> None:
        cargo_root = self.nested_workspace()
        process, fired, before = self.shell_watcher(os.getpid())
        for relative in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml",
                         "rust-toolchain", "rust-toolchain.toml"):
            path = self.root / relative
            _ = path.write_text(path.read_text() + "\n# outside Cargo workspace\n")
        self.assert_shell_observes(process)
        self.assertFalse(fired.exists(), "Git root inputs were confused with Cargo root inputs")
        _ = (cargo_root / "Cargo.lock").write_text("# changed actual Cargo root input\n")
        self.assert_shell_fires(process, fired, before)


if __name__ == "__main__":
    _ = unittest.main()
