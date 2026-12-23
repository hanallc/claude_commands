#!/usr/bin/env python3
"""mac_wake.py: one watcher sends a queued Mac pull as soon as the Mac answers."""
from __future__ import annotations

import fcntl
import io
import os
import platform
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from typing import override
from unittest import mock

from scripts.lib import mac_wake, main_publish, process_stop

_UNIT_START_SECONDS = 30


def _done(code: int) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["ssh"], code, "", "")


class MacWakeTests(unittest.TestCase):
    root: Path = Path()
    launched: list[list[str]] = []
    launch_result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess([], 0, "", "")

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(chdir(self.root))
        environment = {key: value for key, value in os.environ.items()
                       if key not in ("MAC_WAKE_PROGRAM", "ZONE_SSH")}
        environment["ZONE_STATE"] = str(self.root / "zone")
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))
        _ = self.enterContext(mock.patch.object(platform, "system", return_value="Linux"))
        self.launched = []
        self.launch_result = _done(0)

        def launch(arguments: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            self.launched.append(arguments)
            return self.launch_result

        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=launch))

    def queue_pull(self) -> None:
        main_publish.queue_pull_only("tune: accounts.conf", "ssh: connect to host mac port 22: No route to host")

    def test_start_runs_one_watcher_when_a_pull_waits(self) -> None:
        self.queue_pull()
        os.environ["MAC_WAKE_PROGRAM"] = str(self.root / "watcher.py")
        self.assertEqual(mac_wake.start(), ["mac: a watcher sends the waiting pull as soon as the Mac answers"])
        [command] = self.launched
        self.assertEqual(command[:3], ["systemd-run", "--user", "--collect"])
        self.assertIn(f"--working-directory={self.root / 'zone'}", command)
        self.assertIn(f"--setenv=ZONE_STATE={self.root / 'zone'}", command)
        self.assertEqual(command[command.index("--") + 2:], [str(self.root / "watcher.py"), "watch"])

    def test_start_reports_a_watcher_that_did_not_start(self) -> None:
        self.queue_pull()
        os.environ["MAC_WAKE_PROGRAM"] = str(self.root / "watcher.py")
        self.launch_result = subprocess.CompletedProcess([], 1, "", "Failed to connect to user scope bus\n")
        self.assertEqual(mac_wake.start(), [
            "mac: the watcher for the waiting pull did not start: Failed to connect to user scope bus"])
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError(2, "No such file", "systemd-run")):
            [line] = mac_wake.start()
        self.assertIn("did not start", line)

    def test_start_runs_the_installed_watcher_for_the_live_queue(self) -> None:
        home = self.root / "home"
        os.environ["ZONE_STATE"] = str(home / ".local/state/zone")
        self.queue_pull()
        with mock.patch.object(mac_wake, "_home", return_value=home):
            self.assertEqual(mac_wake.start(), ["mac: a watcher sends the waiting pull as soon as the Mac answers"])
        self.assertEqual([command[command.index("--") + 2:] for command in self.launched],
                         [[str(home / ".claude/scripts/lib/mac_wake.py"), "watch"]])

    def test_start_runs_no_watcher_when_nothing_waits(self) -> None:
        os.environ["MAC_WAKE_PROGRAM"] = str(self.root / "watcher.py")
        self.assertEqual(mac_wake.start(), [])
        self.assertEqual(self.launched, [])

    def test_start_runs_no_watcher_for_a_fixture_queue(self) -> None:
        self.queue_pull()
        self.assertEqual(mac_wake.start(), [])
        self.assertEqual(self.launched, [])

    def test_start_runs_no_watcher_while_one_holds_the_lock(self) -> None:
        self.queue_pull()
        os.environ["MAC_WAKE_PROGRAM"] = str(self.root / "watcher.py")
        with mac_wake.lock_path().open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(mac_wake.start(), [])
        self.assertEqual(self.launched, [])

    def test_the_mac_answers_only_when_the_probe_exits_zero(self) -> None:
        for result, expected in ((_done(0), True), (_done(255), False), ("timed out after 5 seconds", False)):
            with self.subTest(result=result), mock.patch.object(main_publish, "ssh", return_value=result) as probe:
                self.assertEqual(mac_wake._answers(), expected)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(probe.call_args.args, ("true",))
                self.assertEqual(probe.call_args.kwargs["time_limit"], main_publish.CommandTimeLimit(5))

    def test_watch_drains_when_the_mac_answers_after_it_slept(self) -> None:
        self.queue_pull()

        def drain(arguments: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            main_publish.queue_path().unlink()
            return subprocess.CompletedProcess(arguments, 0, "mac: pulled\n", "")

        with mock.patch.object(mac_wake, "_answers", side_effect=[False, True]) as probe, \
                mock.patch.object(subprocess, "run", side_effect=drain) as run, \
                mock.patch.object(time, "sleep") as pause, redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(mac_wake.watch(), 0)
        self.assertEqual(shown.getvalue(), "mac: pulled\n")
        self.assertEqual(probe.call_count, 2)
        pause.assert_called_once_with(10)
        self.assertEqual(run.call_args.args[0][1:], [str(mac_wake.ZONE_SCRIPT), "drain"])

    def test_watch_probes_again_when_the_drain_leaves_a_pull(self) -> None:
        self.queue_pull()
        drained = [subprocess.CompletedProcess(["drain"], 1, "", ""),
                   subprocess.CompletedProcess(["drain"], 0, "", "")]

        def drain(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
            if len(drained) == 1:
                main_publish.queue_path().unlink()
            return drained.pop(0)

        with mock.patch.object(mac_wake, "_answers", return_value=True), \
                mock.patch.object(subprocess, "run", side_effect=drain) as run, \
                mock.patch.object(time, "sleep") as pause:
            self.assertEqual(mac_wake.watch(), 0)
        self.assertEqual(run.call_count, 2)
        pause.assert_called_once_with(10)

    def test_watch_leaves_the_caller_folder_for_the_lock_folder(self) -> None:
        self.assertEqual(mac_wake.watch(), 0)
        self.assertEqual(Path.cwd(), mac_wake.lock_path().parent.resolve())

    def test_watch_stops_and_frees_the_lock_when_zone_py_is_gone(self) -> None:
        self.queue_pull()
        with mock.patch.object(mac_wake, "ZONE_SCRIPT", self.root / "gone/zone.py"), \
                mock.patch.object(mac_wake, "_answers") as probe:
            self.assertEqual(mac_wake.watch(), 1)
        probe.assert_not_called()
        with mac_wake.lock_path().open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_second_watcher_exits_while_the_first_holds_the_lock(self) -> None:
        self.queue_pull()
        with mac_wake.lock_path().open("a") as held, mock.patch.object(mac_wake, "_answers") as probe:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(mac_wake.watch(), 0)
        probe.assert_not_called()


@unittest.skipUnless(sys.platform == "linux", "The watcher runs on Linux.")
class WatcherUnitTests(unittest.TestCase):
    def test_the_watcher_lives_after_its_starting_service_ends(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        watcher = root / "watcher.py"
        listener = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        port = listener.getsockname()[1]  # pyright: ignore[reportAny]
        listener.settimeout(_UNIT_START_SECONDS)
        _ = watcher.write_text(
            "import socket\nconnection = socket.create_connection(('127.0.0.1', "
            + f"{port}))\nconnection.sendall(connection.recv(5))\n")
        zone = {"ZONE_STATE": str(root / "zone"), "MAC_WAKE_PROGRAM": str(watcher)}
        with mock.patch.dict(os.environ, zone):
            main_publish.queue_pull_only("tune: accounts.conf", "No route to host")
        service = subprocess.run(
            ["systemd-run", "--user", "--wait", "--pipe", "--collect", "--quiet", "--property=Type=oneshot",
             f"--working-directory={Path(__file__).resolve().parents[2]}",
             f"--setenv=PATH={os.environ['PATH']}", *(f"--setenv={name}={value}" for name, value in zone.items()),
             "--", sys.executable, "-c", "from scripts.lib import mac_wake; print(*mac_wake.start())"],
            env=process_stop.user_systemd_environment(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            check=False)
        self.assertEqual((service.returncode, service.stdout),
                         (0, "mac: a watcher sends the waiting pull as soon as the Mac answers\n"), service.stderr)
        connection = self.enterContext(listener.accept()[0])
        connection.settimeout(_UNIT_START_SECONDS)
        connection.sendall(b"alive")
        self.assertEqual(connection.recv(5), b"alive")


if __name__ == "__main__":
    _ = unittest.main()
