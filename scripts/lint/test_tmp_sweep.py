#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for tmp_sweep.py on fabricated /tmp roots and a fabricated /proc. Times are two days ahead
of the clock, so every file a test writes is old, ctime included, unless the test moves it."""

from __future__ import annotations

from scripts.agents import remote
from scripts.astra import astra_work

import hashlib
import io
import fcntl
import json
import os
import re
import shutil
from errno import EACCES, EINVAL, EIO, ENOTEMPTY
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from functools import cached_property
from typing import AnyStr, TextIO, cast, override
from unittest import mock

from scripts.lib.socket_test_support import short_socket_directory
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lib.removal_bwrap_test_support import (
    HOLD, LINUX_CHECKOUT, RemovalSandbox, approval_fault_line, inventory, set_removal_mode,
)
from scripts.lint import astra_sweep, ended_work, scratch_references, session_sweep, sweep, tmp_sweep
from scripts.lint.test_scratch_references import PRIVATE_DOCS, configure_folder_references
from scripts.mac_test import nextest_log
from scripts.direct import phase_reservation, recorder_state, work_record
from scripts.copies.copies_test_support import copies_environment
from scripts.lib import build_folders, copy_record, removal_approval, removal_guard, scratch, test_hang_guard, time_limit
from scripts.message import sessions
from scripts.production import list_records, record_store, staff, the_list
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker, isolated_staff_file

from scripts.lib import checkout_safety, conf, removal_proof, unit_runs
from scripts.herdr import worker_panes
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.lib.atomic_file import write_text_atomic
from scripts.herdr import pane_reader, herdr
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lint.memory_test_support import write_config_fixture, write_main_checkout_fixture

DAY = 86_400
LIVE_SESSION = "11111111-2222-3333-4444-555555555555"
ENDED_SESSION = "66666666-7777-8888-9999-000000000000"
WORKER_SESSION = fixture_runtime_id("tmp-sweep-worker")
PROJECT = "-home-natepiano-rust-hana"


def setUpModule() -> None:
    home = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"HOME": home}))
    _ = unittest.enterModuleContext(fake_cargo_output_roots())


def clean_git_environment() -> dict[str, str]:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return environment | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **NO_DETACHED_MAINTENANCE}


def write(path: Path, text: str = "x" * 4096) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text)
    return path


def empty_tree(folder: Path) -> Path:
    """Make a folder that holds only an empty folder."""
    (folder / "work").mkdir(parents=True)
    return folder


def write_list_item(state: Path, text: str) -> Path:
    """Write a List item with this text in a showrunner state folder."""
    return write(state / fixture_runtime_id("list-keeper") / "list/L7.md", f'---\nid: "L7"\n---\n\n{text}\n')


def remove_marker(path: Path) -> None:
    if path.is_dir():
        path.rmdir()
    else:
        path.unlink()


def fake_process(proc: Path, pid: int, *, cwd: str = "/", fds: tuple[str, ...] = (), maps: str = "") -> None:
    """A /proc/<pid> entry as the scan reads it."""
    entry = proc / str(pid)
    (entry / "fd").mkdir(parents=True)
    (entry / "cwd").symlink_to(cwd)
    for number, target in enumerate(fds):
        (entry / "fd" / str(number)).symlink_to(target)
    _ = (entry / "maps").write_text(maps)
    fake_process_status(entry, "S")


def fake_process_status(process: Path, state: str, *, capabilities: int = 0, threads: int = 1) -> None:
    uid = os.geteuid()
    _ = (process / "status").write_text(
        f"State:\t{state}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
        + f"CapPrm:\t{capabilities:016x}\nThreads:\t{threads}\n")


def fake_caller_capabilities(proc: Path, capabilities: int = 0) -> None:
    _ = write(proc / "self" / "status", f"CapPrm:\t{capabilities:016x}\n")


BOOT = 1000


def fake_start(proc: Path, pid: int, start: float, *arguments: str) -> None:
    """A /proc/<pid> entry that started at start with arguments, as verify_running reads it."""
    fake_process(proc, pid)
    _ = write(proc / "stat", f"cpu 0\nbtime {BOOT}\n")
    ticks = round((start - BOOT) * os.sysconf("SC_CLK_TCK"))
    _ = write(proc / str(pid) / "stat", f"{pid} (a b) S " + "0 " * 18 + f"{ticks} 0 0\n")
    _ = write(proc / str(pid) / "cmdline", "\0".join(arguments) + "\0")


class TmpSweepCase(unittest.TestCase):
    @cached_property
    def pane_world(self) -> PaneWorld:
        return PaneWorld()

    tmp: Path = Path()
    unit: Path = Path()
    delegate: Path = Path()
    session_root: Path = Path()
    project: Path = Path()
    proc: Path = Path()
    state: Path = Path()
    now: float = 0.0
    live: frozenset[str] | None = None
    plan: removal_guard.RemovalList = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, clean_git_environment() | {"HOME": str(base)}, clear=True))
        _ = (base / "staff.json").write_text('{"schema": 2, "rows": []}')
        self.enterContext(isolated_staff_file(base / "staff.json", {"CODEX_HOME": str(base / "codex")}))
        self.tmp = base / "claude"
        self.unit = self.tmp / "unit"
        self.delegate = self.tmp / "delegate"
        self.session_root = base / "claude-1000"
        self.project = self.session_root / PROJECT
        self.proc = base / "proc"
        self.state = base / "state"
        for folder in (self.unit, self.delegate, self.project, self.proc):
            folder.mkdir(parents=True)
        registry = base / "sessions"
        registry.mkdir()
        environment = copies_environment(base)
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf",
            "removal.mode=report\npatterns.legacy-stable={purpose}\nprefixes.verify-copy=verify-copy.{owner}.\n"
            + "prefixes.verify-hold=verify-hold.{owner}.\nnames.suffix_length=8\n"
            + "patterns.legacy-unique={purpose}{suffix}\n"
            + f"roots.build={base / 'build'}\nroots.build.natedev={base / 'build'}\n"
            + f"roots.workspace={base / 'worktrees'}\n"
            + f"removal.path_templates.{conf.local_host_key_name()}={base / 'build'}/<repo>/<unit>/<short>\n")
        (base / "build").mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "NOTIFIER_SESSIONS_DIR": str(registry), "SHUTDOWN_STATE_DIR": str(base / "shutdown"),
            "BUILDLOG_DIR": str(base / "buildlog"),
            **environment,
        })))
        self.pane_world.bind_process_root(self)
        pane_patches = [
            cast(object, self.enterContext(mock.patch.object(worker_panes, "_client", return_value=self.pane_world))),
            cast(object, self.enterContext(mock.patch.object(pane_reader, "native_process", side_effect=self.pane_world.native_process))),
            cast(object, self.enterContext(mock.patch.object(herdr, "_startup_processes", side_effect=self.pane_world.descendants))),
        ]
        self.addCleanup(pane_patches.clear)
        self.now = time.time() + 2 * DAY
        _ = self.enterContext(mock.patch.object(tmp_sweep, "state_dir", return_value=self.state))
        _ = self.enterContext(mock.patch.object(tmp_sweep, "TMP_ROOT", str(base / "default-tmp")))
        _ = self.enterContext(mock.patch.object(tmp_sweep, "SYSTEM_TEMP_ROOT", str(base / "system-tmp")))
        # A private default root exposes callers that fail to set their session roots.
        default_session = write(base / "default-session" / ENDED_SESSION / "file").parents[1]
        _ = self.enterContext(mock.patch.object(tmp_sweep, "SESSION_TEMP_ROOT", str(default_session)))
        self.live = frozenset({LIVE_SESSION})
        _ = self.enterContext(mock.patch.object(tmp_sweep, "running_session_ids", side_effect=lambda: self.live))
        docs = self.tmp.parent / "docs"
        docs.mkdir()
        _ = self.enterContext(mock.patch.object(scratch_references, "DOCS", docs))
        self.enterContext(mock.patch.dict(scratch_references.read_files, clear=True))
        self.enterContext(mock.patch.dict(scratch_references.live_files, clear=True))
        self.enterContext(mock.patch.dict(scratch_references.main_trees, clear=True))
        _ = self.enterContext(mock.patch.object(scratch_references, "repositories", return_value=()))
        self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(base / ".claude"),
                                                      "UNIT_QUEUE_STATE_DIR": str(base / "queues")}))
        # Without an issue folder and a List, the sweep keeps every session folder.
        self.issues.mkdir(parents=True)
        _ = write_list_item(record_store.list_root(), "no path")

    @property
    def issues(self) -> Path:
        return self.tmp.parent / "rust/hanadocs/issues"

    def roots(self) -> tmp_sweep.Roots:
        return tmp_sweep.default_roots(str(self.tmp), (str(self.delegate), str(self.unit)), (str(self.session_root),), (),
                                       (str(self.tmp / "scratch"),), (), (str(self.tmp / "session"),))

    def run_owner(self, run: Path, session: str) -> staff.StaffRow:
        owner = fixture_member("showrunner", name="sweep")
        unit = fixture_member("unit", name=run.name, parent=owner.id, runtime_id=session)
        _ = write(run / "progress_history_state.json", json.dumps({unit_runs.OWNER_FIELD: unit.id}))
        return unit

    def open_run(self, run: Path, session: str) -> staff.StaffRow:
        record = staff.local_snapshot()
        row = record.by_current_session(session)
        if row is None:
            state = run / unit_runs.STATE_FILE
            fields = cast(dict[str, object], json.loads(state.read_text())) if state.is_file() else {}
            identity = fields.get(unit_runs.OWNER_FIELD)
            row = record.by_id(staff.StaffId(identity)) if isinstance(identity, str) else None
        if row is None:
            runtime = session if session in (LIVE_SESSION, ENDED_SESSION) else fixture_runtime_id(session)
            row = fixture_member("showrunner", name="owner-" + session[:8], runtime_id=runtime)
        return staff.set_run(row.id, staff.OpenRun(run))

    def unreadable_sessions(self) -> None:
        self.live = None

    def recent(self, path: Path) -> None:
        os.utime(path, (self.now - 3600, self.now - 3600), follow_symlinks=False)

    def sweep(self, dry_run: bool = False) -> tmp_sweep.Sweep:
        self.plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        mode = removal_guard.ListMode.PRINT_ONLY if dry_run else self.plan
        return tmp_sweep.sweep(dry_run, self.roots(), self.now, str(self.proc), plan=mode)

    def approve(self, plan: Path) -> str:
        data = plan.read_bytes()
        top = self.tmp.parent / "build"
        guard = removal_guard.read(build_top=top, mount_reader=lambda: (Path("/"), top),
                                   names=removal_guard.KnownNames(frozenset(), frozenset()))
        output = io.StringIO()
        with mock.patch.object(removal_guard, "read", return_value=guard), redirect_stdout(output):
            self.assertEqual(removal_guard.remove_list(plan, hashlib.sha256(data).hexdigest()), 0)
        return output.getvalue()

    def assert_reviewed(self, path: Path) -> None:
        row = self.plan.rows[path]
        self.assertEqual(row.fingerprint, "")
        self.assertIn(f"kept {str(path)!r}", self.approve(self.plan.publish()))
        self.assertTrue(os.path.lexists(path))


    def assert_run_tmp_entries(self, run: Path, reason: tmp_sweep.RunKeepReason) -> None:
        idle = write(run / "tmp" / "idle" / "file").parent
        fresh = write(run / "tmp" / "fresh" / "file").parent
        self.recent(fresh / "file")
        used = write(run / "tmp" / "used" / "file").parent
        pid = 100 + len(list(self.proc.iterdir()))
        fake_process(self.proc, pid, fds=(str(used / "file"),))
        phase_idle = write(run / "phases" / "closed" / "file").parent
        phase_open = write(run / "phases" / "open" / "file").parent
        phase_parked = write(run / "phases" / "older-open" / "file").parent
        phase_named = write(run / "phases" / "adhoc" / "file").parent
        phase_fresh = write(run / "phases" / "fresh" / "file").parent
        self.recent(phase_fresh / "file")
        phase_used = write(run / "phases" / "used" / "file").parent
        phase_pid = pid + 1
        fake_process(self.proc, phase_pid, fds=(str(phase_used / "file"),))
        state_path = run / unit_runs.STATE_FILE
        state = cast(dict[str, object], json.loads(state_path.read_text())) if state_path.exists() else {}
        _ = state_path.write_text(json.dumps({**state, "open_phases": [{"id": "older-open"}, {"id": "ad hoc"}, {"id": "open"}]}))
        eligible = reason in (tmp_sweep.RunKeepReason.DIRECTOR, tmp_sweep.RunKeepReason.SESSION_WORKTREE)
        if eligible:
            with mock.patch.object(recorder_state, "read_open_phase_ids", side_effect=ValueError("fixture unreadable state")):
                kept = self.sweep(dry_run=True)
            self.assertIn(str(phase_idle), kept.kept[tmp_sweep.UNREADABLE])
            judged = next(entry for entry in tmp_sweep.judge_entries(self.roots(), self.now, str(self.proc))
                          if isinstance(entry, tmp_sweep.ClosedPhaseEntry) and entry.path == str(phase_idle))
            phases = run / "phases"
            moved = run / "saved-phases"
            _ = phases.rename(moved)
            phases.symlink_to(moved, target_is_directory=True)
            refused = tmp_sweep.Sweep()
            try:
                self.assertFalse(tmp_sweep.remove_entry(judged, refused, False))
                self.assertTrue((moved / "closed" / "file").is_file())
                self.assertIn(str(phase_idle), refused.kept["its phases parent changed"])
            finally:
                phases.unlink()
                _ = moved.rename(phases)
        if reason is tmp_sweep.RunKeepReason.SESSION_WORKTREE:
            plan = run.parent.parent.parent / "closed-phase-plan.json"
            status, output = self.command("--plan", str(plan))
            self.assertEqual(status, 0, output)
            self.assertIn(str(phase_idle), tmp_sweep.planned_removals(plan))
            self.assertTrue(phase_idle.is_dir())
            self.assertNotIn(str(phase_open), tmp_sweep.planned_removals(plan))
            self.assertTrue(phase_idle.is_dir())
        result = self.sweep()
        self.assertTrue(phase_idle.exists())
        if eligible:
            self.assert_reviewed(phase_idle)
        self.assertTrue((run / "phases").is_dir())
        self.assertTrue(phase_open.is_dir())
        self.assertTrue(phase_parked.is_dir())
        self.assertTrue(phase_named.is_dir())
        self.assertTrue(phase_fresh.is_dir())
        self.assertTrue(phase_used.is_dir())
        if eligible:
            self.assertIn(str(phase_open), result.kept[tmp_sweep.PHASE_OPEN])
            self.assertIn(str(phase_parked), result.kept[tmp_sweep.PHASE_OPEN])
            self.assertIn(str(phase_named), result.kept[tmp_sweep.PHASE_OPEN])
            self.assertIn(str(phase_fresh), result.kept[tmp_sweep.RECENT])
            self.assertIn(f"{phase_used}: pid {phase_pid} holds a file open in it", result.kept[tmp_sweep.IN_USE])
        self.assert_reviewed(idle)
        self.assertTrue(fresh.is_dir())
        self.assertTrue(used.is_dir())
        self.assertTrue((run / "tmp").is_dir())
        self.assertTrue(run.is_dir())
        self.assertIn(str(run), result.kept[reason.value])
        self.assertIn(str(fresh), result.kept[tmp_sweep.RECENT])
        self.assertIn(f"{used}: pid {pid} holds a file open in it", result.kept[tmp_sweep.IN_USE])

    def run_once(self, dry_run: bool = False) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            status = tmp_sweep.run(dry_run, self.now, self.roots(), str(self.proc))
        lines = output.getvalue().splitlines()
        if plans := [Path(line.removeprefix("removal list: ")) for line in lines if line.startswith("removal list: ")]:
            self.plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
            for line in plans[0].read_text().splitlines():
                row = removal_guard.ListedEntry.parse(line)
                self.plan.rows[row.path] = row
        return status, output.getvalue()

    def command(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with (redirect_stdout(output), redirect_stderr(output),
              mock.patch.object(tmp_sweep, "default_roots", return_value=self.roots()),
              mock.patch.object(tmp_sweep, "PROC_DIR", str(self.proc)),
              mock.patch("time.time", return_value=self.now)):
            status = tmp_sweep.main(list(arguments))
        return status, output.getvalue()

    def log(self) -> list[dict[str, object]]:
        lines = (self.state / tmp_sweep.LOG_NAME).read_text().splitlines()
        return [cast(dict[str, object], json.loads(line)) for line in lines]


class CopyTests(TmpSweepCase):
    def test_expired_lock_removal_leaves_the_fresh_lease_without_a_folder(self) -> None:
        folder = self.tmp / "scratch" / "report"
        lock = write(folder.with_name(folder.name + ".lock"))
        lease = write(folder.with_name(folder.name + ".lease.json"), "fresh lease")
        os.utime(lock, (self.now - 10 * DAY, self.now - 10 * DAY))
        self.recent(lease)

        result = self.sweep()

        self.assertEqual([entry["path"] for entry in result.review], [str(lock)])
        self.assertFalse(folder.exists())
        self.assert_reviewed(lock)
        self.assertEqual(lease.read_text(), "fresh lease")

    def test_busy_absent_copy_does_not_block_later_recovery_or_the_sweep(self) -> None:
        pair = self.tmp / "copies/pair"
        pair.mkdir(parents=True)
        first, second = pair / "a-busy", pair / "b-ready"
        for path in (first, second):
            scratch.atomic_record(scratch.removal_mark(path), {"task": "gate:recover"})
            scratch.atomic_record(scratch.cargo_removal_mark(path), [])
        with first.with_name(first.name + ".lock").open("a") as lock, redirect_stderr(io.StringIO()):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.sweep()
        self.assertNotIn(first, self.plan.rows)
        self.assertEqual(result.failed, [])
        self.assertTrue(scratch.removal_mark(first).is_file())
        self.assertTrue(scratch.cargo_removal_mark(first).is_file())
        self.assertTrue(scratch.removal_mark(second).exists())
        self.assertTrue(scratch.cargo_removal_mark(second).exists())

    now: float = 0.0

    def test_unregistered_checkout_review_does_not_call_cargo_cleanup(self) -> None:
        checkout = write(self.tmp / "old-checkout" / "file").parent
        self.now += 8 * DAY
        with mock.patch.object(scratch, "clean_cargo_outputs") as clean:
            _ = self.sweep()
            self.assert_reviewed(checkout)
        clean.assert_not_called()

    def test_review_keeps_a_folder_with_cargo_output(self) -> None:
        checkout = write(self.tmp / "kept-checkout" / "Cargo.toml").parent
        output = write(self.tmp.parent / "cargo" / "output")
        self.now += 8 * DAY
        with mock.patch.object(scratch, "clean_cargo_outputs") as clean:
            _ = self.sweep()
            self.assert_reviewed(checkout)
        clean.assert_not_called()
        self.assertTrue(output.is_file())

    def test_private_root_never_selects_the_live_copies_authority(self) -> None:
        authority_root = self.tmp.parent / "authority copies"
        with mock.patch.object(copy_record, "copies_root", return_value=authority_root) as authority:
            roots = tmp_sweep.default_roots(str(self.tmp), (), (), (), (), (), ())
        self.assertEqual(roots.copies, (str(self.tmp / "copies"),))
        self.assertNotIn(str(authority_root), roots.all())
        authority.assert_not_called()

    def test_default_root_reads_the_current_copies_authority(self) -> None:
        former = self.tmp.parent / "former copies"
        cache = self.tmp.parent / "dataclass-code"
        for name in ("first copies", "second copies"):
            authority_root = self.tmp.parent / name
            with (mock.patch.object(copy_record, "copies_root", return_value=authority_root) as authority,
                  mock.patch.object(copy_record, "FORMER_COPIES_ROOT", former),
                  mock.patch.object(tmp_sweep, "dataclass_code_root", return_value=str(cache)),
                  mock.patch.object(tmp_sweep, "TMP_ROOT", str(self.tmp))):
                roots = tmp_sweep.default_roots(str(self.tmp), run_roots=(), session_roots=(), temp_roots=(),
                                               scratch_roots=(), wide_roots=(), session_temp_roots=())
            self.assertEqual(roots.copies, (str(authority_root), str(former)))
            self.assertEqual(roots.dataclass_code, (str(cache),))
            authority.assert_called_once_with()

    def copy(self, name: str, **fields: object) -> Path:
        path = self.tmp / "copies" / "show-maker" / name
        path.mkdir(parents=True)
        record: dict[str, object] = {"task": "until:2000-01-01T0000Z", "owner_unit": "maker-unit"}
        record.update(fields)
        _ = write(path / copy_record.RECORD, json.dumps(record))
        self.enterContext(mock.patch.dict(os.environ, {"SCRATCH_COPIES_ROOT": str(self.tmp / "copies")}))
        self.now = self.now + 8 * DAY
        return path

    def test_copy_entries_are_individual_and_empty_pair_goes_after_last_copy(self) -> None:
        old = self.copy("old")
        live = self.copy("live", task="gate:live")
        result = self.sweep()
        self.assert_reviewed(old)
        self.assertTrue(live.exists())
        self.assertTrue(live.parent.exists())
        self.assertIn(str(self.tmp / "copies"), result.kept[tmp_sweep.ROOT])
        _ = write(live / copy_record.RECORD, json.dumps({"task": "until:2000-01-01T0000Z"}))
        self.now = self.now + 8 * DAY
        _ = self.sweep()
        self.assert_reviewed(live)
        self.assertTrue(live.parent.exists())
        self.assertTrue((self.tmp / "copies").is_dir())

    def test_dry_run_does_not_add_a_busy_mark_to_an_unregistered_copy(self) -> None:
        path = self.copy("unknown")
        (path / copy_record.RECORD).unlink()
        _ = self.sweep(True)
        self.assertFalse((path / scratch.BUSY).exists())

    def test_sweep_keeps_the_copy_and_its_removal_records(self) -> None:
        path = self.copy("with-intent")
        mark = scratch.removal_mark(path)
        saved = {"task": "gate:recover"}
        scratch.atomic_record(mark, saved)
        payload = write(path / "source", "keep source")
        _ = self.sweep()
        self.assertEqual(json.loads(mark.read_text()), saved)
        self.assertEqual(payload.read_text(), "keep source")

    def test_review_preserves_the_borrowed_parent(self) -> None:
        parent = self.copy("parent")
        child = self.copy("child", borrows_from=str(parent / ".git"))
        _ = self.sweep()
        self.assert_reviewed(child)
        self.assertTrue(parent.is_dir())
        self.assertTrue((child / copy_record.RECORD).is_file())

    def test_review_keeps_new_work_with_current_and_legacy_marks(self) -> None:
        for version in ("current", "legacy"):
            with self.subTest(version=version):
                path = self.copy(f"pending-{version}")
                mark = scratch.removal_mark(path)
                fields: dict[str, object] = {"task": "gate:recover"}
                if version == "current":
                    fields["removal_version"] = scratch.REMOVAL_VERSION
                scratch.atomic_record(mark, fields)
                work = write(path / "new-work.txt", "work created after the removal intent")
                _ = self.sweep()
                self.assertEqual(json.loads(mark.read_text()), fields)
                self.assertEqual(work.read_text(), "work created after the removal intent")

    def test_review_does_not_resume_partial_git_removal(self) -> None:
        path = self.copy("partial-git")
        _ = subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, capture_output=True)
        (path / ".git/HEAD").unlink()
        mark = scratch.removal_mark(path)
        scratch.atomic_record(mark, {"task": "gate:recover"})
        work = write(path / "new-work.txt", "keep work after partial deletion")
        _ = self.sweep()
        self.assertTrue(mark.is_file())
        self.assertEqual(work.read_text(), "keep work after partial deletion")

    def test_reused_path_keeps_the_new_owners_work_and_old_mark(self) -> None:
        path = self.copy("reused")
        info = path.stat()
        _ = path.rename(path.with_name("former"))
        mark = scratch.removal_mark(path)
        scratch.atomic_record(mark, {"task": "gate:recover", "copy_path": str(path),
                                     "copy_device": info.st_dev, "copy_inode": info.st_ino})
        path.mkdir()
        work = write(path / "ordinary", "new owner's work")
        _ = self.sweep()
        self.assertTrue(mark.is_file())
        self.assertEqual(work.read_text(), "new owner's work")

    def test_busy_copy_keeps_even_without_a_record_and_rechecks_before_delete(self) -> None:
        path = self.copy("busy")
        (path / copy_record.RECORD).unlink()
        with (path / ".claude-busy").open("w") as holder:
            fcntl.flock(holder, fcntl.LOCK_SH)
            result = self.sweep()
        self.assertTrue(path.is_dir())
        self.assertTrue(any("busy" in reason and str(path) in paths for reason, paths in result.kept.items()))
        _ = write(path / copy_record.RECORD, json.dumps({"task": "until:2000-01-01T0000Z"}))
        _ = self.sweep()
        self.assert_reviewed(path)

    def test_open_phase_and_unknown_records_survive_at_any_age(self) -> None:
        run = self.tmp.parent / "run"
        progress = write(run / "progress_history_state.json", json.dumps({"open_phases": [{"id": "21", "status": "active"}]}))
        live = self.copy("phase", task="phase:maker-unit/21", run_dir=str(run), phase_id="21")
        unknown = self.copy("unknown")
        _ = (unknown / copy_record.RECORD).write_text("bad json")
        self.now += 30 * DAY
        result = self.sweep(True)
        self.assertTrue(live.is_dir())
        self.assertTrue(unknown.is_dir())
        self.assertNotIn(str(live), [entry["path"] for entry in result.review])
        self.assertTrue(any("record" in reason and str(unknown) in paths for reason, paths in result.kept.items()))
        _ = progress.write_text("bad progress")
        result = self.sweep()
        self.assertTrue(live.is_dir())
        self.assertTrue(any("progress" in reason and str(live) in paths for reason, paths in result.kept.items()))

    def test_landed_copy_needs_seven_idle_days_and_readable_target(self) -> None:
        path = self.copy("landed", task="landed:maker-unit/work", land_target="origin/main",
                         source_path=str(self.tmp / "copies" / "show-maker" / "landed"))
        environment = clean_git_environment()
        for arguments in (("init", "-q"),
                          ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "base"),
                          ("remote", "add", "origin", "https://example.invalid/repo.git"),
                          ("update-ref", "refs/remotes/origin/work", "HEAD"),
                          ("update-ref", "refs/remotes/origin/main", "HEAD")):
            _ = subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True, env=environment)
        scratch.exclude_copy_metadata(path)
        self.now = time.time() + DAY
        _ = self.sweep()
        self.assertTrue(path.is_dir())
        _ = subprocess.run(["git", "-C", str(path), "update-ref", "-d", "refs/remotes/origin/main"],
                           check=True, capture_output=True, env=environment)
        self.now += 30 * DAY
        result = self.sweep()
        self.assertTrue(path.is_dir())
        self.assertTrue(any("land target" in reason and str(path) in paths for reason, paths in result.kept.items()))
        _ = subprocess.run(["git", "-C", str(path), "update-ref", "refs/remotes/origin/main", "HEAD"],
                           check=True, capture_output=True, env=environment)
        _ = self.sweep()
        self.assert_reviewed(path)

    def test_landed_dry_run_keeps_a_copy_that_needs_a_remote_check(self) -> None:
        path = self.copy("stale-landed", task="landed:maker-unit/work", land_target="origin/main",
                         source_path=str(self.tmp / "copies" / "show-maker" / "stale-landed"))
        remote = self.tmp.parent / "landed-origin.git"
        trace = self.tmp.parent / "landed.trace"
        trace.touch()
        environment = clean_git_environment() | {"GIT_ALLOW_PROTOCOL": "file"}
        for arguments in (("init", "-q"),
                          ("init", "--bare", "-q", str(remote)),
                          ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "base"),
                          ("remote", "add", "origin", str(remote)),
                          ("push", "-q", "origin", "HEAD:refs/heads/work", "HEAD:refs/heads/main"),
                          ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "published"),
                          ("push", "-q", str(remote), "HEAD:refs/heads/published")):
            _ = subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True, env=environment)
        scratch.exclude_copy_metadata(path)
        with (mock.patch.dict(os.environ, {**environment, "GIT_TRACE": str(trace)}),
              mock.patch.object(time_limit, "capture", wraps=time_limit.capture) as query):
            result = self.sweep(True)
            query.assert_not_called()
        self.assertTrue(path.is_dir())
        self.assertNotIn(str(path), [entry["path"] for entry in result.review])
        self.assertTrue(any("a remote check is needed" in reason and str(path) in paths for reason, paths in result.kept.items()))
        self.assertNotIn("built-in: git fetch ", trace.read_text())
        self.assertNotIn("built-in: git ls-remote ", trace.read_text())
        with (mock.patch.dict(os.environ, {**environment, "GIT_TRACE": str(trace)}),
              mock.patch.object(time_limit, "capture", wraps=time_limit.capture) as query):
            result = self.sweep()
            query.assert_called_once()
        self.assertIn(str(path), [entry["path"] for entry in result.review])
        self.assert_reviewed(path)
        self.assertNotIn("built-in: git fetch ", trace.read_text())

    def test_new_work_after_review_stays(self) -> None:
        path = self.copy("edited")
        _ = self.sweep()
        self.assertIn(path, self.plan.rows)
        work = write(path / "ordinary", "unsaved work")
        self.assert_reviewed(path)
        self.assertEqual(work.read_text(), "unsaved work")

    def test_borrowed_parent_stays_until_its_last_child_is_gone(self) -> None:
        parent = self.copy("parent")
        child = self.copy("child", task="gate:child", borrows_from=str(parent / ".git"))
        result = self.sweep()
        self.assertTrue(parent.is_dir())
        self.assertTrue(child.is_dir())
        self.assertTrue(any("borrow" in reason and str(parent) in paths for reason, paths in result.kept.items()))
        _ = (child / copy_record.RECORD).write_text(json.dumps({"task": "until:2000-01-01T0000Z",
                                                           "borrows_from": str(parent / ".git")}))
        _ = self.sweep()
        self.assertTrue(parent.is_dir())
        self.assert_reviewed(child)
        _ = self.sweep()
        self.assertTrue(parent.exists())
        self.assert_reviewed(child)


class IdleTests(TmpSweepCase):
    def test_unrecorded_folder_uses_the_shared_removal_age(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "lint.conf",
                                 "folder_remove_after_seconds=86400\n")
        output = write(self.tmp / "shots" / "image.png")

        result = self.sweep()

        self.assert_reviewed(output.parent)
        self.assertEqual([entry["path"] for entry in result.review], [str(output.parent)])

    def test_dry_run_keeps_stale_removal_evidence_for_a_plain_entry(self) -> None:
        path = self.tmp / "reused"
        path.mkdir()
        previous = path.stat()
        _ = path.rename(self.tmp.parent / "former")
        output = write(path / "output")
        mark = scratch.removal_mark(path)
        scratch.atomic_record(mark, {
            "task": "gate:recover", "throwaway": True, "removal_version": scratch.REMOVAL_VERSION,
            "copy_path": str(path), "copy_device": previous.st_dev, "copy_inode": previous.st_ino,
        })
        contents = mark.read_bytes()
        self.assertIsInstance(scratch.checked_removal(path), scratch.StaleRemoval)
        self.now = time.time() + 8 * DAY

        result = self.sweep(True)

        self.assertIn(str(path), [entry["path"] for entry in result.review])
        self.assertEqual(mark.read_bytes(), contents)
        self.assertTrue(output.is_file())

    def test_streamed_scan_counts_each_hard_linked_file_once(self) -> None:
        folder = self.tmp / "linked"
        source = write(folder / "first" / "output")
        second = folder / "second"
        second.mkdir()
        os.link(source, second / "copy")
        independent = write(second / "independent")

        result = tmp_sweep.last_change(str(folder), tmp_sweep.Limit(self.now - DAY, tmp_sweep.RECENT))

        self.assertIsInstance(result, tuple)
        assert isinstance(result, tuple)
        self.assertEqual(result[1], (source.stat().st_blocks + independent.stat().st_blocks) * 512)

    def test_an_idle_entry_goes_and_a_recent_one_stays(self) -> None:
        self.now: float = time.time() + 8 * DAY
        idle = write(self.tmp / "shots" / "1.png")
        loose = write(self.tmp / "notes.txt")
        busy = write(self.tmp / "trace" / "deep" / "run.json")
        self.recent(busy)
        result = self.sweep()
        self.assert_reviewed(idle.parent)
        self.assert_reviewed(loose)
        self.assertTrue(busy.is_file())
        self.assertEqual(result.kept[tmp_sweep.RECENT], [str(self.tmp / "trace")])
        self.assertEqual(sorted(entry["path"] for entry in result.review),
                         [str(self.tmp / "notes.txt"), str(self.tmp / "shots")])

    def test_a_folders_own_time_does_not_count_unless_it_is_empty(self) -> None:
        self.now = time.time() + 8 * DAY
        touched = write(self.tmp / "touched" / "old.txt").parent
        self.recent(touched)
        empty = self.tmp / "empty"
        empty.mkdir()
        self.recent(empty)
        _ = self.sweep()
        self.assert_reviewed(touched)
        self.assertTrue(empty.is_dir())

    def test_a_link_out_of_an_entry_is_not_followed(self) -> None:
        self.now = time.time() + 8 * DAY
        outside = write(self.tmp.parent / "outside" / "kept")
        (write(self.tmp / "links" / "file").parent / "out").symlink_to(outside.parent)
        (self.tmp / "loose-link").symlink_to(outside)
        _ = self.sweep()
        self.assert_reviewed(self.tmp / "links")
        self.assertTrue((self.tmp / "loose-link").is_symlink())
        self.assertTrue(outside.is_file())

    def test_a_read_only_folder_is_deleted(self) -> None:
        self.now = time.time() + 8 * DAY
        locked = write(self.tmp / "store" / "nix" / "file").parent
        locked.chmod(0o500)
        self.addCleanup(lambda: locked.chmod(0o700) if locked.exists() else None)
        result = self.sweep()
        self.assertEqual(result.failed, [])
        self.assert_reviewed(self.tmp / "store")

    def test_an_entry_that_cannot_be_read_stays(self) -> None:
        hidden = write(self.tmp / "hidden" / "inner" / "file").parent
        hidden.chmod(0o000)
        self.addCleanup(hidden.chmod, 0o700)
        result = self.sweep()
        self.assertTrue((self.tmp / "hidden").is_dir())
        self.assertEqual(result.kept[tmp_sweep.UNREADABLE], [str(self.tmp / "hidden")])

    def test_a_dry_run_deletes_nothing_and_logs_nothing(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "shots" / "1.png")
        status, output = self.run_once(dry_run=True)
        self.assertEqual(status, 0)
        self.assertTrue(idle.is_file())
        self.assertIn(f"tmp sweep: review {self.tmp / 'shots'} (0.0 GiB), last changed ", output)
        self.assertFalse((self.state / tmp_sweep.LOG_NAME).exists())


class NextestLogRetentionTests(TmpSweepCase):
    def test_mac_sweep_keeps_recent_open_and_unrelated_logs(self) -> None:
        logs = Path.home() / nextest_log.DIRECTORY
        expired = write(logs / "nextest.00000001")
        recent = write(logs / "nextest.00000002")
        opened = write(logs / "nextest.00000003")
        unrelated = write(logs / "other.log")
        linked = logs / "nextest.00000004"
        linked.symlink_to(unrelated)
        folder = logs / "nextest.00000005"
        folder.mkdir()
        old = self.now - 3 * DAY
        for path in (expired, opened, unrelated, linked, folder):
            os.utime(path, (old, old), follow_symlinks=False)
        host = conf.local_host_key_name()
        _ = conf.path("mac_test").write_text(f"# whole: 1..\n{nextest_log.RETENTION_DAYS}.{host}=2\n")
        scan = ("printf", "%s", f"p41\nf4\naw\nn{opened}\n")
        with mock.patch.object(tmp_sweep, "LSOF", scan):
            result = tmp_sweep.Sweep()
            tmp_sweep.remove_expired_nextest_logs(logs, self.now, True, result)
            self.assertEqual([row["path"] for row in result.review], [str(expired)])
            self.assertFalse((Path.home() / removal_guard.LIST_DIRECTORY).exists())
            plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
            result = tmp_sweep.Sweep()
            tmp_sweep.remove_expired_nextest_logs(logs, self.now, False, result, plan=plan)
        self.plan = plan
        self.assertEqual(set(self.plan.rows), {expired})
        self.assert_reviewed(expired)
        for path in (recent, opened, unrelated, linked, folder):
            self.assertTrue(path.exists(), path)
        self.assertEqual(result.kept[tmp_sweep.IN_USE], [str(opened)])

    def test_mac_sweep_keeps_a_log_locked_after_the_process_scan(self) -> None:
        logs = Path.home() / nextest_log.DIRECTORY
        expired = write(logs / "nextest.00000001")
        _ = write_config_fixture(conf.path("mac_test"))
        old = self.now - nextest_log.retention_days() * DAY - 1
        os.utime(expired, (old, old))
        self.plan: removal_guard.RemovalList = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        result = tmp_sweep.Sweep()
        with ExitStack() as readers:
            def scan(*_args: object, **_kwargs: object) -> tmp_sweep.ProcessUsesKnown:
                reader = readers.enter_context(expired.open("rb"))
                fcntl.flock(reader, fcntl.LOCK_SH)
                return tmp_sweep.ProcessUsesKnown([])

            with mock.patch.object(tmp_sweep, "lsof_paths", side_effect=scan):
                tmp_sweep.remove_expired_nextest_logs(logs, self.now, False, result, plan=self.plan)
            self.assertTrue(expired.is_file())
            self.assertEqual(result.kept, {tmp_sweep.IN_USE: [str(expired)]})
            self.assertEqual(self.plan.rows, {})
        with mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([])):
            tmp_sweep.remove_expired_nextest_logs(logs, self.now, False, result, plan=self.plan)
        self.assert_reviewed(expired)

    def test_incomplete_mac_process_scan_keeps_expired_logs(self) -> None:
        logs = Path.home() / nextest_log.DIRECTORY
        expired = write(logs / "nextest.00000001")
        _ = write_config_fixture(conf.path("mac_test"))
        old = self.now - nextest_log.retention_days() * DAY - 1
        os.utime(expired, (old, old))
        incomplete = subprocess.CompletedProcess(tmp_sweep.LSOF, 1, "p41\nf4\nn/other\n", "")
        result = tmp_sweep.Sweep()
        with mock.patch.object(subprocess, "run", return_value=incomplete):
            tmp_sweep.remove_expired_nextest_logs(logs, self.now, False, result)
        self.assertTrue(expired.is_file())
        self.assertEqual(result.kept, {tmp_sweep.NO_PROC: [str(expired)]})


class RemovalGuardTests(TmpSweepCase):
    def test_cli_rejects_an_extra_temporary_root(self) -> None:
        target = self.tmp.parent / "outside"
        with mock.patch.object(tmp_sweep, "run") as run, redirect_stderr(io.StringIO()) as error:
            self.assertEqual(tmp_sweep.main(["--temp-root", str(target)]), 2)
        run.assert_not_called()
        self.assertIn("usage: tmp_sweep.py", error.getvalue())

    def test_home_scan_keeps_top_level_folders_and_files(self) -> None:
        home = Path.home()
        candidate = write(home / "ordinary" / "file")
        _ = write(candidate.parent / copy_record.RECORD, '{"task":"gate:fixture"}')
        loose = write(home / "ordinary-file")
        roots = tmp_sweep.Roots((str(home),), (), ())
        plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        self.plan: removal_guard.RemovalList = plan
        _ = tmp_sweep.sweep(False, roots, self.now + 8 * DAY, str(self.proc), plan=self.plan)
        self.assert_reviewed(candidate.parent)
        self.assert_reviewed(loose)


class OwnerEndTests(TmpSweepCase):
    now: float = 0.0

    def test_unknown_folder_waits_seven_days_and_logs_why(self) -> None:
        for hours in (5, 6 * 24, 8 * 24):
            with self.subTest(hours=hours):
                folder = write(self.tmp / f"backup-{hours}" / "wip.patch").parent
                self.now = time.time() + hours * 3600
                result = self.sweep()
                logged = tmp_sweep.record(result, self.now, tmp_sweep.NOT_ENDED)
                if hours < 7 * 24:
                    self.assertTrue(folder.exists())
                    self.assertIn(str(folder), logged["kept_paths"][
                        "no record proves its owner ended, and it changed in the last 7 days"])
                else:
                    self.assertTrue(folder.exists())
                    self.assert_reviewed(folder)

    def test_old_unknown_folder_in_use_stays(self) -> None:
        folder = write(self.tmp / "backup" / "files.tar").parent
        fake_process(self.proc, 10, cwd=str(folder))
        self.now = time.time() + 8 * DAY
        result = self.sweep()
        self.assertTrue(folder.exists())
        self.assertIn(str(folder) + ": pid 10 works in it", result.kept[tmp_sweep.IN_USE])

    def test_run_without_end_evidence_waits_seven_days(self) -> None:
        folder = write(self.unit / "unknown-run" / "board.log").parent
        _ = write(folder / "director", ENDED_SESSION)
        self.now = time.time() + 5 * 3600
        result = self.sweep()
        self.assertTrue(folder.exists())
        self.assertIn(str(folder), result.kept[
            "no record proves its owner ended, and it changed in the last 7 days"])
        self.now = self.now + 8 * DAY
        result = self.sweep()
        self.assert_reviewed(folder)
        self.assertEqual(result.review[0].get("reason"),
                         "no record proves its owner ended; unchanged for 7 days and unused")


    def test_top_level_file_and_link_wait_but_tempfile_does_not(self) -> None:
        file = write(self.tmp / "backup.patch")
        link = self.tmp / "backup-link"
        link.symlink_to(file)
        temporary = write(self.tmp / "tmpabcdefgh" / "file").parent
        self.now = time.time() + 5 * 3600
        _ = self.sweep()
        self.assertTrue(file.exists())
        self.assertTrue(link.is_symlink())
        self.assert_reviewed(temporary)
        self.now = self.now + 8 * DAY
        _ = self.sweep()
        self.assert_reviewed(file)
        self.assert_reviewed(link)


class ProcessUseTests(TmpSweepCase):
    def test_an_entry_a_process_works_in_holds_open_or_maps_stays(self) -> None:
        self.now: float = time.time() + 8 * DAY
        worked = write(self.tmp / "worked" / "a").parent
        held = write(self.tmp / "held" / "deep" / "log")
        mapped = write(self.tmp / "mapped" / "lib.so")
        loose = write(self.tmp / "loose.txt")
        idle = write(self.tmp / "idle" / "a").parent
        fake_process(self.proc, 10, cwd=str(worked / "sub"))
        fake_process(self.proc, 11, fds=("/dev/null", f"{loose} (deleted)", str(held)))
        fake_process(self.proc, 12, maps=f"7f00-7f01 r-xp 00000000 00:1f 42   {mapped}\n")
        result = self.sweep()
        for path in (worked, held, mapped, loose):
            self.assertTrue(path.exists(), path)
        self.assert_reviewed(idle)
        self.assertEqual(sorted(result.kept[tmp_sweep.IN_USE]), [
            f"{self.tmp / 'held'}: pid 11 holds a file open in it",
            f"{loose}: pid 11 holds a file open in it",
            f"{self.tmp / 'mapped'}: pid 12 maps a file in it",
            f"{worked}: pid 10 works in it",
        ])

    def test_with_no_proc_and_no_lsof_nothing_goes(self) -> None:
        idle = write(self.tmp / "idle" / "a")
        self.proc.rmdir()
        with mock.patch.object(tmp_sweep, "LSOF", (str(self.tmp.parent / "no-lsof"),)):
            result = self.sweep()
        self.assertTrue(idle.is_file())
        self.assertEqual(result.review, [])
        reason, = (reason for reason, paths in result.kept.items() if str(self.tmp / "idle") in paths)
        self.assertTrue(reason.startswith("cannot run lsof: "), reason)


    def test_with_no_proc_an_lsof_scan_shows_which_processes_use_an_entry(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "idle" / "a")
        used = write(self.tmp / "used" / "a")
        self.proc.rmdir()
        lines = f"p42\\nfcwd\\nn{used.parent}\\nf3\\nn/elsewhere\\n"
        with mock.patch.object(tmp_sweep, "LSOF", ("printf", lines)):
            result = self.sweep()
        self.assert_reviewed(idle.parent)
        self.assertTrue(used.is_file())
        self.assertEqual(result.kept[tmp_sweep.IN_USE], [f"{used.parent}: pid 42 works in it"])

    def test_process_scan_distinguishes_known_empty_from_unavailable(self) -> None:
        known = tmp_sweep.process_paths(str(self.proc), str(self.tmp) + os.sep)
        self.assertIsInstance(known, tmp_sweep.ProcessUsesKnown)
        assert isinstance(known, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(known.paths, [])
        unavailable = tmp_sweep.process_paths(str(self.proc / "missing"), str(self.tmp) + os.sep)
        self.assertIsInstance(unavailable, tmp_sweep.ProcessUsesUnavailable)
        fake_process(self.proc, 17, cwd=str(self.tmp / "used"))
        used = tmp_sweep.process_paths(str(self.proc), str(self.tmp) + os.sep)
        assert isinstance(used, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(used.paths, [(str(self.tmp / "used"), 17, "works in it")])

    def test_process_scan_can_include_root_and_executable(self) -> None:
        fake_caller_capabilities(self.proc)
        root = self.tmp / "root"
        executable = self.tmp / "bin/tool"
        fake_process(self.proc, 17)
        process = self.proc / "17"
        fake_process_status(process, "S")
        (process / "root").symlink_to(root)
        (process / "exe").symlink_to(executable)
        used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertIsInstance(used, tmp_sweep.ProcessUsesKnown)
        assert isinstance(used, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(used.paths, [(str(root), 17, tmp_sweep.ROOTS_IN), (str(executable), 17, tmp_sweep.MAPS_FILE)])
        self.assertEqual(used.unreadable_process_pids, ())

    def test_process_scan_skips_a_zombie(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17, cwd=str(self.tmp))
        process = self.proc / "17"
        fake_process_status(process, "Z")
        leader = process / "task/17"
        leader.mkdir(parents=True)
        fake_process_status(leader, "Z")
        with mock.patch.object(os, "readlink", side_effect=AssertionError("read a zombie path")):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([]))

    def test_process_scan_reads_the_working_directories_of_live_threads(self) -> None:
        fake_caller_capabilities(self.proc)
        process = self.proc / "17"
        (process / "fd").mkdir(parents=True)
        (process / "cwd").symlink_to("/")
        (process / "root").symlink_to("/")
        targets = [self.tmp / "worker-18", self.tmp / "worker-19"]
        for tid, state, cwd in ((17, "Z", self.tmp / "leader"), (18, "S", targets[0]), (19, "R", targets[1])):
            task = process / "task" / str(tid)
            (task / "fd").mkdir(parents=True)
            fake_process_status(task, state)
            (task / "cwd").symlink_to(cwd)
            (task / "root").symlink_to("/")
        for leader_state in ("Z", "S"):
            with self.subTest(leader_state=leader_state):
                fake_process_status(process, leader_state, threads=3)
                used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
                assert isinstance(used, tmp_sweep.ProcessUsesKnown)
                self.assertEqual(sorted(used.paths), [(str(cwd), 17, tmp_sweep.WORKS_IN) for cwd in targets])
                self.assertEqual(used.unreadable_process_pids, ())

        for folder in (self.proc / "self", process, process / "task/18", process / "task/19"):
            (folder / "ns").mkdir()
            (folder / "ns/mnt").symlink_to(f"mnt:[{folder.name}]")
            _ = (folder / "mountinfo").write_text("1 0 8:1 / / rw - ext4 disk rw\n")
        for tid in ("18", "19"):
            _ = (process / "task" / tid / "mountinfo").write_text(f"2 1 8:1 {self.tmp} /box rw - ext4 disk rw\n")
        used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        assert isinstance(used, tmp_sweep.ProcessUsesKnown)
        self.assertEqual([row for row in used.paths if row[2] == tmp_sweep.SEALED_MOUNT],
                         [(str(self.tmp), 17, tmp_sweep.SEALED_MOUNT)])

    def test_process_scan_reads_a_live_threads_own_root_and_descriptors(self) -> None:
        fake_caller_capabilities(self.proc)
        folder = self.tmp / "old"
        unrelated = self.tmp / "old-backup"
        fake_process(self.proc, 17, fds=(str(unrelated),))
        process = self.proc / "17"
        (process / "root").symlink_to("/")
        fake_process_status(process, "S", threads=3)
        fake_process(process / "task", 18, fds=(str(folder / "held"),))
        fake_process(process / "task", 19)
        for tid in (18, 19):
            task = process / "task" / str(tid)
            fake_process_status(task, "S")
            (task / "root").symlink_to(self.tmp / "separate-root" if tid == 19 else "/")
        uses = tmp_sweep.process_paths(
            str(self.proc), (str(folder), str(self.tmp / "separate-root")), require_readable_user_processes=True)
        assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(uses.unreadable_process_pids, ())
        self.assertCountEqual(uses.paths, [
            (str(unrelated), 17, tmp_sweep.HOLDS_FILE),
            (str(folder / "held"), 17, tmp_sweep.HOLDS_FILE),
            (str(self.tmp / "separate-root"), 17, tmp_sweep.ROOTS_IN),
        ])
        with mock.patch.object(os, "readlink", wraps=os.readlink) as readlink:
            first_use = tmp_sweep.process_paths(str(self.proc), str(folder), require_readable_user_processes=True,
                                                stop_after_first_use=True)
        self.assertEqual(first_use, tmp_sweep.ProcessUsesKnown([
            (str(folder / "held"), 17, tmp_sweep.HOLDS_FILE),
        ]))
        matching_read = mock.call(os.fsencode(process / "task/18/fd/0"))
        self.assertEqual(readlink.call_args_list.count(matching_read), 1)
        self.assertEqual(readlink.call_args_list[-1], matching_read)

    def test_failed_thread_descriptor_read_makes_the_process_scan_incomplete(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17)
        process = self.proc / "17"
        (process / "root").symlink_to("/")
        fake_process_status(process, "S", threads=2)
        fake_process(process / "task", 18)
        task = process / "task/18"
        fake_process_status(task, "S")
        (task / "root").symlink_to("/")
        (task / "fd/3").touch()
        uses = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertEqual(uses, tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(17,)))

    def test_a_thread_with_an_extra_permitted_capability_hides_its_process(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17)
        process = self.proc / "17"
        (process / "root").symlink_to("/")
        fake_process_status(process, "S", threads=2)
        fake_process(process / "task", 18)
        task = process / "task/18"
        (task / "root").symlink_to("/")
        _ = (task / "comm").write_text("fixture-thread\n")
        readlink = os.readlink

        def refuse_thread(path: AnyStr) -> AnyStr:
            if os.fsencode(task) in os.fsencode(path):
                raise PermissionError(EACCES, "denied")
            return readlink(path)

        for capabilities, expected in (
            (0b0001, tmp_sweep.ProcessUsesKnown([], unreadable_cwd_pids=(17,), kernel_hidden=(
                tmp_sweep.KernelHiddenProcess(17, "fixture-thread"),))),
            (0, tmp_sweep.ProcessUsesKnown([], unreadable_cwd_pids=(17,), unreadable_process_pids=(17,))),
        ):
            with self.subTest(capabilities=capabilities), mock.patch.object(os, "readlink", side_effect=refuse_thread):
                fake_process_status(task, "S", capabilities=capabilities)
                uses = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
                self.assertEqual(uses, expected)

    def test_fake_proc_never_compares_kernel_resources(self) -> None:
        (self.proc / "self").symlink_to(str(os.getpid()))
        held = str(self.tmp / "held")
        fake_process(self.proc, 17, fds=(held,))
        process = self.proc / "17"
        (process / "root").symlink_to("/")
        (process / "exe").symlink_to(sys.executable)
        fake_process_status(process, "S", threads=2)
        fake_process(process / "task", 18, fds=(held,))
        (process / "task/18/root").symlink_to("/")

        for descriptors, count in (
            (tmp_sweep.NoWorkerDescriptors.NONE, 2),
            (tmp_sweep.WorkerRemovalDescriptors(17, frozenset({0})), 1),
        ):
            with (self.subTest(descriptors=descriptors),
                  mock.patch.object(tmp_sweep, "_kcmp_syscall", return_value=None) as kcmp):
                uses = tmp_sweep.process_paths(str(self.proc), str(self.tmp), worker_fds=descriptors)
            kcmp.assert_not_called()
            self.assertEqual(uses, tmp_sweep.ProcessUsesKnown([(held, 17, tmp_sweep.HOLDS_FILE)] * count))

    def test_process_scan_reports_a_cwd_link_owned_by_another_user(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17, cwd=str(self.tmp))
        process = self.proc / "17"
        fake_process_status(process, "S")
        _ = (process / "comm").write_text("fixture-monitor\n")
        with (mock.patch.object(os, "lstat", return_value=mock.Mock(st_uid=os.geteuid() + 1)) as ownership,
              mock.patch.object(os, "readlink", side_effect=PermissionError(EACCES, "denied"))):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        ownership.assert_called_once_with(str(process / "cwd"))
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown(
            [], unreadable_cwd_pids=(17,), kernel_hidden=(tmp_sweep.KernelHiddenProcess(17, "fixture-monitor"),)))
        self.assertEqual(tmp_sweep.process_paths(str(self.proc), str(self.tmp)),
                         tmp_sweep.ProcessUsesKnown([(str(self.tmp), 17, tmp_sweep.WORKS_IN)]))

    def test_process_scan_checks_readable_paths_of_a_non_dumpable_process(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17, cwd=str(self.tmp))
        fake_process_status(self.proc / "17", "S")
        with mock.patch.object(os, "lstat", return_value=mock.Mock(st_uid=os.geteuid() + 1)) as ownership:
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        ownership.assert_not_called()
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([(str(self.tmp), 17, tmp_sweep.WORKS_IN)]))

    def test_process_scan_preserves_readable_paths_when_the_kernel_hides_other_paths(self) -> None:
        fake_caller_capabilities(self.proc)
        mapped = self.tmp / "mapped"
        fake_process(self.proc, 17, cwd=str(self.tmp), maps=f"00-01 r--p 0 00:1 1 {mapped}\n")
        process = self.proc / "17"
        fake_process_status(process, "S")
        _ = (process / "comm").write_text("fixture-monitor\n")
        with (mock.patch.object(os, "lstat", return_value=mock.Mock(st_uid=os.geteuid() + 1)),
              mock.patch.object(os, "readlink", side_effect=PermissionError(EACCES, "denied"))):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown(
            [(str(mapped), 17, tmp_sweep.MAPS_FILE)], unreadable_cwd_pids=(17,),
            kernel_hidden=(tmp_sweep.KernelHiddenProcess(17, "fixture-monitor"),)))

    def test_process_scan_matches_invalid_utf8_in_mapped_paths_and_link_targets(self) -> None:
        fake_caller_capabilities(self.proc)
        folder = os.fsencode(self.tmp / "cache") + b"-\xff"
        mapped = folder + b"/library.so"
        held = folder + b"/data"
        fake_process(self.proc, 17, fds=(os.fsdecode(held),))
        process = self.proc / "17"
        fake_process_status(process, "S")
        _ = (process / "maps").write_bytes(b"00-01 r--p 0 00:1 1 " + mapped + b"\n")
        used = tmp_sweep.process_paths(str(self.proc), os.fsdecode(folder), require_readable_user_processes=True)
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([
            (os.fsdecode(held), 17, tmp_sweep.HOLDS_FILE),
            (os.fsdecode(mapped), 17, tmp_sweep.MAPS_FILE),
        ]))

    def test_process_scan_matches_newlines_and_literal_escapes_in_mapped_paths(self) -> None:
        fake_caller_capabilities(self.proc)
        newline = self.tmp / "first\nsecond"
        literal = self.tmp / r"first\012second"
        fake_process(self.proc, 17)
        process = self.proc / "17"
        fake_process_status(process, "S")
        mixed = self.tmp / ("first\nsecond" + r"\012third")
        mixed_reverse = self.tmp / (r"first\012second" + "\nthird")
        for target, printed in ((newline, literal), (literal, literal),
                                (mixed, self.tmp / r"first\012second\012third"),
                                (mixed_reverse, self.tmp / r"first\012second\012third")):
            with self.subTest(target=target):
                _ = (process / "maps").write_bytes(
                    b"00-01 r--p 0 00:1 1 " + os.fsencode(printed / "library.so") + b"\n")
                self.assertEqual(
                    tmp_sweep.process_paths(str(self.proc), str(target), require_readable_user_processes=True),
                    tmp_sweep.ProcessUsesKnown([(str(target / "library.so"), 17, tmp_sweep.MAPS_FILE)]),
                )

    def test_process_scan_keeps_both_meanings_of_the_deleted_suffix(self) -> None:
        fake_caller_capabilities(self.proc)
        live = self.tmp / "port-gate-tree-old (deleted)"
        stripped = self.tmp / "port-gate-tree-old"
        fake_process(self.proc, 17, cwd=str(live), fds=(str(live),))
        process = self.proc / "17"
        fake_process_status(process, "S")
        (process / "root").symlink_to(live)
        uses = tmp_sweep.process_paths(str(self.proc), str(stripped), require_readable_user_processes=True)
        self.assertEqual(uses, tmp_sweep.ProcessUsesKnown([
            (str(path), 17, how)
            for how in (tmp_sweep.WORKS_IN, tmp_sweep.ROOTS_IN, tmp_sweep.HOLDS_FILE)
            for path in (live, stripped)
        ]))

    def test_process_scan_reports_unexpanded_escape_sequences(self) -> None:
        fake_caller_capabilities(self.proc)
        raw = self.tmp / ("start" + r"\012end" * 5)
        fake_process(self.proc, 17, fds=(str(raw),))
        fake_process_status(self.proc / "17", "S")
        for strict in (False, True):
            with self.subTest(strict=strict):
                self.assertEqual(
                    tmp_sweep.process_paths(str(self.proc), str(self.tmp / "old"),
                                            require_readable_user_processes=strict),
                    tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(17,)),
                )

    def test_process_scan_reports_a_process_with_an_extra_permitted_capability(self) -> None:
        fake_caller_capabilities(self.proc, 0b1010)
        fake_process(self.proc, 17, cwd=str(self.tmp))
        process = self.proc / "17"
        fake_process_status(process, "S", capabilities=0b0011)
        _ = (process / "comm").write_text("fixture-capable\n")
        with mock.patch.object(os, "readlink", side_effect=PermissionError(EACCES, "denied")):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown(
            [], unreadable_cwd_pids=(17,), kernel_hidden=(tmp_sweep.KernelHiddenProcess(17, "fixture-capable"),)))

    def test_removal_scan_is_complete_beside_system_and_capable_processes(self) -> None:
        fake_caller_capabilities(self.proc, 0b1010)
        system = 17
        fake_process(self.proc, system, cwd=str(self.tmp))
        other = os.geteuid() + 1
        _ = (self.proc / str(system) / "status").write_text(
            f"State:\tS\nUid:\t{other}\t{other}\t{other}\t{other}\nCapPrm:\t0\nThreads:\t1\n")
        capable = 18
        fake_process(self.proc, capable, cwd=str(self.tmp))
        fake_process_status(self.proc / str(capable), "S", capabilities=0b0011)
        _ = (self.proc / str(capable) / "comm").write_text("fixture-capable\n")
        user = 19
        fake_process(self.proc, user, cwd=str(self.tmp / "other"))
        fake_process_status(self.proc / str(user), "S")
        read_link = os.readlink
        hidden = tuple(os.fsencode(self.proc / str(pid)) + b"/" for pid in (system, capable))

        def denied(path: AnyStr) -> AnyStr:
            if os.fsencode(path).startswith(hidden):
                raise PermissionError(EACCES, "denied")
            return read_link(path)

        with (mock.patch.object(tmp_sweep, "PROC_DIR", str(self.proc)), mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(os, "readlink", side_effect=denied)):
            self.assertIn(f"pid {system}: ",
                          tmp_sweep.process_scan_failure(tmp_sweep.process_paths(str(self.proc), str(self.tmp))))
            uses = tmp_sweep.removal_process_paths(str(self.tmp / "folder"))
            sweep_uses = tmp_sweep.process_uses_with_lsof(str(self.proc), str(self.tmp / "folder"))
        self.assertEqual(uses, tmp_sweep.ProcessUsesKnown(
            [], unreadable_cwd_pids=(capable,), kernel_hidden=(tmp_sweep.KernelHiddenProcess(capable, "fixture-capable"),)))
        self.assertEqual(sweep_uses, uses)
        self.assertEqual(tmp_sweep.process_scan_failure(uses), "")
        self.assertEqual(tmp_sweep.process_scan_failure(
            tmp_sweep.ProcessUsesKnown([], unreadable_cwd_pids=(user,))),
            f"{tmp_sweep.PROCESS_SCAN_INCOMPLETE}: pid {user}: its working directory cannot be read")

    def test_process_scan_distinguishes_denied_paths_from_vanished_paths(self) -> None:
        fake_caller_capabilities(self.proc, 0b1010)
        fake_process(self.proc, 17)
        process = self.proc / "17"
        fake_process_status(process, "S", capabilities=0b0010)
        for failure, unreadable in ((PermissionError(EACCES, "denied"), (17,)), (FileNotFoundError("gone"), ())):
            with self.subTest(failure=failure), mock.patch.object(os, "readlink", side_effect=failure):
                used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
            self.assertIsInstance(used, tmp_sweep.ProcessUsesKnown)
            assert isinstance(used, tmp_sweep.ProcessUsesKnown)
            self.assertEqual(used.unreadable_process_pids, unreadable)
            self.assertEqual(used.kernel_hidden, ())
        for folder in (self.proc / "self", process):
            (folder / "ns").mkdir()
            (folder / "ns/mnt").symlink_to(f"mnt:[{folder.name}]")
        _ = (self.proc / "self/mountinfo").write_text("1 0 8:1 / / rw - ext4 disk rw\n")
        table = process / "mountinfo"
        _ = (process / "stat").write_text("17 (box) S " + "0 " * 18 + "42 0 0\n")
        (process / "exe").symlink_to("/bin/tool")
        (process / "root").symlink_to("/")
        _ = table.write_text(f"2 1 8:1 {self.tmp} /box rw - ext4 disk rw\n" +
                             "3 1 0:4 net:[4026532000] /net rw - nsfs nsfs rw\n")
        used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        assert isinstance(used, tmp_sweep.ProcessUsesKnown)
        with self.subTest("nsfs"):
            self.assertEqual(used.paths, [(str(self.tmp), 17, tmp_sweep.SEALED_MOUNT)])
        (process / "task").mkdir()
        (process / "task/17").symlink_to(process)
        read_bytes = Path.read_bytes

        def exiting_process(path: Path) -> bytes:
            if path == table:
                raise OSError(EINVAL, "no namespace")
            return read_bytes(path)

        with mock.patch.object(Path, "read_bytes", exiting_process):
            with self.subTest("checkout EINVAL"):
                self.assertEqual(checkout_safety.linux_process_directories(self.proc),
                                 checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(17, Path("/")),)))
            with self.subTest("sweep EINVAL"):
                used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
                self.assertEqual(used, tmp_sweep.ProcessUsesKnown([]))

        _ = table.write_text("broken mount table\n")
        used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        assert isinstance(used, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(used.unreadable_process_pids, (17,))
        _ = table.write_bytes(b"")
        self.assertEqual(tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True),
                         tmp_sweep.ProcessUsesKnown([]))
        table.unlink()
        (process / "maps").unlink()
        (process / "maps").mkdir()
        used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertIsInstance(used, tmp_sweep.ProcessUsesKnown)
        assert isinstance(used, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(used.unreadable_process_pids, (17,))

    def test_missing_descriptor_data_keeps_a_live_process_incomplete(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17)
        fake_process(self.proc, 18, fds=(str(self.tmp / "held"),))
        fake_process(self.proc, 19, fds=(str(self.tmp / "closed"),))
        fake_process(self.proc, 20, fds=(str(self.tmp / "unreadable"),))
        for pid in (17, 18, 19, 20):
            fake_process_status(self.proc / str(pid), "S")
        (self.proc / "17/fd").rmdir()
        readlink = os.readlink

        def read_descriptor(path: bytes) -> bytes:
            if path == os.fsencode(self.proc / "18/fd/0"):
                raise FileNotFoundError("descriptor cannot be read")
            if path == os.fsencode(self.proc / "19/fd/0"):
                _ = (self.proc / "19").rename(self.proc / "exited")
                raise FileNotFoundError("the process exited")
            if path == os.fsencode(self.proc / "20/root"):
                raise OSError(EIO, "cannot read the process root")
            if path == os.fsencode(self.proc / "20/fd/0"):
                _ = (self.proc / "20").rename(self.proc / "exited-with-error")
                raise FileNotFoundError("the process exited")
            return readlink(path)

        _ = (self.proc / "18/comm").write_text("fixture-reader\n")
        with mock.patch.object(os, "readlink", side_effect=read_descriptor):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        # Pid 20 ended after its failed read, so it uses nothing.
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(17, 18)))
        assert isinstance(used, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(used.incomplete_reasons, {
            17: "pid 17: a file descriptor could not be read",
            18: "pid 18 (fixture-reader): a file descriptor could not be read",
        })
        self.assertEqual(tmp_sweep.process_scan_failure(used),
                         "process use scan is incomplete: pid 17: a file descriptor could not be read")

    def test_a_descriptor_number_that_opens_again_during_the_read_is_read_again(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17, fds=(str(self.tmp / "held"),))
        readlink = os.readlink
        descriptor = os.fsencode(self.proc / "17/fd/0")
        reads: list[bytes] = []

        def reopen_descriptor(path: bytes) -> bytes:
            if path == descriptor:
                reads.append(path)
                if len(reads) == 1:
                    raise FileNotFoundError("the descriptor closed, and the number opened again")
            return readlink(path)

        with mock.patch.object(os, "readlink", side_effect=reopen_descriptor):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([(str(self.tmp / "held"), 17, tmp_sweep.HOLDS_FILE)]))
        self.assertEqual(len(reads), 2)

    def test_a_task_that_ends_after_a_failed_read_keeps_the_scan_complete(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17)
        process = self.proc / "17"
        fake_process_status(process, "S", threads=2)
        (process / "root").symlink_to("/")
        fake_process(process / "task", 18)
        thread = process / "task/18"
        fake_process_status(thread, "R")
        readlink = os.readlink

        def exiting_thread(path: AnyStr) -> AnyStr:
            # An exiting task has released its memory and folders: its links refuse or are gone.
            if os.fsencode(thread) in os.fsencode(path):
                fake_process_status(thread, "Z")
                raise PermissionError(EACCES, "denied") if os.fsencode(path).endswith(b"cwd") else FileNotFoundError("gone")
            return readlink(path)

        with mock.patch.object(os, "readlink", side_effect=exiting_thread):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), user_processes_only=True,
                                           classify_fd_access=False)
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([]))
        self.assertEqual(tmp_sweep.process_scan_failure(used), "")

    def test_a_descriptor_that_closes_during_the_scan_keeps_the_scan_complete(self) -> None:
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17, fds=(str(self.tmp / "other"), str(self.tmp / "held")))
        fake_process_status(self.proc / "17", "S")
        readlink = os.readlink
        closing = os.fsencode(self.proc / "17/fd/0")

        def close_descriptor(path: bytes) -> bytes:
            if path == closing:
                (self.proc / "17/fd/0").unlink()
                raise FileNotFoundError("the descriptor closed")
            return readlink(path)

        with mock.patch.object(os, "readlink", side_effect=close_descriptor):
            used = tmp_sweep.process_paths(str(self.proc), str(self.tmp), require_readable_user_processes=True)
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([(str(self.tmp / "held"), 17, tmp_sweep.HOLDS_FILE)]))

    def test_worker_removal_descriptors_are_ignored_only_for_the_worker(self) -> None:
        fake_caller_capabilities(self.proc)
        held = str(self.tmp / "held")
        for pid in (17, 18):
            fake_process(self.proc, pid, fds=(held,))
            fake_process_status(self.proc / str(pid), "S")
        used = tmp_sweep.process_paths(
            str(self.proc), str(self.tmp), require_readable_user_processes=True,
            worker_fds=tmp_sweep.WorkerRemovalDescriptors(17, frozenset((0,))),
        )
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([(held, 18, tmp_sweep.HOLDS_FILE)]))

    def test_only_threads_with_shared_descriptors_ignore_the_held_lease(self) -> None:
        held = str(self.tmp / "lease")
        other = str(self.tmp / "other")
        leader = self.proc / "17"
        fake_process(self.proc, 17, fds=(held,))
        fake_process_status(leader, "S", threads=3)
        fake_process(leader / "task", 18, fds=(held,))
        fake_process(leader / "task", 19, fds=(other,))
        for process in (leader, leader / "task/18", leader / "task/19"):
            (process / "root").symlink_to("/")

        def kcmp(number: int, pid: int, tid: int, resource: int, first: int, second: int) -> int:
            self.assertEqual((number, pid, resource, first, second), (0, 17, tmp_sweep.KCMP_FILES, 0, 0))
            return 0 if tid == 18 else 1

        with (mock.patch.object(tmp_sweep, "_live_proc_table", return_value=True),
              mock.patch.object(tmp_sweep, "_kcmp_syscall", return_value=(0, kcmp))):
            used = tmp_sweep.process_paths(
                str(self.proc), str(self.tmp),
                worker_fds=tmp_sweep.WorkerRemovalDescriptors(17, frozenset({0})),
            )
        self.assertEqual(used, tmp_sweep.ProcessUsesKnown([(other, 17, tmp_sweep.HOLDS_FILE)]))

    def test_failed_proc_scan_and_partial_lsof_keep_every_entry(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "idle" / "a")
        used = write(self.tmp / "used" / "a")
        with mock.patch.object(os, "scandir", side_effect=PermissionError("proc scan failed")):
            incomplete = tmp_sweep.process_paths(str(self.proc), str(self.tmp))
        self.assertIsInstance(incomplete, tmp_sweep.ProcessUsesIncomplete)
        with (mock.patch.object(tmp_sweep, "process_paths", return_value=incomplete),
              mock.patch.object(tmp_sweep, "lsof_paths", side_effect=AssertionError("unexpected fallback"))):
            unavailable = self.sweep()
        self.assertIn(str(idle.parent), unavailable.kept[tmp_sweep.PROCESS_SCAN_INCOMPLETE])
        self.assertIn(str(used.parent), unavailable.kept[tmp_sweep.PROCESS_SCAN_INCOMPLETE])
        self.proc.rmdir()
        with mock.patch.object(tmp_sweep, "LSOF", ("sh", "-c", "printf 'p42\\nfcwd\\nn/elsewhere\\n'; exit 1")):
            partial = self.sweep()
        self.assertIn(str(idle.parent), partial.kept["lsof exited 1"])
        self.assertIn(str(used.parent), partial.kept["lsof exited 1"])

    def hidden_processes(self, *pids: int) -> AbstractContextManager[object]:
        """Refuse each link of these processes, as the kernel does."""
        read_link = os.readlink
        hidden = tuple(os.fsencode(self.proc / str(pid)) + b"/" for pid in pids)

        def denied(path: AnyStr) -> AnyStr:
            if os.fsencode(path).startswith(hidden):
                raise PermissionError(EACCES, "denied")
            return read_link(path)

        return mock.patch.object(os, "readlink", side_effect=denied)

    def test_sweep_lists_an_idle_entry_beside_system_and_capable_processes(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "idle" / "a").parent
        used = write(self.tmp / "used" / "a")
        fake_caller_capabilities(self.proc, 0b1010)
        system, capable, user = 17, 18, 19
        fake_process(self.proc, system)
        other = os.geteuid() + 1
        _ = (self.proc / str(system) / "status").write_text(
            f"State:\tS\nUid:\t{other}\t{other}\t{other}\t{other}\nCapPrm:\t0\nThreads:\t1\n")
        fake_process(self.proc, capable)
        fake_process_status(self.proc / str(capable), "S", capabilities=0b0011)
        _ = (self.proc / str(capable) / "comm").write_text("fixture-capable\n")
        fake_process(self.proc, user, fds=(str(used),))
        with self.hidden_processes(system, capable):
            result = self.sweep()
        self.assert_reviewed(idle)
        self.assertNotIn(used.parent, self.plan.rows)
        self.assertTrue(any(path.startswith(str(used.parent)) for path in result.kept[tmp_sweep.IN_USE]), result.kept)

    def test_an_incomplete_scan_repeats_once(self) -> None:
        unread = tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(17,))
        complete = tmp_sweep.ProcessUsesKnown([])
        for scans, expected in (([complete], complete), ([unread, complete], complete), ([unread, unread], unread)):
            with self.subTest(scans=scans), mock.patch.object(tmp_sweep, "process_paths", side_effect=scans) as read:
                self.assertIs(tmp_sweep.process_uses_with_lsof(str(self.proc), "/tmp/"), expected)
            self.assertEqual(read.call_count, len(scans))

    def test_sweep_keeps_every_entry_when_a_process_of_this_user_is_unreadable(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "idle" / "a").parent
        fake_caller_capabilities(self.proc)
        fake_process(self.proc, 17)
        with self.hidden_processes(17):
            result = self.sweep()
        self.assertEqual(self.plan.rows, {})
        reason, = (reason for reason, paths in result.kept.items() if str(idle) in paths)
        self.assertTrue(reason.startswith(f"{tmp_sweep.PROCESS_SCAN_INCOMPLETE}: pid 17"), reason)

    def test_sweep_keeps_an_idle_entry_when_a_process_path_is_ambiguous(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "idle" / "a").parent
        fake_process(self.proc, 17, fds=(str(self.tmp / (r"\012name" * 5)),))
        result = self.sweep()
        self.assertIn(str(idle), result.kept[
            f"{tmp_sweep.PROCESS_SCAN_INCOMPLETE}: pid 17: a process path has too many newline escapes"])
        self.assertNotIn(idle, self.plan.rows)

    def test_live_entry_use_reports_an_incomplete_scan_of_process_paths(self) -> None:
        candidate = write(self.tmp / "idle" / "a").parent
        fake_process(self.proc, 17, fds=(str(self.tmp / (r"\012name" * 5)),))
        with mock.patch.object(tmp_sweep, "PROC_DIR", str(self.proc)):
            self.assertEqual(tmp_sweep.live_entry_use(candidate),
                             "process use scan is incomplete: pid 17: a process path has too many newline escapes")

    def test_live_entry_use_reports_a_file_held_only_by_another_thread(self) -> None:
        held = write(self.tmp / "candidate" / "data")
        fake_process(self.proc, 17)
        leader = self.proc / "17"
        fake_process_status(leader, "S", threads=2)
        (leader / "root").symlink_to("/")
        fake_process(leader / "task", 18, fds=(str(held),))
        thread = leader / "task/18"
        (thread / "root").symlink_to("/")
        with mock.patch.object(tmp_sweep, "PROC_DIR", str(self.proc)):
            self.assertEqual(tmp_sweep.live_entry_use(held.parent), f"pid 17 holds a file open in it {held}")

    def test_lsof_scan_has_explicit_known_and_unavailable_results(self) -> None:
        for output in ("p17\nfcwd\nn/tmp/used\n", "p17\nfcwd\nn/elsewhere\n"):
            with self.subTest(output=output):
                completed = subprocess.CompletedProcess(tmp_sweep.LSOF, 1, output, "")
                with mock.patch.object(subprocess, "run", return_value=completed):
                    known = tmp_sweep.lsof_paths("/tmp/")
                self.assertIsInstance(known, tmp_sweep.ProcessUsesKnown)
                assert isinstance(known, tmp_sweep.ProcessUsesKnown)
                expected = [("/tmp/used", 17, "works in it")] if "/tmp/used" in output else []
                self.assertEqual(known.paths, expected)
        empty = subprocess.CompletedProcess(tmp_sweep.LSOF, 1, "", "")
        with mock.patch.object(subprocess, "run", return_value=empty):
            self.assertIsInstance(tmp_sweep.lsof_paths("/tmp/"), tmp_sweep.ProcessUsesUnavailable)
        for error in (OSError("no lsof"), subprocess.TimeoutExpired("lsof", 1)):
            with self.subTest(error=type(error).__name__), mock.patch.object(subprocess, "run", side_effect=error):
                self.assertIsInstance(tmp_sweep.lsof_paths("/tmp/"), tmp_sweep.ProcessUsesUnavailable)

    def test_lsof_output_names_how_each_process_uses_a_path(self) -> None:
        text = "p7\nfcwd\nn/tmp/a\nftxt\nn/tmp/b/lib\nf4\nn/tmp/c/log\nf5\nn/var/x\np8\nfmem\nn/tmp/d\n"
        self.assertEqual(tmp_sweep.parse_lsof(text, "/tmp/"), [
            ("/tmp/a", 7, "works in it"), ("/tmp/b/lib", 7, "maps a file in it"),
            ("/tmp/c/log", 7, "holds a file open in it"), ("/tmp/d", 8, "maps a file in it")])
        for access, how in (("r", tmp_sweep.HOLDS_FILE), ("w", tmp_sweep.WRITES_FILE),
                            ("u", tmp_sweep.WRITES_FILE)):
            with self.subTest(access=access):
                paths = tmp_sweep.parse_lsof(f"p7\nf4\na{access}\nn/tmp/open/file\n", "/tmp/")
                self.assertEqual(paths, [("/tmp/open/file", 7, how)])
                self.assertEqual(tmp_sweep.entry_uses(paths, ["/tmp"]),
                                 {"/tmp/open": "pid 7 holds a file open in it"})
        fake_process(self.proc, 25, fds=(str(self.tmp / "open/file"),))
        info = self.proc / "25/fdinfo"
        info.mkdir()
        for flags, how in (("0100000", tmp_sweep.HOLDS_FILE), ("0100001", tmp_sweep.WRITES_FILE),
                           ("0100002", tmp_sweep.WRITES_FILE)):
            with self.subTest(flags=flags):
                _ = (info / "0").write_text(f"flags:\t{flags}\n")
                found = tmp_sweep.process_paths(str(self.proc), str(self.tmp))
                self.assertIsInstance(found, tmp_sweep.ProcessUsesKnown)
                assert isinstance(found, tmp_sweep.ProcessUsesKnown)
                self.assertEqual(found.paths, [(str(self.tmp / "open/file"), 25, how)])


@unittest.skipUnless(sys.platform == "linux", "Thread path checks require Linux procfs")
class LiveThreadPathTests(unittest.TestCase):
    def start_thread(self, mode: str) -> tuple[int, int, Path]:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        held = write(folder / "held")
        program = """
import ctypes
import os
from pathlib import Path
import signal
import sys
import threading

mode, target = sys.argv[1:]
signal.alarm(30)
ready = threading.Event()
hold = threading.Event()
leader = Path(f'/proc/{os.getpid()}/stat')

def worker():
    if mode == 'cwd':
        os.unshare(os.CLONE_FS)
        os.chdir(os.path.dirname(target))
    elif mode == 'fd':
        os.unshare(os.CLONE_FILES)
        os.open(target, os.O_RDONLY)
    elif mode == 'exited':
        ready.set()
        while leader.read_text().rpartition(')')[2].split()[0] != 'Z':
            if hold.wait(0.01):
                return
    print(threading.get_native_id(), flush=True)
    hold.wait()

if mode in ('shared', 'exited'):
    os.open(target, os.O_RDONLY)
thread = threading.Thread(target=worker)
thread.start()
if mode == 'exited':
    ready.wait()
    exit_number = {'x86_64': 60, 'aarch64': 93}[os.uname().machine]
    ctypes.CDLL(None).syscall(exit_number, 0)
    raise AssertionError('SYS_exit returned')
thread.join()
"""
        child = self.enterContext(subprocess.Popen([sys.executable, "-IS", "-c", program, mode, str(held)],
                                                  cwd=folder.parent, stdout=subprocess.PIPE, text=True))

        def stop_child() -> None:
            child.kill()
            _ = child.communicate(timeout=5)

        self.addCleanup(stop_child)
        assert child.stdout is not None
        output = cast(TextIO, child.stdout)
        self.assertTrue(select.select([output], [], [], 10)[0], "The child did not report its thread.")
        thread = output.readline().strip()
        self.assertTrue(thread.isdecimal(), "The child did not report a thread ID.")
        return child.pid, int(thread), held

    def test_process_scan_reads_a_thread_with_its_own_filesystem_state(self) -> None:
        pid, _, held = self.start_thread("cwd")
        uses = tmp_sweep.process_paths(tmp_sweep.PROC_DIR, str(held.parent))
        assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
        self.assertIn((str(held.parent), pid, tmp_sweep.WORKS_IN), uses.paths)

    def test_process_scan_reads_a_thread_with_its_own_descriptor_table(self) -> None:
        pid, _, held = self.start_thread("fd")
        uses = tmp_sweep.process_paths(tmp_sweep.PROC_DIR, str(held.parent))
        assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
        self.assertIn((str(held), pid, tmp_sweep.HOLDS_FILE), uses.paths)

    @unittest.skipUnless(os.uname().machine in {"x86_64", "aarch64"}, "SYS_exit number is unknown")
    def test_process_scan_reads_a_thread_after_its_leader_exits(self) -> None:
        pid, _, held = self.start_thread("exited")
        self.assertEqual(tmp_sweep.linux_process_stat(Path(tmp_sweep.PROC_DIR) / str(pid)).state, "Z")
        uses = tmp_sweep.process_paths(tmp_sweep.PROC_DIR, str(held.parent))
        assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
        self.assertIn((str(held), pid, tmp_sweep.HOLDS_FILE), uses.paths)

    def test_process_scan_skips_a_thread_that_shares_both_resources(self) -> None:
        kcmp = tmp_sweep._kcmp_syscall()  # pyright: ignore[reportPrivateUsage]
        if kcmp is None:
            self.skipTest("kcmp is unavailable")
        number, syscall = kcmp
        self_pid = os.getpid()
        if syscall(number, self_pid, self_pid, tmp_sweep.KCMP_FILES, 0, 0) != 0:
            self.skipTest("kcmp cannot compare this process's descriptor table")

        pid, tid, held = self.start_thread("shared")
        leader = f"{tmp_sweep.PROC_DIR}/{pid}"
        thread = f"{leader}/task/{tid}"
        read_status = tmp_sweep._user_task  # pyright: ignore[reportPrivateUsage]
        read_paths = tmp_sweep._read_process_paths  # pyright: ignore[reportPrivateUsage]
        with (mock.patch.object(tmp_sweep, "_user_task", wraps=read_status) as status,
              mock.patch.object(tmp_sweep, "_read_process_paths", wraps=read_paths) as paths):
            uses = tmp_sweep.process_paths(tmp_sweep.PROC_DIR, str(held.parent))
        assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(uses.paths.count((str(held), pid, tmp_sweep.HOLDS_FILE)), 1)
        for read in (status, paths):
            paths_read = {cast(str, call.args[0]) for call in read.call_args_list}
            self.assertIn(leader, paths_read)
            self.assertNotIn(thread, paths_read)


class ScratchRootTests(TmpSweepCase):
    def test_dataclass_cache_inside_the_archive_stays_out_of_the_removal_list(self) -> None:
        archive = copy_record.build_root() / "saved"
        cache = archive / "x"
        cache.mkdir(mode=0o700, parents=True)
        expired = write(cache / "cpython-313" / "code")
        os.utime(expired, (1, 1))
        key = build_folders.ARCHIVE_ROOT_KEY
        _ = write_config_fixture(conf.path("build_folders"), f"{key}={archive}\n{key}.natedev={archive}\n")
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
        self.assertEqual(cache.stat().st_uid, os.getuid())
        with mock.patch.object(tmp_sweep, "listing", side_effect=AssertionError("entered the archive")):
            self.assertEqual(tmp_sweep.prune_dataclass_code(str(cache), 3 * DAY, 1, tmp_sweep.Sweep(), plan=self.plan), 0)

    def test_archive_stays_even_when_selected_as_the_scratch_root(self) -> None:
        build = copy_record.build_root()
        archive = build / "archive"
        (archive / "x").mkdir(parents=True)
        key = build_folders.ARCHIVE_ROOT_KEY
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"{key}={archive}\n{key}.natedev={archive}\n")
        with mock.patch.dict(os.environ, {copy_record.ROOT_ENV: str(archive)}):
            self.assertTrue(scratch.protected_build_path(archive / "x"))
            roots = tmp_sweep.Roots((), (), (), scratch=(str(archive),))
            with mock.patch.object(tmp_sweep, "listing", side_effect=AssertionError("entered the archive")):
                self.assertEqual(list(roots.entries(str(archive))), [])

    def test_open_tasks_use_the_configured_idle_limit(self) -> None:
        self.now = float(int(self.now))
        idle_seconds = DAY
        cutoff = self.now - idle_seconds
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "lint.conf",
                                f"tmp_sweep.task_idle_seconds={idle_seconds}\n")
        scratch_root = self.tmp / "scratch"
        boundary = write(scratch_root / "boundary" / "data")
        older = write(scratch_root / "older" / "data")
        for file, changed_at in ((boundary, cutoff), (older, cutoff - 1)):
            scratch.write_record(file.parent, scratch.until_task(self.now + DAY), 0.0)
            os.utime(file, (changed_at, changed_at))

        result = self.sweep()

        self.assertEqual(result.kept[tmp_sweep.TASK_OPEN], [str(boundary.parent)])
        self.assert_reviewed(older.parent)

    def test_common_task_folder_keeps_live_ownership_and_expires_through_the_sweep(self) -> None:
        with mock.patch.dict(os.environ, {copy_record.ROOT_ENV: str(self.tmp / "scratch")}):
            live = scratch.new(scratch.until_task(self.now + DAY), "build")
            due = scratch.new(scratch.until_task(self.now - 60), "build")
            _ = write(live / "Cargo.toml")
            _ = write(due / "Cargo.toml")
            result = self.sweep()
        self.assertTrue(live.is_dir())
        self.assert_reviewed(due)
        self.assertIn(str(live), result.kept[tmp_sweep.TASK_OPEN])
        self.assertIn(str(due), [entry["path"] for entry in result.review])

    def test_a_task_folder_stays_while_its_task_is_open_and_goes_when_its_time_passes(self) -> None:
        scratch_root = self.tmp / "scratch"
        run = write(scratch_root / "run-x-gate-abc123" / "a").parent
        row = write(scratch_root / "row-natedev-C5-copy-abc123" / "a").parent
        due = write(scratch_root / "until-due-abc123" / "a").parent
        later = write(scratch_root / "until-later-abc123" / "a").parent
        loose = write(scratch_root / "loose-abc123" / "a").parent
        tasks = ((run, "run:x"), (row, "row:natedev-C5"), (due, scratch.until_task(self.now - 60)),
                 (later, scratch.until_task(self.now + 3 * DAY)))
        for folder, task in tasks:
            scratch.write_record(folder, task, 0.0)
        self.recent(due / "a")
        files = ((write(scratch_root / "old.txt"), False),
                 (write(scratch_root / "recent.json"), True))
        for file, recent in files:
            if recent:
                self.recent(file)
        planned = self.sweep(dry_run=True)
        planned_paths = [entry["path"] for entry in planned.review]
        for file, recent in files:
            with self.subTest(file=file.name, recent=recent):
                self.assertTrue(file.is_file())
                if recent:
                    self.assertIn(str(file), planned.kept.get(tmp_sweep.RECENT, []))
                    self.assertNotIn(str(file), planned_paths)
                else:
                    self.assertIn(str(file), planned_paths)
                self.assertFalse(any("Not a directory" in reason for reason in planned.kept))
        result = self.sweep()
        for file, recent in files:
            with self.subTest(file=file.name, recent=recent):
                self.assertTrue(file.is_file())
                self.assertEqual(file in self.plan.rows, not recent)
        self.assert_reviewed(due)
        self.assert_reviewed(loose)
        for folder in (run, row, later):
            self.assertTrue(folder.is_dir(), folder)
        self.assertEqual(sorted(result.kept[tmp_sweep.TASK_OPEN]), [str(run), str(later)])
        self.assertEqual(result.kept[tmp_sweep.ROW_WAITS], [str(row)])
        self.assertIn(str(scratch_root), result.kept[tmp_sweep.ROOT])
        self.now: float = time.time() + 8 * DAY
        _ = self.sweep()
        self.assert_reviewed(run)
        self.assertTrue(row.is_dir())


def created_in_ended_process(requests: list[tuple[str, str]]) -> list[Path]:
    """Allocate (prefix, parent) maker folders in a child; each lease is free once the child exits."""
    code = ("import json, sys\nfrom pathlib import Path\nfrom scripts.lib import build_folders\n"
            "for prefix, parent in json.loads(sys.argv[1]):\n"
            "    print(build_folders.create_build_folder(build_folders.UniqueBuildFolder(\n"
            "        prefix, build_folders.ExplicitBuildParent(Path(parent)))))\n")
    child = subprocess.run([sys.executable, "-c", code, json.dumps(requests)], text=True, capture_output=True,
                           check=True, cwd=Path(__file__).resolve().parents[2], timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
    return [Path(line) for line in child.stdout.splitlines()]


class TempParentTests(TmpSweepCase):
    def test_common_session_owner_keeps_its_root_and_sweeps_only_idle_entries(self) -> None:
        session_parent = self.tmp / "session"
        owner = build_folders.create_build_folder(build_folders.StableOwnerFolder(
            LIVE_SESSION, build_folders.ExplicitBuildParent(session_parent), mode=0o700))
        idle, recent = created_in_ended_process([("tmp", str(owner)), ("tmp", str(owner))])
        _ = write(idle / "output")
        self.recent(write(recent / "output"))
        result = self.sweep()
        self.assertTrue(owner.is_dir())
        self.assert_reviewed(idle)
        self.assertTrue(recent.is_dir())
        # The live owner's lease records stay; a free lease's records are free residue.
        busy = result.kept[tmp_sweep.IN_USE]
        for name in (LIVE_SESSION + ".lock", LIVE_SESSION + ".lease.json"):
            record = session_parent / name
            self.assertIn(str(record), busy)
            self.assertNotIn(record, self.plan.rows)
            self.assertTrue(record.is_file())

    def test_entries_in_a_live_sessions_temp_root_and_a_run_temp_go_after_4_h(self) -> None:
        live_root = self.tmp / "session" / LIVE_SESSION
        idle = write(live_root / ".tmpAb12Cd" / "a").parent
        fresh = write(live_root / "pymp-x" / "a").parent
        self.recent(fresh / "a")
        gone = write(self.tmp / "session" / "ended-session" / "a").parent
        run_idle = write(self.unit / "run-1" / "tmp" / "tmp.abcdefgh" / "a").parent
        result = self.sweep()
        self.assert_reviewed(idle)
        self.assertTrue(fresh.is_dir())
        self.assertTrue(live_root.is_dir())
        self.assert_reviewed(gone)
        self.assert_reviewed(run_idle)
        self.assertIn(str(live_root), result.kept[tmp_sweep.SESSION_RUNS])

    def test_an_idle_list_copy_stays_because_no_record_proves_that_its_run_ended(self) -> None:
        temporary = self.unit / "run-1" / "tmp"
        copy = write(temporary / "list-copy-ab_12cde" / "root" / "a").parents[1]
        idle = write(temporary / "tmp.abcdefgh" / "a").parent
        result = self.sweep()
        self.assert_reviewed(idle)
        self.assertNotIn(copy, self.plan.rows)
        self.assertEqual(result.kept[tmp_sweep.LIST_COPY], [str(copy)])

    def test_a_session_temp_folder_lists_idle_entries_and_keeps_held_work_and_the_scratch_tree(self) -> None:
        unit = self.tmp.parent / "session-parent" / "natest" / "unit"
        temporary = unit / "tmp"
        idle = write(temporary / "tmp.abcdefgh" / "a").parent
        fresh = write(temporary / "pymp-x" / "a").parent
        self.recent(fresh / "a")
        held = write(temporary / "clone-x" / copy_record.RECORD, json.dumps({"task": "until:2999-01-01T0000Z"})).parent
        scratch_tree = temporary / "claude-1000"
        project = write(scratch_tree / PROJECT / LIVE_SESSION / "scratchpad" / "a").parents[2]
        roots = replace(self.roots(), projects=(str(project),), units=(str(unit),))
        plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        result = tmp_sweep.sweep(False, roots, self.now, str(self.proc), plan=plan)
        self.assertIn(idle, plan.rows)
        self.assertEqual(result.failed, [])
        self.assertIn(str(fresh), result.kept[tmp_sweep.RECENT])
        self.assertIn(str(scratch_tree), result.kept[tmp_sweep.ROOT])
        for path in (unit, temporary, held, scratch_tree):
            self.assertNotIn(path, plan.rows)

    def test_a_folders_ctime_is_no_change_in_a_temp_folder(self) -> None:
        top = self.tmp / "old"
        deeper = top / "inner" / "deeper"
        deeper.mkdir(parents=True)
        for folder in (deeper, deeper.parent):
            os.utime(folder, (1000, 1000))
        since = time.time() - 60
        self.assertEqual(tmp_sweep.last_change(str(top), tmp_sweep.Limit(since, tmp_sweep.RECENT, folder_ctime=False)),
                         (1000, 0))
        self.assertEqual(tmp_sweep.last_change(str(top), tmp_sweep.Limit(since, tmp_sweep.RECENT)), tmp_sweep.RECENT)
        # An empty folder falls back to its own times, and its own ctime is no change either.
        os.utime(deeper, (1000, 1000))
        self.assertEqual(tmp_sweep.last_change(str(deeper), tmp_sweep.Limit(since, tmp_sweep.RECENT, folder_ctime=False)),
                         (1000, 0))
        self.assertEqual(tmp_sweep.last_change(str(deeper), tmp_sweep.Limit(since, tmp_sweep.RECENT)), tmp_sweep.RECENT)


class TempFolderTests(TmpSweepCase):
    def test_verify_prefix_changes_after_import(self) -> None:
        config = self.tmp / "config"
        config.mkdir()
        name = "changed-hold.123.abcdefgh"
        folder = self.tmp / name
        _ = write(folder / "content")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config)}), os.scandir(self.tmp) as entries:
            entry = next(entry for entry in entries if entry.name == name)
            _ = write_config_fixture(config / "build_folders.conf", "prefixes.verify-hold=verify-hold.{owner}.\n")
            roots = self.roots()
            self.assertFalse(roots.judged_temp(str(self.tmp), entry))
            _ = write_config_fixture(config / "build_folders.conf", "prefixes.verify-hold=changed-hold.{owner}.\n")
            self.assertFalse(roots.judged_temp(str(self.tmp), entry))
            self.assertTrue(self.roots().judged_temp(str(self.tmp), entry))

    def test_every_common_prefix_keeps_its_sweep_classification(self) -> None:
        pairs: list[tuple[str, Path, Path]] = []
        parents: list[str] = []
        requests: list[tuple[str, str]] = []
        for kind, template in build_folders.FOLDER_PREFIXES.items():
            parent = self.tmp.parent / "common-prefixes" / kind
            parent.mkdir(parents=True)
            parents.append(str(parent))
            requests.append((template.format(owner="123"), str(parent)))
        for kind, (prefix, _), allocated in zip(build_folders.FOLDER_PREFIXES, requests,
                                                created_in_ended_process(requests), strict=True):
            previous = allocated.parent / (prefix + "Ab12Cd")
            previous.mkdir()
            _ = write(allocated / "Cargo.toml")
            _ = write(previous / "Cargo.toml")
            pairs.append((kind, previous, allocated))
        roots = tmp_sweep.default_roots(str(self.tmp.parent / "plain"), (), (), tuple(parents), (),
                                       tuple(parents), session_temp_roots=())
        result = tmp_sweep.sweep(False, roots, self.now, str(self.proc))
        reviewed = {entry["path"] for entry in result.review}
        for kind, previous, allocated in pairs:
            with self.subTest(kind=kind):
                self.assertEqual(str(allocated) in reviewed, str(previous) in reviewed,
                                 "the common suffix must retain the cleanup classification")
                if kind in ("verify-copy", "verify-hold"):
                    self.assertIn(str(allocated), reviewed)

    def test_only_an_idle_unused_tempfile_folder_in_a_temp_folder_goes(self) -> None:
        temp = self.tmp.parent / "temp"
        idle = write(temp / ".tmpAb12Cd" / "Cargo.toml").parent
        idle_mktemp = write(temp / "tmp.johjtSnxbj" / "a").parent
        idle_python = write(temp / "tmp8m5h288i" / "a").parent
        recent = write(temp / ".tmpQq11Rr" / "a").parent
        self.recent(recent / "a")
        used = write(temp / ".tmpUu22Vv" / "a").parent
        fake_process(self.proc, 10, cwd=str(used))
        others = [write(temp / ".tmpAb12Cde" / "a").parent, write(temp / ".tmpXy34Zw"),
                  write(temp / "notes" / "a").parent, write(temp / ".tmp-b12Cd" / "a").parent,
                  write(temp / "tmp.short" / "a").parent, write(temp / "tmpUPPERCASE" / "a").parent]
        roots = tmp_sweep.default_roots(str(self.tmp.parent / "plain"), (), (), (str(temp),), (),
                                       session_temp_roots=())
        result = tmp_sweep.sweep(False, roots, self.now, str(self.proc))
        for gone in (idle, idle_mktemp, idle_python):
            self.assertTrue(gone.exists(), gone)
        self.assertTrue(recent.is_dir())
        self.assertTrue(used.is_dir())
        for other in others:
            self.assertTrue(other.exists(), other)
        self.assertEqual(sorted(entry["path"] for entry in result.review),
                         sorted(str(gone) for gone in (idle, idle_mktemp, idle_python)))
        self.assertEqual(result.kept[tmp_sweep.IN_USE], [f"{used}: pid 10 works in it"])
        kept = [path for paths in result.kept.values() for path in paths]
        self.assertFalse([path for path in kept if any(str(other) in path for other in others)])

    def test_only_empty_folders_and_invoke_logs_in_the_wide_root_go(self) -> None:
        wide = self.tmp.parent / "wide"
        empty = wide / "mend-config-root-test-179035"
        nix_empty = wide / "nix-shell.aN6y2p"
        nested = wide / "p86_r10_crops" / "a" / "b"
        nix_nested = wide / "nix-shell.0tYoAS" / "hana-runtime-1466697-Gv2eJJ" / "artifacts"
        for folder in (empty, nix_empty, nested, nix_nested):
            folder.mkdir(parents=True)
        deep_file = write(wide / "crops-with-file" / "a" / "b" / "f").parents[2]
        full = write(wide / "loose-clone" / "a").parent
        nix_full = write(wide / "nix-build-x" / "a").parent
        tempfile_folder = write(wide / "tmp.johjtSnxbj" / "a").parent
        logs = [write(wide / "lint_invoke.1121749.27492.log"), write(wide / "buildlog.35612.67614768.log"),
                write(wide / "buildlog.35612.676.peak.cgroup")]
        other_file = write(wide / "notes.log")
        used = wide / "tui_pane_theme_loader_badparse_0_1"
        used.mkdir()
        fake_process(self.proc, 11, cwd=str(used))
        kept = [write(wide / "tmux-1000" / "default").parent, wide / ".X11-unix", wide / "ssh-empty"]
        for folder in kept[1:]:
            folder.mkdir()
        for path in (used, *kept[1:]):
            os.utime(path, (1000, 1000))
        roots = tmp_sweep.default_roots(str(self.tmp.parent / "plain"), (), (), (str(wide),), (), (str(wide),),
                                       session_temp_roots=())

        def wide_deleted(result: tmp_sweep.Sweep) -> list[str]:
            return sorted(entry["path"] for entry in result.review if Path(entry["path"]).parent == wide)

        early = tmp_sweep.sweep(False, roots, time.time() + 5 * 3600, str(self.proc))
        self.assertEqual(wide_deleted(early), sorted([str(tempfile_folder), *map(str, logs)]))
        empties = sorted(str(path) for path in (empty, nix_empty, nested.parents[1], nix_nested.parents[1]))
        self.assertEqual(sorted(early.kept[tmp_sweep.RECENT_WIDE]), empties)
        late = tmp_sweep.sweep(False, roots, time.time() + 8 * DAY, str(self.proc))
        self.assertEqual(wide_deleted(late), sorted([*empties, str(tempfile_folder), *map(str, logs)]))
        self.assertEqual(late.kept[tmp_sweep.IN_USE], [f"{used}: pid 11 works in it"])
        for path in [full, nix_full, deep_file, other_file, used, *kept]:
            self.assertTrue(path.exists(), path)

    def test_a_memory_root_lists_idle_hand_folders_this_user_owns(self) -> None:
        memory = self.tmp.parent / "shm"
        idle = write(memory / "l2608d-pass10.d0cBVL" / "proof.json").parent
        idle_file = write(memory / "notes.json")
        recent = write(memory / "i334-solo.e6MbOV" / "out.log").parent
        used = write(memory / "l1120-proof.Q0LoWJ" / "a").parent
        fake_process(self.proc, 12, cwd=str(used))
        system = [write(memory / "lttng-ust-wait-8-1000"), write(memory / "sem.queue")]
        test_runs = memory / build_folders.TEST_RUNS_NAME
        test_runs.mkdir()
        link = memory / "linked"
        link.symlink_to(idle)
        for path in (idle, idle_file, used, *system, test_runs):
            os.utime(path, (1000, 1000))
        for path in (idle / "proof.json", used / "a"):
            os.utime(path, (1000, 1000))
        self.recent(recent / "out.log")
        roots = tmp_sweep.default_roots(str(self.tmp.parent / "plain"), (), (), (), (), (), (),
                                        memory_roots=(str(memory),))
        self.assertEqual(roots.memory, (str(memory),))
        result = tmp_sweep.sweep(False, roots, self.now, str(self.proc))
        listed = sorted(entry["path"] for entry in result.review if Path(entry["path"]).parent == memory)
        self.assertEqual(listed, sorted([str(idle), str(idle_file)]))
        self.assertEqual(result.kept[tmp_sweep.IN_USE], [f"{used}: pid 12 works in it"])
        self.assertIn(str(recent), result.kept[tmp_sweep.RECENT])
        for path in (idle, idle_file, recent, used, link, *system, test_runs):
            self.assertTrue(os.path.lexists(path), path)

    def test_only_the_live_tmp_root_adds_the_memory_root(self) -> None:
        self.assertEqual(tmp_sweep.default_roots(str(self.tmp), (), (), (), (), (), ()).memory, ())
        memory = self.tmp.parent / "shm"
        memory.mkdir()
        with mock.patch.object(tmp_sweep, "MEMORY_ROOT", str(memory)):
            live = tmp_sweep.default_roots(tmp_sweep.TMP_ROOT, (), (), (), (), (), ())
            absent = tmp_sweep.default_roots(tmp_sweep.TMP_ROOT, (), (), (), (), (), (),
                                             memory_roots=(str(self.tmp.parent / "none"),))
        self.assertEqual(live.memory, (str(memory),))
        self.assertIn(str(memory), live.all())
        self.assertEqual(absent.memory, ())

    def test_a_verify_folder_stays_only_while_the_run_that_made_it_runs(self) -> None:
        wide = self.tmp.parent / "wide"
        made = time.time() - 100
        live = write(wide / "verify-hold.20.Ab12Cd" / "seconds").parent
        copy = write(live / "verify-copy.20.Ef34Gh" / "step").parent
        reused = write(wide / "verify-hold.21.Ab12Cd" / "seconds").parent
        other = write(wide / "verify-copy.22.Ab12Cd" / "step").parent
        gone = write(wide / "verify-hold.23.Ab12Cd" / "seconds").parent
        old_name = write(wide / "verify-hold.0a7oDb" / "seconds").parent
        for folder in (live, copy, reused, other, gone, old_name):
            os.utime(folder, (made, made))
        fake_start(self.proc, 20, made - 50, "bash", "/home/u/.claude/scripts/delegate/verify.sh", "test")
        fake_start(self.proc, 21, made + 50, "bash", "/home/u/.claude/scripts/delegate/verify.sh", "test")
        fake_start(self.proc, 22, made - 50, "python3", "copy_watch.py")
        roots = tmp_sweep.default_roots(str(self.tmp.parent / "plain"), (), (), (str(wide),), (), (str(wide),),
                                       session_temp_roots=())
        soon_plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        soon = tmp_sweep.sweep(False, roots, time.time() + 60, str(self.proc), plan=soon_plan)
        self.assertCountEqual(soon_plan.rows, (reused, other, gone))
        self.assertEqual(sorted(entry["path"] for entry in soon.review), sorted(map(str, (reused, other, gone))))
        self.assertEqual(soon.kept[tmp_sweep.VERIFY_RUNS], [str(live)])
        self.assertEqual(soon.kept[tmp_sweep.RECENT], [str(old_name)])
        later_plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        later = tmp_sweep.sweep(False, roots, time.time() + 8 * DAY, str(self.proc), plan=later_plan)
        self.assertCountEqual(later_plan.rows, (old_name, reused, other, gone))
        self.assertCountEqual([entry["path"] for entry in later.review], map(str, (old_name, reused, other, gone)))
        for row in (*soon_plan.rows.values(), *later_plan.rows.values()):
            self.assertEqual((row.tool, row.anchor, row.fingerprint), (removal_guard.Tool.TEMPORARY, wide, ""))
        self.assertTrue(all(folder.is_dir() for folder in (old_name, reused, other, gone)))
        self.assertTrue(copy.is_dir())

    def test_common_verify_suffix_keeps_live_runs_and_removes_ended_runs(self) -> None:
        made = time.time() - 100
        fake_start(self.proc, 20, made - 50, "bash", "/private/scripts/direct/verify.sh", "test")
        for prefix in ("verify-hold.", "verify-copy."):
            with self.subTest(prefix=prefix):
                parent = self.tmp.parent / prefix
                live = write(parent / (prefix + "20.a1b_2c3d") / "output").parent
                ended = write(parent / (prefix + "21.a1b_2c3d") / "output").parent
                unnamed = write(parent / (prefix + "a1b_2c3d") / "output").parent
                for path in (live, ended, unnamed):
                    os.utime(path, (made, made))
                roots = tmp_sweep.default_roots(str(self.tmp.parent / "plain"), (), (), (str(parent),), (),
                                               (str(parent),), session_temp_roots=())
                soon = tmp_sweep.sweep(False, roots, time.time() + 60, str(self.proc))
                self.assertEqual([entry["path"] for entry in soon.review], [str(ended)])
                self.assertEqual(soon.kept[tmp_sweep.VERIFY_RUNS], [str(live)])
                self.assertEqual(soon.kept[tmp_sweep.RECENT], [str(unnamed)])
                self.assertTrue((live / "output").is_file())
                self.assertTrue(ended.exists())
                later = tmp_sweep.sweep(False, roots, time.time() + 8 * DAY, str(self.proc))
                self.assertEqual({entry["path"] for entry in later.review}, {str(unnamed), str(ended)})
                self.assertTrue((live / "output").is_file())

    def test_ps_elapsed_time_reads_in_seconds(self) -> None:
        self.assertEqual(tmp_sweep.elapsed_seconds("05:07"), 307)
        self.assertEqual(tmp_sweep.elapsed_seconds("02:05:07"), 7507)
        self.assertEqual(tmp_sweep.elapsed_seconds("3-02:05:07"), 3 * DAY + 7507)
        self.assertIsNone(tmp_sweep.elapsed_seconds(""))
        self.assertIsNone(tmp_sweep.elapsed_seconds("x-05:07"))

    def test_the_wide_root_is_tmp_alone_and_only_when_it_is_a_temp_folder(self) -> None:
        temp = self.tmp.parent / "temp"
        temp.mkdir()
        self.assertEqual(tmp_sweep.default_roots(str(self.tmp), (), (), (str(temp),), (), session_temp_roots=()).wide, ())
        with mock.patch.object(tmp_sweep, "SYSTEM_TEMP_ROOT", str(temp)):
            roots = tmp_sweep.default_roots(str(self.tmp), (), (), (str(temp),), (), session_temp_roots=())
        self.assertEqual(roots.wide, (str(temp),))

    def test_roots_are_real_paths(self) -> None:
        """The Mac's /tmp is a link to /private/tmp, and lsof prints real paths."""
        link = self.tmp.parent / "link"
        link.symlink_to(self.tmp.parent)
        roots = tmp_sweep.default_roots(str(link / "claude"), (str(link / "claude" / "unit"),), (), (str(link),), (),
                                       session_temp_roots=())
        self.assertEqual(roots.plain, (str(self.tmp),))
        self.assertEqual(roots.runs, (str(self.unit),))
        self.assertEqual(roots.temp, (str(self.tmp.parent),))


class OwnerTests(TmpSweepCase):
    def test_a_run_folder_stays_while_its_director_runs(self) -> None:
        self.now: float = time.time() + 8 * DAY
        live = write(self.unit / "live" / "board.log").parent
        ended = write(self.delegate / "ended" / "board.log").parent
        for run, session in ((live, LIVE_SESSION), (ended, ENDED_SESSION)):
            _ = self.run_owner(run, session)
        unowned = write(self.unit / "unowned" / "board.log").parent
        result = self.sweep()
        self.assertTrue(live.is_dir())
        self.assert_reviewed(ended)
        self.assert_reviewed(unowned)
        self.assertEqual(result.kept[tmp_sweep.DIRECTOR_RUNS], [str(live)])
        self.assert_run_tmp_entries(live, tmp_sweep.RunKeepReason.DIRECTOR)

    def test_a_staff_run_stays_without_a_director_file(self) -> None:
        """The staff row keeps a run before a worker starts."""
        marked = write(self.unit / "marked" / "progress_history_state.json", "{}").parent
        _ = self.open_run(marked, LIVE_SESSION)
        ended = write(self.delegate / "ended" / "board.log").parent
        _ = self.open_run(ended, ENDED_SESSION)
        result = self.sweep()
        self.assertTrue(marked.is_dir())
        self.assertTrue(ended.is_dir())
        self.assertEqual(sorted(result.kept[tmp_sweep.RunKeepReason.OPEN_RUN.value]),
                         sorted([str(marked), str(ended)]))

    def test_a_run_folder_whose_history_opens_with_a_live_session_stays(self) -> None:
        self.now = time.time() + 8 * DAY
        history = self.tmp.parent / "history"
        runs = {LIVE_SESSION: self.unit / "started", ENDED_SESSION: self.unit / "started-ended"}
        for session, run in runs.items():
            unit = self.run_owner(run, session)
            log = write(history / f"{run.name}.jsonl", json.dumps(
                {"event_type": "run_started", "main_agent": {"session_id": session}}) + "\n")
            _ = write(run / "progress_history_state.json", json.dumps({"owner_staff_id": unit.id, "history_file": str(log)}))
        result = self.sweep()
        self.assertTrue(runs[LIVE_SESSION].is_dir())
        self.assert_reviewed(runs[ENDED_SESSION])
        self.assertEqual(result.kept[tmp_sweep.DIRECTOR_RUNS], [str(runs[LIVE_SESSION])])

    def test_a_running_sessions_folder_stays_and_only_its_large_idle_entries_go(self) -> None:
        """An idle entry qualifies when its files total the size limit."""
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "lint.conf", "tmp_sweep.session_entry_min_mib=1\n")
        live = self.project / LIVE_SESSION
        large = live / "scratchpad" / "merge"
        small = live / "scratchpad" / "template"
        fresh_file = live / "scratchpad" / "fresh" / "a"
        cutoff = 1 << 20
        for file, size in (
            (large / "a", cutoff // 2),
            (large / "b", cutoff // 2),
            (small / "a", cutoff - (32 << 10)),
            (fresh_file, cutoff),
        ):
            file.parent.mkdir(parents=True, exist_ok=True)
            _ = file.write_bytes(os.urandom(size))
            self.assertEqual(file.stat().st_blocks * 512, size, file)
        self.recent(fresh_file)
        output = write(live / "tasks" / "b1.output")
        ended = write(self.project / ENDED_SESSION / "scratchpad" / "a").parents[1]
        other = write(self.project / "rust" / "kept")

        result = self.sweep()

        self.assertTrue((live / "scratchpad").is_dir())
        self.assert_reviewed(large)
        self.assertTrue(small.is_dir())
        self.assertTrue(fresh_file.is_file())
        self.assertIn(str(fresh_file.parent), result.kept[tmp_sweep.RECENT])
        self.assertTrue(output.is_file())
        self.assert_reviewed(ended)
        self.assert_reviewed(other.parent)
        self.assertEqual(result.kept[tmp_sweep.SESSION_RUNS], [str(live)])
        self.assertEqual(sorted(result.kept[tmp_sweep.SMALL_IN_LIVE_SESSION]), [str(small), str(output)])
        self.assertIn(str(large), [entry["path"] for entry in result.review])

    def session_parent_roots(self) -> tuple[Path, Path]:
        """A /session parent with one named session root, and a /tmp root, both of this user."""
        parent = self.tmp.parent / "session-parent"
        session_root = parent / "natest" / f"claude-{os.getuid()}"
        system_root = Path(tmp_sweep.SYSTEM_TEMP_ROOT) / f"claude-{os.getuid()}"
        for folder in (session_root, system_root, parent / "natest" / "claude-other"):
            folder.mkdir(parents=True)
        _ = self.enterContext(mock.patch.object(tmp_sweep, "SESSION_ROOT", str(parent)))
        return session_root, system_root

    def test_session_scratch_roots_read_session_and_tmp_roots_of_this_user(self) -> None:
        session_root, system_root = self.session_parent_roots()
        temp_root = session_root.parents[1] / "devtools" / "unit" / "tmp" / session_root.name
        temp_root.mkdir(parents=True)
        self.assertEqual(sorted(tmp_sweep.session_scratch_roots()), sorted(map(str, (system_root, session_root, temp_root))))
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(tmp_sweep.session_scratch_roots(), ())
        with mock.patch.object(tmp_sweep, "SESSION_ROOT", str(self.tmp.parent / "no-session-parent")):
            self.assertEqual(tmp_sweep.session_scratch_roots(), (str(system_root),))

    def test_a_session_root_lists_an_ended_session_and_keeps_a_live_one(self) -> None:
        session_root, _system_root = self.session_parent_roots()
        project = session_root / PROJECT
        ended = empty_tree(project / ENDED_SESSION)
        live = write(project / LIVE_SESSION / "scratchpad" / "small").parents[1]
        self.now = time.time() + 8 * DAY
        roots = tmp_sweep.default_roots(str(self.tmp), (str(self.delegate), str(self.unit)), None, (),
                                        (str(self.tmp / "scratch"),), (), (str(self.tmp / "session"),))
        plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        result = tmp_sweep.sweep(False, roots, self.now, str(self.proc), plan=plan)
        self.assertEqual(plan.rows[ended].fingerprint, "")
        self.assertIn(f"kept {str(ended)!r}", self.approve(plan.publish()))
        self.assertTrue(ended.is_dir())
        self.assertEqual(result.kept[tmp_sweep.SESSION_RUNS], [str(live)])
        reasons = {entry["path"]: entry["reason"] for entry in result.review}
        self.assertEqual(reasons[str(ended)], "ended session scratch folder")

    def test_session_rows_name_tier_b_and_clone_only_after_7_days(self) -> None:
        live = self.project / LIVE_SESSION
        large = live / "scratchpad" / "merge"
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "lint.conf", "tmp_sweep.session_entry_min_mib=1\n")
        for name in ("a", "b", "c"):
            _ = write(large / name, "x" * (350 << 10))
        clone = live / "scratchpad" / "clone"
        for name in ("a", "b", "c"):
            _ = write(clone / "data" / name, "x" * (350 << 10))
        _ = subprocess.run(["git", "init", "-q", str(clone / "repo")], check=True, capture_output=True)
        for path in (clone, *clone.rglob("*")):
            os.utime(path, (time.time(), time.time()), follow_symlinks=False)
        reasons = {entry["path"]: entry["reason"] for entry in self.sweep().review}
        self.assertEqual(reasons[str(large)], "idle and unused")
        self.now = time.time() + 8 * DAY
        reasons = {entry["path"]: entry["reason"] for entry in self.sweep().review}
        self.assertEqual(reasons[str(large)], f"idle and unused for 7 days; tier B; session {LIVE_SESSION}")
        self.assertEqual(reasons[str(clone)], f"idle and unused for 7 days; tier clone; session {LIVE_SESSION}")
        self.assert_reviewed(clone)

    def test_an_unreadable_session_record_keeps_session_and_run_folders(self) -> None:
        self.now = time.time() + 8 * DAY
        self.unreadable_sessions()
        session = write(self.project / ENDED_SESSION / "scratchpad" / "a")
        run = write(self.unit / "run" / "director", f"{ENDED_SESSION}\n")
        phase = write(run.parent / "phases" / "closed" / "file")
        marked = write(self.unit / "marked" / "board.log")
        _ = self.open_run(marked.parent, ENDED_SESSION)
        plain = write(self.tmp / "plain" / "a")
        result = self.sweep()
        self.assertTrue(session.is_file())
        self.assertTrue(run.is_file())
        self.assertTrue(phase.is_file())
        self.assertTrue(marked.is_file())
        self.assert_reviewed(plain.parent)
        self.assertEqual(sorted(result.kept[tmp_sweep.NO_SESSIONS]),
                         [str(self.project / ENDED_SESSION), str(self.unit / "marked"), str(self.unit / "run")])

    def test_a_project_folder_left_empty_goes(self) -> None:
        _ = write(self.project / ENDED_SESSION / "scratchpad" / "a")
        _ = self.sweep()
        self.assertTrue(self.project.exists())
        self.assertTrue(self.session_root.is_dir())

    def test_only_dash_folders_are_projects(self) -> None:
        agent = write(self.session_root / "bash-edit-diff" / "a")
        self.assertEqual(self.roots().projects, (str(self.project),))
        _ = self.sweep()
        self.assertTrue(agent.is_file())


class LogTests(TmpSweepCase):
    def test_log_retention_keeps_the_boundary_and_newer_records_in_order(self) -> None:
        # Whole seconds keep the boundary exact after the ISO timestamp round trip.
        now = float(int(self.now))
        cutoff = now - tmp_sweep.LOG_KEEP_SECONDS
        records = [{"started": datetime.fromtimestamp(at, UTC).isoformat(), "marker": marker}
                   for at, marker in ((cutoff - 1, "expired"), (cutoff, "boundary"), (now - 60, "recent"))]
        path = write(self.state / tmp_sweep.LOG_NAME,
                     "".join(json.dumps(record) + "\n" for record in records))
        current = tmp_sweep.record(tmp_sweep.Sweep(), now, tmp_sweep.NOT_ENDED)

        tmp_sweep.save_record(path, current, now)

        self.assertEqual(self.log(), [*records[1:], current])

    def test_a_run_replaces_only_its_own_record(self) -> None:
        path = self.state / tmp_sweep.LOG_NAME
        mine = tmp_sweep.record(tmp_sweep.Sweep(), self.now, tmp_sweep.NOT_ENDED)
        other = tmp_sweep.record(tmp_sweep.Sweep(), self.now, tmp_sweep.NOT_ENDED)
        other["pid"] += 1
        tmp_sweep.save_record(path, mine, self.now)
        tmp_sweep.save_record(path, other, self.now)
        ended = tmp_sweep.record(tmp_sweep.Sweep(), self.now, "2026-12-25T03:20:00-05:00")

        tmp_sweep.save_record(path, ended, self.now)

        self.assertEqual(self.log(), [other, ended])

    def log_settings(self, sample: int, max_mib: int) -> conf.ConfigRead:
        return conf.read(write(self.state / "log-settings.conf",
            f"# whole: 0..\ntmp_sweep.log_sample={sample}\n# whole: 1..\ntmp_sweep.log_max_mib={max_mib}\n"))

    def test_log_line_keeps_each_count_and_a_sample_of_the_paths(self) -> None:
        result = tmp_sweep.Sweep()
        for number in range(5):
            result.keep(f"/tmp/claude/busy-{number}", tmp_sweep.IN_USE)
        result.keep("/tmp/claude/fresh", tmp_sweep.RECENT)

        entry = tmp_sweep.record(result, self.now, tmp_sweep.NOT_ENDED, lint_settings=self.log_settings(2, 1))

        self.assertEqual(entry["kept"], {tmp_sweep.IN_USE: 5, tmp_sweep.RECENT: 1})
        self.assertEqual(entry["kept_paths"], {tmp_sweep.IN_USE: ["/tmp/claude/busy-0", "/tmp/claude/busy-1"]})

    def test_log_drops_the_oldest_lines_beyond_its_size_and_keeps_the_new_line(self) -> None:
        now = float(int(self.now))
        filler = "x" * (400 << 10)
        records = [{"started": datetime.fromtimestamp(now - 60 * (4 - index), UTC).isoformat(), "marker": index, "filler": filler}
                   for index in range(4)]
        path = write(self.state / tmp_sweep.LOG_NAME, "".join(json.dumps(record) + "\n" for record in records))
        settings = self.log_settings(20, 1)
        current = tmp_sweep.record(tmp_sweep.Sweep(), now, tmp_sweep.NOT_ENDED, lint_settings=settings)

        tmp_sweep.save_record(path, current, now, lint_settings=settings)

        self.assertEqual(self.log(), [*records[2:], current])
        self.assertLessEqual(path.stat().st_size, 1 << 20)
        large = tmp_sweep.Sweep(kept={tmp_sweep.IN_USE: [filler * 4]})
        big = tmp_sweep.record(large, now + 1, tmp_sweep.NOT_ENDED, lint_settings=settings)
        tmp_sweep.save_record(path, big, now, lint_settings=settings)
        self.assertEqual(self.log(), [big])

    def test_each_run_publishes_the_paths_for_review(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "shots" / "1.png").parent
        self.recent(write(self.tmp / "fresh.txt"))
        fake_process(self.proc, 10, cwd=str(write(self.tmp / "busy" / "a").parent))
        status, output = self.run_once()
        self.assertEqual(status, 0)
        self.assertEqual(set(self.plan.rows), {idle})
        self.assert_reviewed(idle)
        self.assertNotIn(str(idle), output)
        [row] = self.plan.rows.values()
        self.assertIn(f"tmp sweep: listed 1: {row.reason}", output)
        [entry] = self.log()
        self.assertNotEqual(entry["ended"], tmp_sweep.NOT_ENDED)
        self.assertEqual((entry["rows"], entry["rows_by_reason"], entry["total_bytes"]), (1, {row.reason: 1}, row.size))
        self.assertIn(f"removal list: {entry['removal_list']}", output)
        self.assertEqual((entry["failed"], entry["faults"]), ([], []))

    def test_a_run_does_not_change_the_old_removal_log(self) -> None:
        text = '{"at": "2026-11-19T03:00:00-05:00", "removed": ["/tmp/claude/old"]}\n'
        old = write(self.state / "tmp-sweep.jsonl", text)
        before = old.stat()
        status, _ = self.run_once()
        self.assertEqual(status, 0)
        self.assertEqual(old.read_text(), text)
        self.assertEqual((old.stat().st_ino, old.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual(len(self.log()), 1)

    def test_the_summary_shows_a_run_that_did_not_end(self) -> None:
        def stop(*_arguments: object, **_options: object) -> tmp_sweep.Sweep:
            [entry] = self.log()
            self.assertEqual((entry["ended"], entry["failed"]), (tmp_sweep.NOT_ENDED, []))
            raise RuntimeError("the scan\nstopped")

        with (mock.patch.object(tmp_sweep, "sweep", side_effect=stop),
              self.assertRaisesRegex(RuntimeError, "stopped")):
            _ = self.run_once()

        [entry] = self.log()
        self.assertEqual(entry["ended"], tmp_sweep.NOT_ENDED)
        self.assertEqual(entry["failed"], [{"path": "temporary sweep", "error": "RuntimeError: the scan\nstopped"}])

    def test_the_summary_holds_each_failure_and_fault_of_its_run_only(self) -> None:
        def fail(*_arguments: object, **_options: object) -> tmp_sweep.Sweep:
            tmp_sweep.report_fault("worker one: unknown: no process record")
            raise OSError("the scratch root cannot be read")

        with mock.patch.object(tmp_sweep, "sweep", side_effect=fail):
            status, _ = self.run_once()
        self.assertEqual(status, 1)
        self.now += 1
        status, _ = self.run_once()
        self.assertEqual(status, 0)

        failed, clean = self.log()
        self.assertNotEqual(failed["ended"], tmp_sweep.NOT_ENDED)
        self.assertEqual(failed["failed"], [{"path": "temporary sweep", "error": "the scratch root cannot be read"}])
        self.assertEqual(failed["faults"], ["worker one: unknown: no process record"])
        self.assertEqual((clean["failed"], clean["faults"]), ([], []))

    def test_a_summary_that_cannot_be_saved_fails_the_run(self) -> None:
        with mock.patch.object(tmp_sweep, "save_record", side_effect=OSError("no space")):
            status, output = self.run_once()
        self.assertEqual(status, 1)
        self.assertIn("removal list: ", output)

    def test_due_failure_and_not_due_skip_have_distinct_assessments(self) -> None:
        self.now: float = time.time() + 8 * DAY
        payload = write(self.tmp / "idle-file")
        with (mock.patch.object(tmp_sweep, "default_roots", return_value=self.roots()),
              mock.patch.object(tmp_sweep, "process_paths", return_value=tmp_sweep.ProcessUsesKnown([])),
              mock.patch.object(removal_guard.RemovalList, "publish", side_effect=OSError("private list failure")) as report,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(tmp_sweep.run_if_due(False, self.now), tmp_sweep.CompletedSweepAssessment(1))
            self.assertTrue(payload.is_file())
            self.assertEqual(tmp_sweep.run_if_due(False, self.now + 1), tmp_sweep.SkippedSweepAssessment())
            report.assert_called_once()
        self.now += tmp_sweep.RUN_INTERVAL_SECONDS
        status, output = self.run_once()
        self.assertEqual(status, 0, output)
        self.assert_reviewed(payload)

    def test_a_run_waits_the_run_interval_after_the_last(self) -> None:
        self.now = time.time() + 8 * DAY
        idle = write(self.tmp / "shots" / "1.png")
        run = tmp_sweep.run

        def fixture_run(dry_run: bool, now: float, *, lint_settings: conf.ConfigRead,
                        scratch_settings: conf.ConfigRead) -> int:
            return run(dry_run, now, self.roots(), str(self.proc),
                       lint_settings=lint_settings, scratch_settings=scratch_settings)

        with (mock.patch.object(tmp_sweep, "default_roots", return_value=self.roots()),
              mock.patch.object(tmp_sweep, "run", side_effect=fixture_run),
              redirect_stdout(io.StringIO())):
            self.assertEqual(tmp_sweep.run_if_due(False, self.now), tmp_sweep.CompletedSweepAssessment(0))
            self.assertTrue(idle.exists())
            idle = write(self.tmp / "shots" / "2.png")
            self.assertEqual(tmp_sweep.run_if_due(False, self.now + tmp_sweep.RUN_INTERVAL_SECONDS - 100),
                             tmp_sweep.SkippedSweepAssessment())
            self.assertTrue(idle.is_file())
            self.assertEqual(tmp_sweep.run_if_due(False, self.now + tmp_sweep.RUN_INTERVAL_SECONDS),
                             tmp_sweep.CompletedSweepAssessment(0))
            self.assertTrue(idle.exists())
        self.assertEqual(len(list((Path.home() / removal_guard.LIST_DIRECTORY).iterdir())), 2)


@unittest.skipUnless(sys.platform == "linux", "the Mac uses its own removal kind")
class RunDataCase(TmpSweepCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"LINT_SWEEP_STATE_DIR": str(self.state)}))
        _ = self.enterContext(mock.patch.object(removal_approval, "initial_user_namespace", return_value=False))
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=report\n")

    def check_proof(self, kind: removal_approval.RemovalKind, folder: Path) -> None:
        reports: list[str] = []
        for _index in range(3):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(tmp_sweep.run(False, self.now, self.roots(), str(self.proc)), 0)
            report, = [line.removeprefix("removal list: ") for line in output.getvalue().splitlines()
                       if line.startswith("removal list: ")]
            self.assertTrue(Path(report).name.startswith("tmp_sweep-"))
            reports.append(report)
        first = sweep.first_run(kind)
        assert isinstance(first, sweep.FirstRun)
        self.assertEqual([row.path for row in first.rows], [folder])
        empty = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY).publish()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(sweep.prove_main([kind.value, *reports[:2], str(empty)]), 1)
        self.assertIn(f"no {kind.value} row", errors.getvalue())
        self.assertFalse(sweep.proof_state(kind)[1])
        self.assertEqual(sweep.prove_main([kind.value, *reports]), 0)
        self.assertTrue(sweep.proof_state(kind)[1])
        self.assertTrue(folder.is_dir())

    def change_at_rename(self, folder: Path, change: Callable[[Path], None]) -> AbstractContextManager[object]:
        rename = build_folders.rename_exclusive

        def rename_and_change(origin: int, source: str, target: int, destination: str) -> None:
            rename(origin, source, target, destination)
            if source == folder.name:
                change(folder.with_name(destination))

        return mock.patch.object(build_folders, "rename_exclusive", rename_and_change)

    def check_bubblewrap(self, test: str) -> None:
        sandbox = RemovalSandbox(self.tmp.parent / "sandbox")
        sandbox.configure()
        outside = sandbox.outside.read_bytes()
        result = sandbox.python("-c", """
import sys
import unittest
sys.path.insert(0, sys.argv.pop(1))
unittest.main(module=None)
""", str(LINUX_CHECKOUT), f"scripts.lint.test_tmp_sweep.{type(self).__name__}.{test}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


class RetiredRunTests(RunDataCase):
    kind: removal_approval.RemovalKind = removal_approval.RemovalKind.RETIRED_UNIT_RUN

    def retired(self, name: str, **fields: object) -> Path:
        run = self.unit / name
        _ = write(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: fixture_runtime_id(name), **fields}))
        _ = write(run / "tmp" / "trace")
        return run

    def test_one_row_for_the_whole_retired_run(self) -> None:
        run = self.retired("retired")
        live = self.unit / "live"
        _ = self.run_owner(live, LIVE_SESSION)
        _ = self.sweep()
        self.assertEqual(list(self.plan.rows), [run])
        row = self.plan.rows[run]
        self.assertEqual(row.reason, tmp_sweep.RETIRED_RUN_REASON)
        self.assertIs(sweep.row_kind(row), self.kind)
        self.assertEqual(self.kind.words, "retired unit runs")

    def test_retired_run_keep_reasons(self) -> None:
        opened = self.retired("open", open_phases=[{"id": "work"}])
        invalid = self.retired("invalid", open_phases="unknown")
        busy = self.retired("busy")
        fake_process(self.proc, 104, fds=(str(busy / "tmp/trace"),))
        recent = self.retired("recent")
        self.recent(recent / "tmp/trace")
        git = self.retired("git")
        _ = subprocess.run(["git", "init", "-q", str(git)], check=True, capture_output=True)
        named = self.retired("named")
        _ = self.open_run(named, ENDED_SESSION)
        worker = self.retired("worker")
        _ = write(named / "detached_runs/job.json", json.dumps({"status": "running", "cwd": str(worker / "tmp")}))
        result = self.sweep()
        for run, reason in ((opened, tmp_sweep.PHASE_OPEN), (invalid, tmp_sweep.UNREADABLE),
                            (busy, tmp_sweep.IN_USE), (recent, tmp_sweep.RECENT),
                            (git, tmp_sweep.GitWork.UNSAVED.value), (named, tmp_sweep.RunKeepReason.OPEN_RUN.value),
                            (worker, tmp_sweep.WORKER_USES)):
            self.assertNotIn(run, self.plan.rows)
            self.assertTrue(any(path.startswith(str(run)) for path in result.kept.get(reason, [])), (run, result.kept))

    def test_retired_run_proof_needs_three_matching_lists(self) -> None:
        self.check_proof(self.kind, self.retired("retired"))

    def test_retired_run_removal_requires_proof_and_approval(self) -> None:
        run = self.retired("retired")
        live = self.unit / "live"
        _ = self.run_owner(live, LIVE_SESSION)
        opened = self.retired("open", open_phases=[{"id": "work"}])
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=remove\n")
        self.assertIn("retired-unit-run proof record", tmp_sweep.summary(self.sweep()))
        self.assertIn(run, self.plan.rows)
        record = tmp_sweep.RETIRED_RUN_RULE.path()
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = record.write_text(json.dumps({"removal_lists": [f"tmp_sweep-{name}.jsonl" for name in "abc"]}))
        self.assertIn("waits for nate's approval", tmp_sweep.summary(self.sweep()))
        self.assertIn(run, self.plan.rows)
        self.assertTrue(run.exists())
        _ = removal_approval.write_record(self.kind, "test approval", "0" * 64, self.plan.publish())
        result = self.sweep()
        self.assertFalse(run.exists(), (result.kept, result.failed))
        self.assertTrue((live / unit_runs.STATE_FILE).exists())
        self.assertTrue((opened / "tmp/trace").exists())

    def test_staff_pointer_after_listing_keeps_the_run(self) -> None:
        run = self.retired("retired")
        entry = next(item for item in tmp_sweep.judge_entries(self.roots(), self.now, str(self.proc))
                     if isinstance(item, tmp_sweep.RetiredRun))
        _ = self.open_run(run, ENDED_SESSION)
        with (mock.patch.object(removal_proof.RemovalProof, "proved", return_value=True),
              mock.patch.object(removal_approval, "approval_fault", return_value="")):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), self.roots())
        self.assertEqual(reason, tmp_sweep.RunKeepReason.OPEN_RUN.value)
        self.assertTrue((run / "tmp/trace").exists())

    def test_retired_run_removal_in_bubblewrap(self) -> None:
        self.check_bubblewrap("test_retired_run_removal_requires_proof_and_approval")


class AstraReviewTests(RunDataCase):
    now: float = 0.0
    root: Path = Path()
    kind: removal_approval.RemovalKind = removal_approval.RemovalKind.ASTRA_REVIEW

    @override
    def setUp(self) -> None:
        super().setUp()
        self.now += 6 * DAY
        self.root = self.tmp / "astra"
        _ = self.enterContext(mock.patch.object(unit_runs, "ASTRA_RUN_ROOT", self.root))

    def job(self, folder: Path) -> astra_work.DocumentJob:
        brief = astra_work.DocumentBrief(LIVE_SESSION, str(folder), "reviewer", "", str(self.tmp), "Review", (), ())
        profile = astra_work.JobProfile("codex", "astra", "xhigh", "", "test")
        return astra_work.reserve_document_job(folder, brief, profile)

    def test_astra_review_removal(self) -> None:
        from scripts.production import behavior_check

        old = self.root / "behavior-old_1234"
        key = "c" * 64
        _ = write(old / "review-key", key)
        _ = write(behavior_check.record_path(key).with_suffix(".run"), str(old))
        behavior_check.write_record(key, behavior_check.Clear(write(old / "completed-reply.txt", "clear")))
        job = self.job(old)
        outcome = astra_work.DocumentJobOutcome("completed", "clear", "notice", accepted=True, cleaned=True)
        astra_work.write_document_job(old, replace(job, outcome=outcome))
        opened = self.root / "behavior-open1234"
        _ = self.job(opened)
        _ = write(opened / "completed-reply.txt", "pending delivery")
        named = self.root / "consultation-name1234"
        _ = write(named / "review.md")
        _ = write_list_item(record_store.list_root(), named.name)
        self.recent(write(self.root / "behavior-new_1234/diffs/1.patch"))
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=remove\n")
        self.assertIn("astra-review proof record", tmp_sweep.summary(self.sweep()))
        self.assertEqual(list(self.plan.rows), [old])
        self.assertIs(sweep.row_kind(self.plan.rows[old]), self.kind)
        self.check_proof(self.kind, old)
        self.assertIn("waits for nate's approval", tmp_sweep.summary(self.sweep()))
        _ = removal_approval.write_record(self.kind, "test approval", "0" * 64, self.plan.publish())
        entry = next(item for item in tmp_sweep.judge_entries(self.roots(), self.now, str(self.proc))
                     if isinstance(item, tmp_sweep.EndedAstraReview))
        _ = self.enterContext(mock.patch.object(tmp_sweep, "default_roots", return_value=self.roots()))
        lock = self.enterContext((old / "document-job.lock").open("rb"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertIn("document job lock", tmp_sweep.remove_run_data(entry, self.now, str(self.proc), self.roots()))
        fcntl.flock(lock, fcntl.LOCK_UN)
        legacy = self.root / "20261111T110829Z-2404584"
        _ = write(legacy / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: fixture_runtime_id("retired")}))
        fixture = self.tmp.parent
        expected = {path: data for path, data in inventory(fixture).items()
                    if not (fixture / path).is_relative_to(old) and not (fixture / path).is_relative_to(legacy)}
        result = self.sweep()
        self.assertEqual(inventory(fixture), expected, (result.kept, result.failed))

    def test_astra_removal_in_bubblewrap(self) -> None:
        self.check_bubblewrap("test_astra_review_removal")

    def test_astra_review_changes_before_removal(self) -> None:
        from scripts.production import behavior_check

        folder = self.root / "behavior-late1234"
        reply = write(folder / "completed-reply.txt", "old")
        job_lock = self.enterContext(write(folder / "document-job.lock").open("rb"))
        key = "d" * 64
        pointer = behavior_check.record_path(key).with_suffix(".run")
        _ = write(pointer, str(folder))
        dispatch = self.enterContext(pointer.with_suffix(".lock").open("w"))
        job = self.job(folder)
        outcome = astra_work.DocumentJobOutcome("completed", "clear", "notice", accepted=True, cleaned=True)
        astra_work.write_document_job(folder, replace(job, outcome=outcome))
        roots = self.roots()
        self.check_proof(self.kind, folder)
        _ = self.sweep()
        _ = removal_approval.write_record(self.kind, "test approval", "0" * 64, self.plan.publish())
        entry = next(item for item in tmp_sweep.judge_entries(roots, self.now, str(self.proc))
                     if isinstance(item, tmp_sweep.EndedAstraReview))

        def remove() -> str:
            return tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)

        with mock.patch.object(tmp_sweep, "default_roots", return_value=roots):
            fake_process(self.proc, 105, fds=(str(reply),))
            self.assertEqual(remove(), tmp_sweep.IN_USE)
            self.assertEqual(reply.read_text(), "old")
            shutil.rmtree(self.proc / "105")

            for lock, reason in ((job_lock, "document job lock"), (dispatch, "dispatch lock")):
                descriptor = lock.fileno()

                def hold(_stage: Path, handle: int = descriptor) -> None:
                    fcntl.flock(handle, fcntl.LOCK_EX)

                with self.subTest(reason=reason), self.change_at_rename(folder, hold):
                    self.assertIn(reason, remove())
                    self.assertEqual(reply.read_text(), "old")
                fcntl.flock(lock, fcntl.LOCK_UN)

            def update(stage: Path) -> None:
                _ = write(stage / reply.name, "new")

            with self.change_at_rename(folder, update):
                self.assertIn("changed", remove())
                self.assertEqual(reply.read_text(), "new")

        run = self.tmp / "new-root/run"
        _ = self.open_run(run, LIVE_SESSION)
        _ = write(run / "detached_runs/job.json", json.dumps({"status": "running", "cwd": str(folder)}))
        updated = replace(roots, runs=(*roots.runs, str(run.parent)))
        with mock.patch.object(tmp_sweep, "default_roots", return_value=updated):
            self.assertEqual(remove(), tmp_sweep.WORKER_USES)
        with mock.patch.object(tmp_sweep, "default_roots", return_value=roots):
            original = folder.rename(self.tmp.parent / "original")
            _ = write(reply, "replacement")
            self.assertIn("changed", remove())
            self.assertEqual(reply.read_text(), "replacement")
            _ = folder.rename(self.tmp.parent / "replacement")
            _ = original.rename(folder)
            _ = write(self.issues / "late.md", folder.name)
            self.assertIn("late.md", remove())

    def test_astra_question_without_landing_record(self) -> None:
        from scripts.production import behavior_check
        from scripts.review_links import reply_proofs, test_answer_sources

        fixture = test_answer_sources.AnswerSourceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        owner = test_answer_sources.OWNER.id
        _ = fixture.native("question-review", {"since": test_answer_sources.FILED, "text": "Review",
                           "question": "Accept?", "review_id": "Q1"}, asker=owner)
        key = "f" * 64
        identity = reply_proofs.StaffQuestionIdentity(owner, "Q1")
        with reply_proofs.publishing(identity, reply_proofs.NoteProof(request=reply_proofs.StaffQuestionRequestKey(key))):
            pass
        path = behavior_check.record_path(key)
        _ = write(path.with_suffix(".owner"), f"{owner}\n")
        folder = write(self.root / "behavior-ask_1234/review-key", key).parent
        reason = astra_sweep.keep_reason(folder, test_answer_sources.MEMBERS, astra_sweep.ReviewPointers(), frozenset({key}))
        self.assertEqual(reason, astra_sweep.WAITING)
        self.assertIs(behavior_check.read_record(key), behavior_check.NoReview.MISSING)

    def test_astra_review_guards(self) -> None:
        from scripts.production import behavior_check

        key = "b" * 64
        waiting = write(self.root / "behavior-wait1234/completed-reply.txt").parent
        _ = write(behavior_check.record_path(key).with_suffix(".part-1.run"), str(waiting))
        behavior_check.write_record(key, behavior_check.Waiting("Q1", "owner"))
        _ = write(self.root / "behavior-key_1234/review-key", key)
        for digit in ("c", "d"):
            path = behavior_check.record_path(digit * 64)
            damaged = empty_tree(self.root / f"behavior-record0{digit}")
            _ = write(path.with_suffix(".run"), str(damaged))
            if digit == "c":
                _ = write(path, "{")
            else:
                os.mkfifo(path)
        _ = write(self.root / "20261111T110829Z-12345678/log")
        recent = write(self.root / "behavior-time1234/log").parent
        self.recent(recent)
        shared = write(self.root / "behavior-hard1234/log")
        (self.tmp.parent / "linked").hardlink_to(shared)
        for bare in (self.root / "behavior-bare1234", self.root / "behavior-deep1234/repo"):
            (bare / "objects").mkdir(parents=True)
            _ = write(bare / "HEAD", "ref: refs/heads/main")
        pending = empty_tree(self.root / "behavior-job_1234")
        _ = write(astra_work.document_jobs_root() / "pending" / ("e" * 64), str(pending))
        launch = empty_tree(self.root / "behavior-pane1234/diffs")
        _ = staff.create_session("astra-launch", fixture_runtime_id("launch"), staff.SessionLaunchFolder(
            remote.local_machine(), launch), staff.SessionHome(self.tmp.parent / "codex"))
        _ = write(self.root / "behavior-damaged1/document-job.json", "{")
        _ = write(self.root / "behavior-unknown/review.md")
        fake_process(self.proc, 104, cwd=str(empty_tree(self.root / "behavior-busy1234") / "work"),
                     fds=(str(write(self.root / "behavior-file1234/log")),))
        parent = self.open_run(empty_tree(self.root / "behavior-staff123"), LIVE_SESSION)
        worker = fixture_worker("reader", parent.id, backend=staff.CodexBackend(self.tmp.parent / "codex"))
        _ = write(self.root / "behavior-worker01" / unit_runs.STATE_FILE, json.dumps({
            unit_runs.OWNER_FIELD: parent.id, "pass": {"reader": {"worker_id": worker.id, "status": "completed"}},
        }))
        _ = write(self.root / "behavior-nojob123/document-job.lock", "")
        _ = write(self.root / "behavior-active01" / unit_runs.STATE_FILE, json.dumps({
            "pass": {"reader": {"status": "active"}},
        }))
        _ = write(self.root / "behavior-refused1" / unit_runs.STATE_FILE, json.dumps({
            "pass": {"reader": {"status": "refused"}},
        }))
        broken_off = self.root / "behavior-broken01"
        _ = write(broken_off / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: parent.id, "pass": {}}))
        for index, invalid in enumerate(("broken", "  ")):
            _ = write(self.root / f"behavior-badid00{index}" / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: invalid}))
        busy = empty_tree(self.root / "behavior-lockonly")
        _ = write(behavior_check.record_path("a" * 64).with_suffix(".run"), str(busy))
        (self.root / "behavior-link1234").symlink_to(self.issues)
        _ = write(self.root / "behavior-git_1234/log")
        _ = subprocess.run(["git", "init", "-q", str(self.root / "behavior-git_1234")], check=True)
        _ = write(self.root / "behavior-lock1234/review-key", "a" * 64)
        lock = self.enterContext(behavior_check.record_path("a" * 64).with_suffix(".lock").open("w"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        for name, accepted, cleaned in (("accept01", False, True), ("cleanup1", True, False)):
            folder = self.root / f"behavior-{name}"
            job = self.job(folder)
            outcome = astra_work.DocumentJobOutcome("completed", "clear", "notice", accepted, cleaned)
            astra_work.write_document_job(folder, replace(job, outcome=outcome))
        _ = write(self.root / "behavior-owner123" / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: 1}))
        control = write(self.root / "consultation-free1234/review.md").parent
        result = self.sweep()
        self.assertEqual(set(self.plan.rows), {control, broken_off}, result.kept)
        self.assertIn(str(waiting), result.kept[astra_sweep.WAITING])
        self.assertIn(str(busy), result.kept["a program holds the review dispatch lock"])
        from scripts.lib import installed_tools

        def private_profiles(name: str) -> tuple[Path, ...]:
            return (self.tmp.parent / "bin" / name,)

        pane = write(self.root / "behavior-herdr123/consultation-session", "missing").parent
        with (mock.patch.object(installed_tools, "profile_tool_paths", private_profiles),
              mock.patch.dict(os.environ, {"HERDR_BIN": "", "PATH": str(self.tmp.parent / "bin")})):
            result = self.sweep()
        self.assertIn(str(pane), [path for reason, paths in result.kept.items() if "herdr" in reason for path in paths])
        (pane / "consultation-session").unlink()
        pointer = behavior_check.record_path("e" * 64).with_suffix(".run")
        os.mkfifo(pointer)
        result = self.sweep()
        self.assertIn(str(control), [path for reason, paths in result.kept.items() if str(pointer) in reason for path in paths])
        pointer.unlink()
        self.issues.rmdir()
        with redirect_stderr(io.StringIO()):
            result = self.sweep()
        self.assertIn(str(control), [path for reason, paths in result.kept.items() if "cannot be read" in reason for path in paths])


class EndedScratchTests(RunDataCase):
    now: float = 0.0
    live: frozenset[str] | None = None
    kind: removal_approval.RemovalKind = removal_approval.RemovalKind.SCRATCH

    def test_session_scratch_guards(self) -> None:
        self.now += 6 * DAY
        live = self.project / LIVE_SESSION
        current, worker, recent, busy, control = (
            self.project / fixture_runtime_id(label) for label in ("current", "worker", "recent", "busy", "control"))
        other = self.project / "notes"
        for folder in (live, recent, busy, other):
            _ = write(folder / "trace")
        for folder in (current, worker, control):
            _ = empty_tree(folder)
        paused = fixture_member("showrunner", name="paused", runtime_id=current.name)
        run = self.unit / "active"
        _ = self.open_run(run, LIVE_SESSION)
        _ = write(run / "detached_runs/job.json", json.dumps({"status": "running", "cwd": str(worker)}))
        os.utime(recent / "trace", (self.now - 6 * DAY, self.now - 6 * DAY))
        fake_process(self.proc, 105, fds=(str(busy / "trace"),))
        result = self.sweep()
        self.assertIs(sweep.row_kind(self.plan.rows[control]), self.kind)
        for folder, reason in (
            (live, tmp_sweep.SESSION_RUNS), (current, "a staff row names this session"),
            (worker, tmp_sweep.WORKER_USES), (recent, tmp_sweep.IDLE_AND_UNUSED),
            (busy, tmp_sweep.IN_USE), (other, tmp_sweep.IDLE_AND_UNUSED),
            (control, tmp_sweep.NO_SESSIONS), (control, "incomplete staff record"), (control, tmp_sweep.UNREADABLE),
        ):
            with self.subTest(folder=folder.name, reason=reason):
                if reason == tmp_sweep.NO_SESSIONS:
                    self.unreadable_sessions()
                    result = self.sweep()
                elif reason == "incomplete staff record":
                    self.live = frozenset({LIVE_SESSION})
                    unknown = {**paused.to_json(), "kind": "visitor", "current_session": control.name}
                    write_text_atomic(self.tmp.parent / "staff.json", json.dumps({"schema": 2, "rows": [unknown]}))
                    with redirect_stderr(io.StringIO()):
                        result = self.sweep()
                elif reason == tmp_sweep.UNREADABLE:
                    self.live = frozenset({LIVE_SESSION})
                    write_text_atomic(self.tmp.parent / "staff.json", "not json")
                    with redirect_stderr(io.StringIO()):
                        result = self.sweep()
                if reason == tmp_sweep.IDLE_AND_UNUSED:
                    self.assertIsNone(sweep.row_kind(self.plan.rows[folder]))
                else:
                    self.assertNotIn(folder, self.plan.rows)
                    self.assertTrue(any(reason in why and any(path.startswith(str(folder)) for path in paths)
                                        for why, paths in result.kept.items()), result.kept)

    def test_a_folder_that_holds_a_file_stays(self) -> None:
        self.now += 6 * DAY
        self.session_root: Path = Path(self.enterContext(short_socket_directory()))
        self.project: Path = self.session_root / "-p"
        filled, linked, piped, bound, closed = (
            empty_tree(self.project / fixture_runtime_id(label)) for label in ("file", "link", "pipe", "socket", "closed"))
        _ = write(filled / "work/trace")
        (linked / "work/link").symlink_to(self.tmp)
        os.mkfifo(piped / "work/pipe")
        self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(bound / "work/s"))
        (closed / "work").chmod(0)
        self.addCleanup((closed / "work").chmod, 0o700)
        result = self.sweep()
        self.assertEqual(self.plan.rows, {})
        self.assertEqual(sorted(result.kept["the folder holds a file or too many folders"]), sorted(map(str, (filled, linked, piped, bound))))
        self.assertEqual(result.kept[tmp_sweep.UNREADABLE], [str(closed)])
        self.assertFalse(tmp_sweep.holds_no_file(str(closed)))

    def move_to_a_new_conversation(self, staff_id: str) -> None:
        """Save a staff row with this id and another current session."""
        row = fixture_member("showrunner", name="moved", runtime_id=staff_id).to_json()
        self.assertEqual(row["id"], staff_id)
        write_text_atomic(self.tmp.parent / "staff.json", json.dumps(
            {"schema": 2, "rows": [{**row, "current_session": fixture_runtime_id("new conversation")}]}))

    def test_the_folder_with_the_staff_id_of_a_live_unit_stays(self) -> None:
        self.now += 6 * DAY
        folder = empty_tree(self.project / ENDED_SESSION)
        self.move_to_a_new_conversation(ENDED_SESSION)
        result = self.sweep()
        self.assertEqual(self.plan.rows, {})
        self.assertEqual(result.kept["a staff row has this id"], [str(folder)])

    def test_scratch_removal_requires_proof_and_approval(self) -> None:
        self.now += 6 * DAY
        root = self.tmp / "session"
        folder = empty_tree(root / ENDED_SESSION)
        filled = write(root / fixture_runtime_id("filled") / "trace", "ended")
        live = write(root / LIVE_SESSION / "trace", "live")
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=remove\n")
        self.assertIn("scratch proof record", tmp_sweep.summary(self.sweep()))
        self.assertTrue(folder.is_dir())
        self.check_proof(self.kind, folder)
        self.assertIn("waits for nate's approval", tmp_sweep.summary(self.sweep()))
        self.assertTrue(folder.is_dir())
        _ = removal_approval.write_record(self.kind, "test approval", "0" * 64, self.plan.publish())
        with mock.patch.object(tmp_sweep, "default_roots", return_value=self.roots()):
            result = self.sweep()
        self.assertFalse(folder.exists(), (result.kept, result.failed))
        self.assertEqual(live.read_text(), "live")
        self.assertEqual(filled.read_text(), "ended")
        lines = [line for log in Path(os.environ["BUILDLOG_DIR"]).glob("*/*.jsonl")
                 for line in log.read_text().splitlines()]
        row, = [cast(dict[str, object], json.loads(line)) for line in lines]
        self.assertEqual((row["kind"], row["cause"], row["folder"], row["bytes_freed"], row["extent"]),
                         ("sweep_trim", "ended session scratch", str(folder), 0, "whole"))

    def test_scratch_removal_in_bubblewrap(self) -> None:
        self.check_bubblewrap("test_scratch_removal_requires_proof_and_approval")

    def approved_scratch(self, folder: Path) -> tmp_sweep.EndedScratch:
        self.now += 6 * DAY
        self.check_proof(self.kind, folder)
        _ = self.sweep()
        _ = removal_approval.write_record(self.kind, "test approval", "0" * 64, self.plan.publish())
        return next(item for item in tmp_sweep.judge_entries(self.roots(), self.now, str(self.proc))
                    if isinstance(item, tmp_sweep.EndedScratch))

    def test_an_open_folder_in_the_tree_keeps_it(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        entry = self.approved_scratch(folder)
        roots = self.roots()
        with mock.patch.object(tmp_sweep, "default_roots", return_value=roots):
            descriptor = os.open(folder / "work", os.O_RDONLY)
            try:
                self.assertEqual(tmp_sweep.remove_run_data(entry, self.now, "/proc", roots), tmp_sweep.IN_USE)
            finally:
                os.close(descriptor)
            self.assertEqual(tmp_sweep.remove_run_data(entry, self.now, "/proc", roots), "")
        self.assertFalse(folder.exists())

    def test_borrowed_git_objects_keep_the_folder(self) -> None:
        folder = self.project / ENDED_SESSION
        (folder / "store/objects/aa").mkdir(parents=True)
        entry = self.approved_scratch(folder)
        session = self.tmp.parent / "borrower-session"
        borrower = session / "unit/clone"
        _ = write(borrower / ".git/objects/info/alternates", f"{folder / 'store/objects'}\n")
        roots = self.roots()
        with (mock.patch.dict(os.environ, {"SESSION_TEMP_ROOT": str(session)}),
              mock.patch.object(tmp_sweep, "default_roots", return_value=roots)):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)
        self.assertEqual(reason, f"borrowed: {borrower} still uses its git objects")
        self.assertTrue(folder.is_dir())

    def approved_removal(self, folder: Path, change: AbstractContextManager[object]) -> str:
        """Remove the folder with the approval while the change is active."""
        entry = self.approved_scratch(folder)
        roots = self.roots()
        with mock.patch.object(tmp_sweep, "default_roots", return_value=roots), change:
            return tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)

    def removal_with_change_at_rename(self, folder: Path, change: Callable[[Path], None]) -> str:
        """Remove the folder. Give its stage path to the change after the rename."""
        return self.approved_removal(folder, self.change_at_rename(folder, change))

    def test_session_starts_at_rename(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)

        def start(_stage: Path) -> None:
            self.live = frozenset({ENDED_SESSION})

        self.assertEqual(self.removal_with_change_at_rename(folder, start), tmp_sweep.SESSION_RUNS)
        self.assertTrue((folder / "work").is_dir())

    def test_file_at_rename_keeps_the_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)

        def add_file(stage: Path) -> None:
            _ = write(stage / "work/late", "needed")

        self.assertEqual(self.removal_with_change_at_rename(folder, add_file), "the folder holds a file or too many folders")
        self.assertEqual((folder / "work/late").read_text(), "needed")

    def test_file_after_the_last_check_keeps_the_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        check = build_folders.check_fixed_removal

        def check_and_add_file(path: Path, parent: build_folders.AuthorizedRemovalParent, *,
                               source: Path | build_folders.UnrecordedRemovalSource, repair_access: bool) -> None:
            check(path, parent, source=source, repair_access=repair_access)
            _ = write(path / "work/late", "needed")

        reason = self.approved_removal(folder, mock.patch.object(build_folders, "check_fixed_removal", check_and_add_file))
        self.assertIn("work/late: the entry is not a folder", reason)
        self.assertEqual((folder / "work/late").read_text(), "needed")

    def add_late_file(self, folder: int) -> None:
        descriptor = os.open("work/late", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=folder)
        _ = os.write(descriptor, b"needed")
        os.close(descriptor)

    def test_file_after_the_folder_listing_keeps_the_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        listdir = os.listdir

        def list_and_add_file(listed: int) -> list[str]:
            names = listdir(listed)
            if names == ["work"]:
                self.add_late_file(listed)
            return names

        reason = self.approved_removal(folder, mock.patch.object(os, "listdir", list_and_add_file))
        self.assertIn("work/late: the entry is not a folder", reason)
        self.assertEqual((folder / "work/late").read_text(), "needed")

    def test_file_before_rmdir_keeps_the_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        rmdir = os.rmdir

        def add_file_and_remove(name: str, *, dir_fd: int) -> None:
            if name == "work":
                self.add_late_file(dir_fd)
            rmdir(name, dir_fd=dir_fd)

        reason = self.approved_removal(folder, mock.patch.object(os, "rmdir", add_file_and_remove))
        self.assertIn(os.strerror(ENOTEMPTY), reason)
        self.assertEqual((folder / "work/late").read_text(), "needed")

    def test_staff_id_at_rename_keeps_the_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)

        def add_row(_stage: Path) -> None:
            self.move_to_a_new_conversation(ENDED_SESSION)

        self.assertEqual(self.removal_with_change_at_rename(folder, add_row), "a staff row has this id")
        self.assertTrue((folder / "work").is_dir())

    def test_file_after_listing_keeps_the_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        entry = self.approved_scratch(folder)
        late = write(folder / "work/late", "needed")
        roots = self.roots()
        with mock.patch.object(tmp_sweep, "default_roots", return_value=roots):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)
        self.assertEqual(reason, "the folder holds a file or too many folders")
        self.assertEqual(late.read_text(), "needed")

    def test_new_run_root_after_listing_keeps_worker_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        entry = self.approved_scratch(folder)
        roots = self.roots()
        run = self.tmp / "new-root/run"
        _ = self.open_run(run, LIVE_SESSION)
        _ = write(run / "detached_runs/job.json", json.dumps({"status": "running", "cwd": str(folder)}))
        updated = replace(roots, runs=(*roots.runs, str(run.parent)))
        with mock.patch.object(tmp_sweep, "default_roots", return_value=updated):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)
        self.assertEqual(reason, tmp_sweep.WORKER_USES)
        self.assertTrue(folder.is_dir())

    def test_removed_scratch_with_a_leftover_lease_still_has_a_log_entry(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        entry = self.approved_scratch(folder)
        roots = self.roots()
        with (mock.patch.object(tmp_sweep, "default_roots", return_value=roots),
              mock.patch.object(build_folders.HeldFolderRemovalLease, "retire_removal_metadata", side_effect=OSError),
              redirect_stdout(io.StringIO()) as output):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)
        self.assertEqual(reason, "")
        self.assertFalse(folder.exists())
        lease, = folder.parent.glob(".removing-*.lease.json")
        self.assertIn(str(lease), output.getvalue())
        log, = Path(os.environ["BUILDLOG_DIR"]).glob("*/*.jsonl")
        self.assertEqual(log.read_text().count("ended session scratch"), 1)

    def test_note_after_listing_keeps_the_folder(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        entry = self.approved_scratch(folder)
        note = write(self.issues / "late.md", f"See {folder / 'work'}.")
        roots = self.roots()
        with mock.patch.object(tmp_sweep, "default_roots", return_value=roots):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)
        self.assertEqual(reason, f"a note names a path in this folder: {note}")
        self.assertTrue(folder.is_dir())

    def test_session_starts_after_listing(self) -> None:
        folder = empty_tree(self.project / ENDED_SESSION)
        entry = self.approved_scratch(folder)
        self.live = frozenset({ENDED_SESSION})
        roots = self.roots()
        with mock.patch.object(tmp_sweep, "default_roots", return_value=roots):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), roots)
        self.assertEqual(reason, tmp_sweep.SESSION_RUNS)
        self.assertTrue(folder.is_dir())


# No test can set the ctime of a file, so the command reads a clock that is eight days ahead.
CLOCK_AHEAD = """
import runpy
import sys
import time

now = time.time
time.time = lambda: now() + 8 * 86400
sys.argv = sys.argv[1:]
""" + PRIVATE_DOCS + """
runpy.run_path(sys.argv[0], run_name="__main__")
"""
APPROVED_RUN = "the run with the approval"
SCRATCH_COMMAND_PROOF = """
import json
from pathlib import Path
import subprocess
import sys

checkout, hold, clock, approved_run, live, ended, roots, note, *used = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.lib.process_supervisor import launch, run
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import check_kept_without_approval, inventory
from scripts.message.process_identity import process_start


def hold_path(path):
    child = launch([sys.executable, "-c", hold, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline() == "ready\\n"
    return child


def sweep(*command):
    # The nightly job starts the scratch sweep with the default command.
    script, *arguments = command or ("sweep.py", "--unused-folders", "--all-machines")
    return run([checkout + "/scripts/lib/py", "-c", clock, checkout + "/scripts/lint/" + script, *arguments], timeout=60)


# The live session has a process. The record of the ended session names the same process with another start.
session, *holders = map(hold_path, ("/", *used))
for name, identity, start in (("live", live, process_start(session.pid)), ("ended", ended, "1")):
    (Path.home() / f".claude/sessions/{name}.json").write_text(json.dumps(
        dict(pid=session.pid, sessionId=identity, name=name, messagingSocketPath="", updatedAt=1, procStart=start)))
folders = [Path(root) for root in roots.split(":")]
check_kept_without_approval(RemovalKind.SCRATCH, sweep, *folders)
# Each run moves this stamp. Without the stamp, the scratch sweep is due again.
stamp = Path.home() / "sweep/tmp-sweep.stamp"
stamp.unlink()
# With the approval, one unreadable note keeps each folder in both commands.
before = [inventory(root) for root in folders]
mode = Path(note).stat().st_mode
Path(note).chmod(0)
for command in ((), ("tmp_sweep.py",)):
    result = sweep(*command)
    assert [inventory(root) for root in folders] == before, result.stdout + result.stderr
Path(note).chmod(mode)
stamp.unlink()
print(approved_run)
result = sweep()
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class ScratchCommandProofTests(unittest.TestCase):
    """List 6245: the timer command with the real process scan, session check and staff record.

    The clock is eight days ahead."""

    def test_the_timer_removes_only_folders_of_ended_sessions_and_only_with_the_approval(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="scratch-command-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        configure_folder_references(sandbox)
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        sandbox.write_proof(tmp_sweep.ENDED_SCRATCH_RULE.record)
        tree = Path(f"claude-{os.getuid()}") / PROJECT
        # The three places of a scratch folder: the old session root, /tmp, and the temporary folder of a named session.
        forms = (Path("/tmp/claude/session"), Path("/tmp") / tree, Path("/session/show/unit/tmp") / tree)
        names = ("ended", "mentioned", "live", "staff", "worker", "moved", "opened", "working", "filled", "linked", "issue", "note", "item")
        ids = {name: fixture_runtime_id(f"scratch-command-{name}") for name in names}
        folders = {name: [form / session for form in forms] for name, session in ids.items()}
        for folder in (folder for each in folders.values() for folder in each):
            _ = empty_tree(sandbox.host_path(folder))
        for folder in folders["opened"] + folders["filled"]:
            _ = write(sandbox.host_path(folder / "work/trace"), folder.name)
        keep = write(sandbox.host_path(sandbox.home / "keep.txt"), "keep this content\n")
        for folder in folders["linked"]:
            sandbox.host_path(folder / "escape").symlink_to(sandbox.home / "keep.txt")
        vault = sandbox.home / "rust/hanadocs"
        state = sandbox.home / ".local/state/showrunner"
        issue, note = vault / "issues/a case.md", vault / "bob/study/a note.md"
        _ = write(sandbox.host_path(issue), "".join(f"![[{folder}/work/trace]]\n" for folder in folders["issue"]))
        # A path can be cut to the session id and the rest. An id with no path keeps nothing.
        _ = write(sandbox.host_path(note), f"{ids['note']}/work/trace\n| {ids['mentioned']} | claude --resume {ids['mentioned']} |\n")
        item = write_list_item(sandbox.host_path(state), f"The trace is {folders['item'][0]}/work/trace.")
        for form in forms:
            _ = write(sandbox.host_path(form / "notes/trace"))
            _ = write(sandbox.host_path(form / "notes.txt"))
        # The scratch rule does not cover the session folder of the same ended session.
        _ = write(sandbox.host_path(Path("/session") / ids["ended"] / "notes.txt"))
        _ = write(sandbox.host_path(Path("/build/proof/notes.txt")))
        staff_file = sandbox.host_path(sandbox.home / "staff.json")
        record = cast(dict[str, object], json.loads(staff_file.read_text()))
        rows = cast(list[dict[str, object]], record["rows"])
        unit = next(row for row in rows if row["kind"] == "unit")
        unit["current_session"] = ids["staff"]
        rows.append({"id": fixture_runtime_id("scratch-command-row"), "parent": unit["id"], "kind": "worker",
                     "name": "impl1", "current_session": ids["worker"]})
        rows.append({"id": ids["moved"], "parent": unit["id"], "kind": "worker",
                     "name": "impl2", "current_session": fixture_runtime_id("scratch-command-new-conversation")})
        _ = staff_file.write_text(json.dumps(record))
        trees = [sandbox.host_path(Path(name)) for name in ("/session", "/tmp", "/build", str(sandbox.home / "rust"))]
        before = [inventory(root) for root in trees]
        outside = sandbox.outside.read_bytes()

        used = [str(folder / "work/trace") for folder in folders["opened"]]
        used += [str(folder / "work") for folder in folders["working"]]
        result = sandbox.python("-c", SCRATCH_COMMAND_PROOF, str(LINUX_CHECKOUT), HOLD, CLOCK_AHEAD, APPROVED_RUN,
                                ids["live"], ids["ended"], f"/session:/tmp/claude:{forms[1].parent}:/build", str(note), *used)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        summaries = sandbox.host_path(sandbox.home / "sweep" / tmp_sweep.LOG_NAME).read_text().splitlines()
        waiting, *unreadable, approved = (cast(dict[str, dict[str, list[str]]], json.loads(line))["kept_paths"] for line in summaries)
        fault = approval_fault_line(removal_approval.RemovalKind.SCRATCH, sandbox.home)
        ended = sorted(map(str, folders["ended"] + folders["mentioned"]))
        self.assertEqual(waiting[fault], ended)
        self.assertNotIn(fault, approved)
        unreadable_note = f"the notes and the List cannot be read: [Errno 13] Permission denied: '{note}'"
        stay = sorted([*ended, *(str(folder) for name in ("issue", "note", "item") for folder in folders[name])])
        self.assertEqual([run[unreadable_note] for run in unreadable], [stay, stay])
        named = "a note names a path in this folder: "
        for name, reason in (("live", tmp_sweep.SESSION_RUNS), ("staff", "a staff row names this session"),
                             ("worker", "a staff row names this session"), ("moved", "a staff row has this id"),
                             ("opened", tmp_sweep.IN_USE), ("working", tmp_sweep.IN_USE),
                             ("filled", tmp_sweep.NOT_EMPTY), ("linked", tmp_sweep.NOT_EMPTY),
                             ("issue", f"{named}{issue}"), ("note", f"{named}{note}"),
                             ("item", f"{named}{state / item.relative_to(sandbox.host_path(state))}")):
            for folder in folders[name]:
                for run in (waiting, approved):
                    self.assertTrue(any(path.partition(":")[0] == str(folder) for path in run.get(reason, [])),
                                    (name, folder, run))
        removed = set(re.findall(r"(?m)^tmp sweep: removed (.+) \(ended session scratch folder\)$",
                                 printed.partition(APPROVED_RUN)[2]))
        self.assertEqual(removed, set(ended), printed)
        gone = [sandbox.host_path(Path(folder)) for folder in ended]
        for root, entries in zip(trees, before, strict=True):
            after = inventory(root)
            stays = {path: entry for path, entry in entries.items()
                     if not any((root / path).is_relative_to(folder) for folder in gone)}
            self.assertEqual({path: after.get(path) for path in stays}, stays, printed)
        for folder in gone:
            self.assertFalse(os.path.lexists(folder), printed)
        self.assertEqual(keep.read_text(), "keep this content\n")
        self.assertEqual(sandbox.outside.read_bytes(), outside)


class NoApprovalTests(RunDataCase):
    def test_remove_mode_only_lists_each_kind_with_no_approval(self) -> None:
        live = self.unit / "live"
        _ = self.run_owner(live, LIVE_SESSION)
        closed = write(live / "phases/closed/bulk/trace").parent.parent
        retired = self.unit / "retired"
        _ = write(retired / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: fixture_runtime_id("retired")}))
        scratch_entry = write(live / "tmp/scratch")
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=remove\n")
        with (mock.patch.object(removal_proof.RemovalProof, "proved", return_value=True),
              mock.patch.object(build_folders, "remove_build_folder", side_effect=AssertionError("removal with no approval"))):
            result = self.sweep()
        self.assertEqual({path: sweep.row_kind(row) for path, row in self.plan.rows.items()}, {
            closed: None, retired: removal_approval.RemovalKind.RETIRED_UNIT_RUN,
            scratch_entry: None})
        self.assertEqual(result.failed, [])
        self.assertTrue(all(path.exists() for path in (closed, retired, scratch_entry)))


class EndedWorkTests(RunDataCase):
    kind: removal_approval.RemovalKind = removal_approval.RemovalKind.ENDED_WORK_FOLDER
    run_folder: Path = Path()
    items: dict[str, ended_work.WorkEnd] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.run_folder = self.unit / "live"
        _ = self.run_owner(self.run_folder, LIVE_SESSION)
        self.items = {}
        _ = self.enterContext(mock.patch.object(ended_work, "item_ends", side_effect=self.item_ends))

    def item_ends(self, _names: object) -> dict[str, ended_work.WorkEnd]:
        return self.items

    def days_ago(self, days: float) -> datetime:
        return datetime.fromtimestamp(self.now - days * DAY, UTC)

    def work(self, name: str, *, item: str = "", days: float | None = 20, started: float = 30,
             parent: Path | None = None) -> Path:
        """A work folder with notes and a trace. Its work ended this many days ago, or is open."""
        folder = (parent or self.run_folder / "phases") / name
        _ = write(folder / "notes")
        _ = write(folder / "bulk/trace")
        end = "" if days is None else self.days_ago(days).isoformat()
        work_record.write(folder, work_record.WorkRecord(work_record.WorkKind.PHASE, name, item,
                                                         self.days_ago(started).isoformat(), end))
        return folder

    def results(self, *folders: Path) -> dict[str, str]:
        """The result of each folder by its record id: the reason to keep it, or the reason of its row."""
        entries = {Path(entry.path): entry.reason
                   for entry in tmp_sweep.judge_entries(self.roots(), self.now, str(self.proc))}
        found: dict[str, str] = {}
        for folder in folders:
            record = work_record.read(folder)
            assert isinstance(record, work_record.WorkRecord)
            found[record.id] = entries[folder]
        return found

    def test_one_row_for_the_whole_folder_after_the_set_days(self) -> None:
        due = self.work("due")
        recent = self.work("recent", days=6.9)
        result = self.sweep()
        row = self.plan.rows[due]
        self.assertEqual(row.reason, tmp_sweep.ENDED_WORK_REASON)
        self.assertIs(sweep.row_kind(row), self.kind)
        self.assertEqual([path for path in self.plan.rows if path.is_relative_to(due)], [due])
        self.assertNotIn(recent, self.plan.rows)
        self.assertTrue(any(path.startswith(str(recent)) for path in result.kept[ended_work.WorkKeepReason.RECENT_END.value]))
        self.assertTrue((due / "notes").is_file())

    def test_the_days_come_from_the_config(self) -> None:
        folder = self.work("work", days=3)
        self.assertEqual(self.results(folder), {"work": ended_work.WorkKeepReason.RECENT_END.value})
        _ = write_config_fixture(conf.path("work_folder"), "keep_days=2\n")
        self.assertEqual(self.results(folder), {"work": tmp_sweep.ENDED_WORK_REASON})

    def test_the_record_and_the_item_give_the_end(self) -> None:
        self.items = {"L1": self.days_ago(20), "L2": self.days_ago(1), "L3": ended_work.WorkKeepReason.ITEM_OPEN,
                      "L4": ended_work.WorkKeepReason.ITEM_UNREADABLE}
        # The phase record has an old end in each case. Only the item counts.
        folders = [self.work(f"of-{item}", item=item) for item in ("L1", "L2", "L3", "L4", "L5")]
        open_work = self.work("open", days=None)
        after_close = self.work("after-close", item="L1", started=1)
        with redirect_stderr(io.StringIO()) as errors:
            results = self.results(*folders, open_work, after_close)
        reason = ended_work.WorkKeepReason
        self.assertEqual(results, {
            "of-L1": tmp_sweep.ENDED_WORK_REASON, "of-L2": reason.RECENT_END.value, "of-L3": reason.ITEM_OPEN.value,
            "of-L4": reason.ITEM_UNREADABLE.value, "of-L5": reason.ITEM_UNKNOWN.value, "open": reason.WORK_OPEN.value,
            "after-close": reason.RECENT_END.value})
        named = {line.split(": ")[1] for line in errors.getvalue().splitlines() if line.startswith("tmp sweep: ")}
        self.assertEqual(named, {str(folders[3]), str(folders[4])})

    def test_open_work_in_an_item_folder_keeps_the_item_folder(self) -> None:
        self.items = {"L1": self.days_ago(20)}
        beside = self.tmp.parent / "new" / "devtools"
        _ = self.run_owner(beside / "unit", ENDED_SESSION)
        outer = self.work("L1", item="L1", parent=beside)
        inner = self.work("next", item="L1", started=1, parent=outer)
        roots = replace(self.roots(), units=(str(beside / "unit"),))
        for kept, reason in ((True, tmp_sweep.HOLDS_WORK), (False, tmp_sweep.ENDED_WORK_REASON)):
            with self.subTest(kept=kept):
                entries = {Path(entry.path): entry.reason
                           for entry in tmp_sweep.judge_entries(roots, self.now, str(self.proc))}
                self.assertEqual(entries[outer], reason)
                self.assertEqual(entries[inner] == ended_work.WorkKeepReason.RECENT_END.value, kept)
            _ = self.work("next", item="L1", parent=outer)

    def test_an_unreadable_record_keeps_the_folder_and_names_it(self) -> None:
        folder = self.work("work")
        for text in ("{", "[]", '{"kind": "phase", "id": "", "item": "", "start": "x", "end": ""}'):
            with self.subTest(text=text):
                _ = (folder / work_record.FILE).write_text(text)
                with redirect_stderr(io.StringIO()) as errors:
                    result = self.sweep()
                self.assertNotIn(folder, self.plan.rows)
                self.assertTrue(any(path.startswith(str(folder))
                                    for path in result.kept[ended_work.WorkKeepReason.RECORD_UNREADABLE.value]))
                self.assertIn(str(folder), errors.getvalue())

    def test_a_folder_with_no_record_gets_only_a_scratch_row(self) -> None:
        folder, noted, traced = (self.work(name) for name in ("old", "noted", "traced"))
        _ = write(noted / "KEEP", "need these notes")
        _ = write(traced / "bulk/KEEP", "need this trace")
        for path in (folder, noted, traced):
            (path / work_record.FILE).unlink()
        result = self.sweep()
        self.assertEqual({path: sweep.row_kind(row) for path, row in self.plan.rows.items()},
                         {folder: None})
        self.assertEqual(result.kept["KEEP: need these notes"], [str(noted)])
        self.assertEqual(result.kept["bulk/KEEP: need this trace"], [str(traced)])

    def test_a_kept_folder_with_a_record_gets_no_row_from_another_rule(self) -> None:
        # The phase is closed and idle, so the closed phase rule accepts each of these folders.
        self.items = {"L3": ended_work.WorkKeepReason.ITEM_OPEN}
        _ = self.work("delivered", item="L3")
        _ = self.work("open", days=None)
        _ = self.work("recent", days=1)
        _ = self.sweep()
        self.assertEqual(self.plan.rows, {})

    def test_a_new_folder_name_changes_no_result(self) -> None:
        self.items = {"L7": self.days_ago(20), "L8": ended_work.WorkKeepReason.ITEM_OPEN}
        folders = [self.work("l7", item="L7"), self.work("l8", item="L8"), self.work("3"), self.work("4", days=1),
                   self.work("5")]
        state = self.run_folder / unit_runs.STATE_FILE
        fields = cast(dict[str, object], json.loads(state.read_text()))
        _ = state.write_text(json.dumps({**fields, "open_phases": [{"id": "5"}]}))
        before = self.results(*folders)
        self.assertEqual(before["5"], tmp_sweep.PHASE_OPEN)
        self.assertEqual(len(set(before.values())), 4)
        renamed = [folder.rename(folder.with_name(f"other-{number}")) for number, folder in enumerate(folders)]
        self.assertEqual(self.results(*renamed), before)

    def test_each_use_keeps_the_folder(self) -> None:
        state = self.run_folder / unit_runs.STATE_FILE
        fields = cast(dict[str, object], json.loads(state.read_text()))
        self.items = {"L9": self.days_ago(20)}
        opened = self.work("opened", item="L9")
        _ = state.write_text(json.dumps({**fields, "open_phases": [{"id": "opened"}]}))
        claimed = self.work("claimed")
        _ = write(claimed / phase_reservation.STATE_FILE, json.dumps({"kind": phase_reservation.ACTIVE}))
        bad_claim = self.work("bad-claim")
        _ = write(bad_claim / phase_reservation.STATE_FILE, "{")
        kept = self.work("kept")
        _ = write(kept / "KEEP", "need these notes")
        kept_bulk = self.work("kept-bulk")
        _ = write(kept_bulk / "bulk/KEEP", "need this trace")
        busy = self.work("busy")
        fake_process(self.proc, 104, fds=(str(busy / "notes"),))
        changed = self.work("changed")
        self.recent(changed / "notes")
        unsaved = self.work("unsaved")
        _ = subprocess.run(["git", "init", "-q", str(write(unsaved / "repo/new").parent)], check=True, capture_output=True)
        running = self.work("running")
        _ = write(self.run_folder / "detached_runs/job.json", json.dumps({"status": "running", "cwd": str(running / "bulk")}))
        self.assertEqual(
            self.results(opened, claimed, bad_claim, kept, kept_bulk, busy, changed, unsaved, running),
            {"opened": tmp_sweep.PHASE_OPEN, "claimed": tmp_sweep.HOLDS_CLAIM, "bad-claim": tmp_sweep.UNREADABLE,
             "kept": "KEEP: need these notes", "kept-bulk": "bulk/KEEP: need this trace", "busy": tmp_sweep.IN_USE,
             "changed": tmp_sweep.RECENT, "unsaved": tmp_sweep.GitWork.UNSAVED.value, "running": tmp_sweep.WORKER_USES})

    def test_work_folders_beside_a_unit_folder(self) -> None:
        session = self.tmp.parent / "new" / "devtools"
        unit = session / "unit"
        _ = self.run_owner(unit, ENDED_SESSION)
        phase = self.work("l5", parent=session)
        style = self.work("12", parent=session / "style")
        inside = self.work("inside", parent=unit)
        roots = replace(self.roots(), units=(str(unit),))
        entries = {Path(entry.path): entry.reason for entry in tmp_sweep.judge_entries(roots, self.now, str(self.proc))}
        self.assertEqual((entries[phase], entries[style]), (tmp_sweep.ENDED_WORK_REASON,) * 2)
        self.assertNotEqual(entries.get(inside), tmp_sweep.ENDED_WORK_REASON)

    def test_a_retired_run_gives_no_work_folder_row(self) -> None:
        run = self.unit / "retired"
        _ = write(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: fixture_runtime_id("retired")}))
        folder = self.work("work", parent=run / "phases")
        _ = self.sweep()
        self.assertEqual(self.plan.rows[run].reason, tmp_sweep.RETIRED_RUN_REASON)
        self.assertNotIn(folder, self.plan.rows)

    def test_the_named_work_gets_the_same_judgment(self) -> None:
        self.items = {"L7": self.days_ago(20)}
        due = self.work("due", item="L7")
        recent = self.work("recent", days=1)
        for name, line in (("l7", f"remove {due}: {tmp_sweep.ENDED_WORK_REASON}"),
                           ("recent", f"keep {recent}: {ended_work.WorkKeepReason.RECENT_END.value}")):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(tmp_sweep.list_work(name, self.roots(), self.now, str(self.proc)), 0)
            self.assertTrue(output.getvalue().startswith(line), output.getvalue())
            self.assertEqual(len(output.getvalue().splitlines()), 1)
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(tmp_sweep.list_work("L99", self.roots(), self.now, str(self.proc)), 1)
        self.assertIn("L99", errors.getvalue())
        self.assertTrue(due.is_dir())

    def test_ended_work_proof_needs_three_matching_lists(self) -> None:
        self.check_proof(self.kind, self.work("due"))

    def test_ended_work_removal_requires_proof_and_approval(self) -> None:
        due = self.work("due")
        recent = self.work("recent", days=1)
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=remove\n")
        with mock.patch.object(build_folders, "remove_build_folder", side_effect=AssertionError("early removal")):
            self.assertIn("ended-work-folder proof record", tmp_sweep.summary(self.sweep()))
            self.assertIn(due, self.plan.rows)
            record = tmp_sweep.ENDED_WORK_RULE.path()
            record.parent.mkdir(parents=True, exist_ok=True)
            _ = record.write_text(json.dumps({"removal_lists": [f"tmp_sweep-{name}.jsonl" for name in "abc"]}))
            self.assertIn("waits for nate's approval", tmp_sweep.summary(self.sweep()))
            self.assertIn(due, self.plan.rows)
        self.assertTrue((due / "notes").is_file())
        _ = removal_approval.write_record(self.kind, "test approval", "0" * 64, self.plan.publish())
        result = self.sweep()
        self.assertFalse(due.exists(), (result.kept, result.failed))
        self.assertTrue((recent / "notes").is_file())

    def test_an_item_that_opens_after_listing_keeps_the_folder(self) -> None:
        self.items = {"L7": self.days_ago(20)}
        folder = self.work("due", item="L7")
        entry = next(item for item in tmp_sweep.judge_entries(self.roots(), self.now, str(self.proc))
                     if isinstance(item, tmp_sweep.EndedWorkFolder))
        self.items = {"L7": ended_work.WorkKeepReason.ITEM_OPEN}
        with (mock.patch.object(removal_proof.RemovalProof, "proved", return_value=True),
              mock.patch.object(removal_approval, "approval_fault", return_value="")):
            reason = tmp_sweep.remove_run_data(entry, self.now, str(self.proc), self.roots())
        self.assertEqual(reason, ended_work.WorkKeepReason.ITEM_OPEN.value)
        self.assertTrue((folder / "notes").is_file())

    def test_ended_work_removal_in_bubblewrap(self) -> None:
        self.check_bubblewrap("test_ended_work_removal_requires_proof_and_approval")


class ItemEndTests(unittest.TestCase):
    def test_only_a_closed_item_gives_an_end(self) -> None:
        keeper = staff.StaffRow(staff.StaffId("b4fa4921-ac38-4516-ac9d-c4a0478aca47"), "producer", "fixture",
                                staff.StaffRoot(), current_session=staff.StaffId("ed841238-6636-42b1-b2b7-d68ae37f45fc"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(root / "config/console.conf", f"page.list.owner={keeper.id}\n")
        self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(root / "state"),
                                                       "CONF_DIR": str(root / "config"), "USER_ZONE": "UTC"}))
        _ = self.enterContext(mock.patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((keeper,))))
        opened, delivered, closed, broken = (
            the_list.add(keeper.id, title, owner=keeper.id, source="test", changes={}).id
            for title in ("Open work", "Delivered work", "Closed work", "Broken work"))
        _ = the_list.update(keeper.id, delivered, {"state": list_records.ItemState.DELIVERED}, source="test")
        _ = the_list.close(keeper.id, closed, "The work is done.", source="test")
        _ = (list_records.folder(keeper.id) / f"{broken}.md").write_text("no fields")
        with redirect_stderr(io.StringIO()):
            ends = ended_work.item_ends((opened, delivered, closed, broken, "L999"))
        reason = ended_work.WorkKeepReason
        self.assertEqual({name: end for name, end in ends.items() if name != closed},
                         {opened: reason.ITEM_OPEN, delivered: reason.ITEM_OPEN, broken: reason.ITEM_UNREADABLE,
                          "L999": reason.ITEM_UNKNOWN})
        self.assertEqual(ends[closed], list_records.load(keeper.id, closed).closed)


class ScratchListTests(TmpSweepCase):
    now: float = 0.0

    def test_a_list_with_rows_goes_to_the_approval_flow_and_asks_nobody(self) -> None:
        self.now = self.now + 6 * DAY
        _ = write(self.tmp / "shots" / "1.png")
        with (mock.patch("scripts.message.session_send.session_send_argv", side_effect=AssertionError("a notice")),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO())):
            status = tmp_sweep.run(False, self.now, self.roots(), str(self.proc))
        self.assertEqual(status, 0)
        listing = Path(next(line.removeprefix("removal list: ") for line in output.getvalue().splitlines()
                            if line.startswith("removal list: ")))
        rows = [removal_guard.ListedEntry.parse(line) for line in listing.read_text().splitlines() if line]
        self.assertTrue(rows)
        self.assertEqual({sweep.row_kind(row) for row in rows}, {None})


class RunFolderTests(TmpSweepCase):
    def test_a_staff_run_pointer_keeps_a_run_after_its_session_stops(self) -> None:
        for root in (self.unit, self.delegate):
            with self.subTest(root=root.name):
                run = write(root / "marked" / "board.log").parent
                _ = self.open_run(run, ENDED_SESSION)
                self.assert_run_tmp_entries(run, tmp_sweep.RunKeepReason.OPEN_RUN)
                self.assertTrue((run / "board.log").is_file())


    def test_stale_pause_does_not_keep_a_dead_units_worktree(self) -> None:
        self.now: float = time.time() + 8 * DAY
        worktree = self.tmp.parent / "worktree"
        payload = write(self.unit / "paused-unit" / "board.log")
        _ = write(payload.parent / "progress_history_state.json", json.dumps({"working_dir": str(worktree)}))
        _ = write(Path(os.environ["SHUTDOWN_STATE_DIR"]) / "account" / "sessions" / "unit.json", json.dumps({
            "session": {"kind": "unit", "cwd": str(worktree), "run_dirs": []},
            "progress": {"kind": "stopped"},
        }))
        other = write(self.delegate / "ended" / "board.log")
        result = self.sweep()
        self.assert_reviewed(payload.parent)
        self.assert_reviewed(other.parent)
        self.assertNotIn(str(payload.parent), result.kept.get(tmp_sweep.RunKeepReason.SESSION_WORKTREE.value, []))

    def test_stale_legacy_pause_does_not_keep_a_dead_units_run(self) -> None:
        self.now = time.time() + 8 * DAY
        worktree = self.tmp.parent / "legacy-worktree"
        payload = write(self.delegate / "legacy-unit" / "board.log")
        _ = write(payload.parent / "progress_history_state.json", json.dumps({"working_dir": str(worktree)}))
        _ = write(Path(os.environ["SHUTDOWN_STATE_DIR"]) / "account" / "record.json", json.dumps({
            "state": "down", "entries": [{"session": {"kind": "unit", "cwd": str(worktree), "run_dirs": []},
                                            "progress": {"kind": "stopped"}}],
        }))
        _ = self.sweep()
        self.assert_reviewed(payload.parent)

    def test_a_live_units_worktree_keeps_a_run_without_a_director_record(self) -> None:
        worktree = self.tmp.parent / "worktree"
        payload = write(self.delegate / "live-unit" / "board.log")
        _ = write(payload.parent / "progress_history_state.json", json.dumps({"working_dir": str(worktree)}))
        _ = write(Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / "123.json", json.dumps({
            "pid": 123, "sessionId": LIVE_SESSION, "name": "unit", "messagingSocketPath": "",
            "updatedAt": 1, "cwd": str(worktree),
        }))
        _ = self.sweep()
        self.assertTrue(payload.is_file())
        self.assert_run_tmp_entries(payload.parent, tmp_sweep.RunKeepReason.SESSION_WORKTREE)

    def test_unreadable_ownership_records_keep_the_run(self) -> None:
        for name in ("progress_history_state.json", "history", "session"):
            with self.subTest(record=name):
                payload = write(self.unit / name / "tmp" / "old" / "file")
                run = payload.parents[2]
                phase = write(run / "phases" / "closed" / "file")
                if name == "history":
                    broken = run / name
                    broken.mkdir()
                    _ = write(run / "progress_history_state.json", json.dumps({"history_file": str(broken)}))
                elif name == "session":
                    broken = write(Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / "bad.json", "{")
                else:
                    broken = write(run / name, "{")
                result = self.sweep()
                self.assertTrue(payload.is_file())
                self.assertTrue(phase.is_file())
                self.assertIn(str(run), result.kept[tmp_sweep.RunKeepReason.UNREADABLE_RECORD.value])
                remove_marker(broken)

    def test_an_ended_idle_run_is_still_removed(self) -> None:
        for root in (self.unit, self.delegate):
            with self.subTest(root=root.name):
                run = write(root / "ended" / "board.log").parent
                owner = fixture_member("showrunner", name="sweep")
                unit = fixture_member("unit", name=root.name, parent=owner.id,
                                      worktree=staff.PresentWorktree(remote.local_machine(), self.tmp.parent / root.name))
                child = fixture_worker(root.name + "-fix", unit.id)
                self.pane_world.add(unit, f"w1:p{len(self.pane_world.locations) + 1}")
                self.pane_world.add(child, f"w1:p{len(self.pane_world.locations) + 1}", live=False)
                write_text_atomic(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: unit.id}))
                result = self.sweep()
                self.assert_reviewed(run)
                self.assertIn(str(run), [entry["path"] for entry in result.review])


    def test_a_run_of_a_retired_owner_is_removed(self) -> None:
        # A run unchanged for the removal age with no live owner goes; nothing reads its owner as an error.
        self.now = time.time() + 9 * DAY
        for root in (self.unit, self.delegate):
            for name, fields in (("completed", {"status": "completed", "finished_at": 1.0}), ("unfinished", {})):
                with self.subTest(root=root.name, run=name):
                    run = write(root / f"retired-{name}" / "board.log").parent
                    write_text_atomic(run / unit_runs.STATE_FILE, json.dumps(
                        {unit_runs.OWNER_FIELD: "da82452f-3640-4dec-b6c5-0c783d77e79f", **fields}))
                    result = self.sweep()
                    self.assertIn(str(run), [entry["path"] for entry in result.review])
                    self.assertNotIn(str(run), result.kept.get(tmp_sweep.RunKeepReason.UNREADABLE_RECORD.value, []))


class HandCleanupTests(TmpSweepCase):
    def test_stopped_plan_write_can_be_planned_again(self) -> None:
        ended = self.ended_run("ended")
        plan = self.tmp.parent / "plan.json"
        with mock.patch.object(json, "dumps", side_effect=RuntimeError("stopped during serialization")):
            with self.assertRaisesRegex(RuntimeError, "stopped during serialization"):
                _ = tmp_sweep.write_cleanup_plan(plan, self.roots(), self.now, str(self.proc))
        self.assertFalse(plan.exists())
        self.assertEqual(tmp_sweep.write_cleanup_plan(plan, self.roots(), self.now, str(self.proc)), 0)
        self.assertEqual(tmp_sweep.planned_removals(plan), [str(ended)])
        before = plan.read_bytes()
        with self.assertRaises(FileExistsError):
            _ = tmp_sweep.write_cleanup_plan(plan, self.roots(), self.now, str(self.proc))
        self.assertEqual(plan.read_bytes(), before)

    def test_incomplete_legacy_plan_names_file_and_clear_action(self) -> None:
        plan = self.tmp.parent / "plan.json"
        _ = plan.write_text('{"version":')
        with self.assertRaisesRegex(FileExistsError, str(plan) + ".*remove"):
            _ = tmp_sweep.write_cleanup_plan(plan, self.roots(), self.now, str(self.proc))
        self.assertEqual(plan.read_text(), '{"version":')

    def ended_run(self, name: str) -> Path:
        run = write(self.unit / name / "board.log").parent
        owner = fixture_member("showrunner", name="sweep")
        unit = fixture_member("unit", name=name, parent=owner.id, worktree=staff.PresentWorktree(remote.local_machine(), self.tmp.parent / name))
        child = fixture_worker(name + "-fix", unit.id)
        self.pane_world.add(unit, f"w1:p{len(self.pane_world.locations) + 1}")
        self.pane_world.add(child, f"w1:p{len(self.pane_world.locations) + 1}", live=False)
        write_text_atomic(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: unit.id}))
        return run

    def test_plan_lists_keep_and_remove_reasons_and_changes_nothing(self) -> None:
        ended = self.ended_run("ended")
        paused = self.ended_run("paused")
        _ = self.open_run(paused, "paused")
        plain = write(self.tmp / "scratch" / "old.txt")
        plan = self.tmp.parent / "plan.json"
        status, output = self.command("--plan", str(plan))
        self.assertEqual(status, 0, output)
        self.assertTrue((ended / "board.log").is_file())
        self.assertTrue((paused / "board.log").is_file())
        self.assertIn(f"remove {ended}: all pane workers stopped or closed", output)
        self.assertIn(f"keep {paused}: a staff run pointer", output)
        self.assertIn(f"tmp sweep: plan {plan}", output)
        self.assertEqual(tmp_sweep.planned_removals(plan), [str(ended)])
        saved = cast(dict[str, object], json.loads(plan.read_text()))
        entries = cast(list[tmp_sweep.PlanEntry], saved["entries"])
        self.assertIn(tmp_sweep.PlanEntry(path=str(plain), action="keep",
            reason=tmp_sweep.CleanupKeepReason.NO_END.value), entries)
        self.assertFalse(any("Not a directory" in entry["reason"] for entry in entries))
        self.assertTrue(plain.is_file())
        self.assertFalse(self.state.exists())

    def test_age_without_end_evidence_keeps_an_unused_folder(self) -> None:
        idle = write(self.tmp / "unknown" / "file").parent
        plan = self.tmp.parent / "plan.json"
        status, output = self.command("--plan", str(plan))
        self.assertEqual(status, 0, output)
        self.assertIn(f"keep {idle}: no recorded end", output)
        self.assertTrue((idle / "file").is_file())

    def test_review_does_not_remove_a_run_after_approval(self) -> None:
        ended = self.ended_run("ended")
        kept = self.ended_run("kept")
        owner = self.open_run(kept, "kept")
        _ = self.sweep()
        self.assertNotIn(kept, self.plan.rows)
        added = self.ended_run("added-after-plan")
        _ = staff.clear_run(owner.id, kept)
        self.assert_reviewed(ended)
        self.assertTrue((added / "board.log").is_file())
        self.assertTrue((kept / "board.log").is_file())

    def test_review_list_cannot_remove_an_outside_folder(self) -> None:
        outside = write(self.tmp.parent / "outside" / "file").parent
        self.plan: removal_guard.RemovalList = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
        _ = self.plan.add_manual(removal_guard.Tool.TEMPORARY, outside, outside.parent, 1, "manual review")
        self.assert_reviewed(outside)
        self.assertTrue((outside / "file").is_file())

    def test_an_existing_plan_is_preserved_and_bad_plans_remove_nothing(self) -> None:
        run = self.ended_run("ended")
        plan = write(self.tmp.parent / "plan.json", "not json")
        status, output = self.command("--plan", str(plan))
        self.assertEqual(status, 1, output)
        self.assertEqual(plan.read_text(), "not json")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(removal_guard.remove_list(plan, hashlib.sha256(plan.read_bytes()).hexdigest()), 1)
        self.assertTrue((run / "board.log").is_file())


class WorkerAndGitTests(TmpSweepCase):
    def test_an_unreadable_legacy_pair_does_not_stop_review_in_another_root(self) -> None:
        source_root = copy_record.worktree_root()
        unreadable = source_root / "unreadable-pair"
        unreadable.mkdir(parents=True)
        other_root = self.tmp.parent / "other-root"
        obsolete = write(other_root / "old-file")
        roots = tmp_sweep.Roots(plain=(str(other_root),), runs=(), projects=(), copies=(str(source_root),))
        iterdir = Path.iterdir

        def entries(folder: Path) -> Iterator[Path]:
            if folder == unreadable:
                raise PermissionError(f"{folder}: permission denied")
            return iterdir(folder)

        with mock.patch.object(Path, "iterdir", entries):
            result = tmp_sweep.sweep(False, roots, self.now + 8 * DAY, str(self.proc))
        self.assertEqual(result.failed, [{"path": str(unreadable), "error": f"{unreadable}: permission denied"}])
        self.assertEqual([entry["path"] for entry in result.review], [str(obsolete)])
        self.assertTrue(unreadable.is_dir())
        self.assertTrue(obsolete.is_file())

    def test_finished_detached_records_do_not_keep_a_folder_for_a_worker(self) -> None:
        self.now = time.time() + 8 * DAY
        for guard in ("paused worker", "active run"):
            with self.subTest(guard=guard):
                folder = write(self.tmp / "scratch" / guard.replace(" ", "-") / "repo" / "file").parents[1]
                run = self.live_worker(folder / "repo", run_status="finished")
                if guard == "active run":
                    self.pane_world.remove_leaf("w1:p2")
                    _ = self.open_run(run, LIVE_SESSION)
                for exit_code in (0, 1, 143):
                    write_text_atomic(run / "detached_runs" / f"finished-{exit_code}.json", json.dumps({
                        "cwd": str(folder / "repo"), "status": "finished", "exit_code": exit_code,
                    }))
                result = self.sweep()
                self.assertNotIn(str(folder), result.kept.get(tmp_sweep.WORKER_USES, []))
                self.assertIn(str(folder), [entry["path"] for entry in result.review])
                self.assert_reviewed(folder)

    def test_a_killed_numbered_copy_stays_outside_scratch_expiry(self) -> None:
        source = self.tmp.parent / "fresh-source"
        source.mkdir()
        self.git(source, "init", "-q")
        self.git(source, "remote", "add", "origin", str(self.tmp.parent / "unused-origin/fresh-source"))
        _ = write(source / "file", "saved\n")
        self.git(source, "add", "file")
        self.git(source, "commit", "-qm", "saved")
        _ = write(source / "file", "working edit\n")
        code = '''
from pathlib import Path
import signal
import sys
from scripts.copies import copies
source = Path(sys.argv[1])
with copies.standing("verify-unit", source, copies.WorktreeSource("HEAD", source)) as tree:
    (tree / "untracked").write_text("test output\\n")
    print(tree, flush=True)
    signal.pause()
'''
        environment = {**os.environ, **copies_environment(self.tmp.parent / "fresh-settings"),
                       "SCRATCH_ROOT": str(self.tmp / "scratch"), "TMPDIR": str(self.tmp),
                       "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "lib/python_startup")}
        for cargo in (False, True):
            if cargo:
                _ = write(source / "Cargo.toml", "[workspace]\n")
                self.git(source, "add", "Cargo.toml")
                self.git(source, "commit", "-qm", "add a Cargo manifest")
            with self.subTest(cargo=cargo), mock.patch.dict(os.environ, environment):
                with subprocess.Popen([sys.executable, "-c", code, str(source)], env=environment,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                    try:
                        assert child.stdout is not None
                        output = cast(TextIO, child.stdout)
                        ready, _, _ = select.select([output.fileno()], [], [], 30)
                        self.assertTrue(ready, "The child must enter the numbered copy before the kill")
                        line = output.readline().strip()
                        self.assertTrue(line, "The child must report its numbered copy")
                        folder = Path(line)
                        self.now = time.time() + 8 * DAY
                        _ = self.sweep()
                        self.assertTrue(folder.exists())
                    finally:
                        child.kill()
                        _, errors = child.communicate(timeout=30)
                    self.assertEqual(child.returncode, -signal.SIGKILL, errors)
                checkout = folder
                self.assertEqual((checkout / "file").read_text(), "working edit\n")
                self.assertEqual((checkout / "untracked").read_text(), "test output\n")
                self.assertEqual(folder, build_folders.copy_path("fresh-source", "verify-unit", 1))
                self.assertFalse((folder / copy_record.RECORD).exists())
                build_unit = str(folder.parent)
                roots = tmp_sweep.Roots((build_unit,), (), ())
                self.assertEqual(list(roots.entries(build_unit)), [])
                result = self.sweep()
                self.assertTrue(folder.exists())
                self.assertNotIn(str(folder), [entry["path"] for entry in result.review])
                self.assertEqual(build_folders.build_folder_state(folder), "free")

    def git(self, repo: Path, *arguments: str) -> None:
        _ = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@test",
                            *arguments], check=True, capture_output=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
                           env=clean_git_environment() | {"GIT_OPTIONAL_LOCKS": "0"})

    def clone(self, name: str, *options: str) -> Path:
        source = self.tmp.parent / f"source-{name}"
        source.mkdir()
        self.git(source, "init", "-q", "--initial-branch=main")
        _ = write(source / "file", "saved\n")
        self.git(source, "add", "file")
        self.git(source, "commit", "-qm", "saved")
        destination = self.tmp / "scratch" / name / "repo"
        destination.parent.mkdir(parents=True)
        self.git(source, "clone", "-q", *options, str(source), str(destination))
        self.now: float = time.time() + 5 * 3600
        return destination

    def live_worker(self, cwd: Path, status: str = "paused", *, run_status: str = "running") -> Path:
        run = self.unit / "worker-run"
        owner = fixture_member("showrunner", name="sweep")
        unit = fixture_member("unit", name="sweep-unit", parent=owner.id, worktree=staff.PresentWorktree(remote.local_machine(), self.tmp.parent))
        worker = fixture_worker("impl", unit.id, runtime_id=WORKER_SESSION,
                                backend=staff.CodexBackend(self.tmp.parent / "codex"))
        write_text_atomic(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: unit.id}))
        self.pane_world.add(unit, "w1:p1")
        self.pane_world.add(worker, "w1:p2", family="codex", live=status != "ended")
        _ = write(run / "detached_runs" / "run.json", json.dumps({"cwd": str(cwd), "status": run_status}))
        return run

    def test_sweep_checks_a_clone_five_levels_down(self) -> None:
        repo = self.clone("deep")
        root = repo.parent
        parent = root / "a/b/c/d"
        parent.mkdir(parents=True)
        repo = repo.rename(parent / "repo")
        self.assertIn(str(root), [row["path"] for row in self.sweep().review])
        _ = write(repo / "file", "local edit")
        with self.subTest(check="idle_run_data"):
            self.assertEqual(tmp_sweep.idle_run_data(root, self.now, tmp_sweep.ProcessUsesKnown([])),
                             tmp_sweep.KeptEntry(str(root), tmp_sweep.UNSAVED_WORK))
        with self.subTest(check="judge_entries"):
            self.assertIn(str(root), self.sweep().kept.get(tmp_sweep.UNSAVED_WORK, []))
        with self.subTest(check="clone tier"):
            self.assertTrue(tmp_sweep.holds_git(root))

    def test_git_lookup_on_a_case_insensitive_disk(self) -> None:
        root = self.tmp / "mixed-case"
        (root / ".GIT").mkdir(parents=True)
        lookup = os.lstat

        def insensitive(name: str, *, dir_fd: int) -> os.stat_result:
            return lookup(".GIT" if name == ".git" else name, dir_fd=dir_fd)

        if not (root / ".git").exists():
            self.assertFalse(tmp_sweep.holds_git(root))
            (root / ".GIT/.git").mkdir()
            self.assertEqual(list(tmp_sweep.git_folders(root)), [root / ".GIT"])
            (root / ".GIT/.git").rmdir()
        with mock.patch.object(os, "lstat", insensitive):
            self.assertTrue(tmp_sweep.holds_git(root))

    def test_a_link_that_replaces_a_listed_folder_keeps_the_tree(self) -> None:
        outside = self.clone("outside")
        scan = os.scandir
        for check in ("sweep", "scratch", "holds_git"):
            with self.subTest(check=check):
                root = self.tmp / check
                child = root / "child"
                child.mkdir(parents=True)

                @contextmanager
                def replace_after_scan(directory: int | Path) -> Generator[Iterator[os.DirEntry[str]]]:
                    with scan(directory) as entries:
                        yield entries
                    if not child.is_symlink():
                        child.rmdir()
                        child.symlink_to(outside)

                with mock.patch.object(os, "scandir", replace_after_scan):
                    if check == "sweep":
                        self.assertIs(tmp_sweep.git_work(root), tmp_sweep.GitWork.UNREADABLE)
                    elif check == "scratch":
                        self.assertIn("cannot inspect source", scratch.unsaved_work(root) or "")
                    else:
                        self.assertTrue(tmp_sweep.holds_git(root))

    def test_git_work_beyond_the_recursion_limit(self) -> None:
        root = self.tmp / "deep"
        root.mkdir()
        # Keep the chain within the Mac path limit.
        if sys.platform == "darwin":
            self.addCleanup(sys.setrecursionlimit, sys.getrecursionlimit())
            sys.setrecursionlimit(300)
        folder = root
        try:
            for _ in range(sys.getrecursionlimit() + 1):
                child = folder / "d"
                child.mkdir()
                folder = child
            self.assertIs(tmp_sweep.git_work(root), tmp_sweep.GitWork.SAVED)
            marker = folder / ".git"
            marker.mkdir()
            try:
                self.assertIs(tmp_sweep.git_work(root), tmp_sweep.GitWork.UNREADABLE)
            finally:
                marker.rmdir()
        finally:
            while folder != root:
                folder.rmdir()
                folder = folder.parent

    def test_dirty_clone_without_worker_stays_and_plan_names_unsaved_work(self) -> None:
        repo = self.clone("dirty")
        _ = write(repo / "file", "unsaved edit\n")
        plan = self.tmp.parent / "dirty-plan.json"
        status, output = self.command("--plan", str(plan))
        self.assertEqual(status, 0, output)
        self.assertIn(f"keep {repo.parent}: {tmp_sweep.UNSAVED_WORK}", output)
        result = self.sweep()
        self.assertEqual((repo / "file").read_text(), "unsaved edit\n")
        self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])
        self.assertIn(str(repo.parent), tmp_sweep.record(result, self.now, tmp_sweep.NOT_ENDED)["kept_paths"][tmp_sweep.UNSAVED_WORK])

    def test_untracked_file_and_unpublished_commit_keep_clean_or_dirty_clones(self) -> None:
        for kind in ("untracked", "commit", "detached"):
            with self.subTest(kind=kind):
                repo = self.clone(kind)
                _ = write(repo / "new", "work\n")
                if kind != "untracked":
                    self.git(repo, "add", "new")
                    self.git(repo, "commit", "-qm", "local work")
                    if kind == "detached":
                        self.git(repo, "checkout", "-q", "--detach")
                result = self.sweep()
                self.assertTrue((repo / "new").exists())
                self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_symbolic_head_keeps_a_clean_clone(self) -> None:
        repo = self.clone("linked-head")
        head = repo / ".git/HEAD"
        head.unlink()
        head.symlink_to("refs/heads/main")
        with mock.patch.object(tmp_sweep, "checked_git", side_effect=AssertionError("Git read a linked HEAD")):
            self.assertIs(tmp_sweep.git_work(repo), tmp_sweep.GitWork.UNREADABLE)
        self.assertTrue(head.is_symlink())

    def test_clean_pushed_clone_without_worker_is_removed(self) -> None:
        repo = self.clone("pushed")
        result = self.sweep()
        self.assert_reviewed(repo.parent)
        self.assertIn(str(repo.parent), [entry["path"] for entry in result.review])

    def test_clone_source_refs_save_a_local_clone_without_remote_tracking_refs(self) -> None:
        repo = self.clone("local")
        source = self.tmp.parent / "source-local"
        self.git(source, "branch", "-M", "master")
        self.git(source, "commit", "-qm", "new source tip", "--allow-empty")
        self.git(repo, "remote", "remove", "origin")
        self.git(repo, "remote", "add", "origin", source.as_uri())
        result = self.sweep()
        self.assert_reviewed(repo.parent)
        self.assertIn(str(repo.parent), [entry["path"] for entry in result.review])

    def test_only_sources_outside_the_swept_folder_prove_publication(self) -> None:
        for case in ("pair", "bare", "link", "metadata", "authority", "colon"):
            with self.subTest(case=case):
                repo = self.clone(case)
                folder = repo.parent
                self.git(repo, "commit", "-qm", "only in scratch", "--allow-empty")
                source = folder / "source"
                if case == "pair":
                    self.git(repo, "clone", "-q", str(repo), str(source))
                elif case == "metadata":
                    source = self.tmp.parent / "outside-checkout"
                    self.git(repo, "clone", "-q", "--separate-git-dir", str(folder / "metadata"),
                             str(repo), str(source))
                else:
                    self.git(repo, "init", "-q", "--bare", "--initial-branch=main", str(source))
                    self.git(repo, "push", "-q", str(source), "main")
                    if case == "link":
                        alias = self.tmp.parent / "outside-link"
                        alias.symlink_to(source)
                        source = alias
                url = str(source)
                if case == "authority":
                    url = f"file://otherhost{source}"
                elif case == "colon":
                    _ = source.rename(repo / "a:b.git")
                    _ = write(repo / ".git/info/exclude", "/a:b.git\n")
                    url = "./a:b.git"
                self.git(repo, "remote", "set-url", "origin", url)
                self.git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                self.assertIs(tmp_sweep.git_work(folder), tmp_sweep.GitWork.UNSAVED)
                self.assertIn(str(folder), self.sweep().kept[tmp_sweep.UNSAVED_WORK])
                if case == "pair":
                    outside = self.tmp.parent / "published.git"
                    self.git(repo, "clone", "--bare", "-q", str(repo), str(outside))
                    for checkout in (repo, source):
                        self.git(checkout, "remote", "add", "published", outside.as_uri())
                    self.assertIs(tmp_sweep.git_work(folder), tmp_sweep.GitWork.SAVED)

    def test_removed_worktree_uses_the_verified_main_checkout(self) -> None:
        source = self.clone("base")
        origin = "https://example.invalid/team/widget.git"
        self.git(source, "remote", "set-url", "origin", origin)
        config = conf.path("build_folders").parent
        linked = self.tmp.parent / "linked"
        work = tmp_sweep.GitWork
        for case, expected in (
            ("saved", work.SAVED), ("own commit", work.UNSAVED), ("landed", work.SAVED),
            ("no origin", work.UNREADABLE), ("no checkout", work.UNREADABLE),
            ("wrong word", work.UNREADABLE), ("invalid Git", work.UNREADABLE), ("unknown home", work.UNREADABLE),
            ("existing", work.UNREADABLE), ("lookup error", work.UNREADABLE),
            ("bare backup", work.UNSAVED), ("same", work.UNREADABLE),
            ("inside main", work.UNREADABLE), ("inside clone", work.UNREADABLE),
        ):
            with self.subTest(case=case):
                run = self.tmp / case
                run.mkdir()
                repo = (source if case == "inside main" else run) / "clone"
                self.git(source, "worktree", "add", "-q", "--detach", str(linked))
                if case == "bare backup":
                    backup = run / "backup.git"
                    self.git(source, "clone", "-q", "--bare", str(source), str(backup))
                    self.git(source, "clone", "-q", "--shared", "--origin", "source", str(backup), str(repo))
                    self.git(repo, "remote", "set-url", "source", str(linked))
                    self.git(repo, "commit", "-qm", "only in run", "--allow-empty")
                    self.git(backup, "fetch", "-q", "--update-head-ok", str(repo), "HEAD:refs/heads/main")
                else:
                    self.git(source, "clone", "-q", "--shared", "--origin", "source", str(linked), str(repo))
                self.git(source, "worktree", "remove", str(linked))
                if case != "no origin":
                    self.git(repo, "remote", "add", "origin", origin)
                if case in ("own commit", "landed"):
                    self.git(repo, "commit", "-qm", case, "--allow-empty")
                    if case == "landed":
                        self.git(source, "fetch", "-q", str(repo), "HEAD")
                        self.git(source, "merge", "-q", "--ff-only", "FETCH_HEAD")
                elif case == "existing":
                    nested = source / "nested"
                    nested.mkdir()
                    self.git(repo, "remote", "set-url", "source", str(nested))
                elif case == "lookup error":
                    self.git(repo, "remote", "set-url", "source", str(source / "file/child"))
                checkout = source
                if case in ("no checkout", "wrong word", "invalid Git"):
                    checkout = run / "other"
                    if case == "wrong word":
                        self.git(source, "clone", "-q", str(source), str(checkout))
                    elif case == "invalid Git":
                        (checkout / ".git").mkdir(parents=True)
                elif case == "unknown home":
                    checkout = Path("~no-such-sweep-user/widget")
                elif case == "same":
                    checkout = repo
                elif case == "inside clone":
                    checkout = repo / "main"
                    _ = write(repo / ".git/info/exclude", "/main/\n")
                    self.git(source, "clone", "-q", str(source), str(checkout))
                    self.git(checkout, "remote", "set-url", "origin", origin)
                write_main_checkout_fixture(config, "widget", checkout)
                self.assertIs(tmp_sweep.git_work(repo), expected)
                if case == "landed":
                    self.assertIsInstance(session_sweep.saved_repo_files(repo, repo), session_sweep.SavedRepoFiles)
                if case == "invalid Git":
                    self.assertIs(session_sweep.saved_repo_files(repo, repo), work.UNREADABLE)

    def test_alternate_refs_without_a_remote_do_not_save_a_shared_clone(self) -> None:
        repo = self.clone("shared", "--shared")
        self.git(repo, "remote", "remove", "origin")
        result = self.sweep()
        self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_file_remote_uses_its_main_instead_of_stale_tracking_refs(self) -> None:
        repo = self.clone("stale")
        source = self.tmp.parent / "source-stale"
        self.git(source, "branch", "-M", "work")
        result = self.sweep()
        self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_nested_remote_tracking_branch_does_not_save_a_commit(self) -> None:
        repo = self.clone("nested-main")
        self.git(repo, "remote", "set-url", "origin", "https://example.invalid/repo.git")
        self.git(repo, "checkout", "-q", "--detach")
        self.git(repo, "commit", "-qm", "nested branch", "--allow-empty")
        self.git(repo, "update-ref", "refs/remotes/origin/feature/main", "HEAD")
        result = self.sweep()
        self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_index_flags_that_hide_edits_keep_the_clone(self) -> None:
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                repo = self.clone(flag)
                self.git(repo, "update-index", f"--{flag}", "file")
                _ = write(repo / "file", "hidden edit\n")
                result = self.sweep()
                self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_git_file_worktree_with_an_unsaved_edit_stays(self) -> None:
        repo = self.clone("linked-source")
        linked = self.tmp / "scratch" / "linked"
        self.git(repo, "worktree", "add", "-q", "--detach", str(linked))
        _ = write(linked / "file", "local edit\n")
        result = self.sweep()
        self.assertTrue((linked / ".git").is_file())
        self.assertIn(str(linked), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_source_tag_without_a_branch_does_not_replace_a_remote_copy(self) -> None:
        for kind in ("local-tag", "shared-tag"):
            with self.subTest(kind=kind):
                repo = self.clone(kind, *(('--shared',) if kind == "shared-tag" else ()))
                source = self.tmp.parent / f"source-{kind}"
                self.git(source, "branch", "-M", "source-branch")
                self.git(source, "tag", "saved")
                self.git(source, "update-ref", "-d", "refs/heads/source-branch")
                self.git(repo, "remote", "remove", "origin")
                if kind == "local-tag":
                    self.git(repo, "remote", "add", "origin", str(source))
                result = self.sweep()
                self.assertTrue(repo.exists())
                self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_clone_tag_that_the_source_holds_unchanged_is_not_unsaved_work(self) -> None:
        for kind in ("same-tag", "moved-tag"):
            with self.subTest(kind=kind):
                repo = self.clone(kind)
                source = self.tmp.parent / f"source-{kind}"
                self.git(source, "checkout", "-q", "--detach")
                _ = write(source / "file", "release\n")
                self.git(source, "commit", "-qam", "release")
                self.git(source, "tag", "-a", "-m", "release", "release-v1")
                self.git(repo, "fetch", "-q", "--tags", "origin")
                if kind == "moved-tag":
                    self.git(source, "tag", "-f", "-a", "-m", "moved", "release-v1", "HEAD~1")
                result = self.sweep()
                if kind == "same-tag":
                    self.assert_reviewed(repo.parent)
                    self.assertIn(str(repo.parent), [entry["path"] for entry in result.review])
                else:
                    self.assertTrue(repo.exists())
                    self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNSAVED_WORK])

    def test_git_failure_or_timeout_keeps_the_idle_clone(self) -> None:
        repo = self.clone("error")
        for error in (ValueError("git failed"), subprocess.TimeoutExpired("git", 10)):
            with self.subTest(error=type(error).__name__), mock.patch.object(tmp_sweep, "checked_git", side_effect=error):
                result = self.sweep()
                self.assertTrue(repo.exists())
                self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNREADABLE])

    def test_git_directory_link_is_not_followed_and_keeps_the_entry(self) -> None:
        repo = self.clone("git-link")
        outside = self.tmp.parent / "outside-git"
        os.rename(repo / ".git", outside)
        (repo / ".git").symlink_to(outside)
        with mock.patch.object(tmp_sweep, "checked_git", side_effect=AssertionError("followed git link")):
            result = self.sweep()
        self.assertTrue(repo.exists())
        self.assertTrue(outside.exists())
        self.assertIn(str(repo.parent), result.kept[tmp_sweep.UNREADABLE])

    def test_live_worker_cwd_keeps_idle_folder_until_all_workers_end(self) -> None:
        folder = write(self.tmp / "scratch" / "worker-clone" / "repo" / "file").parents[1]
        run = self.live_worker(folder / "repo")
        plan = self.tmp.parent / "worker-plan.json"
        status, output = self.command("--plan", str(plan))
        self.assertEqual(status, 0, output)
        self.assertIn(f"keep {folder}: {tmp_sweep.WORKER_USES}", output)
        result = self.sweep()
        self.assertTrue(folder.exists())
        self.assertIn(str(folder), tmp_sweep.record(result, self.now, tmp_sweep.NOT_ENDED)["kept_paths"][tmp_sweep.WORKER_USES])
        self.pane_world.foreground.clear()
        write_text_atomic(run / "detached_runs" / "run.json", json.dumps({"status": "finished"}))
        _ = self.sweep()
        self.assert_reviewed(folder)


    def test_a_running_detached_record_keeps_a_folder_among_finished_records(self) -> None:
        self.now = time.time() + 8 * DAY
        folder = write(self.tmp / "scratch" / "running-worker" / "repo" / "file").parents[1]
        run = self.live_worker(folder / "repo")
        for exit_code in (0, 1):
            _ = write(run / "detached_runs" / f"finished-{exit_code}.json", json.dumps({
                "cwd": str(folder / "repo"), "status": "finished", "exit_code": exit_code,
            }))
        result = self.sweep()
        self.assertTrue(folder.exists())
        self.assertIn(str(folder), result.kept[tmp_sweep.WORKER_USES])
        _ = write(run / "detached_runs" / "run.json", json.dumps({
            "cwd": str(folder / "repo"), "status": "finished", "exit_code": 0,
        }))
        result = self.sweep()
        self.assert_reviewed(folder)
        self.assertIn(str(folder), [entry["path"] for entry in result.review])

    def test_active_run_detached_record_keeps_its_working_folder_under_any_root(self) -> None:
        folder = write(self.tmp / "copy" / "repo" / "file").parents[1]
        run = self.unit / "marked-run"
        _ = write(run / "detached_runs" / "run.json", json.dumps({"cwd": str(folder / "repo"), "status": "running"}))
        _ = self.open_run(run, LIVE_SESSION)
        result = self.sweep()
        self.assertTrue(folder.exists())
        self.assertIn(str(folder), result.kept[tmp_sweep.WORKER_USES])

    def test_empty_pending_and_detached_run_files_do_not_keep_an_idle_pushed_clone(self) -> None:
        for kind in ("pending", "detached", "both"):
            with self.subTest(kind=kind):
                repo = self.clone(f"empty-{kind}")
                run = self.live_worker(self.tmp.parent / "outside")
                if kind in ("pending", "both"):
                    _ = write(run / "impl.pending.json", "")
                if kind in ("detached", "both"):
                    _ = write(run / "detached_runs" / "empty.json", "")
                errors = io.StringIO()
                with redirect_stderr(errors):
                    result = self.sweep()
                self.assert_reviewed(repo.parent)
                self.assertIn(str(repo.parent), [entry["path"] for entry in result.review])
                self.assertEqual(errors.getvalue(), "")

    def test_unreadable_live_worker_record_keeps_scratch_and_plain_entries_and_names_record(self) -> None:
        folder = write(self.tmp / "scratch" / "unknown-clone" / "file").parent
        other = write(self.tmp / "unknown-copy" / "file").parent
        run = self.live_worker(self.tmp.parent / "unknown")
        temp = write(self.tmp / "session" / WORKER_SESSION / "tmpabcdefgh" / "file").parent
        broken = write(run / "detached_runs" / "bad.json", "{")
        errors = io.StringIO()
        with redirect_stderr(errors):
            result = self.sweep()
        self.assertTrue(folder.exists())
        self.assertTrue(other.exists())
        self.assert_reviewed(temp)
        self.assertIn(str(temp), [entry["path"] for entry in result.review])
        self.assertIn(str(broken), errors.getvalue())
        self.assertIn(str(folder), result.kept[tmp_sweep.UNREADABLE])
        self.assertIn(str(other), result.kept[tmp_sweep.UNREADABLE])

    def test_known_worker_folder_keeps_its_reason_when_another_record_is_unreadable(self) -> None:
        folder = write(self.tmp / "scratch" / "known" / "file").parent
        run = self.live_worker(folder)
        _ = write(run / "detached_runs" / "bad.json", "{")
        with redirect_stderr(io.StringIO()):
            result = self.sweep()
        self.assertTrue(folder.exists())
        self.assertIn(str(folder), result.kept[tmp_sweep.WORKER_USES])

    def test_only_detached_run_cwd_keeps_a_working_folder(self) -> None:
        self.now = time.time() + 8 * DAY
        folder = write(self.tmp / "scratch" / "listed" / "file").parent
        unrelated = write(self.tmp / "unrelated" / "file").parent
        run = self.live_worker(folder)
        _ = write(run / "evidence.json", json.dumps(["pass", {"cwd": str(unrelated)}]))
        _ = write(run / "impl.pending.json", json.dumps({"working_dir": str(unrelated)}))
        _ = write(run / "detached_runs" / "results.json", json.dumps(["pass", {"cwd": str(unrelated)}]))
        _ = write(run / "detached_runs" / "run.json", json.dumps({
            "cwd": str(folder), "status": "running", "metadata": {"cwd": str(unrelated)},
        }))
        result = self.sweep()
        self.assertTrue(folder.exists())
        self.assert_reviewed(unrelated)
        self.assertIn(str(folder), result.kept[tmp_sweep.WORKER_USES])

    def test_live_worker_session_parent_stays_while_old_entries_go(self) -> None:
        parent = self.tmp / "session" / WORKER_SESSION
        run = self.live_worker(parent)
        old = write(parent / "old" / "file").parent
        fresh = write(parent / "fresh" / "file")
        self.recent(fresh)
        _ = self.sweep()
        self.assertTrue(parent.exists())
        self.assert_reviewed(old)
        self.assertTrue(fresh.exists())
        self.pane_world.foreground.clear()
        write_text_atomic(run / "detached_runs" / "run.json", json.dumps({"status": "finished"}))
        os.utime(fresh, (0, 0))
        _ = self.sweep()
        self.assert_reviewed(parent)

    def test_review_keeps_an_edit_created_after_the_list(self) -> None:
        repo = self.clone("apply")
        scratch.write_record(repo.parent, scratch.until_task(self.now - 60), 0.0)
        _ = self.sweep()
        _ = write(repo / "file", "unsaved after plan\n")
        self.assert_reviewed(repo.parent)
        self.assertEqual((repo / "file").read_text(), "unsaved after plan\n")


class RunningSessionTests(unittest.TestCase):
    def test_running_session_ids_names_only_running_sessions(self) -> None:
        def record(pid: int, session_id: str) -> sessions.SessionRecord:
            return cast(sessions.SessionRecord, cast(object, {
                "pid": pid, "sessionId": session_id, "name": "", "messagingSocketPath": "",
                "updatedAt": 1, "tmux": "", "formerNames": []}))
        def running(found: sessions.SessionRecord) -> bool:
            return found["pid"] == 1
        registry = sessions.RegistryRead((
            sessions.RegistryObservation(record(1, LIVE_SESSION), {}),
            sessions.RegistryObservation(record(2, ENDED_SESSION), {}),
        ), ())
        with (mock.patch.object(sessions, "read_registry", return_value=registry),
              mock.patch.object(sessions, "running_session", side_effect=running)):
            self.assertEqual(tmp_sweep.running_session_ids(), frozenset({LIVE_SESSION}))

    def test_an_unreadable_record_reads_as_none(self) -> None:
        registry = sessions.RegistryRead((), (Path("/sessions/1.json"),))
        with mock.patch.object(sessions, "read_registry", return_value=registry):
            self.assertIsNone(tmp_sweep.running_session_ids())


class PaneRunTests(TmpSweepCase):
    def test_live_director_keeps_its_run_without_an_extra_staff_read(self) -> None:
        parent = fixture_member("unit", name="native-unit", parent=fixture_member("showrunner", name="runner").id,
                                runtime_id=LIVE_SESSION)
        payload = write(self.unit / "native-run" / "payload")
        write_text_atomic(payload.parent / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: parent.id}))
        with mock.patch.object(staff, "snapshot", wraps=staff.snapshot) as snapshot, mock.patch.object(
                staff, "local_snapshot", side_effect=AssertionError("extra local staff read")):
            result = self.sweep()
        self.assertTrue(payload.exists())
        self.assertIn(str(payload.parent), result.kept[tmp_sweep.DIRECTOR_RUNS])
        self.assertEqual(snapshot.call_count, 1)

    now: float = 0.0


    def test_five_states_keep_only_open_or_unproved_runs(self) -> None:
        parent = fixture_member("unit", name="pane-unit", parent=fixture_member("showrunner", name="pane-runner").id, worktree=staff.PresentWorktree(remote.local_machine(), self.tmp.parent))
        worker = fixture_worker("reader", parent.id)
        run = self.unit / "pane-run"
        self.now = self.now + 8 * DAY
        cases: tuple[tuple[worker_panes.WorkerPane, bool, bool], ...] = (
            (worker_panes.OpenWorker(worker, "p1", "t1", herdr.AgentStatus.IDLE), True, False),
            (worker_panes.StoppedWorker(worker, "p1", "t1"), False, False),
            (worker_panes.ClosedWorker(worker), False, False),
            (worker_panes.ProcessUnknownWorker(worker, "p1", "t1", "process unreadable"), True, False),
            (worker_panes.UncertainWorker(worker, "pane read incomplete"), True, False),
            (worker_panes.OpenWorker(worker, "p1", "t1", herdr.AgentStatus.IDLE), True, True),
        )
        for state, keep, live_worktree in cases:
            if live_worktree:
                _ = write(Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / "123.json", json.dumps({
                    "pid": 123, "sessionId": LIVE_SESSION, "name": "unit", "messagingSocketPath": "",
                    "updatedAt": 1, "cwd": str(self.tmp.parent),
                }))
            payload = write(run / "payload")
            phase = write(run / "phases" / "closed" / "file")
            write_text_atomic(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: parent.id}))
            error = io.StringIO()
            with self.subTest(state=state, live_worktree=live_worktree), mock.patch.object(unit_runs, "held", return_value=[str(run)]), mock.patch.object(
                    worker_panes, "observe_parents", return_value={parent.id: [state]}), mock.patch.object(
                    staff, "snapshot", wraps=staff.snapshot) as snapshot, redirect_stderr(error):
                result = self.sweep()
            self.assertTrue(payload.exists())
            self.assertTrue(phase.exists())
            self.assertEqual(run in self.plan.rows, not keep)
            self.assertEqual(snapshot.call_count, 1)
            if isinstance(state, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
                self.assertIn(state.reason, error.getvalue())
                self.assertIn("reader", error.getvalue())
                self.assertIn(str(run), result.kept[tmp_sweep.RunKeepReason.UNENDED_WORKER.value])

    def test_pane_worker_thread_keeps_its_session_folder(self) -> None:
        parent = fixture_member("unit", name="pane-unit", parent=fixture_member("showrunner", name="pane-runner").id, worktree=staff.PresentWorktree(remote.local_machine(), self.tmp.parent))
        worker = fixture_worker("reader", parent.id)
        run = self.unit / "pane-run"
        write_text_atomic(run / "payload", "payload")
        write_text_atomic(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: parent.id}))
        state = worker_panes.ProcessUnknownWorker(worker, "p1", "t1", "process unreadable")
        with mock.patch.object(unit_runs, "held", return_value=[str(run)]), mock.patch.object(
                worker_panes, "observe_parents", return_value={parent.id: [state]}):
            use = tmp_sweep.pane_run_use()
            observed = tmp_sweep.worker_use({str(run): tmp_sweep.RunKeepReason.UNENDED_WORKER}, use)
        self.assertIn(worker.current_session, observed.threads)
        self.assertEqual(observed.unreadable_records, ())

    def test_a_recent_run_of_a_retired_owner_stays_without_a_line(self) -> None:
        payload = write(self.unit / "missing-member" / "payload")
        missing = fixture_runtime_id("absent-sweep-parent")
        write_text_atomic(payload.parent / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: missing}))
        error = io.StringIO()
        with redirect_stderr(error):
            result = self.sweep()
        self.assertTrue(payload.exists())
        self.assertNotIn(missing, error.getvalue())
        self.assertNotIn(str(payload.parent), result.kept.get(tmp_sweep.RunKeepReason.UNREADABLE_RECORD.value, []))

    def test_malformed_staff_keeps_the_folder_and_names_the_cause(self) -> None:
        payload = write(self.unit / "bad-record" / "payload")
        write_text_atomic(self.tmp.parent / "staff.json", "not json")
        error = io.StringIO()
        with redirect_stderr(error):
            result = self.sweep()
        self.assertTrue(payload.exists())
        self.assertIn("staff", error.getvalue())
        self.assertIn(str(payload.parent), result.kept[tmp_sweep.RunKeepReason.UNREADABLE_RECORD.value])


class PaneSweepOwnerTests(StaffTestCase):
    def test_unreachable_owner_keeps_the_run_and_names_the_cause(self) -> None:
        root = self.root / "tmp"
        run = root / "unit" / "run"
        payload = write(run / "payload")
        roots = tmp_sweep.Roots((str(root.resolve()),), (str(run.parent.resolve()),), ())
        error = io.StringIO()
        with self.machine("mac"), mock.patch.dict(os.environ, {"STAFF_TEST_SSH_FAIL": "1"}), mock.patch.object(
                tmp_sweep, "running_session_ids", return_value=frozenset()), mock.patch.object(
                tmp_sweep, "process_paths", return_value=tmp_sweep.ProcessUsesKnown([])), mock.patch.object(
                copy_record, "build_root", return_value=self.root / "build"), redirect_stderr(error):
            entries = list(tmp_sweep.judge_entries(roots, time.time() + 8 * DAY, str(self.root / "proc")))
        self.assertTrue(payload.exists())
        self.assertIn("natedev not reached", error.getvalue())
        self.assertTrue(any(isinstance(entry, tmp_sweep.KeptEntry) and entry.path == str(run)
                            and entry.reason == tmp_sweep.RunKeepReason.UNREADABLE_RECORD.value for entry in entries))


if __name__ == "__main__":
    _ = unittest.main()
