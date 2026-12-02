"""Check process stops with private process and cgroup records."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr
import errno
from io import StringIO
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from typing import cast, override
import unittest
from unittest.mock import ANY, MagicMock, patch

from scripts.lib import file_lock, process_stop
from scripts.lib.gate_state_paths import GATE_CONTROLLER_REGISTRY_DIR, GATE_CONTROLLER_REGISTRY_ENV
from scripts.lib.testing_folders import gate_controller_test_environment


LEADER = process_stop.ProcessLifetime(701, "11")


def write_process(root: Path, pid: int, start: int, *, session: int = 701) -> None:
    directory = root / str(pid)
    directory.mkdir()
    fields = ["S", "1", str(session), str(session), *(["0"] * 15), str(start)]
    _ = (directory / "stat").write_text(f"{pid} (test process) " + " ".join(fields))


class StopFixture:
    def __init__(self, folder: Path) -> None:
        self.proc: Path = folder / "proc"
        self.proc.mkdir()
        write_process(self.proc, LEADER.pid, int(LEADER.start))

    def stop(self, number: int) -> list[tuple[int, int]]:
        pids: dict[int, int] = {}
        signals: list[tuple[int, int]] = []
        with ExitStack() as cleanup:
            def open_pidfd(pid: int) -> int:
                read, write = os.pipe()
                _ = cleanup.callback(os.close, write)
                pids[read] = pid
                return read

            def record_signal(descriptor: int, signum: int) -> None:
                signals.append((pids[descriptor], signum))

            with (patch.object(process_stop, "PROC", self.proc),
                  patch.object(os, "pidfd_open", side_effect=open_pidfd),
                  patch.object(signal, "pidfd_send_signal", side_effect=record_signal)):
                process_stop.stop_group(LEADER, number)
        return signals


@unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
class ProcessStopTests(unittest.TestCase):
    def test_test_scope_child_requires_a_private_gate_controller_registry(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        runtime = root / "runtime"
        runtime.mkdir()
        folder = root / "attempt"
        folder.mkdir()
        slice_name = "builds-detached-fixture.slice"
        scope = f"claude-direct-test-{'a' * 32}.scope"
        cgroup = f"/builds.slice/builds-detached.slice/{slice_name}/{scope}"
        probe = """import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from scripts.lib import process_stop
from scripts.lib.python_startup import sitecustomize

folder, cgroup, unit = sys.argv[1:]
with (patch.object(sitecustomize, "_cgroup", return_value=cgroup),
      patch.object(process_stop, "_cgroup_path", return_value=Path(cgroup)),
      patch("subprocess.run", return_value=CompletedProcess([], 0, "t 1000000\\ni 9\\n", ""))):
    try:
        process_stop.GateController.register(unit, 10, Path(folder))
    except process_stop.GateControllerRegistrationFailed as error:
        sys.exit(str(error))
"""
        environment = {key: value for key, value in os.environ.items() if key != GATE_CONTROLLER_REGISTRY_ENV}
        environment.update({"XDG_RUNTIME_DIR": str(runtime), process_stop.DETACHED_SLICE_ENV: slice_name})
        checkout = Path(__file__).resolve().parents[2]
        result = subprocess.run([str(checkout / "scripts/lib/py"), "-B", "-c", probe,
                                 str(folder), cgroup, CONTROLLER_UNIT], cwd=checkout, env=environment,
                                capture_output=True, text=True, check=False, timeout=10)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr,
                         f"{CONTROLLER_UNIT}: {GATE_CONTROLLER_REGISTRY_ENV} is required in a test scope\n")
        self.assertEqual(list(runtime.iterdir()), [])
        self.assertEqual(list(folder.iterdir()), [])

    def test_publish_run_slice_removes_a_lock_opened_after_prune(self) -> None:
        with TemporaryDirectory() as folder:
            record = Path(folder) / "pruned.json"
            scope = process_stop.ScopeUnit("builds-detached-fixture.slice", "step.scope")
            with (patch.object(process_stop, "command_slice") as identify,
                  self.assertRaises(FileNotFoundError)):
                process_stop.publish_run_slice(record, scope)
            identify.assert_not_called()
            self.assertEqual(list(record.parent.iterdir()), [])

    def test_a_reused_pid_is_never_signaled(self) -> None:
        with TemporaryDirectory() as folder:
            proc = Path(folder)
            write_process(proc, LEADER.pid, 22)
            with (patch.object(process_stop, "PROC", proc),
                  patch.object(os, "pidfd_open", return_value=47) as opened,
                  patch.object(os, "close") as closed,
                  patch.object(signal, "pidfd_send_signal") as send,
                  self.assertRaises(ProcessLookupError)):
                process_stop.stop_group(LEADER, signal.SIGTERM)
            opened.assert_called_once_with(701)
            closed.assert_called_once_with(47)
            send.assert_not_called()

    def test_without_a_scope_term_reaches_the_original_group(self) -> None:
        with TemporaryDirectory() as folder:
            fixture = StopFixture(Path(folder))
            write_process(fixture.proc, 702, 22)
            write_process(fixture.proc, 703, 33, session=703)
            self.assertCountEqual(fixture.stop(signal.SIGTERM),
                                  [(701, signal.SIGTERM), (702, signal.SIGTERM)])

    def test_slice_term_checks_current_membership_and_process_identity(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            fixture = StopFixture(root)
            cgroups = root / "cgroup"
            run_slice = cgroups / "builds.slice/builds-detached.slice/builds-detached-fixture.slice"
            step = run_slice / "step.scope"
            step.mkdir(parents=True)
            relative = "/" + str(run_slice.relative_to(cgroups))
            _ = (run_slice / "cgroup.procs").write_text("")
            _ = (step / "cgroup.procs").write_text("701\n702\n703\n")
            _ = (run_slice / "cgroup.events").write_text("populated 1\n")
            for pid in (701, 702, 703):
                if pid != 701:
                    write_process(fixture.proc, pid, pid)
                group = f"{relative}/{step.name}" if pid != 702 else "/elsewhere.scope"
                _ = (fixture.proc / str(pid) / "cgroup").write_text(f"0::{group}\n")
            stat = run_slice.stat()
            identity: process_stop.RunSliceIdentity = {
                "path": relative, "unit": run_slice.name, "device": stat.st_dev, "inode": stat.st_ino,
            }
            descriptors: dict[int, int] = {}
            signals: list[tuple[int, int]] = []

            def open_pidfd(pid: int) -> int:
                if pid == 703:
                    record = fixture.proc / str(pid) / "stat"
                    _ = record.write_text(record.read_text().removesuffix("703") + "704")
                descriptor = os.open(os.devnull, os.O_RDONLY)
                descriptors[descriptor] = pid
                return descriptor

            def send_term(descriptor: int, number: int) -> None:
                signals.append((descriptors[descriptor], number))
                _ = (run_slice / "cgroup.events").write_text("populated 0\n")

            with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
                  patch.object(process_stop, "PROC", fixture.proc),
                  patch.object(os, "pidfd_open", side_effect=open_pidfd),
                  patch.object(signal, "pidfd_send_signal", side_effect=send_term)):
                process_stop.stop_slice(identity, 0, 0)
                self.assertTrue(process_stop.slice_has_ended(identity))
                process_stop.stop_slice(identity, 0, 0)
            self.assertEqual(signals, [(701, signal.SIGTERM)])

    def test_slice_stop_requires_cleanup_of_its_gate_controller(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            cgroups = root / "cgroup"
            run_slice = cgroups / "builds.slice/builds-detached.slice/builds-detached-fixture.slice"
            run_slice.mkdir(parents=True)
            _ = (run_slice / "cgroup.events").write_text("populated 0\n")
            stat = run_slice.stat()
            relative = "/" + str(run_slice.relative_to(cgroups))
            identity: process_stop.RunSliceIdentity = {
                "path": relative, "unit": run_slice.name, "device": stat.st_dev, "inode": stat.st_ino,
            }
            unit = "cloud-gate-" + "a" * 32
            invocation = "b" * 32
            operations: list[str] = []
            active = subprocess.CompletedProcess[str]([], 0,
                f"LoadState=loaded\nActiveState=active\nInvocationID={invocation}\n", "")
            gone = subprocess.CompletedProcess[str]([], 1,
                "LoadState=not-found\nActiveState=inactive\nControlGroup=\nJob=0\n", "")
            collected = False
            collect_on_stop = False

            def systemctl(arguments: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                nonlocal collected
                self.assertEqual(arguments[:2], ["systemctl", "--user"])
                self.assertEqual(arguments[-1], unit)
                self.assertIs(file_lock.probe_existing_exclusive(process_stop.gate_controller_lock(root)),
                              file_lock.LockAvailability.HELD)
                operation = arguments[2]
                operations.append(operation)
                if operation == "stop":
                    self.assertEqual(arguments, ["systemctl", "--user", "stop", unit])
                    if collect_on_stop:
                        collected = True
                    return subprocess.CompletedProcess(arguments, 0, "", "")
                return gone if collected else active

            environment = {**gate_controller_test_environment(root), "XDG_RUNTIME_DIR": str(root),
                           process_stop.DETACHED_SLICE_ENV: run_slice.name,
                           "INVOCATION_ID": invocation}
            with (patch.dict(os.environ, environment),
                  patch.object(process_stop, "CGROUP_ROOT", cgroups),
                  patch("scripts.lib.process_stop._cgroup_path", return_value=Path(relative) / "step.scope"),
                  patch.object(subprocess, "run", side_effect=systemctl)):
                registry = root / "claude-gate-controllers" / run_slice.name
                registry.mkdir(parents=True)
                folder = root / "gate"
                link = registry / "fixture.controller"
                for folder_present in (False, True):
                    with self.subTest(folder_present=folder_present), redirect_stderr(StringIO()) as errors:
                        if folder_present:
                            folder.mkdir()
                        link.symlink_to(folder / link.name)
                        try:
                            self.assertIs(process_stop.slice_has_ended(identity), not folder_present)
                            self.assertEqual(list(registry.iterdir()), [link] if folder_present else [])
                            if not folder_present:
                                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                                self.assertIn(str(link), errors.getvalue())
                                self.assertIn(str(folder), errors.getvalue())
                        finally:
                            link.unlink(missing_ok=True)
                controller = process_stop.GateController.register(unit, 10, root)
                self.assertEqual(list(process_stop.GateController.pending_in(root)), [controller])
                worker = {process_stop.GATE_CONTROLLER_ENV: str(controller.record)}
                with patch.dict(os.environ, worker):
                    self.assertTrue(process_stop.start_gate_controller())
                self.assertFalse(process_stop.slice_has_ended(identity))
                with self.assertRaisesRegex(process_stop.GateControllerStopFailed, f"{unit}: the unit did not end"):
                    process_stop.stop_slice(identity, 0, 0)
                self.assertFalse(process_stop.slice_has_ended(identity))
                with patch.dict(os.environ, worker):
                    self.assertFalse(process_stop.start_gate_controller())
                collected = True
                errors = StringIO()
                with redirect_stderr(errors):
                    process_stop.stop_slice(identity, 0, 0)
                    process_stop.stop_slice(identity, 0, 0)
                self.assertIn(f"{unit}: AWS cleanup is not confirmed", errors.getvalue())
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertEqual(process_stop.GateController.read(controller.record), controller)
                self.assertEqual(list(process_stop.GateController.pending_in(root)), [])
                self.assertTrue(process_stop.slice_has_ended(identity))

                confirmed = process_stop.GateController.register(unit, 10, root)
                self.assertFalse(process_stop.slice_has_ended(identity))
                with patch.dict(os.environ, {process_stop.GATE_CONTROLLER_ENV: str(confirmed.record)}):
                    self.assertTrue(process_stop.start_gate_controller())
                    process_stop.record_gate_controller_cleanup()
                process_stop.stop_slice(identity, 0, 0)
                self.assertTrue(process_stop.slice_has_ended(identity))
                self.assertEqual(operations, ["show", "stop", "show", "show", "show"])

                with self.subTest(target_folder="permission denied"):
                    operations.clear()
                    collected = False
                    collect_on_stop = True
                    denied = process_stop.GateController.register(unit, 10, folder)
                    readable = process_stop.GateController.register(unit, 10, root)
                    with patch.dict(os.environ, {process_stop.GATE_CONTROLLER_ENV: str(readable.record)}):
                        self.assertTrue(process_stop.start_gate_controller())
                        process_stop.record_gate_controller_cleanup()
                    original_stat = os.stat
                    denied_paths = (str(denied.folder), str(denied.record))

                    def stat_with_denied_controller(
                        path: int | str | bytes | os.PathLike[str] | os.PathLike[bytes], *,
                        dir_fd: int | None = None, follow_symlinks: bool = True,
                    ) -> os.stat_result:
                        if not isinstance(path, int) and os.fsdecode(path) in denied_paths:
                            raise PermissionError(errno.EACCES, "the fixture denies controller access", path)
                        return original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

                    with patch.object(os, "stat", new=stat_with_denied_controller):
                        with self.assertRaisesRegex(
                            process_stop.GateControllerStopFailed, "the fixture denies controller access",
                        ) as raised:
                            process_stop.stop_gate_controllers(identity)
                        self.assertFalse(process_stop.slice_has_ended(identity))
                    self.assertIn(str(denied.folder), str(raised.exception))
                    self.assertEqual(operations, ["show", "stop", "show"])
                    self.assertCountEqual(registry.glob("*.controller"),
                                          [registry / controller.record.name, registry / denied.record.name])


CONTROLLER_UNIT = "cloud-gate-" + "c" * 32


def open_null(_pid: int) -> int:
    return os.open(os.devnull, os.O_RDONLY)


@unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
class SliceStopWaitTests(unittest.TestCase):
    """A slice process that stops an AWS gate controller after TERM gets that controller's stop limit."""

    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    run_slice: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    identity: process_stop.RunSliceIdentity  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        cgroups = self.root / "cgroup"
        self.run_slice = cgroups / "builds.slice/builds-detached.slice/builds-detached-fixture.slice"
        self.run_slice.mkdir(parents=True)
        relative = "/" + str(self.run_slice.relative_to(cgroups))
        _ = (self.run_slice / "cgroup.procs").write_text(f"{LEADER.pid}\n")
        _ = (self.run_slice / "cgroup.events").write_text("populated 1\n")
        _ = (self.run_slice / "cgroup.kill").write_text("")
        fixture = StopFixture(self.root)
        _ = (fixture.proc / str(LEADER.pid) / "cgroup").write_text(f"0::{relative}\n")
        stat = self.run_slice.stat()
        self.identity = {"path": relative, "unit": self.run_slice.name, "device": stat.st_dev, "inode": stat.st_ino}
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root),
                                                **gate_controller_test_environment(self.root)}))
        _ = self.enterContext(patch.object(process_stop, "CGROUP_ROOT", cgroups))
        _ = self.enterContext(patch.object(process_stop, "PROC", fixture.proc))
        _ = self.enterContext(patch.object(os, "pidfd_open", side_effect=open_null))
        _ = self.enterContext(patch.object(signal, "pidfd_send_signal"))

    def register_controller(self, timeout: float) -> None:
        folder = self.root / "gate"
        folder.mkdir()
        record = folder / "fixture.controller"
        _ = record.write_text(f'{{"unit": "{CONTROLLER_UNIT}", "timeout": {timeout}, "folder": "{folder}", '
                              + f'"slice": "{self.run_slice.name}"}}')
        registry = self.root / GATE_CONTROLLER_REGISTRY_DIR / self.run_slice.name
        registry.mkdir(parents=True)
        (registry / record.name).symlink_to(record)

    def stop(self, *, ends_after_term: bool, grace: float) -> tuple[list[float], str]:
        """Stop the slice; the process ends at the first wait after TERM, or only after KILL."""
        waits: list[float] = []

        def wait(_descriptor: int, seconds: float) -> None:
            waits.append(seconds)
            if ends_after_term or (self.run_slice / "cgroup.kill").read_text():
                _ = (self.run_slice / "cgroup.events").write_text("populated 0\n")

        errors = StringIO()
        with patch("scripts.lib.process_stop._wait_slice_event", side_effect=wait), redirect_stderr(errors):
            process_stop._stop_slice_processes(self.identity, grace, 5)  # pyright: ignore[reportPrivateUsage]
        return waits, errors.getvalue()

    def test_a_slice_with_a_gate_controller_ends_by_term_within_the_controller_stop_limit(self) -> None:
        self.register_controller(180)
        waits, output = self.stop(ends_after_term=True, grace=2)
        self.assertEqual(len(waits), 1)
        self.assertGreater(waits[0], 181)
        self.assertLessEqual(waits[0], 182)
        self.assertEqual((self.run_slice / "cgroup.kill").read_text(), "")
        self.assertEqual(output, f"{self.run_slice.name}: waiting up to 182 s for the AWS gate controller stop "
                         + "before KILL\n")

    def test_a_process_that_ignores_term_still_gets_the_slice_kill(self) -> None:
        self.register_controller(0.01)
        waits, _ = self.stop(ends_after_term=False, grace=0)
        self.assertEqual((self.run_slice / "cgroup.kill").read_text(), "1\n")
        self.assertGreater(waits[-1], 4)

    def test_a_slice_with_no_gate_controller_keeps_the_term_grace(self) -> None:
        waits, output = self.stop(ends_after_term=True, grace=2)
        self.assertEqual(len(waits), 1)
        self.assertLessEqual(waits[0], 2)
        self.assertGreater(waits[0], 1)
        self.assertEqual(output, "")


class GateControllerLockTests(unittest.TestCase):
    def controller(self, timeout: float) -> process_stop.GateController:
        folder = Path(self.enterContext(TemporaryDirectory()))
        return process_stop.GateController(CONTROLLER_UNIT, timeout, folder / "gone.controller", folder)

    def test_a_slice_stop_waits_for_a_submission_that_stops_its_own_unit(self) -> None:
        controller = self.controller(5)
        holder = file_lock.take_exclusive(process_stop.gate_controller_lock(controller.folder))
        assert holder is not file_lock.LockResult.BUSY
        with self.assertRaisesRegex(process_stop.GateControllerBusy, "the controller submission is busy"):
            controller.stop()
        release = threading.Timer(0.2, holder.release)
        release.start()
        try:
            controller.stop(wait_for_submission=True)
        finally:
            release.join()

    def test_a_submission_held_past_the_controller_stop_limit_is_busy(self) -> None:
        controller = self.controller(0.1)
        holder = file_lock.take_exclusive(process_stop.gate_controller_lock(controller.folder))
        assert holder is not file_lock.LockResult.BUSY
        try:
            with self.assertRaisesRegex(process_stop.GateControllerBusy, "the controller submission is busy"):
                controller.stop(wait_for_submission=True)
        finally:
            holder.close()

    def test_a_record_its_holder_removed_after_the_listing_has_ended(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        slice_name = "builds-detached-fixture.slice"
        registry = root / GATE_CONTROLLER_REGISTRY_DIR / slice_name
        registry.mkdir(parents=True)
        removed = registry / "removed.controller"
        dangling = registry / "dangling.controller"
        dangling.symlink_to(root / "missing.controller")
        identity: process_stop.RunSliceIdentity = {"path": "/fixture", "unit": slice_name, "device": 0, "inode": 0}
        with (patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root)}),
              patch("scripts.lib.process_stop._gate_controller_records", return_value=[removed])):
            process_stop.stop_gate_controllers(identity)
        with (patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root)}),
              patch("scripts.lib.process_stop._gate_controller_records", return_value=[dangling]),
              self.assertRaisesRegex(process_stop.GateControllerStopFailed, "missing.controller")):
            process_stop.stop_gate_controllers(identity)
        dangling.unlink()

        folder = root / "gate"
        folder.mkdir()
        target = folder / "gone.controller"
        target.touch()
        link = registry / target.name
        link.symlink_to(target)
        read = process_stop.GateController.read

        def read_after_removal(record: Path) -> process_stop.GateController:
            target.unlink()
            folder.rmdir()
            return read(record)

        with (self.subTest(folder_removed_after_listing=True),
              patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root)}),
              patch.object(process_stop.GateController, "read", side_effect=read_after_removal),
              redirect_stderr(StringIO())):
            process_stop.stop_gate_controllers(identity)
            self.assertEqual(list(registry.iterdir()), [])


@unittest.skipUnless(sys.platform == "linux", "run slices need Linux")
class ReleaseSliceTests(unittest.TestCase):
    cgroups: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    events: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    identity: process_stop.RunSliceIdentity  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.cgroups = Path(self.enterContext(TemporaryDirectory())) / "cgroup"
        run_slice = self.cgroups / "builds.slice/builds-detached.slice/builds-detached-fixture.slice"
        run_slice.mkdir(parents=True)
        self.events = run_slice / "cgroup.events"
        _ = self.events.write_text("populated 0\n")
        stat = run_slice.stat()
        self.identity = {"path": "/" + str(run_slice.relative_to(self.cgroups)), "unit": run_slice.name,
                         "device": stat.st_dev, "inode": stat.st_ino}

    def release(self, returncode: int = 0) -> MagicMock:
        stopped = subprocess.CompletedProcess[str]([], returncode, "", "fixture unit failed\n")
        with (patch.object(process_stop, "CGROUP_ROOT", self.cgroups),
              patch.object(process_stop, "SYSTEM_CGROUP_ROOT", self.cgroups),
              patch.object(subprocess, "run", return_value=stopped) as run):
            _ = process_stop.release_slice(self.identity)
        return run

    def test_an_empty_slice_in_the_system_tree_stops_its_unit(self) -> None:
        self.release().assert_called_once_with(
            ["systemctl", "--user", "--no-block", "stop", "--", "builds-detached-fixture.slice"],
            capture_output=True, text=True, check=False, env=ANY)

    def test_slice_release_supplies_the_user_runtime_directory(self) -> None:
        with patch.dict(os.environ):
            _ = os.environ.pop("XDG_RUNTIME_DIR", None)
            stopped = self.release()
        environment = cast(dict[str, str], stopped.call_args.kwargs.get("env", {}))
        self.assertEqual(environment.get("XDG_RUNTIME_DIR"), f"/run/user/{os.getuid()}")
        stopped.assert_called_once_with(
            ["systemctl", "--user", "--no-block", "stop", "--", "builds-detached-fixture.slice"],
            capture_output=True, text=True, check=False, env=ANY)

    def test_a_slice_with_a_process_keeps_its_unit(self) -> None:
        _ = self.events.write_text("populated 1\n")
        self.release().assert_not_called()

    def test_a_gone_or_replaced_slice_needs_no_stop(self) -> None:
        scope = self.events.parent
        _ = scope.rename(scope.with_name("old.slice"))
        self.release().assert_not_called()
        scope.mkdir()
        _ = self.events.write_text("populated 0\n")
        self.release().assert_not_called()

    def test_a_slice_outside_the_system_tree_needs_no_stop(self) -> None:
        self.identity["device"] += 1
        self.release().assert_not_called()

    def test_a_failed_unit_stop_is_an_error(self) -> None:
        with self.assertRaisesRegex(process_stop.SliceStopFailed, "exited 1: fixture unit failed"):
            _ = self.release(returncode=1)
