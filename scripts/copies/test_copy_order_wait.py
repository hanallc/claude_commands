"""A copy run waits for memory before it holds a numbered copy."""
from __future__ import annotations

from pathlib import Path
from textwrap import dedent
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest

from scripts.build_queue import admission_protocol as wire, execution_identity, step_estimator
from scripts.buildlog import repository, treekey
from scripts.copies import copies
from scripts.copies.copies_test_support import snapshot_folder
from scripts.copies.copy_order_test_support import CHECKOUT, CopyOrderFixture, GATE_COMMAND, memory_pressure_wait
from scripts.direct.verify_machine_pin_test_support import machine_pin
from scripts.direct.wait_for_test_state import wait_for_pid, wait_until
from scripts.lib import build_copies, build_folders
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_pressure_reading
from scripts.mac_test import eligibility
from scripts.production.cli_fixture import locked_environment


class CopyOrderTests(CopyOrderFixture):
    def test_verify_waits_for_memory_while_the_gate_keeps_its_copy(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        started, release = self.pause_cargo_check(tools)
        gate = self.root / "gate.py"
        _ = gate.write_text(GATE_COMMAND)
        verify = str(tools.verify_script)
        environment.update(machine_pin(("--local", "fixture"))[1])
        with locked_environment({**os.environ, **environment}, self.queue.loop_access):
            gate_process = self.start((sys.executable, str(gate), "--tests-only"))
            gate_copy = Path(self.next_step(gate_process)["cwd"])
            self.assertEqual(gate_copy, self.copy_root / "verify/copy-order/1")
            self.queue.hold_starts()
            _ = self.queue.run_pass()
            first_request = len(self.requests)
            first_reply = len(self.replies)
            step = self.start(("bash", verify, "check", "sample"))
            wait_until(lambda: step.poll() is not None or any(memory_pressure_wait(reply)
                       or isinstance(reply, wire.LocalPlacementGranted) for reply in self.replies[first_reply:]),
                       self.root, processes=(step,))
            if not any(memory_pressure_wait(reply) for reply in self.replies[first_reply:]):
                step.kill()
                replies = ", ".join(type(reply).__name__ for reply in self.replies[first_reply:])
                self.fail(f"verify did not wait for memory pressure; replies: {replies}; output: "
                          + "".join(step.communicate(timeout=TEST_HANG_GUARD_SECS)))
            request = next(request for request in self.requests[first_request:]
                           if isinstance(request, wire.PlacementRequest) and request.constraints.command_kind != "final")
            self.assertEqual(list(gate_copy.parent.glob("*.lease.json")), [build_folders.lease_path(gate_copy)])
            self.assertEqual(build_folders.build_folder_state(gate_copy), "held")
            with self.queue.loop_turn():
                self.assertNotIn(request.episode, self.queue.caller_reservations())
            write_pressure_reading(self.queue.readings.pressure_path)
            self.queue.server.wake_loop()
            cargo = wait_for_pid(started, processes=(step,))
            checkout = (Path("/proc") / str(cargo) / "cwd").resolve(strict=True)
            self.assertEqual(checkout, gate_copy.with_name("2"))
            self.assertEqual(build_folders.build_folder_state(checkout), "held")
            self.assertEqual(build_folders.build_folder_state(gate_copy), "held")
            self.assertEqual(request.constraints.source_key,
                             execution_identity.SourceKeyKnown(treekey.tree_key(str(checkout)) or ""))
            release.touch()
            self.finish(step)
            self.finish(gate_process)
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        self.assertEqual(build_folders.build_folder_state(gate_copy), "free")

    def test_other_commands_use_a_numbered_copy_without_a_queue_request(self) -> None:
        self.queue.hold_starts()
        program = "import json,os,sys; print(json.dumps({'phase':0,'cwd':os.getcwd(),'run':os.environ.get('BUILDLOG_RUN','')}),flush=True); sys.stdin.read(1)"
        # This test starts the real command line, so one test proves the launcher start with its pipes.
        process = self.start((sys.executable, "-c", program), real=True)
        started = self.next_step(process)
        checkout = Path(started["cwd"])
        self.assertEqual(checkout, self.copy_root / "origin/copy-order/1")
        self.assertEqual(build_folders.build_folder_state(checkout), "held")
        self.assertEqual(self.requests, [])
        self.finish(process)
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        self.assertIs(build_folders.folder_lease_fields(checkout)["released"], True)
        self.assertFalse((snapshot_folder(self.copy_root)).exists())
        self.assertEqual(self.requests, [])

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy waiter")
    def test_copy_wait_preserves_failure_and_stop_statuses(self) -> None:
        program = ("import json, os, sys; print(json.dumps({'cwd': os.getcwd()}), flush=True); "
                   "sys.stdin.read(1); raise SystemExit(23)")
        for signum, expected in ((None, 23), (signal.SIGINT, 130), (signal.SIGHUP, 129), (signal.SIGTERM, 143)):
            with self.subTest(signum=signum):
                # Start the launcher here so the live state check can trace its PID.
                process = subprocess.Popen(
                    [sys.executable, "-m", "scripts.copies.copies", "run", "--repo", str(self.source),
                     "--commit", "HEAD", "--", sys.executable, "-c", program],
                    cwd=CHECKOUT, env=dict(os.environ), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True)
                self.processes.append(process)
                checkout = Path(self.next_step(process)["cwd"])
                self.assertEqual(build_folders.build_folder_state(checkout), "held")
                owner = Path(f"/proc/{process.pid}")
                children = (owner / "task" / str(process.pid) / "children").read_text().split()
                self.assertEqual(len(children), 1, children)
                for pid in (str(process.pid), *children):
                    rollup = Path(f"/proc/{pid}/smaps_rollup").read_text()
                    pss = next(line for line in rollup.splitlines() if line.startswith("Pss:"))
                    kib = int(pss.split()[1])
                    print(f"copy wait PID {pid} Pss {kib} kB", flush=True)
                    self.assertLessEqual(kib, 2048, pss)
                if signum is not None:
                    process.send_signal(signum)
                else:
                    self.finish_step(process)
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, expected, output + errors)
                if signum == signal.SIGTERM:
                    self.assertIn("stopped by TERM", errors)
                self.assertIs(build_folders.folder_lease_fields(checkout)["released"], True)
                self.assertEqual(build_folders.build_folder_state(checkout), "free")
                self.assertFalse((snapshot_folder(self.copy_root)).exists())

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy waiter")
    def test_copy_killed_in_exec_gap_allows_the_next_run(self) -> None:
        gap = dedent("""\
            import os
            from scripts.copies import copies

            execvpe = os.execvpe
            def cut(file, args, environment):
                if file == 'bash' and args[1:3] == ('-s', '--'):
                    with open(environment['BASH_ENV'], 'wb') as bootstrap:
                        bootstrap.write(b'kill -KILL $$\\n')
                execvpe(file, args, environment)
            os.execvpe = cut
            raise SystemExit(copies.main())
            """)
        command = (sys.executable, "-c", "print('started', flush=True)")
        process = self.start(command, real=True, exec_gap=gap)
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, -signal.SIGKILL, output + errors)
        self.assertEqual(output, "")
        checkout = self.copy_root / "origin/copy-order/1"
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        self.assertIs(build_folders.folder_lease_fields(checkout)["released"], False)
        self.assertTrue((snapshot_folder(self.copy_root)).is_dir())
        next_run = self.start(command, real=True)
        output, errors = next_run.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(next_run.returncode, 0, output + errors)
        self.assertEqual(output, "started\n")
        self.assertIs(build_folders.folder_lease_fields(checkout)["released"], True)
        self.assertFalse((snapshot_folder(self.copy_root)).exists())

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux copy waiter")
    def test_copied_gate_keeps_its_assignment_owner_during_the_wait(self) -> None:
        gate = self.source / "scripts/production/gate.py"
        gate.parent.mkdir(parents=True)
        _ = gate.write_text(dedent("""\
            import os
            from pathlib import Path
            import sys

            sys.path.insert(0, os.environ['COPY_ORDER_CHECKOUT'])
            from scripts.build_queue.first_step import checked_gate_assignment

            with os.fdopen(int(os.environ['BUILDLOG_PREPARED_GATE_FD']), 'rb') as token:
                assert token.read(32) == f'{os.getpid()}\\n'.encode('ascii')
            file = Path(os.environ['BUILDLOG_PLACEMENT_FILE'])
            grant = checked_gate_assignment((sys.executable, *sys.argv), Path.cwd(), file, ('natedev',))
            assert grant.assignment.episode == os.environ['BUILDLOG_PLACEMENT_EPISODE']
            print(Path.cwd(), flush=True)
            """))
        _ = copies.git(self.source, "add", "scripts/production/gate.py")
        _ = copies.git(self.source, "commit", "-qm", "Add the fixture gate")
        # No caller names the gate's machines (L2602 part a): the fixture's configuration gives natedev.
        natedev_only = dedent("""\
            from unittest import mock
            from scripts.build_queue import first_step, placement
            from scripts.copies import copies

            _ = mock.patch.object(first_step, 'gate_targets', return_value=placement.GateTargets(('natedev',), ())).start()
            raise SystemExit(copies.main())
            """)
        process = self.start((sys.executable, "scripts/production/gate.py", "--tests-only"), real=True, exec_gap=natedev_only)
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        checkout = self.copy_root / "origin/copy-order/1"
        self.assertIn(str(checkout), output.splitlines())
        self.assertIs(build_folders.folder_lease_fields(checkout)["released"], True)
        self.assertFalse((snapshot_folder(self.copy_root)).exists())
        self.assertTrue(self.queue.callers_released())

    def test_snapshot_command_inherits_the_runner_session(self) -> None:
        keys = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")
        program = "import json, os\n" + f"print(json.dumps({{key: os.getenv(key, '') for key in {keys!r}}}))"
        with tempfile.TemporaryFile() as lock:
            descriptor = fcntl.fcntl(lock, fcntl.F_DUPFD_CLOEXEC, 200)
            self.addCleanup(os.close, descriptor)
            with build_folders.inherit_build_lock(descriptor):
                process = self.start((sys.executable, "-c", program))
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(output.strip(), json.dumps({key: self.build_sessions[key] for key in keys}))

    def test_admission_source_keeps_repository_identity_and_the_real_copy_pool(self) -> None:
        source = self.source
        linked = self.root / "linked-source"
        _ = copies.git(source, "worktree", "add", "--quiet", "--detach", str(linked), "HEAD")
        for origin in ("git@example.invalid:fixture/origin.git", "../origin.git", ""):
            if origin:
                _ = copies.git(source, "remote", "set-url", "origin", origin)
            else:
                _ = copies.git(source, "remote", "remove", "origin")
            for checkout in (source, linked):
                with self.subTest(origin=origin, checkout=checkout):
                    expected = repository.repository_key(str(checkout))
                    canonical = copies.copy_source(checkout)
                    with copies.requested_source(checkout, copies.CommittedSource("HEAD"), copies.NO_MERGE) as snapshot:
                        self.assertEqual(repository.repository_key(str(snapshot)), expected)
                        self.assertEqual(eligibility.repository_identity(snapshot), eligibility.repository_identity(checkout))
                        self.assertEqual(step_estimator.git_identity(["cargo", "check"], str(snapshot))[0],
                            step_estimator.git_identity(["cargo", "check"], str(checkout))[0])
                        self.assertEqual(treekey.tree_key(str(snapshot)), treekey.tree_key(str(checkout)))
                        self.assertEqual(copies.copy_source(snapshot), canonical)
                        if not origin:
                            with self.assertRaisesRegex(build_folders.InvalidFolderForm, "Git could not read the origin URL: .+"):
                                with copies.standing(self.owner, snapshot, copies.CommittedSource("HEAD")):
                                    self.fail("A numbered copy needs a Git origin.")
                        else:
                            with copies.standing(self.owner, snapshot, copies.CommittedSource("HEAD")) as tree:
                                self.assertEqual(tree, self.copy_root / "origin/copy-order/1")
                                self.assertEqual(build_copies.source_checkout(tree), canonical)
                    self.assertFalse(copies.ADMISSION_SOURCE_COPIES.get())


if __name__ == "__main__":
    _ = unittest.main()
