"""The scoped cargo route holds its queue place in Bash, not Python (List 2710)."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr
import io
import os
from pathlib import Path
import pty
import shlex
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from typing import cast, final
from unittest import mock

from scripts.build_queue import admission_client as client, admission_protocol as wire
from scripts.build_queue import queue_place as queue, step_estimator
from scripts.lib import build_folders
from scripts.lib.process_group import open_descendant_pidfd
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.waiter_memory_test_support import assert_waiter_memory, child_named, sampled
from scripts.lint.memory_test_support import admission_configuration_fixture

GRANT = wire.Admitted("reservation-1", 1 << 30, "fallback", "/nonexistent/max", "/nonexistent/wave", {})


@contextmanager
def terminal_stdin() -> Generator[None]:
    """A pty on fd 0 for the test, and the old fd 0 back at the end."""
    main, terminal = pty.openpty()
    saved = os.dup(0)
    _ = os.dup2(terminal, 0)
    try:
        yield
    finally:
        _ = os.dup2(saved, 0)
        for descriptor in (saved, main, terminal):
            os.close(descriptor)


@final
class ShellPlace:
    """A place folder with the state that QueuePlace.wait_in_shell writes, and a stand-in end program."""

    def __init__(self, root: Path, program: str) -> None:
        self.root = root
        self.folder = root / "place"
        self.folder.mkdir()
        scope = root / "scope"
        scope.mkdir()
        _ = (scope / "memory.stat").write_text("anon 3000\nshmem 72\n")
        _ = (self.folder / "program.cgroup").write_text(f"{scope}\n")
        self.record = root / "record.json"
        self.end = root / "end.txt"
        self.end_script = root / "end.sh"
        # The holder runs: PYTHON QUEUE_PLACE --shell-wait-end FOLDER CHILD KIND VALUE. Here PYTHON is /bin/sh.
        _ = self.end_script.write_text(f'shift; printf "%s\\n" "$*" > {shlex.quote(str(self.end))}; exit 7\n')
        program = program.replace("RECORD", shlex.quote(str(self.record)))
        lines = [f"command=(sh -c {shlex.quote(program)})", f"record={self.record}",
                 f"sidecar={self.folder / 'program.cgroup'}", f"peak_file={root / 'program.max'}",
                 f"wave_file={root / 'program.wave'}", "sample_seconds=0.05", "stop_seconds=1", "wave_seconds=60"]
        _ = (self.folder / queue.SHELL_WAIT_STATE).write_text("\n".join(lines) + "\n")

    def start(self) -> subprocess.Popen[bytes]:
        environment = {**os.environ, "BASH_ENV": str(queue.SHELL_WAIT_SCRIPT),
                       queue.SHELL_WAIT_FOLDER: str(self.folder), queue.SHELL_WAIT_PYTHON: "/bin/sh"}
        return subprocess.Popen(["bash", "-s", "--", str(self.end_script), "--", "cargo", "build"],
                                env=environment, stdin=subprocess.DEVNULL)

    def ending(self) -> list[str]:
        """The KIND and VALUE words that the holder gave its end program."""
        return self.end.read_text().split()[2:]


@unittest.skipUnless(sys.platform == "linux", "requires Linux memory accounting")
class ShellWaitTests(unittest.TestCase):
    def test_the_holder_waits_for_the_program_and_ends_with_its_status(self) -> None:
        with TemporaryDirectory() as folder:
            place = ShellPlace(Path(folder), "touch RECORD; sleep 0.3; exit 3")
            with place.start() as holder:
                self.assertEqual(holder.wait(timeout=TEST_HANG_GUARD_SECS), 7)
            self.assertEqual(place.ending(), ["status", "3"])
            self.assertEqual((Path(folder) / "program.max").read_text(), "3072\n")
            self.assertEqual((Path(folder) / "program.wave").read_text().split()[0], "3072")

    def test_a_program_that_ends_before_its_record_is_unstarted(self) -> None:
        with TemporaryDirectory() as folder:
            place = ShellPlace(Path(folder), "exit 4")
            with place.start() as holder:
                _ = holder.wait(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(place.ending(), ["unstarted", "4"])

    def test_a_stop_signal_ends_the_wait_with_the_signal_name(self) -> None:
        with TemporaryDirectory() as folder:
            # The program ends by itself soon after the stop; --shell-wait-end stops a real scope.
            place = ShellPlace(Path(folder), "touch RECORD; exec sleep 1")
            with place.start() as holder:
                deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                while not place.record.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                holder.send_signal(signal.SIGTERM)
                _ = holder.wait(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(place.ending(), ["stopped", "TERM"])

    def test_a_stop_ends_the_wait_for_a_program_that_does_not_publish(self) -> None:
        with TemporaryDirectory() as folder:
            started = Path(folder) / "started"
            pid = shlex.quote(str(started))
            place = ShellPlace(Path(folder), f"echo $$ > {pid}.tmp; mv {pid}.tmp {pid}; exec sleep {TEST_HANG_GUARD_SECS}")
            with place.start() as holder:
                deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                program = open_descendant_pidfd(int(started.read_text()))
                try:
                    holder.send_signal(signal.SIGTERM)
                    _ = holder.wait(timeout=TEST_HANG_GUARD_SECS)
                finally:
                    # The stand-in end program does not stop the program.
                    signal.pidfd_send_signal(program, signal.SIGKILL)
                    os.close(program)
            self.assertEqual(place.ending(), ["stopped", "TERM"])

    def test_the_holder_and_its_sampler_keep_to_the_wait_memory_limit(self) -> None:
        with TemporaryDirectory() as folder:
            place = ShellPlace(Path(folder), "touch RECORD; sleep 1; exit 0")
            with place.start() as holder:
                deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                while not place.record.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.2)
                sampler = child_named(holder.pid, "bash")
                with sampled(holder.pid) as holder_peak, sampled(sampler) as sampler_peak:
                    time.sleep(0.5)
                _ = holder.wait(timeout=TEST_HANG_GUARD_SECS)
            assert_waiter_memory(self, holder_peak, "Queue place holder")
            assert_waiter_memory(self, sampler_peak, "Queue place sampler")


class WaitInShellTests(unittest.TestCase):
    def place(self, root: Path) -> queue.QueuePlace:
        return queue.QueuePlace(root / "program", root / "program.cgroup", configuration=admission_configuration_fixture(),
                                reservation=queue.HeldReservation(GRANT))

    def test_a_scoped_cargo_place_replaces_the_holder_with_the_shell_wait(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            prefix = ["systemd-run", "--scope", "--"]
            with (mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1"}),
                  mock.patch.object(queue, "probe_scope_prefix", return_value=prefix),
                  mock.patch.object(queue, "program_starts", return_value=root / "starts"),
                  mock.patch("signal.signal", return_value=signal.SIG_DFL),
                  mock.patch.object(os, "execvpe", side_effect=SystemExit(0)) as execvpe,
                  self.assertRaises(SystemExit)):
                self.place(root).wait_in_shell(["cargo", "build"], ())
            program, arguments, environment = cast(tuple[str, list[str], dict[str, str]], execvpe.call_args.args)
            self.assertEqual(program, "bash")
            self.assertEqual(arguments, ["bash", "-s", "--", str(Path(queue.__file__).resolve()), "--", "cargo", "build"])
            self.assertEqual(environment["BASH_ENV"], str(queue.SHELL_WAIT_SCRIPT))
            self.assertEqual(environment[queue.SHELL_WAIT_FOLDER], str(root))
            state = (root / queue.SHELL_WAIT_STATE).read_text()
            command = shlex.split(state.splitlines()[0].removeprefix("command=(").removesuffix(")"))
            self.assertEqual(command[:2], ["setsid", "env"])
            self.assertTrue(command[2].startswith(f"{client.RESERVED_STEP_ENV}=reservation-1\t{os.getpid()}\t"))
            self.assertEqual(command[3:6], prefix)
            self.assertEqual(command[-2:], ["cargo", "build"])
            self.assertEqual(wire.parse_reply((root / queue.SHELL_WAIT_GRANT).read_text()), GRANT)

    def test_bash_gets_no_terminal_stdin_so_it_reads_the_wait_file(self) -> None:
        # bash -s with a terminal on stdin and stderr is interactive and skips BASH_ENV (List 5800).
        stdin: list[bool] = []

        def exec_bash(*_: object) -> None:
            stdin.append(os.isatty(0))
            raise SystemExit(0)

        with TemporaryDirectory() as folder, terminal_stdin():
            root = Path(folder)
            with (mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1"}),
                  mock.patch.object(queue, "probe_scope_prefix", return_value=["systemd-run", "--scope", "--"]),
                  mock.patch.object(queue, "program_starts", return_value=root / "starts"),
                  mock.patch("signal.signal", return_value=signal.SIG_DFL),
                  mock.patch.object(os, "execvpe", side_effect=exec_bash),
                  self.assertRaises(SystemExit)):
                self.place(root).wait_in_shell(["cargo", "build"], ())
        self.assertEqual(stdin, [False])

    def test_a_failed_bash_start_gives_back_the_terminal_stdin(self) -> None:
        with terminal_stdin(), mock.patch.object(os, "execvpe", side_effect=OSError("no bash")):
            with self.assertRaises(OSError):
                queue.exec_bash_wait(["cargo", "build"], {})
            self.assertTrue(os.isatty(0))

    def test_an_unscoped_place_stays_in_python(self) -> None:
        with TemporaryDirectory() as folder, \
             mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}), \
             mock.patch.object(os, "execvpe", side_effect=AssertionError("the holder left Python")):
            self.place(Path(folder)).wait_in_shell(["cargo", "build"], ())

    def test_the_end_stops_the_scope_releases_with_the_status_and_removes_the_folder(self) -> None:
        cases = ((["status", "3"], 3), (["stopped", "TERM"], 143), (["unstarted", "4"], 1))
        for words, status in cases:
            with self.subTest(words=words), TemporaryDirectory() as folder:
                place = Path(folder) / "place"
                place.mkdir()
                scope, record = Path(folder) / "scope", Path(folder) / "record.json"
                _ = record.write_text("{}")
                _ = (place / "program.cgroup").write_text(f"{scope}\n")
                _ = (place / queue.SHELL_WAIT_STATE).write_text(
                    f"record={record}\nsidecar={place / 'program.cgroup'}\n")
                _ = (place / queue.SHELL_WAIT_GRANT).write_text(wire.encode_reply(GRANT))
                with (mock.patch.object(queue, "stop_scope") as stop,
                      mock.patch.object(step_estimator, "memory_config",
                                        return_value=admission_configuration_fixture()),
                      mock.patch.object(queue, "release_place", return_value=wire.Ok()) as release,
                      mock.patch.object(build_folders, "remove_build_folder", return_value=True) as remove,
                      redirect_stderr(io.StringIO())):
                    self.assertEqual(queue.main([queue.SHELL_WAIT_END, str(place), "0", *words]), status)
                self.assertEqual(stop.call_args.args[0], scope)
                release.assert_called_once_with("reservation-1", status, GRANT.cleanup_timing)
                remove.assert_called_once_with(place)
                self.assertFalse(record.exists())


if __name__ == "__main__":
    _ = unittest.main()
