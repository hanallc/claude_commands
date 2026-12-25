"""Verify gives local session steps a leased temporary folder."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import BinaryIO
import unittest
from unittest.mock import patch

from scripts.direct import verify_temp
from scripts.direct.verify_step_routes_test_support import VerifyStepRoutesFixture
from scripts.lib import build_folders
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.worktree import worktree_records, worktrees


class VerifySessionTempTests(VerifyStepRoutesFixture):
    def prepare_session_test(self, *, assigned: bool = True, local: bool = True) -> tuple[Path, Path]:
        self.prepare_repository()
        fixture = self.fixture
        if assigned:
            with patch.dict("os.environ", fixture.environment, clear=True):
                output = build_folders.output_path("fixture", "test", "worktree")
            output.parent.mkdir(parents=True)
            target = fixture.root / "target"
            _ = target.rename(output)
            target.symlink_to(output)
        fixture.environment.update({"CODEX_THREAD_ID": "", "TEST_MAC_ALLOWED": "0" if local else "1"})
        run = fixture.board
        run.mkdir(exist_ok=True)
        _ = (run / "test-prompt.txt").write_text("Test the sample package.\n")
        observed = fixture.root / "observed-tmpdir"
        fixture.environment["TEST_SESSION_TEMP_OBSERVED"] = str(observed)
        return run, observed

    def instrument_cargo(self, body: str) -> None:
        cargo = self.fixture.bin_directory / "cargo"
        source = cargo.read_text()
        self.assertIn("arguments = sys.argv[1:]", source)
        _ = cargo.write_text(source.replace("arguments = sys.argv[1:]", """
arguments = sys.argv[1:]
if arguments[:2] == ["nextest", "run"]:
    temporary = Path(os.environ["TMPDIR"])
    observed = Path(os.environ["TEST_SESSION_TEMP_OBSERVED"])
""" + body, 1))

    def assert_temp_released(self, temporary: Path, parent: Path) -> None:
        self.assertEqual(temporary.parent, parent)
        self.assertFalse(temporary.exists())
        self.assertFalse(build_folders.lease_path(temporary).exists())
        self.assertFalse(temporary.with_name(temporary.name + ".lock").exists())

    def test_session_test_uses_assigned_output_and_keeps_the_run_records(self) -> None:
        self.check_session_temp(0)

    def test_failed_session_test_releases_its_temporary_folder(self) -> None:
        self.check_session_temp(41)

    def check_session_temp(self, status: int) -> None:
        run, observed = self.prepare_session_test()
        self.fixture.environment["TEST_LOCAL_STATUS"] = str(status)
        self.instrument_cargo("""
    (temporary / "fixture-output").write_text("test output")
    observed.write_text(str(temporary))
""")
        result = self.run_verify("--session-dir", str(run), "test", "sample", "--local", "test runs locally", "--no-cache")
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        output = (self.fixture.root / "target").resolve(strict=True)
        self.assert_temp_released(Path(observed.read_text()), output / "test-runs")
        # Verify refreshes the use mark under the folder lock, and the lock file stays beside the output.
        self.assertCountEqual(output.parent.iterdir(), [output, output.with_name(output.name + ".lock")])
        self.assertFalse((run / "tmp").exists())
        self.assertEqual(list(run.rglob("fixture-output")), [])
        self.assertEqual((run / "test-prompt.txt").read_text(), "Test the sample package.\n")

    def test_term_stops_allocation_while_its_lock_is_held(self) -> None:
        run, observed = self.prepare_session_test()
        lock = self.fixture.root / "allocation.lock"
        ready = self.fixture.root / "allocation-started"
        helper = self.fixture.verify_script.with_name("verify_temp.py")
        source = helper.read_text()
        entry = 'if __name__ == "__main__":'
        self.assertIn(entry, source)
        _ = helper.write_text(source.replace(entry, f"""
import fcntl

def prepare_test_runs_parent(checkout):
    with Path({str(lock)!r}).open("r+") as stream:
        Path({str(ready)!r}).touch()
        fcntl.flock(stream, fcntl.LOCK_EX)

testing_folders.prepare_test_runs_parent = prepare_test_runs_parent

{entry}""", 1))
        with lock.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            process = self.fixture.start_verify("--session-dir", str(run), "test", "sample", "--local", "test runs locally")
            self.addCleanup(self.fixture.stop_verify, process)
            self.fixture.wait_for_path(ready, (process,))
            process.terminate()
            try:
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                self.fail("Verify did not exit after SIGTERM during temporary folder allocation.")
            self.assertEqual(process.returncode, 143, output + errors)
            self.assertFalse(observed.exists())
            self.assertEqual(self.fixture.local_runs(), [])
        self.fixture.assert_nothing_outlives()

    def test_term_keeps_the_lease_until_the_step_group_exits(self) -> None:
        self.check_term_group_lease()

    def test_interrupted_group_wait_keeps_the_lease_until_the_step_group_exits(self) -> None:
        script = self.fixture.verify_script
        source = script.read_text()
        entry = "wait_for_verify_step_group() {"
        self.assertIn(entry, source)
        _ = script.write_text(source.replace(entry, """
wait() {
    if [[ " ${FUNCNAME[*]} " == *" wait_for_verify_step_group "* && ! -e "$TEST_SESSION_TEMP_OBSERVED.interrupted.superseded" ]]; then
        : > "$TEST_SESSION_TEMP_OBSERVED.interrupted"
        : > "$TEST_SESSION_TEMP_OBSERVED.interrupted.superseded"
        return 138
    fi
    builtin wait "$@"
}

""" + entry, 1))
        self.check_term_group_lease()
        self.assertTrue((self.fixture.root / "observed-tmpdir.interrupted").exists())
        self.assertTrue((self.fixture.root / "observed-tmpdir.interrupted.superseded").exists())

    def check_term_group_lease(self) -> None:
        run, observed = self.prepare_session_test()
        self.instrument_cargo("""
    import signal
    def stopping(signum, _frame):
        observed.with_suffix(".stopping").touch()
        with observed.with_suffix(".release").open() as release:
            release.read(1)
        (temporary / "after-term").touch()
        observed.with_suffix(".finished").touch()
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stopping)
    os.close(1)
    os.close(2)
    observed.with_suffix(".group").write_text(str(os.getpgrp()))
    observation = observed.with_suffix(".tmp")
    observation.write_text(str(temporary))
    # Publish by rename so the reader always sees the complete path.
    os.replace(observation, observed)
    while True:
        signal.pause()
""")
        release = observed.with_suffix(".release")
        os.mkfifo(release)
        descriptor = os.open(release, os.O_RDWR)
        with os.fdopen(descriptor, "wb", buffering=0) as release_step:
            self.check_term_step(run, observed, release_step)

    def check_term_step(self, run: Path, observed: Path, release_step: BinaryIO) -> None:
        # Skip the board token so the signal reaches the step's own group.
        process = self.fixture.start_verify("--session-dir", str(run), "test", "sample", "--local", "test runs locally",
                                            extra={"UNIT_TEAM_ROLE": "fixture"})
        self.addCleanup(self.fixture.stop_verify, process)
        self.fixture.wait_for_path(observed, (process,))
        temporary = Path(observed.read_text())
        self.assertNotEqual(int(observed.with_suffix(".group").read_text()), os.getpgid(process.pid))
        process.terminate()
        self.fixture.wait_for_path(observed.with_suffix(".stopping"))
        with patch.dict("os.environ", self.fixture.environment, clear=True):
            self.assertEqual(build_folders.build_folder_state(temporary), "held")
            build_folders.sweep_temporary_build_folders(temporary.parent, wait=False)
        self.assertTrue(temporary.is_dir())
        self.assertIsNone(process.poll())
        self.assertEqual(release_step.write(b"x"), 1)
        try:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            self.fail("Verify did not exit after the step group received its release.")
        self.assertEqual(process.returncode, 143, output + errors)
        self.assertTrue(observed.with_suffix(".finished").exists())
        self.assert_temp_released(temporary, (self.fixture.root / "target").resolve(strict=True) / "test-runs")
        self.fixture.assert_nothing_outlives()

    def test_a_killed_verify_leaves_its_files_in_the_folder_of_the_run(self) -> None:
        temporary = self.fixture.root / "tmp"
        # The claims keep a lock and an owner record beside the folder. The next claim removes all three.
        # The helper lock and the exit diagnostics are state files: Verify needs them before and after it has the folder.
        state = ("verify-helper.", "verify-exit.")
        claims = {entry for name in ("verify", "verify-tree") for folder in (temporary / name,)
                  for entry in (folder, folder.with_suffix(".lock"), build_folders.lease_path(folder))}
        before = set(temporary.iterdir())
        self.check_killed_verify(temporary)
        made = set(temporary.iterdir()) - before - claims
        self.assertEqual([path for path in made if not path.name.startswith(state)], [])
        self.check_next_call_removes_the_files(temporary)

    def test_a_killed_verify_without_tmpdir_leaves_its_files_in_the_cargo_target_folder(self) -> None:
        self.fixture.environment["TMPDIR"] = ""
        target = self.fixture.root / "target"
        self.check_killed_verify(target)
        self.assertTrue((target / "verify-tree").is_dir())
        self.assertEqual(len(list(target.glob("verify-exit.*"))), 1)
        self.check_next_call_removes_the_files(target)

    def test_a_call_that_detaches_leaves_no_file(self) -> None:
        self.check_detached_call(0)

    def test_a_refused_detach_keeps_its_status_and_leaves_no_file(self) -> None:
        self.check_detached_call(125)

    def check_detached_call(self, status: int) -> None:
        _ = self.prepare_session_test(assigned=False)
        started = self.fixture.root / "detached"
        script = self.fixture.root / "detached_runs.py"
        _ = script.write_text(f"from pathlib import Path\nPath({str(started)!r}).touch()\nraise SystemExit({status})\n")
        self.fixture.environment.update({"CLAUDE_CODE_SESSION_ID": "fixture", "VERIFY_DETACHED_RUNS_SCRIPT": str(script)})
        _ = self.fixture.environment.pop("UNIT_DETACHED_RUN", None)
        result = self.run_verify("test", "sample")
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertTrue(started.exists())
        self.assertEqual(self.verify_files(self.fixture.root / "tmp"), [])

    def test_verify_without_tmpdir_makes_only_the_target_folder_in_the_checkout(self) -> None:
        run, _ = self.prepare_session_test(assigned=False)
        self.fixture.environment["TMPDIR"] = ""
        target = self.fixture.root / "target"
        shutil.rmtree(target)
        before = set(self.fixture.root.iterdir())
        result = self.run_verify("--session-dir", str(run), "test", "sample", "--local", "test runs locally", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        made = {path.name for path in set(self.fixture.root.iterdir()) - before}
        self.assertIn("target", made)
        self.assertEqual({name for name in made if name.startswith("target.")}, set())
        self.assertEqual([path.name for path in target.iterdir() if path.name.startswith(("verify-result.", "verify-exit."))], [])

    def verify_files(self, parent: Path) -> list[str]:
        return sorted(path.name for path in parent.glob("verify-*") if path.is_file() and path.suffix not in (".lock", ".json"))

    def check_next_call_removes_the_files(self, parent: Path) -> None:
        """The next call removes the files of the killed run. A file of a live run and a file of a person stay."""
        self.assertNotEqual(self.verify_files(parent), [])
        live = parent / f"verify-helper.{os.getpid()}.live01"
        live.touch()
        person = parent / "verify-result.999999999.txt"
        person.touch()
        refused = self.run_verify("test", "sample", "--unknown")
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertEqual(self.verify_files(parent), [live.name, person.name])

    def check_killed_verify(self, temporary: Path) -> None:
        run, observed = self.prepare_session_test()
        self.instrument_cargo("""
    import signal
    observation = observed.with_suffix(".tmp")
    observation.write_text(str(temporary))
    os.replace(observation, observed)
    while True:
        signal.pause()
""")
        process = self.fixture.start_verify("--session-dir", str(run), "test", "sample", "--local", "test runs locally")
        self.addCleanup(self.fixture.stop_verify, process)
        self.fixture.wait_for_path(observed, (process,))
        process.kill()
        # The step has its own group, so the test ends it after Verify.
        self.fixture.stop_verify(process)
        folder = temporary / "verify"
        self.assertTrue([path for path in folder.iterdir() if path.name.startswith("token-waits.")])
        self.assertTrue([path for path in folder.iterdir() if path.name.startswith("lint_invoke.")])

    def test_removed_build_folder_is_made_again_from_the_record(self) -> None:
        self.check_removed_build_folder()

    def test_removed_build_folder_is_made_again_without_tmpdir(self) -> None:
        self.fixture.environment["TMPDIR"] = ""
        self.check_removed_build_folder()

    def check_removed_build_folder(self) -> None:
        run, observed = self.prepare_session_test()
        checkout = self.fixture.root.resolve()
        output = (checkout / "target").resolve(strict=True)
        layout = worktree_records.RecordedWorktreeOutput("test", "worktree", output)
        record = worktree_records.WorktreeRecord(
            1, str(checkout), "test-worktree", str(checkout), "0" * 40, "main", "test", "2026-11-29T00:00:00+00:00",
            layout=layout, stage=worktree_records.MakeStage.DONE)
        shutil.rmtree(output)
        with patch.dict("os.environ", self.fixture.environment, clear=True):
            self.assertFalse(verify_temp.restore_output(checkout))
            worktrees.write_record(record)
        self.instrument_cargo("    observed.write_text(str(temporary))\n")
        result = self.run_verify("--session-dir", str(run), "test", "sample", "--local", "test runs locally", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"verify.sh: made the removed build folder again for {checkout}", result.stderr)
        self.assertNotIn("verify.sh: using TMPDIR", result.stderr)
        self.assertTrue(output.is_dir())
        self.assertEqual(Path(observed.read_text()).parent, output / "test-runs")

    def test_unassigned_checkout_uses_run_temp_and_a_cache_hit_needs_no_folder(self) -> None:
        run, observed = self.prepare_session_test(assigned=False)
        self.instrument_cargo("    observed.write_text(str(temporary))\n")
        words = ("--session-dir", str(run), "test", "sample", "--local", "test runs locally")
        result = self.run_verify(*words)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        fallback = [line for line in result.stderr.splitlines() if "verify.sh: using TMPDIR" in line]
        self.assertEqual(len(fallback), 1, result.stderr)
        self.assertIn("no assigned build output", fallback[0])
        self.assertEqual(Path(observed.read_text()), run / "tmp")
        observed.unlink()
        cached = self.run_verify(*words)
        self.assertEqual(cached.returncode, 0, cached.stdout + cached.stderr)
        self.assertNotIn("verify.sh: using TMPDIR", cached.stderr)
        self.assertFalse(observed.exists())
        self.assertEqual(len(self.fixture.local_runs()), 1)

    def test_mac_only_session_does_not_request_a_local_folder(self) -> None:
        run, _ = self.prepare_session_test(assigned=False, local=False)
        result = self.run_verify("--session-dir", str(run), "test", "sample", "--mac", "test runs on macOS", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.mac_rows()), 1)
        self.assertEqual(self.fixture.local_runs(), [])
        self.assertNotIn("verify.sh: using TMPDIR", result.stderr)
        self.assertFalse((run / "tmp").exists())


VERIFY = Path(__file__).with_name("verify.sh")
# The stub fails its first start. A second start exits 0, so an old restart loop ends.
FAILING_GROUP_HELPER = """import sys
from pathlib import Path
starts = Path(sys.argv[0]).with_name("starts")
count = len(starts.read_text().splitlines()) if starts.exists() else 0
with starts.open("a") as file:
    _ = file.write(" ".join(sys.argv[1:]) + "\\n")
if count == 0:
    print("verify_temp: forced failure", file=sys.stderr)
    raise SystemExit(2)
"""


class StepGroupWaitErrorTests(unittest.TestCase):
    def run_failing_group_wait(self, body: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "direct").mkdir()
            _ = (root / "direct" / "verify_temp.py").write_text(FAILING_GROUP_HELPER)
            (root / "lib").mkdir()
            (root / "record").mkdir()
            group_helper = root / "lib" / "py"
            # Exit 3 tells stop_verify_step that the step group is gone.
            _ = group_helper.write_text("#!/bin/sh\nexit 3\n")
            group_helper.chmod(0o755)
            functions = shell_functions(VERIFY, "wait_for_verify_child", "wait_for_verify_step_group", "stop_verify_step",
                                        "finish_hana_gpu_cost", "cancel_tree_run")
            script = ("set -euo pipefail\n" + functions + "release_token() { :; }\n"
                      + 'exec 9</dev/null; VERIFY_SESSION_TEMP_FD=9; true & step=$!\n' + body)
            result = subprocess.run(
                ["bash", "-c", script], cwd=root, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                env={**verify_test_environment(), "PATH": "/usr/bin:/bin:" + str(Path(sys.executable).parent),
                     "PY": sys.executable, "BUILD_HELPER_ROOT": str(root),
                     "STEP_RECORD_SCRIPT": str(root / "record" / "record.py")},
            )
            starts = (root / "direct" / "starts").read_text().splitlines()
        return result, starts

    def test_a_failed_group_wait_returns_its_status_after_one_start(self) -> None:
        result, starts = self.run_failing_group_wait(
            'status=0; wait_for_verify_step_group "$step" || status=$?; echo "status=$status"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "status=2\n", result.stderr)
        self.assertEqual(len(starts), 1, starts)
        self.assertIn("verify_temp: forced failure", result.stderr)
        self.assertIn("verify.sh: the step group wait for group", result.stderr)

    def test_a_failed_group_wait_in_the_stop_path_sets_the_exit_status(self) -> None:
        result, starts = self.run_failing_group_wait(
            'EXIT_STATUS=143; RUN_STEP_PID=$step; stop_verify_step TERM; echo "exit=$EXIT_STATUS"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "exit=2\n", result.stderr)
        self.assertEqual(len(starts), 1, starts)

    def test_the_child_wait_uses_no_forced_wait(self) -> None:
        # bash 5.3 "wait -f" can spin in C on a lost job record: 1.4M "No record" lines a second.
        self.assertNotIn("wait -f", shell_functions(VERIFY, "wait_for_verify_child"))

    def test_a_failed_group_wait_in_the_tree_cancel_path_keeps_the_cleanup(self) -> None:
        stubs = ('after_tree_change() { :; }; find_mac_runner_pid() { runner_pid=""; }; stop_tree_watch() { :; }; '
                 'note_event() { echo "event $1 $6"; }; TREE_WATCH_DIR=$PWD; CMD=test; RUN_STARTED=0; '
                 'TREE_CHANGED_STATUS=77\n')
        result, starts = self.run_failing_group_wait(stubs + 'RUN_STEP_PID=$step; cancel_tree_run\n')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "event cancelled 77\n", result.stderr)
        self.assertIn("verify.sh: cancelled", result.stderr)
        self.assertEqual(len(starts), 1, starts)
