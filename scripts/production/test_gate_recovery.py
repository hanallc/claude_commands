"""Gate checkpoint contracts."""
from __future__ import annotations

from contextlib import ExitStack, suppress
from pathlib import Path
from textwrap import dedent
from typing import cast, final
from unittest import mock
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import build_folders, process_group
from scripts.lib.process_start import Gone, Started, Zombie, process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import gate
from scripts.production.gate_modules import GateRefused
from scripts.production.gate_test_support import MergeGateFixture, gate_suites, write_nightly_child_program


@final
class NightlyCheckoutTests(MergeGateFixture):
    def test_nightly_runs_the_fetched_copy_or_reports_a_start_failure(self) -> None:
        module = self.checkout / "scripts/production/nightly_fixture.py"
        self.write(module, 'RESULT = "result from the fetched commit"\n')
        script = self.checkout / "scripts/production/gate.py"
        fetched = dedent("""\
            import os
            from scripts.production.nightly_fixture import RESULT

            with os.fdopen(int(os.environ["CLAUDE_NIGHTLY_START_FD"]), "wb", buffering=0) as confirm:
                confirm.write(b"1")
            print(RESULT)
            raise SystemExit(7)
            """)
        old_parser = dedent("""\
            import argparse

            parser = argparse.ArgumentParser()
            parser.add_argument("--nightly", action="store_true")
            for name in ("repo", "merge-branch", "unit-branch", "checkpoint", "previous-checkpoint",
                         "unit", "phase", "body", "main-repo", "ssh", "production"):
                parser.add_argument(f"--{name}")
            parser.parse_args()
            """)
        shim = self.checkout / "scripts/lib/py"
        normal_shim = shim.read_text()
        preamble = dedent(f"""\
            from contextlib import contextmanager
            from scripts.copies import copies
            from scripts.production import nightly_run, showrunners

            showrunners.NOTIFIER_STATE_DIR = Path(os.environ["NOTIFIER_STATE_DIR"])
            showrunners.SHOWRUNNER_STATE_DIR = Path(os.environ["SHOWRUNNER_STATE_DIR"])
            standing = copies.standing
            tell = nightly_run.tell_not_run

            def observe_notice(branch, production, reason):
                print("Fixture notice reason:", reason)
                tell(branch, production, reason)

            @contextmanager
            def change_source_after_copy(*args, **kwargs):
                with standing(*args, **kwargs) as clone:
                    Path({str(module)!r}).write_text('RESULT = "result from the promoted source"\\n')
                    yield clone

            copies.standing = change_source_after_copy
            nightly_run.tell_not_run = observe_notice
            gate._sweep_nightly_build_folders = lambda: print("Fixture build folder sweep")
            """)
        cases = (
            ("started", 7, "result from the fetched commit"),
            ("permission", 1, "Permission denied"),
            ("shim", 127, "status 127 before it confirmed startup"),
            ("parser", 2, "status 2 before it confirmed startup"),
        )
        for stage, status, detail in cases:
            with self.subTest(stage=stage):
                self.write(script, old_parser if stage == "parser" else fetched)
                self.write(shim, "#!/bin/sh\nexit 127\n" if stage == "shim" else normal_shim)
                shim.chmod(0o644 if stage == "permission" else 0o755)
                _ = self.commit(self.checkout, "Set up the nightly child")
                _ = self.git(self.checkout, "push", "origin", "integration")
                result = self.run_gate("--nightly", own_process=True, preamble=preamble)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, status, output)
                self.assertIn(detail, output)
                if stage == "started":
                    self.assertNotIn("result from the promoted source", output)
                    self.assertNotIn("Nightly notice:", output)
                    self.assertNotIn("Fixture build folder sweep", output)
                else:
                    self.assertEqual(output.count("Nightly notice:"), 1, output)
                    self.assertEqual(output.count("Fixture build folder sweep"), 1, output)
                if stage == "parser":
                    self.assertIn("unrecognized arguments: --nightly-copy-commit", output)

    def test_nightly_child_refuses_a_different_head(self) -> None:
        write_nightly_child_program(self.checkout, dedent("""\
            from scripts.production import nightly_run

            gate._sweep_nightly_build_folders = lambda: print("Fixture build folder sweep")
            nightly_run.tell_not_run = lambda *args: print("Fixture child notice")
            raise SystemExit(gate.main())
            """))
        base = self.commit(self.checkout, "Add the nightly child fixture")
        self.write(self.checkout / "subject.txt", "fetched\n")
        checkpoint = self.commit(self.checkout, "Set the nightly checkpoint")
        _ = self.git(self.checkout, "push", "origin", "integration")
        preamble = dedent(f"""\
            from contextlib import contextmanager
            from scripts.copies import copies
            from scripts.production import nightly_run, showrunners

            showrunners.NOTIFIER_STATE_DIR = Path(os.environ["NOTIFIER_STATE_DIR"])
            showrunners.SHOWRUNNER_STATE_DIR = Path(os.environ["SHOWRUNNER_STATE_DIR"])
            standing = copies.standing
            tell = nightly_run.tell_not_run

            def observe_notice(branch, production, reason):
                print("Fixture notice reason:", reason)
                tell(branch, production, reason)

            @contextmanager
            def change_head_after_copy(*args, **kwargs):
                with standing(*args, **kwargs) as clone:
                    gate.checked_git(clone, "reset", "--hard", {base!r})
                    yield clone

            copies.standing = change_head_after_copy
            nightly_run.tell_not_run = observe_notice
            gate._sweep_nightly_build_folders = lambda: print("Fixture build folder sweep")
            """)
        result = self.run_gate("--nightly", "--checkout", str(self.unit), own_process=True, preamble=preamble)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(f"Nightly checkout HEAD is {base}, expected {checkpoint}", output)
        self.assertEqual(output.count("Nightly notice:"), 1, output)
        self.assertIn("status 1 before it confirmed startup", output)
        self.assertNotIn("Fixture child notice", output)
        self.assertEqual(output.count("Fixture build folder sweep"), 1, output)
        self.assertEqual(self.module_events(), [])


@final
class GateRecoveryTests(MergeGateFixture):
    def test_recovery_skips_record_removed_during_owner_check(self) -> None:
        directory = self.root / "recovery"
        directory.mkdir()
        pool = self.root / "tokens"
        os.mkfifo(pool)
        descriptor = os.open(pool, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, descriptor)
        status = os.fstat(descriptor)
        token = gate.HeldGateToken(str(pool), status.st_dev, status.st_ino, b"t".hex())
        recovery = gate.GateRecovery(directory / "owner.json", str(self.checkout), 5_000_001, "owner",
                                     tokens=[token])
        recovery.save()

        def finish_owner(_pid: int) -> Gone:
            _ = os.write(descriptor, b"t")
            recovery.finish()
            return Gone()

        with (mock.patch.object(gate, "process_start", side_effect=finish_owner) as read_start,
              mock.patch.dict(os.environ, self.environment)):
            gate.recover_gate_directory(directory, own_directory=directory)

        read_start.assert_called_once_with(recovery.pid)
        self.assertFalse(recovery.path.exists())
        self.assertEqual(os.read(descriptor, 2), b"t")

    @gate_suites("hooks", "lib")
    def test_tests_only_sigterm_at_job_loop_back_jumps(self) -> None:
        lifeline = self.state / "held-module-lifeline"
        self.enterContext(process_group.fixture_process_lifeline(lifeline))
        runner = self.bin / "held-module"
        self.write(runner, f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(lifeline)!r}).read_bytes()\n")
        runner.chmod(0o700)
        environment = {**self.environment, "GATE_PYTHON": str(runner)}
        with mock.patch.dict(os.environ, environment):
            records = gate.gate_run_directory(self.checkout)

        for sig, has_pending in ((signal.SIGTERM, False), (signal.SIGTERM, True), (signal.SIGHUP, False)):
            with self.subTest(sig=sig, has_pending=has_pending):
                folder_file = self.state / "signal-gate-folder"
                folder_file.unlink(missing_ok=True)
                preamble = dedent(f'''\
                    import dis
                    import inspect

                    run_suites = gate.run_suites
                    stop_jobs = gate.stop_gate_jobs
                    loop = gate._run_suites
                    lines, first = inspect.getsourcelines(loop)
                    line = first + next(i for i, text in enumerate(lines) if text.strip() == "while pending or running:")
                    jumps = [i.offset for i in dis.get_instructions(loop)
                             if i.positions.lineno == line and "JUMP" in i.opname
                             and isinstance(i.argval, int) and i.argval < i.offset]
                    assert 1 <= len(jumps) <= 2, jumps
                    target = jumps[0] if {has_pending} else jumps[-1]

                    def run_one_job_at_a_time(*args, **options):
                        return run_suites(*args, max_running_jobs=1, **options)

                    def report_stop(jobs):
                        print(f"stop_gate_jobs ran with {{len(jobs)}} job", flush=True)
                        stop_jobs(jobs)

                    def trace(frame, event, _argument):
                        if frame.f_code is not loop.__code__:
                            return None
                        frame.f_trace_opcodes = True
                        if event == "opcode" and frame.f_lasti == target and frame.f_locals["running"]:
                            assert bool(frame.f_locals["pending"]) == {has_pending}
                            Path({str(folder_file)!r}).write_text(str(frame.f_locals["temporary"]))
                            sys.settrace(None)
                            print(f"{sig.name} at loop back jump {{target}}", flush=True)
                            signal.raise_signal(signal.{sig.name})
                        return trace

                    gate.run_suites = run_one_job_at_a_time
                    gate.stop_gate_jobs = report_stop
                    sys.settrace(trace)
                ''')
                command = [*self.gate_command(preamble=preamble), "--tests-only", "--repo", str(self.checkout),
                           "--module", "hooks/test_first.py"]
                if has_pending:
                    command.extend(("--module", "lib/test_first.py"))
                with subprocess.Popen(command, cwd=self.root, env=environment, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                    try:
                        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    finally:
                        if process.poll() is None:
                            process.kill()
                            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertIn(f"{sig.name} at loop back jump", output, output + errors)
                self.assertEqual(process.returncode, -sig, output + errors)
                if sig is signal.SIGHUP:
                    self.assertNotIn("stop_gate_jobs ran", output, output + errors)
                    continue
                self.assertIn("stop_gate_jobs ran with 1 job", output, output + errors)
                self.assertEqual(list(records.glob(f"{process.pid}-*.json")), [])
                self.assertFalse(Path(folder_file.read_text()).exists(), output + errors)

    def test_tests_only_sigterm_closes_the_active_record(self) -> None:
        self.write(self.state / "hold-module", "hold")
        ready = self.state / "module-held"
        with mock.patch.dict(os.environ, self.environment):
            records = gate.gate_run_directory(self.checkout)
        member_file = self.state / "child-pid"
        confirming = self.state / "confirming-member"
        confirmed = self.state / "member-ended"
        cases = ("normal", "leader wait")
        if sys.platform == "linux":
            cases += ("live member", "live thread")
        cases += ("log collection",)
        for case in cases:
            with self.subTest(case=case):
                ready.unlink(missing_ok=True)
                confirming.unlink(missing_ok=True)
                confirmed.unlink(missing_ok=True)
                (self.state / "stop-steps").unlink(missing_ok=True)
                environment = self.environment
                preamble = ""
                if case == "leader wait":
                    preamble = dedent('''\
                        from dataclasses import replace
                        import resource

                        state = Path(os.environ["GATE_TEST_STATE"])
                        wait4 = os.wait4
                        send = gate.signal_gate_group
                        reap = gate.reap_stopped_gate_jobs
                        config = gate.admission_records.read_memory_config()
                        leader = None

                        def stop_group(group, number):
                            global leader
                            if number == signal.SIGTERM:
                                leader = group
                                (state / "stalled-leader").write_text(str(group))
                            send(group, number)

                        def wait_for_leader(pid, options):
                            if pid != leader:
                                return wait4(pid, options)
                            assert options == os.WNOHANG
                            return 0, 0, resource.getrusage(resource.RUSAGE_CHILDREN)

                        def reap_with_stalled_leader(jobs):
                            try:
                                reap(jobs)
                            except gate.GateRefused as error:
                                (state / "stalled-leader-refusal").write_text(str(error))
                                raise

                        gate.os.wait4 = wait_for_leader
                        gate.signal_gate_group = stop_group
                        gate.reap_stopped_gate_jobs = reap_with_stalled_leader
                        gate.admission_records.read_memory_config = lambda **options: replace(config, program_stop_seconds=0.1)
                    ''')
                elif case in ("live member", "live thread"):
                    # The normal module supervisor reaps the child before the leader exits.
                    runner = self.bin / "module-with-live-member"
                    self.write(runner, f"#!{sys.executable}\n" + dedent(f'''\
                        import ctypes
                        import os
                        from pathlib import Path
                        import signal
                        import threading
                        import time

                        def announce_member():
                            state = Path(os.environ["GATE_TEST_STATE"])
                            (state / "child-pid").write_text(str(os.getpid()))
                            staging = state / "module-held.tmp"
                            staging.write_text(str(os.getpgrp()))
                            staging.replace(state / "module-held")

                        if os.fork() == 0:
                            signal.signal(signal.SIGTERM, signal.SIG_IGN)
                            signal.alarm({TEST_HANG_GUARD_SECS})
                            if {case == "live thread"}:
                                def run_thread():
                                    stat = Path("/proc/self/stat")
                                    while stat.read_bytes().rsplit(b")", 1)[1].split()[0] != b"Z":
                                        time.sleep(0.01)
                                    announce_member()
                                    signal.pause()

                                threading.Thread(target=run_thread).start()
                                ctypes.CDLL(None).pthread_exit(None)
                            announce_member()
                        signal.alarm({TEST_HANG_GUARD_SECS})
                        signal.pause()
                    '''))
                    runner.chmod(0o700)
                    environment = {**environment, "GATE_PYTHON": str(runner)}
                    preamble = dedent('''\
                        from scripts.direct.wait_for_test_state import wait_until
                        state = Path(os.environ["GATE_TEST_STATE"])
                        send = gate.process_group.send_process_group
                        open_pidfd = os.pidfd_open

                        def send_group(group, number):
                            if number != signal.SIGKILL or group != int((state / "module-held").read_text()):
                                send(group, number)

                        def open_member(pid):
                            descriptor = open_pidfd(pid)
                            if pid == int((state / "child-pid").read_text()):
                                (state / "confirming-member").touch()
                                wait_until(lambda: (state / "member-ended").exists(), state)
                            return descriptor

                        gate.process_group.send_process_group = send_group
                        gate.os.pidfd_open = open_member
                        confirm = gate.confirm_gate_groups_stopped
                        stop = gate.stop_gate_jobs

                        def note(line):
                            with (state / "stop-steps").open("a") as steps:
                                steps.write(line + "\\n")

                        def member_state():
                            try:
                                fields = (Path("/proc") / (state / "child-pid").read_text() / "stat").read_bytes()
                                return fields.rsplit(b")", 1)[1].split()[:3]
                            except OSError as error:
                                return repr(error)

                        def stop_jobs(jobs):
                            note(f"stop_gate_jobs {[job.process.pid for job in jobs]}")
                            stop(jobs)

                        def confirm_groups(groups, **options):
                            for group in groups:
                                try:
                                    send(group, 0)
                                    found = "alive"
                                except OSError as error:
                                    found = repr(error)
                                note(f"confirm group {group}: killpg 0 {found}; member {member_state()}")
                            confirm(groups, **options)
                            note("confirm returned")

                        gate.stop_gate_jobs = stop_jobs
                        gate.confirm_gate_groups_stopped = confirm_groups
                    ''')
                elif case == "log collection":
                    (self.state / "hold-module").unlink()
                    preamble = dedent('''\
                        finish_job = gate.finish_gate_job
                        read_text = Path.read_text
                        stop_jobs = gate.stop_gate_jobs
                        signal_group = gate.signal_gate_group
                        retired_group = None

                        def interrupt_log_read(path, *args, **options):
                            global retired_group
                            caller = sys._getframe(1)
                            if caller.f_code is finish_job.__code__:
                                job = caller.f_locals["job"]
                                if path == job.log:
                                    assert job.process.returncode == 0
                                    retired_group = job.process.pid
                                    print("SIGTERM during log collection", flush=True)
                                    signal.raise_signal(signal.SIGTERM)
                            return read_text(path, *args, **options)

                        def report_cleanup(jobs):
                            print(f"Cleanup groups: {[job.process.pid for job in jobs]}", flush=True)
                            stop_jobs(jobs)

                        def report_signal(group, number):
                            if group == retired_group:
                                print(f"Cleanup tried to send {number.name} to retired group {group}", flush=True)
                                return
                            signal_group(group, number)

                        Path.read_text = interrupt_log_read
                        gate.stop_gate_jobs = report_cleanup
                        gate.signal_gate_group = report_signal
                    ''')
                command = [*self.gate_command(preamble=preamble), "--tests-only", "--repo", str(self.checkout),
                           "--module", "hooks/test_first.py"]
                with subprocess.Popen(command, cwd=self.root, env=environment, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                    member_fd = -1
                    try:
                        if case != "log collection":
                            wait_until(lambda: ready.exists() or process.poll() is not None, self.state, processes=(process,))
                            self.assertTrue(ready.is_file())
                            self.assertEqual(len(list(records.glob(f"{process.pid}-*.json"))), 1)
                        if case in ("live member", "live thread"):
                            member = int(member_file.read_text())
                            leader = int(ready.read_text())
                            member_fd = os.pidfd_open(member)
                            self.assertEqual(os.getpgid(member), leader)
                            process.send_signal(signal.SIGTERM)
                            wait_until(lambda: confirming.exists() or process.poll() is not None,
                                       self.state, processes=(process,))
                            if not confirming.is_file():
                                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                                steps = self.state / "stop-steps"
                                seen = steps.read_text() if steps.exists() else "no stop step ran\n"
                                self.fail(f"The gate exited before checking the member.\n{seen}{output}{errors}")
                            self.assertIsInstance(process_start(leader), Gone)
                            if case == "live thread":
                                self.assertIsInstance(process_start(member), Zombie)
                                self.assertEqual(select.select([member_fd], [], [], 0)[0], [])
                            else:
                                self.assertIsInstance(process_start(member), Started)
                            path, = records.glob(f"{process.pid}-*.json")
                            saved = cast(dict[str, object], json.loads(path.read_text()))
                            self.assertIn(str(leader), cast(dict[str, str], saved["groups"]))
                            signal.pidfd_send_signal(member_fd, signal.SIGKILL)
                            self.assertTrue(select.select([member_fd], [], [], TEST_HANG_GUARD_SECS)[0])
                            confirmed.touch()
                        elif case != "log collection":
                            process.send_signal(signal.SIGTERM)
                        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(process.returncode, -signal.SIGTERM, output + errors)
                        if case == "leader wait":
                            leader = (self.state / "stalled-leader").read_text()
                            self.assertIn("module leaders did not stop", (self.state / "stalled-leader-refusal").read_text())
                            path, = records.glob(f"{process.pid}-*.json")
                            saved = cast(dict[str, object], json.loads(path.read_text()))
                            self.assertIn(leader, cast(dict[str, str], saved["groups"]))
                            path.unlink()
                        else:
                            self.assertEqual(list(records.glob(f"{process.pid}-*.json")), [])
                        if case == "log collection":
                            self.assertIn("SIGTERM during log collection", output, output + errors)
                            self.assertIn("Cleanup groups: []", output, output + errors)
                            self.assertNotIn("to retired group", output, output + errors)
                    finally:
                        if member_fd >= 0:
                            with suppress(ProcessLookupError):
                                signal.pidfd_send_signal(member_fd, signal.SIGKILL)
                            os.close(member_fd)
                        if process.poll() is None:
                            process.kill()
                            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_recovery_reports_every_refusal_in_its_own_directory(self) -> None:
        directory = self.root / "recovery"
        directory.mkdir()
        unreadable = GateRefused("cannot recover gate 5000001: start is unreadable")
        rollback = gate.RollbackRecoveryRefused("gate recovery kept the rollback record")
        refusals = {directory / "a.json": unreadable, directory / "b.json": rollback}
        for path in refusals:
            self.write(path, "{}")

        def refuse(path: Path) -> None:
            raise refusals[path]

        with (mock.patch.object(gate, "recover_gate_record", side_effect=refuse) as recover,
              self.assertRaises(GateRefused) as refused):
            gate.recover_gate_directory(directory, own_directory=directory)
        self.assertEqual(recover.call_count, 2)
        self.assertIs(type(refused.exception), GateRefused)
        self.assertEqual(str(refused.exception), f"{unreadable}\n{rollback}")

    def test_tests_only_recovers_unfinished_record_and_keeps_finished_record(self) -> None:
        with mock.patch.dict(os.environ, self.environment):
            directory = gate.gate_run_directory(self.checkout)
        directory.mkdir(parents=True)
        unfinished = gate.GateRecovery(directory / "unfinished.json", str(self.checkout), 5_000_001, "dead-owner")
        unfinished.save()
        folder = self.root / "retained"
        canary = folder / "canary"
        self.write(canary, "fixture data")
        finished = gate.GateRecovery(directory / "finished.json", str(self.checkout), 5_000_002, "dead-owner",
                                     folders=[str(folder)], finished=True)
        finished.save()
        saved = finished.path.read_text()

        result = self.run_gate("--tests-only", "--module", "hooks/test_first.py")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(directory.glob("*.json")), [finished.path])
        self.assertEqual(finished.path.read_text(), saved)
        self.assertEqual(canary.read_text(), "fixture data")
        self.assertNotIn(str(folder), result.stderr)


class LiveConfigTripwireTests(unittest.TestCase):
    def test_live_config_violation_uses_the_nonrerunnable_tripwire(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folders = self.enterContext(ExitStack())
        spec = build_folders.BuildFolderSpec(kind="tool", parent=root, purpose="job", suffix_length=0)
        job_root = folders.enter_context(build_folders.temporary_build_folder(spec))
        marker = job_root / "live-config-writes"
        _ = marker.write_text("/fixture/config/console.conf\n")
        log = job_root / "output.log"
        process = cast(subprocess.Popen[str], mock.Mock(spec=subprocess.Popen))
        job = gate.RunningGateJob("hooks", Path("test_fixture.py"), process, time.monotonic(),
                                  time.time(), log.open("w+"), log, "test_fixture.py", folder_cleanup=folders)
        self.addCleanup(job.output.close)
        with mock.patch.object(gate, "kill_job_group"):
            result = gate.finish_gate_job(job, 0)
        self.assertTrue(result.tripwire_tripped)
        self.assertEqual(result.returncode, 1)
        self.assertIn("a test attempted to write live configuration at /fixture/config/console.conf", result.output)
        self.assertFalse(job_root.exists())


if __name__ == "__main__":
    _ = unittest.main()
