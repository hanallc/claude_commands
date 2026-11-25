"""Check mirror setup and lease order with private state."""
from __future__ import annotations

from contextvars import Token
import fcntl
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib.step_one_order import STEP_ONE_ORDER, step_names
from scripts.copies import copies
from scripts.copies.copies_test_support import copies_environment
from scripts.lib import build_folders
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import tmp_sweep
from scripts.mac_test import floor_claims


class MirrorLeaseOrderTests(unittest.TestCase):
    root: Path = Path()
    tree: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, copies_environment(self.root))))
        self.tree = build_folders.build_root() / "task" / "mirror"

    def remote_mirror(self, session: str) -> copies.RemoteMirror:
        return copies.decode_remote_mirror(json.dumps(
            {"host": "fixture", "path": "/private/mirror", "owner": "unit",
             "repo": "fixture", "session": session}))

    def test_remote_probe_marker_prevents_setup_worker(self) -> None:
        """Remote mirror probe setup row 1."""
        self.tree.mkdir(parents=True)
        (self.tree / floor_claims.MIRROR_MARK).touch()
        worker = self.root / ".claude/scripts/lib/py"
        worker.parent.mkdir(parents=True)
        called = self.root / "called"
        checks = self.root / "checks"
        _ = worker.write_text(f'#!/bin/sh\ntouch "{called}"\nexit 42\n')
        worker.chmod(0o700)
        script = ('test() { printf "check_marker\\n" >> ' + shlex.quote(str(checks))
                  + '; command test "$@"; }\n' + copies.mirror_probe_setup(str(self.tree)))
        done = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.root)}, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(called.exists())
        self.assertEqual(checks.read_text().splitlines(), step_names("Remote mirror probe setup", 1))

    def test_existing_remote_mirror_skips_local_lease_and_setup(self) -> None:
        """Remote mirror probe setup row 2."""
        self.tree.mkdir(parents=True)
        trace = mock.Mock()
        with (mock.patch.object(floor_claims, "mirror_local_path", wraps=floor_claims.mirror_local_path) as resolve,
              mock.patch.object(copies, "local_mirror_lease", wraps=copies.local_mirror_lease) as lock,
              mock.patch.object(copies, "mark_mirror", wraps=copies.mark_mirror) as setup):
            for name, spy in (("resolve_folder", resolve), ("lease", lock), ("publish", setup)):
                trace.attach_mock(spy, name)
            copies.probe_remote_folder(str(self.tree))
        lock.assert_not_called()
        setup.assert_not_called()
        self.assertFalse((self.tree / floor_claims.MIRROR_MARK).exists())
        self.assertEqual([call[0] for call in trace.mock_calls], step_names("Remote mirror probe setup", 2))

    def test_remote_lease_creates_host_path_before_flock(self) -> None:
        """Mirror lease helpers row 1."""
        mirror = self.remote_mirror("caller")
        registry = copies.remote_registry()
        host = registry / (copies.remote_key(mirror.host, "") + ".host-lease")
        self.assertFalse(host.exists())
        flock = fcntl.flock
        calls: list[tuple[int, int]] = []
        events: list[str] = []

        def lock(fd: int, operation: int) -> None:
            calls.append((os.fstat(fd).st_ino, operation))
            self.assertTrue(host.is_file())
            if calls[-1][0] == host.stat().st_ino:
                events.append("open_host_lease")
                self.assertEqual(operation, fcntl.LOCK_SH | fcntl.LOCK_NB)
                flock(fd, operation)
                events.append("lock_host")
                return
            flock(fd, operation)

        with mock.patch.object(fcntl, "flock", side_effect=lock), copies.remote_lease(mirror):
            self.assertEqual(calls[0], (host.stat().st_ino, fcntl.LOCK_SH | fcntl.LOCK_NB))
        self.assertEqual(events, [step.name for step in STEP_ONE_ORDER["Mirror lease helpers"]
                                  if step.name in ("open_host_lease", "lock_host")])

    def test_busy_remote_lease_reads_the_saved_session(self) -> None:
        """Mirror lease helpers row 3."""
        holder = self.remote_mirror("saved-holder")
        caller = self.remote_mirror("caller")
        copies.register_remote(holder)
        from scripts.lib import file_lock

        trace = mock.Mock()
        with (copies.remote_lease(holder),
              mock.patch.object(file_lock, "exclusive", wraps=file_lock.exclusive) as lock,
              mock.patch.object(copies, "read_remote_mirror", wraps=copies.read_remote_mirror) as read):
            trace.attach_mock(lock, "lock")
            trace.attach_mock(read, "record")
            with self.assertRaisesRegex(copies.BusyRemoteMirror, "held by session saved-holder"):
                with copies.remote_lease(caller):
                    self.fail("The caller acquired the held lease")
        self.assertEqual([call[0] for call in trace.mock_calls],
                         [step.name for step in STEP_ONE_ORDER["Mirror lease helpers"]
                          if step.name in ("lock", "record")])
        read.assert_called_once_with(copies.remote_record_path(holder))

    def test_process_scan_runs_while_both_mirror_leases_are_held(self) -> None:
        """Mirror lease helpers row 6."""
        leases = {
            floor_claims.mirror_parent_lock_path(self.tree): "parent_lock",
            floor_claims.mirror_lock_path(self.tree): "mirror_lock",
        }
        events: list[str] = []
        flock = fcntl.flock

        def lock(fd: int, operation: int) -> None:
            flock(fd, operation)
            inode = os.fstat(fd).st_ino
            for path, step in leases.items():
                if path.is_file() and path.stat().st_ino == inode:
                    events.append(step)

        def scan(paths: tuple[Path, ...]) -> copies.MirrorProcessScan:
            self.assertEqual(paths, (self.tree,))
            for path in leases:
                with path.open("a+") as stream, self.assertRaises(BlockingIOError):
                    flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append("scan")
            return copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())

        with (mock.patch.object(fcntl, "flock", side_effect=lock),
              mock.patch.object(copies, "scan_mirror_processes", side_effect=scan) as observed):
            with copies.local_mirror_lease(self.tree, "fixture"):
                self.assertTrue(self.tree.is_dir())
        observed.assert_called_once_with((self.tree,))
        self.assertEqual(events, step_names("Mirror lease helpers", 4, 5, 6))

    def test_unreadable_process_scan_reports_holder_before_setup(self) -> None:
        """Mirror lease helpers row 7."""
        self.tree.mkdir(parents=True)
        session = self.tree / floor_claims.MIRROR_SESSION
        _ = session.write_text("saved-holder\n")
        with (mock.patch.object(copies, "scan_mirror_processes",
                               return_value=copies.MirrorProcessScan(tmp_sweep.ProcessUsesIncomplete(), frozenset())),
              mock.patch.object(copies, "write_text_atomic", wraps=write_text_atomic) as publish,
              self.assertRaisesRegex(copies.CopyError, "held by session saved-holder")):
            with copies.local_mirror_lease(self.tree, "caller"):
                self.fail("The caller acquired a mirror with an unreadable process scan")
        publish.assert_not_called()
        self.assertEqual(session.read_text(), "saved-holder\n")

    def test_probe_setup_sees_mirror_and_session_before_publishing_metadata(self) -> None:
        """Mirror lease helpers row 8."""
        mark = copies.mark_mirror
        trace = mock.Mock()
        register = mock.Mock(wraps=copies.COMMAND_LOCKS.set)
        locks = mock.Mock(wraps=copies.COMMAND_LOCKS, set=register)

        def publish(tree: Path, owner: str, repo: str, session: str, **extra: object) -> None:
            self.assertTrue(tree.is_dir())
            self.assertEqual((tree / floor_claims.MIRROR_SESSION).read_text(), "probe\n")
            with mock.patch.object(copies, "write_text_atomic", write_text_atomic):
                mark(tree, owner, repo, session, **extra)

        with (mock.patch.object(copies, "scan_mirror_processes",
                                return_value=copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())) as scan,
              mock.patch.object(copies, "write_text_atomic", wraps=write_text_atomic) as write,
              mock.patch.object(copies, "COMMAND_LOCKS", locks),
              mock.patch.object(copies, "mark_mirror", side_effect=publish) as setup):
            for name, spy in (("scan", scan), ("write_session", write), ("register", register), ("publish", setup)):
                trace.attach_mock(spy, name)
            copies.probe_remote_folder(str(self.tree))
        setup.assert_called_once_with(self.tree, "probe", "probe", "probe")
        self.assertTrue((self.tree / floor_claims.MIRROR_MARK).is_file())
        self.assertEqual([call[0] for call in trace.mock_calls], [step.name for step in STEP_ONE_ORDER["Mirror lease helpers"]
                          if step.name in ("scan", "write_session", "register", "publish")])

    def test_mirror_lease_clears_context_and_closes_descriptors_on_exit(self) -> None:
        """Mirror lease helpers row 9."""
        before = copies.COMMAND_LOCKS.get()
        held: tuple[int, ...] = ()
        events: list[str] = []
        locks = copies.COMMAND_LOCKS
        trace = mock.Mock(wraps=locks)

        def register(descriptors: tuple[int, ...]) -> Token[tuple[int, ...]]:
            events.append("register")
            return locks.set(descriptors)

        def clear(token: Token[tuple[int, ...]]) -> None:
            for descriptor in held:
                _ = os.fstat(descriptor)
            locks.reset(token)
            events.append("clear")

        with (mock.patch.object(copies, "scan_mirror_processes",
                                return_value=copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())),
              mock.patch.object(copies, "COMMAND_LOCKS", trace),
              mock.patch.object(trace, "set", side_effect=register),
              mock.patch.object(trace, "reset", side_effect=clear),
              self.assertRaisesRegex(RuntimeError, "fixture")):
            with copies.local_mirror_lease(self.tree, "fixture"):
                held = copies.COMMAND_LOCKS.get()[len(before):]
                self.assertGreaterEqual(len(held), 2)
                self.assertEqual(os.fstat(held[-1]).st_ino, floor_claims.mirror_lock_path(self.tree).stat().st_ino)
                events.append("yield")
                raise RuntimeError("fixture")
        self.assertEqual(copies.COMMAND_LOCKS.get(), before)
        for descriptor in held:
            with self.assertRaises(OSError):
                _ = os.fstat(descriptor)
        self.assertEqual(events, step_names("Mirror lease helpers", 9))
