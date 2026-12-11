"""Real verify.sh Mac copy ownership with disposable tools."""
from __future__ import annotations

import unittest
import subprocess
import shlex
import shutil
import sys
import json
from pathlib import Path
from typing import cast, final
from scripts.lib.process_group import open_descendant_pidfd
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture, VERIFY as VERIFY
import os
import signal
from scripts.direct.verify_mac_offload_test_support import processes_carrying, invoke_mac_claim, wait_for_marker_exit
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.build_queue.admission_test_support import caller_admission
from scripts.direct.wait_for_test_state import wait_for_pid, wait_until
from scripts.lib import build_folders
from scripts.lib.build_folders_test_support import tool_folders
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import build_fixture_sessions, fixture_member, isolated_staff_file
from unittest import mock


@final
class VerifyMacCopyOwnershipTests(VerifyMacOffloadFixture):
    def test_a_stopped_call_leaves_no_step_or_copy_running(self) -> None:
        process, copy, _ = self.start_copy_call(copy={"TEST_COPY_WAIT": "1"})
        cargo = wait_for_pid(self.runner_state / "cargo-compiling", processes=(process,))
        # The step runs in its own process group, so a kill of verify's group alone misses it.
        self.assertNotEqual(os.getpgid(cargo), process.pid)
        self.assertTrue({cargo, copy} <= processes_carrying(self.child_marker()))
        # Both leases name the run's pid, and the copy folder sits in the hold folder, so
        # the next run can tie a folder a kill leaves behind to its run.
        holds = tool_folders(self.root / "tmp", "verify", pid=process.pid)
        self.assertEqual(len(holds), 1, list((self.root / "tmp").iterdir()))
        folders = tool_folders(holds[0], "verify-copy", pid=process.pid)
        self.assertEqual(len(folders), 1)
        for folder in [*holds, *folders]:
            self.assertTrue(folder.with_name(folder.name + ".lock").is_file())
            lease = cast(dict[str, object], json.loads(folder.with_name(folder.name + ".lease.json").read_text()))
            self.assertEqual(set(lease), {"showrunner", "unit", "work", "purpose", "pid", "start_time"})
            self.assertIsInstance(lease["pid"], int)
            self.assertIsInstance(lease["start_time"], str)
        process.send_signal(signal.SIGTERM)
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        _ = wait_for_marker_exit(self.child_marker(), TEST_HANG_GUARD_SECS)
        self.assertEqual(processes_carrying(self.child_marker()), set())

    def test_natedev_finishing_first_stops_the_copy_and_its_result_stands(self) -> None:
        with self.subTest(launch="direct"):
            self.check_natedev_copy_result(self)
        with self.subTest(launch="copies"):
            fixture = set_up_fixture(self.addCleanup, VerifyMacOffloadFixture())
            real_git = shutil.which("git")
            assert real_git is not None
            shutil.rmtree(fixture.root / ".git")
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                                     "lanes.mac.origin=1\nlanes.natedev.origin=99\n")
            git = fixture.bin_directory / "git"
            git.unlink()
            git.symlink_to(real_git)
            origin = fixture.root / "origin.git"
            for arguments in (("init", "--bare", "-qb", "main", str(origin)),
                              ("init", "-qb", "main"), ("add", "Cargo.toml", "src"),
                              ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                               "commit", "-qm", "Prepare the watcher fixture"),
                              ("remote", "add", "origin", str(origin)), ("push", "origin", "main")):
                _ = subprocess.run([real_git, *arguments], cwd=fixture.root, env=fixture.environment,
                                   capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
            launcher = fixture.root / "verify-copy.sh"
            copy_cli = VERIFY.parents[1] / "copies/copies.py"
            command = shlex.join((sys.executable, str(copy_cli), "run", "--repo", str(fixture.root),
                                  "--commit", "HEAD", "--", "bash", str(fixture.verify_script)))
            fixture.write_executable(launcher, '#!/bin/bash\nexec ' + command + ' "$@"\n')
            fixture.verify_script = launcher
            runner = staff.caller_identity()
            with mock.patch.dict(os.environ, fixture.environment), isolated_staff_file(fixture.root / "staff.json", {}):
                parent = fixture_member("showrunner", name="builds")
                worker = fixture_member("unit", name="mac-copy-test", parent=parent.id, runtime_id=runner)
            fixture.environment.update(build_fixture_sessions(worker.current_session))
            self.check_natedev_copy_result(fixture, with_slot=True)

    def check_natedev_copy_result(self, fixture: VerifyMacOffloadFixture, *, with_slot: bool = False) -> None:
        process, copy, _ = fixture.start_copy_call(copy={"TEST_COPY_WAIT": "1"})
        release = fixture.runner_state / "cargo-release"
        if with_slot:
            cargo = wait_for_pid(fixture.runner_state / "cargo-compiling", processes=(process,))
            folder = (Path("/proc") / str(cargo) / "cwd").resolve(strict=True)
            self.assertEqual(build_folders.build_folder_state(folder), "held")
            status = (Path("/proc") / str(copy) / "status").read_text().splitlines()
            watcher = int(next(line.split()[1] for line in status if line.startswith("PPid:")))
            self.assertIn(watcher, processes_carrying(fixture.child_marker()))
            state, = Path(fixture.environment["VERIFY_STEPS_DIR"]).glob("*.state")
            descriptor = open_descendant_pidfd(watcher)
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                _ = release.write_text("release\n")
                wait_until(lambda: state.read_text().strip() == "local_noncompiling", state.parent,
                           timeout=30, processes=(process,))
                self.assertIn(watcher, processes_carrying(fixture.child_marker()))
                self.assertEqual(build_folders.build_folder_state(folder), "free",
                                 "the live Mac watcher keeps the completed step's folder")
            finally:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                finally:
                    os.close(descriptor)
        else:
            _ = release.write_text("release\n")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual((fixture.runner_state / "copy-signal").read_text(), str(signal.SIGTERM))
        self.assertTrue((fixture.runner_state / "cargo-finished").is_file())
        self.assertEqual(len(fixture.saved_results()), 1)
        fixture.assert_copy_record("natedev_won", "natedev")
        record = fixture.last_call()
        self.assertEqual((record["status"], record["mac"], record["mac_reason"]), (0, "declined", "busy"))

    def test_new_test_claim_makes_the_copy_give_way_and_natedev_continues(self) -> None:
        mac_test_script = str(VERIFY.parent.parent / "mac_test" / "mac_test.py")
        # No second copy after the first gives way: the next check is an hour off.
        self.environment["BUILD_TARGETS_POLL_S"] = "3600"
        process, copy, _ = self.start_copy_call(copy={"TEST_COPY_WAIT": "1", "TEST_COPY_CLAIM": mac_test_script})

        admission = caller_admission(self, self.root, self.environment)
        identity = ["--claim-id", "new-test-claim", "--episode", "new-test-episode", "--attempt", "new-test-attempt"]

        def claim(*words: str) -> subprocess.CompletedProcess[str]:
            with admission.loop_turn():
                return invoke_mac_claim([*words, "--pid", str(os.getpid()), *identity],
                                        self.environment, self.root)

        new_test = claim("claim", "--what", "nextest other", "--worktree", str(self.root))
        self.addCleanup(claim, "release")
        self.assertEqual(new_test.returncode, 0, new_test.stdout + new_test.stderr)
        self.assertIn("claimed", new_test.stdout)
        # The claim signals the copy; its handler records the signal some time later on a loaded machine.
        self.wait_for_path(self.runner_state / "copy-signal", (process,))
        self.assertEqual((self.runner_state / "copy-signal").read_text(), str(signal.SIGTERM))
        self.wait_for_reaped(copy, (process,))
        self.assertIsNone(process.poll())
        _ = (self.runner_state / "cargo-release").write_text("release\n")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertTrue((self.runner_state / "cargo-finished").is_file())
        self.assertEqual(len(self.saved_results()), 1)
        self.assert_copy_record("gave_way", "natedev")
        self.assertEqual(claim("release").returncode, 0)


if __name__ == "__main__":
    _ = unittest.main()
