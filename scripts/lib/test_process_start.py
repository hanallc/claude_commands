"""Check each process identity outcome on Linux and Darwin."""
from __future__ import annotations

from contextlib import nullcontext
import errno
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from scripts.lib import process_start as identity
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct import step_record


class ProcessStartTests(unittest.TestCase):
    def test_linux_result_types_and_stored_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"VERIFY_PROC_ROOT": directory}):
            process = Path(directory) / "42"
            process.mkdir()
            stat = process / "stat"
            for state, expected in (("S", identity.Started), ("Z", identity.Zombie), ("X", identity.Zombie)):
                _ = stat.write_text(f"42 (nested (name)) {state} " + "0 " * 18 + "123 0\n")
                result = identity.process_start(42)
                self.assertIs(type(result), expected)
                assert isinstance(result, (identity.Started, identity.Zombie))
                self.assertEqual(result.start, "123")
            stat.unlink()
            self.assertIs(type(identity.process_start(42)), identity.Gone)
            for content in ("42 (broken", "42 (name) S 0", "42 (name) S " + "0 " * 18 + "bad"):
                _ = stat.write_text(content)
                self.assertIs(type(identity.process_start(42)), identity.Unreadable)
            with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("denied")):
                self.assertIs(type(identity.process_start(42)), identity.Unreadable)

    def test_darwin_result_types_and_stable_locale_and_zone(self) -> None:
        start = "Tue Nov  3 23:00:00 2026"
        cases = ((0, start + " S\n", "", identity.Started),
                 (0, start + " Z+\n", "", identity.Zombie),
                 (1, "", "", identity.Gone),
                 (1, "", "permission denied", identity.Unreadable),
                 (2, "", "ps failed", identity.Unreadable),
                 (0, "invalid", "", identity.Unreadable),
                 (0, "", "", identity.Unreadable))
        with mock.patch.object(sys, "platform", "darwin"):
            for status, output, error, expected in cases:
                with self.subTest(status=status, output=output), mock.patch.object(subprocess, "run",
                        return_value=subprocess.CompletedProcess([], status, output, error)) as run:
                    result = identity.process_start(42)
                    self.assertIs(type(result), expected)
                    if isinstance(result, (identity.Started, identity.Zombie)):
                        self.assertEqual(result.start, start)
                    self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")
                    self.assertEqual(run.call_args.kwargs["env"]["TZ"], "UTC")
            for error in (PermissionError("denied"), subprocess.TimeoutExpired("ps", 5)):
                with mock.patch.object(subprocess, "run", side_effect=error):
                    self.assertIs(type(identity.process_start(42)), identity.Unreadable)

    def test_result_kinds_never_compare_equal(self) -> None:
        values = (identity.Started("123"), identity.Zombie("123"), identity.Gone(), identity.Unreadable("123"))
        for first in values:
            for second in values:
                self.assertEqual(first == second, type(first) is type(second))

    def test_step_record_policies_agree_on_both_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"VERIFY_STEPS_DIR": directory}):
            for platform, start in (("linux", "123"), ("darwin", "Tue Nov  3 23:00:00 2026")):
                record = step_record.StepRecord("call", 42, start, Path(directory), "check", step_record.WorkspacePackages(),
                    step_record.AnyTarget(("mac", "natedev"), ("mac",)), step_record.StepState.WAITING_HOLD, "now")
                step_record.write(record)
                cases = ((identity.Started(start), step_record.StepRecord),
                         (identity.Started("different"), step_record.StaleRecord),
                         (identity.Zombie(start), step_record.StaleRecord),
                         (identity.Gone(), step_record.StaleRecord),
                         (identity.Unreadable("denied"), step_record.UnreadableRecord))
                with mock.patch.object(sys, "platform", platform):
                    for result, expected in cases:
                        with self.subTest(platform=platform, result=type(result)), \
                                mock.patch.object(identity, "process_start", return_value=result):
                            self.assertIs(type(step_record.read("call")), expected)

    def test_darwin_step_recorder_writes_without_proc_and_stopped_needs_no_boot_id(self) -> None:
        start = "Tue Nov  3 23:00:00 2026"
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"VERIFY_STEPS_DIR": directory, "VERIFY_PROC_ROOT": directory + "/no-proc"}), \
                mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, start + " S\n", "")), \
                mock.patch("sys.argv", ["step_record.py", "write", "--call-id", "mac", "--pid", "42",
                    "--kind", "check", "--runs-on", "any_target", "--state", "waiting_hold"]):
            self.assertEqual(step_record.main(), 0)
            record = step_record.read("mac")
            self.assertIs(type(record), step_record.StepRecord)
            assert isinstance(record, step_record.StepRecord)
            self.assertEqual(record.proc_start, start)
            self.assertFalse(step_record.consume_stopped_build("mac", Path(directory) / "consumed"))

    def test_reader_does_not_load_argument_or_dataclass_machinery(self) -> None:
        result = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-S", "-c",
            "import sys; from scripts.lib import process_start; "
            + "assert not set(sys.modules).intersection({\"argparse\", \"dataclasses\", \"inspect\"})"],
            capture_output=True, text=True, check=False, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_child_exit_observation_preserves_the_wait_code(self) -> None:
        cases = (
            (os.CLD_EXITED, 0x107, 7, "raise SystemExit(7)"),
            (os.CLD_KILLED, signal.SIGTERM, -signal.SIGTERM, "os.kill(os.getpid(), signal.SIGTERM)"),
            (os.CLD_DUMPED, signal.SIGABRT, -signal.SIGABRT,
             "resource.setrlimit(resource.RLIMIT_CORE, (0, 0)); os.kill(os.getpid(), signal.SIGABRT)"),
        )
        waitid = os.waitid
        for kind, raw_status, exit_code, ending in cases:
            with self.subTest(kind=kind), subprocess.Popen(
                    [sys.executable, "-c", "import os, resource, signal; " + ending],
                    stderr=subprocess.DEVNULL) as child:
                self.assertTrue(identity.wait_for_process_exit({child.pid}, TEST_HANG_GUARD_SECS))

                def supply_status(id_type: int, pid: int, options: int) -> os.waitid_result:
                    result = waitid(id_type, pid, options)
                    assert result is not None
                    # Supply a wide exit status and a core-dump code on both hosts.
                    return os.waitid_result((result.si_pid, result.si_uid, result.si_signo, raw_status, kind))

                with mock.patch.object(os, "waitid", new=supply_status):
                    self.assertEqual(identity.observe_child_exit(child.pid, block=False), exit_code)
                self.assertIsNone(child.returncode)
                self.assertEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), exit_code)

    def test_darwin_cleanup_requires_a_live_ownership_witness(self) -> None:
        leader = identity.DarwinProcessIdentity(41, 101, 0, 1)
        detached = identity.DarwinProcessIdentity(42, 103, 102, 1)
        for case in ("unrelated empty environment", "linked unreadable process", "leader exits during scan",
                     "reused leader has an unreadable identity", "unreadable child loses its parent",
                     "linked process forks during scan", "historical group and session reused",
                     "replacement leader has an unreadable child", "replacement descendant has an unreadable child",
                     "refresh finds a verified group member", "unmarked orphan in a historical group",
                     "group reused within a scan", "unreadable child outlives leader replacement",
                     "marked replacement has a session member", "new member needs another session scan",
                     "zombie leader pins the session"):
            snapshots = 0
            empty_after_stop = 0
            transient_reads = 0
            replacement_group_seen = False
            stopped: list[int] = []
            leader_exited = case not in ("leader exits during scan", "unreadable child loses its parent")
            transient = identity.DarwinProcessIdentity(43, 102, leader.unique_id, 1)
            replacement_leader = case == "replacement leader has an unreadable child"
            replacement_descendant = case == "replacement descendant has an unreadable child"
            saved_descendant = replacement_descendant or case == "historical group and session reused"
            refresh_group = case == "refresh finds a verified group member"
            old_group = case == "unmarked orphan in a historical group"
            reused_group = case == "group reused within a scan"
            reparented = case == "unreadable child outlives leader replacement"
            marked_replacement = case in ("marked replacement has a session member", "new member needs another session scan")
            pinned_session = case == "zombie leader pins the session"

            def row(pid: int, parent: int, group: int) -> identity.DarwinProcessRow:
                return identity.DarwinProcessRow(pid, parent, group, 7, "S", 0, "fixture")

            leader_row = row(leader.pid, 1, leader.pid)

            def process_rows() -> list[identity.DarwinProcessRow]:
                nonlocal snapshots, empty_after_stop
                snapshots += 1
                if not leader_exited and case == "leader exits during scan":
                    return [leader_row]
                if saved_descendant:
                    anchor_row = row(transient.pid, 1, transient.pid)
                    if snapshots == 1:
                        return [anchor_row]
                    if detached.pid in stopped:
                        return []
                    child_row = row(detached.pid, transient.pid if replacement_descendant else 1, transient.pid)
                    return [anchor_row, child_row] if replacement_descendant else [child_row]
                if replacement_leader:
                    return [leader_row, row(detached.pid, leader.pid, leader.pid)]
                if reparented:
                    return [leader_row, row(detached.pid, leader.pid if snapshots == 1 else 1, detached.pid)]
                if marked_replacement:
                    return ([leader_row] if leader.pid not in stopped else []) + (
                        [row(detached.pid, 1, leader.pid)] if detached.pid not in stopped else [])
                if pinned_session:
                    return [leader_row._replace(state="Z")] + (
                        [row(detached.pid, 1, detached.pid)] if not stopped else [])
                if reused_group:
                    return [row(detached.pid, 1, 701), row(transient.pid, 1, 702)] if not stopped else []
                if refresh_group and not stopped:
                    child_row = row(detached.pid, 1, leader.pid)
                    if snapshots == 1:
                        return [leader_row, child_row]
                    return [child_row, row(transient.pid, 1, leader.pid)]
                if case == "linked process forks during scan":
                    if snapshots == 1:
                        return []
                    if transient_reads < 2:
                        return [row(transient.pid, 1, leader.pid)]
                if stopped:
                    empty_after_stop += 1
                    if case == "reused leader has an unreadable identity":
                        return [leader_row]
                    return []
                if case == "reused leader has an unreadable identity" or not leader_exited:
                    return [leader_row, row(detached.pid, leader.pid, detached.pid)]
                group_id = leader.pid if old_group or case in (
                    "linked unreadable process", "linked process forks during scan") else detached.pid
                return [row(detached.pid, 1, group_id)]

            def read_identity(pid: int) -> identity.DarwinProcessIdentity:
                nonlocal leader_exited, transient_reads
                if pid == leader.pid:
                    if case == "reused leader has an unreadable identity":
                        raise PermissionError(errno.EACCES, "cannot read identity")
                    if pinned_session:
                        return leader
                    if replacement_leader or marked_replacement or reparented and snapshots > 1:
                        return identity.DarwinProcessIdentity(leader.pid, 104, 0, 1)
                    self.assertEqual(snapshots, 1)
                    leader_exited = True
                    raise ProcessLookupError(errno.ESRCH, "leader exited")
                if pid == transient.pid:
                    if replacement_descendant and snapshots > 1:
                        return identity.DarwinProcessIdentity(transient.pid, 104, 0, 1)
                    if saved_descendant or refresh_group or reused_group:
                        return transient
                    transient_reads += 1
                    if transient_reads == 1:
                        return transient
                    raise ProcessLookupError(errno.ESRCH, "process exited after it forked")
                if replacement_leader or replacement_descendant or reparented and snapshots == 1 or case in (
                        "linked unreadable process", "unreadable child loses its parent"):
                    raise PermissionError(errno.EACCES, "cannot read identity")
                if saved_descendant or refresh_group or reused_group or marked_replacement or reparented:
                    return identity.DarwinProcessIdentity(detached.pid, 120, 105, 1)
                return detached

            def read_start(pid: int) -> identity.Gone | identity.Unreadable:
                if pid == transient.pid or pid == leader.pid and not (
                        case == "reused leader has an unreadable identity" or reparented and snapshots > 1):
                    return identity.Gone()
                return identity.Unreadable("cannot read process")

            def stop(member: identity.DarwinProcessIdentity, number: int) -> None:
                self.assertEqual(number, signal.SIGKILL)
                if case == "new member needs another session scan":
                    self.assertGreaterEqual(snapshots, 2)
                stopped.append(member.pid)

            def group(pid: int) -> int:
                nonlocal replacement_group_seen
                if reused_group:
                    if pid == detached.pid:
                        return 703 if replacement_group_seen else 701
                    replacement_group_seen = True
                    return 701
                if saved_descendant:
                    return transient.pid
                if (old_group or refresh_group or replacement_leader or marked_replacement
                        or case == "linked process forks during scan"):
                    return leader.pid
                return pid

            def session(pid: int) -> int:
                if reused_group:
                    return 800 if pid == detached.pid else 900
                if pinned_session or case == "reused leader has an unreadable identity":
                    return leader.pid
                return group(pid)

            def read_arguments(pid: int) -> tuple[list[bytes], list[bytes]]:
                marked = (case in ("leader exits during scan", "linked process forks during scan") or
                          saved_descendant and pid == transient.pid and snapshots == 1 or
                          marked_replacement and pid == leader.pid)
                return [b"program"], [b"OWNER=job"] if marked else []

            def cutoff() -> int:
                if pinned_session:
                    return 102
                if case == "new member needs another session scan" and snapshots == 1:
                    return 110
                return 1000

            host = SimpleNamespace(getuid=lambda: 7, getpid=lambda: 99, getpgid=group, getsid=session)
            with self.subTest(case=case), mock.patch.object(identity, "os", host), \
                    mock.patch.object(identity, "darwin_process_rows", side_effect=process_rows), \
                    mock.patch.object(identity, "darwin_session_cutoff", side_effect=cutoff), \
                    mock.patch.object(identity, "darwin_process_identity", side_effect=read_identity), \
                    mock.patch.object(identity, "darwin_process_start", side_effect=read_start), \
                    mock.patch.object(identity, "darwin_process_arguments", side_effect=read_arguments), \
                    mock.patch.object(identity, "darwin_signal_process", side_effect=stop):
                if old_group or reused_group or reparented or case in (
                        "linked unreadable process", "reused leader has an unreadable identity",
                        "unreadable child loses its parent", "historical group and session reused"):
                    unresolved = leader.pid if case == "reused leader has an unreadable identity" else detached.pid
                    with self.assertRaisesRegex(identity.DarwinCleanupUnreadable, str(unresolved)):
                        identity.stop_darwin_marked_processes("OWNER", "job", 5, leader=leader)
                else:
                    identity.stop_darwin_marked_processes("OWNER", "job", 5, leader=leader)
                if case == "leader exits during scan":
                    self.assertEqual(stopped, [detached.pid])
                    self.assertGreaterEqual(snapshots, 3)
                elif case == "linked process forks during scan":
                    self.assertEqual(transient_reads, 2)
                    self.assertEqual(stopped, [detached.pid])
                    self.assertGreaterEqual(empty_after_stop, 3)
                elif refresh_group:
                    self.assertCountEqual(stopped, [detached.pid, transient.pid])
                    self.assertGreaterEqual(snapshots, 4)
                elif saved_descendant:
                    self.assertEqual(stopped, [transient.pid])
                elif case == "unreadable child loses its parent" or reparented:
                    self.assertEqual(stopped, [])
                    self.assertGreaterEqual(snapshots, 2)
                elif pinned_session:
                    self.assertEqual(stopped, [detached.pid])
                elif marked_replacement:
                    self.assertCountEqual(stopped, [leader.pid, detached.pid])
                else:
                    self.assertEqual(stopped, [])

    def test_linux_cleanup_continues_past_an_unreadable_adopted_child(self) -> None:
        leader, denied, marked = 41, 42, 43
        for denied_group in (denied, leader):
            stopped: list[int] = []

            def read(path: Path) -> bytes:
                if path.name == "children":
                    return f"{denied} {marked}".encode() if not stopped else str(denied).encode()
                if path.parent.name == str(denied):
                    raise PermissionError(errno.EACCES, "cannot read environment")
                return b"OWNER=job\0"

            def group(pid: int) -> int:
                return denied_group if pid == denied else marked

            def session(pid: int) -> int:
                return pid

            reaped = mock.Mock(return_value=(marked, signal.SIGKILL))
            host = SimpleNamespace(getpgid=group, getsid=session, waitpid=reaped)
            readiness = mock.Mock(poll=mock.Mock(return_value=[(marked, select.POLLIN)]))
            with self.subTest(denied_group=denied_group), mock.patch.object(identity, "os", host), \
                    mock.patch.object(Path, "glob", return_value=[Path("children")]), \
                    mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read), \
                    mock.patch.object(identity, "linux_exit_descriptor", side_effect=nullcontext), \
                    mock.patch.object(identity, "host_process_start", return_value=identity.Started("123")), \
                    mock.patch.object(select, "poll", return_value=readiness), \
                    mock.patch.object(identity, "kill_linux_process_descriptor", side_effect=stopped.append):
                if denied_group == leader:
                    with self.assertRaisesRegex(PermissionError, str(denied)):
                        identity.stop_linux_adopted_processes("OWNER", "job", 5, leader=leader)
                else:
                    identity.stop_linux_adopted_processes("OWNER", "job", 5, leader=leader)
                self.assertEqual(stopped, [marked])
                reaped.assert_called_once_with(marked, 0)
