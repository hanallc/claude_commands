#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for sweep.py on a fabricated target directory: which unhashed files
go with a build unit, which are orphans, and which stay."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import io
import itertools
import json
import os
import pty
import resource
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import Context
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, BinaryIO, ClassVar, Literal, cast, override
from unittest import mock
from zoneinfo import ZoneInfo


from scripts.agents.remote import local_machine
from scripts.alerts import switch
from scripts.build_queue import admission_records
from scripts.build_queue.queue_view_test_support import FRESH_SECONDS, publish_queue_view
from scripts.herdr import herdr
from scripts.lint import sweep, tmp_sweep
from scripts.lib import cargo_target_config
from scripts.lib import file_lock
from scripts.message import send_budget, session_send
from scripts.message.session_send_test_support import forbid_real_sender
from scripts.lib import atomic_file, build_folders, conf, copy_record, finished_output, removal_guard, target_leftovers
from scripts.lib import removal_approval
from scripts.lib.cargo_output import CargoOutputRoots
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib.process_start import Gone, ProcessStart, Started, proc_table_start
from scripts.lib.process_supervisor import launch
from scripts.lib.git_test_support import commit_repository
from scripts.lib.removal_bwrap_test_support import proved_build_output
from scripts.lib.sizes import MIB, gib
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.mac_test import claim_state, floor_claims, mac_test
from scripts.mac_test.mirror_root import MacMirrorRoot
from scripts.lint.test_memory_admit import HISTORY_APPEND_STOPS, stop_history_append
from scripts.lint.test_sweep_finished import write_worktree_proof
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.buildlog.step_outputs_test_support import create_step_index, record_root_attempt
from scripts.buildlog import index as build_index
from scripts.buildlog import repository
from scripts.copies.copies_test_support import copies_environment
from scripts.production import staff
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.worktree import finished_worktrees, worktree_records, worktrees
if TYPE_CHECKING:
    from scripts.copies import copies
    from scripts.production.cli_fixture import ImmutableGitSeed
    from scripts.buildlog import record, store
    from scripts.lib import scratch
    from scripts.message import process_table, sessions
    from scripts.notify import review
    from scripts.notify.push_texts import render
    from scripts.notify.user_action import ActionRequired
else:
    from scripts.copies import copies
    from scripts.production.cli_fixture import ImmutableGitSeed
    from scripts.buildlog import record
    from scripts.lib import scratch
    from scripts.buildlog import store
    from scripts.message import process_table
    from scripts.message import sessions
    from scripts.notify import review
    from scripts.notify.push_texts import render
    from scripts.notify.user_action import ActionRequired

GIB = 1 << 30
SIZE = 64 * 1024
DAY = 86_400
APP = "0123456789abcdef"
DEMO = "1111111111111111"
TOOL = "2222222222222222"
MY_TOOL = "3333333333333333"
STALE = "4444444444444444"
fixture_target_dirs = sweep.target_dirs
fixture_send_floor_alert = sweep.send_floor_alert
fixture_send_phone_push = sweep.send_phone_push
fixture_send_holder_message = sweep.send_holder_message
FLOOR_HOLDER = duty_holder_fixture(staff.Duty.DISK_FLOOR_ALERTS)
FLOOR_ADDRESS = f"staff:{FLOOR_HOLDER.id}"
OUTAGE_HOLDER = duty_holder_fixture(staff.Duty.MACHINE_OUTAGE_ALERTS, "outage-holder")
OUTAGE_ADDRESS = f"staff:{OUTAGE_HOLDER.id}"
DELIVERED_NATEDEV_ALERT = sweep.FloorChannelOutcome.DELIVERED
FAILED_NATEDEV_ALERT = sweep.FloorChannelOutcome.FAILED


def write(path: Path, size: int = SIZE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        if size and sys.platform == "linux":
            # Allocated blocks count in st_blocks without a write of each byte.
            os.posix_fallocate(handle.fileno(), 0, size)
        elif size:
            # Random bytes, so no filesystem stores the file sparse or deduplicated.
            _ = handle.write(os.urandom(size))
    return path


def dep_info(copy: Path, output: str | None = None) -> Path:
    path = copy.with_suffix(".d")
    _ = path.write_text(f"{output or copy}: /src/main.rs\n")
    return path


def unit(tree: Path, directory: str, name: str, digest: str, used: float, size: int = SIZE) -> Path:
    """A build unit's fingerprint dir, last used at used, and its own file."""
    fingerprint = tree / ".fingerprint" / f"{name}-{digest}"
    fingerprint.mkdir(parents=True)
    record = fingerprint / f"bin-{name}.json"
    _ = record.write_text("{}")
    os.utime(record, (used, used))
    os.utime(fingerprint, (used, used))
    return write(tree / directory / f"{name}-{digest}", size)


PACIFIC = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class AlertSendAttempt:
    recipient: str
    command: list[str]
    key: str
    text: str
    accepted: bool
    saved_record: sweep.FloorRecord | sweep.NoFloorRecord


class CrossingDelivery(list[AlertSendAttempt]):
    base: Path
    commands: list[list[str]]
    kept_keys: set[str]
    silence: bool
    retire_hosts: list[str]
    retire_replies: list[subprocess.CompletedProcess[str] | subprocess.TimeoutExpired]

    def __init__(self, base: Path) -> None:
        super().__init__()
        self.base = base
        self.commands = []
        self.kept_keys = set()
        self.silence = False
        self.retire_hosts = []
        self.retire_replies = []

    @property
    def attempts(self) -> list[AlertSendAttempt]:
        return self


def phone_text(attempts: Sequence[AlertSendAttempt]) -> str:
    return next(attempt.text for attempt in attempts if attempt.recipient == "user")


def phone_calls(send: mock.Mock) -> list[str]:
    """Select the natedev messages for a free-space crossing."""
    return [cast(str, call.args[0]) for call in send.call_args_list
            if cast(str, call.args[0]).startswith("Free disk space fell")]


def setUpModule() -> None:
    """The times these tests expect are Pacific; the user's zone setting must not change them."""
    forbid_real_sender()
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    _ = unittest.enterModuleContext(fake_cargo_output_roots())
    unittest.enterModuleContext(mock.patch.dict(os.environ, {
        **config_environment(root), "HOME": str(root), "USER_ZONE": "America/Los_Angeles",
    }))
    # These tests check the removal checks after nate's approval; test_removal_approval checks the approval.
    _ = unittest.enterModuleContext(mock.patch.object(removal_approval, "approval_fault", return_value=""))
    _ = unittest.enterModuleContext(proved_build_output())


@contextmanager
def fake_sender_process(sender: Path) -> Generator[mock.Mock]:
    """Run both alert channels through the fixture sender."""
    real_run = subprocess.run

    def run(command: list[str], *, input: str | None, text: bool,
            capture_output: bool, timeout: float) -> subprocess.CompletedProcess[str]:
        if Path(command[1]).name != "send.py":
            raise AssertionError(f"unexpected sender command: {command}")
        return real_run([command[0], str(sender), *command[2:]], input=input, text=text,
                        capture_output=capture_output, timeout=timeout)

    with mock.patch.object(subprocess, "run", side_effect=run) as process:
        yield process


class Target:
    """target/debug with live copies, orphaned copies and files nothing claims."""

    def __init__(self, base: Path) -> None:
        now = time.time()
        self.root: Path = base / "target"
        self.tree: Path = self.root / "debug"
        tree = self.tree
        examples = tree / "examples"
        # Live: hard-linked on Linux, as cargo does there.
        self.app: Path = tree / "app"
        os.link(unit(tree, "deps", "app", APP, now - 3 * DAY), self.app)
        self.app_dep_info: Path = dep_info(self.app)
        self.demo: Path = examples / "demo"
        os.link(unit(tree, "examples", "demo", DEMO, now), self.demo)
        self.demo_dep_info: Path = dep_info(self.demo)
        # Live: copied, as cargo does on macOS.
        self.tool: Path = tree / "tool"
        _ = shutil.copy2(unit(tree, "deps", "tool", TOOL, now), self.tool)
        self.tool_dep_info: Path = dep_info(self.tool)
        # Live: a hyphenated bin name, whose unit file carries the crate name.
        self.my_tool: Path = tree / "my-tool"
        os.link(unit(tree, "deps", "my_tool", MY_TOOL, now), self.my_tool)
        # Orphans: a copy with no unit of its name, a copy of a unit that was
        # rebuilt at another size, and a dep-info whose copy is gone.
        self.old: Path = write(examples / "old")
        stale_unit = unit(tree, "deps", "stale", STALE, now, SIZE // 2)
        self.stale: Path = write(tree / "stale")
        self.gone_dep_info: Path = dep_info(examples / "gone")
        self.orphans: set[Path] = {
            self.old,
            dep_info(self.old),
            self.stale,
            dep_info(self.stale),
            self.gone_dep_info,
        }
        self.stale_unit: Path = stale_unit
        # Nothing claims these: no dep-info, a dep-info naming another
        # directory, and a second link from outside any unit.
        linked = write(self.root / "tmp" / "linked")
        self.linked: Path = tree / "linked"
        os.link(linked, self.linked)
        self.unclaimed: set[Path] = {
            write(tree / "notes.txt"),
            write(examples / "stray"),
            write(examples / "elsewhere"),
            dep_info(examples / "elsewhere", "/other/place/elsewhere"),
            self.linked,
            dep_info(self.linked),
        }


def scanned(target: Target) -> tuple[sweep.Scan, dict[str, sweep.Group]]:
    scan = sweep.Scan()
    owners = sweep.group_roots(sweep.build_trees(str(target.root)), scan)
    sweep.walk(str(target.root), None, owners, scan)
    return scan, owners


def reported_floor_targets(text: str) -> set[str]:
    prefix = "lint sweep: the floor lists "
    return {line.removeprefix(prefix).rsplit(", last used ", 1)[0]
            for line in text.splitlines() if line.startswith(prefix)}


def skip_host_ci_targets(state: Path) -> None:
    """Point the committed CI targets, real folders on natedev, at a missing folder."""
    _ = write_config_fixture(conf.path("lint"), f"sweep_ci_targets={state / 'no-ci-target'}\n")


class SweepCase(unittest.TestCase):
    output_root: Path = Path()
    build_home: Path = Path()

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.review: removal_guard.RemovalList = removal_guard.RemovalList(removal_guard.Tool.BUILD)

    @override
    def setUp(self) -> None:
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.build_home = state / "removal-home"
        self.build_home.mkdir()
        self.output_root = state / "output"
        self.output_root.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **copies_environment(state), "HOME": str(self.build_home),
            tmp_sweep.STATE_ENV: str(state / "sweep"),
            "BUILDLOG_DIR": str(state / "buildlog"),
            "BUILD_HOLD_DIR": str(state / "hold"),
            copy_record.ROOT_ENV: str(state / "scratch"),
        })))
        # A run inside a build folder carries the Cargo cache of that folder; a test gate must lease its own.
        _ = os.environ.pop("CARGO_BUILD_BUILD_DIR", None)
        _ = self.enterContext(mock.patch.object(staff, "snapshot",
            return_value=staff.StaffSnapshot((FLOOR_HOLDER, OUTAGE_HOLDER))))
        skip_host_ci_targets(state)
        self.declare_output_root(self.output_root)

    def declare_output_root(self, root: Path) -> None:
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"), f"removal.path_templates.{host}={root}/<repo>/<unit>/<short> {root}/<repo>/ci/<number>\n")

    def output_fixture(self, scope: ExitStack | None = None) -> Path:
        enter = self.enterContext if scope is None else scope.enter_context
        return Path(enter(tempfile.TemporaryDirectory(dir=self.output_root))).resolve()

    def target(self) -> Target:
        return Target(self.output_fixture())

    def run_sweep(self, target: Target, budget: int, dry_run: bool) -> tuple[int, str]:
        output = io.StringIO()
        with self.capture_review(dry_run), redirect_stdout(output):
            status = sweep.sweep([str(target.root)], sweep.build_trees(str(target.root)),
                                 budget, "test", dry_run, recent_minutes=60)
        assert isinstance(status, int)
        if not dry_run:
            self.assert_manual_review(target.root)
        return status, output.getvalue()

    def build_log_rows(self) -> list[dict[str, object]]:
        root = Path(os.environ["BUILDLOG_DIR"])
        rows: list[dict[str, object]] = []
        for path in root.glob("*/????-??.jsonl"):
            for line in path.read_text().splitlines():
                row = cast(dict[str, object], json.loads(line))
                rows.append(row)
        return rows

    def trim_rows(self) -> list[dict[str, object]]:
        return [row for row in self.build_log_rows() if row.get("kind") == "sweep_trim"]

    def trim_events(self) -> list[sweep.SweepRemoval]:
        return [sweep.SweepRemoval(datetime.fromisoformat(cast(str, row["at"])).timestamp(),
                                   cast(str, row["folder"]), cast(sweep.RebuildCause, row["cause"]))
                for row in self.trim_rows()]

    @contextmanager
    def capture_review(self, dry_run: bool = False) -> Generator[None]:
        current = sweep.BUILD_LIST.get()
        self.review = (current if isinstance(current, removal_guard.RemovalList)
                       else removal_guard.RemovalList(removal_guard.Tool.BUILD))
        token = sweep.BUILD_LIST.set(removal_guard.ListMode.PRINT_ONLY if dry_run else self.review)
        try:
            yield
        finally:
            sweep.BUILD_LIST.reset(token)

    def apply_review(self, plan: removal_guard.RemovalList, guard: removal_guard.RemovalGuard) -> str:
        output = io.StringIO()
        with mock.patch.object(removal_guard, "read", return_value=guard), redirect_stdout(output):
            file = plan.publish()
            digest = hashlib.sha256(file.read_bytes()).hexdigest()
            with mock.patch.object(sys, "argv", ["removal_guard", "remove", "--list", str(file), "--sha256", digest]):
                self.assertEqual(removal_guard.main(), 0, output.getvalue())
        return output.getvalue()

    def assert_manual_review(self, *targets: Path) -> None:
        self.assertEqual(list(self.review.rows), list(targets))
        self.assertTrue(all(not row.fingerprint for row in self.review.rows.values()))
        if targets:
            root = removal_guard.CheckedBuildRoot(self.output_root, removal_guard.identity(self.output_root.stat()))
            guard = removal_guard.RemovalGuard(
                self.build_home, root,
                frozenset(), (removal_guard.Form.SHORT,), removal_guard.KnownNames(frozenset(), frozenset()),
                removal_guard.Mounts(frozenset(), frozenset()),
            )
            output = self.apply_review(self.review, guard)
            for target in targets:
                self.assertIn(f"kept {str(target)!r}", output)
                self.assertTrue(target.exists())


class DirectoryBlocksTests(SweepCase):
    def test_shared_seen_counts_a_hard_link_in_the_first_directory_only(self) -> None:
        base = self.output_fixture()
        first = base / "first"
        second = base / "second"
        source = write(first / "output")
        second.mkdir()
        os.link(source, second / "output")
        blocks = source.stat().st_blocks * 512

        self.assertEqual(sweep.directory_blocks(str(first)), blocks)
        self.assertEqual(sweep.directory_blocks(str(second)), blocks)
        seen: set[sweep.InodeKey] = set()
        self.assertEqual(sweep.directory_blocks(str(first), seen), blocks)
        self.assertEqual(sweep.directory_blocks(str(second), seen), 0)


class GroupTests(SweepCase):

    def test_linker_temp_and_copied_up_output_belong_to_their_unit(self) -> None:
        target = self.target()
        temporary = write(target.tree / "deps" / f".app-{APP}.12345")
        scan, owners = scanned(target)
        group = owners[str(target.app)]
        self.assertIs(owners.get(str(temporary)), group)
        self.assertIs(owners[str(target.app_dep_info)], group)
        self.assertEqual(sweep.remove([group]).failures, 0)
        self.assertTrue(temporary.exists())
        self.assertTrue(target.app.exists())
        self.assertTrue(target.tool.exists())
        self.assertGreater(sum(scan.blocks.values()), 0)

    def test_hard_linked_copy_and_dep_info_join_their_unit(self) -> None:
        target = self.target()
        _, owners = scanned(target)
        group = owners[str(target.tree / "deps" / f"app-{APP}")]
        self.assertIs(owners[str(target.app)], group)
        self.assertIs(owners[str(target.app_dep_info)], group)
        self.assertIs(owners[str(target.demo)], owners[str(target.tree / "examples" / f"demo-{DEMO}")])
        self.assertIs(owners[str(target.demo_dep_info)], owners[str(target.demo)])

    def test_copy_that_is_not_a_link_joins_the_unit_of_its_name_and_size(self) -> None:
        target = self.target()
        _, owners = scanned(target)
        self.assertIs(owners[str(target.tool)], owners[str(target.tree / "deps" / f"tool-{TOOL}")])
        self.assertIs(owners[str(target.tool_dep_info)], owners[str(target.tool)])

    def test_hyphenated_copy_joins_its_crate_file(self) -> None:
        target = self.target()
        _, owners = scanned(target)
        self.assertIs(owners[str(target.my_tool)], owners[str(target.tree / "deps" / f"my_tool-{MY_TOOL}")])

    def test_copies_whose_unit_is_gone_are_orphans(self) -> None:
        target = self.target()
        scan, owners = scanned(target)
        self.assertEqual({Path(path) for group in scan.orphans for path in group.entries}, target.orphans)
        self.assertEqual(owners[str(target.stale_unit)].kind, "unit")

    def test_files_nothing_claims_stay(self) -> None:
        target = self.target()
        _, owners = scanned(target)
        claimed = sorted(str(path) for path in target.unclaimed if str(path) in owners)
        self.assertEqual(claimed, [])


class LastUseTests(SweepCase):
    def test_stamp_newer_handles_missing_older_and_newer_stamps(self) -> None:
        root = self.target().root
        moment = time.time()
        self.assertFalse(sweep.stamp_newer(str(root), moment))
        stamp = write(root / sweep.USE_STAMP)
        os.utime(stamp, (moment - 1, moment - 1))
        self.assertFalse(sweep.stamp_newer(str(root), moment))
        os.utime(stamp, (moment + 1, moment + 1))
        self.assertTrue(sweep.stamp_newer(str(root), moment))

    def test_listing_a_fingerprint_dir_is_not_a_use(self) -> None:
        target = self.target()
        fingerprint = target.tree / ".fingerprint" / f"app-{APP}"
        compiled = fingerprint.stat().st_mtime
        # A listing refreshes the directory's atime and nothing else.
        os.utime(fingerprint, (time.time(), compiled))
        _, owners = scanned(target)
        self.assertEqual(owners[str(fingerprint)].last_used, compiled)

    def test_fingerprint_directory_mtime_keeps_both_ages_recent(self) -> None:
        target = self.target()
        fingerprint = target.tree / ".fingerprint" / f"app-{APP}"
        modified = time.time() - DAY
        os.utime(fingerprint, (time.time(), modified))
        _, owners = scanned(target)
        group = owners[str(fingerprint)]
        self.assertEqual(group.last_used, modified)
        self.assertEqual(group.compiled, modified)

    def test_incremental_age_keeps_the_directory_mtime(self) -> None:
        target = self.target()
        incremental = target.tree / "incremental" / "app-session"
        child = write(incremental / "output")
        earlier = time.time() - 2 * DAY
        os.utime(child, (earlier, earlier))
        compiled = time.time() - DAY
        os.utime(incremental, (compiled, compiled))
        scan, owners = scanned(target)
        self.assertIn(owners[str(incremental)], scan.groups)
        self.assertEqual(owners[str(incremental)].last_used, compiled)


class DepInfoTests(SweepCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(conf.path("lint"), "sweep_dep_info_head_bytes=4096\n")

    def test_names_the_copy_in_its_directory(self) -> None:
        target = self.target()
        directory = str(target.tree / "examples")
        self.assertEqual(sweep.dep_info_output(str(target.demo_dep_info), directory), "demo")
        self.assertEqual(sweep.dep_info_output(str(target.gone_dep_info), directory), "gone")

    def test_escaped_space(self) -> None:
        target = self.target()
        _ = dep_info(target.tree / "a b", str(target.tree / "a b").replace(" ", "\\ "))
        self.assertEqual(sweep.dep_info_output(str(target.tree / "a b.d"), str(target.tree)), "a b")

    def test_another_directory_stem_or_no_target_is_not_cargos(self) -> None:
        target = self.target()
        examples = str(target.tree / "examples")
        self.assertIsNone(sweep.dep_info_output(str(target.tree / "examples" / "elsewhere.d"), examples))
        _ = dep_info(target.tree / "examples" / "renamed", str(target.tree / "examples" / "other"))
        self.assertIsNone(sweep.dep_info_output(str(target.tree / "examples" / "renamed.d"), examples))
        _ = (target.tree / "examples" / "empty.d").write_text("no target here\n")
        self.assertIsNone(sweep.dep_info_output(str(target.tree / "examples" / "empty.d"), examples))


class AllMachineSweepTests(unittest.TestCase):
    alert_holder: ClassVar[staff.StaffRow] = duty_holder_fixture(staff.Duty.BUILD_FOLDER_SWEEP_ALERTS)

    @override
    def setUp(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((self.alert_holder,))))
        # The daily scratch sweep must not read or write live state.
        _ = self.enterContext(mock.patch.object(sweep, "sweep_scratch_folders", return_value=0))

    def test_kept_folder_sends_to_the_duty_holder(self) -> None:
        with (mock.patch.object(send_budget, "seconds", return_value=5),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as sender):
            _ = sweep.send_sweep_keep(((Path("/fixture/kept"), "Folder kept."),), "fixture-key")
        sender.assert_called_once_with(session_send.send_argv(
            "--to", f"staff:{self.alert_holder.id}", "--from", "sweep", "--text",
            "1 build folder needs a person before removal:\n/fixture/kept: Folder kept.", "--key", "fixture-key", "--once-per-key", urgent=False),
            check=False, capture_output=True, text=True, timeout=5)

    def test_long_sweep_notice_saves_the_complete_list(self) -> None:
        rows = ((Path("/fixture/a"), "unsaved work"), (Path("/fixture/b"), "長" * 50000))
        with (tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as sender):
            _ = sweep.send_sweep_keep(rows, "sweep-folders:fixture")
            command = cast(list[str], sender.call_args.args[0])
            message = command[command.index("--text") + 1]
            report = Path(home) / removal_guard.LIST_DIRECTORY / "sweep-keeps/fixture.txt"
            self.assertEqual(message.splitlines(), [
                "2 build folders need a person before removal:", "/fixture/a: unsaved work", f"and 1 more: {report}",
            ])
            self.assertEqual(report.read_text().splitlines(), [
                "2 build folders need a person before removal:", "/fixture/a: unsaved work", f"/fixture/b: {rows[1][1]}",
            ])

    def test_sweep_alerts_name_the_missing_duty_to_the_console_owner(self) -> None:
        owner = replace(self.alert_holder, duties=())
        with tempfile.TemporaryDirectory() as directory:
            _ = write_config_fixture(Path(directory) / "console.conf", f"owner.default={owner.id}\n")
            with (mock.patch.dict(os.environ, {"CONF_DIR": directory}),
                  mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))),
                  mock.patch.object(sweep, "main", return_value=1),
                  mock.patch.object(switch, "allowed", return_value=True),
                  mock.patch.object(send_budget, "seconds", return_value=5),
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as sender,
                  redirect_stdout(io.StringIO())):
                _ = sweep.send_sweep_keep(((Path("/fixture/kept"), "Folder kept."),), "fixture-key")
                self.assertEqual(sweep.sweep_unused_folders_all_machines(), 1)
        kept, nightly = sender.call_args_list
        for call in (kept, nightly):
            self.assertEqual(call.args[0][2:4], ["--to", f"staff:{owner.id}"])
        kept_command = cast(list[str], kept.args[0])
        lead = "No staff row holds build-folder-sweep-alerts;"
        self.assertTrue(kept_command[kept_command.index("--text") + 1].startswith(lead))
        self.assertTrue(cast(str, nightly.kwargs["input"]).startswith(lead))

    def test_nightly_sweeps_only_natedev(self) -> None:
        with (mock.patch.object(sweep, "sweep_unused_folders", return_value=0) as local,
              mock.patch.object(subprocess, "Popen") as command,
              mock.patch.object(subprocess, "run") as sender):
            self.assertEqual(sweep.main(["--unused-folders", "--all-machines"]), 0)
        local.assert_called_once()
        command.assert_not_called()
        sender.assert_not_called()

    def test_natedev_failure_sends_one_alert(self) -> None:
        detail = "Nightly build folder sweep on natedev failed: the build folder sweep failed"
        with (mock.patch.object(sweep, "sweep_unused_folders", return_value=3) as local,
              mock.patch.object(switch, "allowed", return_value=True) as allowed,
              mock.patch.object(send_budget, "seconds", return_value=5),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as sender,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(sweep.main(["--unused-folders", "--all-machines"]), 1)
        local.assert_called_once()
        allowed.assert_called_once_with(sweep.NIGHTLY_SWEEP_ALERT)
        self.assertEqual(output.getvalue().strip(), detail)
        sender.assert_called_once_with(session_send.send_argv("--to", f"staff:{self.alert_holder.id}", "--from",
                                                             "nightly", urgent=False),
                                       input=detail, check=True, capture_output=True, text=True, timeout=5)

    def test_all_machines_lists_scratch_after_natedev_and_keeps_its_failure(self) -> None:
        for scratch, expected in ((0, 0), (1, 1)):
            with (self.subTest(scratch=scratch),
                  mock.patch.object(sweep, "sweep_unused_folders_all_machines", return_value=0) as both,
                  mock.patch.object(sweep, "sweep_scratch_folders", return_value=scratch) as daily):
                self.assertEqual(sweep.main(["--unused-folders", "--all-machines"]), expected)
            both.assert_called_once_with()
            daily.assert_called_once_with()

    def test_all_machines_refuses_local_only_options(self) -> None:
        for args in (["--dry-run"], ["--repo", "/fixture/repo"]):
            with (self.subTest(args=args), redirect_stderr(io.StringIO()),
                  mock.patch.object(sweep, "sweep_unused_folders_all_machines") as both,
                  self.assertRaises(SystemExit) as exit_result):
                _ = sweep.main(["--unused-folders", "--all-machines", *args])
            self.assertEqual(exit_result.exception.code, 2)
            both.assert_not_called()

    def test_a_merged_branch_without_its_repository_starts_no_sweep(self) -> None:
        with (redirect_stderr(io.StringIO()) as errors, mock.patch.object(sweep, "sweep_unused_folders") as started,
              self.assertRaises(SystemExit) as exit_result):
            _ = sweep.main(["--unused-folders", "--branch", "landed"])
        self.assertEqual(exit_result.exception.code, 2)
        self.assertIn("--branch requires --repo", errors.getvalue())
        started.assert_not_called()


class MacSweepProofTests(unittest.TestCase):
    def test_proof_enables_the_configured_removal_mode(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mac-sweep-proof-")))
        environment = config_environment(root)
        with mock.patch.dict(os.environ, {**environment, "HOME": str(root), "LINT_SWEEP_STATE_DIR": str(root),
                                          "BUILD_HOLD_DIR": str(root / "holders")}):
            proof = sweep.mac_sweep_proof_path()
            for record, mode, report_only, remove in (
                (None, "remove", True, False),
                (b"invalid\n", "remove", True, False),
                (b"a" * 40 + b"\n", "report", False, False),
                (b"a" * 40 + b"\n", "remove", False, True),
            ):
                with self.subTest(record=record, mode=mode):
                    if record is not None:
                        _ = proof.write_bytes(record)
                    _ = write_config_fixture(conf.path("build_folders"), f"removal.mode={mode}\n")
                    with (mock.patch.object(sweep, "sys", SimpleNamespace(platform="darwin", stdout=io.StringIO())),
                          mock.patch.object(build_folders, "build_root", return_value=root),
                          mock.patch.object(type(sweep.IDLE_COPY_RULE), "proved", return_value=True),
                          mock.patch.object(sweep, "finished_worktree_rows", return_value=[]),
                          mock.patch.object(finished_output, "finished_build_folders",
                                            return_value=finished_output.FinishedBuildFolders()) as assess,
                          redirect_stdout(io.StringIO()) as printed):
                        self.assertEqual(sweep.main(["--unused-folders"]), 0)
                    assert assess.call_args is not None
                    self.assertEqual(assess.call_args.kwargs["remove_copies"], remove)
                    self.assertEqual(assess.call_args.args[1] is removal_guard.ListMode.PRINT_ONLY, report_only)
                    self.assertEqual("macOS sandbox-exec proof is missing or invalid" in printed.getvalue(),
                                     report_only)


class SweepTests(SweepCase):
    def sweep_staff(self, home: Path, showrunner: str) -> staff.StaffSnapshot:
        parent_id = staff.StaffId("retirement-showrunner")
        unit_id = staff.StaffId("retirement-unit")
        parent = staff.StaffRow(parent_id, "showrunner", showrunner, staff.STAFF_ROOT, current_session=parent_id,
                                duties=(staff.Duty.BUILD_FOLDER_SWEEP_ALERTS,))
        unit = staff.StaffRow(unit_id, "unit", home.parent.name, staff.ReportsTo(parent_id), current_session=unit_id,
                              worktree=staff.PresentWorktree(local_machine(), home))
        return staff.StaffSnapshot((parent, unit))

    def test_unused_folder_report_keeps_the_paths_and_sends_keyed_notices(self) -> None:
        workspace = self.output_root / "worktrees"
        source = self.output_root / "source"
        (source / ".git").mkdir(parents=True)
        unit = workspace / "fixture/unit"
        repo_output = self.output_root / "build"
        canary = write(repo_output / "fixture/unit/old-output/file")
        finished = write(unit / "landed/file").parent
        kept = finished_worktrees.WorktreeKeepReason
        rows = tuple(finished_worktrees.KeptWorktree(write(unit / name / "file").parent, reason)
                     for name, reason in (("dirty", kept.DIRTY), ("another", kept.DIRTY), ("ahead", kept.AWAITING_MAIN),
                                          ("held", kept.IN_USE), ("fresh", kept.UNSTARTED), ("home", kept.UNIT_HOME),
                                          ("gate", kept.MERGE_GATE)))
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=report\n")
        with (mock.patch.object(sweep, "mac_sweep_proved", return_value=True),
              mock.patch.object(build_folders, "build_root", return_value=repo_output),
              mock.patch.object(copy_record, "worktree_root", return_value=workspace),
              mock.patch.object(build_folders, "repo_word", return_value="fixture"),
              mock.patch.object(worktree_records, "main_checkout_path", return_value=source),
              mock.patch.object(staff, "snapshot", return_value=self.sweep_staff(unit / "home", "fixture")),
              mock.patch.object(finished_worktrees, "assess_unit_worktrees",
                                return_value=(finished_worktrees.FinishedWorktree(finished), *rows)) as assess,
              mock.patch.object(finished_output, "finished_build_folders",
                                return_value=finished_output.FinishedBuildFolders(
                                    (canary.parent,), (finished_output.FinishedNumberedCopy(canary.parent),))) as assess_outputs,
              mock.patch.object(removal_guard, "remove_list") as remove_output,
              mock.patch.object(sweep, "remove_finished_worktree") as remove_checkout,
              mock.patch.object(finished_output, "remove_finished_numbered_copy") as remove_copy,
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as send,
              redirect_stdout(io.StringIO()) as printed):
            args = ["--unused-folders", "--repo", str(source)]
            self.assertEqual(sweep.main(args), 0, printed.getvalue())
            self.assertEqual(sweep.main(args), 0, printed.getvalue())
            self.assertEqual(send.call_count, 1)
            new = finished_worktrees.KeptWorktree(write(unit / "new/file").parent, kept.DIRTY)
            assess.return_value = (finished_worktrees.FinishedWorktree(finished), *rows[1:], new)
            self.assertEqual(sweep.main(args), 0, printed.getvalue())
        self.assertEqual(assess.call_count, 3)
        assert assess.call_args is not None
        self.assertEqual(assess.call_args.args[:3], (source, unit, "unit"))
        assert assess_outputs.call_args is not None
        scope = cast(finished_output.RepositorySweep, assess_outputs.call_args.kwargs["scope"])
        self.assertEqual(scope.checkout, source)
        self.assertEqual(repo_output / scope.word, repo_output / "fixture")
        for remove in (remove_output, remove_checkout, remove_copy):
            remove.assert_not_called()
        for path in (canary, finished / "file", *(row.path / "file" for row in rows)):
            self.assertTrue(path.is_file(), path)
        self.assertIn(f"kept for a manual removal list: {finished}", printed.getvalue())
        for row in rows:
            self.assertIn(f"kept {row.path}: {row.reason.value}\n", printed.getvalue())
        commands = [cast(list[str], entry.args[0]) for entry in send.call_args_list]
        command, changed = commands
        self.assertNotEqual(command[command.index("--key") + 1], changed[changed.index("--key") + 1])
        self.assertIn("--once-per-key", changed)
        self.assertEqual(command[command.index("--to") + 1], "staff:retirement-showrunner")
        self.assertIn("--once-per-key", command)
        self.assertEqual(command[command.index("--text") + 1].splitlines(), [
            "2 build folders need a person before removal:",
            f"{rows[1].path}: {kept.DIRTY.value}",
            f"{rows[0].path}: {kept.DIRTY.value}",
        ])
        self.assertEqual(changed[changed.index("--text") + 1].splitlines(), [
            "1 build folder needs a person before removal:", f"{new.path}: {kept.DIRTY.value}",
        ])

    def test_sweep_notices_require_a_second_guard_refusal(self) -> None:
        path = write(self.output_root / "refused/file").parent
        refusal = finished_output.SweepFailure(finished_output.SweepFailureKind.GUARD_REFUSAL, "fixture refusal")
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            for failures, expected in ((True, 0), (False, 0), (True, 0), (True, 1), (True, 1)):
                notices = sweep.SweepNotices(observed={path})
                if failures:
                    notices.record_failure(path, refusal)
                notices.publish()
                self.assertEqual(send.call_count, expected)
            changed = sweep.SweepNotices()
            changed.record_failure(path, replace(refusal, detail="fixture refusal from pid 42"))
            changed.publish()
        send.assert_called_once_with(((path, "fixture refusal"),), mock.ANY)


    def test_repository_worktree_scope_uses_the_resolved_repository(self) -> None:
        workspace = self.output_root / "worktrees"
        source = self.output_root / "source"
        (source / ".git").mkdir(parents=True)
        unit = workspace / "fixture/unit"
        unit.mkdir(parents=True)
        (workspace / "elsewhere/unit").mkdir(parents=True)
        finished = unit / "landed"
        identity = staff.StaffId("fixture")
        snapshot = staff.StaffSnapshot((staff.StaffRow(
            identity, "unit", "unit", staff.STAFF_ROOT, current_session=identity),))
        with (mock.patch.object(copy_record, "worktree_root", return_value=workspace),
              mock.patch.object(build_folders, "repo_word", return_value="fixture"),
              mock.patch.object(worktree_records, "main_checkout_path", return_value=source),
              mock.patch.object(staff, "snapshot", return_value=snapshot),
              mock.patch.object(finished_worktrees, "assess_unit_worktrees",
                                return_value=(finished_worktrees.FinishedWorktree(finished),)) as assess):
            scope = finished_output.RepositorySweep(source)
            rows = sweep.finished_worktree_rows(removal_guard.ListMode.PRINT_ONLY, scope=scope)
            with self.assertRaisesRegex(ValueError, "expected the configured main checkout"):
                _ = finished_output.RepositorySweep(source.with_name("elsewhere"))
        self.assertEqual(rows, [sweep.FinishedWorktree(source, unit, finished)])
        assess.assert_called_once_with(source, unit, "unit", snapshot, paths=None,
                                       keep_unfinished_work=finished_worktrees.OpenWork(frozenset()))

    def test_sweep_notices_require_a_second_failed_worktree_removal(self) -> None:
        write_worktree_proof(sweep.FINISHED_WORKTREE_RULE.path())
        workspace = self.output_root.with_name("worktrees")
        path = write(workspace / "fixture/unit/landed/file").parent
        git("init", "-q", "-b", "main", cwd=path)
        _ = write_config_fixture(conf.path("build_folders"), f"roots.workspace={workspace}\n")
        row = sweep.FinishedWorktree(self.output_root / "source", path.parent, path)
        worktrees.write_record(worktrees.new_record(path, "landed", row.source, "", "unit", "main"))
        failure = "cannot remove worktree: Permission denied"
        with (build_folders.independent_publications(),
              mock.patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(())),
              mock.patch.object(finished_worktrees, "assess_unit_worktrees",
                                return_value=(finished_worktrees.FinishedWorktree(path),)),
              mock.patch.object(finished_worktrees, "check_finish",
                                return_value=finished_worktrees.CheckedFinish(staff.StaffSnapshot(()))),
              mock.patch.object(worktrees, "head_branch_change", return_value=""),
              mock.patch.object(worktrees, "git", return_value=subprocess.CompletedProcess([], 1, "", failure)),
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for expected in (0, 1):
                notices = sweep.SweepNotices()
                token = sweep.SWEEP_NOTICES.set(notices)
                try:
                    self.assertEqual(sweep.remove_finished_worktree(row), 1)
                finally:
                    sweep.SWEEP_NOTICES.reset(token)
                notices.publish()
                self.assertEqual(send.call_count, expected)
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], ((path, "git worktree remove: " + failure),))
        self.assertTrue(path.is_dir())

    def test_budget_requires_a_recent_window_before_it_can_remove_output(self) -> None:
        target = self.target()
        roots, trees = [str(target.root)], [str(target.tree)]
        without_window = cast(Callable[[list[str], list[str], int, str, bool], int], sweep.sweep)
        workspace_without_window = cast(Callable[[str | None, str, bool], int], sweep.sweep_workspace)
        before = {path: path.read_bytes() for path in target.root.rglob("*") if path.is_file()}
        with mock.patch("scripts.lint.sweep.conf.ConfigRead.number", side_effect=AssertionError("No implicit configuration read expected")):
            with self.assertRaisesRegex(TypeError, "recent_minutes"):
                _ = without_window(roots, trees, 0, "test", False)
            with self.assertRaisesRegex(TypeError, "recent_minutes"):
                _ = workspace_without_window(str(target.root), "/nonexistent/lint.conf", False)
        self.assertEqual({path: path.read_bytes() for path in target.root.rglob("*") if path.is_file()}, before)

    def test_budget_lists_the_target_with_old_compile_output(self) -> None:
        base = self.output_fixture()
        now = time.time()
        tree, old_compile = cargo_target(base, "repo", APP, now - 12 * 3600)
        record = tree / ".fingerprint" / f"repo-{APP}" / "bin-repo.json"
        os.utime(record, (now - 2 * 3600, now - 12 * 3600))
        older_use = unit(tree, "deps", "older-use", DEMO, now - 4 * 3600)
        roots, trees = [str(tree.parent)], [str(tree)]
        total = sum(sweep.scan_roots(roots, trees).blocks.values())

        with self.capture_review(), redirect_stdout(io.StringIO()):
            status = sweep.sweep(roots, trees, total - 1, "test", False, recent_minutes=60)

        self.assertEqual(status, 0)
        self.assertTrue(old_compile.exists())
        self.assertTrue(older_use.exists())
        self.assert_manual_review(tree.parent)

    def test_budget_dry_run_writes_no_removal_record(self) -> None:
        target = self.target()
        self.assertEqual(self.run_sweep(target, 0, dry_run=True)[0], 0)
        self.assertEqual(self.trim_rows(), [])
        self.assertFalse(sweep.sweep_removals_path().exists())
        self.assertTrue(target.app.exists())
        self.assertEqual(self.run_sweep(target, 0, dry_run=False)[0], 0)
        self.assertEqual(self.trim_rows(), [])
        self.assertFalse(sweep.sweep_removals_path().exists())

    def test_orphan_review_writes_no_rebuild_removal_record(self) -> None:
        target = self.target()
        self.assertEqual(self.run_sweep(target, 1 << 40, dry_run=False)[0], 0)
        self.assertEqual(self.trim_rows(), [])
        self.assertFalse(sweep.sweep_removals_path().exists())
        self.assertEqual(self.run_sweep(target, 0, dry_run=False)[0], 0)
        self.assertEqual(self.trim_rows(), [])

    def test_removal_record_write_failure_does_not_fail_budget_sweep(self) -> None:
        target = self.target()
        errors = io.StringIO()
        with (mock.patch.object(record, "sweep_trim", side_effect=OSError("injected build-log append failure")),
              redirect_stderr(errors)):
            self.assertEqual(self.run_sweep(target, 0, dry_run=False)[0], 0)
        self.assertTrue(target.app.exists())
        self.assertEqual(errors.getvalue(), "")

    def test_budget_review_writes_no_deletion_stamps(self) -> None:
        target = self.target()
        with mock.patch.object(sweep, "record_target_deletes") as record_delete:
            self.assertEqual(self.run_sweep(target, 0, dry_run=False)[0], 0)
        record_delete.assert_not_called()
        self.assertEqual(self.trim_rows(), [])
        self.assertTrue(target.app.is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_budget_keeps_recent_and_old_units_in_the_reviewed_target(self) -> None:
        base = self.output_fixture()
        now = time.time()
        tree, recent = cargo_target(base, "repo", APP, now - 12 * 3600)
        record = tree / ".fingerprint" / f"repo-{APP}" / "bin-repo.json"
        os.utime(record, (now - 10 * 60, now - 12 * 3600))
        older = unit(tree, "deps", "older", DEMO, now - 2 * 3600)
        roots, trees = [str(tree.parent)], [str(tree)]
        total = sum(sweep.scan_roots(roots, trees).blocks.values())

        with self.capture_review(), redirect_stdout(io.StringIO()):
            status = sweep.sweep(roots, trees, total - 1, "test", False, recent_minutes=60)

        self.assertEqual(status, 0)
        self.assertTrue(recent.exists())
        self.assertTrue(older.exists())
        self.assert_manual_review(tree.parent)

    def test_zero_budget_lists_the_target_without_unlinking_any_units(self) -> None:
        base = self.output_fixture()
        now = time.time()
        tree, older = cargo_target(base, "repo", APP, now - 2 * 3600)
        recent = unit(tree, "deps", "recent", DEMO, now - 10 * 60)

        with self.capture_review(), redirect_stdout(io.StringIO()):
            status = sweep.sweep([str(tree.parent)], [str(tree)], 0, "test", False, recent_minutes=60)

        self.assertEqual(status, 0)
        self.assertTrue(older.exists())
        self.assertTrue(recent.exists())
        self.assert_manual_review(tree.parent)

    def test_orphans_put_a_within_budget_target_on_the_review_list(self) -> None:
        target = self.target()
        status, output = self.run_sweep(target, 1 << 40, dry_run=False)
        self.assertEqual(status, 0)
        self.assertIn("within the 1024.0 GiB budget (test)", output)
        self.assertIn(f"review {len(target.orphans)} orphaned files (", output)
        self.assertNotIn("build units", output)
        self.assertTrue(all(path.exists() for path in target.orphans))
        kept = [target.app, target.demo, target.tool, target.my_tool, target.stale_unit, *target.unclaimed]
        self.assertEqual([path for path in kept if not path.exists()], [])

    def test_dry_run_reports_orphans_apart_from_evictions(self) -> None:
        target = self.target()
        scan, _ = scanned(target)
        total = sum(scan.blocks.values())
        remaining = dict(scan.links)
        orphaned = sum(sweep.freed_by(group, scan, remaining).bytes for group in scan.orphans)
        status, output = self.run_sweep(target, total - orphaned - 1, dry_run=True)
        self.assertEqual(status, 0)
        lines = output.splitlines()
        self.assertTrue(lines[1].startswith(f"lint sweep: review {len(target.orphans)} orphaned files ("))
        self.assertTrue(lines[2].startswith("lint sweep: review "))
        self.assertEqual([path for path in target.orphans if not path.exists()], [])
        self.assertTrue(target.app.exists())

    def test_budget_review_preserves_units_and_their_linked_copies(self) -> None:
        target = self.target()
        scan, _ = scanned(target)
        total = sum(scan.blocks.values())
        remaining = dict(scan.links)
        orphaned = sum(sweep.freed_by(group, scan, remaining).bytes for group in scan.orphans)
        status, output = self.run_sweep(target, total - orphaned - SIZE, dry_run=False)
        self.assertEqual(status, 0)
        self.assertIn("lint sweep: review ", output)
        kept = [
            target.app,
            target.app_dep_info,
            target.tree / "deps" / f"app-{APP}",
            target.tree / ".fingerprint" / f"app-{APP}",
        ]
        self.assertTrue(all(path.exists() for path in kept))
        self.assertTrue(target.demo.exists())
        self.assertTrue(target.tool.exists())
        self.assertTrue(target.app.samefile(target.tree / "deps" / f"app-{APP}"))


class RebuildTests(SweepCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(conf.path("lint"), "sweep_cold_crates=50\n")
        _ = self.enterContext(mock.patch.object(store, "host_name", side_effect=lambda: record.local_step_identity().hosts[0]))

    def test_rebuild_report_fails_when_an_enumerated_month_disappears(self) -> None:
        path = Path(os.environ["BUILDLOG_DIR"]) / "natedev" / "2026-10.jsonl"
        path.parent.mkdir(parents=True)
        _ = path.write_text("{}\n")
        locked_rows = store.locked_rows

        def remove_before_read(month: Path, start: int = 0,
                               may_match: Callable[[bytes], bool] = lambda _line: True) -> Generator[dict[str, object]]:
            if month == path:
                month.unlink()
            yield from locked_rows(month, start, may_match)

        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch.object(store, "locked_rows", side_effect=remove_before_read),
              mock.patch.object(sweep, "read_sweep_journal", return_value=[]),
              redirect_stdout(output), redirect_stderr(errors)):
            status = sweep.main(["rebuilds", "--days", "7"])
        self.assertEqual(status, 2)
        self.assertIn("cannot read rebuild evidence", errors.getvalue())
        self.assertEqual(output.getvalue(), "")

    def test_trim_lookup_returns_false_for_an_absent_month_without_an_existence_check(self) -> None:
        path = Path(os.environ["BUILDLOG_DIR"]) / "natedev" / "2026-10.jsonl"
        take = sweep.TrimTake("/fixture/target", "floor take", 0)
        with (mock.patch.object(store, "host_file", return_value=path),
              mock.patch.object(Path, "exists", side_effect=AssertionError("trim lookup checked existence"))):
            self.assertFalse(sweep.trim_row_recorded(take))

    def test_legacy_removals_skip_invalid_rows_and_partial_tail(self) -> None:
        path = sweep.sweep_removals_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"at": 10, "path": "/fixture/target", "cause": "floor take"}
        complete = json.dumps(row).encode() + b"\n"
        invalid = [b"\xff\n", b"not json\n", b"[]\n", b"{}\n",
                   b'{"at": 10, "path": "relative", "cause": "floor take"}\n']
        _ = path.write_bytes(complete + b"".join(invalid) + json.dumps(row).encode())
        self.assertEqual(sweep.read_sweep_removals(), [sweep.SweepRemoval(10, "/fixture/target", "floor take")])

    def test_legacy_removal_file_still_explains_rebuild_without_trim_rows(self) -> None:
        folder = "/tmp/gate-check.legacy"
        self.step(folder, 2 * DAY)
        path = sweep.sweep_removals_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"at": self.now - DAY, "path": folder + "/target",
                                        "cause": "floor take"}) + "\n")
        path.with_suffix(".lock").touch()
        self.step(folder, DAY // 2, 50, 3600)
        self.assert_hours(self.report(), "gate and merge copies",
                          {"floor take": 1, "budget take": 0, "tmp sweep": 0, "none": 0})
        self.assertEqual(self.trim_rows(), [])

    def test_unreadable_removal_records_leave_journal_reporting_available(self) -> None:
        folder = "/tmp/gate-check.hana"
        self.step(folder, 2 * DAY)
        self.removal(DAY, f"lint sweep: the floor took 1.0 GiB from {folder}/target, last used yesterday")
        self.step(folder, DAY // 2, 50, 3600)
        for failure in (PermissionError("denied"), OSError("read failed")):
            with self.subTest(failure=failure):
                errors = io.StringIO()
                unreadable = mock.Mock(spec=Path)
                lock = sweep.sweep_removals_path().with_suffix(".lock")
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.touch()
                unreadable.configure_mock(**{"open.side_effect": failure, "with_suffix.return_value": lock})
                with (mock.patch.object(sweep, "sweep_removals_path", return_value=unreadable),
                      redirect_stderr(errors)):
                    output = self.report()
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertIn("could not read removals", errors.getvalue())
                self.assert_hours(output, "gate and merge copies",
                                  {"floor take": 1, "budget take": 0, "tmp sweep": 0, "none": 0})

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.now: float = datetime(2026, 10, 29, 12, tzinfo=UTC).timestamp()
        self.records: list[dict[str, object]] = []
        self.journal: list[str] = []

    def step(self, folder: str, ago: float, crates: int = 0, seconds: float = 60,
             **fields: object) -> None:
        started = self.now - ago
        self.records.append({
            "kind": "step", "id": str(len(self.records)), "host": "natedev",
            "started_at": datetime.fromtimestamp(started, UTC).isoformat(),
            "ended_at": datetime.fromtimestamp(started + seconds, UTC).isoformat(),
            "cwd": folder, "worktree": folder, "step": "check",
            "crates_compiled": crates, "finished_s": seconds, "duration_s": seconds,
            **fields,
        })

    def removal(self, ago: float, message: str, stream: str = "sweep") -> None:
        self.journal.append(json.dumps({
            "__REALTIME_TIMESTAMP": str(int((self.now - ago) * 1_000_000)),
            "MESSAGE": message, "_STREAM_ID": stream,
        }))

    def report(self, days: int = 7) -> str:
        root = Path(os.environ["BUILDLOG_DIR"])
        path = root / "natedev" / "2026-10.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("".join(json.dumps(record) + "\n" for record in self.records))
        before = {item.relative_to(root): (item.read_bytes(), item.stat().st_mtime_ns)
                  for item in root.rglob("*") if item.is_file()}
        state = Path(os.environ[tmp_sweep.STATE_ENV])
        state_before = {item.relative_to(state): (item.read_bytes(), item.stat().st_mtime_ns)
                        for item in state.rglob("*") if item.is_file()}
        output = io.StringIO()
        with (mock.patch.object(time, "time", return_value=self.now),
              mock.patch.object(sweep, "read_sweep_journal",
                                return_value=sweep.parse_sweep_journal(self.journal)),
              redirect_stdout(output)):
            status = sweep.main(["rebuilds", "--days", str(days)])
        self.assertEqual(status, 0)
        after = {item.relative_to(root): (item.read_bytes(), item.stat().st_mtime_ns)
                 for item in root.rglob("*") if item.is_file()}
        self.assertEqual(after, before, "The rebuild report must not write a log or an index")
        state_after = {item.relative_to(state): (item.read_bytes(), item.stat().st_mtime_ns)
                       for item in state.rglob("*") if item.is_file()}
        self.assertEqual(state_after, state_before, "The rebuild report must not write sweep state")
        return output.getvalue()

    def test_scratch_script_phase_names_stay_in_scratch_script_group(self) -> None:
        roots = (Path("/build/claude/scratch"), Path("/tmp/claude/scratch"))
        self.assertEqual(sweep.clone_kind("/tmp/claude/scratch/phase-demo-18-abc123", roots), "scratch.py folders")
        self.assertEqual(sweep.clone_kind("/tmp/claude/scratch/phase-lfo-unit-3r-abc123", roots), "scratch.py folders")
        self.assertEqual(sweep.clone_kind("/build/claude/scratch/lfo-tests-0c80d6", roots), "scratch.py folders")
        self.assertEqual(sweep.clone_kind("/tmp/claude/scratch/gate-check.hana", roots), "gate and merge copies")
        self.assertEqual(sweep.clone_kind("/build/claude/scratch/gate-check.hana", roots), "gate and merge copies")

    def test_rust_worktree_under_a_scratch_home_stays_a_rust_worktree(self) -> None:
        home = "/tmp/claude/scratch/gate-home-abc123"
        roots = (Path("/tmp/claude/scratch"),)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": home}))
        self.assertEqual(sweep.clone_kind(f"{home}/rust/hana", roots), "~/rust worktrees")
        self.assertEqual(sweep.clone_kind("/tmp/claude/scratch/phase-demo-18-abc123", roots), "scratch.py folders")

    def test_manifest_path_builds_use_workspace_for_previous_step_and_tmp_removal(self) -> None:
        workspace = "/tmp/gate-check.hana"
        self.step(workspace, 2 * DAY)
        self.removal(DAY, f"tmp sweep: deleted {workspace} (1.0 GiB), last changed 2026-10-27 01:00")
        self.step("/home/natepiano", DAY // 2, 50, 3600, worktree=workspace)
        self.assert_hours(self.report(), "gate and merge copies",
                          {"floor take": 0, "budget take": 0, "tmp sweep": 1, "none": 0})

    def test_manifest_path_builds_match_removed_workspace_ancestor(self) -> None:
        workspace = "/tmp/gate-check.hana/member"
        self.step("/home/natepiano", 2 * DAY, worktree=workspace)
        self.removal(DAY, "tmp sweep: deleted /tmp/gate-check.hana (1.0 GiB), last changed 2026-10-27 01:00")
        self.step(workspace, DAY // 2, 50, 3600)
        self.assert_hours(self.report(), "gate and merge copies",
                          {"floor take": 0, "budget take": 0, "tmp sweep": 1, "none": 0})

    def test_background_budget_review_creates_no_rebuild_cause(self) -> None:
        target = self.target()
        folder = str(target.root.parent)
        self.step(folder, 2 * DAY)
        with mock.patch.object(time, "time", return_value=self.now - DAY):
            self.assertEqual(self.run_sweep(target, 0, dry_run=False)[0], 0)
        self.records.extend(self.trim_rows())
        self.step(folder, DAY // 2, 50, 3600)
        self.assert_hours(self.report(), "Total",
                          {"floor take": 0, "budget take": 0, "tmp sweep": 0, "none": 1})
        events = self.trim_events()
        self.assertEqual(events, [])
        self.assertFalse(sweep.sweep_removals_path().exists())

    def test_orphan_journal_line_does_not_explain_a_cold_rebuild(self) -> None:
        folder = "/tmp/gate-check.hana"
        self.step(folder, 2 * DAY)
        self.removal(DAY, f"lint sweep: {folder}/target is 1.0 GiB, within the 2.0 GiB budget (test)")
        self.removal(DAY, "lint sweep: removed 5 orphaned files (1.0 GiB), copied-up output whose build unit is gone; left 0.0 GiB")
        self.step(folder, DAY // 2, 50, 3600)
        self.assert_hours(self.report(), "gate and merge copies",
                          {"floor take": 0, "budget take": 0, "tmp sweep": 0, "none": 1})

    def test_removal_sources_merge_once_per_path_cause_and_second(self) -> None:
        first = sweep.SweepRemoval(self.now, "/tmp/repo/target", "floor take")
        duplicate = sweep.SweepRemoval(self.now + 0.5, first.path, first.cause)
        budget = sweep.SweepRemoval(self.now, first.path, "budget take")
        later = sweep.SweepRemoval(self.now + 1, first.path, first.cause)
        self.assertEqual(sweep.merge_sweep_removals([first], [duplicate, budget, later]),
                         [first, budget, later])

    def assert_hours(self, output: str, kind: str, expected: dict[str, float]) -> None:
        rows = [[cell.strip() for cell in line.split("|")] for line in output.splitlines() if "|" in line]
        header = next(row for row in rows if row[0] == "Clone kind")
        values = next(row for row in rows if row[0] == kind)
        actual = dict(zip(header[1:], (float(value) for value in values[1:]), strict=True))
        self.assertEqual(actual, {**expected, "total": sum(expected.values())})

    def test_rebuilds_names_each_cause_and_clone_kind(self) -> None:
        cases = [
            ("/tmp/gate-check.hana", "gate and merge copies", "floor take", 1),
            ("/tmp/merge-check.hana", "gate and merge copies", "floor take", 2),
            ("/tmp/claude/unit/run/phases/3/clone", "phase clones", "budget take", 3),
            ("/tmp/tmp.ABCDEF", "mktemp folders", "tmp sweep", 4),
            ("/tmp/claude-1000/scratchpad/hana", "scratchpad clones", "none", 5),
            ("/tmp/claude/scratch/until-2026-10-30-hana-abcdef", "scratch.py folders", "floor take", 6),
            ("/tmp/unclassified-hana", "other /tmp", "none", 7),
            (str(Path.home() / "rust" / "hana"), "~/rust worktrees", "none", 8),
        ]
        for folder, _, cause, hours in cases:
            self.step(folder, 2 * DAY)
            self.step(folder, DAY // 2, 50, hours * 3600)
            if cause == "floor take":
                self.removal(DAY, f"lint sweep: the floor took 1.0 GiB from {folder}/target, last used 2026-10-27 01:00;")
            elif cause == "budget take":
                self.removal(DAY, f"lint sweep: {folder}/target is 2.0 GiB, over the 1.0 GiB budget (test)")
                self.removal(DAY, "lint sweep: removed 10 build units and 0 incremental dirs (1.0 GiB), last used 2026-10-27 01:00; left 1.0 GiB")
            elif cause == "tmp sweep":
                self.removal(DAY, f"tmp sweep: deleted {folder} (1.0 GiB), last changed 2026-10-27 01:00")

        output = self.report()

        expected: dict[str, dict[str, float]] = {}
        for _, kind, cause, hours in cases:
            totals = expected.setdefault(kind, {"floor take": 0, "budget take": 0, "tmp sweep": 0, "none": 0})
            totals[cause] += hours
        for kind, hours in expected.items():
            self.assert_hours(output, kind, hours)
        self.assert_hours(output, "Total", {"floor take": 9, "budget take": 3, "tmp sweep": 4, "none": 20})

    def test_rebuilds_only_counts_cold_steps_and_uses_compile_time(self) -> None:
        folder = "/tmp/unclassified-hana"
        self.step(folder, 3 * DAY, 49, 20 * 3600)
        self.step(folder, 2 * DAY, 50, 3600, duration_s=20 * 3600)
        self.step(folder, DAY, 51, 7200, finished_s=None)
        self.step(folder, 9 * DAY, 50, 30 * 3600)

        output = self.report()

        self.assert_hours(output, "other /tmp", {"floor take": 0, "budget take": 0, "tmp sweep": 0, "none": 3})

    def test_rebuilds_does_not_assign_a_take_outside_the_previous_step_interval(self) -> None:
        folder = "/tmp/unclassified-hana"
        self.step(folder, 3 * DAY)
        self.removal(2 * DAY, f"lint sweep: the floor took 1.0 GiB from {folder}/target, last used 2026-10-26 01:00;")
        self.step(folder, DAY)
        self.removal(DAY // 2, f"lint sweep: the floor took 1.0 GiB from {folder}-other/target, last used 2026-10-26 01:00;")
        self.step(folder, 3600, 50, 3600)
        self.removal(1800, f"lint sweep: the floor took 1.0 GiB from {folder}/target, last used 2026-10-26 01:00;")

        output = self.report()

        self.assert_hours(output, "other /tmp", {"floor take": 0, "budget take": 0, "tmp sweep": 0, "none": 1})

    def test_rebuilds_without_a_previous_step_has_no_assigned_cause(self) -> None:
        folder = "/tmp/unclassified-hana"
        self.removal(DAY, f"lint sweep: the floor took 1.0 GiB from {folder}/target, last used 2026-10-26 01:00;")
        self.step(folder, 3600, 50, 3600)

        output = self.report()

        self.assert_hours(output, "other /tmp", {"floor take": 0, "budget take": 0, "tmp sweep": 0, "none": 1})


class TargetDirTests(SweepCase):
    def test_sweeps_the_named_directory_without_a_workspace(self) -> None:
        target = self.target()
        output = io.StringIO()
        config = target.root.parent / "lint.conf"
        _ = write_config_fixture(config)
        environ = {sweep.BUDGET_ENV: "1024", "CONF_DIR": str(config.parent)}
        # The machine's real disk floor is not this test's subject; its scan reads every real root.
        with (mock.patch.dict(os.environ, environ), redirect_stdout(output),
              mock.patch.object(sweep, "hold_floor", return_value=0)):
            status = sweep.main([sweep.TARGET_DIR_FLAG, str(target.root), "--dry-run"])
        self.assertEqual(status, 0)
        self.assertIn(f"lint sweep: {target.root} is ", output.getvalue())
        self.assertEqual([path for path in target.orphans if not path.exists()], [])

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the process scan reads /proc")
    def test_a_target_a_process_works_in_is_skipped(self) -> None:
        target = self.target()
        worker = subprocess.Popen(["sleep", "60"], cwd=target.root)
        self.addCleanup(worker.wait)
        self.addCleanup(worker.kill)
        output = io.StringIO()
        config = target.root.parent / "lint.conf"
        _ = write_config_fixture(config)
        environ = {**config_environment(config.parent), sweep.BUDGET_ENV: "0"}
        # The machine's real disk floor is not this test's subject; below it, main would page.
        with (mock.patch.dict(os.environ, environ), redirect_stdout(output),
              mock.patch.object(sweep, "hold_floor", return_value=0)):
            status = sweep.main([sweep.TARGET_DIR_FLAG, str(target.root)])
        self.assertEqual(status, 0)
        self.assertIn(f"lint sweep: pid {worker.pid} works in {target.root}; {target.root} skipped", output.getvalue())
        self.assertEqual([path for path in target.orphans if not path.exists()], [])

    def test_flag_without_a_directory_is_an_error(self) -> None:
        with redirect_stderr(io.StringIO()):
            self.assertEqual(sweep.main([sweep.TARGET_DIR_FLAG]), 2)


def cargo_target(base: Path, name: str, digest: str, used: float) -> tuple[Path, Path]:
    """A target directory with one unit last used at used: (its build tree, the unit's file)."""
    root = base / name / "target"
    tree = root / "debug"
    output = unit(tree, "deps", name, digest, used)
    _ = (root / sweep.RUSTC_INFO).write_text("{}")
    return tree, output


def cargo_tag_target(base: Path, name: str, digest: str, used: float) -> tuple[Path, Path]:
    """A target with cargo's cache tag and a build tree, but no rustc-info file."""
    root = base / name / "target"
    tree = root / "debug"
    output = unit(tree, "deps", name, digest, used)
    _ = (root / sweep.CACHE_TAG).write_text(
        f"{scratch.CACHE_TAG_SIGNATURE}\n{scratch.CARGO_TAG_LINE}\n"
    )
    return tree, output


def fake_process(proc: Path, pid: int, *, exe: str = "/usr/bin/true", cwd: str = "/", maps: str = "",
                 argv: tuple[str, ...] = ("true",), environ: tuple[str, ...] = ()) -> None:
    """A /proc/<pid> entry as the scan reads it."""
    entry = proc / str(pid)
    entry.mkdir(parents=True)
    (entry / "exe").symlink_to(exe)
    (entry / "cwd").symlink_to(cwd)
    _ = (entry / "maps").write_text(maps)
    _ = (entry / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))
    _ = (entry / "environ").write_bytes(b"".join(item.encode() + b"\0" for item in environ))


def run_from(binary: Path, cwd: Path | None = None) -> subprocess.Popen[bytes]:
    """A sleeping process whose exe is a copy of sleep at binary, as a test binary runs from deps/."""
    sleep = shutil.which("sleep")
    assert sleep is not None
    _ = shutil.copy2(sleep, binary)
    # argv[0] stays "sleep": a multi-call coreutils picks its program by that name.
    return subprocess.Popen(["sleep", "60"], executable=binary, cwd=cwd)


class ProcessUseTests(SweepCase):
    def test_one_target_recheck_finds_exe_cwd_maps_and_nextest_without_claiming_nested_use(self) -> None:
        nested = self.hana / "proof" / "target"
        nested.mkdir(parents=True)
        owners = sweep.TargetOwnerIndex([str(self.hana), str(nested), str(self.other)])
        for how in ("exe", "cwd", "maps", "nextest", "verify", "nested", "sibling"):
            with self.subTest(how=how):
                if self.proc.exists():
                    shutil.rmtree(self.proc)
                path = str((nested if how == "nested" else self.hana) / "debug" / "app")
                fake_process(self.proc, 10,
                             exe=path if how == "exe" else "/usr/bin/true",
                             cwd=path if how in ("cwd", "nested") else (
                                 str(self.workspace) if how in ("nextest", "verify") else str(self.hana) + "-old"),
                             maps=f"7f00-7f10 r-xp 00000000 00:1f 42 {path}\n" if how == "maps" else "",
                             argv=("cargo", "nextest", "run") if how == "nextest" else (
                                 ("bash", "/x/verify.sh", "build", "hana") if how == "verify" else ("true",)))
                uses = sweep.process_use(str(self.hana), owners, str(self.proc))
                self.assertEqual(set(uses), set() if how in ("nested", "sibling") else {str(self.hana)})
                if uses:
                    self.assertEqual(uses[str(self.hana)].pid, 10)
                if how == "nested":
                    self.assertEqual(set(sweep.process_use(str(nested), owners, str(self.proc))), {str(nested)})


    def test_repeated_process_paths_share_one_owner_lookup_across_batch_rechecks(self) -> None:
        path = str(self.hana / "debug" / "deps" / "shared")
        for pid in range(1, 51):
            fake_process(self.proc, pid, exe=path, maps=f"7f00-7f10 r-xp 00000000 00:1f 42 {path}\n")
        first_pid = int(os.listdir(self.proc)[0])
        owners = sweep.TargetOwnerIndex([str(self.hana), str(self.other)])
        with (mock.patch.object(os.path, "realpath", wraps=os.path.realpath) as resolve,
              mock.patch.object(os.path, "dirname", wraps=os.path.dirname) as parent):
            for _ in range(40):
                uses = sweep.process_uses(owners, str(self.proc))
                self.assertEqual({root: use.pid for root, use in uses.items()}, {str(self.hana): first_pid})
        print(f"shared process path P=50, batches=40: realpath {resolve.call_count}, parents {parent.call_count}")
        self.assertEqual(resolve.call_count, 0)
        self.assertEqual(parent.call_count, 3)
        # The memo holds ownership, not a snapshot of which processes use a target.
        fake_process(self.proc, 51, cwd=str(self.other))
        self.assertEqual({root: use.pid for root, use in sweep.process_uses(owners, str(self.proc)).items()},
                         {str(self.hana): first_pid, str(self.other): 51})


    def test_symlinked_target_owns_real_process_paths_and_outer_paths_stay_outer(self) -> None:
        nested = self.hana / "proof" / "target"
        nested.mkdir(parents=True)
        alias = self.base / "alias"
        alias.symlink_to(nested, target_is_directory=True)
        fake_process(self.proc, 10, exe=str(nested / "binary"))
        fake_process(self.proc, 11, cwd=str(self.hana / "debug"))
        uses = sweep.process_uses([str(self.hana), str(alias)], str(self.proc))
        self.assertEqual({root: use.pid for root, use in uses.items()},
                         {str(alias): 10, str(self.hana): 11})

    def test_nested_process_paths_keep_only_the_deepest_target_busy(self) -> None:
        nested = self.hana / "proof" / "target"
        nested.mkdir(parents=True)
        for how in ("cwd", "exe", "maps"):
            with self.subTest(how=how):
                if self.proc.exists():
                    shutil.rmtree(self.proc)
                path = str(nested / "debug" / "deps" / "app")
                fake_process(self.proc, 10, cwd=str(nested) if how == "cwd" else "/",
                             exe=path if how == "exe" else "/usr/bin/true",
                             maps=f"7f00-7f10 r-xp 00000000 00:1f 42 {path}\n" if how == "maps" else "")
                uses = sweep.process_uses([str(self.hana), str(nested)], str(self.proc))
                self.assertEqual(set(uses), {str(nested)})

    base: Path = Path()
    proc: Path = Path()
    workspace: Path = Path()
    hana: Path = Path()
    other: Path = Path()

    @override
    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.proc = self.base / "proc"
        self.workspace = self.base / "hana"
        self.hana = self.workspace / "target"
        self.other = self.base / "other" / "target"
        for directory in (self.hana / "debug" / "deps", self.other, self.workspace / "crates" / "app"):
            directory.mkdir(parents=True)

    def uses(self) -> dict[str, str]:
        return {root: use.how for root, use in sweep.process_uses([str(self.hana), str(self.other)],
                                                                   str(self.proc)).items()}

    def test_an_exe_a_working_directory_or_a_mapped_file_under_a_target_is_a_use(self) -> None:
        library = self.hana / "debug" / "deps" / "libbevy_dylib-1234.so"
        fake_process(self.proc, 10, exe=str(self.hana / "debug" / "deps" / "hana-f4b6"))
        fake_process(self.proc, 11, cwd=str(self.other))
        self.assertEqual(self.uses(), {str(self.hana): f"runs {self.hana}/debug/deps/hana-f4b6",
                                       str(self.other): f"works in {self.other}"})
        for entry in self.proc.iterdir():
            shutil.rmtree(entry)
        fake_process(self.proc, 12, maps=f"7f00-7f10 r-xp 00000000 00:1f 42    {library}\n")
        self.assertEqual(self.uses(), {str(self.hana): f"maps {library}"})

    def test_a_stale_process_with_only_deleted_files_under_a_target_and_cwd_outside_is_not_a_use(self) -> None:
        deps = self.hana / "debug" / "deps"
        fake_process(self.proc, 10, exe=f"{deps}/cargo_berth-1234 (deleted)", cwd="/tmp/fixture (deleted)",
                     maps=f"5600-5610 r-xp 00000000 00:1f 42    {deps}/cargo_berth-1234 (deleted)\n"
                     + f"7f00-7f10 r-xp 00000000 00:1f 43    {deps}/libgit-5678.so (deleted)\n")
        self.assertEqual(self.uses(), {})

    def test_a_deleted_exe_counts_with_a_live_mapping_or_a_working_directory_inside(self) -> None:
        deps = self.hana / "debug" / "deps"
        library = deps / "libbevy_dylib-1234.so"
        fake_process(self.proc, 10, exe=f"{deps}/hana-f4b6 (deleted)",
                     maps=f"5600-5610 r-xp 00000000 00:1f 42    {deps}/hana-f4b6 (deleted)\n"
                     + f"7f00-7f10 r-xp 00000000 00:1f 43    {library}\n")
        fake_process(self.proc, 11, exe=f"{self.other}/debug/app (deleted)", cwd=f"{self.other}/debug")
        self.assertEqual(self.uses(), {str(self.hana): f"maps {library}",
                                       str(self.other): f"works in {self.other}/debug"})

    def test_a_sibling_whose_name_starts_with_the_target_is_not_a_use(self) -> None:
        fake_process(self.proc, 10, exe=f"{self.hana}-old/debug/hana", cwd=f"{self.hana}2",
                     maps=f"7f00-7f10 r-xp 00000000 00:1f 42    {self.hana}.bak/lib.so\n")
        self.assertEqual(self.uses(), {})

    def test_a_nextest_run_uses_its_workspace_target_between_test_binaries(self) -> None:
        fake_process(self.proc, 10, exe="/nix/store/x-cargo-nextest/bin/.cargo-nextest-wrapped",
                     cwd=str(self.workspace / "crates" / "app"),
                     argv=("/nix/store/x-cargo-nextest/bin/cargo-nextest", "nextest", "run"))
        self.assertEqual(self.uses(), {str(self.hana): f"runs cargo-nextest in {self.workspace / 'crates' / 'app'}"})

        python_project = self.base / "python"
        python_project.mkdir()
        cargo_home = self.base / "cargo-home"
        cargo_home.mkdir()
        _ = (cargo_home / "config.toml").write_text('[build]\nbuild-dir = "{workspace-root}/target"\n')
        environ_with_template = (f"CARGO_HOME={cargo_home}",)
        broken_workspace = self.base / "broken"
        broken_workspace.mkdir()
        _ = (broken_workspace / "Cargo.toml").write_text("[workspace\n")
        unreadable_workspace = self.base / "unreadable"
        unreadable_workspace.mkdir()
        (unreadable_workspace / "Cargo.toml").symlink_to(unreadable_workspace / "missing")
        fifo_cwd = self.workspace / "fifo"
        fifo_cwd.mkdir()

        cases = (
            (("bash", "/x/verify.sh", "build", "hana"), self.workspace / "crates" / "app", (), (self.hana,)),
            (("/x/verify.sh", "build", "hana"), self.workspace, (), (self.hana,)),
            (("bash", "-e", "/x/verify.sh", "test"), self.workspace, (), (self.hana,)),
            (("sh", "/x/verify.sh", "test"), self.workspace, (), (self.hana,)),
            (("zsh", "-f", "/x/verify.sh", "test"), self.workspace, (), (self.hana,)),
            (("dash", "/x/verify.sh", "test"), self.workspace, (), (self.hana,)),
            (("bash", "/x/other.sh"), self.workspace, (), ()),
            (("bash", "/x/verify.sh", "build"), self.workspace, (f"CARGO_TARGET_DIR={self.other}",), (self.other,)),
            (("bash", "/x/verify.sh", "build"), self.other.parent, (), (self.other,)),
            (("bash", "/x/verify.sh", "build"), python_project, environ_with_template, ()),
            (("bash", "/x/verify.sh", "build", "--manifest-path", "missing/Cargo.toml"),
             python_project, environ_with_template, (self.hana, self.other)),
            (("bash", "/x/verify.sh", "build"), broken_workspace, environ_with_template, (self.hana, self.other)),
            (("bash", "/x/verify.sh", "build"), unreadable_workspace, environ_with_template, (self.hana, self.other)),
            (("cargo-nextest", "nextest", "run"), python_project, environ_with_template, (self.hana, self.other)),
            (("cargo-nextest", "nextest", "run"), python_project, (f"CARGO_TARGET_DIR={self.other}",), (self.other,)),
            (("bash", "/x/verify.sh", "build"), fifo_cwd, environ_with_template, (self.hana,)),
        )
        for argv, cwd, environ, targets in cases:
            with self.subTest(argv=argv, cwd=cwd, environ=environ):
                if cwd == fifo_cwd:
                    if not hasattr(os, "mkfifo"):
                        self.skipTest("A FIFO requires os.mkfifo")
                    _ = (self.workspace / "Cargo.toml").write_text("[workspace]\n")
                    os.mkfifo(cwd / "Cargo.toml")
                shutil.rmtree(self.proc)
                fake_process(self.proc, 10, cwd=str(cwd), argv=argv, environ=environ)
                runner = "cargo-nextest" if argv[0] == "cargo-nextest" else "verify.sh"
                self.assertEqual(self.uses(), {str(target): f"runs {runner} in {cwd}" for target in targets})

    def test_a_nextest_run_uses_the_target_its_flag_or_environment_names(self) -> None:
        for argv, environ in ((("cargo", "nextest", "run", "--target-dir", str(self.other)), ()),
                              (("cargo", "nextest", "run", f"--target-dir={self.other}"), ()),
                              (("cargo-nextest", "nextest", "run"), (f"CARGO_TARGET_DIR={self.other}",))):
            with self.subTest(argv=argv, environ=environ):
                fake_process(self.proc, 10, exe="/usr/bin/cargo", cwd=str(self.workspace), argv=argv, environ=environ)
                self.assertEqual(self.uses(), {str(self.other): f"runs cargo-nextest in {self.workspace}"})
                shutil.rmtree(self.proc)

    def test_verify_keeps_all_outputs_when_a_template_needs_a_missing_manifest(self) -> None:
        cargo_home = self.base / "cargo-home"
        cargo_home.mkdir()
        _ = (cargo_home / "config.toml").write_text('[build]\nbuild-dir = "{workspace-root}/build"\n')
        argv = ("bash", "/x/verify.sh", "test", "--manifest-path", "missing/Cargo.toml")
        environment = (f"CARGO_HOME={cargo_home}",)
        reason = f"runs verify.sh in {self.workspace}"

        fake_process(self.proc, 10, cwd=str(self.workspace), argv=argv, environ=environment)
        self.assertEqual(self.uses(), {str(self.hana): reason, str(self.other): reason})

        shutil.rmtree(self.proc)
        fake_process(self.proc, 10, cwd=str(self.workspace), argv=argv,
                     environ=(*environment, f"CARGO_TARGET_DIR={self.other}"))
        self.assertEqual(self.uses(), {str(self.hana): reason, str(self.other): reason})

    def test_nextest_shared_reader_keeps_legacy_override_and_invalid_config_behavior(self) -> None:
        config = self.workspace / ".cargo"
        config.mkdir()
        legacy = config / "config"
        _ = legacy.write_text('[build]\ntarget-dir = ' + json.dumps(str(self.other)) + '\n')
        _ = (config / "config.toml").write_text('[build]\ntarget-dir = ' + json.dumps(str(self.hana)) + '\n')
        cases = (
            (["cargo", "nextest", "run"], self.other),
            (["cargo", "nextest", "run", "--config", 'build.target-dir=' + json.dumps(str(self.hana))], self.hana),
            (["cargo", "nextest", "run", "--config", 'build.target-dir=' + json.dumps(str(self.hana)),
              "--target-dir", str(self.other)], self.other),
        )
        for argv, folder in cases:
            with self.subTest(argv=argv):
                fake_process(self.proc, 10, exe="/usr/bin/cargo", cwd=str(self.workspace), argv=tuple(argv))
                with mock.patch.object(finished_output, "cargo_folder_settings", wraps=cargo_target_config.cargo_folder_settings) as reader:
                    self.assertEqual(self.uses(), {str(folder): f"runs cargo-nextest in {self.workspace}"})
                    self.assertEqual(reader.call_count, 1)
                shutil.rmtree(self.proc)
        _ = legacy.write_text('[build\n')
        fake_process(self.proc, 10, exe="/usr/bin/cargo", cwd=str(self.workspace), argv=("cargo", "nextest", "run"))
        with mock.patch.object(finished_output, "cargo_folder_settings", wraps=cargo_target_config.cargo_folder_settings) as reader:
            self.assertEqual(self.uses(), {str(self.hana): f"runs cargo-nextest in {self.workspace}"})
            self.assertEqual(reader.call_count, 1)

    def test_without_proc_nothing_is_in_use(self) -> None:
        self.assertEqual(self.uses(), {})


class ReclamationTests(SweepCase):
    def guard(self, root: Path, *, repo: str = "repo") -> removal_guard.RemovalGuard:
        self.declare_output_root(root)
        return removal_guard.read(build_top=root, mount_reader=lambda: (Path("/"), root),
                                  names=removal_guard.KnownNames(frozenset({repo}), frozenset({"unit"})))

    def candidate(self, name: str, mtime: float) -> Path:
        folder = self.output_root / "repo" / "unit" / name
        _ = write(folder / "output")
        os.utime(folder, (mtime, mtime))
        return folder

    def approve(self, plan: removal_guard.RemovalList, guard: removal_guard.RemovalGuard) -> str:
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            return self.apply_review(plan, guard)

    def test_sweep_lists_claude_output_under_the_build_layout(self) -> None:
        legacy = self.output_root / "cargo"
        legacy.mkdir()
        repo = self.output_root / "claude"
        candidate = repo / "unit" / "gone"
        _ = write(candidate / "output")
        guard = self.guard(self.output_root, repo="claude")
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        printed = io.StringIO()
        with mock.patch.object(sweep, "form_folder_use", return_value=""), redirect_stdout(printed):
            sweep.assess_form_folders(guard, plan)
        self.assertIn(f"review {legacy}: legacy build folder", printed.getvalue())
        self.assertNotIn(f"review {repo}: legacy build folder", printed.getvalue())
        self.assertEqual(list(plan.rows), [legacy, candidate])

    def test_review_orders_whole_folders_by_last_use(self) -> None:
        now = time.time()
        newer = self.candidate("newer", now - DAY)
        older = self.candidate("older", now - 2 * DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan)
        self.assertEqual(list(plan.rows), [older, newer])
        self.assertTrue((older / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())
        write_stamp = sweep.record_target_deletes
        stamped: list[str] = []

        def stamp_after_removal(paths: Sequence[str], **_kwargs: object) -> None:
            for path in paths:
                self.assertFalse(Path(path).exists())
            stamped.extend(paths)
            write_stamp(paths, known_targets=paths)

        with mock.patch.object(sweep, "record_target_deletes", side_effect=stamp_after_removal):
            text = self.approve(plan, guard)
        self.assertEqual(text.splitlines(), [f"removed {str(older)!r}", f"removed {str(newer)!r}"])
        self.assertEqual(stamped, [str(older), str(newer)])
        self.assertEqual(set(sweep.read_target_deletes(sweep.target_deletes_path(), time.time())),
                         {str(older), str(newer)})
        self.assertFalse(older.exists())
        self.assertFalse(newer.exists())

    def test_an_approved_linux_list_removes_an_eligible_output(self) -> None:
        folder = self.candidate("eligible", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan)
        self.assertEqual(list(plan.rows), [folder])
        self.assertTrue((folder / "output").is_file())
        self.assertEqual(self.approve(plan, guard).splitlines(), [f"removed {str(folder)!r}"])
        self.assertFalse(folder.exists())

    def test_directory_swapped_for_symlink_is_not_followed_or_credited(self) -> None:
        root = self.candidate("candidate", time.time() - DAY)
        outside = write(self.build_home / "outside" / "keep")
        saved = self.output_root / "saved"
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan)
        self.assertEqual(list(plan.rows), [root])

        _ = root.rename(saved)
        root.symlink_to(outside.parent, target_is_directory=True)
        text = self.approve(plan, guard)
        self.assertIn(f"kept {str(root)!r}", text)
        self.assertTrue(outside.is_file())
        self.assertTrue((saved / "output").is_file())
        self.assertTrue(root.is_symlink())
        self.assertFalse(sweep.sweep_removals_path().exists())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_natedev_build_folder_configuration_error_keeps_its_cause(self) -> None:
        _ = self.candidate("candidate", time.time() - DAY)
        guard = self.guard(self.output_root)
        _ = write_config_fixture(conf.path("lint"), "sweep_max_tree_depth=invalid\n")
        with mock.patch.object(removal_guard, "read", return_value=guard):
            with self.assertRaisesRegex(conf.Unusable, "sweep_max_tree_depth"):
                _ = sweep.main(["--floor-only", "--host", "natedev"])

    def test_floor_alert_reuses_a_visible_list_after_a_directory_sync_error(self) -> None:
        first = self.candidate("first", time.time() - DAY)
        second = self.candidate("second", time.time() - DAY)
        folder = self.build_home / removal_guard.LIST_DIRECTORY

        with (self.capture_review(),
              mock.patch.object(sweep, "send_holder_message", return_value=DELIVERED_NATEDEV_ALERT) as send):
            _ = self.review.add_manual(removal_guard.Tool.BUILD, first, first, 1, "disk floor review")
            with mock.patch.object(atomic_file, "sync_folder", side_effect=OSError("directory sync failed")):
                with self.assertRaises(atomic_file.AtomicDurabilityUnconfirmed):
                    _ = sweep.send_floor_alert("Review build output.")
            send.assert_not_called()
            [visible] = folder.glob("*.jsonl")
            self.assertEqual(removal_guard.ListedEntry.parse(visible.read_text()).path, first)

            _ = self.review.add_manual(removal_guard.Tool.BUILD, second, second, 1, "disk floor review")
            self.assertIs(sweep.send_floor_alert("Review build output."), DELIVERED_NATEDEV_ALERT)
            message = cast(str, send.call_args.args[1])
            self.assertIn(f"Removal list: {visible}", message)
            with redirect_stdout(io.StringIO()) as report:
                self.review.report()
            self.assertEqual(report.getvalue().splitlines(), [f"removal list: {visible}"])
            self.assertEqual(list(folder.glob("*.jsonl")), [visible])
            self.assertEqual([removal_guard.ListedEntry.parse(line).path for line in visible.read_text().splitlines()],
                             [first, second])

    def test_publishing_removes_only_abandoned_removal_list_staging(self) -> None:
        folder = self.build_home / removal_guard.LIST_DIRECTORY
        folder.mkdir(parents=True)
        with subprocess.Popen([sys.executable, "-c", "pass"]) as writer:
            _ = writer.wait(timeout=TEST_HANG_GUARD_SECS)
        abandoned = folder / f".sweep-{'a' * 32}.jsonl.{writer.pid}.dead.tmp"
        active = folder / f".sweep-{'b' * 32}.jsonl.{os.getpid()}.active.tmp"
        unrelated = folder / f".unrelated.jsonl.{writer.pid}.other.tmp"
        for path in (abandoned, active, unrelated):
            _ = path.write_text("staged output")
        target = self.candidate("review", time.time() - DAY)
        _ = self.review.add_manual(removal_guard.Tool.BUILD, target, target, 1, "disk floor review")

        remove = Path.unlink
        denied = {abandoned}

        def deny_unlink(path: Path, missing_ok: bool = False) -> None:
            if path in denied:
                raise PermissionError(errno.EACCES, "fixture denies unlink", str(path))
            remove(path, missing_ok=missing_ok)

        errors = io.StringIO()
        with mock.patch.object(Path, "unlink", deny_unlink), redirect_stderr(errors):
            first_list = self.review.publish()
        self.assertEqual(removal_guard.ListedEntry.parse(first_list.read_text()).path, target)
        self.assertEqual(abandoned.read_text(), "staged output")
        self.assertIn(str(abandoned), errors.getvalue())
        self.assertIn("fixture denies unlink", errors.getvalue())

        same_destination = folder / f".{first_list.name}.{writer.pid}.dead.tmp"
        _ = same_destination.write_text("staged output")
        second_target = self.candidate("second review", time.time() - DAY)
        _ = self.review.add_manual(removal_guard.Tool.BUILD, second_target, second_target, 1, "disk floor review")
        denied = {same_destination}
        errors = io.StringIO()
        with mock.patch.object(Path, "unlink", deny_unlink), redirect_stderr(errors):
            self.assertEqual(self.review.publish(), first_list)
        self.assertEqual([removal_guard.ListedEntry.parse(line).path for line in first_list.read_text().splitlines()],
                         [target, second_target])
        self.assertEqual(same_destination.read_text(), "staged output")
        self.assertIn(str(same_destination), errors.getvalue())
        self.assertIn("fixture denies unlink", errors.getvalue())

        self.assertFalse(abandoned.exists())
        self.assertEqual(active.read_text(), "staged output")
        self.assertEqual(unrelated.read_text(), "staged output")

    def test_approval_refuses_a_link_to_another_build_form(self) -> None:
        folder = self.candidate("original", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with guard.check(folder) as checked:
            stamp = removal_guard.fingerprint(folder, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)

        link = folder.with_name("alias")
        link.symlink_to(folder, target_is_directory=True)
        self.assertEqual(guard.matching_form(link.relative_to(guard.root).parts), removal_guard.Form.SHORT)
        plan.rows[link] = replace(plan.rows.pop(folder), path=link, anchor=link)
        self.assertEqual(self.approve(plan, guard).splitlines(), [
            f"kept {str(link)!r}: cannot verify the path: the requested path has a link or alias",
        ])
        self.assertTrue(link.is_symlink())
        self.assertTrue((folder / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_approval_refuses_a_device_mismatch_without_a_mount_change(self) -> None:
        folder = self.candidate("different-device", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with guard.check(folder) as checked:
            device = checked.root_identity[0]
            stamp = removal_guard.fingerprint(folder, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)

        folder_info = folder.stat()
        fstat = os.fstat

        def fstat_with_different_device(descriptor: int) -> os.stat_result:
            info = fstat(descriptor)
            if os.path.samestat(info, folder_info):
                return os.stat_result((info.st_mode, info.st_ino, device + 1, *info[3:]))
            return info

        guest = self.output_root.parent
        info = guest.stat()
        with (build_folders.verified_guest_removal_root(guest, (info.st_dev, info.st_ino)),
              mock.patch.object(os, "fstat", side_effect=fstat_with_different_device)):
            self.assertEqual(self.approve(plan, guard).splitlines(), [
                f"kept {str(folder)!r}: mount between the build root and the path, at the path, or below it: {folder}",
            ])
        self.assertTrue((folder / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_approval_refuses_a_device_change_below_the_path_in_the_guest_root(self) -> None:
        folder = self.candidate("different-device", time.time() - DAY)
        child = folder / "child"
        child.mkdir()
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with guard.check(folder) as checked:
            device = checked.root_identity[0]
            stamp = removal_guard.fingerprint(folder, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)

        child_info = child.stat()
        read_stat = os.stat
        with ExitStack() as checks:
            def stat_with_different_device(path: int | str | bytes | os.PathLike[str] | os.PathLike[bytes], *,
                                           dir_fd: int | None = None, follow_symlinks: bool = True) -> os.stat_result:
                info = read_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
                if os.path.samestat(info, child_info):
                    return os.stat_result((info.st_mode, info.st_ino, device + 1, *info[3:]), {
                        name: cast(int, getattr(info, name))
                        for name in ("st_atime_ns", "st_mtime_ns", "st_ctime_ns", "st_blocks", "st_blksize")})
                return info

            def change_device_after_checks(_path: Path, _guard: removal_guard.RemovalGuard) -> str:
                _ = checks.enter_context(mock.patch.object(os, "stat", side_effect=stat_with_different_device))
                return ""

            guest = self.output_root.parent
            info = guest.stat()
            with (build_folders.verified_guest_removal_root(guest, (info.st_dev, info.st_ino)),
                  mock.patch.object(sweep, "form_folder_use", side_effect=change_device_after_checks)):
                self.assertEqual(self.apply_review(plan, guard).splitlines(), [
                    f"kept {str(folder)!r}: mount between the build root and the path, at the path, or below it: {child}",
                ])
        self.assertTrue((folder / "output").is_file())
        self.assertTrue(child.is_dir())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_approval_refuses_a_link_at_the_configured_build_root(self) -> None:
        folder = self.candidate("short", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with guard.check(folder) as checked:
            stamp = removal_guard.fingerprint(folder, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)
        path = plan.publish()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        saved = self.output_root.with_name("saved-output")
        _ = self.output_root.rename(saved)
        self.output_root.symlink_to(saved, target_is_directory=True)

        read_guard = removal_guard.read

        def read_linked_root() -> removal_guard.RemovalGuard:
            return read_guard(build_top=self.output_root, names=guard.names,
                              mount_reader=lambda: (Path("/"), self.output_root))

        with self.assertRaises(removal_guard.Refused) as refusal:
            _ = read_linked_root()
        self.assertIs(refusal.exception.reason, removal_guard.RefusalReason.INVALID_ROOT)
        with (mock.patch.object(removal_guard, "read", side_effect=read_linked_root),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(removal_guard.remove_list(path, digest), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            f"kept {str(folder)!r}: {removal_guard.RefusalReason.INVALID_ROOT.value}: {self.output_root}",
        ])
        self.assertTrue(self.output_root.is_symlink())
        self.assertTrue((saved / folder.relative_to(self.output_root) / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_build_output_outside_declared_form_keeps_fixture_home(self) -> None:
        target = self.build_home / "top-level"
        generated = write(target / "unit" / "data")
        note = write(self.build_home / "notes")
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        _ = plan.add_manual(removal_guard.Tool.BUILD, target, target, 1, "legacy output")
        text = self.approve(plan, guard)
        self.assertIn(removal_guard.RefusalReason.OUTSIDE_ROOT.value, text)
        self.assertTrue(generated.is_file())
        self.assertTrue(note.is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_approved_removal_checks_a_rustdoc_lock_again(self) -> None:
        folder = self.candidate("doc", time.time() - DAY)
        lock = write(folder / "doc" / sweep.DOC_LOCK_NAME, 0)
        index = write(folder / "doc" / "search.index" / "index")
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan)
        self.assertEqual(list(plan.rows), [folder])
        self.assertTrue(index.exists())
        with lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            output = self.approve(plan, guard)
            self.assertIn("the rustdoc lock is held or missing", output)
            self.assertTrue(index.exists())
        output = self.approve(plan, guard)
        self.assertIn(f"removed {str(folder)!r}", output)
        self.assertFalse(folder.exists())

    def test_dry_run_and_approval_keep_a_target_named_by_nextest(self) -> None:
        self.assert_dry_run_and_approval_keep_nextest_target(nested=False)

    def test_dry_run_and_approval_keep_a_folder_containing_a_nextest_target(self) -> None:
        self.assert_dry_run_and_approval_keep_nextest_target(nested=True)

    def assert_dry_run_and_approval_keep_nextest_target(self, *, nested: bool) -> None:
        folder = self.candidate("busy", time.time() - DAY)
        target = folder / "child" if nested else folder
        target.mkdir(exist_ok=True)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan, target=folder)
        self.assertEqual(list(plan.rows), [folder])

        workspace = self.build_home / "workspace"
        workspace.mkdir()
        _ = (workspace / "Cargo.toml").write_text('[package]\nname="fixture"\nversion="0.1.0"\n')
        proc = self.build_home / "proc"
        fake_process(proc, 42, exe=str(self.build_home / "bin/cargo"), cwd=str(workspace),
                     argv=("cargo", "nextest", "run", "--target-dir", str(target)),
                     environ=(f"CARGO_HOME={self.build_home / 'cargo-home'}",))
        process_uses = sweep.process_uses
        publish_queue_view(store.root())

        def fixture_uses(targets: Sequence[str], _proc: str = sweep.PROC_DIR) -> dict[str, sweep.TargetUse]:
            return process_uses(targets, str(proc))

        preview = io.StringIO()
        with (mock.patch.object(sweep, "sys", mock.Mock(wraps=sys, platform="linux")),
              mock.patch.object(tmp_sweep, "process_paths", return_value=tmp_sweep.ProcessUsesKnown([])),
              mock.patch.object(sweep, "build_hold_targets", return_value={}),
              mock.patch.object(sweep, "process_uses", side_effect=fixture_uses)):
            with (mock.patch.object(removal_guard, "read", return_value=guard),
                  redirect_stdout(preview)):
                self.assertEqual(sweep.main(["--dry-run", "--target-dir", str(folder)]), 0)
            output = self.apply_review(plan, guard)
        kept = f"kept {str(folder)!r}: pid 42 runs cargo-nextest in {workspace}"
        self.assertIn(kept, preview.getvalue().splitlines())
        self.assertNotIn(f"would remove {folder}:", preview.getvalue())
        self.assertIn(kept, output.splitlines())
        self.assertTrue((folder / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    @contextmanager
    def mac_process_fixture(self, result: subprocess.CompletedProcess[str] | subprocess.CalledProcessError
                            ) -> Generator[mock.Mock]:
        with (mock.patch.object(sweep, "sys", mock.Mock(wraps=sys, platform="darwin")),
              mock.patch.object(tmp_sweep, "live_entry_use", return_value=""),
              mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
              mock.patch.object(subprocess, "run") as ps):
            if isinstance(result, subprocess.CalledProcessError):
                ps.side_effect = result
            else:
                ps.return_value = result
            yield ps

    def test_mac_sweep_ignores_its_own_target_argument_and_its_parent_chain(self) -> None:
        folder = self.candidate("short", time.time() - DAY)
        guard = self.guard(self.output_root)
        caller = f"sweep.py --target-dir {folder}"
        processes = f"40 41 {caller}\n41 42 sh -c {caller}\n42 1 wrapper {folder}\n1 0 launchd\n"
        result = subprocess.CompletedProcess(sweep.MAC_BUILD_PS, 0, processes, "")
        with (self.mac_process_fixture(result),
              mock.patch.object(os, "getpid", return_value=40),
              mock.patch.object(removal_guard, "read", return_value=guard),
              mock.patch.object(sweep, "sweep_workspace", return_value=0),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(sweep.main(["--dry-run", "--target-dir", str(folder)]), 0)
        self.assertIn(f"would remove {folder}:", output.getvalue())
        self.assertNotIn(f"kept {str(folder)!r}:", output.getvalue())
        self.assertTrue((folder / "output").is_file())

    def test_mac_approval_ignores_a_list_in_a_sibling_with_the_same_prefix(self) -> None:
        folder = self.candidate("short", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with guard.check(folder) as checked:
            stamp = removal_guard.fingerprint(folder, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)
        review = folder.with_name("short-review")
        review.mkdir()
        path = plan.publish().rename(review / "list.jsonl")
        data = path.read_bytes()
        processes = f"42 1 editor {path}\n1 0 launchd\n"
        result = subprocess.CompletedProcess(sweep.MAC_BUILD_PS, 0, processes, "")
        with (self.mac_process_fixture(result),
              mock.patch.object(removal_guard, "read", return_value=guard),
              mock.patch.object(os, "getpid", return_value=40),
              mock.patch.object(os, "getppid", return_value=41),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(removal_guard.remove_list(path, hashlib.sha256(data).hexdigest()), 0)
        self.assertEqual(output.getvalue().splitlines(), [f"removed {str(folder)!r}"])
        self.assertFalse(folder.exists())
        self.assertEqual(path.read_bytes(), data)

    def test_mac_relative_target_with_an_unknown_working_folder_keeps_the_folder(self) -> None:
        folder = self.candidate("short", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with guard.check(folder) as checked:
            stamp = removal_guard.fingerprint(folder, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)
        expected = f"kept {str(folder)!r}: Mac process 42 names a relative target with an unknown working folder"
        for argument in ("--target-dir ./target", "--target-dir=../target"):
            processes = f"42 1 /Users/test/Tool Bin/cargo-nextest run {argument}\n1 0 launchd\n"
            result = subprocess.CompletedProcess(sweep.MAC_BUILD_PS, 0, processes, "")
            with (self.subTest(argument=argument), self.mac_process_fixture(result),
                  mock.patch.object(os, "getpid", return_value=40),
                  mock.patch.object(os, "getppid", return_value=41)):
                with redirect_stdout(io.StringIO()) as preview:
                    sweep.assess_form_folders(guard, removal_guard.ListMode.PRINT_ONLY, target=folder)
                self.assertEqual(preview.getvalue().splitlines(), [expected])
                self.assertEqual(self.apply_review(plan, guard).splitlines(), [expected])
                self.assertTrue((folder / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_mac_approval_keeps_a_named_target_or_unreadable_process_list(self) -> None:
        folder = self.candidate("busy", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan, target=folder)
        self.assertEqual(list(plan.rows), [folder])

        command = sweep.MAC_BUILD_PS
        named = "pid 42 names this folder in its arguments"
        cases = (
            (subprocess.CompletedProcess(command, 0, f"  42 1 cargo nextest run --target-dir={folder}\n", ""), named),
            (subprocess.CompletedProcess(command, 0,
                                         f"  42 1 cargo-nextest nextest run --target-dir {folder.with_name('BUSY')}\n", ""),
             named),
            (subprocess.CompletedProcess(command, 0,
                                         f"  42 1 /Users/test/Tool Bin/cargo-nextest run --target-dir {folder / 'child'}\n",
                                         ""), named),
            (subprocess.CompletedProcess(command, 0, f"  42 1 /bin/tool {folder} --flag\n", ""), named),
            (subprocess.CompletedProcess(command, 0, f"  42 1 /bin/tool {folder / 'child'}\n", ""), named),
            (subprocess.CompletedProcess(command, 0, "not a process row\n", ""),
             "invalid Mac process list from ps"),
            (subprocess.CalledProcessError(1, command), "cannot read the Mac process list"),
        )
        for result, reason in cases:
            with (self.subTest(reason=reason), self.mac_process_fixture(result) as ps,
                  mock.patch.object(os, "getpid", return_value=40),
                  mock.patch.object(os, "getppid", return_value=41)):
                output = self.apply_review(plan, guard)
                ps.assert_called_once_with(("ps", "-axww", "-o", "pid=,ppid=,args="), capture_output=True,
                                           text=True, check=True, timeout=sweep.MAC_BUILD_PS_TIMEOUT)
                self.assertEqual(len(output.splitlines()), 1)
                self.assertIn(f"kept {str(folder)!r}: {reason}", output)
                self.assertTrue((folder / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_mac_assessment_and_approval_keep_a_noncanonical_absolute_target(self) -> None:
        folder = self.candidate("short", time.time() - DAY)
        (folder.parent / "x").mkdir()
        alias = self.build_home / "alias"
        alias.symlink_to(folder, target_is_directory=True)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with guard.check(folder) as checked:
            stamp = removal_guard.fingerprint(folder, checked)
            _ = plan.add_checked(checked, 0, "idle build folder", stamp)

        expected = f"kept {str(folder)!r}: pid 42 names this folder in its arguments"
        for argument in (f"--target-dir={folder.parent}/./short",
                         f"--target-dir {folder.parent}/x/../short", f"--output={alias / 'output'}"):
            processes = f"42 1 cargo-nextest run {argument}\n1 0 launchd\n"
            result = subprocess.CompletedProcess(sweep.MAC_BUILD_PS, 0, processes, "")
            with (self.subTest(argument=argument), self.mac_process_fixture(result),
                  mock.patch.object(os, "getpid", return_value=40),
                  mock.patch.object(os, "getppid", return_value=41)):
                with redirect_stdout(io.StringIO()) as preview:
                    sweep.assess_form_folders(guard, removal_guard.ListMode.PRINT_ONLY, target=folder)
                self.assertEqual(preview.getvalue().splitlines(), [expected])
                self.assertEqual(self.apply_review(plan, guard).splitlines(), [expected])
                self.assertTrue((folder / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_fifo_cargo_lock_keeps_the_approved_folder_without_opening_the_fifo(self) -> None:
        folder = self.candidate("fifo", time.time() - DAY)
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan, target=folder)
        self.assertEqual(list(plan.rows), [folder])
        lock = folder / ".cargo-lock"
        os.mkfifo(lock)
        open_path = os.open

        def refuse_fifo(path: str | bytes | Path, flags: int, mode: int = 0o777,
                        *, dir_fd: int | None = None) -> int:
            if Path(os.fsdecode(path)).name == lock.name:
                self.fail("the lock reader opened a FIFO")
            return open_path(path, flags, mode, dir_fd=dir_fd)

        with mock.patch.object(os, "open", side_effect=refuse_fifo):
            output = self.approve(plan, guard)
        self.assertIn(f"kept {str(folder)!r}: the Cargo lock is busy: {lock}", output)
        self.assertTrue((folder / "output").is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_approved_partial_removal_records_only_last_link_bytes(self) -> None:
        folder = self.candidate("partial", time.time() - DAY)
        payload = folder / "output"
        retained = self.build_home / "retained"
        os.link(payload, retained)
        unique = write(folder / "unique")
        expected = unique.stat().st_blocks * 512
        guard = self.guard(self.output_root)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with mock.patch.object(sweep, "form_folder_use", return_value=""):
            sweep.assess_form_folders(guard, plan)
        self.assertEqual(list(plan.rows), [folder])
        self.assertTrue(payload.samefile(retained))
        self.assertEqual(self.trim_rows(), [])
        rmdir = os.rmdir
        root = folder.stat()

        def refuse_root(name: str, *, dir_fd: int | None = None) -> None:
            if dir_fd is not None and os.path.samestat(root, os.stat(name, dir_fd=dir_fd, follow_symlinks=False)):
                raise PermissionError("fixture refuses the final directory removal")
            rmdir(name, dir_fd=dir_fd)

        with mock.patch.object(os, "rmdir", side_effect=refuse_root):
            output = self.approve(plan, guard)
        self.assertIn(f"kept {str(folder)!r}", output)
        self.assertTrue(folder.exists())
        self.assertFalse(payload.exists())
        self.assertTrue(retained.is_file())
        self.assertFalse(sweep.target_deletes_path().exists())
        [row] = self.trim_rows()
        self.assertEqual((row["bytes_freed"], row["extent"]), (expected, "partial"))

    def exercise(self, caller: str, case: str) -> None:
        base = self.output_fixture()
        roots = [base / name / "target" for name in ("oldest", "next", "newest")]
        trees = [root / "debug" for root in roots]
        outputs = [write(tree / "output") for tree in trees]
        if case == "earlier link":
            outputs[1].unlink()
            os.link(outputs[0], outputs[1])
        now = time.time()
        groups = [sweep.Group("unit", str(tree), [str(output)], last_used=now - (3 - index) * DAY)
                  for index, (tree, output) in enumerate(zip(trees, outputs))]
        if case == "partial removal":
            extra = write(trees[0] / "extra")
            groups[0].entries.append(str(extra))
        scan = sweep.Scan(groups=groups)
        owners = {entry: group for group in groups for entry in group.entries}
        for tree in trees:
            (tree / sweep.FINGERPRINT_DIR).mkdir()
        for root in roots:
            sweep.walk(str(root), None, owners, scan)
        blocks = outputs[0].stat().st_blocks * 512
        total = sum(scan.blocks.values())
        if case in ("outside link", "dry run"):
            os.link(outputs[0], base / "outside-target")
        def order(group: sweep.Group) -> tuple[float, ...]:
            return (group.last_used,)
        with (self.capture_review(case == "dry run"), mock.patch.object(os, "unlink") as unlinks,
              mock.patch.object(sweep, "build_hold_targets", return_value={}),
              mock.patch.object(sweep, "process_uses", return_value={}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            if caller == "budget":
                left, failures, taken = sweep.shrink(scan, total, total - blocks // 2,
                                                   case == "dry run", order, roots=tuple(map(str, roots)))
            else:
                left, failures, taken = sweep.shrink_floor(
                    scan, total, total - blocks // 2, case == "dry run",
                    {str(tree): str(root) for tree, root in zip(trees, roots)},
                    {str(root): [str(tree)] for root, tree in zip(roots, trees)}, {}, order, now,
                    sweep.TargetOwnerIndex([str(root) for root in roots]))
        self.assertEqual((left, failures), (total, 0))
        unlinks.assert_not_called()
        self.assertEqual(taken, [(group, 0) for group in groups])
        self.assert_manual_review(*([] if case == "dry run" else roots))
        self.assertTrue(all(output.exists() for output in outputs))
        if case in ("outside link", "dry run"):
            self.assertTrue(outputs[0].samefile(base / "outside-target"))
        elif case == "earlier link":
            self.assertTrue(outputs[0].samefile(outputs[1]))
        elif case == "partial removal":
            self.assertTrue((trees[0] / "extra").exists())

    def test_link_added_outside_target_after_scan_does_not_cover_shortfall(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                self.exercise(caller, "outside link")

    def test_earlier_unlink_in_same_pass_allows_last_link_to_free_blocks(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                self.exercise(caller, "earlier link")

    def test_failed_unlink_does_not_cover_shortfall(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                self.exercise(caller, "failed removal")

    def test_dry_run_uses_scan_estimate_without_unlinking_or_recording(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                self.exercise(caller, "dry run")

    def test_partial_removal_credits_only_successful_unlinks(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                self.exercise(caller, "partial removal")


def cut_stamp(seconds: float) -> str:
    return store.utc_iso(sweep.TARGET_OVERRIDE_RECORDER_CUT.timestamp() + seconds)


FLOOR_TEST_SETTINGS = (
    "sweep_cold_crates=50\nsweep_measurement_paths=3\nsweep_alert_interval_seconds=3600\n"
    + "sweep_delete_stamp_grace_seconds=2\n"
    + "sweep_unexplained_fall_bytes=10737418240\nsweep_growth_window_seconds=1800\n"
)


class FloorTests(SweepCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(conf.path("lint"),
            FLOOR_TEST_SETTINGS + "sweep_floor_roots=~/rust ~/.local/state ~/.cache /tmp\n")

    def test_missing_disk_floor_duty_names_the_duty_for_the_console_owner(self) -> None:
        owner = replace(FLOOR_HOLDER, duties=())
        _ = write_config_fixture(conf.path("console"), f"owner.default={owner.id}\n")
        with (mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))),
              mock.patch.object(sweep, "send_holder_message", return_value=DELIVERED_NATEDEV_ALERT) as send):
            self.assertEqual(sweep.send_floor_alert("Disk notice."), DELIVERED_NATEDEV_ALERT)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], f"staff:{owner.id}")
        self.assertTrue(cast(str, send.call_args.args[1]).startswith("No staff row holds disk-floor-alerts;"))

    def root_row(self, workspace: str | Path, target: str | Path, build: str | Path, *,
                 cwd: str | Path = "", step: str = "build", call_id: str = "attempt", host: str = "",
                 argv: Sequence[str] = (), target_folder: str | Path = "", started_at: str | None = None) -> None:
        record_root_attempt(build_index.index_path(), str(workspace), str(target), str(build),
                            cwd=str(cwd), step=step, call_id=call_id, host=host or store.host_name(),
                            argv=argv, target_folder=str(target_folder), started_at=started_at)

    def override_outputs(self, started_at: str | None) -> tuple[Path, Path, sweep.CargoOutputIndex]:
        base = self.base()
        tree, payload = cargo_target(base, "workspace", APP, time.time() - DAY)
        target = tree.parent
        self.root_row(tree.parent.parent, target, target, argv=["cargo", "build", "--target-dir", str(target)],
                      target_folder=target, started_at=started_at)
        _, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        return tree, payload, outputs

    def test_matching_override_outputs_supply_evidence_only_after_the_recorder_cut(self) -> None:
        for offset in (-1, 0, 1):
            with self.subTest(offset=offset):
                tree, _, outputs = self.override_outputs(cut_stamp(offset))
                target = tree.parent
                expected = (CargoOutputRoots(tree.parent.parent, target, target),) if offset > 0 else ()
                self.assertEqual(outputs.workspaces, expected)
                self.assertEqual(outputs.no_recorded_evidence,
                                 () if offset > 0 else (sweep.NoRecordedEvidence(str(target)),))

    def test_mismatched_target_folders_supply_no_evidence_on_either_side_of_the_cut(self) -> None:
        for offset in (-1, 1):
            with self.subTest(offset=offset):
                base = self.base()
                tree, _ = cargo_target(base, "workspace", APP, time.time() - DAY)
                actual, _ = cargo_target(base, "actual", DEMO, time.time() - DAY)
                self.root_row(tree.parent.parent, tree.parent, tree.parent,
                              argv=["cargo", "build", "--target-dir", str(actual.parent)],
                              target_folder=actual.parent, started_at=cut_stamp(offset))
                _, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
                self.assertEqual(outputs.workspaces, ())
                self.assertCountEqual(outputs.no_recorded_evidence,
                                      (sweep.NoRecordedEvidence(str(tree.parent)),
                                       sweep.NoRecordedEvidence(str(actual.parent))))

    def test_override_outputs_with_an_unknown_start_remain_protected(self) -> None:
        for stamp in (None, "", "not-a-time"):
            with self.subTest(started_at=stamp):
                tree, _, outputs = self.override_outputs(stamp)
                self.assertEqual(outputs.workspaces, ())
                self.assertEqual(outputs.no_recorded_evidence, (sweep.NoRecordedEvidence(str(tree.parent)),))

    def test_override_started_before_the_cut_stays_protected_when_published_after_it(self) -> None:
        tree, _, _ = self.override_outputs(cut_stamp(-1))
        with closing(sqlite3.connect(build_index.index_path())) as connection, connection:
            _ = connection.execute("UPDATE steps SET ended_at = ?", (cut_stamp(3600),))
        _, outputs = sweep.discover_cargo_outputs([str(tree.parent.parent.parent)], lint_settings=conf.read("lint"))
        self.assertEqual(outputs.workspaces, ())
        self.assertEqual(outputs.no_recorded_evidence, (sweep.NoRecordedEvidence(str(tree.parent)),))

    def test_recorded_outputs_use_the_cwd_when_the_worktree_is_unknown(self) -> None:
        base = self.base()
        workspace, member = base / "workspace", base / "workspace" / "member"
        fallback = base / "fallback"
        target, build, other = base / "target", base / "build", base / "other-target"
        for path in (target, build, other):
            path.mkdir()
        self.root_row(workspace, target, build, cwd=member)
        self.root_row("unknown", other, other, cwd=fallback)
        _, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        self.assertCountEqual(outputs.workspaces, (
            CargoOutputRoots(workspace, target, build), CargoOutputRoots(fallback, other, other),
        ))

    def scratch_task(self, base: Path, name: str) -> CargoOutputRoots:
        """A scratch task checkout whose Cargo build folder is outside the scratch root."""
        workspace = base / "scratch" / name
        workspace.mkdir(parents=True)
        _ = (workspace / "Cargo.toml").write_text("[package]\n")
        tree, _ = cargo_target(base / "cargo", name, APP, time.time() - DAY)
        return CargoOutputRoots(workspace, workspace / "target", tree.parent)

    def test_an_unrecorded_scratch_checkout_maps_through_one_cargo_read(self) -> None:
        base = self.base()
        task = self.scratch_task(base, "task")
        member = task.workspace_root / "member"
        member.mkdir()
        _ = (member / "Cargo.toml").write_text("[package]\n")
        with (mock.patch.dict(os.environ, {copy_record.ROOT_ENV: str(base / "scratch")}),
              mock.patch.object(sweep, "read_cargo_output_roots", return_value=task) as read):
            roots, outputs = sweep.discover_cargo_outputs([str(base / "scratch"), str(base / "cargo")],
                                                          lint_settings=conf.read("lint"))
        read.assert_called_once_with(task.workspace_root)
        self.assertIn(task, outputs.workspaces)
        self.assertIn(str(task.build_directory), roots)
        self.assertEqual(outputs.no_recorded_evidence, ())

    def test_a_recorded_scratch_checkout_and_other_checkouts_read_no_cargo(self) -> None:
        base = self.base()
        task = self.scratch_task(base, "task")
        self.root_row(task.workspace_root, task.build_directory, task.build_directory)
        outside = base / "outside"
        outside.mkdir()
        _ = (outside / "Cargo.toml").write_text("[package]\n")
        with (mock.patch.dict(os.environ, {copy_record.ROOT_ENV: str(base / "scratch")}),
              mock.patch.object(sweep, "read_cargo_output_roots") as read):
            _ = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        read.assert_not_called()

    def test_floor_roots_add_the_scratch_root_only_outside_the_configured_roots(self) -> None:
        from scripts.copies import copies

        settings = conf.read("lint")
        configured = (*settings.words("sweep_floor_roots"), str(copies.gates_root()))
        outside = "/separate/scratch"
        for scratch, expected in ((outside, (*configured, outside)), ("/tmp/claude/scratch", configured)):
            with self.subTest(scratch=scratch), mock.patch.dict(os.environ, {copy_record.ROOT_ENV: scratch}):
                self.assertEqual(sweep.floor_roots(lint_settings=settings), expected)

    def test_recorded_step_kinds_supply_floor_targets_without_running_cargo(self) -> None:
        base = self.base()
        expected: set[str] = set()
        for number, step in enumerate(("build", "check", "clippy", "doc", "mend", "nextest", "test", "t")):
            tree, _ = cargo_target(base, step, f"{number:016x}", time.time() - DAY)
            self.root_row(tree.parent.parent, tree.parent, tree.parent, step=step, call_id="")
            expected.add(str(tree.parent))
        bin_dir = base / "bin"
        bin_dir.mkdir()
        cargo_calls = base / "cargo-calls"
        cargo = bin_dir / "cargo"
        _ = cargo.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$SWEEP_CARGO_CALLS\"\nexit 99\n")
        cargo.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                                          "SWEEP_CARGO_CALLS": str(cargo_calls)}):
            status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertEqual(reported_floor_targets(text), expected)
        self.assertFalse(cargo_calls.exists(), cargo_calls.read_text() if cargo_calls.exists() else "")
        self.assertEqual(self.trim_rows(), [])

    def test_repeated_recorded_attempts_keep_both_output_pairs(self) -> None:
        base = self.base()
        workspace = base / "workspace"
        pairs: list[tuple[Path, Path]] = []
        for number in range(2):
            target_tree, _ = cargo_target(base, f"artifacts-{number}", APP, time.time() - DAY)
            build_tree, _ = cargo_target(base, f"build-{number}", DEMO, time.time() - DAY)
            pairs.append((target_tree.parent, build_tree.parent))
            self.root_row(workspace, *pairs[-1], call_id="same-call")
        roots, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        self.assertEqual(set(roots), {str(path) for pair in pairs for path in pair})
        for pair in pairs:
            self.assertEqual(set(outputs.pair_roots_for(str(pair[0]))), set(map(str, pair)))
        status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertEqual(reported_floor_targets(text), set(roots))

    def test_unrecorded_and_unknown_root_targets_stay_protected(self) -> None:
        base = self.base()
        tree, payload = cargo_target(base, "unrecorded", APP, time.time() - DAY)
        unknown_tree, unknown_payload = cargo_target(base, "unknown", DEMO, time.time() - DAY)
        relative_tree, relative_payload = cargo_target(base, "relative", TOOL, time.time() - DAY)
        self.root_row(unknown_tree.parent.parent, "unknown", "unknown")
        self.root_row(relative_tree.parent.parent, "target", "target", cwd=relative_tree.parent.parent)
        status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertNotIn("the floor lists", text)
        self.assertIn(str(tree.parent), text)
        self.assertIn("no recorded", text.lower())
        self.assertTrue(all(path.exists() for path in (payload, unknown_payload, relative_payload)))
        _, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        self.assertEqual(set(outputs.no_recorded_evidence),
                         {sweep.NoRecordedEvidence(str(root))
                          for root in (tree.parent, unknown_tree.parent, relative_tree.parent)})

    def protected_report(self, base: Path, holders: Sequence[sweep.FloorHolder] = ()) -> str:
        roots, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        measured = sweep.measure_protected_folders(
            frozenset(item.path for item in outputs.no_recorded_evidence), frozenset(roots), walk=sweep.CacheFolderWalk())
        return sweep.floor_out_of_reach_text(time.time(), 0, 0, 10 * GIB, holders, frozenset(), 0,
                                             sweep.UnavailableDiskMeasurement("missing"), 0, protected=measured.sizes)

    def test_overridden_step_outputs_stay_protected_without_authorizing_the_default_root(self) -> None:
        base = self.base()
        protected: set[str] = set()
        payloads: list[Path] = []
        for name in ("target-flag", "config-flag", "recorded-folder"):
            tree, payload = cargo_target(base, name, APP, time.time() - DAY)
            actual, actual_payload = cargo_target(base, name + "-actual", DEMO, time.time() - DAY)
            argv = (["cargo", "build", "--target-dir", str(actual.parent)] if name == "target-flag" else
                    ["cargo", "build", "--config", f'build.target-dir="{actual.parent}"'] if name == "config-flag" else
                    ["cargo", "build"])
            self.root_row(tree.parent.parent, tree.parent, tree.parent, argv=argv,
                          target_folder=actual.parent if name == "recorded-folder" else "")
            protected.update((str(tree.parent), str(actual.parent)))
            payloads.extend((payload, actual_payload))
        status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertEqual(reported_floor_targets(text), set())
        for root in protected:
            self.assertIn(f"protected {root}: no recorded evidence", text)
        self.assertTrue(all(path.exists() for path in payloads))

    def test_unrecorded_nested_targets_outside_search_roots_stay_protected(self) -> None:
        for source in ("recorded", "cache"):
            with self.subTest(source=source):
                base = self.base()
                outside = self.output_fixture()
                outer, outer_file = cargo_target(outside, "outer", APP, time.time() - DAY)
                nested, nested_file = cargo_target(outer.parent, "nested", DEMO, time.time() - DAY)
                mapping = CargoOutputRoots(base / "workspace", outer.parent, outer.parent)
                if source == "recorded":
                    self.root_row(mapping.workspace_root, mapping.target_directory, mapping.build_directory)
                else:
                    sweep.save_cargo_output_roots(sweep.CargoOutputIndex((mapping,)))
                roots, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
                self.assertIn(str(nested.parent), roots)
                self.assertEqual(outputs.no_recorded_evidence, (sweep.NoRecordedEvidence(str(nested.parent)),))
                status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
                self.assertEqual(status, 0)
                self.assertEqual(reported_floor_targets(text), {str(outer.parent)})
                self.assertIn(f"protected {nested.parent}: no recorded evidence", text)
                self.assertTrue(outer_file.exists())
                self.assertTrue(nested_file.exists())

    def test_protected_bytes_remain_in_the_saved_floor_measurement(self) -> None:
        base = self.base()
        tree, payload = cargo_target(base, "protected", APP, time.time() - DAY)
        size = sweep.directory_blocks(str(tree.parent))
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT):
            status, text = self.hold(base, 10 * GIB, [0], recorded=False)
        self.assertEqual(status, 0)
        self.assertIn("1 left alone", text)
        saved = self.saved_record()
        self.assertEqual(saved.build_cache_bytes, size)
        self.assertTrue(payload.exists())
        self.assertEqual(self.trim_rows(), [])

    def test_protected_report_limits_paths_and_measures_each_folder_once_per_pass(self) -> None:
        base = self.base()
        protected: list[Path] = []
        for number in range(4):
            tree = cargo_target(base / ("x" * 80), f"protected-{number}", APP, time.time() - DAY)[0]
            _ = write(tree / "extra", (number + 1) * SIZE)
            root = tree.parent.with_name(f"target-{number}")
            _ = tree.parent.rename(root)
            protected.append(root)
        _ = write_config_fixture(conf.path("lint"), "sweep_measurement_paths=2\nsweep_message_path_widths=48\n"
                                 + "sweep_phone_floor_gib=300\n")
        with (mock.patch.object(sweep, "measure_directory", wraps=sweep.measure_directory) as measure,
              mock.patch.object(sweep, "disk_floor_channels", return_value=sweep.FloorAlertChannels.NATEDEV),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            status, text = self.hold(base, 10 * GIB, [0], recorded=False)
        self.assertEqual(status, 0)
        self.assertIn("4 left alone", text)
        for root in protected:
            self.assertEqual(sum(call.args[0] == str(root) for call in measure.call_args_list), 1)
        self.assertGreater(send.call_count, 0)
        reports = [cast(str, call.args[0]) for call in send.call_args_list
                   if "no recorded evidence" in cast(str, call.args[0])]
        self.assertTrue(reports)
        for message in reports:
            paths = [line.split(": holds ", 1)[0] for line in message.splitlines() if ": holds " in line]
            self.assertEqual(len(paths), 2)
            self.assertTrue(all(len(path) <= 48 and "…" in path for path in paths))
            self.assertTrue(paths[0].endswith("/target-3"))
            self.assertTrue(paths[1].endswith("/target-2"))

    def test_a_real_private_floor_pass_saves_every_workspace_pair(self) -> None:
        base = self.base()
        pairs: list[CargoOutputRoots] = []
        workspace = base / "workspace"
        for number in range(3):
            tree = cargo_target(base, f"pair-{number}", APP, time.time() - DAY)[0]
            pair = CargoOutputRoots(workspace, tree.parent, tree.parent)
            pairs.append(pair)
            if number:
                self.root_row(workspace, pair.target_directory, pair.build_directory)
        sweep.save_cargo_output_roots(sweep.CargoOutputIndex((pairs[0],)))
        status, text = self.hold(base, 10 * GIB, [11 * GIB], recorded=False)
        self.assertEqual(status, 0)
        self.assertEqual(text, "")
        saved = sweep.saved_cargo_output_roots()
        self.assertEqual(set((*saved.workspaces, *saved.history)), set(pairs))
        self.assertEqual(saved.workspaces, (pairs[1],))
        self.assertEqual(set(saved.history), {pairs[0], pairs[2]})

    def test_floor_sweep_keeps_an_unverified_copy_and_continues(self) -> None:
        base = self.base()
        unverified, _ = cargo_target(base, "unverified", APP, time.time() - DAY)
        independent, _ = cargo_target(base, "independent", DEMO, time.time() - DAY)
        leases = sweep.output_copy_leases
        verified: set[str] = set()

        def read_leases(path: str) -> tuple[sweep.CopyBuildOutput, ...]:
            if path == str(unverified.parent):
                raise PermissionError("fixture copy verification failed")
            verified.add(path)
            return leases(path)

        errors = io.StringIO()
        build_root = base / "build"
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"roots.build={build_root}\nroots.build.natedev={build_root}\n")
        with (mock.patch.object(sweep, "output_copy_leases", side_effect=read_leases),
              redirect_stderr(errors)):
            status, _ = self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], dry_run=True, recorded=True)
        self.assertEqual(status, 0, errors.getvalue())
        self.assertTrue(unverified.is_dir())
        self.assertIn(str(unverified.parent), errors.getvalue())
        self.assertIn("cannot verify the copy lease", errors.getvalue())
        self.assertIn(str(independent.parent), verified)

    def test_a_target_removed_during_shrink_does_not_fail_the_floor_pass(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "idle", APP, time.time() - DAY)
        shrink = sweep.shrink_floor

        def device(path: str) -> int:
            """Report one filesystem wherever TMPDIR is. A missing path still raises."""
            _ = os.stat(path)
            return base.stat().st_dev

        def remove_target(
            scan: sweep.Scan, total: int, budget: int, dry_run: bool,
            tree_targets: dict[str, str], trees: dict[str, list[str]],
            busy: dict[str, sweep.FloorProtection],
            removal_order: sweep.RemovalOrder, planned_at: float, owners: sweep.TargetOwnerIndex, *,
            lint_settings: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
            policy: sweep.MacFloor | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
        ) -> tuple[int, int, list[tuple[sweep.FloorTake, int]]]:
            result = shrink(scan, total, budget, dry_run, tree_targets, trees, busy, removal_order,
                            planned_at, owners, lint_settings=lint_settings, policy=policy)
            shutil.rmtree(tree.parent)
            return result

        errors = io.StringIO()
        with (mock.patch.object(sweep, "output_device", side_effect=device),
              mock.patch.object(sweep, "shrink_floor", side_effect=remove_target),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
              redirect_stderr(errors)):
            status, _ = self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)
        self.assertEqual(status, 0, errors.getvalue())
        self.assertNotIn("Errno", errors.getvalue())
        saved = self.saved_record()
        self.assertEqual(saved.free_bytes, 11 * GIB)
        self.assertEqual(saved.build_cache_bytes, 0)

    def test_floor_assessment_sends_no_removal_alert_for_an_external_delete(self) -> None:
        base = self.base()
        taken_tree, taken_output = cargo_target(base, "taken", APP, time.time() - 2 * DAY)
        other_tree, other_output = cargo_target(base, "other", DEMO, time.time() - DAY)
        _ = write(taken_output, GIB // 8)
        _ = write(other_output, GIB // 8)
        _ = write_config_fixture(conf.path("lint"), "sweep_large_removal_bytes=1\n")
        shrink = sweep.shrink_floor

        def device(path: str) -> int:
            """Report one filesystem wherever TMPDIR is. A missing path still raises."""
            _ = os.stat(path)
            return base.stat().st_dev

        def remove_other_target(
            scan: sweep.Scan, total: int, budget: int, dry_run: bool,
            tree_targets: dict[str, str], trees: dict[str, list[str]],
            busy: dict[str, sweep.FloorProtection],
            removal_order: sweep.RemovalOrder, planned_at: float, owners: sweep.TargetOwnerIndex, *,
            lint_settings: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
            policy: sweep.MacFloor | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
        ) -> tuple[int, int, list[tuple[sweep.FloorTake, int]]]:
            result = shrink(scan, total, budget, dry_run, tree_targets, trees, busy, removal_order,
                            planned_at, owners, lint_settings=lint_settings, policy=policy)
            shutil.rmtree(other_tree.parent)
            return result

        with (mock.patch.object(sweep, "output_device", side_effect=device),
              mock.patch.object(sweep, "shrink_floor", side_effect=remove_other_target),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - GIB // 16, 11 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(taken_output.exists())
        self.assertFalse(other_output.exists())
        send.assert_not_called()
        saved = self.saved_record()
        self.assertEqual(saved.free_bytes, 11 * GIB)
        self.assertEqual(saved.build_cache_bytes, sweep.directory_blocks(str(taken_tree.parent)))

    def test_a_dry_floor_pass_reports_an_unreadable_recorded_root_index(self) -> None:
        base = self.base()
        tree, payload = cargo_target(base, "protected", APP, time.time() - DAY)
        _ = build_index.index_path().write_text("broken database")
        errors = io.StringIO()
        with redirect_stderr(errors):
            status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertIn("recorded output roots unavailable", errors.getvalue())
        self.assertIn(f"protected {tree.parent}: no recorded evidence", text)
        self.assertEqual(reported_floor_targets(text), set())
        self.assertTrue(payload.exists())

    def test_protected_sizes_exclude_recorded_children_and_count_shared_files_once(self) -> None:
        base = self.base()
        outer, own = cargo_target(base, "outer", APP, time.time() - DAY)
        nested, nested_file = cargo_target(outer.parent, "nested", DEMO, time.time() - DAY)
        sibling, sibling_file = cargo_target(base, "sibling", TOOL, time.time() - DAY)
        self.root_row(nested.parent.parent, nested.parent, nested.parent)
        os.link(own, outer / "same-file")
        os.link(own, sibling / "shared-file")
        roots, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        measured = dict(sweep.measure_protected_folders(
            frozenset(item.path for item in outputs.no_recorded_evidence), frozenset(roots), walk=sweep.CacheFolderWalk()).sizes)
        exclusive = sum(path.stat().st_blocks * 512 for path in
                        (own, outer / ".fingerprint" / f"outer-{APP}" / "bin-outer.json", outer.parent / sweep.RUSTC_INFO,
                         sibling_file, sibling / ".fingerprint" / f"sibling-{TOOL}" / "bin-sibling.json",
                         sibling.parent / sweep.RUSTC_INFO))
        self.assertEqual(set(measured), {str(outer.parent), str(sibling.parent)})
        self.assertEqual(sum(measured.values()), exclusive)
        self.assertTrue(nested_file.exists())

    def test_low_space_alert_lists_protected_folders_by_size(self) -> None:
        base = self.base()
        small_tree, small = cargo_target(base, "small", APP, time.time() - DAY)
        large_tree, large = cargo_target(base, "large", DEMO, time.time() - DAY)
        _ = write(large_tree / "unclaimed", 64 * 1024 * 1024)
        message = self.protected_report(base)
        lines = [line for line in message.splitlines() if ": holds " in line]
        self.assertEqual(lines, [f"{large_tree.parent}: holds 0.1 GiB.",
                                 f"{small_tree.parent}: holds 0.0 GiB."])
        self.assertIn("no recorded evidence", message)
        self.assertTrue(small.exists())
        self.assertTrue(large.exists())

    def test_protected_folder_is_not_a_floor_holder_in_a_low_space_pass(self) -> None:
        base = self.base()
        protected_tree, protected_file = cargo_target(base, "protected", APP, time.time() - DAY)
        busy_tree, busy_file = cargo_target(base, "busy", DEMO, time.time() - DAY)
        protected, busy = str(protected_tree.parent), str(busy_tree.parent)
        self.root_row(busy_tree.parent.parent, busy_tree.parent, busy_tree.parent)
        use = sweep.TargetUse(62001, "maps build output")
        with (mock.patch.object(sweep, "process_uses", return_value={protected: use, busy: use}),
              mock.patch.object(sweep, "scan_floor_roots", wraps=sweep.scan_floor_roots) as scan,
              mock.patch.object(sweep, "shrink_floor", wraps=sweep.shrink_floor) as shrink):
            status, printed = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertEqual(list(cast(sweep.DiscoveredTargetRoots, scan.call_args.args[0])), [])
        in_use = cast(dict[str, sweep.TargetUse | sweep.LockHeld | sweep.NoRecordedEvidence], shrink.call_args.args[6])
        self.assertEqual(in_use, {busy: use, protected: sweep.NoRecordedEvidence(protected)})
        self.assertIn(f"protected {protected}: no recorded evidence", printed)
        self.assertIn("0 target dirs (0.0 GiB), 2 left alone", printed)
        self.assertNotIn(f"{protected} left alone", printed)
        self.assertNotIn("the floor lists", printed)
        holders = sweep.floor_holders(in_use, {})
        self.assertEqual([holder.path for holder in holders], [busy])
        message = self.protected_report(base, holders)
        in_use_lines, protected_lines = message.split("These folders have no recorded evidence.", 1)
        self.assertIn(f"{protected}: holds 0.0 GiB.", protected_lines)
        self.assertIn("These targets are in use", in_use_lines)
        self.assertNotIn(protected, in_use_lines)
        holder_messages = [sweep.holder_message_text([holder], 0, 10 * GIB, 0) for holder in holders]
        self.assertEqual(len(holder_messages), 1)
        self.assertTrue(all(protected not in text for text in holder_messages))
        self.assertTrue(protected_file.exists())
        self.assertTrue(busy_file.exists())
        with (mock.patch.object(sweep, "process_uses", return_value={protected: use, busy: use}),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
              mock.patch.object(sweep, "send_holder_message", return_value=DELIVERED_NATEDEV_ALERT),
              mock.patch.object(sweep, "notify_floor_problem", wraps=sweep.notify_floor_problem) as notify):
            status, _ = self.hold(base, 10 * GIB, [0], dry_run=False, recorded=False)
        self.assertEqual(status, 0)
        outcome = cast(sweep.FloorOutcome, notify.call_args.args[0])
        self.assertCountEqual(outcome.held_targets, (protected, busy))
        self.assertIn(protected, dict(outcome.protected))

    def chained_targets(self, base: Path) -> tuple[str, str, str, str]:
        """Four targets that three saved mappings chain: one and shared, two and shared, two and three.

        The names sort in chain order, so the floor pass meets two, held by its pair, before three.
        """
        one, shared, two, three = (str(cargo_target(base, name, digest, time.time() - DAY)[0].parent)
                                   for name, digest in (("chain-1", APP), ("chain-2", DEMO),
                                                        ("chain-3", TOOL), ("chain-4", MY_TOOL)))
        self.root_row(base / "ws-one", one, shared)
        self.root_row(base / "ws-two", two, shared)
        self.root_row(base / "ws-three", two, three)
        return one, shared, two, three

    def test_one_process_holds_its_pairs_and_their_targets_but_not_the_whole_chain(self) -> None:
        base = self.base()
        one, shared, two, three = self.chained_targets(base)
        use = sweep.TargetUse(62002, "maps build output")
        with (mock.patch.object(sweep, "process_uses", return_value={one: use}),
              mock.patch.object(sweep, "shrink_floor", wraps=sweep.shrink_floor) as shrink):
            status, printed = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        busy = cast(dict[str, sweep.FloorProtection], shrink.call_args.args[6])
        self.assertEqual(busy, {one: use, shared: use, two: sweep.PairHeld(use)})
        self.assertIn(f"lint sweep: pid {use.pid} {use.how}; {shared} left alone", printed)
        self.assertIn(f"the floor lists {three}", printed)

    def test_held_paths_spread_from_uses_and_from_a_lock_found_on_a_pair_held_target(self) -> None:
        for late_lock in (False, True):
            with self.subTest(late_lock=late_lock):
                base = self.base()
                one, shared, two, three = self.chained_targets(base)
                use = sweep.TargetUse(62003, "maps build output")
                judgment_lock = scratch.judgment_lock
                checked: list[str] = []

                @contextmanager
                def lock_two_after_the_first_check(path: Path) -> Generator[bool]:
                    if late_lock and str(path) == two and two in checked:
                        yield False
                        return
                    checked.append(str(path))
                    with judgment_lock(path) as idle:
                        yield idle

                with (mock.patch.object(sweep, "process_uses", return_value={one: use}),
                      mock.patch.object(scratch, "judgment_lock", side_effect=lock_two_after_the_first_check),
                      mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
                      mock.patch.object(sweep, "send_holder_message", return_value=DELIVERED_NATEDEV_ALERT),
                      mock.patch.object(sweep, "notify_floor_problem", wraps=sweep.notify_floor_problem) as notify):
                    status, _ = self.hold(base, 10 * GIB, [0], dry_run=False, recorded=False)
                self.assertEqual(status, 0)
                outcome = cast(sweep.FloorOutcome, notify.call_args.args[0])
                self.assertEqual(set(outcome.held_targets),
                                 {one, shared, two, three} if late_lock else {one, shared, two})

    def test_scan_clusters_keep_the_whole_mapping_chain(self) -> None:
        base = self.base()
        roots = self.chained_targets(base)
        _, outputs = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        self.assertEqual(len(outputs.workspaces), 3)
        token = sweep.OUTPUT_ROOTS.set(outputs)
        self.addCleanup(sweep.OUTPUT_ROOTS.reset, token)
        trees = {root: sweep.build_trees(root) for root in roots}
        with mock.patch.object(sweep, "scan_roots", wraps=sweep.scan_roots) as scans:
            _ = sweep.scan_floor_roots(list(roots), trees, lint_settings=conf.read("lint"))
        self.assertEqual([sorted(cast(sweep.DiscoveredTargetRoots, call.args[0])) for call in scans.call_args_list],
                         [sorted(roots)])

    def test_unavailable_index_uses_saved_roots_after_the_checkout_is_gone(self) -> None:
        base = self.base()
        tree, payload = cargo_target(base, "cached", APP, time.time() - DAY)
        old_tree, old_payload = cargo_target(base, "historical", DEMO, time.time() - 2 * DAY)
        workspace = base / "gone-checkout"
        workspace.mkdir()
        mapping = CargoOutputRoots(workspace, tree.parent, tree.parent)
        historical = CargoOutputRoots(workspace, old_tree.parent, old_tree.parent)
        sweep.save_cargo_output_roots(sweep.CargoOutputIndex((mapping,), history=(historical,)))
        workspace.rmdir()
        index = build_index.index_path()
        index.parent.mkdir(parents=True, exist_ok=True)
        _ = index.write_text("not a SQLite database")
        status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertEqual(reported_floor_targets(text), {str(tree.parent), str(old_tree.parent)})
        self.assertTrue(payload.exists())
        self.assertTrue(old_payload.exists())

    def test_recorded_roots_outside_the_search_root_keep_ci_pair_exclusion(self) -> None:
        base = self.base()
        outside = self.output_fixture()
        target_tree, target_file = cargo_target(outside, "artifacts", APP, time.time() - DAY)
        build_tree, build_file = cargo_target(outside, "intermediates", DEMO, time.time() - DAY)
        idle_tree, idle_file = cargo_target(outside, "idle", TOOL, time.time() - DAY)
        self.root_row(base / "workspace", target_tree.parent, build_tree.parent)
        self.root_row(base / "other", idle_tree.parent, idle_tree.parent)
        _ = write_config_fixture(conf.path("lint"), f"sweep_ci_targets={build_tree.parent}\n")
        status, text = self.hold(base, 10 * GIB, [0], dry_run=True, recorded=False)
        self.assertEqual(status, 0)
        self.assertEqual(reported_floor_targets(text), {str(idle_tree.parent)})
        self.assertTrue(all(path.exists() for path in (target_file, build_file, idle_file)))

    def test_output_owners_keep_mapping_order_and_exclude_neighbor_paths(self) -> None:
        base = self.base()
        outer = CargoOutputRoots(base / "outer", base / "artifacts", base / "build")
        neighbor = CargoOutputRoots(base / "neighbor", base / "artifacts-old", base / "build-old")
        inner = CargoOutputRoots(base / "inner", base / "build" / "nested", base / "build" / "nested")
        index = sweep.CargoOutputIndex((outer, neighbor, inner))
        self.assertEqual(index.mappings_for(inner.build_directory / "debug"), (outer, inner))
        self.assertEqual(index.mappings_for(neighbor.target_directory / "release"), (neighbor,))
        self.assertEqual(index.mappings_for(base / "unrelated"), ())

    def test_linked_output_roots_follow_transitive_mappings_and_current_directories(self) -> None:
        base = self.base()
        roots = [base / name for name in ("target", "build", "shared", "other")]
        for root in roots:
            root.mkdir()
        target, build, shared, other = roots
        index = sweep.CargoOutputIndex((
            CargoOutputRoots(base / "one", target, build),
            CargoOutputRoots(base / "two", shared, other),
            CargoOutputRoots(base / "bridge", build, shared),
        ))
        self.assertEqual(index.connected_roots_for(str(target)), tuple(sorted(map(str, roots))))
        shared.rmdir()
        self.assertEqual(index.connected_roots_for(str(other)), tuple(sorted(map(str, (target, build, other)))))
        shared.mkdir()
        self.assertEqual(index.connected_roots_for(str(build)), tuple(sorted(map(str, roots))))

    def test_pair_roots_stop_at_the_roots_own_mappings(self) -> None:
        base = self.base()
        roots = [base / name for name in ("one", "shared", "two", "three")]
        for root in roots:
            root.mkdir()
        one, shared, two, three = roots
        index = sweep.CargoOutputIndex((
            CargoOutputRoots(base / "ws-one", one, shared),
            CargoOutputRoots(base / "ws-two", two, shared),
            CargoOutputRoots(base / "ws-three", two, three),
        ))
        self.assertEqual(index.pair_roots_for(str(one)), tuple(sorted(map(str, (one, shared)))))
        self.assertEqual(index.pair_roots_for(str(shared)), tuple(sorted(map(str, (one, shared, two)))))
        self.assertEqual(index.pair_roots_for(str(three)), tuple(sorted(map(str, (two, three)))))
        self.assertEqual(index.connected_roots_for(str(one)), tuple(sorted(map(str, roots))))

    def test_recorded_pairs_precede_saved_pairs_and_dry_discovery_keeps_the_cache(self) -> None:
        base = self.base()
        workspace = base / "workspace"
        pairs = tuple(CargoOutputRoots(workspace, base / (name + "-target"), base / (name + "-build"))
                      for name in ("recorded-one", "recorded-two", "cached", "historical"))
        first, second, cached, historical = pairs
        for pair in pairs:
            pair.target_directory.mkdir()
            pair.build_directory.mkdir()
        self.root_row(workspace, first.target_directory, first.build_directory)
        self.root_row(workspace, second.target_directory, second.build_directory)
        sweep.save_cargo_output_roots(sweep.CargoOutputIndex((cached,), history=(historical,)))
        before = sweep.cargo_output_cache_path().read_bytes()
        roots, index = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        self.assertEqual(index.workspaces, pairs)
        self.assertEqual(set(roots), {str(root) for pair in pairs
                                     for root in (pair.target_directory, pair.build_directory)})
        for pair in (first, second):
            self.assertEqual(set(index.pair_roots_for(str(pair.target_directory))),
                             {str(pair.target_directory), str(pair.build_directory)})
        self.assertEqual(sweep.cargo_output_cache_path().read_bytes(), before)

    def test_many_workspaces_keep_their_own_output_pairs(self) -> None:
        base = self.base()
        pairs: list[CargoOutputRoots] = []
        for number in range(32):
            workspace = base / f"workspace-{number:02}"
            target, build = workspace / "target", workspace / "intermediates"
            target.mkdir(parents=True)
            build.mkdir()
            self.root_row(workspace, target, build)
            pairs.append(CargoOutputRoots(workspace, target, build))
        roots, index = sweep.discover_cargo_outputs([str(base)], lint_settings=conf.read("lint"))
        self.assertEqual(index.workspaces, tuple(pairs))
        self.assertEqual(set(roots), {str(root) for pair in pairs
                                     for root in (pair.target_directory, pair.build_directory)})
        for pair in pairs:
            self.assertEqual(set(index.pair_roots_for(str(pair.target_directory))),
                             {str(pair.target_directory), str(pair.build_directory)})

    def test_floor_fixture_supports_repeated_capacity_reads_during_the_scan(self) -> None:
        base = self.base()
        _, output = cargo_target(base, "repo", APP, time.time() - DAY)
        original_scan = sweep.scan_floor_roots
        readings: list[int] = []

        def scan(roots: list[str], trees: dict[str, list[str]], *,
                 lint_settings: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> sweep.Scan:
            readings.extend(sweep.free_bytes(str(base)) for _ in range(8))
            result = original_scan(roots, trees, lint_settings=lint_settings)
            readings.extend(sweep.free_bytes(str(base)) for _ in range(8))
            return result

        with mock.patch.object(sweep, "scan_floor_roots", side_effect=scan):
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        self.assertTrue(sweep.floor_record_path().exists())
        self.assertEqual(readings, [10 * GIB - 1] * 16)

    def review_floor(self, base: Path, targets: Sequence[Path], *, dry_run: bool = False) -> None:
        """Check manual rows for the legacy output in this fixture."""
        status, text = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], dry_run, recorded=True)
        self.assertEqual(status, 0, text)
        self.assertEqual(reported_floor_targets(text), set(map(str, targets)))
        self.assert_manual_review(*(() if dry_run else targets))
        self.assertTrue(all(target.is_dir() for target in targets))
        self.assertEqual(self.trim_rows(), [])
        self.assertFalse(sweep.target_deletes_path().exists())

    def paired_output(self, base: Path) -> tuple[CargoOutputRoots, Path, Path]:
        workspace = base / "workspace"
        target = workspace / "target"
        build = base / "intermediates"
        own = unit(build / "debug", "deps", "app", APP, time.time() - 3 * DAY)
        copy = write(target / "debug" / "app", own.stat().st_size)
        _ = dep_info(copy)
        _ = write(build / sweep.RUSTC_INFO, 0)
        _ = write(workspace / "Cargo.toml", 0)
        mapping = CargoOutputRoots(workspace, target, build)
        self.root_row(workspace, target, build)
        token = sweep.OUTPUT_ROOTS.set(sweep.CargoOutputIndex((mapping,)))
        self.addCleanup(sweep.OUTPUT_ROOTS.reset, token)
        return mapping, own, copy

    def test_external_build_directory_pairs_unit_and_artifact(self) -> None:
        base = self.base()
        mapping, own, copy = self.paired_output(base)
        roots = [str(mapping.target_directory), str(mapping.build_directory)]
        trees = {root: sweep.build_trees(root) for root in roots}
        scan = sweep.scan_floor_roots(roots, trees)
        self.assertEqual(len(scan.groups), 1)
        group, = scan.groups
        self.assertIn(str(own), group.entries)
        self.assertIn(str(copy), group.entries)
        self.assertIn(str(copy.with_suffix(".d")), group.entries)
        self.assertEqual(scan.whole_targets, [])
        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(own.exists())
        self.assertTrue(copy.exists())
        self.assert_manual_review(mapping.build_directory)

    def test_paired_roots_without_fingerprints_keep_zero_time_units(self) -> None:
        base = self.base()
        mapping, own, copy = self.paired_output(base)
        fingerprint = own.parent.parent / ".fingerprint" / f"app-{APP}"
        shutil.rmtree(fingerprint)
        os.utime(own, (0, 0))
        second = write(copy.parent / "deps" / f"app-{APP}")
        (copy.parent / ".fingerprint").mkdir()
        for path in (second, copy, copy.with_suffix(".d")):
            os.utime(path, (0, 0))
        roots = [str(mapping.build_directory), str(mapping.target_directory)]
        scan = sweep.scan_floor_roots(roots, {root: sweep.build_trees(root) for root in roots})
        group, = scan.groups
        self.assertTrue({str(own), str(second), str(copy)}.issubset(group.entries))
        self.assertEqual((group.last_used, group.compiled), (0, 0))

    def test_changed_fingerprint_keeps_its_target_after_an_older_target(self) -> None:
        base = self.base()
        now = time.time()
        first, first_output = cargo_target(base, "first", APP, now - 6 * 3600)
        second, second_output = cargo_target(base, "second", TOOL, now - 4 * 3600)
        fingerprint = first / ".fingerprint" / f"first-{APP}"
        os.utime(fingerprint, (now, now - 3600))
        roots = [str(first.parent), str(second.parent)]
        scan = sweep.scan_floor_roots(roots, {root: sweep.build_trees(root) for root in roots})
        ordered = sorted(scan.groups, key=lambda group: sweep.unit_age(group, now))
        self.assertEqual([str(second_output) in group.entries for group in ordered], [True, False])
        self.assertIn(str(first_output), ordered[1].entries)

    def test_floor_lists_a_paired_unit_without_crediting_either_device(self) -> None:
        base = self.base()
        mapping, own, artifact = self.paired_output(base)
        other_tree, other = cargo_target(base, "other", TOOL, time.time() - DAY)
        roots = [str(mapping.build_directory), str(mapping.target_directory), str(other_tree.parent)]
        group = sweep.Group("unit", str(own.parent.parent), [str(own), str(artifact)],
                            [(2, 1), (1, 2)], time.time() - DAY)
        unselected = sweep.Group("unit", str(other_tree), [str(other)], [(1, 3)], time.time() - DAY)
        scan = sweep.Scan(blocks={(2, 1): 20, (1, 2): 40, (1, 3): 100},
                          links={(2, 1): 1, (1, 2): 1, (1, 3): 1}, groups=[group, unselected])
        trees = {root: sweep.build_trees(root) for root in roots}
        tree_targets = {str(own.parent.parent): str(mapping.build_directory), str(other_tree): str(other_tree.parent)}
        token = sweep.FLOOR_FILESYSTEM.set(sweep.FilesystemFloor(2, str(mapping.build_directory), 20,
                                                               (str(mapping.build_directory),), False))
        self.addCleanup(sweep.FLOOR_FILESYSTEM.reset, token)
        with (self.capture_review(), mock.patch.object(sweep, "process_use", return_value={}),
              redirect_stdout(io.StringIO())):
            left, failures, listed = sweep.shrink_floor(scan, 20, 0, False, tree_targets, trees, {},
                lambda item: (item.last_used,), time.time() + 5, sweep.TargetOwnerIndex(roots))
        self.assertEqual((left, failures), (20, 0))
        self.assertEqual(listed, [(group, 0)])
        self.assert_manual_review(mapping.build_directory)
        self.assertTrue(all(path.exists() for path in (own, artifact, other)))

    def test_held_checkout_protects_both_output_roots(self) -> None:
        base = self.base()
        mapping, own, copy = self.paired_output(base)
        since = time.time()
        self.write_build_hold(base, since)
        record = cast(sessions.SessionRecord, cast(object, {
            "sessionId": "holder-session", "pid": 4242, "name": "build-speed",
        }))
        proc = base / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cwd").symlink_to(mapping.workspace_root, target_is_directory=True)
        with mock.patch.object(sessions, "live_sessions", return_value=[record]):
            held = sweep.build_hold_targets([str(mapping.target_directory), str(mapping.build_directory)], {},
                                            proc=str(proc))
        self.assertEqual(set(held), {str(mapping.target_directory), str(mapping.build_directory)})
        self.assertTrue(own.exists())
        self.assertTrue(copy.exists())

    def test_checkout_held_by_a_codex_session_protects_both_output_roots(self) -> None:
        base = self.base()
        mapping, _, _ = self.paired_output(base)
        self.write_build_hold(base, time.time())
        proc = base / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cwd").symlink_to(mapping.workspace_root, target_is_directory=True)
        roots = [str(mapping.target_directory), str(mapping.build_directory)]
        holder = staff.StaffRow(staff.StaffId("holder-session"), "unit", "build-speed", staff.STAFF_ROOT,
                                current_session=staff.StaffId("thread-now"), home=staff.SessionHome(base / ".codex2"))
        for observed in (herdr.LiveConversation("codex", (4242,)), herdr.UnknownConversation("not proved")):
            with (self.subTest(observed=observed),
                  mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((holder,))),
                  mock.patch.object(herdr, "read_conversation", return_value=observed) as read,
                  redirect_stdout(io.StringIO())):
                self.assertEqual(set(sweep.build_hold_targets(roots, {}, proc=str(proc))), set(roots))
                read.assert_called_once_with("thread-now", "codex")

    def test_a_claude_holder_is_found_by_its_current_session_without_a_codex_read(self) -> None:
        base = self.base()
        mapping, _, _ = self.paired_output(base)
        self.write_build_hold(base, time.time() + 86400)
        proc = base / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cwd").symlink_to(mapping.workspace_root, target_is_directory=True)
        holder = staff.StaffRow(staff.StaffId("holder-session"), "unit", "build-speed", staff.STAFF_ROOT,
                                current_session=staff.StaffId("session-now"), home=staff.SessionHome(base / ".claude2"))
        roots = [str(mapping.target_directory), str(mapping.build_directory)]
        live = [{"pid": 4242, "sessionId": "session-now"}]
        for records, expected in ((live, set(roots)), ([], set[str]())):
            with (self.subTest(records=records),
                  mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((holder,))),
                  mock.patch.object(sessions, "live_sessions", return_value=records),
                  mock.patch.object(herdr, "read_conversation") as read, redirect_stdout(io.StringIO())):
                self.assertEqual(set(sweep.build_hold_targets(roots, {}, proc=str(proc))), expected)
                read.assert_not_called()

    def test_pair_recovery_waits_for_a_process_and_keeps_the_artifact(self) -> None:
        process_uses = sweep.process_uses
        base = self.base()
        mapping, own, artifact = self.paired_output(base)
        take = self.prepare_pair_take(mapping)
        own.unlink()
        receipt = sweep.trim_intent_path(take.target)
        pending = receipt.read_bytes()
        proc = base / "proc"
        fake_process(proc, 10, exe=str(artifact))

        with mock.patch.object(sweep, "process_uses", wraps=process_uses):
            sweep.recover_pending_trims(proc=str(proc))
            self.assertTrue(artifact.exists())
            self.assertEqual(receipt.read_bytes(), pending)

            shutil.rmtree(proc / "10")
            sweep.recover_pending_trims(proc=str(proc))

        self.assertTrue(artifact.exists())
        saved = sweep.read_trim_intent(receipt)
        self.assertIn(str(artifact), saved.group_paths)
        self.assertIn(str(own), saved.unconfirmed_paths)
        self.assertEqual(saved.bytes_freed, 0)

    def prepare_pair_take(self, mapping: CargoOutputRoots) -> sweep.TrimTake:
        roots = [str(mapping.build_directory), str(mapping.target_directory)]
        scan = sweep.scan_floor_roots(roots, {root: sweep.build_trees(root) for root in roots})
        group, = scan.groups
        take = sweep.TrimTake(str(mapping.build_directory), "floor take", 1, output_roots=tuple(roots))
        sweep.trim_intent_path(take.target).parent.mkdir(parents=True, exist_ok=True)
        take.prepare(group)
        return take

    def test_workspace_leaves_a_saved_pair_pending_when_a_process_starts_after_the_first_scan(self) -> None:
        process_uses = sweep.process_uses
        base = self.base()
        mapping, own, artifact = self.paired_output(base)
        take = self.prepare_pair_take(mapping)
        intent = sweep.trim_intent_path(take.target)
        pending = intent.read_bytes()
        roots = [str(mapping.build_directory), str(mapping.target_directory)]
        scope = sweep.WorkspaceFailureScope(tuple(sorted(roots)))
        settings = conf.read("lint")
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT):
            sweep.notify_floor_problem(tmp_sweep.CompletedSweepAssessment(1), lint_settings=settings, scope=scope)
        record = base / scope.record_name
        reported = record.read_bytes()
        for doc_status in (0, 1):
            with self.subTest(doc_status=doc_status):
                proc = base / f"proc-{doc_status}"
                proc.mkdir()
                scans = 0

                def scan_processes(targets: Sequence[str], table: str) -> dict[str, sweep.TargetUse]:
                    nonlocal scans
                    self.assertEqual(table, str(proc))
                    scans += 1
                    if scans == 2:
                        fake_process(proc, 10, cwd=str(mapping.target_directory))
                    return process_uses(targets, table)

                output = io.StringIO()
                with (self.capture_review(), mock.patch.object(sweep, "cargo_roots", return_value=roots),
                      mock.patch.object(sweep, "process_uses", side_effect=scan_processes),
                      mock.patch.object(sweep, "prune_doc_index", return_value=doc_status),
                      mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "0"}),
                      redirect_stdout(output)):
                    status = sweep.sweep_workspace(None, settings, False, 60, proc=str(proc))
                self.assertEqual(status, doc_status)
                self.assertEqual(scans, 2)
                self.assert_manual_review()
                self.assertIn("has active output; skipped", output.getvalue())
                self.assertTrue(own.exists())
                self.assertTrue(artifact.exists())
                self.assertEqual(intent.read_bytes(), pending)
                self.assertEqual(record.read_bytes(), reported)
                self.assertEqual(self.trim_rows(), [])

    def test_changed_pair_entries_stay_during_recovery_and_assessment(self) -> None:
        base = self.base()
        mapping, own, artifact = self.paired_output(base)
        take = self.prepare_pair_take(mapping)
        _ = own.write_bytes(b"new intermediates")
        _ = artifact.write_bytes(b"new artifacts")
        receipt = sweep.trim_intent_path(take.target)
        before = receipt.read_bytes()
        self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)
        self.assertEqual(receipt.read_bytes(), before)
        self.assert_manual_review(mapping.build_directory)
        self.assertEqual(own.read_bytes(), b"new intermediates")
        self.assertEqual(artifact.read_bytes(), b"new artifacts")
        self.assertEqual(self.trim_rows(), [])

    def test_pair_recovery_keeps_a_changed_descendant_with_an_unchanged_parent(self) -> None:
        base = self.base()
        mapping, own, copy = self.paired_output(base)
        take = self.prepare_pair_take(mapping)
        fingerprint = own.parent.parent / ".fingerprint" / f"app-{APP}"
        changed = fingerprint / "bin-app.json"
        parent_version = sweep.output_version(fingerprint.stat())
        _ = changed.write_text('{"new": "build output"}')
        self.assertEqual(sweep.output_version(fingerprint.stat()), parent_version)
        recovered = sweep.read_trim_intent(sweep.trim_intent_path(take.target))
        _ = recovered.recover()
        self.assertTrue(changed.exists())
        self.assertEqual(changed.read_text(), '{"new": "build output"}')
        self.assertTrue(own.exists())
        self.assertTrue(copy.exists())
        self.assertFalse(recovered.publish())
        self.assertTrue(sweep.trim_intent_path(take.target).exists())

    def test_ci_exclusion_keeps_both_output_roots_and_takes_only_idle_output(self) -> None:
        for dry_run in (True, False):
            for excluded in ("target", "build"):
                with self.subTest(dry_run=dry_run, excluded=excluded):
                    base = self.base()
                    mapping, own, copy = self.paired_output(base)
                    _, idle = cargo_target(base, "idle", TOOL, time.time() - DAY)
                    ci = mapping.target_directory if excluded == "target" else mapping.build_directory
                    _ = write_config_fixture(conf.path("lint"), f"sweep_ci_targets={ci}\n")
                    status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], dry_run, recorded=True)
                    self.assertEqual(status, 0)
                    self.assertTrue(own.exists())
                    self.assertTrue(copy.exists())
                    self.assertTrue(idle.exists())
                    self.assertEqual(reported_floor_targets(text), {str(idle.parents[2])})
                    self.assert_manual_review(*(() if dry_run else (idle.parents[2],)))

    def test_filesystem_floors_skips_a_target_removed_after_the_directory_check(self) -> None:
        base = self.base()
        target = base / "target"
        target.mkdir()
        isdir = os.path.isdir

        def remove_after_check(path: str) -> bool:
            result = isdir(path)
            if path == str(target):
                target.rmdir()
            return result

        def device(path: str) -> int:
            return os.stat(path).st_dev

        with (mock.patch.object(os.path, "isdir", side_effect=remove_after_check),
              mock.patch.object(sweep, "output_device", side_effect=device)):
            floors = sweep.filesystem_floors(10 * GIB, [str(target)], lint_settings=conf.read("lint"))
        self.assertTrue(all(str(target) not in floor.targets for floor in floors))

    def test_secondary_floor_uses_configured_floor_and_groups_each_device(self) -> None:
        usage = os.statvfs_result((4096, 4096, 1000, 500, 500, 0, 0, 0, 0, 255))
        plain_floor = "# range: 0..\nsweep_build_floor_gib=40.5\n"
        host_floor = "# range: 0..\nsweep_build_floor_gib.testhost=55\n"
        natedev_floor = "# range: 0..\nsweep_build_floor_gib.natedev=733.29\n"
        for host, overrides, expected in (("testhost", "", 1000 * 4096 // 4),
                                          ("testhost", plain_floor, int(40.5 * GIB)),
                                          ("TestHost.Example", host_floor, 55 * GIB),
                                          ("natedev", natedev_floor, int(733.29 * GIB))):
            with self.subTest(host=host, overrides=overrides):
                base = self.base()
                first = base / "first"
                second = base / "second"
                first.mkdir()
                second.mkdir()
                _ = write_config_fixture(conf.path("lint"), "sweep_free_floor_percent=25\n" + overrides)

                def device(path: str) -> int:
                    return 2 if path == str(second) else 1

                with (mock.patch.object(socket, "gethostname", return_value=host),
                      mock.patch.object(sweep, "output_device", side_effect=device),
                      mock.patch.object(os, "statvfs", return_value=usage)):
                    floors = sweep.filesystem_floors(12345, [str(first), str(second)], lint_settings=conf.read("lint"))
                self.assertEqual([(item.device, item.floor_bytes, item.targets) for item in floors],
                                 [(1, 12345, (str(first),)), (2, expected, (str(second),))])
                self.assertEqual([item.root_device for item in floors], [True, False])

    def test_missing_or_bad_secondary_floor_refuses_once(self) -> None:
        cases = (
            ("sweep_free_floor_percent", "", ""),
            ("sweep_free_floor_percent", "bad", ""),
            ("sweep_free_floor_percent", "-1", ""),
            ("sweep_free_floor_percent", "101", ""),
            ("sweep_build_floor_gib", "-1", "# range: 0..\n"),
            ("sweep_build_floor_gib.testhost", "bad", "# range: 0..\nsweep_build_floor_gib=40\n# range: 0..\n"),
        )
        for key, value, prefix in cases:
            with self.subTest(key=key, value=value):
                base = self.base()
                _ = write_config_fixture(conf.path("lint"), f"{prefix}{key}={value}\n")
                errors = io.StringIO()
                with (mock.patch.object(socket, "gethostname", return_value="testhost"), redirect_stderr(errors),
                      mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
                    self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB], recorded=True)[0], 2)
                send.assert_called()
                cast(mock.Mock, sweep.send_phone_push).assert_not_called()
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertIn(key, errors.getvalue())

    def test_busy_floor_lock_does_not_stop_another_filesystem(self) -> None:
        base = self.base()
        one = sweep.FilesystemFloor(1, str(base), 100, (), True)
        two = sweep.FilesystemFloor(2, str(base), 200, (), False)
        root_record = sweep.floor_record_path()
        root_record.parent.mkdir(parents=True, exist_ok=True)
        with (mock.patch.object(sweep, "discover_cargo_outputs", return_value=([], sweep.CargoOutputIndex())),
              mock.patch.object(sweep, "filesystem_floors", return_value=[one, two]),
              mock.patch.object(sweep, "free_bytes", return_value=0),
              mock.patch.object(sweep, "alert_floor_lock"),
              mock.patch.object(sweep, "send_floor_alert", return_value=FAILED_NATEDEV_ALERT),
              root_record.with_suffix(".lock").open("a+") as lock,
              redirect_stdout(io.StringIO())):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(sweep.hold_floor(100, False), 0)
        self.assertFalse(root_record.exists())
        self.assertTrue(root_record.with_name(two.record_stem + ".json").exists())

    def test_paired_roots_with_a_shared_inode_report_no_independent_takeable_bytes(self) -> None:
        base = self.base()
        mapping, own, copy = self.paired_output(base)
        copy.unlink()
        os.link(own, copy)
        roots = [str(mapping.target_directory), str(mapping.build_directory)]
        scan = sweep.scan_floor_roots(roots, {root: sweep.build_trees(root) for root in roots})
        rows = sweep.floor_scan_targets(scan, roots, dict.fromkeys(roots, 0.0), {})
        row = next(row for row in rows if row["folder"] == str(mapping.target_directory))
        self.assertEqual(row.get("takeable_bytes"), copy.with_suffix(".d").stat().st_blocks * 512)
        self.assertEqual(row.get("reason"), "links outside the target")

    def test_floor_records_and_alerts_are_isolated_by_device(self) -> None:
        base = self.base()
        paths: list[Path] = []
        for device, root in ((1, True), (2, False)):
            token = sweep.FLOOR_FILESYSTEM.set(sweep.FilesystemFloor(device, str(base), 100, (), root))
            try:
                path = sweep.floor_record_path()
                paths.append(path)
                with sweep.locked_floor_record(path):
                    sweep.write_floor_record(path, sweep.FloorRecord(
                        time.time(), device, 0, sweep.DeliveredAlert(float(device)), sweep.NoDeliveredAlert(),
                        filesystem=str(device)))
            finally:
                sweep.FLOOR_FILESYSTEM.reset(token)
        self.assertNotEqual(paths[0], paths[1])
        for device, path in enumerate(paths, 1):
            saved = sweep.read_floor_record(path)
            self.assertIsInstance(saved, sweep.FloorRecord)
            assert isinstance(saved, sweep.FloorRecord)
            self.assertEqual((saved.free_bytes, saved.alert_history), (device, sweep.DeliveredAlert(float(device))))
            self.assertTrue(path.with_name(path.stem + "-alert.lock").exists())

    def test_cold_rebuild_joins_an_external_removal_to_its_saved_workspace(self) -> None:
        base = self.base()
        mapping, _, _ = self.paired_output(base)
        sweep.save_cargo_output_roots(sweep.CargoOutputIndex((mapping,)))
        folder = str(mapping.workspace_root)
        steps = [sweep.RebuildStep(folder, folder, 1, 2, 0, 0), sweep.RebuildStep(folder, folder, 5, 6, 50, 3)]
        cold = sweep.rebuild_causes(steps, [sweep.SweepRemoval(3, str(mapping.build_directory), "floor take")], 0, 10)
        self.assertEqual([item.cause for item in cold], ["floor take"])


    def residue_target(self, base: Path, name: str, used: float, *, stamp: bool = True) -> tuple[Path, Path]:
        root = base / name / "target"
        payload = write(root / "doc" / "index.html")
        _ = (root / sweep.RUSTC_INFO).write_text("{}")
        if stamp:
            _ = (root / sweep.USE_STAMP).write_text("")
        for path in root.rglob("*"):
            os.utime(path, (used, used))
        return root, payload

    def test_floor_review_keeps_output_inside_nested_targets(self) -> None:
        base = self.base()
        outer_tree, outer_output = cargo_target(base, "outer", APP, time.time() - DAY)
        nested_tree, nested_output = cargo_target(outer_tree.parent, "proof", DEMO, time.time() - 3 * DAY)
        self.review_floor(base, [nested_tree.parent, outer_tree.parent])
        self.assertTrue(nested_output.is_file())
        self.assertTrue(outer_output.is_file())

    def test_floor_assessment_writes_no_deletion_intent(self) -> None:
        for whole in (False, True):
            with self.subTest(whole=whole):
                base = self.base()
                if whole:
                    root, _ = self.residue_target(base, "docs", time.time() - DAY)
                else:
                    tree, _ = cargo_target(base, "units", APP, time.time() - DAY)
                    root = tree.parent
                self.review_floor(base, [root])
                self.assertFalse(sweep.trim_intent_path(str(root)).exists())

    def test_held_style_sync_lock_keeps_a_target_without_units(self) -> None:
        base = self.base()
        root, payload = self.residue_target(base, "style", time.time() - DAY)
        style_root = root.with_name(scratch.STYLE_TARGET_NAME)
        _ = root.rename(style_root)
        payload = style_root / payload.relative_to(root)
        lock = write(style_root / scratch.STYLE_LOCK_NAME, 0)
        with lock.open("r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)
        self.assertTrue(payload.exists())
        self.assertEqual(self.trim_rows(), [])

    def test_orphan_only_target_meets_the_shortfall_before_older_units(self) -> None:
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                base = self.base()
                _, old_unit = cargo_target(base, "old", APP, time.time() - 3 * DAY)
                root, residue = self.residue_target(base, "newer", time.time() - DAY)
                tree = root / "debug"
                (tree / ".fingerprint").mkdir(parents=True)
                orphan = write(tree / "gone")
                info = dep_info(orphan)
                self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], dry_run, recorded=True)[0], 0)
                self.assertTrue(old_unit.exists())
                self.assertTrue(residue.exists())
                self.assertTrue(orphan.exists())
                self.assertTrue(info.exists())
                self.assert_manual_review(*(() if dry_run else (root, old_unit.parents[2])))

    def test_floor_review_keeps_maker_markers_for_the_next_assessment(self) -> None:
        base = self.base()
        root, payload = self.residue_target(base, "docs", time.time() - DAY)
        _ = (root / sweep.CACHE_TAG).write_text(sweep.CARGO_TAG_LINE + "\n")
        for _ in range(2):
            with mock.patch.object(sweep, "remove_checked_entry") as remove:
                self.review_floor(base, [root])
            remove.assert_not_called()
            self.assertTrue(payload.exists())
            self.assertTrue((root / sweep.CACHE_TAG).exists())
            self.assertTrue((root / sweep.RUSTC_INFO).exists())

    def test_cargo_output_inside_a_build_unit_is_counted_and_rechecked_with_it(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "builder", APP, time.time() - DAY)
        nested = tree / "build" / ("app-" + APP) / "out" / "target"
        _ = write(nested / sweep.RUSTC_INFO, 2)
        payload = write(nested / "debug" / "large", 4 * SIZE)
        scan = sweep.scan_roots([str(tree.parent)], [str(tree)])
        group, = scan.groups
        key = (payload.stat().st_dev, payload.stat().st_ino)
        self.assertIn(key, group.inodes)
        self.assertEqual(sum(scan.blocks.values()), sweep.directory_blocks(str(tree.parent)))
        self.assertEqual(sweep.target_dirs([str(base)]), [str(tree.parent)])
        self.assertTrue(sweep.group_unchanged(group))
        _ = payload.write_bytes(b"changed build output")
        self.assertFalse(sweep.group_unchanged(group))

    def test_whole_doc_target_precedes_units_and_stops_at_the_shortfall(self) -> None:
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                base = self.base()
                now = time.time()
                root, payload = self.residue_target(base, "old", now - 3 * DAY)
                _, newer = cargo_target(base, "newer", APP, now - DAY)
                status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], dry_run, recorded=True)
                self.assertEqual(status, 0)
                self.assertEqual(reported_floor_targets(text), {str(root), str(newer.parents[2])})
                self.assertTrue(payload.exists())
                self.assertTrue(newer.exists())
                self.assert_manual_review(*(() if dry_run else (root, newer.parents[2])))
                self.assertEqual(self.trim_rows(), [])

    def test_whole_target_keeps_every_lock_inode_and_respects_rustdoc(self) -> None:
        for blocked in (True, False):
            with self.subTest(blocked=blocked):
                base = self.base()
                root, payload = self.residue_target(base, "docs", time.time() - DAY)
                locks = [root / ".claude-busy", root / "doc" / ".lock"]
                locks.extend(root / "debug" / name for name in sweep.LOCK_NAMES)
                for lock in locks:
                    _ = write(lock, 0)
                identities = {path: path.stat().st_ino for path in locks}
                with (root / "doc" / ".lock").open("r+") as handle:
                    if blocked:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
                self.assertEqual(status, 0)
                self.assertTrue(payload.exists())
                self.assertEqual({path: path.stat().st_ino for path in locks}, identities)
                self.assertEqual(self.trim_rows(), [])
                self.assert_manual_review(*(() if blocked else (root,)))

    def test_floor_lists_idle_areas_and_keeps_the_busy_target(self) -> None:
        base = self.base()
        now = time.time()
        held, kept = self.residue_target(base, "held", now - 4 * DAY)
        idle, listed = self.residue_target(base, "idle", now - 3 * DAY)
        _, newer = cargo_target(base, "newer", APP, now - DAY)
        with scratch.removal_lock(held) as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)
        self.assertTrue(kept.exists())
        self.assertTrue(listed.exists())
        self.assertTrue(newer.exists())
        self.assert_manual_review(idle, newer.parents[2])

    def test_new_unstamped_residue_uses_entry_mtime_in_the_floor_order(self) -> None:
        base = self.base()
        fresh_root, fresh = self.residue_target(base, "fresh", time.time(), stamp=False)
        _, old = cargo_target(base, "old", APP, time.time() - DAY)
        self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)
        self.assertTrue(fresh.exists())
        self.assertTrue(old.exists())
        self.assert_manual_review(old.parents[2], fresh_root)

    def test_nested_target_is_found_and_its_build_tree_is_not_owned_by_the_outer_target(self) -> None:
        base = self.base()
        outer, _ = self.residue_target(base, "outer", time.time() - 3 * DAY)
        tree, output = cargo_target(outer, "proof", APP, time.time() - DAY)
        self.assertEqual(set(sweep.target_dirs([str(base)])), {str(outer), str(tree.parent)})
        self.assertNotIn(str(tree), sweep.build_trees(str(outer)))
        self.assertIn(str(tree), sweep.build_trees(str(tree.parent)))
        scan = sweep.scan_roots([str(outer)], sweep.build_trees(str(outer)))
        self.assertEqual(scan.groups, [])
        self.assertNotIn((output.stat().st_dev, output.stat().st_ino), scan.blocks)

    def test_floor_lists_outer_residue_without_the_busy_nested_target(self) -> None:
        base = self.base()
        outer, residue = self.residue_target(base, "outer", time.time() - 3 * DAY)
        tree, nested = cargo_target(outer, "proof", APP, time.time() - DAY)
        with scratch.removal_lock(tree.parent) as acquired:
            self.assertTrue(acquired)
            status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(residue.exists())
        self.assertTrue(nested.exists())
        self.assertIn(f" lists {outer}, last used ", text)
        self.assertEqual([row["folder"] for row in self.trim_rows()], [])
        self.assert_manual_review(outer)

    def test_busy_nested_bytes_are_counted_once_during_review(self) -> None:
        base = self.base()
        outer, residue = self.residue_target(base, "outer", time.time() - 3 * DAY)
        tree, nested = cargo_target(outer, "proof", APP, time.time() - DAY)
        before = sweep.directory_blocks(str(outer))
        with scratch.removal_lock(tree.parent) as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)
            measured = sweep.directory_blocks(str(outer))
        self.assertTrue(residue.exists())
        self.assertTrue(nested.exists())
        recorded = self.saved_record()
        self.assertEqual(recorded.build_cache_bytes, measured)
        self.assertEqual(sweep.directory_blocks(str(outer)), before)
        scan_row, = [row for row in self.build_log_rows() if row.get("kind") == "floor_scan"]
        targets = cast(list[dict[str, object]], scan_row["idle_targets"])
        # Busy nested output is accounted outside the idle scan, never in its outer target.
        self.assertLess(sum(cast(int, target["bytes"]) for target in targets), before)
        self.assert_manual_review(outer)

    def test_idle_nested_targets_have_one_owner_for_each_byte_in_both_measurements(self) -> None:
        base = self.base()
        outer, residue = self.residue_target(base, "outer", time.time() - 3 * DAY)
        tree, nested = cargo_target(outer, "proof", APP, time.time() - DAY)
        before = sweep.directory_blocks(str(outer))
        self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)
        self.assertTrue(residue.exists())
        self.assertTrue(nested.exists())
        scan_row, = [row for row in self.build_log_rows() if row.get("kind") == "floor_scan"]
        targets = cast(list[dict[str, object]], scan_row["idle_targets"])
        self.assertEqual({target["folder"] for target in targets}, {str(outer), str(tree.parent)})
        self.assertEqual(sum(cast(int, target["bytes"]) for target in targets), before)
        recorded = self.saved_record()
        self.assertEqual(recorded.build_cache_bytes, sweep.directory_blocks(str(outer)))
        self.assert_manual_review(outer, tree.parent)

    def test_whole_take_rechecks_new_build_holds_process_use_stamps_and_output(self) -> None:
        for change in ("build hold", "process", "use stamp", "output"):
            with self.subTest(change=change):
                base = self.base()
                root, payload = self.residue_target(base, "docs", time.time() - DAY)
                original_scan = sweep.scan_floor_roots
                def change_after_scan(roots: list[str], trees: dict[str, list[str]], *, lint_settings: conf.ConfigRead) -> sweep.Scan:
                    result = original_scan(roots, trees, lint_settings=lint_settings)
                    if change == "build hold":
                        holds.return_value = {str(root): sweep.BuildHoldTarget("builder")}
                    elif change == "process":
                        uses.return_value = {str(root): sweep.TargetUse(42, "works here")}
                    elif change == "use stamp":
                        os.utime(root / sweep.USE_STAMP, (time.time() + 5, time.time() + 5))
                    else:
                        _ = payload.write_bytes(b"a build replaced this output")
                    return result
                with (mock.patch.object(sweep, "scan_floor_roots", side_effect=change_after_scan),
                      mock.patch.object(sweep, "build_hold_targets", wraps=sweep.build_hold_targets) as holds,
                      mock.patch.object(sweep, "process_uses", return_value={}) as uses):
                    status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
                self.assertEqual(status, 0)
                self.assertTrue(payload.exists())
                self.assertEqual(self.trim_rows(), [])

    def test_whole_take_rechecks_a_cargo_lock_acquired_after_the_scan(self) -> None:
        base = self.base()
        root, payload = self.residue_target(base, "docs", time.time() - DAY)
        tree = root / "debug"
        lock = write(tree / sweep.LOCK_NAMES[0], 0)
        original_scan = sweep.scan_floor_roots
        with lock.open("r+") as handle:
            def lock_after_scan(roots: list[str], trees: dict[str, list[str]], *, lint_settings: conf.ConfigRead) -> sweep.Scan:
                result = original_scan(roots, trees, lint_settings=lint_settings)
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return result
            with mock.patch.object(sweep, "scan_floor_roots", side_effect=lock_after_scan):
                self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)
        self.assertTrue(payload.exists())
        self.assertEqual(self.trim_rows(), [])

    def test_floor_assessment_keeps_legacy_receipts_for_inspection(self) -> None:
        base = self.base()
        root, payload = self.residue_target(base, "docs", time.time() - DAY)
        take = sweep.TrimTake(str(root), "floor take", 0, at=time.time() - DAY, removed=1)
        receipt = sweep.trim_intent_path(take.target)
        receipt.parent.mkdir(parents=True)
        take.save()
        before = receipt.read_bytes()
        for _ in range(2):
            self.review_floor(base, [root])
            self.assertEqual(receipt.read_bytes(), before)
            self.assertTrue(payload.exists())

    def test_orphans_precede_an_older_whole_take(self) -> None:
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                base = self.base()
                now = time.time()
                root, residue = self.residue_target(base, "whole", now - 3 * DAY)
                tree, unit_output = cargo_target(base, "newer", APP, now - DAY)
                orphan = write(tree / "gone")
                orphan_info = dep_info(orphan)
                shortfall = sweep.directory_blocks(str(root)) + 1
                status, text = self.hold(base, 10 * GIB, [10 * GIB - shortfall, 10 * GIB], dry_run, recorded=True)
                self.assertEqual(status, 0)
                self.assertEqual(reported_floor_targets(text), {str(tree.parent), str(root)})
                self.assertTrue(all(path.exists() for path in (residue, orphan, orphan_info)))
                self.assert_manual_review(*(() if dry_run else (tree.parent, root)))
                self.assertTrue(unit_output.exists())

    def test_interrupted_trim_append_is_recovered_as_one_whole_row(self) -> None:
        causes: tuple[Literal["budget take", "floor take"], ...] = ("budget take", "floor take")
        for tail in HISTORY_APPEND_STOPS:
            for cause in causes:
                with self.subTest(tail=tail, cause=cause):
                    base = self.base()
                    tree, output = cargo_target(base / "clone-\u0394", "shared", APP, time.time() - DAY)
                    deleted_at = 1_790_000_000.0
                    info = output.stat()
                    account = sweep.ConfirmedDeletion(info.st_blocks * 512, 0, 1)
                    output.unlink()
                    take = sweep.TrimTake(str(tree.parent), cause, 0, at=deleted_at,
                                          bytes_freed=account.bytes, removed=account.removed)
                    take.save()
                    with stop_history_append(store, tail), redirect_stderr(io.StringIO()):
                        self.assertFalse(take.publish())
                    self.assertTrue(sweep.trim_intent_path(str(tree.parent)).exists())
                    for _ in range(2):
                        sweep.recover_pending_trims()
                    log = store.host_file(store.host_name(), deleted_at)
                    store.append_line(log, {"unrelated": True})
                    row, = self.trim_rows()
                    self.assertEqual((row["folder"], row["cause"], row["bytes_freed"], row["at"]),
                                     (str(tree.parent), cause, account.bytes, store.utc_iso(deleted_at)))
                    self.assertTrue(log.read_bytes().endswith(b"\n"))
                    self.assertFalse(sweep.trim_intent_path(str(tree.parent)).exists())

    def test_trim_retry_uses_the_whole_row_boundary_before_an_unfinished_old_tail(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
        deleted_at = 1_790_000_000.0
        log = store.host_file(store.host_name(), deleted_at)
        store.append_line(log, {"unrelated": True})
        whole = log.read_bytes()
        with log.open("ab") as handle:
            _ = handle.write(b'{"stopped_old_row":"' + b"x" * 4096)
        account = sweep.ConfirmedDeletion(output.stat().st_blocks * 512, 0, 1)
        output.unlink()
        take = sweep.TrimTake(str(tree.parent), "floor take", 0, at=deleted_at,
                              bytes_freed=account.bytes, removed=account.removed)
        take.save()
        intent = sweep.trim_intent_path(str(tree.parent))
        unlink = Path.unlink

        def stop_before_forgetting(file: Path, missing_ok: bool = False) -> None:
            if file == intent:
                raise InterruptedError("stop after publishing the trim")
            unlink(file, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", stop_before_forgetting), self.assertRaises(InterruptedError):
            _ = take.publish()
        sweep.recover_pending_trims()
        row, = self.trim_rows()
        self.assertEqual((row["folder"], row["bytes_freed"]), (str(tree.parent), account.bytes))
        self.assertTrue(log.read_bytes().startswith(whole))
        self.assertFalse(intent.exists())

    def pending_trim(self, target: Path, output: Path, at: float) -> sweep.TrimTake:
        observed = output.stat()
        take = sweep.TrimTake(str(target), "floor take", 1, at=at)
        take.pending = [sweep.PendingUnlink(str(output), observed.st_dev, observed.st_ino,
                                          observed.st_blocks * 512, observed.st_nlink, False)]
        take.group_paths = [str(output)]
        take.save()
        return take

    def test_recreated_renamed_and_linked_outputs_count_as_removed_without_reclaim_credit(self) -> None:
        for change in ("recreated", "renamed", "outside hard link"):
            with self.subTest(change=change):
                base = self.base()
                tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
                deleted_at = 1_790_000_000.0
                take = self.pending_trim(tree.parent, output, deleted_at)
                survivor = base / "saved-inode"
                if change == "outside hard link":
                    os.link(output, survivor)
                    # The intent must also retain the link count seen before the unlink.
                    take = self.pending_trim(tree.parent, output, deleted_at)
                    output.unlink()
                else:
                    _ = output.rename(survivor)
                    if change == "recreated":
                        _ = write(output)
                with mock.patch.object(time, "time", return_value=deleted_at + DAY):
                    recovered = take.recover()
                    self.assertIsInstance(recovered, sweep.UnconfirmedReclaim)
                    if not isinstance(recovered, sweep.UnconfirmedReclaim):
                        self.fail("a name change cannot confirm that its inode's blocks were reclaimed")
                    self.assertEqual((recovered.removed, recovered.paths), (1, (str(output),)))
                    self.assertEqual(take.unconfirmed_paths, [str(output)])
                    self.assertEqual(take.removed, 1, "the old name was removed even if Cargo reused it")
                    self.assertEqual(take.bytes_freed, 0, "a missing name does not prove that blocks were freed")
                    self.assertTrue(take.publish())
                row, = self.trim_rows()
                self.assertEqual((row["bytes_freed"], row["at"]), (0, store.utc_iso(deleted_at)))
                self.assertTrue(survivor.exists())
                self.assertEqual(output.exists(), change == "recreated")

    def test_recovery_publishes_saved_deletion_time_before_unlocking_the_target(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
        _ = (tree / ".cargo-lock").touch()
        deleted_at = 1_790_000_000.0
        _ = self.pending_trim(tree.parent, output, deleted_at)
        output.unlink()
        unlock = sweep.release
        observed_unlocks: list[list[int]] = []

        def release_after_publication(held: list[int]) -> None:
            if held:
                row, = self.trim_rows()
                self.assertEqual(row["at"], store.utc_iso(deleted_at))
                self.assertFalse(sweep.trim_intent_path(str(tree.parent)).exists())
                observed_unlocks.append(list(held))
            unlock(held)

        with (mock.patch.object(sweep, "release", side_effect=release_after_publication),
              mock.patch.object(time, "time", return_value=deleted_at + DAY)):
            sweep.recover_pending_trims()
        self.assertEqual(len(observed_unlocks), 1)

    def test_unpublishable_intent_time_is_set_aside_before_a_later_take(self) -> None:
        for caller in ("recovery", "take"):
            with self.subTest(caller=caller):
                base = self.base()
                tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
                take = sweep.TrimTake(str(tree.parent), "floor take", 0,
                                      at=1790000000000, removed=1)
                take.save()
                intent = sweep.trim_intent_path(str(tree.parent))
                broken = intent.read_bytes()
                errors = io.StringIO()
                with redirect_stderr(errors):
                    if caller == "recovery":
                        sweep.recover_pending_trims()
                        sweep.recover_pending_trims()
                    self.assertEqual(self.take(base, tree.parent, "floor"), 0)
                if caller == "recovery":
                    damaged, = intent.parent.glob(intent.name + ".damaged-*")
                    self.assertEqual(damaged.read_bytes(), broken)
                else:
                    self.assertEqual(intent.read_bytes(), broken)
                self.assertEqual(errors.getvalue().count("could not recover"), int(caller == "recovery"))
                self.assertTrue(output.exists())
                self.assertEqual(self.trim_rows(), [])
                self.assert_manual_review(tree.parent)

    def test_damaged_trim_outcome_names_the_preserved_intent(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "shared", APP, time.time() - DAY)
        intent = sweep.trim_intent_path(str(tree.parent))
        intent.parent.mkdir(parents=True)
        broken = b'{}'
        _ = intent.write_bytes(broken)
        with redirect_stderr(io.StringIO()):
            result = sweep.load_trim_for_recovery(intent)
        self.assertIsInstance(result, sweep.DamagedTrimIntentSetAside)
        if not isinstance(result, sweep.DamagedTrimIntentSetAside):
            self.fail("damaged trim recovery must name its preserved intent")
        self.assertEqual(result.path.read_bytes(), broken)
        self.assertTrue(result.path.name.startswith(intent.name + ".damaged-"))
        self.assertFalse(intent.exists())

    def test_bad_trim_intent_is_reported_once_and_does_not_block_a_later_take(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
        intent = sweep.trim_intent_path(str(tree.parent))
        intent.parent.mkdir(parents=True)
        broken = b'{"target":'
        _ = intent.write_bytes(broken)
        errors = io.StringIO()
        with redirect_stderr(errors):
            sweep.recover_pending_trims()
            sweep.recover_pending_trims()
            self.assertEqual(self.take(base, tree.parent, "floor"), 0)
        self.assertEqual(errors.getvalue().count("could not recover"), 1)
        self.assertTrue(output.exists())
        self.assertEqual(self.trim_rows(), [])
        self.assert_manual_review(tree.parent)
        self.assertFalse(intent.exists())
        self.assertTrue(any(path.read_bytes() == broken for path in intent.parent.iterdir() if path.is_file()),
                        "the invalid intent must be kept aside for inspection")

    def take(self, base: Path, target: Path, caller: str) -> int:
        if caller == "floor":
            return self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0]
        with (self.capture_review(), mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "0"}),
              redirect_stdout(io.StringIO())):
            return sweep.sweep_workspace(str(target), conf.read("lint"), False, recent_minutes=60)

    def running_nextest(self, base: Path, build_dir: str,
                        process_uses: Callable[[Sequence[str], str], dict[str, sweep.TargetUse]],
                        setting: Literal["environment", "config"] = "config") -> None:
        workspace = base / "workspace"
        workspace.mkdir(exist_ok=True)
        _ = (workspace / "Cargo.toml").write_text('[package]\nname="sample"\nversion="0.1.0"\n')
        environment = (f"CARGO_HOME={base / 'cargo-home'}",)
        if setting == "environment":
            environment += (f"CARGO_BUILD_BUILD_DIR={build_dir}",)
        else:
            config = workspace / ".cargo" / "config.toml"
            config.parent.mkdir()
            _ = config.write_text(f"[build]\nbuild-dir = {json.dumps(build_dir)}\n")
        proc = base / "proc"
        fake_process(proc, 42, exe="/usr/bin/cargo-nextest", cwd=str(workspace),
                     argv=("cargo-nextest", "nextest", "run"), environ=environment)
        def private_uses(targets: Sequence[str], _proc: str = sweep.PROC_DIR) -> dict[str, sweep.TargetUse]:
            return process_uses(targets, str(proc))

        _ = self.enterContext(mock.patch.object(sweep, "process_uses", side_effect=private_uses))

    def test_budget_and_floor_assessment_do_not_recover_legacy_trims(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                base = self.base()
                tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
                take = self.pending_trim(tree.parent, output, time.time() - DAY)
                receipt = sweep.trim_intent_path(take.target)
                before = receipt.read_bytes()
                with mock.patch.object(sweep, "recover_pending_trims") as recover:
                    self.assertEqual(self.take(base, tree.parent, caller), 0)
                recover.assert_not_called()
                self.assertEqual(receipt.read_bytes(), before)
                self.assertTrue(output.exists())
                self.assert_manual_review(tree.parent)
                self.assertEqual(self.trim_rows(), [])

    def test_budget_and_floor_review_keep_links_to_legacy_output(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                base = self.base()
                tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
                survivor = base / "artifact"
                os.link(output, survivor)
                self.assertEqual(self.take(base, tree.parent, caller), 0)
                self.assert_manual_review(tree.parent)
                self.assertTrue(output.samefile(survivor))
                self.assertEqual(output.stat().st_nlink, 2)
                self.assertEqual(self.trim_rows(), [])

    def test_nextest_build_folder_from_environment_or_config_is_busy_for_every_sweeper(self) -> None:
        process_uses = sweep.process_uses
        for setting in ("environment", "config"):
            for caller in ("budget", "floor"):
                with self.subTest(setting=setting, caller=caller):
                    base = self.base()
                    tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
                    self.running_nextest(base, str(tree.parent), process_uses, setting)
                    with (mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()),
                          mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
                          mock.patch.object(sweep, "send_holder_message", return_value=sweep.FloorChannelOutcome.FAILED)):
                        self.assertEqual(self.take(base, tree.parent, caller), 0)
                        self.assertTrue(output.exists(), f"{caller} removed a running nextest build folder")
                        self.assertEqual(self.trim_rows(), [])

    def test_floor_keeps_nextest_build_folders_from_cargo_path_templates(self) -> None:
        process_uses = sweep.process_uses
        # Cargo Book, Configuration: build.build-dir defines these roots.
        # https://doc.rust-lang.org/cargo/reference/config.html#buildbuild-dir
        for placeholder in ("cargo-cache-home", "workspace-root", "workspace-path-hash"):
            with self.subTest(placeholder=placeholder):
                base = self.base()
                template = ("{cargo-cache-home}/build/{workspace-path-hash}/shared/target"
                            if placeholder == "workspace-path-hash" else "{" + placeholder + "}/shared/target")
                self.running_nextest(base, template, process_uses)
                if placeholder == "workspace-path-hash":
                    folder = base / "cargo-home" / "build" / cargo_target_config.cargo_workspace_path_hash(base / "workspace" / "Cargo.toml")
                else:
                    folder = base / ("cargo-home" if placeholder == "cargo-cache-home" else "workspace")
                output = cargo_target(folder, "shared", APP, time.time() - 2 * DAY)[1]
                idle_tree, idle = cargo_target(base, "unrelated", TOOL, time.time() - DAY)
                with (mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()),
                      mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
                      mock.patch.object(sweep, "send_holder_message", return_value=sweep.FloorChannelOutcome.FAILED)):
                    status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
                self.assertEqual(status, 0, text)
                self.assertTrue(output.exists(), "The floor removed a running templated build folder")
                self.assertTrue(idle.exists(), "A resolved template must leave an unrelated cache reclaimable")
                self.assert_manual_review(idle_tree.parent)

    def test_cargo_workspace_path_hash_matches_cargos_manifest_path_hash(self) -> None:
        # Golden derived from Cargo custom_build_dir + util/hex.rs, Rust Path::hash,
        # and rustc-stable-hash 0.1.2, independently of the Python resolver.
        # https://github.com/rust-lang/cargo/blob/master/src/context/mod.rs#L734-L762
        # https://github.com/rust-lang/rust/blob/master/library/std/src/path.rs#L3584-L3631
        # https://github.com/rust-lang/rustc-stable-hash/tree/v0.1.2/src
        self.assertEqual(cargo_target_config.cargo_workspace_path_hash(Path("/workspaces/sample/Cargo.toml")),
                         "f6/cfca1227ebe898")

    def test_unknown_build_folder_template_keeps_the_whole_cargo_cache(self) -> None:
        process_uses = sweep.process_uses
        base = self.base()
        outputs = [cargo_target(base / "cargo-home", name, digest, time.time() - 2 * DAY)[1]
                   for name, digest in (("first", APP), ("second", DEMO))]
        _, outside_cargo_home = cargo_target(base, "unrelated", TOOL, time.time() - DAY)
        self.running_nextest(base, "{cargo-cache-home}/build/{unknown-template}", process_uses)
        with mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()):
            status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0, text)
        self.assertTrue(all(output.exists() for output in outputs), "Unknown expansion must keep every cached target")
        self.assertTrue(outside_cargo_home.exists(), "Unknown expansion must also keep caches outside Cargo home")
        self.assertEqual(self.trim_rows(), [])

    def test_floor_keeps_a_standing_target_only_while_its_checkout_is_busy(self) -> None:
        for location in ("artifacts", "intermediates", "external"):
            with self.subTest(location=location):
                base = self.base()
                seed = ImmutableGitSeed.create(base, "main", "Sweep tests", "sweep@example.invalid",
                                               {"Cargo.toml": "[workspace]\n", "source.txt": "style source\n"})
                _ = copies.git(seed.checkout, "remote", "set-url", "origin", "https://example.invalid/floor-test.git")
                with mock.patch.dict(os.environ, {"HOME": str(base), scratch.HOLDS_ENV: str(base / "holds.json")}):
                    with copies.standing("style-unit", seed.checkout, copies.CommittedSource("HEAD")) as checkout:
                        target = ((checkout / "target").resolve() if location == "artifacts"
                                  else Path(os.environ["CARGO_BUILD_BUILD_DIR"]) if location == "intermediates"
                                  else base / "external-output")
                        output = unit(target / "debug", "deps", "style", APP, time.time() - DAY)
                        self.root_row(checkout, target, target)
                        with (mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()),
                              mock.patch.object(sweep, "lock_holder", return_value=os.getpid()),
                              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
                              mock.patch.object(sweep, "send_holder_message", return_value=sweep.FloorChannelOutcome.FAILED)):
                            status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB - 1], recorded=True)
                        self.assertEqual(status, 0, text)
                        self.assertTrue(output.exists(), "The floor removed a standing target between Cargo commands")
                        self.assertEqual(self.trim_rows(), [])
                    self.assertTrue(checkout.exists())
                    self.assertEqual(build_folders.build_folder_state(checkout), "free")
                    self.assertTrue(checkout.with_name(checkout.name + ".lock").is_file())
                    with mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()):
                        status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
                self.assertEqual(status, 0, text)
                self.assertTrue(output.exists(), "An idle standing checkout must permit target reclaim")
                self.assert_manual_review(target)

    def test_floor_lists_an_idle_retained_standing_target(self) -> None:
        base = self.base()
        seed = ImmutableGitSeed.create(base, "main", "Sweep tests", "sweep@example.invalid",
                                       {"Cargo.toml": "[workspace]\n", "source.txt": "style source\n"})
        _ = copies.git(seed.checkout, "remote", "set-url", "origin", "https://example.invalid/floor-test.git")
        with mock.patch.dict(os.environ, {"HOME": str(base), scratch.HOLDS_ENV: str(base / "holds.json")}):
            with copies.standing("style-unit", seed.checkout, copies.CommittedSource("HEAD")) as checkout:
                target = (checkout / "target").resolve()
            output = unit(target / "debug", "deps", "style", APP, time.time() - DAY)
            # Cargo may omit rustc-info when its caller made the target directory.
            self.assertFalse((target / sweep.RUSTC_INFO).exists())
            self.assertEqual(sweep.target_dirs([str(base)]), [str(target)])
            with mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()):
                status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0, text)
        self.assertTrue(output.exists())
        self.assert_manual_review(target)

    def test_default_floor_discovers_configured_standing_targets_and_respects_busy_use(self) -> None:
        base = self.base()
        pool = copies.gates_root()
        seed = ImmutableGitSeed.create(base, "main", "Sweep tests", "sweep@example.invalid",
                                       {"Cargo.toml": "[workspace]\n", "source.txt": "standing source\n"})
        _ = copies.git(seed.checkout, "remote", "set-url", "origin", "https://example.invalid/floor-test.git")
        discover = sweep.target_dirs

        def configured_targets(roots: Sequence[str], *, lint_settings: conf.ConfigRead,
                               checkouts: list[str] | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
                               known_trees: dict[str, list[str]] | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> list[str]:
            # Scan the private pool only when the default roots include it.
            return discover([str(pool)] if str(pool) in roots else [],
                            lint_settings=lint_settings, checkouts=checkouts, known_trees=known_trees)

        with (mock.patch.dict(os.environ, {"HOME": str(base),
                                          scratch.HOLDS_ENV: str(base / "holds.json")}),
              mock.patch.object(sweep, "target_dirs", side_effect=configured_targets),
              mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
              mock.patch.object(sweep, "send_holder_message", return_value=sweep.FloorChannelOutcome.FAILED),
              self.capture_review(), redirect_stdout(io.StringIO())):
            with copies.standing("style-unit", seed.checkout, copies.CommittedSource("HEAD")) as checkout:
                target = (checkout / "target").resolve()
                output = unit(target / "debug", "deps", "style", APP, time.time() - DAY)
                self.root_row(checkout, target, target)
                with mock.patch.object(sweep, "free_bytes", return_value=0):
                    self.assertEqual(sweep.hold_floor(GIB, False, lock=str(base / "floor.lock")), 0)
                self.assertTrue(output.exists(), "A busy configured standing target must survive")
                self.assertEqual(self.trim_rows(), [])
            with self.free_space([0, GIB]):
                self.assertEqual(sweep.hold_floor(GIB, False, lock=str(base / "floor.lock")), 0)
        self.assertTrue(output.exists(), "The default floor must reclaim an idle configured standing target")
        self.assert_manual_review(target)

    def test_budget_and_floor_assessment_do_not_unlink_build_output(self) -> None:
        for caller in ("budget", "floor"):
            with self.subTest(caller=caller):
                base = self.base()
                tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
                real_unlink = os.unlink
                directories = {removal_guard.identity(path.stat()) for path in (tree.parent, *tree.parent.rglob("*"))
                               if path.is_dir()}

                def unlink_outside_output(path: str | Path, *, dir_fd: int | None = None) -> None:
                    self.assertFalse(Path(path).absolute().is_relative_to(tree.parent), path)
                    if dir_fd is not None:
                        self.assertNotIn(removal_guard.identity(os.fstat(dir_fd)), directories)
                    real_unlink(path, dir_fd=dir_fd)

                with mock.patch.object(os, "unlink", side_effect=unlink_outside_output):
                    self.assertEqual(self.take(base, tree.parent, caller), 0)
                self.assertTrue(output.exists())
                self.assert_manual_review(tree.parent)
                self.assertEqual(self.trim_rows(), [])

    def test_review_of_legacy_output_cannot_follow_a_link_added_after_assessment(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
        victim = tree / "incremental" / "session"
        saved_output = write(victim / "object.o")
        outside = write(base / "outside" / "keep")
        saved = base / "saved"
        with mock.patch.object(sweep, "remove_checked_entry") as remove:
            self.assertEqual(self.take(base, tree.parent, "budget"), 0)
            _ = victim.rename(saved)
            victim.symlink_to(outside.parent, target_is_directory=True)
            self.assert_manual_review(tree.parent)
        remove.assert_not_called()
        self.assertTrue(output.exists())
        self.assertTrue(outside.exists())
        self.assertTrue((saved / saved_output.name).exists())
        self.assertTrue(victim.is_symlink())
        self.assertEqual(self.trim_rows(), [])

    def test_two_clones_share_one_target_and_its_own_last_use(self) -> None:
        base = self.base()
        now = time.time()
        shared_tree, shared = cargo_target(base, "shared", APP, now - 3 * DAY)
        _, older = cargo_target(base, "other", DEMO, now - 2 * DAY)
        for name in ("copy-a", "copy-b"):
            copy = base / "copies" / name
            copy.mkdir(parents=True)
            (copy / "target").symlink_to(shared_tree.parent, target_is_directory=True)
        stamp = shared_tree.parent / sweep.USE_STAMP
        stamp.touch()
        os.utime(stamp, (now - DAY, now - DAY))
        roots = sweep.target_dirs([str(base)])
        self.assertEqual(roots.count(str(shared_tree.parent)), 1)
        self.assertEqual(len(roots), 2)
        with mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()):
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(shared.exists(), "A recent use in either copy protects the one shared target")
        self.assertTrue(older.exists())
        self.assert_manual_review(older.parents[2], shared_tree.parent)

    def test_shared_cargo_lock_has_closed_results_and_skips_the_target(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
        lock = tree / sweep.LOCK_NAMES[0]
        with lock.open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            result = sweep.lock_trees([str(tree)])
            self.assertIsInstance(result, sweep.TargetLockBusy)
            with (mock.patch.object(sweep, "held_cargo_lock_files", return_value=set()),
                  mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT)):
                status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB - 1], recorded=True)
            self.assertEqual(status, 0)
            self.assertTrue(output.exists())
            self.assertEqual(self.trim_rows(), [])
        result = sweep.lock_trees([str(tree)])
        self.assertIsInstance(result, sweep.TargetLocksAcquired)
        assert isinstance(result, sweep.TargetLocksAcquired)
        try:
            with lock.open("a") as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            sweep.release(result.held)

    def test_floor_lists_legacy_output_as_one_whole_folder(self) -> None:
        base = self.base()
        now = time.time()
        tree, oldest = cargo_target(base, "shared", APP, now - 3 * DAY)
        kept = unit(tree, "deps", "newer", DEMO, now - DAY)
        fingerprint = tree / ".fingerprint" / f"shared-{APP}" / "bin-shared.json"
        self.review_floor(base, [tree.parent])
        self.assertTrue(all(path.is_file() for path in (oldest, kept, fingerprint)))

    def test_floor_review_leaves_every_build_unit_and_incremental_dir(self) -> None:
        base = self.base()
        now = time.time()
        tree, first = cargo_target(base, "shared", APP, now - 3 * DAY)
        second = unit(tree, "deps", "second", DEMO, now - 2 * DAY)
        incremental = write(tree / "incremental" / "shared-session" / "object.o")
        self.review_floor(base, [tree.parent])
        self.assertTrue(all(path.is_file() for path in (first, second, incremental)))

    def test_floor_review_lists_equal_use_folders_once(self) -> None:
        base = self.base()
        now = time.time()
        targets: list[Path] = []
        for name, first_age, second_age in (("first", 5, 3), ("second", 4, 2)):
            tree, _ = cargo_target(base, name, APP, now - first_age * DAY)
            _ = unit(tree, "deps", "newer", DEMO, now - second_age * DAY)
            stamp = tree.parent / sweep.USE_STAMP
            stamp.touch()
            os.utime(stamp, (now - DAY, now - DAY))
            targets.append(tree.parent)
        self.review_floor(base, targets)

    def test_floor_review_preserves_shared_artifact_links(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "shared", APP, time.time() - DAY)
        clone = base / "copies" / "copy-a" / "target"
        clone.mkdir(parents=True)
        linked = clone / "kept-artifact"
        os.link(output, linked)
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT):
            self.review_floor(base, [tree.parent])
        self.assertEqual(output.stat().st_ino, linked.stat().st_ino)
        self.assertEqual(linked.stat().st_nlink, 2)

    def test_floor_review_does_not_create_a_busy_mark(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "copy", APP, time.time() - 3 * DAY)
        mark = tree.parent / ".claude-busy"
        self.assertFalse(mark.exists())
        self.review_floor(base, [tree.parent])
        self.assertFalse(mark.exists())
        self.assertTrue(output.is_file())

    def test_floor_lists_a_shared_target_only_after_unlock(self) -> None:
        for location in ("copy", "target"):
            with self.subTest(location=location):
                base = self.base()
                tree, output = cargo_target(base, "copy", APP, time.time() - 3 * DAY)
                mark = (tree.parent.parent if location == "copy" else tree.parent) / ".claude-busy"
                with mark.open("a") as holder:
                    fcntl.flock(holder, fcntl.LOCK_SH)
                    with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT):
                        status, text = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB - SIZE], recorded=True)
                    self.assertEqual(status, 0, text)
                    self.assertTrue(output.exists())
                status, text = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
                self.assertEqual(status, 0, text)
                self.assertTrue(output.exists())
                self.assert_manual_review(tree.parent)

    def test_floor_rechecks_busy_mark_after_its_scan(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "copy", APP, time.time() - 3 * DAY)
        mark = tree.parent.parent / ".claude-busy"
        scan = sweep.scan_floor_roots
        with mark.open("a") as holder:
            def start_after_scan(roots: list[str], trees: dict[str, list[str]], *, lint_settings: conf.ConfigRead) -> sweep.Scan:
                result = scan(roots, trees, lint_settings=lint_settings)
                fcntl.flock(holder, fcntl.LOCK_SH)
                return result
            with (mock.patch.object(sweep, "scan_floor_roots", side_effect=start_after_scan),
                  mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
                  mock.patch.object(sweep, "notify_floor_problem", wraps=sweep.notify_floor_problem) as notify):
                status, text = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB - SIZE], recorded=True)
            self.assertEqual(status, 0, text)
            self.assertTrue(output.exists())
            outcome = cast(sweep.FloorOutcome, notify.call_args.args[0])
            self.assertCountEqual(outcome.held_targets, (str(tree.parent),))

    def test_outside_link_leaves_floor_exhausted_and_sends_alert(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "old", APP, time.time() - DAY)
        original_scan = sweep.scan_floor_roots
        def link_after_scan(roots: list[str], trees: dict[str, list[str]], *, lint_settings: conf.ConfigRead) -> sweep.Scan:
            scan = original_scan(roots, trees, lint_settings=lint_settings)
            os.link(output, base / "outside-target")
            return scan
        with (mock.patch.object(sweep, "scan_floor_roots", side_effect=link_after_scan),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB - SIZE], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        self.assertTrue((base / "outside-target").exists())
        send.assert_called_once()
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assert_manual_review(tree.parent)

    def test_floor_lists_legacy_hard_links_in_order_and_keeps_their_output(self) -> None:
        base = self.base()
        now = time.time()
        first_tree, first = cargo_target(base, "first", APP, now - 3 * DAY)
        second_tree, second = cargo_target(base, "second", DEMO, now - 2 * DAY)
        third_tree, third = cargo_target(base, "newer", TOOL, now - DAY)
        second.unlink()
        os.link(first, second)
        self.review_floor(base, [first_tree.parent, second_tree.parent, third_tree.parent])
        self.assertTrue(first.samefile(second))
        self.assertEqual(first.stat().st_nlink, 2)
        self.assertTrue(third.exists())

    def test_floor_keeps_target_used_after_discovery_before_deletion_planning(self) -> None:
        base = self.base()
        now = time.time()
        old_tree, old = cargo_target(base, "old", APP, now - 3 * DAY)
        _, next_output = cargo_target(base, "next", DEMO, now - 2 * DAY)
        clock = [now]
        original = sweep.measure_directory
        def use_during_size_walk(path: str, walk: sweep.CacheFolderWalk,
                                 excluded: Collection[str] = (), *,
                                 counted_inodes: Collection[sweep.InodeKey] = ()) -> sweep.DirectoryMeasurement:
            stamp = old_tree.parent / sweep.USE_STAMP
            if not stamp.exists():
                stamp.touch()
                os.utime(stamp, (now + 10, now + 10))
                clock[0] = now + 20
            return original(path, walk, excluded, counted_inodes=counted_inodes)
        with (mock.patch.object(time, "time", side_effect=lambda: clock[0]),
              mock.patch.object(sweep, "measure_directory", side_effect=use_during_size_walk)):
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(old.exists())
        self.assertTrue(next_output.exists())
        self.assert_manual_review(next_output.parents[2])

    def test_floor_assessment_creates_no_rebuild_cause(self) -> None:
        base = self.base()
        now = time.time()
        first, _ = cargo_target(base, "first", APP, now - 3 * DAY)
        second, _ = cargo_target(base, "second", DEMO, now - 2 * DAY)
        with mock.patch.object(sweep, "record_target_deletes") as stamp:
            self.review_floor(base, [first.parent, second.parent])
        stamp.assert_not_called()
        folder = str(first.parent.parent)
        steps = [sweep.RebuildStep(folder, folder, now + 1, now + 5, 0, 1),
                 sweep.RebuildStep(folder, folder, now + 20, now + 21, 50, 1)]
        cold = sweep.rebuild_causes(steps, self.trim_events(), now, now + 40)
        self.assertTrue(all(step.cause != "floor take" for step in cold))

    def test_parallel_target_scan_counts_shared_inodes_once(self) -> None:
        base = self.base()
        first_tree, first = cargo_target(base, "first", APP, time.time() - DAY)
        second_tree, second = cargo_target(base, "second", DEMO, time.time() - DAY)
        second.unlink()
        os.link(first, second)
        roots = [str(first_tree.parent), str(second_tree.parent)]
        trees = {roots[0]: [str(first_tree)], roots[1]: [str(second_tree)]}
        serial = sweep.scan_roots(roots, [str(first_tree), str(second_tree)])
        parallel = sweep.scan_floor_roots(roots, trees)
        self.assertEqual(parallel.blocks, serial.blocks)
        self.assertEqual(parallel.links, serial.links)
        serial_links, parallel_links = dict(serial.links), dict(parallel.links)
        self.assertEqual(sum(sweep.freed_by(group, parallel, parallel_links).bytes for group in parallel.groups),
                         sum(sweep.freed_by(group, serial, serial_links).bytes for group in serial.groups))

    def test_floor_locks_only_one_target_at_a_time_during_review(self) -> None:
        base = self.base()
        now = time.time()
        old_tree, old = cargo_target(base, "old", APP, now - 3 * DAY)
        _, next_output = cargo_target(base, "next", DEMO, now - 2 * DAY)
        active: list[int] = []
        acquired: list[list[str]] = []
        original_locks, original_release = sweep.lock_trees, sweep.release
        original_scan, original_sizes = sweep.scan_roots, sweep.measure_directory
        def lock_one(trees: list[str]) -> sweep.TargetLocksAcquired | sweep.TargetLockBusy:
            self.assertEqual(active, [], "Two targets must never hold locks together")
            acquired.append(trees)
            result = original_locks(trees)
            if isinstance(result, sweep.TargetLocksAcquired):
                active.extend(result.held)
            return result
        def unlock(held: list[int]) -> None:
            original_release(held)
            for fd in held:
                active.remove(fd)
        def scan_unlocked(roots: list[str], trees: list[str], *, lint_settings: conf.ConfigRead) -> sweep.Scan:
            self.assertEqual(active, [], "Candidate scan must hold no cargo locks")
            return original_scan(roots, trees, lint_settings=lint_settings)
        def size_unlocked(path: str, walk: sweep.CacheFolderWalk,
                          excluded: Collection[str] = (), *,
                          counted_inodes: Collection[sweep.InodeKey] = ()) -> sweep.DirectoryMeasurement:
            self.assertEqual(active, [], "Size walks must hold no cargo locks")
            return original_sizes(path, walk, excluded, counted_inodes=counted_inodes)
        with (mock.patch.object(sweep, "lock_trees", side_effect=lock_one),
              mock.patch.object(sweep, "release", side_effect=unlock),
              mock.patch.object(sweep, "scan_roots", side_effect=scan_unlocked),
              mock.patch.object(sweep, "measure_directory", side_effect=size_unlocked)):
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertEqual(active, [])
        self.assertEqual(acquired, [[str(old_tree)], [str(next_output.parents[1])]])
        self.assertTrue(old.exists())
        self.assertTrue(next_output.exists())
        self.assert_manual_review(old_tree.parent, next_output.parents[2])

    def test_floor_skips_target_that_becomes_locked_after_choice(self) -> None:
        base = self.base()
        now = time.time()
        old_tree, old = cargo_target(base, "old", APP, now - 3 * DAY)
        next_tree, next_output = cargo_target(base, "next", DEMO, now - 2 * DAY)
        original = sweep.lock_trees
        def busy_after_scan(trees: list[str]) -> sweep.TargetLocksAcquired | sweep.TargetLockBusy:
            if trees == [str(old_tree)]:
                return sweep.TargetLockBusy(str(old_tree / sweep.LOCK_NAMES[0]))
            return original(trees)
        with mock.patch.object(sweep, "lock_trees", side_effect=busy_after_scan) as locks:
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(old.exists())
        self.assertTrue(next_output.exists())
        self.assertEqual(locks.call_args_list, [mock.call([str(old_tree)]), mock.call([str(next_tree)])])
        self.assert_manual_review(next_tree.parent)

    def test_floor_keeps_output_changed_after_the_unlocked_scan(self) -> None:
        base = self.base()
        now = time.time()
        old_tree, old = cargo_target(base, "old", APP, now - 3 * DAY)
        _, next_output = cargo_target(base, "next", DEMO, now - 2 * DAY)
        original = sweep.lock_trees
        def change_after_scan(trees: list[str]) -> sweep.TargetLocksAcquired | sweep.TargetLockBusy:
            if trees == [str(old_tree)]:
                _ = old.write_bytes(b"new build output")
            return original(trees)
        with mock.patch.object(sweep, "lock_trees", side_effect=change_after_scan):
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(old.exists())
        self.assertTrue(next_output.exists())
        self.assert_manual_review(next_output.parents[2])

    def test_floor_records_removals_when_output_is_captured(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "repo", APP, time.time() - DAY)
        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        self.assert_manual_review(tree.parent)
        self.assertEqual(self.trim_events(), [])

    def test_floor_dry_run_above_the_floor_prints_the_free_size(self) -> None:
        base = self.base()
        _, output = cargo_target(base, "repo", APP, time.time() - DAY)
        status, printed = self.hold(base, 10 * GIB, [12 * GIB, 12 * GIB], dry_run=True, recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        self.assertIn("12.0 GiB free, at or above the 10.0 GiB floor; nothing to remove", printed)

    def test_floor_dry_run_writes_no_removal_record(self) -> None:
        base = self.base()
        _, output = cargo_target(base, "repo", APP, time.time() - DAY)
        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], dry_run=True, recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        self.assertEqual(self.trim_rows(), [])
        self.assertFalse(sweep.sweep_removals_path().exists())
        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertEqual(self.trim_rows(), [])
        self.assertTrue(output.exists())
        self.assert_manual_review(output.parents[2])
        self.assertFalse(sweep.sweep_removals_path().exists())

    def test_dry_run_keeps_selection_when_cache_accounting_is_unavailable(self) -> None:
        base = self.base()
        _, first = cargo_target(base, "first", APP, time.time() - 2 * DAY)
        _, second = cargo_target(base, "second", DEMO, time.time() - DAY)
        free = [10 * GIB - 1, 10 * GIB - 1]
        baseline = self.hold(base, 10 * GIB, free, dry_run=True, recorded=True)
        with mock.patch.object(sweep, "measure_directory", side_effect=OSError("fixture accounting unavailable")):
            result = self.hold(base, 10 * GIB, free, dry_run=True, recorded=True)
        self.assertEqual(result, baseline)
        self.assertIn(f"lists {first.parents[2]}", result[1])
        self.assertNotIn(f"from {second.parents[2]}", result[1])
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())


    def test_after_cache_bytes_match_a_full_walk_with_links_across_untouched_targets(self) -> None:
        base = self.base()
        targets: list[Path] = []
        payloads: list[Path] = []
        for number, digest in enumerate((APP, DEMO, TOOL)):
            tree, payload = cargo_target(base, f"repo-{number}", digest, time.time() - (3 - number) * DAY)
            targets.append(tree.parent)
            payloads.append(payload)
        shared = write(targets[0] / "tmp" / "shared")
        for target in targets[1:]:
            (target / "tmp").mkdir()
            os.link(shared, target / "tmp" / "shared")
        with mock.patch.object(sweep, "measure_directory", wraps=sweep.measure_directory) as walks:
            status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(payloads[0].exists())
        self.assertTrue(all(path.exists() for path in payloads[1:]))
        self.assertTrue(shared.exists())
        self.assertIn(f"lists {targets[0]}", text)
        self.assertEqual([call.args[0] for call in walks.call_args_list if call.args[0] in map(str, targets)],
                         [])
        seen: set[sweep.InodeKey] = set()
        expected = sum(sweep.directory_blocks(str(target), seen) for target in targets)
        saved = self.saved_record()
        self.assertEqual(saved.build_cache_bytes, expected)
        self.assert_manual_review(*targets)

    def test_paired_root_deletion_remeasures_both_output_roots(self) -> None:
        base = self.base()
        mapping, own, artifact = self.paired_output(base)
        artifact.unlink()
        artifact.with_suffix(".d").unlink()
        _ = write(mapping.target_directory / sweep.RUSTC_INFO, 0)
        roots = {str(mapping.target_directory), str(mapping.build_directory)}
        scans: list[sweep.Scan] = []
        original = sweep.scan_floor_roots

        def scan(roots: list[str], trees: dict[str, list[str]], *,
                 lint_settings: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> sweep.Scan:
            result = original(roots, trees, lint_settings=lint_settings)
            scans.append(result)
            return result

        with (mock.patch.object(sweep, "scan_floor_roots", side_effect=scan),
              mock.patch.object(sweep, "measure_directory", wraps=sweep.measure_directory) as walks):
            status, text = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0, text)
        self.assertTrue(own.exists())
        self.assertEqual(scans[-1].changed_targets, set())
        self.assertCountEqual([call.args[0] for call in walks.call_args_list if call.args[0] in roots], [])
        seen: set[sweep.InodeKey] = set()
        after = sum(sweep.directory_blocks(root, seen) for root in roots)
        self.assertEqual(self.saved_record().build_cache_bytes, after)
        self.assert_manual_review(mapping.build_directory)


    def base(self, scope: ExitStack | None = None) -> Path:
        """Make a sweep fixture folder. A scope removes it and its patches when the scope ends."""
        enter = self.enterContext if scope is None else scope.enter_context
        base = self.output_fixture(scope)
        enter(mock.patch.dict(os.environ, {
            **{key: value for key, value in copies_environment(base).items() if key != "HOME"},
            tmp_sweep.STATE_ENV: str(base),
            "BUILDLOG_DIR": str(base / "buildlog"),
            "BUILD_HOLD_DIR": str(base / "build-hold"),
        }))
        self.declare_output_root(base)
        create_step_index(build_index.index_path())
        _ = enter(mock.patch.object(sweep, "output_device", return_value=base.stat().st_dev))
        _ = enter(mock.patch.object(sessions, "live_sessions", return_value=[]))
        _ = enter(mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()))
        _ = enter(mock.patch.object(sweep, "process_uses", return_value={}))
        _ = write_config_fixture(conf.path("lint"),
                                 FLOOR_TEST_SETTINGS + f"sweep_ci_targets={base / 'ci-1'} {base / 'ci-2'}\n"
                                 + f"sweep_floor_roots={base}\nsweep_phone_floor_gib=0\n")
        _ = enter(mock.patch.object(
            sweep, "send_floor_alert", side_effect=AssertionError("unexpected floor alert send")))
        _ = enter(mock.patch.object(
            sweep, "send_phone_push", side_effect=AssertionError("unexpected phone push send")))
        _ = enter(mock.patch.object(
            sweep, "send_holder_message", side_effect=AssertionError("unexpected session message send")))
        _ = enter(mock.patch.object(sweep, "holder_sessions", return_value={}))
        return base

    def test_base_blocks_real_phone_sends(self) -> None:
        """Guard the fixture patch that prevents real phone sends."""
        _ = self.base()
        self.assertIsInstance(sweep.send_floor_alert, mock.Mock)
        with self.assertRaisesRegex(AssertionError, "unexpected floor alert send"):
            _ = sweep.send_floor_alert("test")

    @contextmanager
    def free_space(self, free: list[int], scanned: int | None = None) -> Generator[None]:
        """Keep each capacity value stable until the scan or removal changes the fixture state."""
        after_scan = free[0] if scanned is None else scanned
        with (mock.patch.object(sweep, "scan_floor_roots", wraps=sweep.scan_floor_roots) as scan,
              mock.patch.object(sweep, "shrink_floor", wraps=sweep.shrink_floor) as removal):
            def available(*_: str) -> int:
                if removal.called:
                    return free[-1]
                return after_scan if scan.called else free[0]

            with mock.patch.object(sweep, "free_bytes", side_effect=available):
                yield

    def hold(self, base: Path, floor: int, free: list[int], dry_run: bool = False,
             scanned: int | None = None, *, recorded: bool,
             policy: sweep.MacFloor | sweep.NatedevFloor = sweep.NatedevFloor.CURRENT) -> tuple[int, str]:
        """Use the fixture capacity before the scan, after the scan, and after removal."""
        if recorded:
            paired = sweep.OUTPUT_ROOTS.get().workspaces
            rows = [(store.host_name(), str(item.workspace_root), str(item.target_directory), str(item.build_directory))
                    for item in paired]
            mapped = {str(root) for item in paired for root in (item.target_directory, item.build_directory)}
            rows.extend((store.host_name(), str(Path(root).parent), root, root)
                        for root in fixture_target_dirs([str(base)], lint_settings=conf.read("lint")) if root not in mapped)
            with closing(sqlite3.connect(build_index.index_path())) as connection, connection:
                _ = connection.executemany(
                    "INSERT INTO steps(host, worktree, target_directory, build_directory) VALUES (?, ?, ?, ?)", rows)
        output = io.StringIO()
        _ = write_config_fixture(conf.path("lint"),
                                 f"sweep_floor_roots={base}\n")
        with (self.capture_review(dry_run), self.free_space(free, scanned),
              mock.patch.object(tmp_sweep, "state_dir", return_value=base), redirect_stdout(output)):
            status = sweep.hold_floor(floor, dry_run, policy=policy)
        return status, output.getvalue()

    @staticmethod
    def cache_folders(sizes: dict[str, int]) -> sweep.MeasuredCacheFolders:
        """Keep synthetic folder totals separate from shared-inode fixtures."""
        return sweep.MeasuredCacheFolders(sizes, {})

    def prior(self, free: int, caches: int, age: int = 60, alert_at: float | None = None,
              push_at: float | None = None) -> None:
        roots = fixture_target_dirs([os.environ[tmp_sweep.STATE_ENV]], lint_settings=conf.read("lint"))
        roots.extend(path for path in conf.read("lint").words("sweep_ci_targets") if os.path.isdir(path))
        sizes = {path: sweep.directory_blocks(path) for path in roots}
        if sizes:
            largest = max(sizes, key=lambda path: sizes[path])
            sizes[largest] += caches - sum(sizes.values())
        sweep.write_floor_record(
            sweep.floor_record_path(),
            sweep.FloorRecord(time.time() - age, free, caches,
                              sweep.DeliveredAlert(alert_at) if alert_at is not None else sweep.NoDeliveredAlert(),
                              sweep.DeliveredAlert(push_at) if push_at is not None else sweep.NoDeliveredAlert(),
                              sweep.KnownHeldRoots(frozenset()), cache_folders=self.cache_folders(sizes)),
        )

    def test_cache_growth_compares_only_folders_in_both_readings(self) -> None:
        for change in ("leaves", "joins", "shrinks"):
            with self.subTest(change=change):
                base = self.base()
                tree, output = cargo_target(base, "repo", APP, time.time() - DAY)
                root = str(tree.parent)
                size = sweep.directory_blocks(root)
                previous_sizes = {root: size}
                free_fall = SIZE // 2
                expected_growth = 0
                if change == "leaves":
                    previous_sizes[str(base / "unlisted" / "target")] = 152 * GIB
                elif change == "joins":
                    previous_sizes.clear()
                    free_fall = size
                else:
                    _ = write(output, 2 * SIZE)
                    previous_sizes[root] = sweep.directory_blocks(root)
                    _ = output.write_bytes(b"")
                    expected_growth = sweep.directory_blocks(root) - previous_sizes[root]
                self.prior(10 * GIB, sum(previous_sizes.values()))
                previous = self.saved_record()
                sweep.write_floor_record(sweep.floor_record_path(), replace(previous,
                    cache_folders=self.cache_folders(previous_sizes)))
                _ = write_config_fixture(conf.path("lint"), f"sweep_unexplained_fall_bytes={SIZE}\n")
                with (mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
                      mock.patch.object(sweep, "floor_alert_text", wraps=sweep.floor_alert_text) as alert):
                    status, _ = self.hold(base, 10 * GIB, [10 * GIB - free_fall, 10 * GIB], recorded=True)
                self.assertEqual(status, 0)
                send.assert_not_called()
                alert.assert_not_called()
                self.assert_manual_review(tree.parent)
                saved = self.saved_record()
                self.assertIsInstance(saved.cache_folders, sweep.MeasuredCacheFolders)
                assert isinstance(saved.cache_folders, sweep.MeasuredCacheFolders)
                self.assertNotIn(str(base / "unlisted" / "target"), saved.cache_folders.bytes_by_path)
                self.assertEqual(saved.build_cache_bytes, sweep.directory_blocks(root))
                old = replace(previous, cache_folders=self.cache_folders(previous_sizes))
                self.assertEqual(sweep.cache_folder_growth(old, saved.cache_folders), expected_growth)

    def test_common_folders_count_shared_inode_growth_and_removal_once(self) -> None:
        base = self.base()
        roots = [base / "first-cache", base / "second-cache"]
        for root in roots:
            root.mkdir()
        names = frozenset(map(str, roots))
        empty = sweep.measure_protected_folders(names, frozenset(), walk=sweep.CacheFolderWalk()).cache_folders
        shared = write(roots[0] / "shared", SIZE)
        os.link(shared, roots[1] / "shared")
        full = sweep.measure_protected_folders(names, frozenset(), walk=sweep.CacheFolderWalk()).cache_folders
        allocated = shared.stat().st_blocks * 512
        self.assertGreater(allocated, 0)
        previous = sweep.FloorRecord(100, 5, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                     cache_folders=empty)
        self.assertEqual(sweep.cache_folder_growth(previous, full), allocated)
        sweep.write_floor_record(sweep.floor_record_path(), replace(previous, cache_folders=full))
        previous = self.saved_record()
        self.assertEqual(previous.cache_folders, full)
        shared.unlink()
        (roots[1] / "shared").unlink()
        removed = sweep.measure_protected_folders(names, frozenset(), walk=sweep.CacheFolderWalk()).cache_folders
        self.assertEqual(sweep.cache_folder_growth(previous, removed), -allocated)

        # A shared inode stays counted when only its first folder leaves the reading.
        key = (1, 2)
        linked = sweep.MeasuredCacheFolders({"first": 1024, "second": 1024},
            {key: sweep.SharedCacheInode(1024, frozenset(("first", "second")))})
        blank = self.cache_folders({"first": 0, "second": 0})
        for before, after, expected in ((blank, linked, 1024), (linked, blank, -1024)):
            with self.subTest(expected=expected):
                self.assertEqual(sweep.cache_folder_growth(replace(previous, cache_folders=before), after), expected)
        surviving = self.cache_folders({"second": 1024})
        self.assertEqual(sweep.cache_folder_growth(replace(previous, cache_folders=linked), surviving), 0)

    def test_unlink_between_folder_measurements_counts_shared_growth_once(self) -> None:
        base = self.base()
        roots = [base / "first-cache", base / "second-cache"]
        for root in roots:
            root.mkdir()
        names = frozenset(map(str, roots))
        empty = sweep.measure_protected_folders(names, frozenset(), walk=sweep.CacheFolderWalk()).cache_folders
        shared = write(roots[0] / "shared", SIZE)
        other = roots[1] / "shared"
        os.link(shared, other)
        allocated = shared.stat().st_blocks * 512
        key = (shared.stat().st_dev, shared.stat().st_ino)
        original = sweep.measure_directory
        observations: list[int] = []

        def unlink_after_first(path: str, walk: sweep.CacheFolderWalk, excluded: Collection[str] = (), *,
                               counted_inodes: Collection[sweep.InodeKey] = ()) -> sweep.DirectoryMeasurement:
            observations.append((Path(path) / "shared").stat().st_nlink)
            measurement = original(path, walk, excluded, counted_inodes=counted_inodes)
            if path == str(roots[0]):
                shared.unlink()
            return measurement

        with mock.patch.object(sweep, "measure_directory", side_effect=unlink_after_first):
            measured = sweep.measure_protected_folders(names, frozenset(), walk=sweep.CacheFolderWalk()).cache_folders
        previous = sweep.FloorRecord(100, 5, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                     cache_folders=empty)
        self.assertEqual(observations, [2, 1])
        self.assertEqual(measured.bytes_by_path, {str(root): allocated for root in roots})
        self.assertEqual(measured.shared_inodes, {key: sweep.SharedCacheInode(allocated, names)})
        self.assertEqual(sweep.cache_folder_growth(previous, measured), allocated)
        sweep.write_floor_record(sweep.floor_record_path(), replace(previous, cache_folders=measured))
        self.assertEqual(self.saved_record().cache_folders, measured)

    def test_scan_keeps_hard_link_candidate_when_a_later_stat_has_one_link(self) -> None:
        base = self.base()
        roots = [base / "first-cache", base / "second-cache"]
        for root in roots:
            root.mkdir()
        shared = write(roots[0] / "shared", SIZE)
        os.link(shared, roots[1] / "shared")
        key = (shared.stat().st_dev, shared.stat().st_ino)
        names = list(map(str, roots))
        scan = sweep.Scan(discovered_targets=tuple(names))
        sweep.walk(names[0], None, {}, scan)
        self.assertEqual(scan.links[key], 2)
        shared.unlink()
        sweep.walk(names[1], None, {}, scan)
        self.assertEqual(scan.links[key], 1)
        measured = sweep.CacheFolderWalk.from_scan(scan, names).snapshot()
        allocated = (roots[1] / "shared").stat().st_blocks * 512
        self.assertIn(key, measured.shared_inodes)
        self.assertEqual(measured.shared_inodes[key], sweep.SharedCacheInode(allocated, frozenset(names)))
        self.assertTrue(all(key in scan.target_links[path] for path in names))

    def test_link_created_between_folder_measurements_has_no_growth_or_next_sweep_shrink(self) -> None:
        for groups in ("protected", "protected-and-ci", "idle-and-protected"):
            with self.subTest(groups=groups):
                base = self.base()
                roots = [base / "first-cache", base / "second-cache"]
                for root in roots:
                    root.mkdir()
                shared = write(roots[0] / "shared", SIZE)
                allocated = shared.stat().st_blocks * 512
                key = (shared.stat().st_dev, shared.stat().st_ino)
                names = frozenset(map(str, roots))
                initial = sweep.measure_protected_folders(names, names, walk=sweep.CacheFolderWalk()).cache_folders
                previous = sweep.FloorRecord(100, 5, allocated, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                             cache_folders=initial)
                observations: list[int] = []
                original = sweep.measure_directory

                def link_after_first(path: str, walk: sweep.CacheFolderWalk, excluded: Collection[str] = (), *,
                                     counted_inodes: Collection[sweep.InodeKey] = ()) -> sweep.DirectoryMeasurement:
                    observations.append((Path(path) / "shared").stat().st_nlink)
                    measured = original(path, walk, excluded, counted_inodes=counted_inodes)
                    if path == str(roots[0]):
                        os.link(shared, roots[1] / "shared")
                    return measured

                walk = sweep.CacheFolderWalk()
                with mock.patch.object(sweep, "measure_directory", side_effect=link_after_first):
                    if groups == "protected":
                        measured_group = sweep.measure_protected_folders(names, names, walk=walk)
                        self.assertEqual(len(measured_group.sizes), 2)
                    else:
                        if groups == "idle-and-protected":
                            scan = sweep.Scan(discovered_targets=tuple(sorted(names)))
                            sweep.walk(str(roots[0]), None, {}, scan)
                            walk = sweep.CacheFolderWalk.from_scan(scan, [str(roots[0])])
                            observations.append(shared.stat().st_nlink)
                            os.link(shared, roots[1] / "shared")
                            measured_group = sweep.measure_protected_folders(frozenset((str(roots[1]),)), names, walk=walk)
                            self.assertEqual(len(measured_group.sizes), 1)
                        else:
                            measured_group = sweep.measure_protected_folders(frozenset((str(roots[0]),)), names, walk=walk)
                            self.assertEqual(len(measured_group.sizes), 1)
                            walk.folders[str(roots[1])] = sweep.measure_directory(str(roots[1]), walk)
                measured = walk.snapshot()
                self.assertEqual(observations, [1, 2])
                self.assertEqual(measured.bytes_by_path, {str(root): allocated for root in roots})
                self.assertEqual(measured.shared_inodes, {key: sweep.SharedCacheInode(allocated, names)})
                self.assertEqual(sweep.cache_folder_growth(previous, measured), 0)
                sweep.write_floor_record(sweep.floor_record_path(), replace(previous, cache_folders=measured))
                saved = self.saved_record()
                stable = sweep.measure_protected_folders(names, names, walk=sweep.CacheFolderWalk()).cache_folders
                self.assertEqual(sweep.cache_folder_growth(saved, stable), 0)

    def test_floor_shares_first_owners_between_protected_and_ci_folders(self) -> None:
        base = self.base()
        tree, shared = cargo_target(base, "protected", APP, time.time() - DAY)
        protected = str(tree.parent)
        ci = base / "ci-1"
        ci.mkdir()
        names = frozenset((protected, str(ci)))
        initial = sweep.measure_protected_folders(names, names, walk=sweep.CacheFolderWalk()).cache_folders
        previous = sweep.FloorRecord(time.time() - 60, 10 * GIB, sum(initial.bytes_by_path.values()),
                                     sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                     cache_folders=initial)
        sweep.write_floor_record(sweep.floor_record_path(), previous)
        original = sweep.measure_directory
        observations: list[int] = []

        def link_into_ci(path: str, walk: sweep.CacheFolderWalk, excluded: Collection[str] = (), *,
                         counted_inodes: Collection[sweep.InodeKey] = ()) -> sweep.DirectoryMeasurement:
            if path in names:
                observations.append(shared.stat().st_nlink)
            measured = original(path, walk, excluded, counted_inodes=counted_inodes)
            if path == protected:
                os.link(shared, ci / "created-after-protected-scan")
            return measured

        with mock.patch.object(sweep, "measure_directory", side_effect=link_into_ci):
            status, text = self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=False)
        self.assertEqual(status, 0, text)
        self.assertEqual(observations, [1, 2])
        saved = self.saved_record()
        self.assertIsInstance(saved.cache_folders, sweep.MeasuredCacheFolders)
        assert isinstance(saved.cache_folders, sweep.MeasuredCacheFolders)
        self.assertEqual(sweep.cache_folder_growth(previous, saved.cache_folders), 0)
        key = (shared.stat().st_dev, shared.stat().st_ino)
        self.assertEqual(saved.cache_folders.shared_inodes[key].folders, names)
        status, text = self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=False)
        self.assertEqual(status, 0, text)
        stable = self.saved_record()
        self.assertIsInstance(stable.cache_folders, sweep.MeasuredCacheFolders)
        assert isinstance(stable.cache_folders, sweep.MeasuredCacheFolders)
        self.assertEqual(sweep.cache_folder_growth(saved, stable.cache_folders), 0)

    def test_many_private_files_store_no_inode_identities(self) -> None:
        base = self.base()
        folder = base / "private-cache"
        folder.mkdir()
        for number in range(1000):
            _ = (folder / str(number)).write_bytes(b"data")
        os.link(folder / "0", folder / "inside-link")
        measured = sweep.measure_protected_folders(frozenset((str(folder),)), frozenset(), walk=sweep.CacheFolderWalk()).cache_folders
        expected = sum((folder / str(number)).stat().st_blocks * 512 for number in range(1000))
        self.assertEqual(measured.bytes_by_path, {str(folder): expected})
        self.assertEqual(measured.shared_inodes, {})
        record = sweep.FloorRecord(100, 5, expected, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                   cache_folders=measured)
        sweep.write_floor_record(sweep.floor_record_path(), record)
        saved = cast(dict[str, object], json.loads(sweep.floor_record_path().read_text()))
        self.assertEqual(saved["cache_folders"], {str(folder): expected})
        self.assertEqual(saved["shared_cache_inodes"], [])
        self.assertNotIn("cache_folder_inodes", saved)
        self.assertEqual(self.saved_record().cache_folders, measured)

    def test_cache_folder_sizes_round_trip_and_old_records_have_no_inferred_growth(self) -> None:
        _ = self.base()
        previous = sweep.FloorRecord(100, 5, 8, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert())
        current = self.cache_folders({"/cache/kept": 4, "/cache/joined": 10})
        self.assertEqual(sweep.cache_folder_growth(previous, current), 0)
        sweep.write_floor_record(sweep.floor_record_path(), replace(previous, cache_folders=current))
        self.assertEqual(self.saved_record().cache_folders, current)
        invalid_sizes: tuple[object, ...] = (None, [], {"/cache/kept": -1}, {"/cache/kept": True}, {"/cache/kept": "4"})
        for invalid in invalid_sizes:
            data = cast(dict[str, object], json.loads(sweep.floor_record_path().read_text()))
            data["cache_folders"] = invalid
            _ = sweep.floor_record_path().write_text(json.dumps(data))
            self.assertIsInstance(self.saved_record().cache_folders, sweep.CacheFoldersNotMeasured)

    def test_a_changed_held_root_set_does_not_report_its_missing_bytes_as_growth(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "idle", APP, time.time() - DAY)
        held_tree, _ = cargo_target(base, "held", DEMO, time.time() - DAY)
        caches = sweep.directory_blocks(str(tree.parent))
        self.prior(int(10.2 * GIB), caches + 35 * GIB)
        protected = {str(held_tree.parent): sweep.BuildHoldTarget("build-speed")}
        with (mock.patch.object(sweep, "build_hold_targets", return_value=protected),
              mock.patch.object(sweep, "send_floor_alert") as send):
            status, _ = self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        send.assert_not_called()
        record = self.saved_record()
        self.assertEqual(record.held_roots, sweep.KnownHeldRoots(frozenset(protected)))
        data = cast(dict[str, object], json.loads(sweep.floor_record_path().read_text()))
        self.assertEqual(data["held_roots"], [str(held_tree.parent)])
        self.assert_manual_review(tree.parent)

    def test_floor_review_sends_no_removal_alert_when_free_space_recovers(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "idle", APP, time.time() - DAY)
        held_tree, _ = cargo_target(base, "held", DEMO, time.time() - DAY)
        protected = {str(held_tree.parent): sweep.BuildHoldTarget("build-speed")}
        sweep.write_floor_record(sweep.floor_record_path(), sweep.FloorRecord(
            time.time() - 60, 30 * GIB, sweep.directory_blocks(str(tree.parent)),
            sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(), sweep.KnownHeldRoots(frozenset(protected))))
        with (mock.patch.object(sweep, "build_hold_targets", return_value=protected),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            status, _ = self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        send.assert_not_called()

    def test_an_old_record_without_held_roots_does_not_fire_a_growth_alert(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "idle", APP, time.time() - DAY)
        path = sweep.floor_record_path()
        path.parent.mkdir(exist_ok=True)
        _ = path.write_text(json.dumps({
            "measured_at": time.time() - 60, "free_bytes": 30 * GIB,
            "build_cache_bytes": sweep.directory_blocks(str(tree.parent)),
            "last_alert_at": None, "last_push_at": None,
        }))
        previous = self.saved_record()
        self.assertIsInstance(previous.held_roots, sweep.UnknownHeldRoots)
        with mock.patch.object(sweep, "send_floor_alert") as send:
            status, _ = self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        send.assert_not_called()
        self.assert_manual_review(tree.parent)

    def test_cache_growth_explains_free_space_fall(self) -> None:
        base = self.base()
        _, output_file = cargo_target(base, "repo", APP, time.time() - DAY)
        caches = sweep.directory_blocks(str(base / "repo" / "target"))
        self.prior(10 * GIB, caches - SIZE)
        _ = write_config_fixture(conf.path("lint"), "sweep_unexplained_fall_bytes=1\n")
        with mock.patch.object(sweep, "send_floor_alert") as send:
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - SIZE // 2, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output_file.exists())
        send.assert_not_called()
        self.assert_manual_review(output_file.parents[2])

    def test_floor_pressure_alert_names_measured_disk_directories(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "repo", APP, time.time() - DAY)
        self.prior(30 * GIB, sweep.directory_blocks(str(base / "repo" / "target")))
        snapshot = {
            "measured_at": "2026-10-04T19:53:00-07:00",
            "previous_measured_at": "2026-10-04T19:43:00-07:00",
            "outside_build_cache_totals": [{"label": "/tmp", "bytes": 27 * GIB, "growth_bytes": 15 * GIB}],
            "outside_build_caches": [
                {"path": "/tmp/traces", "bytes": 20 * GIB, "growth_bytes": 12 * GIB,
                 "largest_child_path": "/tmp/traces/frame", "largest_child_growth_bytes": 10 * GIB},
                {"path": "/tmp/other", "bytes": 7 * GIB, "growth_bytes": 3 * GIB,
                 "largest_child_path": None, "largest_child_growth_bytes": None},
            ],
        }
        path = base / "buildlog" / "disk.json"
        _ = path.write_text(json.dumps(snapshot))
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            status, _ = self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)
        self.assertEqual(status, 0)
        message = cast(str, send.call_args.args[0])
        self.assertIn("/tmp/traces", message)
        self.assertIn("/tmp/traces/frame", message)
        self.assertIn("2026-10-04 19:53 PDT", message)
        self.assertNotIn("outside measured folders", message)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertIn("stale", message)
        self.assertTrue((base / "repo" / "target" / "debug" / "deps" / f"repo-{APP}").exists())
        self.assert_manual_review(base / "repo" / "target")

    def test_disk_walk_requests_follow_unexplained_falls_and_retry_delivery(self) -> None:
        now = time.time()
        for case, walk_age, growth, threshold, interval, seed, remains, sends in (
            ("unnamed fall", 7201, 0, 3, 7200, "", True, 0),
            ("threshold boundary", 7201, 0, 5, 7200, "", False, 0),
            ("explained fall", 30, 5, 3, 0, "", False, 0),
            ("young walk", 7199, 0, 3, 7200, "", False, 0),
            ("changed build hold", 7201, 0, 3, 7200, "", False, 0),
            ("old floor record", 7201, 0, 3, 7200, "", False, 0),
            ("changed filesystem", 7201, 0, 3, 7200, "", False, 0),
            ("existing request", 7201, 0, 3, 7200, "pending", True, 0),
            ("completed walk", 1, 5, 3, 7200, "completed", False, 1),
            ("refused follow-up", 1, 5, 3, 7200, "refused", True, 1),
            ("unreadable request", 7201, 0, 3, 7200, "unreadable", True, 0),
        ):
            with self.subTest(case=case), mock.patch.object(time, "time", return_value=now):
                base = self.base()
                _ = write_config_fixture(conf.path("lint"),
                    f"sweep_walk_request_fall_bytes={threshold * GIB}\n"
                    + f"sweep_walk_request_interval_seconds={interval}\n")
                self.prior(14 * GIB, 0)
                protected: dict[str, sweep.BuildHoldTarget] = {}
                if case == "changed build hold":
                    held_tree, _ = cargo_target(base, "held", DEMO, now - DAY)
                    protected[str(held_tree.parent)] = sweep.BuildHoldTarget("build-speed")
                    self.prior(9 * GIB, 35 * GIB)
                elif case == "old floor record":
                    self.prior(14 * GIB, 0, age=int(conf.read("lint").number("sweep_growth_window_seconds")) + 1)
                elif case == "changed filesystem":
                    sweep.write_floor_record(sweep.floor_record_path(), sweep.FloorRecord(
                        now - 60, 14 * GIB, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                        sweep.KnownHeldRoots(frozenset()), filesystem="previous-device"))
                _ = (store.root() / store.DISK_NAME).write_text(json.dumps({
                    "measured_at": store.utc_iso(now - walk_age),
                    "previous_measured_at": store.utc_iso(now - walk_age - 600),
                    "outside_build_cache_totals": [{"label": "/tmp", "bytes": 8 * GIB, "growth_bytes": growth * GIB}],
                    "outside_build_caches": [{"path": "/tmp/traces", "bytes": 8 * GIB, "growth_bytes": growth * GIB,
                                              "largest_child_path": None, "largest_child_growth_bytes": None}],
                }))
                request_path = store.root() / store.DISK_WALK_REQUEST_NAME
                request: store.DiskWalkRequest = {"requested_at": store.utc_iso(now - 10),
                                                  "alert_at": store.utc_iso(now - 10), "unnamed_bytes": 5 * GIB}
                if seed == "unreadable":
                    _ = request_path.write_text("{")
                elif seed:
                    store.write_disk_walk_request(request)
                saved = request_path.read_bytes() if seed else b""
                errors = io.StringIO()
                delivery = FAILED_NATEDEV_ALERT if seed == "refused" else DELIVERED_NATEDEV_ALERT
                with (mock.patch.object(sweep, "send_floor_alert", return_value=delivery) as followup,
                      mock.patch.object(sweep, "build_hold_targets", return_value=protected),
                      redirect_stderr(errors)):
                    self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)[0], 0)
                    self.assertEqual(followup.call_count, sends)
                    self.assertEqual(request_path.exists(), remains)
                    if sends:
                        text = cast(str, followup.call_args.args[0])
                        self.assertTrue(text.startswith(f"Folder walk for the {request['alert_at']} fall:\n"))
                        self.assertIn("/tmp/traces: grew 5.0 GiB", text)
                    if seed and remains:
                        self.assertEqual(request_path.read_bytes(), saved)
                    if case == "unnamed fall":
                        self.assertEqual(store.read_disk_walk_request(), {
                            "requested_at": store.utc_iso(now), "alert_at": store.utc_iso(now), "unnamed_bytes": 5 * GIB,
                        })
                        saved = request_path.read_bytes()
                    if seed == "completed" or case == "unnamed fall":
                        self.assertEqual(self.hold(base, 10 * GIB, [11 * GIB], recorded=True)[0], 0)
                        self.assertEqual(followup.call_count, sends)
                        if remains:
                            self.assertEqual(request_path.read_bytes(), saved)
                if seed == "unreadable":
                    self.assertEqual(len(errors.getvalue().splitlines()), 1)
                    self.assertIn(str(request_path), errors.getvalue())

    def test_target_deleted_during_the_scan_is_no_unexplained_fall(self) -> None:
        """natedev 2026-10-25 23:06 AST: 298.1 GiB free at the previous sweep, 293.5 GiB before the
        scan; during the scan another process deleted 117.9 GiB of targets, and free read after it
        was 416.1 GiB. The read from before the scan gave a 122.6 GiB fall beyond cache growth."""
        base = self.base()
        _, _ = cargo_target(base, "repo", APP, time.time() - DAY)
        caches = sweep.directory_blocks(str(base / "repo" / "target"))
        deleted = int(117.9 * GIB)
        self.prior(int(298.1 * GIB), caches + deleted, age=3 * 60)
        with mock.patch.object(sweep, "send_floor_alert") as send:
            status, _ = self.hold(base, 300 * GIB, [int(293.5 * GIB), int(422.6 * GIB)],
                                  scanned=int(416.1 * GIB), recorded=True)
        self.assertEqual(status, 0)
        send.assert_not_called()

    def test_fall_beyond_an_external_deletion_lists_idle_output(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "repo", APP, time.time() - DAY)
        caches = sweep.directory_blocks(str(base / "repo" / "target"))
        self.prior(int(298.1 * GIB), caches + int(117.9 * GIB), age=3 * 60)
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            status, _ = self.hold(base, 400 * GIB, [int(293.5 * GIB), int(400.0 * GIB)],
                                  scanned=int(393.4 * GIB), recorded=True)
        self.assertEqual(status, 0)
        send.assert_not_called()
        self.assert_manual_review(base / "repo" / "target")

    def test_deletion_during_the_scan_that_lifts_free_above_the_floor_takes_nothing(self) -> None:
        """natedev 2026-10-25 23:06 AST: 293.5 GiB free before the scan, about 416 GiB after it;
        the shortfall from the first read took 6.5 GiB of cache."""
        base = self.base()
        _, output_file = cargo_target(base, "repo", APP, time.time() - DAY)
        status, output = self.hold(base, 300 * GIB, [int(293.5 * GIB), int(416.1 * GIB)],
                                   scanned=int(416.1 * GIB), recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output_file.exists())
        self.assertIn("416.1 GiB free after the scan, not under the 300.0 GiB floor; nothing taken", output)
        self.assertNotIn("the floor lists", output)

    def test_busy_and_ci_growth_count_as_build_caches(self) -> None:
        base = self.base()
        idle_tree, _ = cargo_target(base, "idle", APP, time.time() - DAY)
        busy_tree, _ = cargo_target(base, "busy", DEMO, time.time())
        ci = base / "ci-1"
        _ = write(ci / "existing")
        baseline = sum(sweep.directory_blocks(str(path)) for path in (idle_tree.parent, busy_tree.parent, ci))
        self.prior(20 * GIB, baseline)
        _ = write(busy_tree / "extra", 2 * SIZE)
        _ = write(ci / "extra", 2 * SIZE)
        lock = os.open(busy_tree / sweep.LOCK_NAMES[0], os.O_RDONLY | os.O_CREAT)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        _ = write_config_fixture(conf.path("lint"), f"sweep_unexplained_fall_bytes={SIZE}\n")
        with mock.patch.object(sweep, "send_floor_alert") as send:
            status, _ = self.hold(base, 20 * GIB, [20 * GIB - 3 * SIZE, 20 * GIB], recorded=True)
        self.assertEqual(status, 0)
        send.assert_not_called()
        record = self.saved_record()
        self.assertEqual(record.build_cache_bytes, sum(sweep.directory_blocks(str(path)) for path in (idle_tree.parent, busy_tree.parent, ci)))

    def test_old_record_does_not_trigger_growth_alert(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "repo", APP, time.time() - DAY)
        self.prior(30 * GIB, 0, age=31 * 60)
        with mock.patch.object(sweep, "send_floor_alert") as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)[0], 0)
        send.assert_not_called()

    def test_floor_review_sends_no_large_removal_alert(self) -> None:
        base = self.base()
        tree, payload = cargo_target(base, "repo", APP, time.time() - DAY)
        _ = write_config_fixture(conf.path("lint"), "sweep_large_removal_bytes=1\n")
        with mock.patch.object(sweep, "send_floor_alert") as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)[0], 0)
        send.assert_not_called()
        self.assert_manual_review(tree.parent)
        self.assertTrue(payload.exists())

    def test_exhausted_cache_under_floor_alerts_phone_and_natedev(self) -> None:
        base = self.base()
        _, output_file = cargo_target(base, "idle", APP, time.time() - DAY)
        busy_tree, _ = cargo_target(base, "busy", DEMO, time.time())
        _ = write(base / "ci-1" / "output")
        held_bytes = sweep.directory_blocks(str(busy_tree.parent))
        ci_bytes = sweep.directory_blocks(str(base / "ci-1"))
        lock = os.open(busy_tree / sweep.LOCK_NAMES[0], os.O_RDONLY | os.O_CREAT)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        self.assertTrue(output_file.exists())
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        message = cast(str, send.call_args.args[0])
        self.assertIn("natedev still has only 9.0 GiB free. Builds need 10.0 GiB free", message)
        self.assertIn("The sweep keeps their output.", message)
        self.assertNotIn("Free ", message)
        lock_path = busy_tree / sweep.LOCK_NAMES[0]
        self.assertIn(f"- {busy_tree.parent} ({gib(held_bytes)}): pid {os.getpid()} holds the cargo lock {lock_path};"
                      + " no session found", message)
        self.assertIn(f"Not swept: CI's targets ({gib(ci_bytes)})", message)
        self.assertIn("No phone alert was attempted for this event.", message)
        self.assertNotIn("phone", send.call_args.kwargs)
        self.assertNotIn("Could not remove", message)
        record = self.saved_record()
        self.assertIsInstance(record.push_history, sweep.DeliveredAlert)
        self.assertIsInstance(record.alert_history, sweep.NoDeliveredAlert)
        self.assert_manual_review(output_file.parents[2])

    def test_exhausted_cache_alerts_even_when_nothing_was_removed(self) -> None:
        base = self.base()
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertIn("removed 0.0 GiB", cast(str, send.call_args.args[0]))
        self.assertIn("Not swept: CI's targets (0.0 GiB).", cast(str, send.call_args.args[0]))

    @contextmanager
    def crossing_delivery(self, replies: dict[str, list[int]],
                          scope: ExitStack | None = None) -> Generator[CrossingDelivery]:
        send_floor_alert = fixture_send_floor_alert
        send_holder_message = fixture_send_holder_message
        base = self.base(scope)
        _ = write_config_fixture(conf.path("lint"), "sweep_phone_floor_gib=150\n")
        delivery = CrossingDelivery(base)
        delivered: set[str] = set()

        def send(command: list[str], *, input: str | None = None, text: bool,
                 capture_output: bool, timeout: float) -> subprocess.CompletedProcess[str]:
            self.assertTrue(text)
            self.assertTrue(capture_output)
            self.assertGreater(timeout, 0)
            retire_host = "local"
            if Path(command[0]).name == "ssh":
                self.assertIn("natedev", command)
                host_position = command.index("natedev")
                retire_host = command[host_position]
                remote = command[host_position + 1:]
                command = shlex.split(remote[0]) if len(remote) == 1 else remote
            recipient = command[command.index("--to") + 1]
            self.assertIn(recipient, (FLOOR_ADDRESS, "user", *replies))
            delivery.commands.append(list(command))
            if "retire" in command:
                delivery.retire_hosts.append(retire_host)
                self.assertEqual(recipient, "user")
                self.assertEqual(command[command.index("--from") + 1], "disk_floor")
                key = command[command.index("--key") + 1]
                dropped = int(key in delivery.kept_keys)
                delivery.kept_keys.discard(key)
                delivered.discard(key)
                if delivery.retire_replies:
                    reply = delivery.retire_replies.pop(0)
                    if isinstance(reply, subprocess.TimeoutExpired):
                        raise reply
                    return reply
                return subprocess.CompletedProcess(command, 0,
                    f"retired 0 queued messages\ndropped {dropped} kept pushes\nnothing to cancel\n", "")
            message = input or ""
            if recipient == "user":
                text_id = command[command.index("--text-id") + 1]
                values = dict(command[position + 1].split("=", 1)
                              for position, argument in enumerate(command) if argument == "--value")
                rendered = render(text_id, **values)
                message = rendered.title + "\n" + rendered.message
            key = command[command.index("--key") + 1] if "--key" in command else ""
            status = replies[recipient].pop(0) if replies.get(recipient) else 0
            kept = delivery.silence and recipient == "user" and status == 0
            accepted = not kept and status == 0 and (not key or key not in delivered)
            if kept:
                delivery.kept_keys.add(key)
            elif status == 0 and key:
                delivered.add(key)
            delivery.append(AlertSendAttempt(recipient, list(command), key, message, accepted,
                                             sweep.read_floor_record(sweep.floor_record_path())))
            return subprocess.CompletedProcess(command, status,
                "KEPT: silence" if kept else "SENT: fixture" if accepted else "SKIPPED: fixture", "")

        with (mock.patch.object(subprocess, "run", side_effect=send),
              mock.patch.object(sweep, "disk_floor_channels", return_value=sweep.FloorAlertChannels.NATEDEV_AND_PHONE),
              mock.patch.object(sweep, "send_floor_alert", wraps=send_floor_alert),
              mock.patch.object(sweep, "send_phone_push", wraps=fixture_send_phone_push),
              mock.patch.object(sweep, "send_holder_message", wraps=send_holder_message),
              mock.patch.object(sweep, "read_disk_measurement", return_value=sweep.UnavailableDiskMeasurement("missing")),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            yield delivery

    def finalize_crossing(self, free_gib: int, *, protected: tuple[tuple[str, int], ...] = (), removed: int = 0) -> None:
        with mock.patch.object(sweep, "free_bytes", return_value=free_gib * GIB):
            sweep.notify_floor_problem(sweep.FloorOutcome(
                tmp_sweep.CompletedSweepAssessment(0), after=free_gib * GIB, protected=protected, removed=removed),
                lint_settings=conf.read("lint"))

    @contextmanager
    def measured_output_roots(self, paths: Sequence[str]) -> Generator[None]:
        """Supply Cargo output metadata for the measured fixture paths."""
        mappings = tuple(CargoOutputRoots(Path(path).parent, Path(path), Path(path)) for path in paths)
        token = sweep.OUTPUT_ROOTS.set(sweep.CargoOutputIndex(mappings))
        try:
            yield
        finally:
            sweep.OUTPUT_ROOTS.reset(token)

    def test_crossing_sends_both_channels_once_and_rearms_only_above_the_line(self) -> None:
        with self.crossing_delivery({}) as delivery:
            _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_gib=5\nsweep_phone_rearm_minutes=0\n")
            for free, expected in ((200, 0), (140, 2), (130, 2), (150, 2), (140, 2), (151, 2), (140, 2),
                                   (155, 2), (140, 2), (160, 2), (140, 4)):
                with self.subTest(free=free, expected=expected):
                    self.finalize_crossing(free)
                    self.assertEqual(len(delivery.attempts), expected)
            self.assertEqual([attempt.recipient for attempt in delivery.attempts],
                             [FLOOR_ADDRESS, "user", FLOOR_ADDRESS, "user"])
            for recipient in (FLOOR_ADDRESS, "user"):
                keys = [attempt.key for attempt in delivery.attempts if attempt.recipient == recipient]
                self.assertNotEqual(keys[0], keys[1])

    def test_phone_floor_crossing_rearms_silently_after_the_interval(self) -> None:
        for machine in ("natedev", "Mac"):
            for event, readings in (
                ("cycle", ((0, 200, 0), (1, 149.8, 1), (2, 148.5, 1), (3, 149.9, 1),
                           (4, 148.2, 1), (5, 156, 1), (64, 156, 1), (65, 156, 1), (66, 149, 2))),
                ("margin", ((0, 200, 0), (1, 149.8, 1), (2, 150, 1), (3, 151, 1), (4, 155, 1),
                            (5, 149, 1), (6, 156, 1), (66, 156, 1), (67, 149, 2))),
                ("morning", ((0, 149.8, 1), (1, 155.23, 1), (20, 154.47, 1), (40, 150.86, 1), (120, 147.7, 1))),
                ("dip at line", ((0, 149.8, 1), (1, 156, 1), (60, 155, 1), (61, 156, 1),
                                 (120, 156, 1), (121, 149, 1))),
                ("dip below line", ((0, 149.8, 1), (1, 156, 1), (60, 154.9, 1), (61, 156, 1),
                                    (120, 156, 1), (121, 149, 1))),
            ):
                with (self.subTest(machine=machine, event=event), self.crossing_delivery({}) as delivery,
                      mock.patch.object(time, "time", return_value=time.time()) as clock,
                      mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([]))):
                    started = cast(float, clock.return_value)
                    _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_gib=5\nsweep_phone_rearm_minutes=60\n")
                    base = delivery.base
                    policy = (sweep.MacFloor((str(base),), floor_claims.ClaimSnapshot(frozenset()), base / "mirror")
                              if machine == "Mac" else sweep.NatedevFloor.CURRENT)
                    pushes: list[AlertSendAttempt] = []
                    for minute, free, expected in readings:
                        with self.subTest(minute=minute, free=free):
                            clock.return_value = started + minute * 60
                            capacity = int(free * GIB)
                            self.assertEqual(self.hold(base, 300 * GIB, [capacity, capacity],
                                                       recorded=True, policy=policy)[0], 0)
                            pushes = [attempt for attempt in delivery.attempts if attempt.recipient == "user"]
                            self.assertEqual(len(pushes), expected)
                    self.assertTrue(all(attempt.accepted for attempt in pushes))
                    self.assertIn(f"{machine} has 149.8 GiB free", pushes[0].text)
                    self.assertEqual([attempt.command[attempt.command.index("--text-id") + 1] for attempt in pushes],
                                     ["sweep.disk_floor"] * len(pushes))
                    if event in ("cycle", "margin"):
                        self.assertIn(f"{machine} has 149.0 GiB free", pushes[1].text)
                        self.assertNotEqual(pushes[0].key, pushes[1].key)

    def test_phone_floor_recovery_retires_the_fall_key(self) -> None:
        for machine in ("natedev", "Mac"):
            for event in ("sent", "failed fall", "kept fall", "kept fall retire exit 3",
                          "lost retire reply", "lost kept fall receipt"):
                replies = {"user": [3]} if event == "failed fall" else {}
                with (self.subTest(machine=machine, event=event), self.crossing_delivery(replies) as delivery,
                      mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([]))):
                    _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_gib=5\nsweep_phone_rearm_minutes=0\n")
                    delivery.silence = event in ("kept fall", "kept fall retire exit 3",
                                                 "lost retire reply", "lost kept fall receipt")
                    if event == "kept fall retire exit 3":
                        delivery.retire_replies = [subprocess.CompletedProcess(
                            [], 3, "dropped 1 kept push\n", "fixture cancel failed")]
                    elif event == "lost retire reply":
                        delivery.retire_replies = [subprocess.TimeoutExpired("retire", 1)]
                    base = delivery.base
                    policy = (sweep.MacFloor((str(base),), floor_claims.ClaimSnapshot(frozenset()), base / "mirror")
                              if machine == "Mac" else sweep.NatedevFloor.CURRENT)
                    save = sweep.write_floor_record

                    def interrupt_kept_fall_receipt(path: Path, record: sweep.FloorRecord) -> None:
                        if delivery.kept_keys:
                            raise RuntimeError("fixture stops before the kept fall receipt save")
                        save(path, record)

                    if event == "lost kept fall receipt":
                        with (mock.patch.object(sweep, "write_floor_record", side_effect=interrupt_kept_fall_receipt),
                              self.assertRaisesRegex(RuntimeError, "before the kept fall receipt save")):
                            _ = self.hold(base, 300 * GIB, [140 * GIB, 140 * GIB], recorded=True, policy=policy)
                        self.assertIs(self.saved_receipts()[1], sweep.CrossingReceipt.PENDING)
                    else:
                        self.assertEqual(self.hold(base, 300 * GIB, [140 * GIB, 140 * GIB],
                                                   recorded=True, policy=policy)[0], 0)
                    pushes = [attempt for attempt in delivery.attempts if attempt.recipient == "user"]
                    self.assertEqual(len(pushes), 1)
                    self.assertEqual(pushes[0].accepted, event == "sent")

                    for free in (156, 157, 158):
                        attempts = len(delivery.attempts)
                        self.assertEqual(self.hold(base, 300 * GIB, [free * GIB, free * GIB],
                                                   recorded=True, policy=policy)[0], 0)
                        self.assertEqual(len(delivery.attempts), attempts)
                        expected = (sweep.RetiringPhoneCrossing if event == "lost retire reply" and free == 156
                                    else sweep.AbovePhoneFloor)
                        self.assertIsInstance(self.saved_record().phone_crossing, expected)
                    retired = [command for command in delivery.commands if "retire" in command]
                    self.assertEqual(len(retired), 2 if event == "lost retire reply" else 1)
                    self.assertEqual(delivery.retire_hosts,
                                     ["natedev" if machine == "Mac" else "local"] * len(retired))
                    for command in retired:
                        self.assertEqual(command[command.index("--key") + 1], pushes[0].key)
                    self.assertEqual(delivery.kept_keys, set())

    def test_old_recovery_record_rearms_without_delivery(self) -> None:
        for receipt, retired in (("pending", False), ("pending", True), ("accepted", True)):
            with self.subTest(receipt=receipt, retired=retired), self.crossing_delivery({}) as delivery:
                _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_gib=5\nsweep_phone_rearm_minutes=60\n")
                now = time.time()
                path = sweep.floor_record_path()
                _ = path.write_text(json.dumps({
                    "measured_at": now - 60, "free_bytes": 156 * GIB, "build_cache_bytes": 0,
                    "phone_crossing": {"identity": "old-crossing", "rearm_since": now - 3601,
                                       "recovery": receipt, "retired": retired, "return_policy": "allowed"},
                }))
                expected = (sweep.AbovePhoneFloor() if retired else
                            sweep.RetiringPhoneCrossing("old-crossing", sweep.AboveRearmLine(now - 3601)))
                self.assertEqual(self.saved_record().phone_crossing, expected)
                self.finalize_crossing(156)
                self.assertIsInstance(self.saved_record().phone_crossing, sweep.AbovePhoneFloor)
                self.assertEqual(delivery.attempts, [])
                self.assertEqual(delivery.retire_hosts, [] if retired else ["local"])
                self.finalize_crossing(140)
                self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"])
                self.assertIn("sweep.disk_floor", delivery.attempts[1].command)
                self.assertNotEqual(delivery.attempts[1].key, "phone:old-crossing")

    def test_crossing_retries_only_the_channel_without_a_receipt(self) -> None:
        for failed in ("user", FLOOR_ADDRESS):
            for margin_readings, retry_free in (((), 130), ((151, 150, 155), 140)):
                with (self.subTest(failed=failed, margin_readings=margin_readings),
                      self.crossing_delivery({failed: [3, 0]}) as delivery):
                    _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_gib=5\n")
                    self.finalize_crossing(140)
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"])
                    receipts = self.saved_receipts()
                    for free in margin_readings:
                        with self.subTest(free=free):
                            self.finalize_crossing(free)
                            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"])
                            self.assertEqual(self.saved_receipts(), receipts)
                    self.finalize_crossing(retry_free)
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user", failed])
                    self.assertIn(f"{retry_free:.1f} GiB", delivery.attempts[-1].text)
                    self.finalize_crossing(120)
                    self.assertEqual(len(delivery.attempts), 3)
                    self.assertEqual(sum(attempt.accepted for attempt in delivery.attempts), 2)

        for event in ("above floor before search", "failure before search"):
            with self.subTest(event=event), self.crossing_delivery({}) as delivery:
                base = delivery.base
                tree, payload = cargo_target(base / "mirror", "copy", APP, time.time() - DAY)
                _ = (tree.parent / sweep.USE_STAMP).write_text("")
                policy = sweep.MacFloor((str(base / "mirror"),),
                    floor_claims.ClaimSnapshot(frozenset({"copy"})), base / "mirror")
                if event == "above floor before search":
                    with mock.patch.object(sweep, "free_bytes", side_effect=(320 * GIB, 140 * GIB)):
                        self.assertEqual(sweep.hold_floor(300 * GIB, False, policy=policy), 0)
                    self.assertEqual(delivery.attempts, [])
                else:
                    with mock.patch.object(sweep, "free_bytes", return_value=140 * GIB):
                        sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(1)),
                            lint_settings=conf.read("lint"), policy=policy, detail="private search failure")
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS])
                    self.assertIn("private search failure", delivery.attempts[0].text)
                    self.assertNotIn("Free disk space fell", delivery.attempts[0].text)
                pending = self.saved_record().phone_crossing
                assert isinstance(pending, sweep.OpenPhoneCrossing)
                self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.PENDING, sweep.CrossingReceipt.PENDING))
                delivery.attempts.clear()
                with (mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([])),
                      mock.patch.object(floor_claims, "read_claims", return_value=policy.claims)):
                    self.assertEqual(self.hold(base, 300 * GIB, [140 * GIB], recorded=True, policy=policy)[0], 0)
                self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"])
                self.assertIn(str(tree.parent), delivery.attempts[0].text)
                completed = self.saved_record().phone_crossing
                assert isinstance(completed, sweep.OpenPhoneCrossing)
                self.assertEqual(completed.identity, pending.identity)
                self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.ACCEPTED, sweep.CrossingReceipt.ACCEPTED))
                self.assertTrue(payload.exists())

    def test_saved_crossing_receipts_suppress_sends_after_a_restart(self) -> None:
        run = subprocess.run
        with self.crossing_delivery({}) as attempts:
            self.finalize_crossing(140)
            self.assertEqual([attempt.recipient for attempt in attempts], [FLOOR_ADDRESS, "user"])
            script = """from unittest import mock
from scripts.lint import sweep, tmp_sweep
from scripts.lib import conf
with mock.patch.object(sweep, "free_bytes", return_value=130 * sweep.GIB), mock.patch.object(sweep, "send_floor_alert") as send:
    sweep.notify_floor_problem(tmp_sweep.CompletedSweepAssessment(0), lint_settings=conf.read("lint"))
    send.assert_not_called()
"""
            result = run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2],
                         text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.finalize_crossing(130)
            self.assertEqual(len(attempts), 2)

    def test_crossing_keys_prevent_duplicate_delivery_after_an_interrupted_receipt_save(self) -> None:
        for interrupted_channel in (FLOOR_ADDRESS, "user"):
            with self.subTest(channel=interrupted_channel), self.crossing_delivery({}) as delivery:
                save = sweep.write_floor_record
                interrupted = False

                def save_receipt(path: Path, record: sweep.FloorRecord) -> None:
                    nonlocal interrupted
                    if not interrupted and any(attempt.recipient == interrupted_channel for attempt in delivery.attempts):
                        interrupted = True
                        raise RuntimeError("fixture stops before the receipt save")
                    save(path, record)

                with mock.patch.object(sweep, "write_floor_record", side_effect=save_receipt):
                    with self.assertRaisesRegex(RuntimeError, "before the receipt save"):
                        self.finalize_crossing(140)
                self.assertTrue(interrupted)
                self.finalize_crossing(130)
                self.finalize_crossing(120)
                self.assertEqual([attempt.recipient for attempt in delivery.attempts if attempt.accepted], [FLOOR_ADDRESS, "user"])
                for recipient in (FLOOR_ADDRESS, "user"):
                    selected = [attempt for attempt in delivery.attempts if attempt.recipient == recipient]
                    self.assertTrue(selected)
                    keys = [attempt.key for attempt in selected]
                    commands = [attempt.command for attempt in selected]
                    self.assertEqual(len(set(keys)), 1)
                    for command in commands:
                        self.assertGreaterEqual(float(command[command.index("--repeat-minutes") + 1]), 60)

                for attempt in delivery.attempts:
                    saved = attempt.saved_record
                    self.assertIsInstance(saved, sweep.FloorRecord)
                    assert isinstance(saved, sweep.FloorRecord)
                    self.assertIsInstance(saved.phone_crossing, sweep.OpenPhoneCrossing)
                    assert isinstance(saved.phone_crossing, sweep.OpenPhoneCrossing)
                    self.assertIn(saved.phone_crossing.identity, attempt.key)

    def test_unsaved_crossing_identity_suppresses_phone_but_still_attempts_natedev(self) -> None:
        with self.crossing_delivery({}) as delivery:
            with mock.patch.object(sweep, "write_floor_record", side_effect=OSError(errno.ENOSPC, "fixture full")):
                self.finalize_crossing(140)
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS])

    def test_old_open_crossing_sends_its_first_phone_push_without_another_natedev_alert(self) -> None:
        with self.crossing_delivery({}) as delivery:
            path = sweep.floor_record_path()
            _ = path.write_text(json.dumps({
                "measured_at": time.time() - 60, "free_bytes": 140 * GIB,
                "build_cache_bytes": 0, "last_alert_at": None, "last_push_at": None,
                "phone_crossing": "under_pushed", "failure": "none",
            }))
            self.finalize_crossing(140)
            self.finalize_crossing(130)
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], ["user"])

    def test_failure_alerts_never_send_a_phone_push_for_any_scope(self) -> None:
        with self.crossing_delivery({}) as delivery:
            scopes = (sweep.FloorFailureScope.FILESYSTEM,
                      sweep.WorkspaceFailureScope(("/private/workspace",)),
                      sweep.TemporarySweepFailureScope())
            with mock.patch.object(sweep, "free_bytes", return_value=200 * GIB):
                for scope in scopes:
                    sweep.notify_floor_problem(tmp_sweep.CompletedSweepAssessment(1),
                                               detail="private failure", scope=scope, lint_settings=conf.read("lint"))
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS] * 3)
            self.assertTrue(all("private failure" in attempt.text for attempt in delivery.attempts))

    def test_failed_low_space_assessment_defers_phone_until_a_successful_assessment(self) -> None:
        with self.crossing_delivery({}) as delivery:
            with mock.patch.object(sweep, "free_bytes", return_value=140 * GIB):
                for status in (1, 1):
                    sweep.notify_floor_problem(tmp_sweep.CompletedSweepAssessment(status),
                                               detail="private failed pass", lint_settings=conf.read("lint"))
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS])
            self.assertIn("private failed pass", delivery.attempts[0].text)
            self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.ACCEPTED, sweep.CrossingReceipt.PENDING))
            self.finalize_crossing(140)
            self.finalize_crossing(130)
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"])
            self.assertNotIn("private failed pass", delivery.attempts[1].text)

    def test_disk_floor_push_body_has_one_recommendation_without_folder_lines(self) -> None:
        kind = sweep.FolderChoiceKind
        for state, choices, expected in (
            ("trash", sweep.AvailableFolderChoices((
                sweep.FolderChoice("~/.local/share/Trash", 26 * GIB, kind.TRASH),
                sweep.FolderChoice("/private/second", 12 * GIB, kind.OTHER),
            )), "Delete ~/.local/share/Trash (recommended): this frees 26.0 GiB, which covers the 10.0 GiB shortfall."),
            ("protected", sweep.AvailableFolderChoices((
                sweep.FolderChoice("/private/protected", 27 * GIB, kind.PROTECTED),
            )), "Review /private/protected first (recommended): deleting it frees 27.0 GiB, which covers the 10.0 GiB shortfall."),
            ("scratch", sweep.AvailableFolderChoices((
                sweep.FolderChoice("/private/scratch", 26 * GIB, kind.SCRATCH),
            )), "Review /private/scratch first (recommended): deleting it frees 26.0 GiB, which covers the 10.0 GiB shortfall."),
            ("other", sweep.AvailableFolderChoices((
                sweep.FolderChoice("/private/other", 26 * GIB, kind.OTHER),
            )), "Review /private/other first (recommended): deleting it frees 26.0 GiB, which covers the 10.0 GiB shortfall."),
            ("insufficient", sweep.InsufficientFolderChoices((
                sweep.FolderChoice("/private/largest", 6 * GIB, kind.OTHER),
                sweep.FolderChoice("/private/second", 2 * GIB, kind.OTHER),
            )), "The largest folder is /private/largest at 6.0 GiB. Deleting it frees only part of the 10.0 GiB shortfall; the disk-floor-alerts duty notice lists every folder."),
            ("unavailable", sweep.UNAVAILABLE_FOLDER_CHOICES,
             "Folder sizes are unknown. Measure (recommended): natedev lists folder sizes, then you choose. Delete nothing: free space stays low."),
        ):
            for machine in sweep.FloorMachine:
                with self.subTest(state=state, machine=machine):
                    push = sweep.disk_floor_push(140 * GIB, 150 * GIB, choices, machine=machine)
                    self.assertEqual(push.title, f"{machine.value} disk is low; {machine.value} tests can fail")
                    self.assertEqual(push.body, f"{machine.value} has 140.0 GiB free, below the 150.0 GiB alert line, "
                                     + f"so {machine.value} test builds can fail. " + expected)
                    assert isinstance(push.action, ActionRequired)
                    self.assertEqual(push.action.text,
                        "In the natedev Claude session, reply measure or delete nothing." if state == "unavailable"
                        else f"In the natedev Claude session, say which {machine.value} folders to delete.")

    def test_crossing_session_keeps_trash_and_scratch_effects(self) -> None:
        for folder, effect, recommendation, age in (
            ("/private/Trash", "Deleting it removes discarded files.",
             "Delete /private/Trash (recommended): this frees 26.0 GiB, which covers the 10.0 GiB shortfall.", 0),
            ("/private/scratch/work", "Deleting it removes temporary work; check for work you still need.",
             "Review /private/scratch/work first (recommended): deleting it frees 26.0 GiB, which covers the 10.0 GiB shortfall.", 0),
            ("/private/run/scratch/work", "Deleting it removes its contents; their use is unknown.",
             "Review /private/run/scratch/work first (recommended): deleting it frees 26.0 GiB, which covers the 10.0 GiB shortfall.", 0),
            ("/private/daily", "Deleting it removes its contents; their use is unknown.",
             "Review /private/daily first (recommended): deleting it frees 26.0 GiB, which covers the 10.0 GiB shortfall.", 26 * 3600),
            ("/private/missed", "Deleting it removes its contents; their use is unknown.", "", 100801),
        ):
            # Only the configured scratch root names temporary work, not any "scratch" path part.
            with (self.subTest(folder=folder, age=age), self.crossing_delivery({}) as delivery,
                  mock.patch.dict(os.environ, {copy_record.ROOT_ENV: "/private/scratch"})):
                _ = write_config_fixture(conf.path("lint"), "sweep_snapshot_max_age_seconds=100800\n")
                now = time.time()
                measurement = sweep.AvailableDiskMeasurement(datetime.fromtimestamp(now - age, UTC), sweep.NoEarlierDiskMeasurement(), [
                    sweep.OutsideCacheDirectory(folder, 26 * GIB, 0, sweep.NoLargestGrowingChild()),
                ], 0)
                with (self.measured_output_roots((folder,)),
                      mock.patch.object(sweep, "read_disk_measurement", return_value=measurement)):
                    self.finalize_crossing(140)
                message = delivery.attempts[0].text
                if age > 100800:
                    self.assertNotIn(folder, message)
                    self.assertIn("Folder sizes are unknown.", message)
                    self.assertIn("Folder sizes are unknown.", phone_text(delivery.attempts))
                    details = sweep.disk_measurement_lines(
                        measurement, 0, 0, now, False, 100, lint_settings=conf.read("lint"))
                    self.assertIn("stale", "\n".join(details))
                    continue
                self.assertNotIn("stale", "\n".join(sweep.disk_measurement_lines(
                    measurement, 0, 0, now, False, 100, lint_settings=conf.read("lint"))))
                lines = [
                    "Free disk space fell below the 150.0 GiB alert line. 140.0 GiB remains.",
                    "The cleanup run freed nothing.",
                    f"{folder}: holds 26.0 GiB. {effect}",
                    recommendation,
                    "Delete nothing: builds can fail when the disk is full.",
                    "natedev checks your choice before it deletes anything.",
                ]
                self.assertEqual(message.splitlines(), lines)
                self.assertIn(recommendation, phone_text(delivery.attempts))

    def test_unavailable_crossing_measurement_names_no_folder(self) -> None:
        stale = sweep.AvailableDiskMeasurement(
            datetime.fromtimestamp(time.time() - 600, UTC), sweep.NoEarlierDiskMeasurement(), [
                sweep.OutsideCacheDirectory("/private/stale-choice", 200 * GIB, 0, sweep.NoLargestGrowingChild()),
            ], 0)
        measurements = [sweep.UnavailableDiskMeasurement(reason) for reason in ("missing", "unreadable", "old shape")]
        for measurement in [*measurements, stale]:
            with self.subTest(measurement=measurement), self.crossing_delivery({}) as delivery:
                _ = write_config_fixture(conf.path("lint"), "sweep_snapshot_max_age_seconds=60\n")
                with mock.patch.object(sweep, "read_disk_measurement", return_value=measurement):
                    self.finalize_crossing(140)
                text = phone_text(delivery.attempts)
                self.assertIn("In the natedev Claude session, reply measure or delete nothing.", text)
                self.assertIn("Folder sizes are unknown. Measure (recommended): natedev lists folder sizes, then you choose. Delete nothing: free space stays low.", text)
                self.assertNotIn("/", text)
                message = delivery.attempts[0].text
                self.assertNotIn("/private/stale-choice", message)
                self.assertNotIn("If the disk fills, builds fail.", message)
                lines = [
                    "Free disk space fell below the 150.0 GiB alert line. 140.0 GiB remains.",
                    "The cleanup run freed nothing.",
                    "Folder sizes are unknown.",
                    "",
                    "Measure first (recommended): natedev lists folder sizes, then you choose what to delete.",
                    "",
                    "Delete nothing: the disk stays low and builds can fail.",
                    "natedev checks your choice before it deletes anything.",
                ]
                self.assertEqual(message.splitlines(), lines)

    def test_floor_check_sends_one_outage_notice_per_low_disk_episode(self) -> None:
        with self.crossing_delivery({OUTAGE_ADDRESS: []}) as delivery:
            _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_gib=5\nsweep_phone_rearm_minutes=0\n")
            # Six passes 600 s apart stay low, one pass rises above the rearm line, then the disk falls again.
            for free, expected in ((140, 1), (130, 1), (120, 1), (100, 1), (149, 1), (152, 1), (160, 1), (140, 2)):
                with self.subTest(free=free), mock.patch.object(sweep, "free_bytes", return_value=free * GIB):
                    sweep.check_floor(lint_settings=conf.read("lint"))
                    self.assertEqual(len(delivery.attempts), expected)
        self.assertEqual({attempt.recipient for attempt in delivery.attempts}, {OUTAGE_ADDRESS})
        lines = delivery.attempts[0].text.splitlines()
        self.assertIn("Free disk space fell below the 150.0 GiB alert line. 140.0 GiB remains.", lines[0])
        self.assertNotIn("The cleanup run freed nothing.", lines)

    def test_floor_check_above_the_line_sends_nothing(self) -> None:
        with (self.crossing_delivery({}) as delivery,
              mock.patch.object(sweep, "free_bytes", return_value=200 * GIB)):
            sweep.check_floor(lint_settings=conf.read("lint"))
        self.assertEqual(delivery.attempts, [])

    def test_crossing_recommends_one_measured_choice_that_frees_the_shortfall(self) -> None:
        for machine, links in (("natedev", "none"), ("Mac", "none"),
                               ("Mac", "external"), ("Mac", "internal"),
                               ("Mac", "held-next"), ("Mac", "held-insufficient"),
                               ("Mac", "held-only"), ("natedev", "held-next"),
                               ("Mac", "nested-target"), ("Mac", "held-nested-target"),
                               ("Mac", "symlink-target"),
                               ("Mac", "source checkout"), ("natedev", "source checkout"),
                               ("Mac", "checkout target root"), ("natedev", "checkout target root"),
                               ("Mac", "recorded checkout target root"), ("natedev", "recorded checkout target root"),
                               ("Mac", "git checkout target root"), ("natedev", "git checkout target root"),
                               ("Mac", "recorded git checkout target root"), ("natedev", "recorded git checkout target root")):
            # Each subtest removes its folder at its end. Kept, the fallocate files of all subtests fill /dev/shm.
            with (self.subTest(machine=machine, links=links), ExitStack() as subtest,
                  self.crossing_delivery({}, subtest) as delivery):
                # The fixture paths are under TMPDIR, so their length varies. This test checks the choice
                # text, not the length fit, so neither limit may drop a folder line.
                _ = write_config_fixture(conf.path("lint"), "sweep_message_limit=100000\nsweep_push_text_limit=100000\n")
                held_targets: tuple[str, ...] = ()
                if machine == "Mac":
                    root = delivery.base / "rust"
                    large = root / "large"
                    small = root / "small"
                    if "nested-target" in links or links == "symlink-target":
                        large = large / "target"
                        small = small / "target"
                    _ = write(large / "output", 64 * 1024 * 1024)
                    _ = write(small / "output", 16 * 1024 * 1024)
                    _ = write(large / sweep.RUSTC_INFO, 0)
                    _ = write(small / sweep.RUSTC_INFO, 0)
                    if "nested-target" in links or links == "symlink-target":
                        for target in (large, small):
                            _ = (target.parent / "Cargo.toml").write_text(
                                '[package]\nname="fixture"\nversion="0.1.0"\n')
                    if links == "symlink-target":
                        outside = delivery.base / "outside"
                        _ = large.rename(outside)
                        large.symlink_to(outside, target_is_directory=True)
                    free = 150 * GIB - SIZE
                    large_size, small_size = "0.1 GiB", "0.0 GiB"
                    measurement = sweep.UnavailableDiskMeasurement("missing")
                    if links == "external":
                        os.link(large / "output", small / "shared-output")
                        _ = write(large / "private-output", 32 * 1024 * 1024)
                        free = 150 * GIB - 64 * 1024 * 1024
                        large_size = "0.0 GiB"
                    elif links == "internal":
                        _ = write(large / "output", 96 * 1024 * 1024)
                        (large / "deps").mkdir()
                        os.link(large / "output", large / "deps" / "output")
                        free = 150 * GIB - 96 * 1024 * 1024
                    elif links == "held-insufficient":
                        free = 120 * GIB
                        large_size, small_size = "180.0 GiB", "20.0 GiB"
                else:
                    large = (delivery.base / "large" if links == "held-next" or "checkout" in links
                             else Path("/tmp/claude/large/target"))
                    small = (delivery.base / "small" if links == "held-next" or "checkout" in links
                             else Path("/tmp/claude/small/target"))
                    free = 140 * GIB
                    large_size, small_size = "180.0 GiB", "20.0 GiB"
                    measurement = sweep.AvailableDiskMeasurement(datetime.now(UTC), sweep.NoEarlierDiskMeasurement(), [
                        sweep.OutsideCacheDirectory(str(large), 180 * GIB, 0, sweep.NoLargestGrowingChild()),
                        sweep.OutsideCacheDirectory(str(small), 20 * GIB, 0, sweep.NoLargestGrowingChild()),
                    ], 0)
                checkout = large.parent / "cargo-liner"
                if "checkout" in links:
                    _ = write(checkout / "src" / "lib.rs", 96 * 1024 * 1024)
                    if "git checkout" in links:
                        if links.startswith("recorded "):
                            _ = (checkout / ".git").write_text("gitdir: ../git-metadata\n")
                        else:
                            _ = write(checkout / ".git" / "HEAD", 0)
                    else:
                        _ = (checkout / "Cargo.toml").write_text(
                            '[package]\nname="cargo-liner"\nversion="0.1.0"\n')
                    _ = write(checkout / "target" / sweep.RUSTC_INFO, 0)
                    _ = write(checkout / "target" / "debug" / "output")
                    if links != "source checkout":
                        _ = write(checkout / sweep.RUSTC_INFO, 0)
                    if isinstance(measurement, sweep.AvailableDiskMeasurement):
                        measurement.directories.append(sweep.OutsideCacheDirectory(
                            str(checkout), 220 * GIB, 0, sweep.NoLargestGrowingChild()))
                if links.startswith("held-"):
                    held_targets = (str(large if "nested-target" in links else large / "target"),)
                    if links == "held-only":
                        held_targets += (str(small / "target"),)
                mac_measurement = (mock.patch.object(sweep, "mac_folder_measurement", return_value=sweep.CurrentMacFolders((
                    sweep.FolderChoice(str(large), 180 * GIB, sweep.FolderChoiceKind.OTHER),
                    sweep.FolderChoice(str(small), 20 * GIB, sweep.FolderChoiceKind.OTHER),
                ))) if links == "held-insufficient" else nullcontext())
                measured_roots = (str(large), str(small))
                if links.startswith("recorded "):
                    measured_roots += (str(checkout),)
                output_metadata = (self.measured_output_roots(measured_roots)
                                   if machine == "natedev" or links.startswith("recorded ") else nullcontext())
                with (mock.patch.object(sweep, "read_disk_measurement", return_value=measurement),
                      mock.patch.object(sweep, "folder_choices", wraps=sweep.folder_choices) as choices,
                      mac_measurement, output_metadata):
                    if machine == "Mac":
                        measurement_root = (large.parent.parent
                                            if "nested-target" in links or links == "symlink-target" else large.parent)
                        policy = sweep.MacFloor((str(measurement_root),), floor_claims.ClaimSnapshot(frozenset()),
                                                measurement_root / "mirror")
                        with mock.patch.object(sweep, "free_bytes", return_value=free):
                            sweep.notify_floor_problem(sweep.FloorOutcome(
                                tmp_sweep.CompletedSweepAssessment(0), after=free, removed=2 * GIB,
                                held_targets=held_targets, targets=sweep.SearchedFloorTargets((str(large), str(small)))),
                                lint_settings=conf.read("lint"), policy=policy)
                    elif held_targets:
                        with mock.patch.object(sweep, "free_bytes", return_value=free):
                            sweep.notify_floor_problem(sweep.FloorOutcome(
                                tmp_sweep.CompletedSweepAssessment(0), after=free, removed=2 * GIB,
                                held_targets=held_targets), lint_settings=conf.read("lint"))
                    else:
                        self.finalize_crossing(140, removed=2 * GIB)
                choices.assert_called_once()
                shortfall = gib(150 * GIB - free)
                if links == "held-only":
                    recommendation = ("Every measured folder holds output a build is using. "
                                      "The sweep frees it when the build ends.")
                elif links == "held-insufficient":
                    recommendation = (f"The largest folder is {small} at {small_size}. "
                                      + f"Deleting it frees only part of the {shortfall} shortfall.")
                elif links in ("held-next", "held-nested-target", "symlink-target"):
                    recommendation = (f"Review {small} first (recommended): deleting it frees {small_size}, "
                                      + f"which covers the {shortfall} shortfall.")
                elif links == "external":
                    recommendation = (f"The largest folder is {large} at {large_size}. "
                                      + f"Deleting it frees only part of the {shortfall} shortfall.")
                else:
                    recommendation = (f"Review {large} first (recommended): deleting it frees {large_size}, "
                                      + f"which covers the {shortfall} shortfall.")
                text = phone_text(delivery.attempts)
                if "checkout" in links:
                    self.assertNotIn(str(large.parent / "cargo-liner"), text)
                    self.assertNotIn(str(large.parent / "cargo-liner"), delivery.attempts[0].text)
                if links in ("external", "held-insufficient"):
                    self.assertNotIn("which covers", text)
                    self.assertIn(recommendation[:-1] + "; the disk-floor-alerts duty notice lists every folder.", text)
                else:
                    self.assertIn(recommendation, text)
                if links.startswith("held-"):
                    self.assertNotIn(f"Review {large} first (recommended)", text)
                elif links != "symlink-target":
                    self.assertNotIn(str(small), text)
                if links == "symlink-target":
                    self.assertNotIn(str(large), text)
                if links == "held-only":
                    self.assertIn("In the natedev Claude session, reply delete nothing.", text)
                else:
                    self.assertIn(f"In the natedev Claude session, say which {machine} folders to delete.", text)
                message = delivery.attempts[0].text
                held_effect = "A build is using output inside it; deleting it can break that build."
                other_effect = "Deleting it removes its contents; their use is unknown."
                lines = [
                    f"Free disk space fell below the 150.0 GiB alert line. {gib(free)} remains."
                    + (" This is the Mac disk." if machine == "Mac" else ""),
                    "Cleanup removed 2.0 GiB.",
                    *([f"{large}: holds {large_size}. " + (held_effect if held_targets else other_effect)]
                      if links != "symlink-target" else []),
                    *([f"{small}: holds {small_size}. " + (held_effect if links == "held-only" else other_effect)]
                      if links not in ("none", "internal", "nested-target") and "checkout" not in links else []),
                    recommendation,
                    "Delete nothing: builds can fail when the disk is full.",
                    "natedev checks your choice before it deletes anything.",
                ]
                self.assertEqual(message.splitlines(), lines)
                if links in ("none", "internal", "nested-target"):
                    self.assertNotIn(str(small), message)

    def test_crossing_names_the_largest_choice_when_no_choice_frees_enough(self) -> None:
        with self.crossing_delivery({}) as delivery:
            _ = write_config_fixture(conf.path("lint"), "sweep_message_limit=1024\n")
            _ = write_config_fixture(conf.path("lint"), "sweep_alert_folder_count=5\n")
            measurement = sweep.AvailableDiskMeasurement(datetime.now(UTC), sweep.NoEarlierDiskMeasurement(), [
                sweep.OutsideCacheDirectory("/tmp/claude/largest", 60 * GIB, 0, sweep.NoLargestGrowingChild()),
                sweep.OutsideCacheDirectory("/tmp/claude/small/target", 20 * GIB, 0, sweep.NoLargestGrowingChild()),
                sweep.OutsideCacheDirectory("/tmp/claude/fifth", 5 * GIB, 0, sweep.NoLargestGrowingChild()),
                sweep.OutsideCacheDirectory("/tmp/claude/third", 10 * GIB, 0, sweep.NoLargestGrowingChild()),
                sweep.OutsideCacheDirectory("/tmp/claude/fourth", 8 * GIB, 0, sweep.NoLargestGrowingChild()),
            ], 0)
            with (self.measured_output_roots(tuple(item.path for item in measurement.directories)),
                  mock.patch.object(sweep, "read_disk_measurement", return_value=measurement)):
                self.finalize_crossing(0)
            recommendation = ("The largest folder is /tmp/claude/largest at 60.0 GiB. "
                              "Deleting it frees only part of the 150.0 GiB shortfall; the disk-floor-alerts duty notice lists every folder.")
            text = phone_text(delivery.attempts)
            self.assertIn(recommendation, text)
            self.assertIn("In the natedev Claude session, say which natedev folders to delete.", text)
            self.assertNotIn("/tmp/claude/small/target", text)
            message = delivery.attempts[0].text
            session_fact = ("The largest folder is /tmp/claude/largest at 60.0 GiB. "
                            "Deleting it frees only part of the 150.0 GiB shortfall.")
            self.assertIn("The cleanup run freed nothing.", message)
            self.assertIn("/tmp/claude/largest: holds 60.0 GiB", message)
            self.assertIn("/tmp/claude/small/target: holds 20.0 GiB", message)
            self.assertLess(message.index("/tmp/claude/largest"), message.index("/tmp/claude/small/target"))
            lines = [
                "Free disk space fell below the 150.0 GiB alert line. 0.0 GiB remains.",
                "The cleanup run freed nothing.",
                "/tmp/claude/largest: holds 60.0 GiB. Deleting it removes its contents; their use is unknown.",
                "/tmp/claude/small/target: holds 20.0 GiB. Deleting it removes its contents; their use is unknown.",
                "/tmp/claude/third: holds 10.0 GiB. Deleting it removes its contents; their use is unknown.",
                "/tmp/claude/fourth: holds 8.0 GiB. Deleting it removes its contents; their use is unknown.",
                "/tmp/claude/fifth: holds 5.0 GiB. Deleting it removes its contents; their use is unknown.",
                session_fact,
                "Delete nothing: builds can fail when the disk is full.",
                "natedev checks your choice before it deletes anything.",
            ]
            self.assertEqual(message.splitlines(), lines)
            self.assertNotIn("the natedev session lists every folder", message)

        for event, shortfall, shown in (
            ("covering", 10, ("largest", "second")),
            ("count limit", 15, ("largest", "second", "third")),
            ("long path", 10, ("largest",)),
            ("text limit", 10, ("largest",)),
            ("recommendation exceeds limit", 10, ()),
            ("overlapping targets", 150, ("largest", "third")),
        ):
            with self.subTest(event=event), self.crossing_delivery({}) as delivery:
                _ = write_config_fixture(conf.path("lint"),
                    "sweep_alert_folder_count=3\nsweep_message_limit=1024\nsweep_message_path_widths=80 40\n")
                paths = {name: f"/private/folder-list/{name}"
                         for name in ("largest", "second", "third", "fourth", "fifth", "empty")}
                if event in ("long path", "text limit"):
                    segment_size = 100 if event == "long path" else 115
                    paths["largest"] = "/private/" + "a" * segment_size + "/" + "b" * segment_size + "/largest"
                if event == "text limit":
                    paths["second"] = "/private/" + "c" * 115 + "/" + "d" * 115 + "/second"
                if event == "recommendation exceeds limit":
                    paths["largest"] = "/private/" + "/".join(letter * 200 for letter in "abcdef") + "/largest"
                sizes = {"largest": 20 if event in ("long path", "recommendation exceeds limit") else 6,
                         "second": 4, "third": 3, "fourth": 2, "fifth": 1, "empty": 0}
                if event == "overlapping targets":
                    paths["second"] = paths["largest"] + "/nested/target"
                    sizes.update(largest=100, second=90, third=80)
                measurement = sweep.AvailableDiskMeasurement(datetime.now(UTC), sweep.NoEarlierDiskMeasurement(), [
                    sweep.OutsideCacheDirectory(paths[name], sizes[name] * GIB, 0, sweep.NoLargestGrowingChild())
                    for name in ("empty", "fifth", "third", "largest", "fourth", "second")
                ], 0)
                with (self.measured_output_roots(tuple(paths.values())),
                      mock.patch.object(sweep, "read_disk_measurement", return_value=measurement)):
                    if event == "overlapping targets":
                        policy = sweep.MacFloor((str(delivery.base),), floor_claims.ClaimSnapshot(frozenset()),
                                                delivery.base / "mirror")
                        folders = sweep.CurrentMacFolders(tuple(sweep.folder_choice(item.path, item.bytes)
                                                                for item in measurement.directories))
                        with (mock.patch.object(sweep, "mac_folder_measurement", return_value=folders),
                              mock.patch.object(sweep, "free_bytes", return_value=0)):
                            sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(0),
                                targets=sweep.SearchedFloorTargets(paths.values())), lint_settings=conf.read("lint"), policy=policy)
                    else:
                        self.finalize_crossing(150 - shortfall)
                message = delivery.attempts[0].text
                if event == "recommendation exceeds limit":
                    self.assertLessEqual(len(message), conf.read("lint").whole("sweep_message_limit"))
                    self.assertIn("Folder sizes are unknown.", message)
                self.assertEqual([line.split(": holds ")[0] for line in message.splitlines() if ": holds " in line],
                                 [paths[name] for name in shown])
                for name, path in paths.items():
                    if name in shown:
                        self.assertIn(path, message)
                    else:
                        self.assertNotIn(path, message)
                self.assertNotIn("…", message)
                self.assertLessEqual(len(message), conf.read("lint").whole("sweep_message_limit"))
                if event == "long path":
                    self.assertIn(paths["largest"], phone_text(delivery.attempts))
                    self.assertNotIn("…", phone_text(delivery.attempts))

    def test_crossing_labels_protected_sizes_without_a_holder(self) -> None:
        with self.crossing_delivery({}) as delivery:
            protected = (("/private/protected", 27 * GIB),)
            with self.measured_output_roots(tuple(item[0] for item in protected)):
                self.finalize_crossing(140, protected=protected)
            self.assertEqual(len(delivery.attempts), 2)
            for attempt in delivery.attempts:
                self.assertIn("/private/protected", attempt.text)
                self.assertIn("27.0 GiB", attempt.text)
                self.assertNotIn("in use", attempt.text)
                self.assertNotIn("pid ", attempt.text)
            recommendation = ("Review /private/protected first (recommended): deleting it frees 27.0 GiB, "
                              "which covers the 10.0 GiB shortfall.")
            self.assertIn(recommendation, phone_text(delivery.attempts))
            self.assertIn("In the natedev Claude session, say which natedev folders to delete.", phone_text(delivery.attempts))
            message = delivery.attempts[0].text
            self.assertIn("It is protected", message)
            self.assertIn("The cleanup run freed nothing.", message)
            self.assertIn("holds 27.0 GiB", message)
            self.assertRegex(message, r"(?i)(no build record|no recorded evidence)")
            self.assertIn(recommendation, message)
            self.assertIn("Delete nothing: builds can fail when the disk is full.", message)
            self.assertLess(message.index(recommendation), message.index("Delete nothing:"))
            self.assertNotIn("Keep it", message)
            self.assertEqual(message.count("Review "), 1)
            self.assertEqual(sweep.floor_holders({"/private/protected": sweep.NoRecordedEvidence("/private/protected")},
                                                {"/private/protected": 27 * GIB}), [])

    def test_measured_target_folder_has_no_cargo_or_rebuild_claim(self) -> None:
        for name in ("unknown", "rebuild-Cargo-compiled"):
            with self.subTest(name=name), self.crossing_delivery({}) as delivery:
                folder = str(delivery.base / name / "target")
                _ = write(Path(folder) / sweep.RUSTC_INFO, 0)
                measurement = sweep.AvailableDiskMeasurement(datetime.now(UTC), sweep.NoEarlierDiskMeasurement(), [
                    sweep.OutsideCacheDirectory(folder, 26 * GIB, 0, sweep.NoLargestGrowingChild()),
                ], 0)
                with mock.patch.object(sweep, "read_disk_measurement", return_value=measurement):
                    self.finalize_crossing(140)
                for attempt in delivery.attempts:
                    self.assertIn(folder, attempt.text)
                    text = attempt.text.replace(folder, "")
                    self.assertNotIn("Cargo", text)
                    self.assertNotIn("compiled", text)
                    self.assertNotIn("rebuild", text)
                message = delivery.attempts[0].text
                self.assertIn("holds 26.0 GiB", message)
                self.assertIn("their use is unknown", message)

    def test_failure_after_an_interrupted_crossing_receipt_uses_no_crossing_key(self) -> None:
        for crossing_start, failure_free in (("interrupted receipt", 140), ("failed delivery", 151)):
            replies: dict[str, list[int]] = {} if crossing_start == "interrupted receipt" else {FLOOR_ADDRESS: [3]}
            with self.subTest(crossing_start=crossing_start), self.crossing_delivery(replies) as delivery:
                _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_gib=5\n")
                if crossing_start == "interrupted receipt":
                    save = sweep.write_floor_record

                    def stop_after_send(path: Path, record: sweep.FloorRecord) -> None:
                        if delivery.attempts:
                            raise RuntimeError("fixture stops before receipt save")
                        save(path, record)

                    with mock.patch.object(sweep, "write_floor_record", side_effect=stop_after_send):
                        with self.assertRaisesRegex(RuntimeError, "before receipt save"):
                            self.finalize_crossing(140)
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS])
                    self.assertTrue(delivery.attempts[0].accepted)
                else:
                    self.finalize_crossing(140)
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"])
                    self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.PENDING, sweep.CrossingReceipt.ACCEPTED))
                replies[FLOOR_ADDRESS] = [3, 0]
                with mock.patch.object(sweep, "free_bytes", return_value=failure_free * GIB):
                    for expected in (sweep.FailurePending, sweep.FailureReported):
                        sweep.notify_floor_problem(tmp_sweep.CompletedSweepAssessment(1),
                            detail="new failed pass", lint_settings=conf.read("lint"))
                        attempt = delivery.attempts[-1]
                        self.assertEqual(attempt.key, "")
                        self.assertIn("new failed pass", attempt.text)
                        self.assertIsInstance(self.saved_record().failure, expected)
                        if crossing_start == "failed delivery":
                            self.assertNotIn("Free disk space fell", attempt.text)
                            self.assertEqual(self.saved_receipts(),
                                             (sweep.CrossingReceipt.PENDING, sweep.CrossingReceipt.ACCEPTED))
                if crossing_start == "interrupted receipt":
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS] * 3)
                    self.assertEqual([attempt.accepted for attempt in delivery.attempts], [True, False, True])
                else:
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts],
                                     [FLOOR_ADDRESS, "user", FLOOR_ADDRESS, FLOOR_ADDRESS])
                    self.assertEqual([attempt.accepted for attempt in delivery.attempts], [False, True, False, True])
                    before_retry = len(delivery.attempts)
                    self.finalize_crossing(140)
                    self.finalize_crossing(130)
                    self.assertEqual([attempt.recipient for attempt in delivery.attempts[before_retry:]], [FLOOR_ADDRESS])
                    retry = delivery.attempts[before_retry]
                    self.assertTrue(retry.accepted)
                    self.assertIn("Free disk space fell", retry.text)
                    self.assertIn("140.0 GiB remains", retry.text)
                    self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.ACCEPTED, sweep.CrossingReceipt.ACCEPTED))

    def test_unsaved_crossings_use_one_fixed_natedev_key_and_no_phone(self) -> None:
        with self.crossing_delivery({}) as delivery:
            with mock.patch.object(sweep, "write_floor_record", side_effect=OSError(errno.ENOSPC, "fixture full")):
                self.finalize_crossing(140)
                self.finalize_crossing(130)
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, FLOOR_ADDRESS])
            self.assertEqual([attempt.key for attempt in delivery.attempts], ["natedev:unsaved-crossing"] * 2)
            self.assertEqual(sum(attempt.accepted for attempt in delivery.attempts), 1)
            interval = conf.read("lint").number("sweep_alert_interval_seconds") / 60
            for attempt in delivery.attempts:
                self.assertEqual(float(attempt.command[attempt.command.index("--repeat-minutes") + 1]), interval)

    def test_disk_floor_push_fit_falls_back_at_each_limit(self) -> None:
        _ = self.base()
        choices = sweep.AvailableFolderChoices((
            sweep.FolderChoice("/private/" + "large" * 60, 180 * GIB, sweep.FolderChoiceKind.OTHER),
            sweep.FolderChoice("/private/small", 20 * GIB, sweep.FolderChoiceKind.OTHER),
        ))
        named = sweep.disk_floor_push(140 * GIB, 150 * GIB, choices)
        unavailable = sweep.disk_floor_push(140 * GIB, 150 * GIB, sweep.UNAVAILABLE_FOLDER_CHOICES)
        for state, selected, rendered, fallback in (
            ("measured", choices, named, unavailable),
            ("unavailable", sweep.UNAVAILABLE_FOLDER_CHOICES, unavailable, sweep.NO_PHONE_ALERT),
        ):
            for offset in (-1, 0, 1):
                with self.subTest(state=state, offset=offset), redirect_stderr(io.StringIO()):
                    _ = write_config_fixture(conf.path("lint"), f"sweep_push_text_limit={len(rendered.phone_message) + offset}\n")
                    push = sweep.fit_disk_floor_push(140 * GIB, 150 * GIB, selected, lint_settings=conf.read("lint"))
                    self.assertEqual(push, rendered if offset == 1 else fallback)

    def test_protected_recommendation_names_its_folder_among_several_choices(self) -> None:
        with self.crossing_delivery({}) as delivery:
            _ = write_config_fixture(conf.path("lint"), "sweep_push_text_limit=500\n")
            with self.measured_output_roots(("/private/larger", "/private/smaller")):
                self.finalize_crossing(140, protected=(("/private/larger", 27 * GIB), ("/private/smaller", 20 * GIB)))
            recommendation = ("Review /private/larger first (recommended): deleting it frees 27.0 GiB, "
                              "which covers the 10.0 GiB shortfall.")
            text = phone_text(delivery.attempts)
            self.assertIn(recommendation, text)
            self.assertNotIn("/private/smaller", text)
            message = delivery.attempts[0].text
            self.assertIn("/private/larger: holds 27.0 GiB", message)
            self.assertNotIn("/private/smaller", message)
            self.assertIn(recommendation, message)
            self.assertNotIn("Delete it (recommended)", message)
            self.assertEqual(sweep.floor_holders({path: sweep.NoRecordedEvidence(path) for path in
                ("/private/larger", "/private/smaller")}, {"/private/larger": 27 * GIB, "/private/smaller": 20 * GIB}), [])

    def test_phone_floor_crossing_sends_once_until_free_space_rises(self) -> None:
        for machine in ("natedev", "Mac"):
            for reason, margin, readings in (
                ("below the rearm line", 5, ((200, 0), (140, 1), (130, 1), (151, 1), (140, 1))),
                ("above the rearm line", 5, ((200, 0), (140, 1), (160, 1), (140, 2))),
                ("at the rearm line", 5, ((200, 0), (140, 1), (155, 1), (140, 1))),
                ("configured margin", 12, ((200, 0), (140, 1), (160, 1), (140, 1))),
            ):
                with (self.subTest(machine=machine, reason=reason), self.crossing_delivery({}) as delivery,
                      mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([]))):
                    base = delivery.base
                    _ = write_config_fixture(conf.path("lint"),
                                             f"sweep_phone_rearm_gib={margin}\nsweep_phone_rearm_minutes=0\n")
                    policy = (sweep.MacFloor((str(base),), floor_claims.ClaimSnapshot(frozenset()), base / "mirror")
                              if machine == "Mac" else sweep.NatedevFloor.CURRENT)
                    send = cast(mock.Mock, sweep.send_floor_alert)
                    for free, expected in readings:
                        self.assertEqual(self.hold(base, 300 * GIB, [free * GIB, free * GIB],
                                                   recorded=True, policy=policy)[0], 0)
                        messages = phone_calls(send)
                        self.assertEqual(len(messages), expected)
                        for call in messages:
                            self.assertIn("Free disk space fell", call)
                        self.assertEqual(sum(attempt.recipient == "user" for attempt in delivery.attempts), expected)
                    self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.ACCEPTED, sweep.CrossingReceipt.ACCEPTED))
                    text = phone_text(delivery.attempts)
                    self.assertIn(f"{machine} disk is low; {machine} tests can fail", text)
                    self.assertIn(f"{machine} has 140.0 GiB free", text)
                    self.assertIn(f"so {machine} test builds can fail", text)
                    if machine == "Mac":
                        self.assertIn("This is the Mac disk.", phone_calls(send)[-1])

    def test_phone_floor_crossing_retries_a_failed_delivery(self) -> None:
        with self.crossing_delivery({FLOOR_ADDRESS: [3, 0], "user": [3, 0]}) as delivery:
            base = delivery.base
            send = cast(mock.Mock, sweep.send_floor_alert)
            self.prior(200 * GIB, 0, push_at=time.time())
            self.assertEqual(self.hold(base, 300 * GIB, [200 * GIB, 200 * GIB], recorded=True)[0], 0)
            self.assertEqual(self.hold(base, 300 * GIB, [140 * GIB, 140 * GIB], recorded=True)[0], 0)
            self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.PENDING, sweep.CrossingReceipt.PENDING))
            self.assertEqual(self.hold(base, 300 * GIB, [130 * GIB, 130 * GIB], recorded=True)[0], 0)
            self.assertEqual(send.call_count, 2)
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"] * 2)

    def test_workspace_failure_episodes_survive_contention_and_recover_independently(self) -> None:
        base = self.base()
        first, _ = cargo_target(base, "first", APP, time.time() - DAY)
        second, _ = cargo_target(base, "second", DEMO, time.time() - DAY)
        targets = {str(tree.parent.parent): [str(tree.parent)] for tree in (first, second)}
        with (mock.patch.object(sweep, "hold_floor", return_value=0),
              mock.patch.object(sweep, "cargo_roots", side_effect=targets.__getitem__),
              mock.patch.object(sweep, "sweep", return_value=1) as assess,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              mock.patch.object(os, "getcwd") as cwd,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            def run(tree: Path, assessed: int, expected: int) -> None:
                assess.return_value = assessed
                cwd.return_value = str(tree.parent.parent)
                self.assertEqual(sweep.main([]), assessed)
                self.assertEqual(send.call_count, expected)

            for tree, expected in ((first, 1), (second, 2)):
                run(tree, 1, expected)
                with (tree / sweep.LOCK_NAMES[0]).open("a+") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    calls = assess.call_count
                    self.assertEqual(sweep.main([]), 0)
                    self.assertEqual(assess.call_count, calls)
                run(tree, 1, expected)
            run(first, 0, 2)
            run(second, 1, 2)
            run(first, 1, 3)
            run(second, 0, 3)
            run(second, 1, 4)
        self.assertEqual(send.call_count, 4)
        messages = [cast(str, call.args[0]) for call in send.call_args_list]
        for message, tree in zip(messages, (first, second, first, second)):
            self.assertIn(str(tree.parent.parent), message)
            self.assertIn("status 1", message)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertTrue(all("phone" not in call.kwargs for call in send.call_args_list))

    def test_workspace_root_and_member_share_one_failure_episode(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "workspace", APP, time.time() - DAY)
        workspace = tree.parent.parent
        member = workspace / "member"
        member.mkdir()
        with (mock.patch.object(sweep, "cargo_roots", return_value=[str(tree.parent)]),
              mock.patch.object(sweep, "sweep", return_value=1) as assess,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              mock.patch.object(os, "getcwd", return_value=str(workspace)) as cwd,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            for folder in (workspace, member):
                cwd.return_value = str(folder)
                self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 1)
            self.assertEqual(send.call_count, 1)
            record, = base.glob("workspace-*.json")
            for folder in (member, workspace):
                cwd.return_value = str(folder)
                assess.return_value = 0
                self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 0)
                saved = sweep.read_floor_record(record)
                assert isinstance(saved, sweep.FloorRecord)
                self.assertIsInstance(saved.failure, sweep.NoFailure)
                assess.return_value = 1
                self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 1)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(list(base.glob("workspace-*.json")), [record])
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()

    def test_unavailable_workspace_roots_keep_the_reported_failure_episode(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "workspace", APP, time.time() - DAY)
        with (mock.patch.object(sweep, "cargo_roots", side_effect=[[str(tree.parent)], [], [str(tree.parent)]]),
              mock.patch.object(sweep, "sweep", return_value=1) as assess,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              mock.patch.object(os, "getcwd", return_value=str(tree.parent.parent)),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 1)
            record, = base.glob("workspace-*.json")
            reported = record.read_bytes()
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 0)
            self.assertEqual(record.read_bytes(), reported)
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 1)
        self.assertEqual(assess.call_count, 2)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(list(base.glob("workspace-*.json")), [record])

    def test_clean_workspace_without_a_record_creates_no_failure_state_files(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "workspace", APP, time.time() - DAY)
        with (mock.patch.object(sweep, "sweep", return_value=0),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(sweep.sweep_workspace(str(tree.parent), conf.read("lint"), False, 60), 0)
        self.assertEqual(list(base.glob("workspace-*.json")), [])
        self.assertEqual(list(base.glob("workspace-*-alert.lock")), [])
        send.assert_not_called()

    def enter_removable_checkout(self, base: Path) -> Path:
        checkout = base / "checkout"
        checkout.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(checkout)
        return checkout

    def test_checkout_removed_during_the_sweep_is_not_a_failure(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "workspace", APP, time.time() - DAY)
        checkout = self.enter_removable_checkout(base)

        def roots_then_remove_checkout(*_cwd: str) -> list[str]:
            checkout.rmdir()
            return [str(tree.parent)]

        with (mock.patch.object(sweep, "cargo_roots", side_effect=roots_then_remove_checkout),
              mock.patch.object(sweep, "sweep", return_value=0) as assess,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 0)
        self.assertEqual(errors.getvalue(), "")
        assess.assert_called_once()
        send.assert_not_called()
        self.assertEqual(list(base.glob("workspace-*.json")), [])

    def test_sweep_started_in_a_removed_checkout_skips_the_workspace(self) -> None:
        base = self.base()
        self.enter_removable_checkout(base).rmdir()
        with (mock.patch.object(sweep, "sweep", return_value=0) as assess,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, 60), 0)
        self.assertEqual(output.getvalue(), "lint sweep: the working folder was removed; workspace sweep skipped\n")
        self.assertEqual(errors.getvalue(), "")
        assess.assert_not_called()
        send.assert_not_called()

    def test_temporary_sweep_failure_episode_survives_not_due_and_recovers(self) -> None:
        base = self.base()
        now = time.time()
        with (mock.patch.object(sweep, "hold_floor", return_value=0),
              mock.patch.object(tmp_sweep, "run", return_value=2) as assess,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              mock.patch.object(time, "time", return_value=now) as clock,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(sweep.main([sweep.FLOOR_ONLY_FLAG]), 2)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(sweep.main([sweep.FLOOR_ONLY_FLAG]), 0)
            self.assertEqual(assess.call_count, 1)
            clock.return_value = now + tmp_sweep.RUN_INTERVAL_SECONDS
            self.assertEqual(sweep.main([sweep.FLOOR_ONLY_FLAG]), 2)
            self.assertEqual(send.call_count, 1)
            assess.return_value = 0
            clock.return_value += tmp_sweep.RUN_INTERVAL_SECONDS
            self.assertEqual(sweep.main([sweep.FLOOR_ONLY_FLAG]), 0)
            assess.return_value = 2
            clock.return_value += tmp_sweep.RUN_INTERVAL_SECONDS
            self.assertEqual(sweep.main([sweep.FLOOR_ONLY_FLAG]), 2)
        self.assertEqual(send.call_count, 2)
        self.assertTrue((base / tmp_sweep.STAMP_NAME).is_file())
        self.assertTrue(all("status 2" in cast(str, call.args[0]) for call in send.call_args_list))
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertTrue(all("phone" not in call.kwargs for call in send.call_args_list))

    def test_failed_sweep_sends_only_a_natedev_alert(self) -> None:
        base = self.base()
        _ = write_config_fixture(conf.path("lint"), "sweep_phone_floor_gib=150\n")
        _, output = cargo_target(base, "repo", APP, time.time() - DAY)
        with (mock.patch.object(sweep, "scan_floor_roots", side_effect=OSError("fixture scan failed")),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            self.assertEqual(self.hold(base, 300 * GIB, [200 * GIB, 200 * GIB], recorded=True)[0], 1)
            failure_calls = [call for call in send.call_args_list if "sweep failed" in cast(str, call.args[0])]
            self.assertEqual(len(failure_calls), 1)
            cast(mock.Mock, sweep.send_phone_push).assert_not_called()
            self.assertNotIn("phone", failure_calls[0].kwargs)
        self.assertTrue(output.exists())

    def test_late_completion_uses_current_space_for_one_crossing(self) -> None:
        with self.crossing_delivery({}) as delivery:
            with mock.patch.object(sweep, "free_bytes", return_value=130 * GIB):
                for older_reading in (140, 200, 130):
                    sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(0), 0, older_reading * GIB, older_reading * GIB, 0),
                                               lint_settings=conf.read("lint"))
            send = cast(mock.Mock, sweep.send_floor_alert)
            self.assertEqual(send.call_count, 1)
            self.assertEqual([attempt.recipient for attempt in delivery.attempts], [FLOOR_ADDRESS, "user"])
        self.assertEqual(self.saved_receipts(), (sweep.CrossingReceipt.ACCEPTED, sweep.CrossingReceipt.ACCEPTED))

    def test_above_cleanup_floor_rearms_the_phone_crossing(self) -> None:
        with self.crossing_delivery({}) as delivery:
            _ = write_config_fixture(conf.path("lint"), "sweep_phone_rearm_minutes=0\nsweep_phone_rearm_gib=5\n")
            base = delivery.base
            send = cast(mock.Mock, sweep.send_floor_alert)
            for free in (140, 320, 140):
                self.assertEqual(self.hold(base, 300 * GIB, [free * GIB], recorded=True)[0], 0)
        self.assertEqual(len(phone_calls(send)), 2)

    def test_contended_pass_keeps_crossing_and_failure_states(self) -> None:
        base = self.base()
        path = sweep.floor_record_path()
        previous = sweep.FloorRecord(time.time(), 140 * GIB, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                     phone_crossing=sweep.OpenPhoneCrossing("private-pending"),
                                     failure=sweep.FailurePending(sweep.FloorFailureEvent(1, "fixture failure")))
        sweep.write_floor_record(path, previous)
        with (path.with_suffix(".lock").open("a+") as lock,
              mock.patch.object(sweep, "alert_floor_lock"),
              mock.patch.object(sweep, "send_floor_alert") as send):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.hold(base, 300 * GIB, [140 * GIB], recorded=True)[0], 0)
        send.assert_not_called()
        self.assertEqual(sweep.read_floor_record(path), previous)

    def test_lock_alert_error_keeps_the_contended_pass_skipped(self) -> None:
        base = self.base()
        path = sweep.floor_record_path()
        previous = sweep.FloorRecord(time.time(), 140 * GIB, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                     phone_crossing=sweep.OpenPhoneCrossing("private-pending"),
                                     failure=sweep.FailurePending(sweep.FloorFailureEvent(1, "fixture failure")))
        sweep.write_floor_record(path, previous)
        error_output = io.StringIO()
        with (path.with_suffix(".lock").open("a+") as lock,
              mock.patch.object(sweep, "alert_floor_lock", side_effect=OSError("fixture lock alert failed")),
              mock.patch.object(sweep, "send_floor_alert") as send,
              redirect_stderr(error_output)):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.hold(base, 300 * GIB, [140 * GIB], recorded=True)[0], 0)
        send.assert_not_called()
        self.assertEqual(sweep.read_floor_record(path), previous)
        self.assertIn("fixture lock alert failed", error_output.getvalue())

    def test_scan_failure_reaches_the_finalizer(self) -> None:
        base = self.base()
        with (mock.patch.object(sweep, "scan_floor_roots", side_effect=OSError("fixture assessment failed")),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              redirect_stderr(io.StringIO())):
            self.assertEqual(self.hold(base, 300 * GIB, [200 * GIB], recorded=True)[0], 1)
        self.assertIn("fixture assessment failed", cast(str, send.call_args.args[0]))
        saved = self.saved_record()
        self.assertIsInstance(saved.failure, sweep.FailureReported)

    def test_notification_finishes_before_the_acquired_floor_lock_closes(self) -> None:
        base = self.base()
        _ = write_config_fixture(conf.path("lint"), "sweep_phone_floor_gib=150\n")

        def assert_locked() -> None:
            held = sweep.try_lock(str(sweep.floor_record_path().with_suffix(".lock")))
            if held is not None:
                os.close(held)
            self.assertIsNone(held)

        def deliver(message: str, **settings: object) -> sweep.FloorChannelOutcome:
            self.assertIsInstance(settings["lint_settings"], conf.ConfigRead)
            if message.startswith("Free disk space fell"):
                assert_locked()
            return DELIVERED_NATEDEV_ALERT

        def push(message: object, **settings: object) -> sweep.FloorChannelOutcome:
            self.assertIsNotNone(message)
            self.assertIsInstance(settings["lint_settings"], conf.ConfigRead)
            assert_locked()
            return sweep.FloorChannelOutcome.DELIVERED

        with (mock.patch.object(sweep, "disk_floor_channels", return_value=sweep.FloorAlertChannels.NATEDEV_AND_PHONE),
              mock.patch.object(sweep, "send_floor_alert", side_effect=deliver) as send,
              mock.patch.object(sweep, "send_phone_push", side_effect=push) as phone):
            self.assertEqual(self.hold(base, 300 * GIB, [140 * GIB], recorded=True)[0], 0)
        self.assertEqual(len(phone_calls(send)), 1)
        self.assertEqual(phone.call_count, 1)
        guard = sweep.try_lock(str(sweep.floor_record_path().with_suffix(".lock")))
        self.assertIsNotNone(guard)
        if guard is not None:
            os.close(guard)

    def test_nonroot_failure_does_not_change_the_root_crossing(self) -> None:
        base = self.base()
        _ = write_config_fixture(conf.path("lint"), "sweep_phone_floor_gib=150\n")
        root_path = sweep.floor_record_path()
        root = sweep.FloorRecord(time.time(), 200 * GIB, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert())
        sweep.write_floor_record(root_path, root)
        token = sweep.FLOOR_FILESYSTEM.set(sweep.FilesystemFloor(2, str(base), 300 * GIB, (), False))
        try:
            with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
                sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(1), 0, 100 * GIB, 100 * GIB, 0),
                                           lint_settings=conf.read("lint"))
            self.assertEqual(send.call_count, 1)
            other = self.saved_record()
            self.assertIsInstance(other.phone_crossing, sweep.AbovePhoneFloor)
            with mock.patch.object(sweep, "send_floor_alert") as recovered_send:
                sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(0), 0, 100 * GIB, 100 * GIB, 0),
                                           lint_settings=conf.read("lint"))
            recovered_send.assert_not_called()
            recovered = self.saved_record()
            self.assertIsInstance(recovered.failure, sweep.NoFailure)
        finally:
            sweep.FLOOR_FILESYSTEM.reset(token)
        self.assertEqual(sweep.read_floor_record(root_path), root)

    def test_full_record_storage_still_delivers_the_crossing(self) -> None:
        _ = self.base()
        _ = write_config_fixture(conf.path("lint"), "sweep_phone_floor_gib=150\n")
        with (mock.patch.object(sweep, "free_bytes", return_value=140 * GIB),
              mock.patch.object(sweep, "write_floor_record", side_effect=OSError(errno.ENOSPC, "fixture full")),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              redirect_stderr(io.StringIO())):
            sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(0), 0, 140 * GIB, 140 * GIB, 0),
                                       lint_settings=conf.read("lint"))
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertNotIn("phone", send.call_args.kwargs)
        self.assertIn("Free disk space fell", cast(str, send.call_args.args[0]))

    def test_unavailable_record_allows_one_unsaved_delivery(self) -> None:
        _ = self.base()
        with (mock.patch.object(sweep, "locked_floor_record", side_effect=OSError(errno.ENOSPC, "fixture full")),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              redirect_stderr(io.StringIO())):
            sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(1), 0, 200 * GIB, 200 * GIB, 0),
                                       lint_settings=conf.read("lint"), scope=sweep.FloorFailureScope.DISCOVERY)
        self.assertEqual(send.call_count, 1)

    def test_failure_episode_needs_recovery_before_another_natedev_alert(self) -> None:
        _ = self.base()
        with (mock.patch.object(sweep, "free_bytes", return_value=200 * GIB),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            for outcome in (tmp_sweep.CompletedSweepAssessment(1), tmp_sweep.CompletedSweepAssessment(1),
                            tmp_sweep.SkippedSweepAssessment(),
                            tmp_sweep.CompletedSweepAssessment(1), tmp_sweep.CompletedSweepAssessment(0),
                            tmp_sweep.CompletedSweepAssessment(1)):
                sweep.notify_floor_problem(outcome, lint_settings=conf.read("lint"))
        self.assertEqual(send.call_count, 2)

    def test_successful_assessment_clears_an_undelivered_failure_without_a_push(self) -> None:
        _ = self.base()
        with (mock.patch.object(sweep, "free_bytes", return_value=320 * GIB),
              mock.patch.object(sweep, "send_floor_alert", side_effect=[FAILED_NATEDEV_ALERT, DELIVERED_NATEDEV_ALERT]) as send):
            sweep.notify_floor_problem(tmp_sweep.CompletedSweepAssessment(1), lint_settings=conf.read("lint"),
                                       detail="private failure detail")
            pending = self.saved_record()
            self.assertIsInstance(pending.failure, sweep.FailurePending)
            assert isinstance(pending.failure, sweep.FailurePending)
            self.assertEqual(pending.failure.event.detail, "private failure detail")
            sweep.notify_floor_problem(tmp_sweep.CompletedSweepAssessment(0), lint_settings=conf.read("lint"))
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertNotIn("phone", send.call_args.kwargs)
        saved = self.saved_record()
        self.assertIsInstance(saved.failure, sweep.NoFailure)

    def test_failed_natedev_failure_delivery_retries_until_reported(self) -> None:
        _ = self.base()
        with (mock.patch.object(sweep, "free_bytes", return_value=200 * GIB),
              mock.patch.object(sweep, "send_floor_alert", side_effect=[FAILED_NATEDEV_ALERT, DELIVERED_NATEDEV_ALERT]) as send):
            sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(1), 0, 200 * GIB, 200 * GIB, 0),
                                       lint_settings=conf.read("lint"), detail="private exception detail")
            pending = self.saved_record()
            self.assertIsInstance(pending.failure, sweep.FailurePending)
            sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(1), 0, 200 * GIB, 200 * GIB, 0),
                                       lint_settings=conf.read("lint"), detail="later failure detail")
        self.assertEqual(send.call_count, 2)
        for call in send.call_args_list:
            cast(mock.Mock, sweep.send_phone_push).assert_not_called()
            self.assertNotIn("phone", call.kwargs)
            self.assertIn("private exception detail", cast(str, call.args[0]))
            self.assertNotIn("later failure detail", cast(str, call.args[0]))
        reported = self.saved_record()
        self.assertIsInstance(reported.failure, sweep.FailureReported)

    def test_low_disk_failure_sends_one_natedev_message_for_the_episode(self) -> None:
        _ = self.base()
        _ = write_config_fixture(conf.path("lint"), "sweep_phone_floor_gib=150\n")
        with (mock.patch.object(sweep, "free_bytes", return_value=140 * GIB),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            for status in (1, 1):
                sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(status), 0, 140 * GIB, 140 * GIB, 0),
                                           lint_settings=conf.read("lint"), detail="private exception detail")
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertNotIn("phone", send.call_args.kwargs)
        self.assertIn("private exception detail", cast(str, send.call_args.args[0]))

    def test_unreadable_free_space_does_not_stop_later_filesystems(self) -> None:
        base = self.base()
        first = sweep.FilesystemFloor(1, str(base / "bad"), 100, (), True)
        second = sweep.FilesystemFloor(2, str(base / "good"), 100, (), False)
        measured: list[str] = []
        def available(path: str) -> int:
            measured.append(path)
            if path == first.probe_path:
                raise OSError("fixture free-space read failed")
            return 200
        with (mock.patch.object(sweep, "discover_cargo_outputs", return_value=([], sweep.CargoOutputIndex())),
              mock.patch.object(sweep, "filesystem_floors", return_value=[first, second]),
              mock.patch.object(sweep, "free_bytes", side_effect=available),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send,
              redirect_stderr(io.StringIO())):
            self.assertEqual(sweep.hold_floor(100, False), 1)
        self.assertIn(second.probe_path, measured)
        self.assertEqual(send.call_count, 1)

    def test_floor_below_minimum_reports_pressure_even_with_review_rows(self) -> None:
        base = self.base()
        _, first = cargo_target(base, "first", APP, time.time() - 2 * DAY)
        _, second = cargo_target(base, "second", DEMO, time.time() - DAY)
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB - 1], recorded=True)[0], 0)
        self.assertTrue(first.exists() and second.exists())
        send.assert_called_once()
        self.assert_manual_review(first.parents[2], second.parents[2])

    def test_natedev_alert_hour_does_not_hold_back_push(self) -> None:
        base = self.base()
        self.prior(10 * GIB, 0, alert_at=time.time() - 10 * 60)
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()

    def test_recent_push_holds_next_push_for_its_own_hour(self) -> None:
        base = self.base()
        self.prior(10 * GIB, 0, push_at=time.time() - 10 * 60)
        with mock.patch.object(sweep, "send_floor_alert") as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        send.assert_not_called()

    def test_push_older_than_hour_is_due_again(self) -> None:
        base = self.base()
        self.prior(10 * GIB, 0, push_at=time.time() - 61 * 60)
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()

    def test_failed_push_does_not_start_its_hour(self) -> None:
        base = self.base()
        with mock.patch.object(sweep, "send_floor_alert", side_effect=[FAILED_NATEDEV_ALERT, DELIVERED_NATEDEV_ALERT]) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
            first = self.saved_record()
            self.assertIsInstance(first.push_history, sweep.NoDeliveredAlert)
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        self.assertEqual(send.call_count, 2)
        latest = self.saved_record()
        self.assertIsInstance(latest.push_history, sweep.DeliveredAlert)

    def test_delivered_push_stamp_uses_time_after_send(self) -> None:
        base = self.base()
        start = time.time()
        clock = [start]

        def deliver(message: str, *,
                    lint_settings: conf.ConfigRead, repeat: sweep.CrossingSendKey | sweep.NoCrossingSend = sweep.NO_CROSSING_SEND) -> sweep.FloorChannelOutcome:
            self.assertIn("removed", message)
            self.assertIsInstance(repeat, sweep.NoCrossingSend)
            self.assertIsInstance(lint_settings, conf.ConfigRead)
            clock[0] = start + 80
            return DELIVERED_NATEDEV_ALERT

        with (mock.patch.object(time, "time", side_effect=lambda: clock[0]),
              mock.patch.object(sweep, "send_floor_alert", side_effect=deliver)):
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        record = self.saved_record()
        self.assertEqual(record.measured_at, start)
        self.assertEqual(record.push_history, sweep.DeliveredAlert(start + 80))

    def test_recent_push_and_floor_review_send_no_removal_alert(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "repo", APP, time.time() - DAY)
        self.prior(10 * GIB, 0, push_at=time.time() - 10 * 60)
        _ = write_config_fixture(conf.path("lint"), "sweep_large_removal_bytes=1\n")
        with mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        send.assert_not_called()
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assert_manual_review(base / "repo" / "target")

    def test_failed_floor_notice_keeps_output_and_preserves_assessment_status(self) -> None:
        base = self.base()
        tree, output_file = cargo_target(base, "repo", APP, time.time() - DAY)
        before = sweep.directory_blocks(str(tree.parent))
        _ = write_config_fixture(conf.path("lint"), "sweep_large_removal_bytes=1\n")
        with (mock.patch.object(sweep, "remove") as remove,
              mock.patch.object(sweep, "send_floor_alert", return_value=FAILED_NATEDEV_ALERT) as send):
            status, _ = self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)
        self.assertEqual(status, 0)
        remove.assert_not_called()
        self.assert_manual_review(tree.parent)
        self.assertTrue(output_file.exists())
        record = self.saved_record()
        self.assertEqual(record.build_cache_bytes, before)
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        message = cast(str, send.call_args_list[0].args[0])
        self.assertIn("removed 0.0 GiB", message)

    def test_failed_floor_notice_retries_then_obeys_its_interval(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "first", APP, time.time() - DAY)
        _ = write_config_fixture(conf.path("lint"), "sweep_large_removal_bytes=1\n")
        with mock.patch.object(sweep, "send_floor_alert", side_effect=[FAILED_NATEDEV_ALERT, DELIVERED_NATEDEV_ALERT]) as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
            _, _ = cargo_target(base, "second", DEMO, time.time() - DAY)
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
            _, _ = cargo_target(base, "third", TOOL, time.time() - DAY)
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        self.assertEqual(send.call_count, 2)
        record = self.saved_record()
        self.assertIsInstance(record.push_history, sweep.DeliveredAlert)
        self.assert_manual_review(*(base / name / "target" for name in ("first", "second", "third")))


    def test_one_channel_delivering_counts_and_both_results_print(self) -> None:
        sender = Path(self.enterContext(tempfile.TemporaryDirectory())) / "message/send.py"
        sender.parent.mkdir(parents=True)
        _ = sender.write_text(
            """import os
import sys

recipient = sys.argv[sys.argv.index("--to") + 1]
variable = "SWEEP_USER_EXIT" if recipient == "user" else "SWEEP_NATEDEV_EXIT"
raise SystemExit(int(os.environ[variable]))
""",
            encoding="utf-8",
        )
        output = io.StringIO()
        errors = io.StringIO()
        with (mock.patch.object(session_send, "SEND_SCRIPT", sender),
              fake_sender_process(sender) as run,
              mock.patch.dict(os.environ, {"SWEEP_NATEDEV_EXIT": "1", "SWEEP_USER_EXIT": "0"}),
              redirect_stdout(output), redirect_stderr(errors)):
            self.assertEqual(sweep.send_floor_alert("disk notice"), sweep.FloorChannelOutcome.QUEUED)
            self.assertEqual(sweep.send_phone_push(sweep.disk_floor_push(9 * GIB, 10 * GIB, sweep.UNAVAILABLE_FOLDER_CHOICES)),
                             sweep.FloorChannelOutcome.DELIVERED)
        self.assertEqual(run.call_count, 2)
        commands = [cast(list[str], call.args[0]) for call in run.call_args_list]
        self.assertEqual([command[command.index("--to") + 1] for command in commands], [FLOOR_ADDRESS, "user"])
        self.assertEqual(commands[1][commands[1].index("--text-id") + 1], "sweep.disk_floor")
        self.assertIn("floor=10.0 GiB", commands[1])
        self.assertEqual(run.call_args_list[0].kwargs["input"], "disk notice")
        self.assertIsNone(cast(object, run.call_args_list[1].kwargs["input"]))
        self.assertIn(f"message to {FLOOR_ADDRESS} queued", output.getvalue())
        self.assertIn("phone alert delivered", output.getvalue())

        with (mock.patch.object(session_send, "SEND_SCRIPT", sender),
              fake_sender_process(sender),
              mock.patch.dict(os.environ, {"SWEEP_NATEDEV_EXIT": "0", "SWEEP_USER_EXIT": "3"}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(sweep.send_floor_alert("disk notice"), sweep.FloorChannelOutcome.DELIVERED)
            self.assertEqual(sweep.send_phone_push(sweep.disk_floor_push(9 * GIB, 10 * GIB, sweep.UNAVAILABLE_FOLDER_CHOICES)),
                             sweep.FloorChannelOutcome.FAILED)
        with (mock.patch.object(session_send, "SEND_SCRIPT", sender),
              fake_sender_process(sender),
              mock.patch.dict(os.environ, {"SWEEP_NATEDEV_EXIT": "3", "SWEEP_USER_EXIT": "3"}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(sweep.send_floor_alert("disk notice"), sweep.FloorChannelOutcome.FAILED)
            self.assertEqual(sweep.send_phone_push(sweep.disk_floor_push(9 * GIB, 10 * GIB, sweep.UNAVAILABLE_FOLDER_CHOICES)),
                             sweep.FloorChannelOutcome.FAILED)

    def test_phone_alert_wait_covers_configured_review_while_session_wait_stays_short(self) -> None:
        _ = write_config_fixture(conf.path("notify"), "review_timeout_seconds=90\n")
        with (mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
              redirect_stdout(io.StringIO())):
            self.assertEqual(sweep.send_floor_alert("disk notice"), sweep.FloorChannelOutcome.DELIVERED)
            self.assertEqual(sweep.send_phone_push(sweep.disk_floor_push(9 * GIB, 10 * GIB, sweep.UNAVAILABLE_FOLDER_CHOICES)),
                             sweep.FloorChannelOutcome.DELIVERED)
            expected_timeouts = [send_budget.seconds(conf.read("lint").number("sweep_sender_timeout_seconds")),
                                 send_budget.user_seconds(review.user_send_seconds())]
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], expected_timeouts)
        self.assertEqual(run.call_count, 2)

    def test_phone_disk_alert_keeps_action_and_build_shortfall_without_directory_dump(self) -> None:
        """F011: the disk action states how much to free and the body explains why."""
        text = sweep.floor_out_of_reach_text(2000, 2 * GIB, 9 * GIB, 10 * GIB,
            [], frozenset(), 0, sweep.UnavailableDiskMeasurement("missing"), 0)
        with (mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
              redirect_stdout(io.StringIO())):
            self.assertEqual(sweep.send_floor_alert(text), sweep.FloorChannelOutcome.DELIVERED)
            self.assertEqual(sweep.send_phone_push(sweep.disk_floor_push(9 * GIB, 10 * GIB, sweep.UNAVAILABLE_FOLDER_CHOICES)),
                             sweep.FloorChannelOutcome.DELIVERED)
        self.assertEqual(run.call_args_list[0].kwargs["input"], text)
        command = cast(list[str], run.call_args_list[1].args[0])
        self.assertEqual(command[command.index("--text-id") + 1], "sweep.disk_floor")
        self.assertIn("floor=10.0 GiB", command)
        self.assertIn("free=9.0 GiB", command)
        self.assertNotIn("measurement unavailable", " ".join(command))

    def test_low_space_alert_stays_in_natedev_after_the_phone_review_fails(self) -> None:
        base = self.base()
        _ = write_config_fixture(conf.path("lint"), "sweep_phone_floor_gib=150\n")
        folder = sweep.OutsideCacheDirectory(str(base / "measured"), 26 * GIB, 0, sweep.NoLargestGrowingChild())
        _ = write(Path(folder.path) / sweep.RUSTC_INFO, 0)
        measurement = sweep.AvailableDiskMeasurement(datetime.now(UTC), sweep.NoEarlierDiskMeasurement(), [folder], 0)
        with (mock.patch("scripts.notify.push_texts.approval_date", return_value=""),
              mock.patch.object(sweep, "free_bytes", return_value=140 * GIB),
              mock.patch.object(sweep, "read_disk_measurement", return_value=measurement),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            sweep.notify_floor_problem(sweep.FloorOutcome(tmp_sweep.CompletedSweepAssessment(0), 0, 140 * GIB, 140 * GIB, 0),
                                       lint_settings=conf.read("lint"))
        self.assertEqual(send.call_count, 1)
        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
        self.assertNotIn("phone", send.call_args.kwargs)
        message = cast(str, send.call_args.args[0])
        self.assertIn("140.0 GiB", message)
        self.assertIn("150.0 GiB", message)
        self.assertIn(f"{folder.path}: holds 26.0 GiB.", message)

    def test_natedev_only_channel_never_calls_phone(self) -> None:
        result = subprocess.CompletedProcess([], 1, "", "")
        with mock.patch.object(subprocess, "run", return_value=result) as run:
            self.assertEqual(sweep.send_floor_alert("disk notice"),
                             sweep.FloorChannelOutcome.QUEUED)
        self.assertEqual(run.call_count, 1)
        message_command = cast(list[str], run.call_args.args[0])
        self.assertIn("message/send.py", message_command[1])

    def test_queued_message_stamps_record_and_suppresses_next_alert(self) -> None:
        send_floor_alert = sweep.send_floor_alert
        send_holder_message = sweep.send_holder_message
        base = self.base()
        _, _ = cargo_target(base, "first", APP, time.time() - DAY)
        results = [subprocess.CompletedProcess([], 1, "", "")]
        with (mock.patch.object(subprocess, "run", side_effect=results) as run,
              mock.patch.object(sweep, "send_floor_alert", wraps=send_floor_alert),
              mock.patch.object(sweep, "send_holder_message", wraps=send_holder_message)):
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
            record = self.saved_record()
            self.assertIsInstance(record.push_history, sweep.DeliveredAlert)
            _, _ = cargo_target(base, "second", DEMO, time.time() - DAY)
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        self.assertEqual(run.call_count, 1)

    def test_delivered_stamp_uses_time_after_send(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "repo", APP, time.time() - DAY)
        start = time.time()
        clock = [start]

        def deliver(message: str, *,
                    lint_settings: conf.ConfigRead, repeat: sweep.CrossingSendKey | sweep.NoCrossingSend = sweep.NO_CROSSING_SEND) -> sweep.FloorChannelOutcome:
            self.assertIn("removed", message)
            self.assertIsInstance(repeat, sweep.NoCrossingSend)
            self.assertIsInstance(lint_settings, conf.ConfigRead)
            clock[0] = start + 80
            return DELIVERED_NATEDEV_ALERT

        with (mock.patch.object(time, "time", side_effect=lambda: clock[0]),
              mock.patch.object(sweep, "send_floor_alert", side_effect=deliver)):
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
        record = self.saved_record()
        self.assertEqual(record.measured_at, start)
        self.assertEqual(record.push_history, sweep.DeliveredAlert(start + 80))

    def test_missing_and_corrupt_floor_records_have_named_state(self) -> None:
        _ = self.base()
        path = sweep.floor_record_path()
        self.assertEqual(sweep.read_floor_record(path), sweep.NoFloorRecord())
        path.parent.mkdir(exist_ok=True)
        _ = path.write_text("broken json")
        self.assertEqual(sweep.read_floor_record(path), sweep.NoFloorRecord())

    def test_old_floor_record_has_no_push_and_push_stamp_round_trips(self) -> None:
        _ = self.base()
        path = sweep.floor_record_path()
        path.parent.mkdir(exist_ok=True)
        _ = path.write_text(json.dumps({"measured_at": 100.0, "free_bytes": 5, "build_cache_bytes": 8,
                                        "last_alert_at": 90.0}))
        old = sweep.read_floor_record(path)
        self.assertEqual(old, sweep.FloorRecord(100.0, 5, 8, sweep.DeliveredAlert(90.0),
                                                sweep.NoDeliveredAlert()))
        record = sweep.FloorRecord(100.0, 5, 8, sweep.DeliveredAlert(90.0), sweep.DeliveredAlert(95.0))
        sweep.write_floor_record(path, record)
        self.assertEqual(json.loads(path.read_text())["last_push_at"], 95.0)
        self.assertEqual(sweep.read_floor_record(path), record)

    def test_invalid_push_stamp_makes_floor_record_unavailable(self) -> None:
        _ = self.base()
        path = sweep.floor_record_path()
        path.parent.mkdir(exist_ok=True)
        for value in ("yesterday", float("nan"), float("inf")):
            _ = path.write_text(json.dumps({"measured_at": 100.0, "free_bytes": 5, "build_cache_bytes": 8,
                                            "last_alert_at": None, "last_push_at": value}))
            self.assertEqual(sweep.read_floor_record(path), sweep.NoFloorRecord())

    def test_boolean_floor_fields_make_record_unavailable(self) -> None:
        _ = self.base()
        path = sweep.floor_record_path()
        path.parent.mkdir(exist_ok=True)
        record = {"measured_at": 100.0, "free_bytes": 5, "build_cache_bytes": 8,
                  "last_alert_at": 90.0, "last_push_at": 95.0}
        for field in record:
            for value in (True, False):
                with self.subTest(field=field, value=value):
                    _ = path.write_text(json.dumps({**record, field: value}))
                    self.assertEqual(sweep.read_floor_record(path), sweep.NoFloorRecord())

    def test_disk_measurement_names_missing_unreadable_and_old_shape(self) -> None:
        base = self.base()
        self.assertEqual(sweep.read_disk_measurement(), sweep.UnavailableDiskMeasurement("missing"))
        path = base / "buildlog" / "disk.json"
        _ = path.write_text("not json")
        self.assertEqual(sweep.read_disk_measurement(), sweep.UnavailableDiskMeasurement("unreadable"))
        _ = path.write_text(json.dumps({"measured_at": "2026-10-04T19:53:00-07:00", "rows": []}))
        self.assertEqual(sweep.read_disk_measurement(), sweep.UnavailableDiskMeasurement("old shape"))
        _ = path.write_text(json.dumps({"measured_at": "2026-10-04T19:53:00-07:00",
                                        "previous_measured_at": "2026-10-04T19:43:00-07:00",
                                        "outside_build_caches": []}))
        self.assertEqual(sweep.read_disk_measurement(), sweep.UnavailableDiskMeasurement("old shape"))

    def test_no_prior_disk_measurement_names_largest_directories(self) -> None:
        base = self.base()
        path = base / "buildlog" / "disk.json"
        _ = path.write_text(json.dumps({
            "measured_at": "2026-10-04T19:53:00-07:00",
            "previous_measured_at": None,
            "outside_build_cache_totals": [{"label": "/tmp", "bytes": 10 * GIB, "growth_bytes": 10 * GIB}],
            "outside_build_caches": [
                {"path": f"/tmp/{name}", "bytes": size * GIB, "growth_bytes": size * GIB,
                 "largest_child_path": None, "largest_child_growth_bytes": None}
                for name, size in (("one", 1), ("four", 4), ("two", 2), ("three", 3))
            ],
        }))
        lines = sweep.disk_measurement_lines(sweep.read_disk_measurement(), 0, 0, time.time(),
                                             False, int(conf.read("lint").words("sweep_message_path_widths")[0]))
        text = "\n".join(lines)
        self.assertIn("No earlier buildlog-disk measurement", text)
        self.assertIn("/tmp/four", text)
        self.assertIn("/tmp/three", text)
        self.assertIn("/tmp/two", text)
        self.assertNotIn("/tmp/one", text)

    def test_folder_totals_include_deleted_directories_and_small_files(self) -> None:
        base = self.base()
        tree, output = cargo_target(base, "repo", APP, time.time() - DAY)
        self.prior(30 * GIB, sweep.directory_blocks(str(tree.parent)))
        previous = self.saved_record()
        path = base / "buildlog" / "disk.json"
        _ = path.write_text(json.dumps({
            "measured_at": "2026-10-04T19:53:00-07:00",
            "previous_measured_at": "2026-10-04T19:43:00-07:00",
            "outside_build_cache_totals": [{"label": "/tmp", "bytes": 2 * GIB, "growth_bytes": -2 * GIB}],
            "outside_build_caches": [
                {"path": "/tmp/new", "bytes": 2 * GIB, "growth_bytes": 2 * GIB,
                 "largest_child_path": None, "largest_child_growth_bytes": None},
            ],
        }))
        with mock.patch.object(sweep, "send_floor_alert") as send:
            self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 11 * GIB], recorded=True)[0], 0)
        send.assert_not_called()
        self.assertTrue(output.exists())
        self.assert_manual_review(tree.parent)
        message = "\n".join(sweep.disk_measurement_lines(
            sweep.read_disk_measurement(), 21 * GIB, 0, time.time(), True, 80, previous))
        self.assertIn("Measured folders shrank 2.0 GiB", message)
        self.assertIn("/tmp/new: grew 2.0 GiB", message)
        self.assertIn("came after buildlog-disk's last measurement", message)

    def test_snapshot_growth_above_fall_covers_all_without_negative_remainder(self) -> None:
        now = time.time()
        measurement = sweep.AvailableDiskMeasurement(
            datetime.fromtimestamp(now - 60, PACIFIC),
            sweep.EarlierDiskMeasurement(datetime.fromtimestamp(now - 660, PACIFIC)),
            [], 30 * GIB,
        )
        previous = sweep.FloorRecord(now - 120, 30 * GIB, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert())
        message = sweep.floor_alert_text(now, 35 * GIB, previous, 20 * GIB, 0,
                                         ["removed more than 32 GiB in one sweep"], measurement)
        self.assertIn("cover all of it", message)
        self.assertNotIn("-10.0 GiB", message)
        self.assertEqual(message.count(sweep.pacific_time(measurement.measured_at)), 1)
        assert isinstance(measurement.comparison, sweep.EarlierDiskMeasurement)
        self.assertEqual(message.count(sweep.pacific_time(measurement.comparison.measured_at)), 1)

    def test_measurement_within_fall_places_remainder_after_its_time(self) -> None:
        now = time.time()
        measured = datetime.fromtimestamp(now - 30, PACIFIC)
        measurement = sweep.AvailableDiskMeasurement(
            measured,
            sweep.EarlierDiskMeasurement(datetime.fromtimestamp(now - 600, PACIFIC)),
            [], 2 * GIB,
        )
        previous = sweep.FloorRecord(now - 120, 30 * GIB, 0, sweep.NoDeliveredAlert(),
                                     sweep.NoDeliveredAlert())
        message = sweep.floor_alert_text(now, 0, previous, 10 * GIB, 0, [], measurement)
        self.assertIn(f"8.0 GiB came after {sweep.pacific_time(measured)} or outside measured folders", message)
        self.assertNotIn("remains outside measured folders", message)

    def test_holder_message_uses_the_first_configured_path_width_and_reports_removal(self) -> None:
        _ = write_config_fixture(conf.path("lint"),
                                 "sweep_message_path_widths=24 16\nsweep_message_limit=365\n")
        holder = sweep.FloorHolder("/phase46/" + "a" * 70 + "/target", 2 * GIB, 46,
                                   "maps build output", "phase46")

        for removed, first_line in (
            (0, "The disk floor sweep lists idle build output for review."),
            (GIB, "The disk floor sweep removed all idle build output."),
        ):
            with self.subTest(removed=removed):
                message = sweep.holder_message_text([holder], GIB, 3 * GIB, removed)
                self.assertEqual(message.splitlines()[0], first_line)
                self.assertIn("/phase46/aaaaaaa…/target (2.0 GiB)", message)

    def test_holder_messages_group_targets_and_reuse_delivery_keys(self) -> None:
        start = Started("123")
        holders = [sweep.FloorHolder(f"/cache/target-{size}", size * GIB, 46,
                                     "maps build output", "session-one", start)
                   for size in range(1, 9)]
        holders.append(sweep.FloorHolder("/other/target", GIB, 47, "runs a test", "session-two", start))
        with (self.crossing_delivery({"session-one": [], "session-two": []}) as delivery,
              mock.patch.object(sweep, "process_start", return_value=start)):
            _ = write_config_fixture(conf.path("lint"), "sweep_message_limit=365\nsweep_alert_interval_seconds=150\n")
            settings = conf.read("lint")
            for order in (holders, list(reversed(holders))):
                told = sweep.send_floor_holder_messages(order, GIB, 3 * GIB, 0, lint_settings=settings)
                self.assertEqual(told, frozenset(holder.path for holder in holders))

        self.assertCountEqual([attempt.recipient for attempt in delivery if attempt.accepted],
                              ["session-one", "session-two"])
        for recipient in ("session-one", "session-two"):
            first, repeat = [attempt for attempt in delivery if attempt.recipient == recipient]
            self.assertTrue(first.key)
            self.assertEqual(first.key, repeat.key)
            self.assertFalse(repeat.accepted)
            self.assertEqual(first.command[first.command.index("--repeat-minutes") + 1], "2.5")
            self.assertLessEqual(len(first.text), 365)
        message = delivery[0].text
        self.assertIn("holds 8 targets (36.0 GiB)", message)
        self.assertLess(message.index("/cache/target-8"), message.index("/cache/target-7"))
        self.assertNotIn("/cache/target-1", message)

    def test_floor_pass_checks_the_original_process_start_before_sending(self) -> None:
        read_uses = sweep.process_uses
        cases = (
            (b"test process", Gone()),
            (b"test process", Started("456")),
            (b"test \xff process", Started("123")),
        )
        for name, after_scan in cases:
            with self.subTest(name=name, after_scan=type(after_scan).__name__):
                base = self.base()
                tree, payload = cargo_target(base, "busy", DEMO, time.time())
                proc = base / "proc"
                fake_process(proc, 46, exe=str(payload))
                _ = (proc / "46" / "stat").write_bytes(b"46 (" + name + b") S " + b"0 " * 18 + b"123 0\n")

                def read_start(pid: int) -> ProcessStart:
                    self.assertEqual(pid, 46)
                    self.assertTrue(cast(mock.Mock, sweep.scan_floor_roots).called)
                    return after_scan

                def fixture_uses(roots: Sequence[str]) -> dict[str, sweep.TargetUse]:
                    uses = read_uses(roots, str(proc))
                    self.assertEqual(uses[str(tree.parent)].start, Started("123"))
                    return uses

                with (mock.patch.object(sweep, "process_uses", side_effect=fixture_uses),
                      mock.patch.object(sweep, "proc_table_start", wraps=proc_table_start) as table_start,
                      mock.patch.object(sweep, "process_start", side_effect=read_start) as starts,
                      mock.patch.object(sweep, "holder_sessions", return_value={46: "hana-unit"}),
                      mock.patch.object(sweep, "send_holder_message",
                                        return_value=sweep.FloorChannelOutcome.DELIVERED) as tell,
                      mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as summary):
                    self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB], recorded=True)[0], 0)
                table_start.assert_called_once_with(46, proc)
                starts.assert_called_once_with(46)
                message = cast(str, summary.call_args.args[0])
                if after_scan == Started("123"):
                    tell.assert_called_once()
                    self.assertEqual(tell.call_args.args[0], "hana-unit")
                    self.assertIn("session hana-unit was told", message)
                else:
                    tell.assert_not_called()
                    self.assertIn("the message to session hana-unit failed", message)

    def test_long_paths_fit_phone_and_keep_each_last_component(self) -> None:
        _ = write_config_fixture(conf.path("lint"), "sweep_message_limit=1024\n"
                                 + "sweep_message_path_widths=256 128 96 72 56 40 24 16\n")
        now = time.time()
        directories = [
            sweep.OutsideCacheDirectory(
                f"/tmp/{'a' * 290}/directory{index}", 20 * GIB, 10 * GIB,
                sweep.LargestGrowingChild(f"/tmp/{'b' * 290}/child{index}", 8 * GIB),
            ) for index in range(3)
        ]
        measurement = sweep.AvailableDiskMeasurement(
            datetime.fromtimestamp(now, PACIFIC),
            sweep.EarlierDiskMeasurement(datetime.fromtimestamp(now - 600, PACIFIC)),
            directories, 30 * GIB,
        )
        previous = sweep.FloorRecord(now - 60, 30 * GIB, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert())
        message = sweep.floor_alert_text(now, 35 * GIB, previous, 20 * GIB, 0,
                                         ["removed more than 32 GiB in one sweep"], measurement)
        self.assertLessEqual(len(message), 1024)
        for index in range(3):
            self.assertIn(f"directory{index}", message)
            self.assertIn(f"child{index}", message)

    def test_host_key_then_default_key(self) -> None:
        values = {"sweep_free_floor_gib.natedev": "500", "sweep_free_floor_gib": "50", "sweep_free_floor_gib.mac": "x"}
        self.assertEqual(sweep.floor_bytes(values, "natedev"), (500 * GIB, "sweep_free_floor_gib.natedev"))
        self.assertEqual(sweep.floor_bytes(values, "other"), (50 * GIB, "sweep_free_floor_gib"))
        self.assertEqual(sweep.floor_bytes(values, "mac"), (None, "sweep_free_floor_gib.mac"))
        self.assertEqual(sweep.floor_bytes({}, "natedev"), (None, None))

    def test_unreadable_parent_preserves_discovery_of_the_git_style_cache(self) -> None:
        base = self.base()
        target = base / ".git" / scratch.STYLE_TARGET_NAME
        _ = unit(target / "debug", "deps", "style", APP, time.time() - DAY)
        _ = (target / sweep.RUSTC_INFO).write_text("{}")
        scan = os.scandir

        def deny_parent(path: str) -> object:
            if path == str(base):
                raise PermissionError("the parent cannot be listed")
            return scan(path)

        with mock.patch.object(os, "scandir", side_effect=deny_parent):
            self.assertEqual(sweep.target_dirs([str(base)]), [str(target)])

    def test_finds_cargo_targets_and_nothing_inside_them(self) -> None:
        base = self.base()
        _ = cargo_target(base, "repo", APP, time.time())
        _ = cargo_target(base / "repo" / "target", "nested", DEMO, time.time())
        _ = cargo_target(base / ".git", "hidden", TOOL, time.time())
        _ = write(base / "uv" / scratch.CACHE_TAG)
        self.assertEqual(sweep.target_dirs([str(base)]),
                         [str(base / "repo" / "target"), str(base / "repo" / "target" / "nested" / "target")])

    def test_discovery_branches_preserve_depth_and_reset_only_at_targets(self) -> None:
        base = self.base()
        _ = write_config_fixture(conf.path("lint"), "sweep_floor_search_depth=1\n")
        _ = write(base / "Cargo.toml", 0)
        _ = write(base / "left" / "too-deep" / sweep.RUSTC_INFO, 0)
        target = base / "right"
        _ = write(target / sweep.RUSTC_INFO, 0)
        _ = write(target / "nested" / sweep.RUSTC_INFO, 0)
        _ = write(target / "debug" / ".fingerprint" / "Cargo.toml", 0)
        checkouts: list[str] = []
        self.assertEqual(sweep.target_dirs([str(base)], checkouts=checkouts),
                         [str(target), str(target / "nested")])
        self.assertEqual(checkouts, [str(base)])

    def test_cache_trace_targets_are_scratch_floor_targets_and_sccache_is_not_a_target(self) -> None:
        home = self.output_fixture()
        root = home / ".cache" / "trace-targets" / "rich-placement-1ha815wz"
        _ = unit(root / "debug", "deps", "hana", APP, time.time() - DAY)
        _ = (root / sweep.RUSTC_INFO).write_text("{}")
        # sccache's layout: two levels of one-character folders, then entries; no rustc info, no cargo tag.
        _ = write(home / ".cache" / "sccache" / "0" / "1" / "01d2c3b4a5968778")
        _ = write(home / ".cache" / "sccache" / "debug" / ".fingerprint" / "x" / "y")
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(home)}))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "lint.conf", "sweep_floor_roots=~/.cache\n")
        self.assertIn("~/.cache", conf.read("lint").words("sweep_floor_roots"))
        found = sweep.target_dirs([root for root in conf.read("lint").words("sweep_floor_roots") if root.startswith("~/.cache")])
        self.assertEqual(found, [str(root)])

    def test_exhausted_cache_tells_the_holding_session_and_pages_only_when_none_was_told(self) -> None:
        base = self.base()
        busy_tree, _ = cargo_target(base, "busy", DEMO, time.time())
        lock_path = busy_tree / sweep.LOCK_NAMES[0]
        lock = os.open(lock_path, os.O_RDONLY | os.O_CREAT)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with (mock.patch.object(sweep, "holder_sessions", return_value={os.getpid(): "hana-unit"}) as found,
              mock.patch.object(sweep, "send_holder_message") as tell,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            for delivered in (True, False):
                with self.subTest(delivered=delivered):
                    sweep.floor_record_path().unlink(missing_ok=True)
                    found.reset_mock()
                    tell.reset_mock()
                    send.reset_mock()
                    tell.return_value = (sweep.FloorChannelOutcome.DELIVERED if delivered
                                         else sweep.FloorChannelOutcome.FAILED)
                    self.assertEqual(self.hold(base, 10 * GIB, [9 * GIB, 9 * GIB], recorded=True)[0], 0)
                    found.assert_called_once_with([os.getpid()])
                    self.assertEqual(tell.call_args.args[0], "hana-unit")
                    told = cast(str, tell.call_args.args[1])
                    self.assertIn(f"{busy_tree.parent} (", told)
                    self.assertIn(f"pid {os.getpid()} holds the cargo lock {lock_path}", told)
                    self.assertIn(f"Pid {os.getpid()} in your session holds 1 target", told)
                    self.assertIn("If the process is stale, stop it.", told)
                    message = cast(str, send.call_args.args[0])
                    if delivered:
                        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
                        self.assertNotIn("phone", send.call_args.kwargs)
                        self.assertIn("; session hana-unit was told", message)
                        self.assertIn("No phone alert was attempted for this event.", message)
                    else:
                        cast(mock.Mock, sweep.send_phone_push).assert_not_called()
                        self.assertIn("; the message to session hana-unit failed", message)
                        self.assertNotIn("phone", send.call_args.kwargs)
                    record = self.saved_record()
                    self.assertIsInstance(record.push_history, sweep.DeliveredAlert)

    def test_enclosing_cargo_target_finds_a_cache_tagged_target(self) -> None:
        tree, program = cargo_tag_target(self.base(), "tagged", APP, time.time())
        self.assertEqual(
            sweep.enclosing_cargo_target(str(program)),
            sweep.EnclosingCargoTarget(str(tree.parent)),
        )

    def test_enclosing_cargo_target_includes_the_path_itself(self) -> None:
        base = self.base()
        outer_tree, _ = cargo_target(base, "outer", APP, time.time())
        inner_tree, _ = cargo_target(outer_tree, "inner", DEMO, time.time())
        inner = inner_tree.parent
        self.assertEqual(sweep.enclosing_cargo_target(str(inner)), sweep.EnclosingCargoTarget(str(inner)))

    def test_target_dirs_finds_cargo_tag_beside_a_build_tree(self) -> None:
        base = self.base()
        _, _ = cargo_tag_target(base, "repo", APP, time.time())

        self.assertEqual(sweep.target_dirs([str(base)]), [str(base / "repo" / "target")])

    def test_target_dirs_ignores_cargo_tag_without_a_build_tree_and_floor_preserves_it(self) -> None:
        base = self.base()
        registry = base / "registry"
        registry.mkdir()
        tag = registry / sweep.CACHE_TAG
        _ = tag.write_text(f"Signature: cargo\n{sweep.CARGO_TAG_LINE}\n")
        registry_file = write(registry / "index")
        _, removable = cargo_target(base, "removable", APP, time.time() - DAY)

        self.assertNotIn(str(registry), sweep.target_dirs([str(base)]))
        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)

        self.assertEqual(status, 0)
        self.assertTrue(tag.exists())
        self.assertTrue(registry_file.exists())
        self.assertTrue(removable.exists())
        self.assert_manual_review(removable.parents[2])

    def test_target_dirs_ignores_another_tools_cache_tag_beside_a_build_tree(self) -> None:
        base = self.base()
        root = base / "other" / "target"
        _ = unit(root / "debug", "deps", "other", APP, time.time())
        _ = (root / sweep.CACHE_TAG).write_text(
            scratch.CACHE_TAG_SIGNATURE + "\n"
            + "# This file is a cache directory tag created by another tool.\n"
        )

        self.assertNotIn(str(root), sweep.target_dirs([str(base)]))

    def test_floor_lists_older_rust_output_before_recent_tmp_output(self) -> None:
        base = self.base()
        now = time.time()
        older, managed = cargo_target(base / "home" / "rust", "managed", APP, now - 3 * 3600)
        newer, scratch = cargo_target(base / "scratch", "recent", DEMO, now - 10 * 60)
        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(managed.exists())
        self.assertTrue(scratch.exists())
        self.assert_manual_review(older.parent, newer.parent)

    def test_floor_lists_idle_targets_even_when_the_oldest_could_cover_the_shortfall(self) -> None:
        base = self.base()
        now = time.time()
        _, older = cargo_target(base, "older", APP, now - 9 * 3600)
        recent_tree, recent = cargo_target(base, "recent", DEMO, now - 60)
        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(older.exists())
        self.assertTrue(recent.exists())
        self.assert_manual_review(older.parents[2], recent_tree.parent)

    def test_floor_scan_estimates_each_targets_candidates_without_shortfall_or_shared_link_credit(self) -> None:
        for shortfall in (1, GIB):
            with self.subTest(shortfall=shortfall):
                base = self.base()
                now = time.time() - DAY
                whole, whole_file = self.residue_target(base, "whole", now)
                tree, output = cargo_target(base, "unit", APP, now)
                outside_tree, outside_file = cargo_target(base, "outside", DEMO, now)
                os.link(outside_file, base / "outside-link")
                first_tree, shared = cargo_target(base, "shared-first", TOOL, now)
                second_tree, second = cargo_target(base, "shared-second", STALE, now)
                second.unlink()
                os.link(shared, second)
                busy_tree, busy_file = cargo_target(base, "busy", MY_TOOL, now)
                targets = [whole, tree.parent, outside_tree.parent, first_tree.parent, second_tree.parent]
                totals = {str(root): sweep.directory_blocks(str(root)) for root in targets}
                expected = {str(whole): whole_file.stat().st_blocks * 512 + (whole / sweep.RUSTC_INFO).stat().st_blocks * 512}
                for build_tree, payload in ((tree, output), (outside_tree, outside_file),
                                             (first_tree, shared), (second_tree, second)):
                    fingerprint, = (build_tree / ".fingerprint").glob("*/*.json")
                    expected[str(build_tree.parent)] = fingerprint.stat().st_blocks * 512 + (
                        payload.stat().st_blocks * 512 if build_tree == tree else 0)
                with mock.patch.object(sweep, "process_uses", return_value={
                        str(busy_tree.parent): sweep.TargetUse(123, "works in target")}):
                    status, _ = self.hold(base, 10 * GIB, [10 * GIB - shortfall, 10 * GIB], recorded=True)
                self.assertEqual(status, 0)
                row, = [row for row in self.build_log_rows() if row.get("kind") == "floor_scan"]
                rows = cast(list[dict[str, object]], row["idle_targets"])
                self.assertEqual({item["folder"] for item in rows}, set(totals))
                self.assertTrue(busy_file.exists())
                for item in rows:
                    root = cast(str, item["folder"])
                    self.assertEqual(item["bytes"], totals[root])
                    self.assertEqual(item.get("takeable_bytes", item["bytes"]), expected[root])
                    if root in {str(outside_tree.parent), str(first_tree.parent), str(second_tree.parent)}:
                        self.assertEqual(item["reason"], "links outside the target")
                    if expected[root] == totals[root]:
                        self.assertNotIn("takeable_bytes", item)
                        self.assertNotIn("reason", item)

    def test_floor_scan_reuses_target_discovery_for_nested_roots(self) -> None:
        base = self.base()
        outer, _ = self.residue_target(base, "outer", time.time() - DAY)
        nested, _ = cargo_target(outer, "proof", APP, time.time())
        with mock.patch.object(sweep, "target_dirs", wraps=sweep.target_dirs) as discover:
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertEqual(discover.call_count, 1, "the nested-root inventory belongs to this pass")
        row, = [row for row in self.build_log_rows() if row.get("kind") == "floor_scan"]
        self.assertEqual({item["folder"] for item in cast(list[dict[str, object]], row["idle_targets"])},
                         {str(outer), str(nested.parent)})

    def test_floor_scan_distinguishes_internal_unclaimed_links_from_external_links(self) -> None:
        base = self.base()
        used = time.time() - DAY
        internal_tree, internal = cargo_target(base, "internal", APP, used)
        external_tree, external = cargo_target(base, "external", DEMO, used)
        unclaimed = internal_tree.parent / "tmp" / "keep"
        unclaimed.parent.mkdir()
        os.link(internal, unclaimed)
        os.link(external, base / "outside-link")
        expected: dict[str, tuple[int, str]] = {}
        for tree, reason in ((internal_tree, "links outside the take candidates"),
                             (external_tree, "links outside the target")):
            fingerprint, = (tree / ".fingerprint").glob("*/*.json")
            expected[str(tree.parent)] = (fingerprint.stat().st_blocks * 512, reason)

        self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)[0], 0)

        row, = [row for row in self.build_log_rows() if row.get("kind") == "floor_scan"]
        rows = cast(list[dict[str, object]], row["idle_targets"])
        self.assertEqual({item["folder"] for item in rows}, set(expected))
        for item in rows:
            self.assertEqual((item["takeable_bytes"], item["reason"]), expected[cast(str, item["folder"])])
        self.assertTrue(unclaimed.exists())
        self.assertTrue((base / "outside-link").exists())

    def test_unstamped_outer_last_use_ignores_a_new_nested_targets_container(self) -> None:
        base = self.base()
        now = time.time()
        outer, residue = self.residue_target(base, "outer", now - 3 * DAY, stamp=False)
        nested, nested_file = cargo_target(outer, "proof", APP, now)
        os.utime(nested.parent.parent, (now, now))
        _, middle = cargo_target(base, "middle", DEMO, now - DAY)
        status, output = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(residue.exists())
        self.assertTrue(middle.exists())
        self.assertTrue(nested_file.exists())
        self.assertIn(f"lists {outer}, last used", output)
        self.assert_manual_review(outer, middle.parents[2], nested.parent)

    def locked_floor(self, base: Path, started: float, *, pid: int = 321,
                     name: str = "floor.lock", record: str = "",
                     command: tuple[str, ...] = ("python3", "sweep.py", "--floor-only")) -> Path:
        """An actual contended flock, with its holder's private process record and config."""
        path = base / name
        guard = sweep.try_lock(str(path))
        assert guard is not None
        self.addCleanup(os.close, guard)
        _ = path.write_text(record or json.dumps({"pid": pid, "started_at": started}))
        proc = base / "proc"
        fake_process(proc, pid, argv=command)
        config = conf.path("lint")
        _ = write_config_fixture(config, "floor_lock_alert_minutes=7\n")
        _ = self.enterContext(mock.patch.object(sweep, "PROC_DIR", str(proc)))
        _ = self.enterContext(mock.patch.object(sweep, "lock_holder", return_value=pid))
        return path

    def saved_record(self) -> sweep.FloorRecord:
        saved = sweep.read_floor_record(sweep.floor_record_path())
        self.assertIsInstance(saved, sweep.FloorRecord)
        assert isinstance(saved, sweep.FloorRecord)
        return saved

    def saved_receipts(self) -> tuple[sweep.CrossingReceipt, sweep.CrossingReceipt]:
        crossing = self.saved_record().phone_crossing
        self.assertIsInstance(crossing, sweep.OpenPhoneCrossing)
        assert isinstance(crossing, sweep.OpenPhoneCrossing)
        return crossing.natedev, crossing.phone

    def saved_lock_alert(self) -> sweep.FloorLockAlertState:
        return self.saved_record().lock_alert

    def test_lock_transition_reuses_the_observed_clock_and_suppresses_reported_holds(self) -> None:
        holder = sweep.UnreadableFloorLockHolder(321)
        process = sweep.OtherFloorProcess("python3 other_tool.py")
        first = sweep.next_lock_alert(sweep.NoFloorLockAlert(), holder, process, 1000)
        self.assertEqual(first, sweep.LockAlertTransition(
            sweep.ObservedUnreadableFloorHold(321, 1000),
            sweep.FloorLockAlertCandidate(321, 1000, "python3 other_tool.py",
                                          sweep.ReportedUnreadableFloorHold(321, 1000))))
        self.assertEqual(sweep.next_lock_alert(first.lock_alert, holder, process, 1400), first)
        reported = sweep.ReportedUnreadableFloorHold(321, 1000)
        self.assertEqual(sweep.next_lock_alert(reported, holder, process, 1600),
                         sweep.LockAlertTransition(reported, sweep.NoLockAlertNeeded()))
        self.assertEqual(sweep.next_lock_alert(reported, holder, sweep.LiveSweepProcess(), 1600),
                         sweep.LockAlertTransition(sweep.NoFloorLockAlert(), sweep.NoLockAlertNeeded()))
        changed = sweep.next_lock_alert(reported, sweep.UnreadableFloorLockHolder(654),
                                        sweep.UnreadableFloorProcess(), 1700)
        self.assertEqual(changed, sweep.LockAlertTransition(
            sweep.ObservedUnreadableFloorHold(654, 1700),
            sweep.FloorLockAlertCandidate(654, 1700, "command is unreadable",
                                          sweep.ReportedUnreadableFloorHold(654, 1700))))

    def test_lock_observation_writes_only_when_its_state_changes(self) -> None:
        base = self.base()
        path = self.locked_floor(base, 100, record="broken", command=("python3", "other_tool.py"))
        with (mock.patch.object(time, "time", return_value=1000) as clock,
              mock.patch.object(sweep, "write_floor_record", wraps=sweep.write_floor_record) as save,
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            self.assertEqual(save.call_count, 1)
            self.assertEqual(self.saved_lock_alert(), sweep.ObservedUnreadableFloorHold(321, 1000))
            clock.return_value = 1200
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            self.assertEqual(save.call_count, 1)
            clock.return_value = 1420
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            self.assertEqual(save.call_count, 2)
            self.assertEqual(self.saved_lock_alert(), sweep.ReportedUnreadableFloorHold(321, 1000))
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            self.assertEqual(save.call_count, 2)
            self.assertEqual(send.call_count, 1)
            with mock.patch.object(sweep, "lock_holder", return_value=None):
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
                self.assertEqual(save.call_count, 3)
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
                self.assertEqual(save.call_count, 3)
            self.assertEqual(self.saved_lock_alert(), sweep.NoFloorLockAlert())

    def test_missing_lock_observation_preserves_the_delivered_holder_receipt(self) -> None:
        base = self.base()
        path = self.locked_floor(base, 100, command=("python3", "other_tool.py"))
        with (mock.patch.object(time, "time", return_value=1000),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send):
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            receipt = self.saved_lock_alert()
            self.assertIsInstance(receipt, sweep.DeliveredFloorLockAlert)
            with mock.patch.object(sweep, "lock_holder", return_value=None):
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            self.assertEqual(self.saved_lock_alert(), receipt)
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
        self.assertEqual(send.call_count, 1)

    def test_lock_acquisition_clears_an_observation_through_the_shared_transition(self) -> None:
        base = self.base()
        previous = sweep.FloorRecord(1000, GIB, 0, sweep.NoDeliveredAlert(), sweep.NoDeliveredAlert(),
                                     lock_alert=sweep.ObservedUnreadableFloorHold(321, 900))
        sweep.write_floor_record(sweep.floor_record_path(), previous)
        with (mock.patch.object(sweep, "next_lock_alert", wraps=sweep.next_lock_alert) as transitions,
              mock.patch.object(sweep, "write_floor_record", wraps=sweep.write_floor_record) as saves):
            self.assertEqual(self.hold(base, 300 * GIB, [GIB], scanned=301 * GIB, recorded=True)[0], 0)
            self.assertEqual(self.hold(base, 300 * GIB, [GIB], scanned=301 * GIB, recorded=True)[0], 0)
        self.assertEqual(transitions.call_count, 2)
        self.assertTrue(all(isinstance(call.args[1], sweep.NoFloorLockHolder) for call in transitions.call_args_list))
        reset_records = [cast(sweep.FloorRecord, call.args[1]) for call in saves.call_args_list
                         if cast(sweep.FloorRecord, call.args[1]).measured_at == previous.measured_at]
        self.assertEqual(len(reset_records), 1)
        self.assertEqual(reset_records[0].lock_alert, sweep.NoFloorLockAlert())
        self.assertEqual(self.saved_lock_alert(), sweep.NoFloorLockAlert())

    def test_old_unreadable_hold_records_decode_delivery_as_named_states(self) -> None:
        _ = self.base()
        path = sweep.floor_record_path()
        for delivered, expected in ((False, sweep.ObservedUnreadableFloorHold(321, 1000)),
                                    (True, sweep.ReportedUnreadableFloorHold(321, 1000))):
            with self.subTest(delivered=delivered):
                _ = path.write_text(json.dumps({"measured_at": 1000, "free_bytes": GIB, "build_cache_bytes": 0,
                                               "lock_alert": {"pid": 321, "first_observed_at": 1000,
                                                              "alert_delivered": delivered}}))
                self.assertEqual(self.saved_lock_alert(), expected)

    def test_live_sweep_holder_past_the_alert_delay_sends_no_alert(self) -> None:
        base = self.base()
        now = time.time()
        path = self.locked_floor(base, now - 8 * 60)
        with mock.patch.object(time, "time", return_value=now), mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            sweep.alert_floor_lock(str(path), 2 * GIB, 300 * GIB)
            send.assert_not_called()

    def test_sweep_script_argument_does_not_suppress_another_holders_alert(self) -> None:
        base = self.base()
        now = time.time()
        path = self.locked_floor(base, now - 8 * 60,
                                 command=("python3", "other_tool.py", "sweep.py"))
        with mock.patch.object(time, "time", return_value=now), mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            sweep.alert_floor_lock(str(path), 2 * GIB, 300 * GIB)
            self.assertEqual(send.call_count, 1)

    def test_overdue_floor_lock_alert_is_once_per_hold_and_repeats_for_a_new_hold_by_the_same_pid(self) -> None:
        base = self.base()
        now = time.time()
        path = self.locked_floor(base, now - 8 * 60, command=("python3", "other_tool.py"))
        with mock.patch.object(time, "time", return_value=now), mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            for _ in range(2):
                self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
            self.assertEqual(send.call_count, 1)
            message = cast(str, send.call_args.args[0])
            for text in ("321", "python3 other_tool.py", "2.0 GiB", "300.0 GiB"):
                self.assertIn(text, message)
            cast(mock.Mock, sweep.send_phone_push).assert_not_called()
            _ = path.write_text(json.dumps({"pid": 321, "started_at": now - 9 * 60}))
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
            self.assertEqual(send.call_count, 2)

    def overlap_floor_alert(self, path: Path, competing: Callable[[], object]) -> list[str]:
        """Pause one send while another real operation reaches the same floor state."""
        sending, finish_send, competing_started = Event(), Event(), Event()
        messages: list[str] = []

        def send(message: str, **settings: object) -> sweep.FloorChannelOutcome:
            cast(mock.Mock, sweep.send_phone_push).assert_not_called()
            self.assertIsInstance(settings["lint_settings"], conf.ConfigRead)
            messages.append(message)
            if len(messages) == 1:
                sending.set()
                if not finish_send.wait(TEST_HANG_GUARD_SECS):
                    raise AssertionError("the competing floor operation did not release the delayed send")
            return DELIVERED_NATEDEV_ALERT

        def run_competing() -> object:
            competing_started.set()
            return competing()

        with mock.patch.object(sweep, "send_floor_alert", side_effect=send), ThreadPoolExecutor(2) as workers:
            first = workers.submit(sweep.alert_floor_lock, str(path), 2 * GIB, 300 * GIB)
            try:
                self.assertTrue(sending.wait(TEST_HANG_GUARD_SECS), "the first overdue hold must reach the send")
                second = workers.submit(run_competing)
                self.assertTrue(competing_started.wait(TEST_HANG_GUARD_SECS),
                                "the competing floor operation did not start")
                try:
                    _ = second.result(timeout=1)
                except TimeoutError:
                    # A serialized operation can finish only after the delayed send returns.
                    pass
            finally:
                finish_send.set()
            _ = LauncherHangGuard("first floor operation after the send release").result(first)
            _ = LauncherHangGuard("competing floor operation after the send release").result(second)
        return messages

    def test_overlapping_waiters_deliver_one_alert_for_the_same_hold(self) -> None:
        base = self.base()
        path = self.locked_floor(base, time.time() - DAY, command=("python3", "other_tool.py"))

        messages = self.overlap_floor_alert(path, lambda: sweep.alert_floor_lock(str(path), 2 * GIB, 300 * GIB))

        self.assertEqual(len(messages), 1)
        saved = self.saved_record()
        hold = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved.lock_alert, sweep.DeliveredFloorLockAlert(321, cast(float, hold["started_at"])))

    def test_delayed_lock_alert_and_new_measurement_preserve_each_others_records(self) -> None:
        base = self.base()
        now = time.time()
        path = self.locked_floor(base, now - DAY, name="alert.lock", command=("python3", "other_tool.py"))
        record_path = sweep.floor_record_path()
        sweep.write_floor_record(record_path, sweep.FloorRecord(
            now - 100, GIB, 3 * GIB, sweep.DeliveredAlert(now - 80), sweep.DeliveredAlert(now - 70)))

        def measure() -> int:
            _ = write_config_fixture(conf.path("lint"),
                                     f"sweep_floor_roots={base}\n" + "sweep_phone_floor_gib=0\n")
            with self.free_space([2 * GIB, 302 * GIB], scanned=302 * GIB):
                return sweep.hold_floor(300 * GIB, False)

        with mock.patch.object(time, "time", return_value=now):
            messages = self.overlap_floor_alert(path, measure)

        self.assertEqual(len(messages), 1)
        saved = sweep.read_floor_record(record_path)
        assert isinstance(saved, sweep.FloorRecord)
        self.assertEqual((saved.measured_at, saved.free_bytes, saved.build_cache_bytes), (now, 302 * GIB, 0))
        self.assertEqual((saved.alert_history, saved.push_history),
                         (sweep.DeliveredAlert(now - 80), sweep.DeliveredAlert(now - 70)))
        self.assertEqual(saved.lock_alert, sweep.DeliveredFloorLockAlert(321, now - DAY))

    def test_delayed_lock_alert_does_not_replace_a_newer_holds_receipt(self) -> None:
        base = self.base()
        now = time.time()
        path = self.locked_floor(base, now - 2 * DAY, command=("python3", "other_tool.py"))

        def newer_hold() -> None:
            _ = path.write_text(json.dumps({"pid": 321, "started_at": now - DAY}))
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)

        messages = self.overlap_floor_alert(path, newer_hold)

        self.assertEqual(len(messages), 2, "each of the two distinct holds must be reported once")
        saved = self.saved_record()
        self.assertEqual(saved.lock_alert, sweep.DeliveredFloorLockAlert(321, now - DAY))

    def test_recent_floor_lock_uses_its_start_time_and_the_configured_delay(self) -> None:
        base = self.base()
        now = time.time()
        path = self.locked_floor(base, now - 6 * 60, command=("python3", "other_tool.py"))
        os.utime(path, (now - 10 * DAY, now - 10 * DAY))
        with mock.patch.object(time, "time", return_value=now), mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
            send.assert_not_called()
            config = conf.path("lint")
            _ = write_config_fixture(config, "floor_lock_alert_minutes=5\n")
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
            send.assert_called_once()

    def test_failed_floor_lock_alert_is_retried_and_unreadable_holders_do_not_alert(self) -> None:
        base = self.base()
        now = time.time()
        path = self.locked_floor(base, now - DAY, command=("python3", "other_tool.py"))
        with mock.patch.object(time, "time", return_value=now), mock.patch.object(
                sweep, "send_floor_alert", side_effect=[FAILED_NATEDEV_ALERT, DELIVERED_NATEDEV_ALERT]) as send:
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
            self.assertEqual(send.call_count, 2)
        with mock.patch.object(sweep, "send_floor_alert") as send:
            for record_text in ("broken", json.dumps({"pid": 999, "started_at": now - DAY})):
                with self.subTest(record=record_text):
                    _ = path.write_text(record_text)
                    self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
                    send.assert_not_called()
        with mock.patch.object(sweep, "lock_holder", return_value=None), mock.patch.object(
                sweep, "send_floor_alert") as send:
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB], recorded=True)[0], 0)
            send.assert_not_called()

    def test_unreadable_hold_keeps_its_first_observation_until_the_configured_delay(self) -> None:
        base = self.base()
        path = self.locked_floor(base, 100, record="broken", command=("python3", "other_tool.py"))
        with mock.patch.object(time, "time") as clock, mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            for now in (1000, 1200, 1419):
                clock.return_value = now
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
                self.assertEqual(self.saved_lock_alert(), sweep.ObservedUnreadableFloorHold(321, 1000))
                send.assert_not_called()
            clock.return_value = 1420
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            send.assert_called_once()
            message = cast(str, send.call_args.args[0])
            self.assertIn("321 (python3 other_tool.py)", message)

    def test_unreadable_hold_resets_its_clock_for_a_new_pid(self) -> None:
        base = self.base()
        path = self.locked_floor(base, 100, record="broken", command=("python3", "other_tool.py"))
        with mock.patch.object(time, "time") as clock, mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            clock.return_value = 1000
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            clock.return_value = 1420
            with mock.patch.object(sweep, "lock_holder", return_value=654):
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
                self.assertEqual(self.saved_lock_alert(), sweep.ObservedUnreadableFloorHold(654, 1420))
                send.assert_not_called()
                clock.return_value = 1840
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            send.assert_called_once()
            self.assertIn("654 (command is unreadable)", cast(str, send.call_args.args[0]))

    def test_unreadable_hold_resets_its_clock_when_the_lock_is_free(self) -> None:
        base = self.base()
        path = self.locked_floor(base, 100, record="broken", command=("python3", "other_tool.py"))
        with mock.patch.object(time, "time") as clock, mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            clock.return_value = 1000
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            with mock.patch.object(sweep, "lock_holder", return_value=None):
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            clock.return_value = 1420
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            send.assert_not_called()
            self.assertEqual(self.saved_lock_alert(), sweep.ObservedUnreadableFloorHold(321, 1420))

    def test_unreadable_hold_retries_a_failed_delivery(self) -> None:
        base = self.base()
        path = self.locked_floor(base, 100, record="broken", command=("python3", "other_tool.py"))
        with mock.patch.object(time, "time") as clock, mock.patch.object(
                sweep, "send_floor_alert", side_effect=[FAILED_NATEDEV_ALERT, DELIVERED_NATEDEV_ALERT]) as send:
            clock.return_value = 1000
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            clock.return_value = 1420
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            self.assertEqual(self.saved_lock_alert(), sweep.ObservedUnreadableFloorHold(321, 1000))
            clock.return_value = 1421
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            self.assertEqual(send.call_count, 2)

    def test_live_sweep_with_unreadable_identity_sends_no_alert(self) -> None:
        base = self.base()
        path = self.locked_floor(base, 100, record="broken")
        with mock.patch.object(time, "time") as clock, mock.patch.object(
                sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT) as send:
            for now in (1000, 1420, 1900):
                clock.return_value = now
                sweep.alert_floor_lock(str(path), GIB, 300 * GIB)
            send.assert_not_called()

    def test_lock_contention_above_the_floor_and_dry_runs_send_no_lock_alert(self) -> None:
        base = self.base()
        _ = self.locked_floor(base, time.time() - DAY, command=("python3", "other_tool.py"))
        with mock.patch.object(sweep, "send_floor_alert") as send:
            self.assertEqual(self.hold(base, 300 * GIB, [301 * GIB], recorded=True)[0], 0)
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB, 2 * GIB], dry_run=True, recorded=True)[0], 0)
            send.assert_not_called()

    def test_floor_assessment_does_not_record_a_removal_lock_holder(self) -> None:
        base = self.base()
        with mock.patch.object(sweep, "record_floor_lock") as stamp:
            self.assertEqual(self.hold(base, 300 * GIB, [2 * GIB, 300 * GIB], recorded=True)[0], 0)
        stamp.assert_not_called()
        self.assertEqual((base / "floor.lock").read_bytes(), b"")

    def test_floor_scan_records_the_post_scan_shortfall_and_idle_targets_oldest_first(self) -> None:
        base = self.base()
        now = time.time()
        recent_tree, _ = cargo_target(base, "a-recent", APP, now - 60)
        older_tree, _ = cargo_target(base, "z-older", DEMO, now - 9 * 3600)
        targets = [older_tree.parent, recent_tree.parent]
        expected = [{"folder": str(target), "last_use": used,
                     "bytes": sweep.directory_blocks(str(target)),
                     "takeable_bytes": sweep.directory_blocks(str(target))
                     - (target / sweep.RUSTC_INFO).stat().st_blocks * 512,
                     "reason": "output outside take candidates"}
                    for target, used in zip(targets, (now - 9 * 3600, now - 60))]
        with mock.patch.object(time, "time", return_value=now):
            status, _ = self.hold(base, 10 * GIB, [8 * GIB, 10 * GIB], scanned=10 * GIB - 1, recorded=True)
        self.assertEqual(status, 0)
        scans = [row for row in self.build_log_rows() if row.get("kind") == "floor_scan"]
        self.assertEqual(len(scans), 1)
        row = scans[0]
        self.assertEqual((row["at"], row["free_after_scan"], row["floor"], row["shortfall"]),
                         (store.utc_iso(now), 10 * GIB - 1, 10 * GIB, 1))
        self.assertEqual(row["idle_targets"], expected)

    def test_floor_dry_run_under_the_floor_writes_no_scan_row(self) -> None:
        base = self.base()
        _, output = cargo_target(base, "kept", APP, time.time() - DAY)
        status, _ = self.hold(base, 10 * GIB, [8 * GIB, 10 * GIB], True, scanned=10 * GIB - 1, recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        self.assertEqual(self.build_log_rows(), [])

    def test_floor_scan_above_the_floor_writes_no_scan_row(self) -> None:
        base = self.base()
        _, output = cargo_target(base, "kept", APP, time.time() - DAY)
        status, _ = self.hold(base, 10 * GIB, [8 * GIB, 11 * GIB], scanned=11 * GIB, recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output.exists())
        self.assertEqual(self.build_log_rows(), [])

    def test_floor_orders_old_tmp_and_rust_targets_by_last_use(self) -> None:
        base = self.base()
        now = time.time()
        _, older = cargo_target(base / "home" / "rust", "older", APP, now - 5 * 3600)
        _, scratch = cargo_target(base / "scratch", "old", DEMO, now - 2 * 3600)

        status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)

        self.assertEqual(status, 0)
        self.assertTrue(older.exists())
        self.assertTrue(scratch.exists())
        self.assert_manual_review(older.parents[2], scratch.parents[2])

    def test_floor_report_lists_targets_by_last_use_in_both_modes(self) -> None:
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                base = self.base()
                now = time.time()
                targets: list[Path] = []
                outputs: list[Path] = []
                for position, name in enumerate(("oldest", "middle", "newest")):
                    tree, output = cargo_target(base, name, APP, now - (3 - position) * DAY)
                    _ = output.write_bytes(os.urandom(65536 * (position + 1)))
                    targets.append(tree.parent)
                    outputs.append(output)
                shortfall = sum(sweep.directory_blocks(str(target)) for target in targets)

                status, report = self.hold(base, 10 * GIB, [10 * GIB - shortfall, 10 * GIB], dry_run, recorded=True)

                self.assertEqual(status, 0)

                lines = [line for line in report.splitlines() if line.startswith("lint sweep: the floor lists ")]
                self.assertEqual([line.removeprefix("lint sweep: the floor lists ").rsplit(", last used ", 1)[0]
                                  for line in lines], [str(target) for target in targets])
                self.assertTrue(all(output.exists() for output in outputs))
                self.assert_manual_review(*([] if dry_run else targets))

    def test_floor_lists_recent_output_after_older_output_when_both_are_idle(self) -> None:
        base = self.base()
        now = time.time()
        older_tree, older = cargo_target(base, "older", APP, now - 2 * 3600)
        _, recent = cargo_target(base / "scratch", "recent", DEMO, now - 10 * 60)
        shortfall = sweep.directory_blocks(str(older_tree.parent)) + 1

        status, output = self.hold(base, 10 * GIB, [10 * GIB - shortfall, 10 * GIB], recorded=True)

        self.assertEqual(status, 0)
        self.assertTrue(older.exists())
        self.assertTrue(recent.exists())
        self.assertIn(f"lists {base / 'older' / 'target'}", output)
        self.assertIn(f"lists {base / 'scratch' / 'recent' / 'target'}", output)
        self.assert_manual_review(older_tree.parent, recent.parents[2])

    def test_below_the_floor_a_held_scratch_target_is_left_for_a_managed_target(self) -> None:
        base = self.base()
        scratch_tree, scratch = cargo_target(base / "scratch", "held", APP, time.time())
        lock = os.open(scratch_tree / sweep.LOCK_NAMES[0], os.O_RDONLY | os.O_CREAT)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        _, managed = cargo_target(base, "managed", DEMO, time.time() - DAY)

        status, output = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)

        self.assertEqual(status, 0)
        self.assertTrue(scratch.exists())
        self.assertTrue(managed.exists())
        self.assertIn("1 left alone while a build or test run uses them", output)
        self.assertIn(f"lists {base / 'managed' / 'target'}", output)
        self.assert_manual_review(managed.parents[2])

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the process scan reads /proc")
    def test_below_the_floor_a_target_a_test_binary_runs_from_is_left_alone(self) -> None:
        process_uses = sweep.process_uses
        base = self.base()
        tree, tested = cargo_target(base, "tested", APP, time.time() - DAY)
        _, idle = cargo_target(base, "idle", DEMO, time.time() - 3600)
        binary = tree / "deps" / "hana-f4b61d2f4762c609"
        test = run_from(binary)
        self.addCleanup(test.wait)
        self.addCleanup(test.kill)
        proc = base / "proc"
        proc.mkdir()
        (proc / str(test.pid)).symlink_to(Path("/proc") / str(test.pid), target_is_directory=True)

        def own_process_uses(targets: Sequence[str], _proc: str = sweep.PROC_DIR) -> dict[str, sweep.TargetUse]:
            return process_uses(targets, str(proc))

        with mock.patch.object(sweep, "process_uses", side_effect=own_process_uses):
            status, output = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)

        self.assertEqual(status, 0)
        self.assertTrue(tested.exists())
        self.assertTrue(binary.exists())
        self.assertTrue(idle.exists())
        self.assertIn(f"lint sweep: pid {test.pid} runs {binary}; {base / 'tested' / 'target'} left alone", output)
        self.assertIn("1 left alone while a build or test run uses them", output)
        self.assert_manual_review(idle.parents[2])

    def test_floor_lists_a_target_with_a_cache_tag(self) -> None:
        base = self.base()
        _, output_file = cargo_tag_target(base, "tagged", APP, time.time() - DAY)
        root = base / "tagged" / "target"

        status, output = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)

        self.assertEqual(status, 0)
        self.assertTrue(output_file.exists())
        self.assertIn("the floor lists ", output)
        self.assertIn(f"lists {root},", output)
        self.assert_manual_review(root)

    def test_floor_lists_the_least_recently_used_target_first(self) -> None:
        base = self.base()
        now = time.time()
        _, idle = cargo_target(base, "idle", APP, now - 3 * 3600)
        idle_record = base / "idle" / "target" / "debug" / ".fingerprint" / f"idle-{APP}" / "bin-idle.json"
        os.utime(idle_record, (now - 3600, now - 3 * 3600))
        _, recent = cargo_target(base, "recent", DEMO, now - 5 * 3600)
        recent_record = base / "recent" / "target" / "debug" / ".fingerprint" / f"recent-{DEMO}" / "bin-recent.json"
        os.utime(recent_record, (now - 600, now - 5 * 3600))
        status, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(idle.exists())
        self.assertTrue(recent.exists())
        self.assertIn("review 2 build units", output)
        self.assertIn("the floor lists ", output)
        self.assertIn(f" lists {base / 'idle' / 'target'}, last used {sweep.when(now - 3600)}", output)
        self.assert_manual_review(idle.parents[2], recent.parents[2])

    def test_floor_lists_the_last_use_of_each_target(self) -> None:
        base = self.base()
        now = time.time()
        _, newer = cargo_target(base, "unstamped", APP, now - 5 * 3600)
        _, older = cargo_target(base, "stamped", DEMO, now - 10 * 3600)
        stamp = base / "stamped" / "target" / sweep.USE_STAMP
        _ = stamp.touch()
        os.utime(stamp, (now - 3600, now - 3600))
        _, output = self.hold(base, 10 * GIB, [10 * GIB - 2 * SIZE, 10 * GIB], recorded=True)
        self.assertTrue(newer.exists())
        self.assertTrue(older.exists())
        self.assertIn(f"{newer.parents[2]}, last used {sweep.when(now - 5 * 3600)}", output)
        self.assertIn(f"{older.parents[2]}, last used {sweep.when(now - 3600)}", output)
        self.assert_manual_review(newer.parents[2], older.parents[2])

    def test_a_fresh_stamp_outweighs_older_units(self) -> None:
        base = self.base()
        now = time.time()
        _, stamped = cargo_target(base, "stamped", APP, now - 5 * 3600)
        stamp = base / "stamped" / "target" / sweep.USE_STAMP
        _ = stamp.touch()
        os.utime(stamp, (now - 60, now - 60))
        _, unstamped = cargo_target(base, "unstamped", DEMO, now - 2 * 3600)
        _, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
        self.assertTrue(stamped.exists())
        self.assertTrue(unstamped.exists())
        self.assertIn(f"lists {base / 'unstamped' / 'target'}", output)
        self.assert_manual_review(unstamped.parents[2], stamped.parents[2])

    def test_floor_lists_each_target_once(self) -> None:
        base = self.base()
        now = time.time()
        old_tree, old = cargo_target(base, "old", APP, now - 5 * 3600)
        next_tree, first = cargo_target(base, "next", DEMO, now - 3 * 3600)
        second = unit(next_tree, "deps", "second", TOOL, now - 3600)
        scan = sweep.scan_roots([str(base / "old" / "target"), str(base / "next" / "target")],
                                [str(old_tree), str(next_tree)])
        old_group = next(group for group in scan.groups if group.build_tree == str(old_tree))
        shortfall = sweep.freed_by(old_group, scan, dict(scan.links)).bytes + 1
        _, output = self.hold(base, 10 * GIB, [10 * GIB - shortfall, 10 * GIB], recorded=True)
        self.assertTrue(old.exists())
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual(output.count("the floor lists"), 2)
        self.assert_manual_review(old_tree.parent, next_tree.parent)

    def test_dry_floor_lines_name_target_without_extra_removal_lines(self) -> None:
        base = self.base()
        now = time.time() - 3600
        _, output_file = cargo_target(base, "repo", APP, now)
        _, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], dry_run=True, recorded=True)
        self.assertTrue(output_file.exists())
        self.assertIn("the floor lists ", output)
        self.assertIn(f" lists {base / 'repo' / 'target'}, last used {sweep.when(now)}", output)
        self.assertNotIn("removed", output)

    def test_orphan_only_floor_sweep_names_its_target_and_size(self) -> None:
        base = self.base()
        tree, output_file = cargo_target(base, "repo", APP, time.time() - 3600)
        orphan = write(tree / "orphan")
        orphan_dep_info = dep_info(orphan)
        scan = sweep.scan_roots([str(base / "repo" / "target")], [str(tree)])
        remaining = dict(scan.links)
        orphaned = sum(sweep.freed_by(group, scan, remaining).bytes for group in scan.orphans)
        self.assertGreater(orphaned, 0)

        status, output = self.hold(base, 10 * GIB, [10 * GIB - orphaned, 10 * GIB], recorded=True)

        self.assertEqual(status, 0)
        self.assertTrue(orphan.exists())
        self.assertTrue(orphan_dep_info.exists())
        self.assertTrue(output_file.exists())
        self.assertIn(f"review {len(scan.orphans[0].entries)} orphaned files", output)
        self.assert_manual_review(tree.parent)
        self.assertEqual(self.review.rows[tree.parent].size, sweep.directory_blocks(str(tree.parent)))

    def test_floor_lists_both_groups_without_attempting_removal(self) -> None:
        base = self.base()
        failed, failed_output = cargo_target(base, "failed", APP, time.time() - 2 * DAY)
        other, other_output = cargo_target(base, "successful", DEMO, time.time() - DAY)
        with mock.patch.object(os, "rmdir", side_effect=OSError("assessment attempted removal")) as remove:
            status, _ = self.hold(base, 10 * GIB, [10 * GIB - 1, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        remove.assert_not_called()
        self.assertTrue(failed_output.exists())
        self.assertTrue(other_output.exists())
        self.assert_manual_review(failed.parent, other.parent)
        self.assertEqual(self.trim_rows(), [])

    def test_workspace_stamps_each_root_even_when_a_build_holds_it(self) -> None:
        base = self.base()
        first_tree, _ = cargo_target(base, "first", APP, time.time() - DAY)
        _, _ = cargo_target(base, "second", DEMO, time.time() - DAY)
        roots = [str(base / name / "target") for name in ("first", "second")]
        with mock.patch.object(sweep, "cargo_roots", return_value=roots), \
             mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "1024"}), redirect_stdout(io.StringIO()):
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, recent_minutes=60), 0)
            for root in roots:
                self.assertTrue((Path(root) / sweep.USE_STAMP).exists())
            for root in roots:
                os.utime(Path(root) / sweep.USE_STAMP, (1, 1))
            lock = os.open(first_tree / sweep.LOCK_NAMES[0], os.O_RDONLY | os.O_CREAT)
            self.addCleanup(os.close, lock)
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), False, recent_minutes=60), 0)
        for root in roots:
            self.assertGreater((Path(root) / sweep.USE_STAMP).stat().st_mtime, 1)

    def test_dry_workspace_sweep_leaves_every_root_unstamped(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "first", APP, time.time() - DAY)
        _, _ = cargo_target(base, "second", DEMO, time.time() - DAY)
        roots = [str(base / name / "target") for name in ("first", "second")]
        with mock.patch.object(sweep, "cargo_roots", return_value=roots), \
             mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "1024"}), redirect_stdout(io.StringIO()):
            self.assertEqual(sweep.sweep_workspace(None, conf.read("lint"), True, recent_minutes=60), 0)
        for root in roots:
            self.assertFalse((Path(root) / sweep.USE_STAMP).exists())

    def test_named_target_writes_no_use_stamp(self) -> None:
        base = self.base()
        _, _ = cargo_target(base, "repo", APP, time.time() - DAY)
        root = base / "repo" / "target"
        with mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "1024"}), redirect_stdout(io.StringIO()):
            self.assertEqual(sweep.sweep_workspace(str(root), conf.read("lint"), True, recent_minutes=60), 0)
        self.assertFalse((root / sweep.USE_STAMP).exists())

    def test_a_target_a_build_holds_is_left_alone(self) -> None:
        base = self.base()
        tree, held = cargo_target(base, "held", APP, time.time() - 5 * DAY)
        lock = os.open(tree / sweep.LOCK_NAMES[0], os.O_RDONLY | os.O_CREAT)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        _, other = cargo_target(base, "other", DEMO, time.time())
        _, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
        self.assertTrue(held.exists())
        self.assertTrue(other.exists())
        self.assertIn("1 left alone while a build or test run uses them", output)
        self.assert_manual_review(other.parents[2])

    def write_build_hold(self, base: Path, since: float) -> None:
        directory = base / "build-hold"
        directory.mkdir()
        _ = (directory / "holder-session").write_text(json.dumps({
            "holder": "build-speed", "since": datetime.fromtimestamp(since, PACIFIC).isoformat(),
            "for": "timed builds", "release_eta": "unknown",
        }))

    def test_state_override_moves_the_floor_lock_and_deletion_records_together(self) -> None:
        base = self.base()
        for name in ("first state", "second state"):
            state = base / name
            with mock.patch.dict(os.environ, {tmp_sweep.STATE_ENV: str(state)}), \
                 mock.patch.object(sweep, "recover_pending_trims"), \
                 mock.patch.object(sweep, "free_bytes", return_value=0), \
                 mock.patch.object(sweep, "try_lock", return_value=None) as acquire, \
                 mock.patch.object(sweep, "alert_floor_lock"), redirect_stdout(io.StringIO()):
                self.assertEqual(sweep.hold_floor(GIB, False), 0)
                acquire.assert_called_once_with(str(state / "floor.lock"))
                self.assertEqual(sweep.floor_record_path(), state / "floor.json")
                self.assertEqual(sweep.target_deletes_path(), state / tmp_sweep.TARGET_DELETES_NAME)
                self.assertTrue(state.is_dir())

    def test_own_deletes_do_not_hold_a_target_but_a_later_build_write_does(self) -> None:
        base = self.base()
        now = time.time()
        tree, removed = cargo_target(base, "external", APP, now - DAY)
        remaining = unit(tree, "deps", "remaining", DEMO, now - DAY)
        for path in tree.parent.rglob("*"):
            os.utime(path, (now - DAY, now - DAY))
        self.write_build_hold(base, now - 60)
        with mock.patch.object(time, "time", return_value=now):
            sweep.record_target_deletes([str(removed)], known_targets=[str(tree.parent)])
            # A coarse filesystem can date the delete up to two seconds after the clock reading.
            os.utime(tree / "deps", (now + 2, now + 2))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(sweep.build_hold_targets([str(tree.parent)], {}), {})
            recorded = cast(dict[str, object], json.loads(sweep.target_deletes_path().read_text()))
            self.assertEqual(recorded[str(tree.parent)], now)
            self.assertTrue(removed.exists())
            self.assertTrue(remaining.exists())
            os.utime(tree / "deps", (now + 3, now + 3))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(sweep.build_hold_targets([str(tree.parent)], {}),
                                 {str(tree.parent): sweep.BuildHoldTarget("build-speed")})

    def test_target_delete_records_the_nearest_enclosing_target(self) -> None:
        base = self.base()
        now = time.time()
        outer_tree, _ = cargo_target(base, "outer", APP, now)
        inner_tree, removed = cargo_target(outer_tree, "inner", DEMO, now)
        with mock.patch.object(time, "time", return_value=now):
            sweep.record_target_deletes([str(removed)])
        self.assertEqual(json.loads(sweep.target_deletes_path().read_text()), {str(inner_tree.parent): now})

    def test_target_delete_outside_cargo_targets_records_nothing(self) -> None:
        base = self.base()
        plain = write(base / "plain/debug/app")
        sweep.record_target_deletes([str(plain)])
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_delete_records_keep_recent_stamps_after_the_folder_is_gone(self) -> None:
        base = self.base()
        now = time.time()
        tree, removed = cargo_target(base, "current", APP, now - DAY)
        old_tree, _ = cargo_target(base, "old", DEMO, now - 2 * DAY)
        path = sweep.target_deletes_path()
        path.parent.mkdir(exist_ok=True)
        _ = path.write_text(json.dumps({str(old_tree.parent): now - DAY - 1,
                                        str(base / "missing"): now - 60}))
        with mock.patch.object(time, "time", return_value=now):
            sweep.record_target_deletes([str(removed)], known_targets=[str(tree.parent)])
        self.assertEqual(json.loads(path.read_text()), {str(tree.parent): now, str(base / "missing"): now - 60})
        self.assertTrue(removed.exists())

    def test_doc_review_lists_both_indexes_without_recording_deletion(self) -> None:
        base = self.base()
        roots = [cargo_target(base, name, digest, time.time() - DAY)[0].parent
                 for name, digest in (("first", APP), ("second", DEMO))]
        docs = [root / "doc" for root in roots]
        payloads = [write(doc / "search.index" / "index") for doc in docs]
        for doc in docs:
            _ = write(doc / sweep.DOC_LOCK_NAME, 0)
        with (self.capture_review(), mock.patch.object(sweep, "record_target_deletes") as stamp,
              redirect_stdout(io.StringIO())):
            self.assertEqual(sweep.prune_doc_index([str(root) for root in roots], 0, False), 0)
        stamp.assert_not_called()
        self.assert_manual_review(*docs)
        self.assertTrue(all(payload.is_file() for payload in payloads))

    def test_doc_review_lists_the_index_without_a_deletion_stamp(self) -> None:
        base = self.base()
        tree, _ = cargo_target(base, "docs", APP, time.time() - DAY)
        doc = tree.parent / "doc"
        payload = write(doc / "search.index" / "index")
        _ = write(doc / sweep.DOC_LOCK_NAME, 0)
        with (self.capture_review(), mock.patch.object(sweep, "record_target_deletes") as record_delete,
              redirect_stdout(io.StringIO())):
            self.assertEqual(sweep.prune_doc_index([str(tree.parent)], 0, False), 0)
        record_delete.assert_not_called()
        self.assert_manual_review(doc)
        self.assertEqual(self.review.rows[doc].tool, removal_guard.Tool.DOC)
        self.assertEqual(self.review.rows[doc].fingerprint, "")
        self.assertTrue(payload.is_file())
        self.assertFalse(sweep.target_deletes_path().exists())

    def test_a_holders_idle_workspace_target_is_never_locked_or_scanned(self) -> None:
        base = self.base()
        since = time.time()
        tree, held = cargo_target(base, "holder", APP, since - 5 * DAY)
        other_tree, other = cargo_target(base, "other", DEMO, since - DAY)
        # Old directory times make the workspace rule the only protection for this target.
        for root in (tree.parent, other_tree.parent):
            for path in root.rglob("*"):
                os.utime(path, (since - DAY, since - DAY))
        before = {path.relative_to(tree.parent): path.read_bytes()
                  for path in tree.parent.rglob("*") if path.is_file()}
        self.write_build_hold(base, since)
        sweep.record_target_deletes([str(tree.parent)])
        record = cast(sessions.SessionRecord, cast(object, {
            "sessionId": "holder-session", "pid": 4242, "name": "build-speed",
        }))
        proc = base / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cwd").symlink_to(tree.parent.parent, target_is_directory=True)
        with (mock.patch.object(sessions, "live_sessions", return_value=[record]),
              mock.patch.object(sweep, "PROC_DIR", str(proc)),
              mock.patch.object(sweep, "lock_trees", wraps=sweep.lock_trees) as locks,
              mock.patch.object(sweep, "scan_roots", wraps=sweep.scan_roots) as scan,
              mock.patch.object(sweep, "measure_directory", wraps=sweep.measure_directory) as sizes):
            status, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(held.exists())
        self.assertTrue(other.exists())
        self.assertEqual({path.relative_to(tree.parent): path.read_bytes()
                          for path in tree.parent.rglob("*") if path.is_file()}, before)
        locks.assert_called_once_with([str(other_tree)])
        scan.assert_called_once_with([str(other_tree.parent)], [str(other_tree)],
                                     lint_settings=conf.read("lint"))
        self.assertNotIn(mock.call(str(tree.parent)), sizes.call_args_list)
        self.assertIn(f"build-speed holds natedev builds; {tree.parent} left alone", output)
        self.assertIn("1 left alone while a build or test run uses them", output)
        self.assert_manual_review(other_tree.parent)

    def test_a_holders_recent_build_outside_its_workspace_keeps_every_file(self) -> None:
        base = self.base()
        since = time.time() - 60
        tree, held = cargo_target(base, "external", APP, since - DAY)
        for path in tree.parent.rglob("*"):
            os.utime(path, (since - DAY, since - DAY))
        # Only deps changed during the hold; the profile and fingerprint folders stayed old.
        os.utime(tree / "deps", (since + 30, since + 30))
        workspace = base / "workspace"
        workspace.mkdir()
        self.write_build_hold(base, since)
        record = cast(sessions.SessionRecord, cast(object, {
            "sessionId": "holder-session", "pid": 4242, "name": "build-speed",
        }))
        proc = base / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cwd").symlink_to(workspace, target_is_directory=True)
        before = {path.relative_to(tree.parent): path.read_bytes()
                  for path in tree.parent.rglob("*") if path.is_file()}
        with (mock.patch.object(sessions, "live_sessions", return_value=[record]),
              mock.patch.object(sweep, "PROC_DIR", str(proc)),
              mock.patch.object(sweep, "lock_trees", wraps=sweep.lock_trees) as locks):
            status, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(held.exists())
        self.assertEqual({path.relative_to(tree.parent): path.read_bytes()
                          for path in tree.parent.rglob("*") if path.is_file()}, before)
        locks.assert_not_called()
        self.assertIn(f"build-speed holds natedev builds; {tree.parent} left alone", output)

    def test_without_a_holder_file_recent_build_output_is_an_ordinary_candidate(self) -> None:
        base = self.base()
        tree, output_file = cargo_target(base, "external", APP, time.time() - DAY)
        with mock.patch.object(sweep, "lock_trees", wraps=sweep.lock_trees) as locks:
            status, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertTrue(output_file.exists())
        locks.assert_called_once_with([str(tree)])
        self.assertNotIn("holds natedev builds", output)
        self.assert_manual_review(tree.parent)

    def test_a_holder_without_a_working_folder_still_protects_recent_builds(self) -> None:
        for missing in ("no session", "unreadable cwd"):
            with self.subTest(missing=missing):
                base = self.base()
                since = time.time() - 60
                tree, held = cargo_target(base, "external", APP, since - DAY)
                self.write_build_hold(base, since)
                records: list[sessions.SessionRecord] = []
                if missing == "unreadable cwd":
                    records.append(cast(sessions.SessionRecord, cast(object, {
                        "sessionId": "holder-session", "pid": 4242, "name": "build-speed",
                    })))
                with (mock.patch.object(sessions, "live_sessions", return_value=records),
                      mock.patch.object(sweep, "PROC_DIR", str(base / "missing-proc")),
                      mock.patch.object(sweep, "lock_trees", wraps=sweep.lock_trees) as locks):
                    status, output = self.hold(base, 10 * GIB, [10 * GIB - SIZE, 10 * GIB], recorded=True)
                self.assertEqual(status, 0)
                self.assertTrue(held.exists())
                locks.assert_not_called()
                self.assertIn("build-speed holds natedev builds; its working folder was not found", output)
                self.assertIn(f"{tree.parent} left alone", output)

    def test_at_the_floor_or_while_another_sweep_holds_it_nothing_goes(self) -> None:
        base = self.base()
        _, output_file = cargo_target(base, "repo", APP, time.time() - 5 * DAY)
        self.assertEqual(self.hold(base, 10 * GIB, [10 * GIB], recorded=True), (0, ""))
        guard = sweep.try_lock(str(base / "floor.lock"))
        assert guard is not None
        self.addCleanup(os.close, guard)
        status, output = self.hold(base, 10 * GIB, [GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertIn("another sweep is holding it", output)
        self.assertTrue(output_file.exists())

    def test_dry_floor_runs_beside_a_held_floor_lock_but_a_real_pass_stops(self) -> None:
        base = self.base()
        tree, output_file = cargo_target(base, "repo", APP, time.time() - DAY)
        guard = sweep.try_lock(str(base / "floor.lock"))
        assert guard is not None
        self.addCleanup(os.close, guard)
        with mock.patch.object(sweep, "try_lock", wraps=sweep.try_lock) as locks:
            status, output = self.hold(base, 10 * GIB, [GIB, GIB], dry_run=True, recorded=True)
        self.assertEqual(status, 0)
        self.assertNotIn(mock.call(str(base / "floor.lock")), locks.call_args_list)
        self.assertIn(f"lists {tree.parent}, last used", output)
        self.assertIn("the floor lists", output)
        self.assertNotIn("another sweep is holding it", output)
        self.assertTrue(output_file.exists())
        status, output = self.hold(base, 10 * GIB, [GIB], recorded=True)
        self.assertEqual(status, 0)
        self.assertIn("another sweep is holding it", output)
        self.assertTrue(output_file.exists())


    def test_floor_only_skips_the_workspace_and_holds_the_configured_floor(self) -> None:
        config = self.base() / "lint.conf"
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
              mock.patch.object(socket, "gethostname", return_value="testhost"),
              mock.patch.object(sweep, "sweep_workspace") as workspace,
              mock.patch.object(tmp_sweep, "run_if_due",
                                return_value=tmp_sweep.SkippedSweepAssessment()) as scratch,
              mock.patch.object(sweep, "hold_floor", return_value=0) as floor):
            for setting, minutes in (("", 60.0), ("recent_minutes=180\n", 180.0)):
                with self.subTest(minutes=minutes):
                    _ = write_config_fixture(config, "sweep_free_floor_gib.testhost=7\n" + setting)
                    scratch.reset_mock()
                    floor.reset_mock()
                    lint_settings = conf.read("lint")
                    self.assertEqual(sweep.main([sweep.FLOOR_ONLY_FLAG]), 0)
                    workspace.assert_not_called()
                    scratch.assert_called_once_with(False, lint_settings=lint_settings)
                    floor.assert_called_once_with(7 * GIB, False, lint_settings=lint_settings)

    def test_malformed_floor_is_an_error(self) -> None:
        config = self.base() / "lint.conf"
        _ = write_config_fixture(config, "sweep_free_floor_gib=lots\nsweep_free_floor_gib.natedev=lots\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), redirect_stderr(io.StringIO()):
            self.assertEqual(sweep.main([sweep.FLOOR_ONLY_FLAG]), 2)


CONFIG = """\
# sweep_budget_gib=1 in a comment counts for nothing
[operations]
sweep=on

[sweep]
sweep_budget_gib = 24   # every repo without its own key
sweep_budget_gib.hana=96
sweep_budget_gib.hana=1
sweep_budget_gib.broken=lots
sweep_budget_gib.unset=
"""
# No signing, hooks or identity from the user's own git config.
GIT_ENVIRONMENT = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "test",
    "GIT_COMMITTER_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def git(*args: str, cwd: Path) -> None:
    _ = subprocess.run(["git", *args], cwd=cwd, env=GIT_ENVIRONMENT, capture_output=True, check=True)


NO_MAC_CLAIMS: frozenset[str] = frozenset()
NO_BUSY_MAC_MIRRORS: frozenset[Path] = frozenset()
NO_MAC_OPEN_FILES: tuple[tuple[str, int, str], ...] = ()
IDLE_MAC_OUTPUTS = sweep.MacOutputProcessUses(frozenset(), frozenset(), frozenset())


class MacCullTests(SweepCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.process_reads: list[frozenset[str]] = []

    def mirror(self) -> Path:
        return MacMirrorRoot.read(conf.read("mac_test")).local_path()

    def output(self, name: str, used: float) -> tuple[Path, Path]:
        tree, payload = cargo_target(self.mirror(), name, APP, used)
        self.date_output(tree.parent, used)
        (tree.parents[1] / floor_claims.MIRROR_MARK).touch()
        return tree, payload

    def date_output(self, target: Path, used: float) -> None:
        for path in (target, *target.rglob("*")):
            os.utime(path, (used, used), follow_symlinks=False)

    def test_floor_keeps_a_mirror_output_with_a_prefix_hold(self) -> None:
        tree, payload = self.output("held-prefix", time.time() - 4 * DAY)
        target = tree.parent
        name = build_folders.PublicationName(self.mirror(), target)
        with build_folders.hold_publication_names((name,)):
            _ = Context().run(self.cull, lambda _: 0)
        self.assertTrue(payload.is_file())

    def test_floor_keeps_a_mirror_output_when_its_stage_has_a_prefix_hold(self) -> None:
        tree, payload = self.output("held-stage", time.time() - 4 * DAY)
        stage = build_folders.removal_stage_path(tree.parent)
        name = build_folders.PublicationName(self.mirror(), stage)
        with (mock.patch.object(build_folders, "removal_stage_path", return_value=stage),
              build_folders.hold_publication_names((name,))):
            _ = Context().run(self.cull, lambda _: 0)
        self.assertTrue(payload.is_file())
        self.assertFalse(stage.exists())

    def cull(self, free: Callable[[str], int], *,
             claims: frozenset[str] | Callable[[], floor_claims.ClaimSnapshot] = NO_MAC_CLAIMS,
             busy: frozenset[Path] = NO_BUSY_MAC_MIRRORS,
             open_files: Sequence[tuple[str, int, str]] = NO_MAC_OPEN_FILES) -> sweep.FloorOutcome:
        mirror = self.mirror()

        def read_claims(_timeout: float) -> floor_claims.ClaimSnapshot:
            return claims() if callable(claims) else floor_claims.ClaimSnapshot(claims)

        policy = sweep.MacFloor((str(mirror),), read_claims(0), mirror, busy)
        settings = sweep.MacCullSettings(conf.read("mac_test"), 48 * 3600)
        self.process_reads = []

        def lsof(prefix: str | tuple[str, ...], *, require_complete: bool) -> tmp_sweep.ProcessUsesKnown:
            self.assertTrue(require_complete)
            self.process_reads.append(frozenset((prefix,) if isinstance(prefix, str) else prefix))
            return tmp_sweep.ProcessUsesKnown(list(open_files))

        with (mock.patch.object(sweep, "free_bytes", side_effect=free),
              mock.patch.object(floor_claims, "read_claims", side_effect=read_claims),
              mock.patch.object(tmp_sweep, "lsof_paths", side_effect=lsof),
              mock.patch.object(sweep, "mac_build_process_use", return_value=sweep.NoBuildProcessUse())):
            return sweep.cull_mac_floor(policy, settings, 1, 0, str(self.build_home), False,
                                        lint_settings=conf.read("lint"))

    def test_floor_removes_the_oldest_idle_output_and_stops_at_the_floor(self) -> None:
        now = time.time()
        fresh, fresh_payload = self.output("fresh-write", now - 5 * DAY)
        os.utime(fresh_payload, (now - 5 * DAY, now))
        old, _ = self.output("old", now - 4 * DAY)
        later, _ = self.output("later", now - 3 * DAY)
        used, _ = self.output("used", now - DAY)
        target = old.parent
        result = self.cull(lambda _: int(not target.exists()))
        self.assertEqual(result.status, 0)
        self.assertGreater(result.removed, 0)
        self.assertFalse(target.exists())
        self.assertTrue(fresh_payload.is_file())
        self.assertTrue(fresh.parent.is_dir())
        self.assertTrue(later.parent.is_dir())
        self.assertTrue(used.parent.is_dir())

    def removal_rows(self) -> list[tuple[object, object, object, object]]:
        return [(row["folder"], row["cause"], row["extent"], row["bytes_freed"]) for row in self.trim_rows()]

    def test_floor_writes_one_floor_take_row_for_a_whole_output_removal(self) -> None:
        old, _ = self.output("old", time.time() - 4 * DAY)
        target = old.parent
        result = self.cull(lambda _: int(not target.exists()))
        self.assertFalse(target.exists())
        self.assertEqual(self.removal_rows(), [(str(target), "floor take", "whole", result.removed)])

    def test_floor_records_the_recent_removal_before_releasing_the_output_hold(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        _ = unit(tree, "deps", "newer", DEMO, now)
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        target = tree.parent
        name = build_folders.PublicationName(self.mirror(), target)
        record_removal = finished_output.record_sweep_removal

        def checked_record(path: str, cause: Literal["floor take"], size: int,
                           extent: Literal["partial"], when: float) -> bool:
            self.assertEqual(path, str(target))
            with (self.assertRaises(build_folders.PublicationNameHeld),
                  build_folders.hold_publication_names((name,), borrow=False)):
                self.fail("the output name was free before the removal record")
            return record_removal(path, cause, size, extent, when)

        with mock.patch.object(sweep, "record_sweep_removal", side_effect=checked_record) as recorded:
            outcome = self.cull(lambda _: int(not older.exists()))
        self.assertGreater(recorded.call_count, 0)
        self.assertEqual(len(self.removal_rows()), recorded.call_count)
        self.assertEqual(sum(cast(int, row[3]) for row in self.removal_rows()), outcome.removed)

    def test_floor_records_each_group_before_the_deletion_hold_ends(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        _ = unit(tree, "deps", "newer", DEMO, now)
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        target = tree.parent
        name = build_folders.PublicationName(self.mirror(), target)
        lock_outputs = sweep.mac_output_locks
        records_at_release: list[int] = []

        @contextmanager
        def check_release(outputs: Mapping[sweep.MacBuildOutput, sweep.MacOutputObservation], *,
                          stage: build_folders.PublicationName | None = None
                          ) -> Generator[dict[Path, build_folders.AuthorizedFolderRemovalLease] | sweep.MacOutputRemoval]:
            with lock_outputs(outputs, stage=stage) as locks:
                yield locks
                if isinstance(locks, sweep.MacOutputRemoval) or target not in locks or older.exists():
                    return
                records_at_release.append(len(self.removal_rows()))
                with (self.assertRaises(build_folders.PublicationNameHeld),
                      build_folders.hold_publication_names((name,), borrow=False)):
                    self.fail("a mover entered before the deletion hold ended")

        with mock.patch.object(sweep, "mac_output_locks", check_release):
            outcome = self.cull(lambda _: int(not older.exists()))
        self.assertEqual(records_at_release, [1, 2])
        self.assertEqual(sum(cast(int, row[3]) for row in self.removal_rows()), outcome.removed)

    def test_floor_records_the_bytes_freed_by_a_trim_of_a_recent_repository(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        _ = unit(tree, "deps", "newer", DEMO, now)
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        outcome = self.cull(lambda _: int(not older.exists()))
        self.assertFalse(older.exists())
        rows = self.removal_rows()
        self.assertEqual({row[:3] for row in rows}, {(str(tree.parent), "floor take", "partial")})
        self.assertEqual(sum(cast(int, row[3]) for row in rows), outcome.removed)
        roots = frozenset({str(tree.parent)})
        self.assertEqual(self.process_reads, [roots, roots])

    def test_floor_removes_kept_remote_claim_output_only_after_idle_release(self) -> None:
        from scripts.copies.remote_test_support import warm_claim_servers

        state = self.build_home.parent / "claims-state"
        remote_state = self.build_home.parent / "remote-claims-state"
        _ = write_config_fixture(conf.path("mac_test"), "claim_idle_minutes=15\n")
        now = datetime.now(UTC)
        idle_since = mac_test.timestamp(now - timedelta(minutes=15))
        tree, payload = self.output("sample", now.timestamp() - 4 * DAY)
        target = tree.parent
        mirror = self.mirror()
        with subprocess.Popen([sys.executable, "-B", "-c", "pass"]) as owner:
            self.assertEqual(owner.wait(timeout=5), 0)
        record: claim_state.RemoteJobClaim = {
            "claim_id": "sample-claim", "episode": "sample-episode", "attempt": "sample-attempt",
            "submitting_session": "sample-session", "pid": owner.pid, "proc_start": "ended-owner",
            "what": "sample tests", "worktree": str(mirror / "sample"),
            "since": mac_test.timestamp(now - timedelta(hours=1)),
            "remote_host": "fixture-mac", "cleanup_pending": True,
            "repo_name": "sample", "repo_key": "sample-key",
            "idle_since": idle_since, "work_idle_since": idle_since,
        }
        read_claims = floor_claims.read_claims

        def current_claims() -> floor_claims.ClaimSnapshot:
            return read_claims(10)

        def free(_home: str) -> int:
            return int(not target.exists())

        with (mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(state), "REMOTE_CLAIM_STATE": str(remote_state)}),
              warm_claim_servers()):
            paths = mac_test.state_paths()
            paths.claims.mkdir(parents=True)
            claim = paths.claims / "sample.json"
            _ = claim.write_text(json.dumps(record))

            snapshot = current_claims()
            self.assertEqual(snapshot.repositories, frozenset({"sample"}))
            self.assertTrue(snapshot.holds(str(target), mirror))
            kept = self.cull(free, claims=current_claims)
            self.assertEqual(kept.held_targets, (str(target),))
            self.assertEqual(kept.removed, 0)
            self.assertTrue(payload.is_file())

            with (mock.patch.object(mac_test, "utc_now", return_value=now),
                  mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacIdle()),
                  mock.patch.object(subprocess, "run", side_effect=AssertionError("Unexpected external command")),
                  redirect_stdout(io.StringIO())):
                self.assertFalse(mac_test.claim_watch_pass(paths, mac_test.read_config()))
            self.assertFalse(claim.exists())
            self.assertFalse(current_claims().holds(str(target), mirror))

            released = self.cull(free, claims=current_claims)
            self.assertEqual(released.status, 0)
            self.assertGreater(released.removed, 0)
            self.assertFalse(target.exists())

    def test_a_recent_repository_within_its_budget_takes_no_exclusive_hold(self) -> None:
        now = time.time()
        tree, payload = self.output("sample", now - DAY)
        leases = sweep.mac_floor_mirror_leases
        taken: list[frozenset[Path]] = []

        def record(mirrors: set[Path]) -> AbstractContextManager[bool]:
            taken.append(frozenset(mirrors))
            return leases(mirrors)

        # A scan that removes nothing must not keep a Mac run or probe out of the mirror.
        with mock.patch.object(sweep, "mac_floor_mirror_leases", side_effect=record):
            self.assertEqual(self.cull(lambda _: 0).status, 0)
        self.assertEqual(taken, [])
        self.assertTrue(payload.is_file())
        self.assertTrue(tree.parent.is_dir())

    def test_recent_output_sets_the_age_of_every_folder_in_the_repository(self) -> None:
        now = time.time()
        recent, recent_payload = self.output("sample", now - DAY)
        held, held_payload = self.output("held", now - 4 * DAY)
        leased, leased_payload = self.output("leased", now - 5 * DAY)
        old, old_payload = cargo_target(self.build_home / "build", "sample", DEMO, now - 3 * DAY)
        main = old.parents[1] / "main"
        _ = old.parent.rename(main)
        os.utime(main / old_payload.relative_to(old.parent), (now - 3 * DAY, now))
        source = self.build_home / "rust" / "sample"
        source.mkdir(parents=True)
        (source / "target").symlink_to(main)
        config = conf.path("mac_test")
        _ = write_config_fixture(config, "# range: 5e-324..\nmac_budget_gib.sample=0.0001\n")
        result = self.cull(lambda _: 0, claims=frozenset({"held"}), busy=frozenset({leased.parents[1]}))
        self.assertEqual(result.status, 0)
        self.assertTrue(main.is_dir())
        self.assertTrue((source / "target").is_symlink())
        self.assertFalse((main / old_payload.relative_to(old.parent)).exists())
        self.assertTrue(recent_payload.is_file())
        self.assertTrue(recent.parent.is_dir())
        self.assertTrue(held_payload.is_file())
        self.assertTrue(held.parent.is_dir())
        self.assertTrue(leased_payload.is_file())

    def repository_with_two_outputs(self, used: float) -> tuple[Path, Path, Path]:
        """The mirror target and the ~/build main output of one repository: (mirror target, main, main's file)."""
        mirror_tree, _ = self.output("sample", used)
        tree, payload = cargo_target(self.build_home / "build", "sample", DEMO, used)
        main = tree.parents[1] / "main"
        _ = tree.parent.rename(main)
        self.date_output(main, used)
        return mirror_tree.parent, main, main / payload.relative_to(tree.parent)

    def test_floor_reads_the_processes_once_for_all_outputs_of_a_repository(self) -> None:
        target, main, _ = self.repository_with_two_outputs(time.time() - 4 * DAY)
        outcome = self.cull(lambda _: int(not target.exists()))
        self.assertEqual(outcome.status, 0)
        self.assertFalse(target.exists())
        self.assertTrue(main.is_dir())
        both = frozenset({str(target), str(main)})
        # The pass start and the held check read once for both outputs; the removal check reads its own output.
        self.assertEqual(self.process_reads, [both, both, frozenset({str(target)})])

    def test_an_open_file_in_one_output_keeps_every_output_of_the_repository(self) -> None:
        target, main, opened = self.repository_with_two_outputs(time.time() - 4 * DAY)
        outcome = self.cull(lambda _: 0, open_files=((str(opened), 1, "open for reading"),))
        self.assertEqual(outcome.status, 0)
        self.assertEqual(set(outcome.held_targets), {str(target), str(main)})
        self.assertTrue(target.is_dir())
        self.assertTrue(opened.is_file())

    def test_floor_keeps_open_files_and_uses_the_mirror_run_record(self) -> None:
        now = time.time()
        opened, opened_payload = self.output("open", now - 4 * DAY)
        recent, recent_payload = self.output("recent", now - 4 * DAY)
        record_path = recent.parents[1] / floor_claims.MIRROR_RECORD
        _ = record_path.write_text(json.dumps({"last_use": now, "repo": "recent"}))
        build = self.build_home / "build"
        old, _ = cargo_target(build, "old", APP, now - 3 * DAY)
        main = build / "old" / "main"
        _ = old.parent.rename(main)
        self.date_output(main, now - 3 * DAY)
        source = self.build_home / "rust" / "old"
        source.mkdir(parents=True)
        link = source / "target"
        link.symlink_to(main)
        outcome = self.cull(lambda _: 0, open_files=((str(opened_payload), 1, "open for reading"),))
        self.assertEqual(outcome.status, 0)
        self.assertEqual(outcome.held_targets, (str(opened.parent),))
        self.assertTrue(opened_payload.is_file())
        self.assertTrue(recent_payload.is_file())
        self.assertFalse(main.exists())
        self.assertEqual(link.readlink(), main)

    def test_a_build_in_a_numbered_copy_keeps_the_mirror_target(self) -> None:
        now = time.time()
        tree, payload = self.output("sample", now - 4 * DAY)
        copy_tree, copy_payload = cargo_target(self.build_home / "build/sample/gates", "1", DEMO, now)
        (copy_tree.parents[1] / ".git").mkdir()
        outcome = self.cull(lambda _: 0)
        self.assertEqual(outcome.status, 0)
        self.assertTrue(tree.parent.is_dir())
        self.assertTrue(payload.is_file())
        self.assertTrue(copy_payload.is_file())

    def test_a_copy_built_after_discovery_keeps_the_mirror_target(self) -> None:
        now = time.time()
        tree, payload = self.output("sample", now - 4 * DAY)
        copy_root = self.build_home / "build/sample/gates"
        with mock.patch.object(sweep, "mac_build_outputs", wraps=sweep.mac_build_outputs) as discover:
            def free(_: str) -> int:
                self.assertGreater(discover.call_count, 0)
                if not copy_root.exists():
                    _tree, _payload = cargo_target(copy_root, "1", DEMO, now)
                return 0

            outcome = self.cull(free)
        self.assertEqual(outcome.status, 0)
        self.assertTrue(tree.parent.is_dir())
        self.assertTrue(payload.is_file())

    def test_a_repository_with_a_later_build_returns_to_its_new_place(self) -> None:
        now = time.time()
        recent, payload = self.output("sample", now - 5 * DAY)
        old, _ = self.output("old", now - 4 * DAY)
        copy_root = self.build_home / "build/sample/gates"
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")

        def free(_: str) -> int:
            if not copy_root.exists():
                _tree, _payload = cargo_target(copy_root, "1", DEMO, now)
            return int(not old.parent.exists() or not payload.exists())

        outcome = self.cull(free)
        self.assertEqual(outcome.after, 1)
        self.assertFalse(old.parent.exists())
        self.assertTrue(recent.parent.is_dir())
        self.assertTrue(payload.is_file())

    def test_the_floor_only_lists_a_fixed_checkout_that_nate_has_not_approved(self) -> None:
        now = time.time()
        build = self.build_home / "build"
        tree, payload = cargo_target(build / "hana", "mac", DEMO, now - 5 * DAY)
        checkout = tree.parents[1]
        (checkout / "crates").mkdir()
        _ = (checkout / "crates/lib.rs").write_text("// source")
        _ = (checkout / floor_claims.MIRROR_MARK).write_text("")
        self.date_output(tree.parent, now - 5 * DAY)
        mirror, _ = self.output("hana", now - 5 * DAY)
        other, _ = self.output("other", now - 4 * DAY)
        _ = write_config_fixture(conf.path("mac_test"), "delete_build_output=on\n")
        printed = io.StringIO()
        with redirect_stdout(printed):
            outcome = self.cull(lambda _: 0)
        self.assertEqual(outcome.status, 0)
        self.assertIn(f"lint sweep: the floor lists {tree.parent}, last used ", printed.getvalue())
        self.assertIn(", waits for nate's approval\n", printed.getvalue())
        self.assertNotIn(str(checkout / "crates"), printed.getvalue())
        self.assertTrue(payload.is_file())
        self.assertTrue(mirror.parent.is_dir())
        self.assertFalse(other.parent.exists())

    def test_a_fixed_checkout_made_after_the_scan_keeps_its_repository(self) -> None:
        now = time.time()
        for repository, built in (("hana", True), ("source", False)):
            with self.subTest(built=built):
                mirror, payload = self.output(repository, now - 4 * DAY)
                checkout = self.build_home / f"build/{repository}/mac"

                def free(_home: str, checkout: Path = checkout, built: bool = built) -> int:
                    if not checkout.exists():
                        if built:
                            _tree, _payload = cargo_target(checkout.parent, "mac", DEMO, now - 4 * DAY)
                        else:
                            (checkout / "crates").mkdir(parents=True)
                        _ = (checkout / floor_claims.MIRROR_MARK).write_text("")
                    return 0

                self.assertEqual(self.cull(free).status, 0)
                self.assertTrue(mirror.parent.is_dir())
                self.assertTrue(payload.is_file())

    def test_a_fixed_checkout_with_no_target_folder_keeps_its_repository(self) -> None:
        now = time.time()
        checkout = self.build_home / "build/hana/mac"
        (checkout / "crates").mkdir(parents=True)
        _ = (checkout / floor_claims.MIRROR_MARK).write_text("")
        mirror, payload = self.output("hana", now - 5 * DAY)
        other, _ = self.output("other", now - 4 * DAY)
        self.assertEqual(self.cull(lambda _: 0).status, 0)
        self.assertTrue(mirror.parent.is_dir())
        self.assertTrue(payload.is_file())
        self.assertFalse(other.parent.exists())

    def test_file_reads_do_not_renew_the_repository_age(self) -> None:
        now = time.time()
        tree, payload = self.output("sample", now - 4 * DAY)
        os.utime(payload, (now, now - 4 * DAY))
        outcome = self.cull(lambda _: 0)
        self.assertEqual(outcome.status, 0)
        self.assertFalse(tree.parent.exists())

    def test_the_floor_reorders_repositories_after_removing_one_folder(self) -> None:
        now = time.time()
        first, _ = self.output("sample", now - 5 * DAY)
        other, _ = self.output("other", now - 4 * DAY)
        build = self.build_home / "build"
        tree, payload = cargo_target(build, "sample", APP, now - 5 * DAY)
        main = build / "sample/main"
        _ = tree.parent.rename(main)
        payload = main / payload.relative_to(tree.parent)
        self.date_output(main, now - 5 * DAY)
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        copies_root = build / "sample/gates"

        def free(_: str) -> int:
            if not first.parent.exists() and not copies_root.exists():
                copy_tree, _payload = cargo_target(copies_root, "1", DEMO, now)
                (copy_tree.parents[1] / ".git").mkdir()
            return int(not other.parent.exists() or not payload.exists())

        outcome = self.cull(free)
        self.assertEqual(outcome.status, 0)
        self.assertFalse(first.parent.exists())
        self.assertFalse(other.parent.exists())
        self.assertTrue(payload.is_file())

    def test_a_run_takes_the_mirror_lease_between_floor_groups(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        remaining = unit(tree, "deps", "newer", DEMO, now)
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        lease = floor_claims.mirror_lock_path(tree.parents[1])
        mirror_leases = sweep.mac_floor_mirror_leases
        with lease.open("a+") as running:
            started = False

            @contextmanager
            def start_run(mirrors: set[Path]) -> Generator[bool]:
                nonlocal started
                if not older.exists() and not started:
                    fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    started = True
                with mirror_leases(mirrors) as acquired:
                    yield acquired

            with mock.patch.object(sweep, "mac_floor_mirror_leases", side_effect=start_run):
                outcome = self.cull(lambda _: 0)
        self.assertEqual(outcome.status, 0)
        self.assertTrue(started)
        self.assertFalse(older.exists())
        self.assertTrue(remaining.is_file())
        self.assertIn(str(tree.parent), outcome.held_targets)

    def test_a_claim_written_between_groups_keeps_the_second_group(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        newer = unit(tree, "deps", "newer", DEMO, now)
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        _ = write_config_fixture(conf.path("build_targets"), "lanes.mac.sample=1\n")
        state = claim_state.StatePaths(self.build_home / "fixture-claims")
        repository = claim_state.MacRepositoryIdentity("sample", "sample", "sample.json", "sample",
                                                        claim_state.KnownMacHistoryKey("sample")).for_new_claim()
        args = mac_test.CliArguments()
        args.pid, args.worktree, args.what = os.getpid(), str(tree.parents[1]), "unit tests"
        record_path = state.claims / repository.claim_file

        def read_claims() -> floor_claims.ClaimSnapshot:
            if not older.exists() and not record_path.exists():
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(mac_test.command_claim(args, state, watch_claim=False, mac_repository=repository), 0)
            repositories = frozenset(claim.scope.name for claim in claim_state.read_claims(state)
                                     if isinstance(claim.scope, claim_state.RepositoryScope))
            return floor_claims.ClaimSnapshot(repositories)

        outcome = self.cull(lambda _: 0, claims=read_claims)
        self.assertEqual(outcome.status, 0)
        self.assertFalse(older.exists())
        self.assertTrue(record_path.is_file())
        self.assertTrue(newer.is_file())
        self.assertIn(str(tree.parent), outcome.held_targets)

    def test_reaching_the_floor_succeeds_with_a_repository_over_budget(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        changed = write(tree / "deps" / "changed.rmeta")
        os.utime(changed, (now - DAY, now - DAY))
        remaining = write(tree / "deps" / "remaining.rmeta", 4096)
        budget = SIZE // 2
        _ = write_config_fixture(conf.path("mac_test"), f"# range: 5e-324..\nmac_budget_gib.sample={budget / GIB}\n")
        group_unchanged = sweep.group_unchanged

        def unchanged(group: sweep.Group) -> bool:
            return str(changed) not in group.entries and group_unchanged(group)

        with mock.patch.object(sweep, "group_unchanged", side_effect=unchanged) as checked:
            outcome = self.cull(lambda _: int(not older.exists()))
        self.assertEqual(checked.call_count, 2)
        self.assertEqual(outcome.after, 1)
        self.assertEqual(outcome.status, 0)
        self.assertFalse(older.exists())
        self.assertTrue(changed.is_file())
        self.assertTrue(remaining.is_file())

    def test_last_floor_batch_reaches_the_floor_and_keeps_protected_output(self) -> None:
        tree, payload = self.output("sample", time.time() - DAY)
        protected = write(tree.parent / "notes")
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        mirror = self.mirror()
        claims = floor_claims.ClaimSnapshot(NO_MAC_CLAIMS)
        settings = sweep.MacCullSettings(conf.read("mac_test"), 48 * 3600)
        policy = sweep.MacFloor((str(mirror),), claims, mirror, cull=settings)
        output = io.StringIO()

        def free_space(_home: str) -> int:
            return int(not payload.exists())

        with (mock.patch.object(sweep, "free_bytes", side_effect=free_space) as free,
              mock.patch.object(floor_claims, "read_claims", return_value=claims),
              mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS),
              mock.patch.object(sweep, "notify_floor_problem"),
              mock.patch.object(sweep, "print", create=True, wraps=print) as printed,
              redirect_stdout(output)):
            self.assertEqual(sweep.hold_floor(1, False, policy=policy), 0)

        self.assertFalse(payload.exists())
        self.assertTrue(protected.is_file())
        self.assertEqual(free.call_count, 5)
        (row,) = self.trim_rows()
        summary = (f"lint sweep: removed_bytes={row['bytes_freed']} free_before_bytes=0 "
                   "free_after_bytes=1 busy_targets_skipped=0 dry_run=false")
        self.assertEqual(output.getvalue().splitlines(), [summary])
        # Check the print calls that hold_floor captures as well as the summary.
        printed.assert_called_once_with(summary)

    def test_removing_a_group_does_not_renew_the_repository_age(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        remaining = unit(tree, "deps", "newer", DEMO, now - 3 * DAY)
        self.date_output(tree.parent, now - 3 * DAY)
        os.utime(older, (now - 4 * DAY, now - 4 * DAY))
        self.date_output(tree / ".fingerprint" / f"sample-{APP}", now - 4 * DAY)
        with mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS):
            self.assertEqual(self.trim(tree, 84 * 1024), 0)
        self.assertFalse(older.exists())
        self.assertTrue(remaining.is_file())
        self.assertGreater(tree.joinpath("deps").stat().st_mtime, now - DAY)
        self.assertEqual(self.cull(lambda _: 0).status, 0)
        self.assertFalse(tree.parent.exists())

    def test_the_floor_leases_a_repository_before_removing_build_output(self) -> None:
        self.mirror().mkdir(parents=True)
        tree, _ = cargo_target(self.build_home / "build", "sample", APP, time.time())
        target = tree.parents[1] / "main"
        _ = tree.parent.rename(target)
        self.date_output(target, time.time() - 3 * DAY)
        lease = floor_claims.mirror_lock_path(self.mirror() / "sample")
        remove = sweep.remove_checked_entry

        def check_lease(entry: removal_guard.CheckedEntry,
                        held: build_folders.FreeFolderRemovalLease | sweep.LeasedCargoGroup, *,
                        reserved_stage: Path | None = None,
                        ) -> sweep.ConfirmedDeletion:
            with lease.open("a+") as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return remove(entry, held, reserved_stage=reserved_stage)

        with mock.patch.object(sweep, "remove_checked_entry", side_effect=check_lease):
            self.assertEqual(self.cull(lambda _: 0).status, 0)
        self.assertFalse(target.exists())
        with lease.open("r") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_post_run_trim_reads_processes_once_for_fifty_groups(self) -> None:
        now = time.time()
        tree, grouped = self.output("sample", now - DAY)
        loose = [write(tree / "deps" / f"loose-{index}.rmeta", 4096) for index in range(49)]
        marker = tree.parent / sweep.RUSTC_INFO
        platform = mock.Mock(wraps=sys, platform="darwin")
        clock = mock.Mock(wraps=time, monotonic=mock.Mock(return_value=1.0))
        with (mock.patch.object(sweep, "sys", platform), mock.patch.object(sweep, "time", clock),
              mock.patch.object(sweep, "raise_mac_open_file_limit"),
              mock.patch.object(sweep, "read_mac_process_table", return_value={}) as ps,
              mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([])) as lsof):
            self.assertEqual(self.trim(tree, marker.stat().st_blocks * 512), 0)
        self.assertFalse(any(path.exists() for path in [grouped, *loose]))
        self.assertEqual(lsof.call_count, 1)
        ps.assert_called_once_with()

    def test_post_run_trim_rechecks_a_slow_lsof_read_under_the_output_lock(self) -> None:
        tree, payload = self.output("sample", time.time() - DAY)
        cargo_lock = tree / ".cargo-lock"
        cargo_lock.touch()
        elapsed = 1.0

        def uses(_roots: tuple[str, ...], *, require_complete: bool) -> tmp_sweep.ProcessUsesKnown:
            nonlocal elapsed
            self.assertTrue(require_complete)
            if elapsed == 1.0:
                elapsed = 11.0
                return tmp_sweep.ProcessUsesKnown([])
            with cargo_lock.open("r") as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return tmp_sweep.ProcessUsesKnown([(str(payload), 1, tmp_sweep.HOLDS_FILE)])

        clock = mock.Mock(wraps=time, monotonic=lambda: elapsed)
        with (mock.patch.object(sweep, "time", clock),
              mock.patch.object(sweep, "read_mac_process_table", return_value={}),
              mock.patch.object(tmp_sweep, "lsof_paths", side_effect=uses) as lsof,
              redirect_stdout(io.StringIO())):
            self.assertEqual(self.trim(tree, 0), 1)
        self.assertTrue(payload.is_file())
        self.assertEqual(lsof.call_count, 2)
        self.assertEqual(self.trim_rows(), [])

    def test_post_run_trim_keeps_the_group_after_a_slow_fallback_read(self) -> None:
        tree, payload = self.output("sample", time.time() - DAY)
        elapsed = 1.0

        def uses(_roots: tuple[str, ...], *, require_complete: bool) -> tmp_sweep.ProcessUsesKnown:
            nonlocal elapsed
            self.assertTrue(require_complete)
            elapsed += 10.0
            return tmp_sweep.ProcessUsesKnown([])

        with (mock.patch.object(sweep, "time", mock.Mock(wraps=time, monotonic=lambda: elapsed)),
              mock.patch.object(sweep, "read_mac_process_table", return_value={}),
              mock.patch.object(tmp_sweep, "lsof_paths", side_effect=uses) as lsof,
              redirect_stdout(io.StringIO())):
            self.assertEqual(self.trim(tree, 0), 1)
        self.assertTrue(payload.is_file())
        self.assertEqual(lsof.call_count, 2)
        self.assertEqual(self.trim_rows(), [])

    def test_floor_trims_ten_groups_with_one_free_space_read(self) -> None:
        tree, oldest = self.output("sample", time.time() - DAY)
        payloads = [oldest, *(write(tree / "deps" / f"loose-{index}.rmeta", 4096) for index in range(9))]
        budget = (tree.parent / sweep.RUSTC_INFO).stat().st_blocks * 512
        _ = write_config_fixture(conf.path("mac_test"), f"# range: 5e-324..\nmac_budget_gib.sample={budget / GIB}\n")
        trim_reads = 0

        with (mock.patch.object(sweep, "scan_mac_trim", wraps=sweep.scan_mac_trim) as scan,
              mock.patch.object(sweep, "record_sweep_removal", wraps=finished_output.record_sweep_removal) as recorded,
              mock.patch.object(sweep, "read_mac_process_table", return_value={})):
            def free(_home: str) -> int:
                nonlocal trim_reads
                if scan.called and not recorded.called:
                    trim_reads += 1
                return int(not any(path.exists() for path in payloads))

            outcome = self.cull(free)
        self.assertEqual(trim_reads, 1)
        self.assertEqual(outcome.after, 1)
        self.assertFalse(any(path.exists() for path in payloads))

    def test_floor_trim_rechecks_after_a_slow_claim_read(self) -> None:
        tree, payload = self.output("sample", time.time())
        cargo_lock = tree / ".cargo-lock"
        cargo_lock.touch()
        _ = write_config_fixture(conf.path("mac_test"), "# range: 5e-324..\nmac_budget_gib.sample=0.00001\n")
        elapsed = 1.0
        open_files: list[tuple[str, int, str]] = []
        process_use = sweep.mac_outputs_in_use

        def claims() -> floor_claims.ClaimSnapshot:
            nonlocal elapsed
            if len(self.process_reads) == 2:
                elapsed = 11.0
                open_files.append((str(payload), 1, tmp_sweep.HOLDS_FILE))
            return floor_claims.ClaimSnapshot(NO_MAC_CLAIMS)

        def uses(roots: Sequence[Path]) -> bool:
            if elapsed == 11.0:
                with cargo_lock.open("r") as probe, self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return process_use(roots)

        with (mock.patch.object(sweep, "time", mock.Mock(wraps=time, monotonic=lambda: elapsed)),
              mock.patch.object(sweep, "mac_outputs_in_use", side_effect=uses),
              mock.patch.object(sweep, "read_mac_process_table", return_value={})):
            outcome = self.cull(lambda _: 0, claims=claims, open_files=open_files)
        self.assertTrue(payload.is_file())
        self.assertEqual(outcome.held_targets, (str(tree.parent),))
        self.assertEqual(self.process_reads, [frozenset({str(tree.parent)})] * 3)
        self.assertEqual(self.trim_rows(), [])

    def test_post_run_trim_keeps_a_used_group_and_reads_for_the_next_batch(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        opened = unit(tree, "deps", "opened", DEMO, now - 3 * DAY)
        later = unit(tree, "deps", "later", TOOL, now - 2 * DAY)
        os.utime(opened, (now - 3 * DAY, now - 3 * DAY))
        os.utime(later, (now - 2 * DAY, now - 2 * DAY))
        fingerprint = tree / ".fingerprint" / f"opened-{DEMO}"
        marker = tree.parent / sweep.RUSTC_INFO
        budget = sum(path.stat().st_blocks * 512 for path in (marker, opened, *fingerprint.iterdir()))
        uses = tmp_sweep.ProcessUsesKnown([
            (str(fingerprint), os.getpid(), tmp_sweep.WORKS_IN),
            (str(later), os.getpid(), tmp_sweep.HOLDS_FILE),
            (str(older) + "-other", 1, tmp_sweep.HOLDS_FILE),
        ])
        with (mock.patch.object(tmp_sweep, "lsof_paths", return_value=uses) as lsof,
              mock.patch.object(sweep, "read_mac_process_table", return_value={})):
            self.assertEqual(self.trim(tree, budget), 0)
        self.assertFalse(older.exists())
        self.assertTrue(opened.is_file())
        self.assertFalse(later.exists())
        self.assertEqual(lsof.call_args_list, [mock.call((str(tree.parent),), require_complete=True)] * 2)

    def test_post_run_trim_skips_a_group_opened_after_the_first_removal(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        opened = unit(tree, "deps", "opened", DEMO, now - 3 * DAY)
        later = unit(tree, "deps", "later", "0000000000000003", now - 2 * DAY)
        os.utime(opened, (now - 3 * DAY, now - 3 * DAY))
        os.utime(later, (now - 2 * DAY, now - 2 * DAY))

        def uses(path: tuple[str, ...], *, require_complete: bool) -> tmp_sweep.ProcessUsesKnown:
            self.assertEqual(path, (str(tree.parent),))
            self.assertTrue(require_complete)
            paths = [] if older.exists() else [(str(opened), 1, "open for reading")]
            return tmp_sweep.ProcessUsesKnown(paths)

        clock = mock.Mock(wraps=time, monotonic=lambda: 1.0 if older.exists() else 11.0)
        with (mock.patch.object(tmp_sweep, "lsof_paths", side_effect=uses) as lsof,
              mock.patch.object(sweep, "read_mac_process_table", return_value={}),
              mock.patch.object(sweep, "time", clock)):
            self.assertEqual(self.trim(tree, 84 * 1024), 0)
        self.assertFalse(older.exists())
        self.assertTrue(opened.is_file())
        self.assertFalse(later.exists())
        self.assertEqual(lsof.call_count, 3)

    def test_post_run_trim_keeps_the_batch_when_the_process_read_fails(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 4 * DAY)
        later = unit(tree, "deps", "later", TOOL, now - 2 * DAY)
        platform = mock.Mock(wraps=sys, platform="darwin")
        incomplete_ps = finished_output.BuildProcessScanUnavailable("incomplete process table")
        empty_ps: finished_output.MacProcessTable = {}
        for uses, processes in (
            (tmp_sweep.ProcessUsesUnavailable(), empty_ps),
            (tmp_sweep.ProcessUsesIncomplete(), empty_ps),
            (tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(1,)), empty_ps),
            (tmp_sweep.ProcessUsesKnown([]), incomplete_ps),
        ):
            with (self.subTest(uses=uses, processes=processes), mock.patch.object(sweep, "sys", platform),
                  mock.patch.object(sweep, "raise_mac_open_file_limit"),
                  mock.patch.object(sweep, "read_mac_process_table", return_value=processes),
                  mock.patch.object(tmp_sweep, "lsof_paths", return_value=uses) as lsof,
                  redirect_stdout(io.StringIO())):
                self.assertEqual(self.trim(tree, 0), 1)
            self.assertTrue(older.is_file())
            self.assertTrue(later.is_file())
            lsof.assert_called_once_with((str(tree.parent),), require_complete=True)
        self.assertEqual(self.trim_rows(), [])

    def test_post_run_trim_orders_loose_cargo_files_and_reports_remaining_bytes(self) -> None:
        now = time.time()
        tree, grouped = self.output("sample", now - 2 * DAY)
        older = write(tree / "deps" / "loose.rmeta")
        newer = write(tree / "build" / "loose-cache" / "stale.o")
        fingerprint = write(tree / ".fingerprint" / "loose.json")
        incremental = write(tree / "incremental" / "loose.bin")
        for payload, used in ((older, now - 5 * DAY), (newer, now - DAY),
                              (fingerprint, now - 3 * DAY), (incremental, now - 4 * DAY)):
            os.utime(payload, (used, used))
        outside = write(tree.parent / "notes")
        budget = sum(path.stat().st_blocks * 512 for path in (newer, outside, grouped, fingerprint)) + 8 * 1024
        with mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS):
            self.assertEqual(self.trim(tree, budget), 0)
            self.assertFalse(older.exists())
            self.assertFalse(incremental.exists())
            self.assertTrue(fingerprint.is_file())
            self.assertTrue(grouped.is_file())
            self.assertTrue(newer.is_file())
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(self.trim(tree, 0), 1)
        self.assertFalse(grouped.exists())
        self.assertFalse(fingerprint.exists())
        # A file in a folder below a Cargo directory may belong to a unit, so it never goes alone (List 984).
        self.assertTrue(newer.is_file())
        self.assertTrue(outside.is_file())
        marker = tree.parent / sweep.RUSTC_INFO
        retained_bytes = (outside.stat().st_blocks + marker.stat().st_blocks + newer.stat().st_blocks) * 512
        self.assertIn(f"over budget: {retained_bytes} bytes, budget 0 bytes", output.getvalue())

    def new_layout_unit(self, tree: Path, used: float) -> tuple[Path, Path, Path]:
        """A build script unit in Cargo's newer layout: (its folder, its fingerprint record, its out file)."""
        folder = tree / "build" / "libsqlite3-sys" / "e808abcb23cdcf3e"
        record = write(folder / sweep.UNIT_FINGERPRINT_DIR / "run-build-script-build-script-build.json")
        out = write(folder / "out" / "bindgen.rs")
        _ = write(folder / "run" / "stdout")
        self.date_output(folder, used)
        return folder, record, out

    def test_post_run_trim_removes_a_new_layout_unit_whole(self) -> None:
        now = time.time()
        tree, grouped = self.output("sample", now - DAY)
        folder, _, _ = self.new_layout_unit(tree, now - 5 * DAY)
        kept = [path for path in tree.parent.rglob("*") if path.is_file() and not path.is_relative_to(folder)]
        budget = sum(path.stat().st_blocks * 512 for path in kept) + 8 * 1024
        with mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS):
            self.assertEqual(self.trim(tree, budget), 0)
        self.assertFalse(folder.exists())
        self.assertTrue(grouped.is_file())

    def test_post_run_trim_writes_one_budget_take_row_only_when_it_frees_space(self) -> None:
        now = time.time()
        tree, _ = self.output("sample", now - DAY)
        folder, _, _ = self.new_layout_unit(tree, now - 5 * DAY)
        size = sum(path.lstat().st_blocks * 512 for path in tree.parent.rglob("*"))
        with mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS):
            self.assertEqual(self.trim(tree, size + GIB), 0)
            self.assertEqual(self.trim_rows(), [])
            kept = [path for path in tree.parent.rglob("*") if path.is_file() and not path.is_relative_to(folder)]
            self.assertEqual(self.trim(tree, sum(path.stat().st_blocks * 512 for path in kept) + 8 * 1024), 0)
        self.assertFalse(folder.exists())
        (row,) = self.trim_rows()
        self.assertEqual((row["folder"], row["cause"], row["extent"]), (str(tree.parent), "budget take", "partial"))
        self.assertGreater(cast(int, row["bytes_freed"]), 0)

    def test_a_stopped_trim_takes_a_new_layout_fingerprint_before_its_outputs(self) -> None:
        tree, _ = self.output("sample", time.time())
        folder, record, out = self.new_layout_unit(tree, time.time() - 5 * DAY)
        remove = sweep.remove_checked_entry
        removed: list[Path] = []

        def stop_after_one(entry: removal_guard.CheckedEntry,
                           held: build_folders.FreeFolderRemovalLease | sweep.LeasedCargoGroup, *,
                           reserved_stage: Path | None = None,
                           ) -> sweep.ConfirmedDeletion:
            if removed:
                return sweep.ConfirmedDeletion(0, 1)
            removed.append(entry.path)
            return remove(entry, held, reserved_stage=reserved_stage)

        with (mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS),
              mock.patch.object(sweep, "remove_checked_entry", side_effect=stop_after_one),
              redirect_stdout(io.StringIO())):
            _ = self.trim(tree, 0)
        # Cargo builds the unit again when its fingerprint is gone; an out file alone gone breaks the build.
        self.assertEqual(removed, [folder / sweep.UNIT_FINGERPRINT_DIR])
        self.assertFalse(record.exists())
        self.assertTrue(out.is_file())

    def test_post_run_trim_opens_each_directory_of_a_large_group_once(self) -> None:
        tree, payload = self.output("sample", time.time() - 2 * DAY)
        parts = [write(tree / "deps" / f"{payload.name}.part{index}") for index in range(80)]
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        # About 40 free descriptors: one chain of directories per entry needs about 400 for this group.
        resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/dev/fd")) + 40, hard))
        try:
            output = io.StringIO()
            with mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS), redirect_stdout(output):
                status = self.trim(tree, 0)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        self.assertEqual(status, 1, output.getvalue())
        self.assertIn("over budget", output.getvalue())
        self.assertFalse(payload.exists())
        self.assertFalse(any(part.exists() for part in parts))

    def test_post_run_trim_keeps_test_checkouts_in_the_target_tmp_folder(self) -> None:
        tree, payload = self.output("sample", time.time() - 2 * DAY)
        checkout = write(tree.parent / sweep.MAC_TARGET_TMP_DIR / "templates" / "edges" / ".git" / "HEAD")
        manifest = write(checkout.parents[1] / "Cargo.toml")
        output = io.StringIO()
        with mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS), redirect_stdout(output):
            status = self.trim(tree, 0)
        self.assertEqual(status, 1, output.getvalue())
        self.assertNotIn("source checkout", output.getvalue())
        self.assertIn("over budget", output.getvalue())
        self.assertFalse(payload.exists())
        self.assertTrue(checkout.is_file())
        self.assertTrue(manifest.is_file())

    def test_mac_trim_raises_its_open_file_limit_to_the_mac_maximum(self) -> None:
        reply = subprocess.CompletedProcess(["sysctl"], 0, "245760\n", "")
        for platform, limits, expected in (("darwin", (256, resource.RLIM_INFINITY), (245760, resource.RLIM_INFINITY)),
                                           ("darwin", (256, 1024), (1024, 1024)),
                                           ("darwin", (245760, resource.RLIM_INFINITY), None),
                                           ("linux", (256, 1024), None)):
            with (self.subTest(platform=platform, limits=limits),
                  mock.patch.object(sys, "platform", platform),
                  mock.patch.object(subprocess, "run", return_value=reply),
                  mock.patch.object(resource, "getrlimit", return_value=limits),
                  mock.patch.object(resource, "setrlimit") as setrlimit):
                sweep.raise_mac_open_file_limit()
            if expected is None:
                setrlimit.assert_not_called()
            else:
                setrlimit.assert_called_once_with(resource.RLIMIT_NOFILE, expected)

    def test_mac_trim_refuses_an_unreadable_open_file_maximum(self) -> None:
        for reply in (subprocess.CompletedProcess(["sysctl"], 0, "unknown\n", ""),
                      subprocess.CalledProcessError(1, ["sysctl"])):
            run = mock.patch.object(subprocess, "run", return_value=reply) if isinstance(
                reply, subprocess.CompletedProcess) else mock.patch.object(subprocess, "run", side_effect=reply)
            with (self.subTest(reply=reply), mock.patch.object(sys, "platform", "darwin"), run,
                  mock.patch.object(resource, "setrlimit") as setrlimit,
                  self.assertRaisesRegex(OSError, "kern.maxfilesperproc")):
                sweep.raise_mac_open_file_limit()
            setrlimit.assert_not_called()

    def trim(self, tree: Path, budget: int) -> int:
        checkout = tree.parents[1]
        with (floor_claims.mirror_lock_path(checkout).open("a+") as owner,
              build_folders.mac_mirror_hold(checkout, build_folders.MacMirrorHold.SHARED) as descriptor):
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.dict(os.environ, {sweep.BUDGET_ENV: str(budget / GIB),
                                              floor_claims.MIRROR_LEASE_FDS: f"{owner.fileno()},{descriptor}"}):
                return sweep.sweep_workspace(str(tree.parent), conf.read("lint"), False, 60,
                                             mac_trim=sweep.MacRunTrim.LEASED_MIRROR)

    def test_queued_mirror_command_blocks_the_post_run_trim(self) -> None:
        tree, older = self.output("sample", time.time() - 3 * DAY)
        checkout = tree.parents[1]
        budget = (tree.parent / sweep.RUSTC_INFO).stat().st_blocks * 512
        program = "import sys; print('ready', flush=True); sys.stdin.readline()"
        run = ("import sys; from scripts.mac_test.mac_queue_run import run_in_mac_cwd; "
               + "run_in_mac_cwd(sys.argv[1], sys.argv[2:])")
        with (subprocess.Popen([sys.executable, "-c", run, str(checkout), sys.executable, "-c", program],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=os.environ) as queued,
              mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS)):
            stdout = cast(BinaryIO, queued.stdout)
            try:
                self.assertTrue(select.select([stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                self.assertEqual(stdout.readline(), b"ready\n")
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(self.trim(tree, budget), 1)
                self.assertEqual(output.getvalue(), f"repository lease is busy (kept {tree.parent})\n")
                self.assertTrue(older.is_file())
                _ = queued.communicate(input=b"done\n", timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(queued.returncode, 0)
            finally:
                if queued.poll() is None:
                    queued.kill()
            self.assertEqual(self.trim(tree, budget), 0)
            self.assertFalse(older.exists())

    def test_post_run_trim_stops_at_the_natedev_wait_limit(self) -> None:
        tree, older = self.output("sample", time.time() - 3 * DAY)
        clock = mock.Mock(wraps=time)
        monotonic = mock.Mock(side_effect=itertools.chain([0.0], itertools.repeat(1e9)))
        clock.monotonic = monotonic
        output = io.StringIO()
        with (mock.patch.object(sweep, "time", clock),
              mock.patch.object(sweep, "next_mac_trim_batch", wraps=sweep.next_mac_trim_batch) as plan,
              mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS) as read,
              redirect_stdout(output)):
            self.assertEqual(self.trim(tree, 0), 1)
        plan.assert_not_called()
        read.assert_not_called()
        self.assertEqual(output.getvalue(), f"trim time limit reached (kept {tree.parent})\n")
        self.assertTrue(older.is_file())

    def test_post_run_trim_stops_planning_when_the_deadline_expires(self) -> None:
        tree, oldest = self.output("sample", time.time() - DAY)
        later = {str(write(tree / "deps" / f"loose-{index}.rmeta", 4096)) for index in range(49)}
        elapsed = 0.0
        sort_key = sweep.fingerprint_first

        def plan_path(path: str) -> tuple[bool, str]:
            nonlocal elapsed
            elapsed = 1e9
            return sort_key(path)

        with (mock.patch.object(sweep, "time", mock.Mock(wraps=time, monotonic=lambda: elapsed)),
              mock.patch.object(sweep, "fingerprint_first", side_effect=plan_path) as planned,
              mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS) as read,
              redirect_stdout(io.StringIO())):
            self.assertEqual(self.trim(tree, 0), 1)
        read.assert_not_called()
        planned_paths = {cast(str, call.args[0]) for call in planned.call_args_list}
        self.assertIn(str(oldest), planned_paths)
        self.assertFalse(planned_paths & later)
        self.assertTrue(oldest.is_file())

    def test_post_run_trim_reports_a_missing_mirror_mark(self) -> None:
        tree, payload = self.output("sample", time.time() - DAY)
        (tree.parents[1] / floor_claims.MIRROR_MARK).unlink()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.trim(tree, 0), 1)
        self.assertEqual(output.getvalue(), f"missing or invalid mirror mark (kept {tree.parent})\n")
        self.assertTrue(payload.is_file())

    def test_post_run_trim_names_a_settings_error_before_its_path(self) -> None:
        tree, payload = self.output("sample", time.time() - DAY)
        settings = self.build_home / ("lint" * 55) / "lint.conf"
        error = conf.Unusable(f"{settings}: sweep_max_tree_depth: expected a whole number")
        output = io.StringIO()
        with mock.patch.object(sweep, "scan_mac_trim", side_effect=error), redirect_stdout(output):
            self.assertEqual(self.trim(tree, 0), 1)
        self.assertEqual(output.getvalue(), f"cannot read Mac trim settings: {error} (kept {tree.parent})\n")
        self.assertTrue(payload.is_file())

    def test_post_run_trim_requires_the_exact_mirror_lease_and_uses_atime(self) -> None:
        now = time.time()
        tree, older = self.output("sample", now - 3 * DAY)
        newer = unit(tree, "deps", "new", DEMO, now - 4 * DAY)
        os.utime(newer, (now, now - 4 * DAY))
        marker = tree.parent / "unrelated"
        _ = marker.write_text("keep")
        with (build_folders.mac_mirror_hold(tree.parents[1], build_folders.MacMirrorHold.SHARED) as descriptor,
              mock.patch.object(sweep, "read_mac_output_uses", return_value=IDLE_MAC_OUTPUTS),
              mock.patch.dict(os.environ, {sweep.BUDGET_ENV: str(84 * 1024 / GIB),
                                           floor_claims.MIRROR_LEASE_FDS: ""})):
            arguments = (str(tree.parent), conf.read("lint"), False, 60)
            self.assertEqual(sweep.sweep_workspace(*arguments, mac_trim=sweep.MacRunTrim.LEASED_MIRROR), 1)
            self.assertTrue(older.is_file())
            os.environ[floor_claims.MIRROR_LEASE_FDS] = str(descriptor)
            self.assertEqual(sweep.sweep_workspace(*arguments, mac_trim=sweep.MacRunTrim.LEASED_MIRROR), 0)
        self.assertFalse(older.exists())
        self.assertTrue(newer.is_file())
        self.assertEqual(marker.read_text(), "keep")

    def test_post_run_trim_refuses_a_checkout_outside_both_roots(self) -> None:
        tree, payload = cargo_target(self.build_home / "unmanaged", "sample", APP, time.time())
        checkout = tree.parents[1]
        (checkout / floor_claims.MIRROR_MARK).touch()
        with (build_folders.mac_mirror_hold(checkout, build_folders.MacMirrorHold.SHARED,
                                            root=checkout.parent) as descriptor,
              mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "0",
                                           floor_claims.MIRROR_LEASE_FDS: str(descriptor)})):
            self.assertEqual(sweep.sweep_workspace(str(tree.parent), conf.read("lint"), False, 60,
                                                   mac_trim=sweep.MacRunTrim.LEASED_MIRROR), 2)
        self.assertTrue(payload.is_file())


FLOOR_FIXTURE_IMPORTS = """
import fcntl
import os
import signal
import sys
import termios
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.environ["FLOOR_TEST_PACKAGE_ROOT"])
from scripts.lib import conf
from scripts.lint import sweep
from scripts.mac_test import floor_claims
from scripts.mac_test.mirror_root import MacMirrorRoot
"""


class MacFloorTests(SweepCase):
    _floor_startup_seconds: ClassVar[float | None] = None

    @classmethod
    def measure_floor_startup(cls) -> float:
        if cls._floor_startup_seconds is not None:
            return cls._floor_startup_seconds
        guard = LauncherHangGuard("floor fixture startup measure")
        package_root = str(Path(__file__).resolve().parents[2])
        env = {**os.environ, "FLOOR_TEST_PACKAGE_ROOT": package_root}
        samples: list[float] = []
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / "sweep_fixture.py"
            _ = program.write_text(FLOOR_FIXTURE_IMPORTS)
            for _ in range(3):
                started = time.monotonic()
                # Use the supervisor's flags for the first start and the worker's for the second.
                for flags in ((), ("-u",)):
                    _ = subprocess.run([sys.executable, *flags, str(program)], env=env,
                                       check=True, timeout=guard.remaining())
                samples.append(time.monotonic() - started)
        cls._floor_startup_seconds = statistics.median(samples)
        return cls._floor_startup_seconds

    def policy(self, base: Path, claims: frozenset[str] = NO_MAC_CLAIMS) -> sweep.MacFloor:
        return sweep.MacFloor((str(base),), floor_claims.ClaimSnapshot(claims), base / "mirror")

    def mac_hold(self, policy: sweep.MacFloor, shortfall: int, *, dry_run: bool = False,
                 read_current_claims: bool = False) -> str:
        output = io.StringIO()
        claim_reader = (nullcontext() if read_current_claims else mock.patch.object(
            floor_claims, "read_claims", return_value=policy.claims))
        with (self.capture_review(dry_run), claim_reader,
              mock.patch.object(sweep, "free_bytes", return_value=GIB - shortfall),
              mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([])),
              mock.patch.object(sweep, "send_floor_alert", return_value=DELIVERED_NATEDEV_ALERT),
              mock.patch.object(sweep, "send_phone_push", return_value=sweep.FloorChannelOutcome.DELIVERED),
              mock.patch.object(sweep, "read_disk_measurement", return_value=sweep.UnavailableDiskMeasurement("missing")),
              redirect_stdout(output)):
            self.assertEqual(sweep.hold_floor(GIB, dry_run, policy=policy), 0)
        return output.getvalue()

    def test_live_mac_claim_keeps_the_mirror_target(self) -> None:
        base = self.output_fixture()
        tree, payload = cargo_target(base / "mirror", "held", APP, time.time() - DAY)
        _ = (tree.parent / sweep.USE_STAMP).write_text("")
        with mock.patch.object(sweep, "notify_floor_problem", wraps=sweep.notify_floor_problem) as notify:
            text = self.mac_hold(self.policy(base, frozenset({"held"})), 1)
        outcome = cast(sweep.FloorOutcome, notify.call_args.args[0])
        self.assertEqual(outcome.targets, (str(tree.parent),))
        self.assertTrue(payload.exists())
        self.assertIn("busy_targets_skipped=1", text)
        self.assertIn("removed_bytes=0", text)
        self.assertEqual(len(text.splitlines()), 1)

        from scripts.copies.remote_test_support import local_remote_transport, warm_claim_servers
        from scripts.mac_test import mac_test

        for after_scan in (False, True):
            with self.subTest(claim_after_scan=after_scan):
                isolated = self.output_fixture()
                with local_remote_transport(isolated), warm_claim_servers():
                    skip_host_ci_targets(isolated)
                    late_tree, late_payload = cargo_target(isolated, "unleased", APP, time.time() - DAY)
                    _ = (late_tree.parent / sweep.USE_STAMP).write_text("")
                    paths = mac_test.state_paths()
                    args = mac_test.CliArguments()
                    args.pid, args.worktree, args.what = os.getpid(), str(isolated), "late claim"
                    claimed = False
                    unchanged = sweep.group_unchanged

                    def claim() -> None:
                        nonlocal claimed
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(mac_test.command_claim(args, paths, watch_claim=False), 0)
                        claimed = True

                    if not after_scan:
                        claim()
                    initial = floor_claims.read_claims(10)
                    policy = sweep.MacFloor((str(isolated),), initial, isolated / "mirror")

                    def claim_before_removal(group: sweep.FloorTake) -> bool:
                        if not claimed:
                            claim()
                        return unchanged(group)

                    with mock.patch.object(sweep, "group_unchanged", side_effect=claim_before_removal):
                        text = self.mac_hold(policy, 1, read_current_claims=True)
                    self.assertTrue(claimed)
                    self.assertTrue(late_payload.exists())
                    self.assertIn("busy_targets_skipped=1", text)
                    self.assertIn("removed_bytes=0", text)

    def test_live_mac_claim_keeps_a_symlinked_target_in_another_root(self) -> None:
        mirror = self.output_fixture()
        other = self.output_fixture()
        tree, payload = cargo_target(other, "held", APP, time.time() - DAY)
        _ = (tree.parent / sweep.USE_STAMP).write_text("")
        (mirror / "hana").symlink_to(tree.parent, target_is_directory=True)
        policy = sweep.MacFloor((str(mirror), str(other)),
                                floor_claims.ClaimSnapshot(frozenset({"hana"})), mirror)
        self.assertTrue(policy.claims.holds(str(tree.parent), mirror))
        text = self.mac_hold(policy, 1)
        self.assertTrue(payload.exists())
        self.assertIn("busy_targets_skipped=1", text)
        self.assertIn("removed_bytes=0", text)

    def test_unreadable_mac_claims_keep_every_target(self) -> None:
        base = self.output_fixture()
        tree, payload = cargo_target(base, "idle", APP, time.time() - DAY)
        _ = (tree.parent / sweep.USE_STAMP).write_text("")
        with mock.patch("scripts.mac_test.floor_claims.subprocess.Popen", side_effect=OSError("unreadable")):
            claims = floor_claims.read_claims(1)
            text = self.mac_hold(sweep.MacFloor((str(base),), claims, base / "mirror"), 1)
        self.assertTrue(payload.exists())
        self.assertIn("busy_targets_skipped=1", text)

        with mock.patch.object(floor_claims, "read_claims", return_value=claims):
            self.assertIn(str(tree.parent), self.policy(base).claims_before_removal([str(tree.parent)]))

    def test_mac_claim_decoder_rejects_a_corrupt_private_record(self) -> None:
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        claims = state / "claims"
        claims.mkdir()
        _ = (claims / "broken.json").write_text("not JSON")
        result = subprocess.run([sys.executable, str(Path(floor_claims.__file__))],
                                input="", text=True, capture_output=True, check=False,
                                env={**os.environ, "MAC_TEST_STATE_DIR": str(state)}, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("ClaimStateUnreadable", result.stderr)

    def test_no_proc_mac_sweep_lists_idle_targets_by_last_use(self) -> None:
        for layout, claims, busy in (
            ("standing", frozenset[str](), 0),
            ("mirror", frozenset({"cargo-port", "held"}), 1),
        ):
            with self.subTest(layout=layout):
                base = self.output_fixture()
                root = base / "mirror" if layout == "mirror" else base
                old_tree, old = cargo_target(root, "old", APP, time.time() - 3 * DAY)
                new_tree, newer = cargo_target(root, "new", DEMO, time.time() - DAY)
                held_tree, held = cargo_target(root, "held", TOOL, time.time() - 4 * DAY)
                for tree, age in ((old_tree, 3 * DAY), (new_tree, DAY), (held_tree, 4 * DAY)):
                    marker = (tree.parent.parent / floor_claims.MIRROR_MARK
                              if layout == "mirror" else tree.parent / sweep.USE_STAMP)
                    _ = marker.write_text("")
                    os.utime(marker, (time.time() - age, time.time() - age))
                if layout == "standing":
                    _ = held_tree.parent.joinpath(sweep.USE_STAMP).unlink()
                with mock.patch.object(sweep, "process_uses", side_effect=AssertionError("Mac must use claims and lsof")):
                    text = self.mac_hold(self.policy(base, claims), 1)
                self.assertTrue(old.exists())
                self.assertTrue(newer.exists())
                self.assertTrue(held.exists())
                self.assertIn(f"busy_targets_skipped={busy}", text)
                self.assert_manual_review(old_tree.parent, new_tree.parent)

    def test_mac_dry_run_lists_targets_and_deletes_nothing(self) -> None:
        base = self.output_fixture()
        tree, payload = cargo_target(base, "idle", APP, time.time() - DAY)
        _ = (tree.parent / sweep.USE_STAMP).write_text("")
        before = {path: path.read_bytes() for path in base.rglob("*") if path.is_file()}
        text = self.mac_hold(self.policy(base), 1, dry_run=True)
        self.assertEqual({path: path.read_bytes() for path in base.rglob("*") if path.is_file()}, before)
        self.assertTrue(payload.exists())
        self.assertIn("the floor lists", text)
        self.assertIn("removed_bytes=0", text)

    def test_mac_rejects_unmarked_outside_symlink_and_dotdot_targets(self) -> None:
        base = self.output_fixture()
        outside = self.output_fixture()
        tree, payload = cargo_target(base, "unmarked", APP, time.time() - DAY)
        other_tree, other = cargo_target(outside, "other", DEMO, time.time() - DAY)
        _ = (other_tree.parent / sweep.USE_STAMP).write_text("")
        policy = self.policy(base)
        self.assertFalse(policy.allows(str(tree.parent)))
        self.assertFalse(policy.allows(str(other_tree.parent)))
        link = base / "link"
        link.symlink_to(other_tree.parent, target_is_directory=True)
        self.assertFalse(policy.allows(str(link)))
        self.assertFalse(policy.allows(str(base / ".." / outside.name / "other" / "target")))
        _ = self.mac_hold(policy, 1)
        self.assertTrue(payload.exists())
        self.assertTrue(other.exists())

    def test_mac_missing_or_lower_floor_refuses_with_one_line(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "mac_test.conf"
        _ = write_config_fixture(config, "free_floor_gib=100\nsweep_floor_gib=150\n")
        original = config.read_text()
        for changed in (original.replace("sweep_floor_gib=150", "sweep_floor_gib=99"),
                        original.replace("sweep_floor_gib=150", "")):
            with self.subTest(changed=changed):
                _ = config.write_text(changed)
                output = io.StringIO()
                with redirect_stderr(output), mock.patch.object(sweep, "hold_floor") as take:
                    self.assertEqual(sweep.main(["--floor-only", "--host", "mac"]), 2)
                take.assert_not_called()
                self.assertEqual(len(output.getvalue().splitlines()), 1)
        _ = config.write_text(original)

    def test_mac_idle_hours_below_48_refuses_before_the_floor_pass(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "cull_idle_hours=47\n")
        output = io.StringIO()
        with redirect_stderr(output), mock.patch.object(sweep, "hold_floor") as take:
            self.assertEqual(sweep.main(["--floor-only", "--host", "mac"]), 2)
        take.assert_not_called()
        self.assertIn("cull_idle_hours", output.getvalue())
        self.assertIn("at least 48", output.getvalue())

    def test_mac_entry_uses_the_mac_floor_without_bulk_mirror_leases(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "mac_test.conf"
        _ = write_config_fixture(conf.path("build_targets"), "platform.mac=macos\n")
        _ = write_config_fixture(config,
            "free_floor_gib=100\nsweep_floor_gib=101\nmirror_root=~/.local/state/mac-test/test-mirror\n"
            + "sweep_floor_roots=/tmp ~/rust ~/.local/state/mac-test/test-mirror\n")
        claims = floor_claims.ClaimSnapshot(frozenset())
        with (mock.patch.object(floor_claims, "read_claims", return_value=claims),
              mock.patch.object(copies, "mirror_sweep_leases") as bulk_leases,
              mock.patch.object(sweep, "hold_floor", return_value=0) as take,
              mock.patch.object(tmp_sweep, "run_if_due") as tmp):
            self.assertEqual(sweep.main(["--floor-only", "--host", "mac", "--dry-run"]), 0)
        self.assertEqual(take.call_args.args, (101 * GIB, True))
        self.assertIsInstance(cast(object, take.call_args.kwargs["policy"]), sweep.MacFloor)
        bulk_leases.assert_not_called()
        tmp.assert_not_called()

    def test_the_mac_floor_only_lists_while_the_switch_of_this_mac_is_off(self) -> None:
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(conf.path("build_targets"),
            "targets=mac,second\nplatform.mac=macos\nplatform.second=macos\nsettings.second=second.conf\n"
            + "sync.hosts.mac=first-host\nsync.hosts.second=second-host\n")
        _ = write_config_fixture(conf.path("mac_test"), "free_floor_gib=100\nsweep_floor_gib=101\n")
        _ = (config / "second.conf").write_text("delete_build_output=off\n")
        claims = floor_claims.ClaimSnapshot(frozenset())
        for host, dry_run in (("first-host", False), ("second-host", True), ("unknown-host", True)):
            output = io.StringIO()
            with (self.subTest(host=host), redirect_stdout(output),
                  mock.patch.object(store, "host_name", return_value=host),
                  mock.patch.object(floor_claims, "read_claims", return_value=claims),
                  mock.patch.object(sweep, "hold_floor", return_value=0) as take,
                  mock.patch.object(tmp_sweep, "run_if_due")):
                self.assertEqual(sweep.main(["--floor-only", "--host", "mac"]), 0)
            self.assertEqual(take.call_args.args, (101 * GIB, dry_run))
            self.assertEqual("delete_build_output is off for this Mac" in output.getvalue(), dry_run)

    def test_standalone_mac_sweep_skips_a_held_floor_lock(self) -> None:
        base = self.output_fixture()
        with ((base / "floor.lock").open("a+") as owner,
              mock.patch.object(sweep, "floor_record_path", return_value=base / "floor.json"),
              mock.patch.object(sweep, "target_dirs") as discover,
              mock.patch.object(sweep, "alert_floor_lock") as alert):
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            text = self.mac_hold(self.policy(base), 1)
        self.assertIn("removed_bytes=0", text)
        discover.assert_not_called()
        alert.assert_not_called()

    def test_mac_sweep_releases_the_floor_lock_when_the_session_ends(self) -> None:
        startup_seconds = self.measure_floor_startup()
        base = self.output_fixture()
        mirror = MacMirrorRoot.read(conf.read("mac_test")).local_path()
        mirror.mkdir(parents=True)
        program = base / "sweep_fixture.py"
        _ = program.write_text(FLOOR_FIXTURE_IMPORTS + """
base = Path(__file__).parent
mode = os.environ["FLOOR_TEST_MODE"]
scandir = os.scandir
flock = fcntl.flock
register = signal.signal
mirror = MacMirrorRoot.read(conf.read("mac_test")).local_path()

def discover(path):
    if path == mirror:
        with (base / "scan.lock").open("r") as barrier:
            print("discovery blocked", file=sys.stderr, flush=True)
            flock(barrier, fcntl.LOCK_EX)
    return scandir(path)

def observe_flock(descriptor, operation):
    if (isinstance(descriptor, int) and operation == fcntl.LOCK_EX
            and os.fstat(descriptor).st_ino == (base / "floor.lock").stat().st_ino):
        print("taking floor lock", file=sys.stderr, flush=True)
    return flock(descriptor, operation)

def deliver_both(signum, handler):
    if signum != signal.SIGALRM or not callable(handler):
        return register(signum, handler)
    def stop(first, frame):
        handler(first, frame)
        signal.raise_signal(signal.SIGHUP)
    return register(signum, stop)

worker = sys.argv[1:2] == [sweep.MAC_FLOOR_WORKER_FLAG]
if not worker:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
with (mock.patch.object(sweep, "__file__", __file__),
      mock.patch.object(sweep, "mac_floor_settings", return_value=(1, (str(base),))),
      mock.patch.object(sweep, "floor_record_path", return_value=base / "floor.json"),
      mock.patch.object(sweep, "free_bytes", return_value=1 if mode == "retry" else 0),
      mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
      mock.patch.object(os, "scandir", side_effect=discover),
      mock.patch.object(fcntl, "flock", side_effect=observe_flock),
      mock.patch.object(signal, "signal", side_effect=deliver_both if mode == "two signals" else register),
      mock.patch.object(sweep, "notify_floor_problem")):
    sys.exit(sweep.main(sys.argv[1:]))
""")
        lock = base / "floor.lock"
        lock.touch()
        package_root = str(Path(__file__).resolve().parents[2])
        config = Path(os.environ["CONF_DIR"]) / "mac_test.conf"
        for mode, seconds, status, reason in (
            ("hangup", 30, 129, "floor sweep stopped by SIGHUP"),
            ("transport killed", 30, 129, "floor sweep stopped by SIGHUP"),
            ("transport stalled", 6, 124, "floor sweep timed out"),
            ("supervisor killed", 30, -signal.SIGKILL, "discovery blocked"),
            ("delayed startup", 6, 124, "floor sweep timed out before startup"),
            ("two signals", 30, 124, "floor sweep timed out"),
            ("timeout", 8, 124, "floor sweep timed out"),
            ("retry timeout", 8, 124, "floor sweep timed out"),
            ("retry", 30, 0, "removed_bytes=0"),
        ):
            with self.subTest(mode=mode), ExitStack() as terminal:
                _ = write_config_fixture(config, "floor_sweep_timeout_s=180\n")
                master, slave = pty.openpty()
                master_stream = terminal.enter_context(os.fdopen(master, "rb"))
                transport = None
                if mode == "transport killed":
                    transport = terminal.enter_context(launch(
                        [sys.executable, "-c", "import os; os.read(0, 1)"], stdin=subprocess.PIPE, pass_fds=(master,)))
                    master_stream.close()
                waiting_for_lock = mode.startswith("retry")
                barrier_path = lock if waiting_for_lock else base / "scan.lock"
                barrier = terminal.enter_context(barrier_path.open("a+"))
                fcntl.flock(barrier, fcntl.LOCK_EX)
                client_deadline = time.monotonic() + seconds + startup_seconds
                # The caller sends this time before SSH starts the Mac process.
                sent_at = time.time()
                if mode == "delayed startup":
                    sent_at -= seconds + startup_seconds
                mac_deadline = sent_at + seconds / 2 + startup_seconds
                with os.fdopen(slave, "rb") as slave_stream:
                    child = subprocess.Popen(
                        [sys.executable, str(program), "--mac-floor-deadline", str(mac_deadline),
                         "--floor-only", "--host", "mac"],
                        stdin=slave_stream, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                        start_new_session=True, env={**os.environ, "SSH_TTY": os.ttyname(slave),
                                                     "FLOOR_TEST_MODE": mode,
                                                     "FLOOR_TEST_PACKAGE_ROOT": package_root})
                try:
                    if mode == "delayed startup":
                        remainder, _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                        output = remainder.decode()
                        self.assertEqual(child.returncode, status, output)
                        self.assertEqual(output.splitlines(), [f"lint sweep: {reason}", "mac_floor_cleanup=complete"])
                        with lock.open("r") as probe:
                            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.assertEqual(list((self.build_home / removal_guard.LIST_DIRECTORY).glob("*.jsonl")), [])
                        continue
                    assert child.stdout is not None
                    _ = terminal.callback(child.stdout.close)
                    output = ""
                    expected = "taking floor lock" if waiting_for_lock else "discovery blocked"
                    deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                    while True:
                        ready, _, _ = select.select([child.stdout], [], [], max(0, deadline - time.monotonic()))
                        self.assertTrue(ready, f"The sweep did not reach {expected}.\n{output}")
                        line = cast(bytes, child.stdout.readline()).decode()
                        self.assertTrue(line, output)
                        output += line
                        if line.strip() == expected:
                            break
                    with lock.open("r") as probe:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if mode == "hangup":
                        master_stream.close()
                    elif transport is not None:
                        transport.kill()
                        _ = transport.wait(timeout=TEST_HANG_GUARD_SECS)
                    elif mode == "two signals":
                        child.send_signal(signal.SIGALRM)
                    elif mode == "supervisor killed":
                        child.kill()
                        self.assertEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), status)
                        with lock.open("r") as probe:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(barrier, fcntl.LOCK_UN)
                    elif mode == "retry":
                        fcntl.flock(barrier, fcntl.LOCK_UN)
                    # Keep the server terminal open even when the client cannot receive the result.
                    remaining = client_deadline - time.monotonic()
                    remainder, _ = child.communicate(
                        timeout=max(0, remaining) if mode == "transport stalled" else TEST_HANG_GUARD_SECS)
                    output += remainder.decode()
                    self.assertEqual(child.returncode, status, output)
                    self.assertIn(reason, output)
                    if mode == "supervisor killed":
                        self.assertNotIn("mac_floor_cleanup=complete", output.splitlines())
                    else:
                        self.assertEqual(output.splitlines()[-1], "mac_floor_cleanup=complete", output)
                    if mode == "retry timeout":
                        fcntl.flock(barrier, fcntl.LOCK_UN)
                    with lock.open("r") as probe:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if mode != "retry":
                        self.assertEqual(list((self.build_home / removal_guard.LIST_DIRECTORY).glob("*.jsonl")), [])
                finally:
                    if child.poll() is None:
                        child.terminate()
                        _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                    if transport is not None and transport.poll() is None:
                        transport.kill()

    def test_cancelled_publication_has_no_visible_review_list(self) -> None:
        target = self.output_fixture()
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        _ = plan.add_manual(removal_guard.Tool.BUILD, target, target, 1, "disk floor review")
        folder = self.build_home / removal_guard.LIST_DIRECTORY

        def cancel_before_publish(descriptor: int) -> None:
            self.assertGreater(os.fstat(descriptor).st_size, 0)
            self.assertEqual(list(folder.glob("*.jsonl")), [])
            raise KeyboardInterrupt("cancel before publication")

        with mock.patch.object(os, "fsync", side_effect=cancel_before_publish):
            with self.assertRaisesRegex(KeyboardInterrupt, "cancel before publication"):
                _ = plan.publish()
        path = plan.publish()
        self.assertEqual(removal_guard.ListedEntry.parse(path.read_text()).path, target)

    def test_mirror_leases_and_unreadable_process_use_keep_output(self) -> None:
        base = self.output_fixture()
        tree, payload = cargo_target(base, "idle", APP, time.time() - DAY)
        _ = (tree.parent / sweep.USE_STAMP).write_text("")
        with mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesUnavailable()):
            self.assertIn(str(tree.parent), self.policy(base).uses([str(tree.parent)]))
        self.assertTrue(payload.exists())
        leased = sweep.MacFloor((str(base),), floor_claims.ClaimSnapshot(frozenset()),
                                base / "mirror", leased_mirrors=frozenset({base}))
        with mock.patch.object(floor_claims, "read_claims", side_effect=AssertionError("The mirror lease protects this output")):
            self.assertEqual(leased.claims_before_removal([str(tree.parent)]), {})


class LockHolderTests(unittest.TestCase):
    def test_the_flock_holder_comes_from_the_locks_listing(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        lock = base / ".cargo-lock"
        _ = lock.write_text("")
        stat = os.stat(lock)
        device = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
        locks = base / "locks"
        _ = locks.write_text(f"1: POSIX  ADVISORY  WRITE 99 {device} 0 EOF\n"
                             + f"2: -> FLOCK  ADVISORY  WRITE 77 {device} 0 EOF\n"
                             + f"3: FLOCK  ADVISORY  WRITE 4242 {device} 0 EOF\n")
        self.assertEqual(sweep.lock_holder(str(lock), str(locks)), 4242)
        self.assertIsNone(sweep.lock_holder(str(lock), str(base / "missing")))
        self.assertIsNone(sweep.lock_holder(str(base / "gone"), str(locks)))

    def test_a_read_that_skips_the_holders_line_is_read_again(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        lock = base / ".cargo-lock"
        _ = lock.write_text("")
        stat = os.stat(lock)
        device = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
        other = "1: FLOCK  ADVISORY  WRITE 99 00:01:1 0 EOF\n"
        reads = [other, other + f"2: FLOCK  ADVISORY  WRITE 4242 {device} 0 EOF\n"]

        def skip_once(*_args: object, **_kwargs: object) -> io.StringIO:
            return io.StringIO(reads.pop(0))

        def never_held(*_args: object, **_kwargs: object) -> io.StringIO:
            return io.StringIO(other)

        settings = base / "lint.conf"
        _ = write_config_fixture(settings, "sweep_proc_locks_reads=2\n")
        lint_settings = conf.read(settings)
        with mock.patch.object(file_lock, "open", create=True, side_effect=skip_once):
            self.assertEqual(sweep.lock_holder(str(lock), "locks", lint_settings=lint_settings), 4242)
        with mock.patch.object(file_lock, "open", create=True, side_effect=never_held) as opened:
            self.assertIsNone(sweep.lock_holder(str(lock), "locks", lint_settings=lint_settings))
        self.assertEqual(opened.call_count, 2)

    @unittest.skipUnless(os.path.isfile(sweep.PROC_LOCKS), "the lock holder is read from /proc/locks")
    def test_a_live_flock_names_this_process(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fd = os.open(base / ".cargo-lock", os.O_RDONLY | os.O_CREAT)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(sweep.lock_holder(str(base / ".cargo-lock")), os.getpid())


class HolderSessionTests(unittest.TestCase):
    def test_repeated_holder_queries_preserve_the_import_path(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tree, _ = cargo_target(base, "held", APP, time.time())
        holders = base / "holders"
        holders.mkdir()
        _ = (holders / "holder-session").write_text(json.dumps({
            "holder": "hana-unit", "since": datetime.now(PACIFIC).isoformat(),
            "for": "timed builds", "release_eta": "unknown",
        }))
        proc = base / "proc"
        (proc / "100").mkdir(parents=True)
        (proc / "100" / "cwd").symlink_to(tree.parent.parent, target_is_directory=True)
        record = cast(sessions.SessionRecord, cast(object, {
            "pid": 100, "sessionId": "holder-session", "name": "hana-unit",
            "messagingSocketPath": "/tmp/s.sock", "updatedAt": 1, "tmux": "", "formerNames": [],
        }))
        table = {
            100: process_table.Process(100, 1, "claude", "claude"),
            300: process_table.Process(300, 100, "cargo", "cargo build"),
        }
        with (mock.patch.dict(os.environ, {"BUILD_HOLD_DIR": str(holders),
                                          tmp_sweep.STATE_ENV: str(base / "state")}),
              mock.patch.object(sessions, "live_sessions", return_value=[record]),
              mock.patch.object(process_table, "snapshot", return_value=table)):
            original_path = list(sys.path)
            for attempt in range(2):
                with (self.subTest(query="build_hold_targets", attempt=attempt),
                      mock.patch.object(sys, "path", list(original_path))):
                    self.assertEqual(sweep.build_hold_targets([str(tree.parent)], {}, proc=str(proc)),
                                     {str(tree.parent): sweep.BuildHoldTarget("hana-unit")})
                    self.assertEqual(sys.path, original_path)
                with (self.subTest(query="holder_sessions", attempt=attempt),
                      mock.patch.object(sys, "path", list(original_path))):
                    self.assertEqual(sweep.holder_sessions([300]), {300: "hana-unit"})
                    self.assertEqual(sys.path, original_path)

    def test_a_pid_belongs_to_its_nearest_named_session(self) -> None:
        table = {
            1: process_table.Process(1, 0, "systemd", "/sbin/init"),
            100: process_table.Process(100, 1, "claude", "claude"),
            200: process_table.Process(200, 100, "zsh", "zsh"),
            300: process_table.Process(300, 200, "cargo", "cargo build"),
            400: process_table.Process(400, 1, "cargo-berth", "cargo-berth resolve"),
        }
        record = cast(sessions.SessionRecord, cast(object, {
            "pid": 100, "sessionId": "d5b35898", "name": "hana-unit", "messagingSocketPath": "/tmp/s.sock",
            "updatedAt": 1, "tmux": "", "formerNames": []}))
        with (mock.patch.object(process_table, "snapshot", return_value=table),
              mock.patch.object(sessions, "live_sessions", return_value=[record])):
            self.assertEqual(sweep.holder_sessions([300, 400, 999]), {300: "hana-unit"})
        self.assertEqual(sweep.holder_sessions([]), {})

        from scripts.agents import worker_lifecycle
        from scripts.production import staff

        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = base / "detached.json"
        director = staff.StaffRow(staff.StaffId("director"), "unit", "builds-director", staff.STAFF_ROOT,
                                  current_session=staff.StaffId("director-session"))
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "impl2", staff.ReportsTo(director.id),
                                current_session=staff.StaffId("worker-session"))
        table.update({
            500: process_table.Process(500, 1, "python3", f"python3 detached_runs.py supervise {path}"),
            600: process_table.Process(600, 500, "verify.sh", "bash verify.sh test"),
            700: process_table.Process(700, 600, "cargo", "cargo nextest run"),
        })
        for case in ("worker", "wrong pid", "missing worker", "missing parent", "finished", "missing", "unreadable"):
            with self.subTest(case=case):
                rows = (worker,) if case == "missing parent" else (director, worker)
                _ = path.write_text(json.dumps({
                    "pid": 501 if case == "wrong pid" else 500,
                    "status": "finished" if case == "finished" else "running",
                    "staff_id": "unknown" if case == "missing worker" else str(worker.id),
                }))
                if case == "missing":
                    path.unlink()
                elif case == "unreadable":
                    _ = path.write_text("{")
                with (mock.patch.object(process_table, "snapshot", return_value=table),
                      mock.patch.object(sessions, "live_sessions", return_value=[record]),
                      mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(rows)),
                      mock.patch.object(worker_lifecycle, "read_json_object", wraps=worker_lifecycle.read_json_object) as read):
                    expected = {300: "hana-unit"}
                    if case == "worker":
                        expected.update({600: "builds-director", 700: "builds-director"})
                    self.assertEqual(sweep.holder_sessions([300, 600, 700, 999]), expected)
                    read.assert_called_once_with(path)


class BudgetTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        state = self.enterContext(tempfile.TemporaryDirectory())
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {tmp_sweep.STATE_ENV: state})))

    def config(self) -> str:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "lint.conf"
        _ = path.write_text(CONFIG)
        return str(path)

    def test_environment_budget_does_not_need_a_config_file(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        missing = root / "missing.conf"
        self.assertEqual(
            sweep.budget_bytes({sweep.BUDGET_ENV: "1024"}, conf.read(missing), None),
            (1024 * GIB, f"{sweep.BUDGET_ENV} in the environment"),
        )

    def test_workspace_recovers_doc_budget_separately_from_a_private_budget_file(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        budget_path = root / "lint.conf"
        _ = budget_path.write_text("# range: 0..\nsweep_budget_gib=17\n")
        target = root / "target"
        target.mkdir()
        repository = root / "repository" / "lint.conf"
        repository.parent.mkdir()
        _ = repository.write_text("# range: 32..32\nsweep_doc_index_mib=32\n"
                                  + "# whole: 1..\nsweep_max_tree_depth=3\n")
        doc_budget = int(conf.read(repository).number("sweep_doc_index_mib") * MIB)
        environment = {key: value for key, value in os.environ.items() if key != "CONF_DIR"}
        environment.update({sweep.BUDGET_ENV: "", sweep.DOC_INDEX_ENV: ""})
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(conf, "directory", return_value=root),
              mock.patch.object(conf, "_repository_path", return_value=repository),
              mock.patch.object(sweep, "process_uses", return_value={}),
              mock.patch.object(sweep, "_build_trees", return_value=[]),
              mock.patch.object(sweep, "prune_doc_index", return_value=0) as prune,
              mock.patch.object(sweep, "sweep", return_value=0) as workspace):
            self.assertEqual(sweep.sweep_workspace(str(target), conf.read(budget_path), True, 60), 0)
        self.assertEqual(prune.call_args.args[1], doc_budget)
        self.assertEqual(workspace.call_args.args[2], 17 * GIB)

    def test_sweep_recovers_missing_live_recent_minutes_from_the_repository(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        live = root / "live"
        live.mkdir()
        _ = (live / "lint.conf").write_text("# range: 0..\nsweep_budget_gib=1\n")
        repository = root / "repository.conf"
        _ = repository.write_text("# range: 0..\nrecent_minutes=60\n")
        environment = {key: value for key, value in os.environ.items() if key != "CONF_DIR"}
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(conf, "directory", return_value=live),
              mock.patch.object(conf, "_repository_path", return_value=repository),
              mock.patch.object(sweep, "sweep_workspace", return_value=0) as workspace,
              redirect_stderr(io.StringIO())):
            self.assertEqual(sweep.main([]), 0)
        self.assertEqual(workspace.call_args.args[3], 60.0)


    def test_config_reads_as_lint_config_sh_does(self) -> None:
        values = conf.read(Path(self.config())).values()
        self.assertEqual(values["sweep"], "on")
        self.assertEqual(values["sweep_budget_gib"], "24")
        self.assertEqual(values["sweep_budget_gib.hana"], "96")
        self.assertEqual(values["sweep_budget_gib.unset"], "")
        with self.assertRaises(conf.Unusable):
            _ = conf.read(Path("/nonexistent/lint.conf")).values()

    def test_repo_key_then_default_key_then_built_in(self) -> None:
        config = self.config()
        self.assertEqual(sweep.budget_bytes({}, config, "hana"), (96 * GIB, f"sweep_budget_gib.hana in {config}"))
        self.assertEqual(sweep.budget_bytes({}, config, "nateroids"), (24 * GIB, f"sweep_budget_gib in {config}"))
        self.assertEqual(sweep.budget_bytes({}, config, "unset"), (24 * GIB, f"sweep_budget_gib in {config}"))
        self.assertEqual(sweep.budget_bytes({}, config, None), (24 * GIB, f"sweep_budget_gib in {config}"))
        missing = "/nonexistent/lint.conf"
        with self.assertRaises(conf.Unusable):
            _ = sweep.budget_bytes({}, missing, "hana")

    def test_environment_overrides_the_config(self) -> None:
        config = self.config()
        environ = {sweep.BUDGET_ENV: "8.5"}
        self.assertEqual(
            sweep.budget_bytes(environ, config, "hana"), (int(8.5 * GIB), "LINT_SWEEP_BUDGET_GIB in the environment")
        )
        self.assertEqual(sweep.budget_bytes({sweep.BUDGET_ENV: ""}, config, "hana")[0], 96 * GIB)

    def test_malformed_value_names_its_source(self) -> None:
        config = self.config()
        self.assertEqual(sweep.budget_bytes({}, config, "broken"), (None, f"sweep_budget_gib.broken in {config}"))
        for raw in ("-1", "inf", "nan", "96GiB"):
            self.assertEqual(sweep.budget_bytes({sweep.BUDGET_ENV: raw}, config, "hana")[0], None, raw)


class RepoNameTests(unittest.TestCase):
    def test_every_worktree_and_subdirectory_names_the_repo(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = base / "hana"
        (repo / "crates").mkdir(parents=True)
        _ = (repo / "README").write_text("readme\n")
        git("init", "-q", "-b", "main", cwd=repo)
        git("add", "-A", cwd=repo)
        git("commit", "-q", "-m", "first", cwd=repo)
        git("worktree", "add", "-q", "-b", "trunk", str(base / "tool-based-ui-trunk"), cwd=repo)
        self.assertEqual(repository.repo_name(str(repo)), "hana")
        self.assertEqual(repository.repo_name(str(repo / "crates")), "hana")
        self.assertEqual(repository.repo_name(str(base / "tool-based-ui-trunk")), "hana")
        self.assertIsNone(repository.repo_name(str(base)))

    def test_a_shared_clone_names_the_repo_it_borrows_objects_from(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = base / "hana"
        repo.mkdir()
        _ = (repo / "README").write_text("readme\n")
        git("init", "-q", "-b", "main", cwd=repo)
        git("add", "-A", cwd=repo)
        git("commit", "-q", "-m", "first", cwd=repo)
        git("clone", "-q", "--shared", str(repo), str(base / "land60"), cwd=base)
        git("clone", "-q", "--shared", str(base / "land60"), str(base / "mergeclone"), cwd=base)
        self.assertEqual(repository.repo_name(str(base / "land60")), "hana")
        self.assertEqual(repository.repo_name(str(base / "mergeclone")), "hana")
        git("clone", "-q", str(base / "mergeclone"), str(base / "clone88ci"), cwd=base)
        self.assertEqual(repository.repo_name(str(base / "clone88ci")), "hana")


class RunnerTargetDirTests(SweepCase):
    """A CI runner hook runs --target-dir as the runner account, which has no natedev config or state."""

    @override
    def setUp(self) -> None:
        super().setUp()
        # A runner home has no ~/.claude: conf recovers lint.conf from the repository copy.
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "1024", "HOME": str(home)})))
        _ = os.environ.pop("CONF_DIR", None)

    def test_a_target_dir_run_holds_no_floor_reads_no_index_and_sends_no_notice(self) -> None:
        target = self.target()
        with (redirect_stdout(io.StringIO()),
              mock.patch.object(sweep, "hold_floor", side_effect=AssertionError("held the floor")),
              mock.patch.object(sweep, "recorded_output_roots", side_effect=AssertionError("read the index")),
              mock.patch.object(sweep, "notify_floor_problem", side_effect=AssertionError("sent a notice"))):
            status = sweep.main([sweep.TARGET_DIR_FLAG, str(target.root)])
        self.assertEqual(status, 0)

    def test_a_target_dir_assessment_keeps_saved_trims(self) -> None:
        target = self.target()
        other = self.target()
        own = sweep.TrimTake(str(target.root), "budget take", 0, at=time.time() - DAY)
        unrelated = sweep.TrimTake(str(other.root), "budget take", 0, at=time.time() - DAY)
        paths = [sweep.trim_intent_path(take.target) for take in (own, unrelated)]
        for take, path in zip((own, unrelated), paths, strict=True):
            path.parent.mkdir(parents=True, exist_ok=True)
            take.save()
        before = [path.read_bytes() for path in paths]
        with (self.capture_review(), redirect_stdout(io.StringIO()),
              mock.patch.dict(os.environ, {sweep.BUDGET_ENV: "0"}),
              mock.patch.object(sweep, "process_uses", return_value={}),
              mock.patch.object(sweep, "hold_floor", side_effect=AssertionError("held the floor"))):
            status = sweep.sweep_workspace(str(target.root), conf.read("lint"), False, recent_minutes=60)
        self.assertEqual(status, 0)
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertTrue(target.app.exists())
        self.assert_manual_review(target.root)

    def test_a_target_dir_run_skips_when_its_own_saved_trim_reaches_outside(self) -> None:
        target = self.target()
        other = self.target()
        # A workspace sweep saved this paired take: its output is in two folders.
        paired = sweep.TrimTake(str(target.root), "budget take", 1, at=time.time() - DAY,
                                output_roots=(str(target.root), str(other.root)))
        sweep.trim_intent_path(paired.target).parent.mkdir(parents=True, exist_ok=True)
        paired.save()
        output = io.StringIO()
        with (redirect_stdout(output), mock.patch.object(sweep, "process_uses", return_value={}),
              mock.patch.object(sweep.TrimTake, "recover", side_effect=AssertionError("finished the paired take")),
              mock.patch.object(sweep, "hold_floor", side_effect=AssertionError("held the floor"))):
            status = sweep.main([sweep.TARGET_DIR_FLAG, str(target.root)])
        self.assertEqual(status, 0)
        self.assertIn(f"lint sweep: {target.root} has a saved trim with output outside it; skipped", output.getvalue())
        self.assertTrue(sweep.trim_intent_path(paired.target).exists())

    def test_a_target_dir_failure_prints_to_the_job_log_and_sends_no_notice(self) -> None:
        target = self.target()
        errors = io.StringIO()
        with (redirect_stdout(io.StringIO()),
              redirect_stderr(errors),
              mock.patch.object(sweep, "_sweep_workspace", side_effect=OSError("target folder unreadable")),
              mock.patch.object(sweep, "notify_floor_problem", side_effect=AssertionError("sent a notice"))):
            status = sweep.main([sweep.TARGET_DIR_FLAG, str(target.root)])
        self.assertEqual(status, 1)
        self.assertIn("target folder unreadable", errors.getvalue())

    def test_a_target_dir_assessment_propagates_cancellation(self) -> None:
        target = self.target()
        with (mock.patch.object(sweep, "_sweep_workspace", side_effect=InterruptedError("cancel assessment")),
              self.assertRaisesRegex(InterruptedError, "cancel assessment")):
            _ = sweep.sweep_workspace(str(target.root), conf.read("lint"), False, recent_minutes=60)

    def test_target_dir_with_floor_only_is_an_error(self) -> None:
        target = self.target()
        errors = io.StringIO()
        # The /tmp sweep reads the real /tmp: this test must never reach it.
        with (redirect_stderr(errors), redirect_stdout(io.StringIO()),
              mock.patch.object(tmp_sweep, "run_if_due", side_effect=AssertionError("swept /tmp")),
              mock.patch.object(sweep, "hold_floor", side_effect=AssertionError("held the floor"))):
            status = sweep.main([sweep.TARGET_DIR_FLAG, str(target.root), sweep.FLOOR_ONLY_FLAG])
        self.assertEqual(status, 2)
        self.assertIn("does not go with", errors.getvalue())


class WaitingStepUseTests(unittest.TestCase):
    """Item 2795: a waiting or running build step keeps its output out of each removal."""

    @staticmethod
    def waiting(folder: str) -> admission_records.WaitingStep:
        return admission_records.WaitingStep(4242, "fixture", "unit", "nextest", folder, 0, admission_records.GIB,
                                             admission_records.ReadyForAdmission(), unit="unit")

    @staticmethod
    def running(folder: str, pid: int | admission_records.PidNotRecorded) -> admission_records.RunningStep:
        return admission_records.RunningStep("", "fixture", "nextest", folder, 0,
                                             admission_records.MeasuredMemory(0), pid=pid)

    def queue_fixture(self) -> Path:
        """Give a private build root and build log to the checks of one test."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **private_copy_config(root).environment, "HOME": str(root / "home"), "BUILDLOG_DIR": str(root / "buildlog"),
            "WORKTREES_STATE_DIR": str(root / "worktree-state"),
        })))
        return root

    def test_a_queued_step_keeps_its_output_and_the_folders_around_it(self) -> None:
        root = self.queue_fixture()
        build = build_folders.build_root().resolve()
        source, worktree = root / "source", root / "worktrees/hana/assembly/f022before"
        output, copy = build / "hana/assembly/f022before", build / "hana/inspectors/1"
        source.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(source)], check=True, timeout=30)
        _ = commit_repository(source, "Create the source", allow_empty=True)
        for checkout in (worktree, copy):
            _ = subprocess.run(["git", "-C", str(source), "worktree", "add", "-q", "--detach", str(checkout)],
                               check=True, timeout=30)
        for folder in (output / "debug", copy / "target/debug", copy / "crates/part"):
            folder.mkdir(parents=True)
        (worktree / "target").symlink_to(output, target_is_directory=True)
        unrelated = build / "hana/inspectors/2", build / "hana/other", root / "worktrees/hana/assembly/other"
        for layout, checkout, built in (("worktree", worktree, output), ("numbered copy", copy, copy),
                                        ("folder in a numbered copy", copy / "crates/part", copy)):
            place = str(checkout)
            for name, steps in (
                ("waiting step pid 4242", finished_output.queued_step_outputs((self.waiting(place),), ())),
                ("running step pid 4343", finished_output.queued_step_outputs((), (self.running(place, 4343),))),
                ("running step with no recorded pid", finished_output.queued_step_outputs(
                    (), (self.running("builds.slice", 1), self.running(place, admission_records.PidNotRecorded())))),
            ):
                for folder in (built, built / "debug", built / "target", built.parent):
                    with self.subTest(layout=layout, name=name, folder=folder):
                        self.assertEqual(finished_output.queued_step_use(folder, steps), f"{name} builds {place} in {built}")
                for folder in unrelated:
                    with self.subTest(layout=layout, name=name, unrelated=folder):
                        self.assertEqual(finished_output.queued_step_use(folder, steps), "")
        with self.subTest("a step above the build folders uses none of them"):
            steps = finished_output.queued_step_outputs((self.waiting(str(build)), self.waiting(str(build / "hana"))), ())
            self.assertEqual(finished_output.queued_step_use(copy, steps), "")
        with self.subTest("a slice name is not a checkout"):
            self.assertEqual(finished_output.queued_step_outputs((), (self.running("builds.slice", 1),)), ())

    def test_an_unread_queue_view_keeps_the_folder(self) -> None:
        unread = finished_output.QueuedStepsUnread("the build queue view is unreadable: fixture")
        self.assertEqual(finished_output.queued_step_use(Path("/fixture"), (unread,)), unread.reason)

    def test_only_a_fresh_published_view_tells_which_steps_are_queued(self) -> None:
        log = self.queue_fixture() / "buildlog"
        output = Path("/fixture/output")
        steps = (finished_output.QueuedStepOutputs("waiting step pid 4242", "/fixture/one", (output,)),
                 finished_output.QueuedStepOutputs("running step pid 4343", "/fixture/two", (output,)))
        old = finished_output.QueuedStepsUnread("the build queue view is too old")
        self.assertEqual(finished_output.queued_outputs(),
                         (finished_output.QueuedStepsUnread("the build queue publishes no view"),))
        with mock.patch.object(finished_output, "recorded_output_names", return_value=(output,)) as reads:
            for views in (1, 2):
                publish_queue_view(log, waiting=(self.waiting("/fixture/one"),), running=(self.running("/fixture/two", 4343),))
                for _ in range(2):
                    self.assertEqual(finished_output.queued_outputs(), steps)
                self.assertEqual(reads.call_count, views * len(steps), "each view reads the outputs one time")
        later = time.time() + 2 * FRESH_SECONDS
        with self.subTest("the same view becomes old"), mock.patch.object(time, "time", return_value=later):
            self.assertEqual(finished_output.queued_outputs(), (old,))

    def test_the_folder_use_check_names_the_queued_step(self) -> None:
        guard = cast(removal_guard.RemovalGuard, object())
        with mock.patch.object(finished_output, "queued_step_use", return_value="waiting step pid 4242 builds x"):
            reason = finished_output.form_folder_use(Path("/fixture/output"), guard, platform="linux",
                                                     check_hold=lambda _: False, read_queued=lambda: ())
        self.assertEqual(reason, "waiting step pid 4242 builds x")


class HandCheckTests(unittest.TestCase):
    """Item 2795: sweep.py hand-check runs the sweep's checks before a removal by hand."""

    def test_an_output_whose_worktree_exists_stays(self) -> None:
        guard = mock.Mock(root=Path("/build"))
        form = build_folders.WorktreeOutput("hana", "assembly", "f022before")
        with (mock.patch.object(removal_guard, "read", return_value=guard),
              mock.patch.object(build_folders, "parse_resolved_form", return_value=form),
              mock.patch.object(build_folders, "worktree_removed", return_value=False)):
            reason = finished_output.hand_removal_use(Path("/build/hana/assembly/f022before"))
        self.assertEqual(reason, "the worktree still exists, so its next phase builds here")

    def test_the_command_prints_the_reason_and_exits_1(self) -> None:
        printed = io.StringIO()
        with (mock.patch.object(finished_output, "hand_removal_use", return_value="waiting step pid 1 builds x"),
              mock.patch.object(os.path, "realpath", side_effect=str), redirect_stdout(printed)):
            status = sweep.main(["hand-check", "/build/hana/assembly/f022before"])
        self.assertEqual(status, 1)
        self.assertEqual(printed.getvalue(), "keep /build/hana/assembly/f022before: waiting step pid 1 builds x\n")

    def test_the_command_lets_a_free_path_go(self) -> None:
        printed = io.StringIO()
        with (mock.patch.object(finished_output, "hand_removal_use", return_value=""),
              mock.patch.object(os.path, "realpath", side_effect=str), redirect_stdout(printed)):
            status = sweep.main(["hand-check", "/build/hana/assembly/f022before"])
        self.assertEqual(status, 0)
        self.assertIn("may remove", printed.getvalue())

    def test_a_relative_path_is_refused(self) -> None:
        with redirect_stderr(io.StringIO()):
            self.assertEqual(sweep.main(["hand-check", "build/hana"]), 2)

    def test_a_kept_target_lists_its_leftover_parts(self) -> None:
        part = target_leftovers.Leftover(Path("/build/hana/x/y/debug/deps"), target_leftovers.Kind.OLD_LAYOUT, 2 * GIB)
        printed = io.StringIO()
        with (mock.patch.object(finished_output, "hand_removal_use", return_value="the worktree still exists"),
              mock.patch.object(target_leftovers, "leftovers", return_value=(part,)),
              mock.patch.object(os.path, "realpath", side_effect=str), redirect_stdout(printed)):
            status = sweep.main(["hand-check", "/build/hana/x/y"])
        self.assertEqual(status, 1)
        self.assertIn(f"part /build/hana/x/y/debug/deps: {part.kind.value}, 2.0 GiB\n", printed.getvalue())

    def test_a_listed_part_of_a_live_worktree_may_go(self) -> None:
        path = Path("/build/hana/x/y/debug/deps")
        part = target_leftovers.Leftover(path, target_leftovers.Kind.OLD_LAYOUT, GIB)
        printed = io.StringIO()
        with (mock.patch.object(finished_output, "output_folder_use", return_value=""),
              mock.patch.object(target_leftovers, "typed_leftover", return_value=part),
              mock.patch.object(os.path, "realpath", side_effect=str), redirect_stdout(printed)):
            status = sweep.main(["hand-check", str(path)])
        self.assertEqual(status, 0)
        self.assertTrue(printed.getvalue().startswith(f"may remove {path}: kind 1"))

    def test_a_part_in_a_busy_folder_stays(self) -> None:
        printed = io.StringIO()
        with (mock.patch.object(finished_output, "output_folder_use", return_value="pid 7 works in /build/hana/x/y"),
              mock.patch.object(os.path, "realpath", side_effect=str), redirect_stdout(printed)):
            status = sweep.main(["hand-check", "/build/hana/x/y/debug/.fingerprint"])
        self.assertEqual(status, 1)
        self.assertEqual(printed.getvalue(),
                         "keep /build/hana/x/y/debug/.fingerprint: pid 7 works in /build/hana/x/y\n")


if __name__ == "__main__":
    _ = unittest.main()
