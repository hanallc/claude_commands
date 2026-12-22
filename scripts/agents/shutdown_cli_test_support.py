"""Shared fixtures for shutdown cli."""
from __future__ import annotations
from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process
import io
import json
import math
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from functools import cached_property
from pathlib import Path
from typing import ClassVar, cast, override
from unittest import mock
from scripts.lib.state_home_test_support import isolate_state_home
from scripts.copies import remote_copy_records
from scripts.copies import copies
from scripts.copies import remote_test_support
from scripts.copies.workspace_test_support import registered_workspace
from scripts.copies.copies_test_support import activate_fixture_receive, publish_mirror
from scripts.herdr import pane_reader, herdr, worker_panes
from scripts.herdr.herdr import HerdrPlace
from scripts.herdr import test_worker_panes
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.lib import folder_publication
from scripts.lib import (
    atomic_file, build_folder_lock, build_folders, build_copies_test_support, conf, conf_fixture,
)
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib.conf import UseConfiguredValue
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.helper_tree_test_support import copy_helpers
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.message import roster, session_records, sessions
from scripts.message.sessions import SessionRecord
from scripts.production import unit_lookup, unit_move, staff, staff_test_support, unit_config, production_doc, rename_unit_test_support
from scripts.production.cli_fixture import ImmutableGitSeed
from scripts.production.production_doc import Production, read_production
from scripts.production.staff import StaffId
from scripts.production.staff_test_support import (
    foreign_hostname, fixture_member, SharedStaffOwner, StaffTestCase, fixture_runtime_id,
)
from scripts.agents import shutdown, remote, stop_resume, pane_record as staff_pane_record, pane_record
from scripts.worktree import worktree_links, worktrees


DIRECTOR = "11111111-1111-1111-1111-111111111111"


RUN_COMMAND = shutdown.retirement_run


SEAT = "22222222-2222-2222-2222-222222222222"


SHUTDOWN_FIXTURE_SETTINGS = {
    "accounts": "trust.folders=\n",
    "staff": """\
# range: 0.001..
operation_lock_seconds=30
# range: 0.001..
remote_seconds=20
producer_workspace=producers
producer_folder_root=~/rust/hanadocs
""",
    "shutdown": """\
# whole: 1..300
stop_grace_seconds=2
# whole: 1..300
kill_grace_seconds=5
# range: 5e-324..
start_seconds=20
# range: 5e-324..
opening_prompt_seconds=90
# range: 5e-324..
stay_seconds=10
# range: 0..300
own_pane_shell_seconds=30
# whole: 1..64
worker.stop_attempts=2
# range: 0..3600
resume_check_seconds=180
# range: 5e-324..300
resume_check_interval_seconds=5
""",
    "production": """\
# range: 5e-324..
retire_poll_seconds=0.2
# range: 5e-324..
retire_term_wait_seconds=10
# range: 5e-324..
retire_command_timeout_seconds=900
# whole: 1..
worker.history_bytes=65536
# range: 5e-324..
rename_live_wait_seconds=180
# range: 5e-324..
rename_run_stop_wait_seconds=120
# range: 5e-324..
rename_poll_seconds=1
# range: 5e-324..
rename_command_timeout_seconds=900
# whole: 1..
unit_port_first=15720
# whole: 1..
unit_port_last=15789
# whole: 1..
smoke_port=15790
# whole: 1..
mac_run_port=15710
""",
    "direct": """\
# range: 0.1..0.9
worker_split_ratio=0.667
worker_first_turn_text=Reply with ready. Do not use tools.
# range: 1..600
worker_first_turn_seconds=120
# range: 1..1800
worker_compact_seconds=300
# range: 0.01..600
worker_publish_lock_seconds=15
# range: 1..600
pane_agent_start_seconds=90
# whole: 1..
unit_compact_above_tokens=200000
""",
    "build_folders": """\
# whole: 1..
names.suffix_length=8
# whole: 1..64
names.repository_key_length=8
names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_
roots.system=/tmp
roots.temporary=${TMPDIR}/builds
roots.session=~/session
roots.workspace=~/worktrees
roots.scratch=~/scratch
roots.copies=~/copies
roots.build=~/build
# whole: 1..
folders.unused_days=2
# one of: report, enforce
folders.check=report
patterns.temporary={repository}/{owner}-{purpose}-{suffix}
patterns.tool={purpose}{suffix}
patterns.legacy-unique={purpose}{suffix}
patterns.legacy-stable={purpose}
patterns.editable={repository}-{owner}/{purpose}
patterns.named={showrunner}-{unit}/{work}-{purpose}
patterns.gate={purpose}-{suffix}
patterns.scratch={purpose}-{suffix}
patterns.target={purpose}
# range: 0.001..1
locks.probe_retry_seconds=0.005
# range: 0.001..60
locks.probe_wait_seconds=0.001
# whole: 0..1
seed.enabled=0
# whole: 1..
seed.max_gib=24
# whole: 0..
seed.min_free_gib=350
prefixes.copies-index=copies-index-
""",
    "copies": """\
remote_registry=~/remote-mirrors
# range: 0.001..
wait_seconds=0.01
# range: 5e-324..
git_timeout_seconds=10
# range: 5e-324..
guard_timeout_seconds=10
# whole: 1..
guard_choice_limit=32
owner.verify=verify
""",
    "machines": """\
aliases=natedev mac
# one of: linux, darwin
natedev.platform=linux
natedev.hosts=natedev
# one of: linux, darwin
mac.platform=darwin
mac.hosts=Nates-MacBook-Pro-2023
# range: 1..60
peer.connect_seconds=5
# range: 0..600
peer.not_reached_seconds=60
""",
    "scratch": """\
holds_file=~/.local/state/scratch/holds.json
# whole: 1..
default_life_seconds=86400
# whole: 1..
repo_depth=3
# whole: 1..
suffix_length=6
repo_skip=target node_modules .git
# whole: 1..
record_lock_attempts=3
# whole: 1..
removal_remote_timeout_seconds=30
""",
    "codex_daemon": """\
# range: 0.001..
timeout_seconds=5.0
# range: 0.001..
queue_timeout_seconds=30
agents_slice=app-agents.slice
""",
    "postmaster": """\
# range: 0.001..
wait_seconds=3.0
# range: 0.001..
claim_grace_seconds=15.0
# range: 0.001..
heartbeat_max_age_seconds=2.0
# range: 0.001..
poll_seconds=0.05
""",
    "send": """\
# range: 0.001..
waits_review_seconds=30
# range: 0.001..
delivery_timeout=40
# range: 0.001..
kill_grace=10
# range: 0.001..
user_cancel_timeout=30
# range: 0.001..
check_timeout=20
# range: 0.001..
caller_margin_seconds=15
# range: 0.001..
remote_transport_seconds=30
""",
    "build_steps": """\
names.test-affected=test affected
names.gate=gate
names.integrate=integrate
names.test-all=test all
names.test-modules=test named
prose.gate=the gate
prose.build=release build
""",
    "showrunners": """\
# range: 0..100
threshold_percent=2
# range: 0..
repeat_minutes=30
# range: 0..
stall_minutes=5
""",
    "script_prompts": """\
# whole: 1..
max_records=4096
""",
    "change_review": """\
# text: nonempty path
lists_directory=RENAME_FIXTURE/change-review
# text: nonempty path
review_links_directory=RENAME_FIXTURE/review-links
""",
}


def write_shutdown_fixture_setting(path: Path, overrides: str = "") -> int:
    """Write private fixture settings and apply the requested values."""
    pinned = SHUTDOWN_FIXTURE_SETTINGS.get(path.stem, "")
    defaults = conf_fixture.config_lines(path.name, "", overrides=pinned, settings=conf.settings, decimal=conf.decimal)
    existing = path.read_text() if path.exists() else ""
    lines = conf_fixture.config_lines(path.name, "\n".join(defaults), existing, overrides, settings=conf.settings,
                                     decimal=conf.decimal, explicit=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.write_text("\n".join(lines) + "\n")


def shutdown_fixture_configuration(root: Path) -> dict[str, str]:
    """Supply fixed settings to the shared repository fixtures."""
    root.mkdir(parents=True, exist_ok=True)
    write_session_retries_fixture(root)
    registry = root / "models.conf"
    if not registry.exists():
        _ = write_registry(registry)
    for stem in SHUTDOWN_FIXTURE_SETTINGS:
        destination = root / f"{stem}.conf"
        if not destination.exists():
            overrides = ""
            if stem == "copies":
                overrides = f"remote_registry={root / 'remote-mirrors'}\n"
            elif stem == "change_review":
                overrides = SHUTDOWN_FIXTURE_SETTINGS[stem].replace("RENAME_FIXTURE", str(root))
            _ = write_shutdown_fixture_setting(destination, overrides)
    return {"CONF_DIR": str(root)}


def retirement_copies_environment(root: Path) -> dict[str, str]:
    private = build_copies_test_support.private_copy_config(root, configuration=root)
    # The retirement fixture already selects the staff file and its operation lock.
    environment = {key: value for key, value in private.environment.items() if key != "STAFF_FILE"}
    return {**environment, "HOME": str(root), "SCRATCH_COPIES_ROOT": str(root / "copies")}


def copy_shutdown_fixture_setting(_source: Path, destination: Path) -> Path:
    _ = write_shutdown_fixture_setting(destination)
    return destination


def copy_shutdown_remote_helpers(root: Path, *paths: str) -> Path:
    config = "config/build_folders.conf"
    installed = copy_helpers(root, *(path for path in paths if path != config))
    if config in paths:
        _ = write_shutdown_fixture_setting(installed / config)
    return installed


def fixture_git_environment() -> dict[str, str]:
    """Use private Git settings and ignore the caller's Git repository."""
    return {
        **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TEMPLATE_DIR": "",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "maintenance.auto",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "commit.gpgsign",
        "GIT_CONFIG_VALUE_1": "false",
    }


def setUpModule() -> None:
    unittest.enterModuleContext(foreign_hostname())
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/New_York"}))
    isolate_state_home()
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory(prefix="shutdown-config-")))
    environment = {**fixture_git_environment(), **shutdown_fixture_configuration(root)}
    ShutdownStaffFixture.owner_server = SharedStaffOwner(root)
    unittest.addModuleCleanup(ShutdownStaffFixture.owner_server.close)
    unittest.enterModuleContext(mock.patch.dict(os.environ, environment, clear=True))
    _ = unittest.enterModuleContext(mock.patch.object(staff_test_support, "config_environment", shutdown_fixture_configuration))
    _ = unittest.enterModuleContext(mock.patch.object(staff_test_support, "write_config_fixture", write_shutdown_fixture_setting))
    _ = unittest.enterModuleContext(mock.patch.object(build_copies_test_support, "config_environment", shutdown_fixture_configuration))
    _ = unittest.enterModuleContext(mock.patch.object(build_copies_test_support, "write_config_fixture", write_shutdown_fixture_setting))
    _ = unittest.enterModuleContext(mock.patch.object(rename_unit_test_support, "config_environment", shutdown_fixture_configuration))
    _ = unittest.enterModuleContext(mock.patch.object(rename_unit_test_support, "copy_config_file_fixture", copy_shutdown_fixture_setting))
    _ = unittest.enterModuleContext(mock.patch.object(remote_test_support, "copies_environment", retirement_copies_environment))
    _ = unittest.enterModuleContext(mock.patch.object(remote_test_support, "copy_helpers", copy_shutdown_remote_helpers))
    _ = unittest.enterModuleContext(mock.patch.object(PaneWorld, "setup", setup_pinned_panes))


def git(where: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(where), *arguments], check=True, capture_output=True,
                          text=True, env=fixture_git_environment()).stdout.strip()


def session(session_id: str, name: str, pid: int) -> SessionRecord:
    return SessionRecord(pid=pid, sessionId=session_id, name=name, messagingSocketPath="/nonexistent.sock",
                         updatedAt=0, tmux="", formerNames=[])


SETUP_PANES = PaneWorld.setup


def setup_pinned_panes(world: PaneWorld, test: StaffTestCase) -> None:
    with mock.patch.object(test_worker_panes, "write_config_fixture", write_shutdown_fixture_setting):
        SETUP_PANES(world, test)


class ShutdownFixture(unittest.TestCase):
    root: Path = Path()

    @cached_property
    def nested_cleanups(self) -> ExitStack:
        return ExitStack()

    @override
    def addCleanup[**P](self, function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> None:
        # unittest discards cleanup errors when a nested fixture has no test result.
        if getattr(self, "_outcome", None) is None:
            _ = self.nested_cleanups.callback(function, *args, **kwargs)
        else:
            super().addCleanup(function, *args, **kwargs)

    @override
    def doCleanups(self) -> None:
        super().doCleanups()
        try:
            self.nested_cleanups.close()
        except Exception as error:
            error.add_note(f"Failed to clean up fixture at {self.root}")
            raise


class ShutdownStaffFixture(ShutdownFixture, StaffTestCase):
    owner_server: ClassVar[SharedStaffOwner]

    @cached_property
    @override
    def shared_owner(self) -> SharedStaffOwner:
        return self.owner_server


class ShutdownRepositoryFixture(ShutdownFixture):
    root: Path = Path()
    available_roots: ClassVar[list[Path]] = []
    checkout: Path = Path()
    worktree: Path = Path()
    doc: Path = Path()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        folder = cls.enterClassContext(tempfile.TemporaryDirectory(prefix="shutdown-repository-"))
        cls.available_roots = []
        cls.addClassCleanup(cls.available_roots.clear)
        for name in ("nested", "case"):
            root = Path(folder).resolve() / name
            root.mkdir()
            builder = cls()
            builder.root = root
            with mock.patch.dict(os.environ, {"HOME": str(root)}):
                builder.build_repository()
            _ = root.rename(root.with_suffix(".snapshot"))
            cls.available_roots.append(root)

    def bind_repository(self) -> None:
        self.checkout = self.root / "checkout"
        self.worktree = self.root / "alpha-wt"
        self.doc = self.checkout / "alpha-production.md"

    def release_repository(self, root: Path) -> None:
        shutil.rmtree(root)
        type(self).available_roots.append(root)

    def restore_repository(self) -> None:
        cls = type(self)
        if cls.available_roots:
            self.root = cls.available_roots.pop()
            self.addCleanup(self.release_repository, self.root)
            _ = shutil.copytree(self.root.with_suffix(".snapshot"), self.root)
            self.bind_repository()
        else:
            # Give each additional fixture a private repository.
            self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
                self.build_repository()

    def build_repository(self) -> None:
        raise NotImplementedError


class RetireUnitFixture(ShutdownRepositoryFixture):
    remote_protection_document: Path | None = None

    @cached_property
    def pane_world(self) -> PaneWorld:
        return PaneWorld()
    staff: StaffTestCase = StaffTestCase()
    root: Path = Path()
    checkout: Path = Path()
    worktree: Path = Path()
    doc: Path = Path()
    run_folder: Path = Path()
    calls: list[list[str]] = []
    claude: list[SessionRecord] = []
    marked: unit_lookup.LabeledSession | None = None
    config: Path = Path()
    unit_staff_id: StaffId = StaffId("")

    def limits(self, *, poll: str = "0.2", wait: str = "10", command: str = "900") -> Path:
        path = self.root / "production.conf"
        _ = path.write_text(f"# range: 5e-324..\nretire_poll_seconds={poll}\n# range: 5e-324..\nretire_term_wait_seconds={wait}\n"
                            + f"# range: 5e-324..\nretire_command_timeout_seconds={command}\n"
                            + "# whole: 40..\nunits_table_columns=170\n"
                            + "# whole: 40..\nunits_table_floor_columns=120\n"
                            + "# whole: 1..4\nunits_table_cell_lines=4\n"
                            + "# whole: 2..\nunits_table_break_columns=30\n")
        return path

    def assert_slot_held(self, path: Path) -> None:
        """Read the lock after the fixture acquires its lease."""
        with mock.patch.object(folder_publication, "probe_timing",
                               return_value=build_folder_lock.ProbeTiming(0, 0.001)):
            self.assertEqual(build_folders.build_folder_state(path), "held")

    def park_without_worktree(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), self.worktree,
            staff.ParkedBranch("alpha-branch")), expected=row.worktree)

    def save_active_retirement_without_checkout(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        journal = shutdown.retirement_journal(row)
        journal.parent.mkdir(parents=True)
        write_text_atomic(journal, json.dumps({
            "session": row.current_session, "worktree": str(self.worktree), "checkout": str(self.checkout),
            "branch": "alpha-branch", "pane_id": "", "pane_session": "",
        }))

    def save_retirement_before_staff_write(self, row: staff.StaffRow, *, pane_only: bool = False) -> str:
        record = staff.snapshot()
        parent = record.parent_of(row)
        assert parent is not None
        unit = shutdown.retirement_find_unit(parent.name, row.id, record=record)
        token = "0123456789abcdef" * 2
        shutdown.save_retirement_completion(unit, {
            "session": row.current_session, "worktree": str(unit.worktree),
            "checkout": str(unit.worktree.parent if pane_only else unit.production.checkout),
            "branch": "" if pane_only else unit.branch,
            "pane_id": "", "pane_session": "", "pane_terminal": "",
            "cleanup_token": token, "merge_branch": unit.production.merge_branch,
            "parent": parent.to_json(), "workers": [worker.to_json() for worker in record.find(kind="worker", parent=row.id)],
            **({"pane_only": True} if pane_only else {}),
        })
        return token

    def legacy_retirement_facts(self, row: staff.StaffRow, *, pane: bool = False) -> dict[str, str]:
        return {
            "session": row.current_session, "worktree": str(self.worktree),
            "pane_session": "alpha" if pane else "", "pane_id": "w1:p1" if pane else "",
            "pane_terminal": "terminal-w1:p1" if pane else "",
            "checkout": str(self.checkout / ".git"), "branch": "alpha-branch",
            "config": "", "date": "2026-11-28", "merge_branch": "main",
        }
    RETIRED_JOURNAL_CASES: ClassVar[dict[str, dict[str, object]]] = {
        "only the shell PID is saved": {"shell_pid": 4101},
        "only the shell start is saved": {"shell_start": "100"},
        "only the cleanup token is saved": {"cleanup_token": "0123456789abcdef" * 2},
        "only the completed row is saved": {"completed_row": {}},
        "only the qualified name is saved": {"qualified_name": "alpha/alpha"},
        "only the parent is saved": {"parent": {}},
        "only the workers are saved": {"workers": []},
        "only the pane-only flag is saved": {"pane_only": True},
        "only the checkout completion flag is saved": {"checkout_cleanup_complete": True},
        "only the cleanup completion flag is saved": {"cleanup_complete": True},
        "only the reason to keep work is saved": {"kept_work": "work remains"},
        "only the shared fields are saved": {},
        "a complete old journal has an unknown field": {"unexpected": "saved"},
        "a complete journal from the old writer": {},
    }

    def check_retired_record_journal(self, row: staff.StaffRow, journal: Path, scenario: str) -> None:
        assert isinstance(row.worktree, staff.PresentWorktree)
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        row = staff.set_worktree(row.id, staff.RemovedWorktree(row.worktree.machine, self.worktree,
            staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        self.pane_world.add(row, "w1:p1", live=False, terminal="replacement")
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        saved_pane = self.pane_world.locations["w1:p1"].copy()
        saved_launch = pane_record.read("alpha").get("w1:p1")
        complete = scenario == "a complete journal from the old writer"
        facts: dict[str, object] = {**self.legacy_retirement_facts(row, pane=True)}
        if not complete and scenario != "a complete old journal has an unknown field":
            del facts["config"], facts["date"]
        facts.update(self.RETIRED_JOURNAL_CASES[scenario])
        journal.parent.mkdir(parents=True)
        original = json.dumps(facts) + "\n"
        write_text_atomic(journal, original)

        code, output = self.retire()

        if complete:
            self.assertEqual(code, 0, output)
            self.assertIn("retired record removed", output)
            self.assertIsNone(staff.by_id(row.id))
            self.assertFalse(journal.exists())
        else:
            self.assertEqual(staff.by_id(row.id), row, output)
            self.assertEqual(journal.read_bytes(), original.encode())
            self.assertEqual(code, 1, output)
            self.assertIn("invalid retirement journal", output)
        self.assertEqual(self.pane_world.locations["w1:p1"], saved_pane)
        self.assertEqual(pane_record.read("alpha").get("w1:p1"), saved_launch)

    def retire_with_slow_final_check(self, tip: str, scenario: str) -> tuple[int, str]:
        _ = self.staff.staff_config(lock_seconds=2)
        remove = staff.remove_retired_unit
        run = subprocess.run
        read_origin = shutdown.retired_origin_tip_at
        read_peer = shutdown.run_remote
        writers: list[subprocess.Popen[str]] = []
        writer_id = fixture_runtime_id("other-staff-writer")
        local_origin = scenario.startswith("local")
        remote_origin = scenario.startswith("remote")
        match scenario:
            case "peer checkout timeout keeps the rows":
                peer_command = "_retired-checkout-absent"
            case _:
                peer_command = "_retired-origin-tip"
        peer_limits: dict[str, float] = {}

        def slow_reply(argv: list[str], *, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
            started = time.monotonic()
            self.assertEqual(writers, [])
            with self.staff.lock_notice(self.staff.staff_file.with_name("operation.lock")) as listener:
                writer = self.staff.start_script(Path(staff.__file__), "ensure", "showrunner",
                                                 "--name=other-writer", f"--runtime-id={writer_id}")
                writers.append(writer)
                self.staff.assert_operation_blocks(writer, listener)
            _ = run([sys.executable, "-c", "import time; time.sleep(3)"],
                    timeout=timeout - (time.monotonic() - started), check=True)
            if local_origin:
                output = f"{tip}\trefs/heads/alpha-branch\n"
            else:
                output = "rc=0\n" if scenario.startswith("peer") else f"{json.dumps(tip)}\nrc=0\n"
            return subprocess.CompletedProcess(argv, 0, output, "")

        def slow_origin(checkout: Path, branch: str) -> str | staff.OriginBranchAbsent:
            with (mock.patch.object(subprocess, "run", side_effect=slow_reply),
                  mock.patch.object(shutdown, "retirement_run", new=RUN_COMMAND)):
                return read_origin(checkout, branch)

        def slow_peer(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                      propagate_timeout: bool = False) -> tuple[int, str]:
            if args[0] in ("_retired-checkout-absent", "_retired-origin-tip") and limit["kind"] == "time limit":
                peer_limits[args[0]] = limit["seconds"]
            if args[0] != peer_command:
                if args[0] == "_retired-checkout-absent":
                    time.sleep(0.1)
                return read_peer(args, stdin, limit)
            with mock.patch.object(subprocess, "run", side_effect=slow_reply):
                if propagate_timeout:
                    return remote.run_remote(args, stdin, limit, propagate_timeout=True)
                return remote.run_remote(args, stdin, limit)

        def remove_on_authority(row: staff.StaffRow, origin: staff.RetiredUnitOrigin) -> staff.RetiredUnitRemoval:
            if remote_origin:
                origin = replace(origin, machine="mac")
            return remove(row, origin)

        check = (mock.patch.object(shutdown, "retired_origin_tip_at", side_effect=slow_origin) if local_origin
                 else mock.patch.object(shutdown, "run_remote", side_effect=slow_peer))
        with check, mock.patch.object(staff, "remove_retired_unit", side_effect=remove_on_authority):
            code, output = self.retire()
        self.assertEqual(len(writers), 1, output)
        writer = writers[0]
        written, errors = writer.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(writer.returncode, 0, written + errors)
        self.assertIsNotNone(staff.by_current_session(writer_id))
        if remote_origin:
            self.assertLessEqual(peer_limits["_retired-origin-tip"], peer_limits["_retired-checkout-absent"] - 0.1)
        return code, output

    def retire_through_authority(self, tip: str, scenario: str) -> tuple[int, str]:
        remove = staff.remove_retired_unit
        short_timeout = scenario == "record removal uses a ten second staff timeout"

        def authority_reply(argv: list[str], request: str) -> subprocess.CompletedProcess[str]:
            with (mock.patch.object(staff, "is_owner", return_value=True),
                  mock.patch.object(staff, "remove_retired_unit", new=remove),
                  mock.patch.object(sys, "stdin", io.StringIO(request)),
                  mock.patch.object(staff, "require_stopped"),
                  mock.patch.object(shutdown, "retired_origin_tip_at", return_value=tip),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = staff.main(shlex.split(argv[-1])[2:])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), errors.getvalue())

        def request(argv: list[str], *, input: str, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[:4], ["ssh", "-o", "BatchMode=yes", "natedev"])
            self.assertEqual(timeout, 10.0 if short_timeout else 20.0)
            reply = authority_reply(argv, input)
            self.assertEqual(reply.returncode, 0, reply.stderr)
            match scenario:
                case "caller times out after record removal":
                    raise subprocess.TimeoutExpired(argv, timeout)
                case "caller loses SSH after record removal":
                    return subprocess.CompletedProcess(argv, 255, "", "Connection closed")
                case "caller receives invalid JSON after record removal":
                    return subprocess.CompletedProcess(argv, 0, "Incomplete reply", "")
                case "caller receives an invalid result after record removal":
                    return subprocess.CompletedProcess(argv, 0, "{}", "")
                case "retry reaches the authority after record removal":
                    with mock.patch.object(staff, "is_owner", return_value=True):
                        receipt = staff.authority_snapshot().retirement_cleanup.get(self.unit_staff_id)
                        if receipt is not None and not isinstance(receipt, str):
                            staff.finish_unit_retirement(self.unit_staff_id, receipt.token)
                    return authority_reply(argv, input)
                case _:
                    return reply

        def remove_through_authority(row: staff.StaffRow, origin: staff.RetiredUnitOrigin) -> staff.RetiredUnitRemoval:
            with (mock.patch.object(staff, "is_owner", return_value=False),
                  mock.patch.object(subprocess, "run", side_effect=request)):
                return remove(row, origin)

        if short_timeout:
            _ = self.staff.staff_config(lock_seconds=30, remote_seconds=10)
        tree = Path()
        copy_tip = ""
        if scenario.startswith("caller "):
            seed = ImmutableGitSeed.create(self.root / "copy-source", "main", "Fixture",
                                           "fixture@example.invalid", {"work.txt": "registered copy\n"})
            with registered_workspace(self.unit_staff_id, seed.checkout, "HEAD", name="lost-reply", branch="editor") as workspace:
                tree = workspace
                copy_tip = git(tree, "rev-parse", "HEAD")
        with mock.patch.object(staff, "remove_retired_unit", side_effect=remove_through_authority):
            code, output = self.retire()
        if not scenario.startswith("caller "):
            return code, output
        self.assertEqual(code, 1, output)
        self.assertIn(f"retired record removal result is not confirmed. Run agents retire {self.unit_staff_id} again.", output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertTrue(tree.is_dir(), output)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), copy_tip)
        self.assertIsInstance(staff.snapshot().retirement_cleanup.get(self.unit_staff_id), staff.RetiredUnitCopyCleanup)
        with mock.patch.object(shutdown, "run_remote", side_effect=self.remote_call):
            code, output = self.retire()
        self.assertIn(f"removed {tree}", output)
        self.assertFalse(tree.exists())
        return code, output

    @override
    def build_repository(self) -> None:
        origin = self.root / "origin.git"
        _ = git(self.root, "init", "-q", "--bare", "-b", "main", str(origin))
        self.checkout = self.root / "checkout"
        _ = git(self.root, "clone", "-q", str(origin), str(self.checkout))
        for setting in (("user.email", "test@example.invalid"), ("user.name", "test"), ("commit.gpgsign", "false")):
            _ = git(self.checkout, "config", *setting)
        _ = (self.checkout / "Cargo.toml").write_text("[workspace]\n")
        self.worktree = self.root / "alpha-wt"
        self.doc = self.checkout / "alpha-production.md"
        _ = self.doc.write_text(
            "# Production\n",
            encoding="utf-8")
        _ = git(self.checkout, "add", "-A")
        _ = git(self.checkout, "commit", "-q", "-m", "production")
        _ = git(self.checkout, "worktree", "add", "-q", "-b", "alpha-branch", str(self.worktree))
        (self.worktree / "docs/plans").mkdir(parents=True, exist_ok=True)
        _ = (self.worktree / "work.txt").write_text("done\n", encoding="utf-8")
        _ = git(self.worktree, "add", "work.txt")
        _ = git(self.worktree, "commit", "-q", "-m", "checkpoint(alpha): the work")
        _ = git(self.checkout, "push", "-q", "origin", "main", "alpha-branch")
        _ = git(self.checkout, "merge", "-q", "--no-ff", "-m", "Merge alpha", "alpha-branch")
        exclude = self.checkout / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        _ = exclude.write_text("/.unit.toml\n", encoding="utf-8")
        _ = (self.worktree / ".unit.toml").write_text(
            'plan = "docs/plans/alpha.md"\nport = 1\nresponsibilities = ["scripts"]\n', encoding="utf-8")

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fake_cargo_output_roots(children=True))
        self.staff = ShutdownStaffFixture()
        self.addCleanup(self.staff.doCleanups)
        self.staff.setUp()
        self.restore_repository()
        from scripts.production.staff_test_support import private_publication_peer

        _ = self.enterContext(private_publication_peer(self.root))
        config = shutdown_fixture_configuration(self.root)
        _ = self.limits()
        environment = retirement_copies_environment(self.root)
        self.enterContext(mock.patch.dict(os.environ, {**config, **environment, "CONF_DIR": str(self.root)}))
        runs = self.root / "runs"
        self.run_folder = runs / "run-1"
        self.run_folder.mkdir(parents=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"UNIT_RUN_DIR": str(self.run_folder)})))
        holds = self.root / "holds"
        holds.mkdir()
        _ = (holds / DIRECTOR).write_text("{}", encoding="utf-8")

        self.calls = []
        self.claude = [session(DIRECTOR, "alpha", 4101), session(SEAT, "alpha-seat", 4102)]
        _ = self.staff.record_production("alpha", self.doc)
        parent = fixture_member("showrunner", name="alpha")
        self.unit_staff_id = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=DIRECTOR,
                         worktree=staff.PresentWorktree(remote.local_machine(), self.worktree)).id
        member = fixture_member("worker", name="seat", parent=self.unit_staff_id, runtime_id=SEAT)
        atomic_file.write_text_atomic(self.run_folder / "progress_history_state.json",
                                     json.dumps({"owner_staff_id": str(self.unit_staff_id)}))
        self.pane_world.add(member, "w1:p2")
        self.pane_world.bind_process_root(self)
        production = read_production("alpha")

        def production_of(_production_name: str, *, record: staff.StaffSnapshot) -> Production:
            del record
            return production

        def nothing_inside(_worktree: Path) -> list[int]:
            return []

        def no_reservations(_worktree: Path) -> tuple[str, ...]:
            return ()

        def session_processes(session_id: str) -> sessions.SessionProcesses:
            return sessions.SessionProcesses(tuple(item["pid"] for item in self.claude if item["sessionId"] == session_id))

        def session_liveness(session_id: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            owner = next((item for item in self.claude if item["sessionId"] == session_id), None)
            if owner:
                return sessions.LiveSessionProcess(owner["pid"])
            marked = unit_lookup.labeled_session("alpha", "alpha")
            if marked and isinstance(marked.claude, unit_lookup.LiveClaude) and marked.claude.session_id == session_id:
                return sessions.LiveSessionProcess(marked.claude.pid)
            return sessions.SessionNotLive()

        self.enterContext(mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
                                                       "RETIRE_UNIT_RUN_ROOT": str(runs),
                                                       "BUILD_HOLD_DIR": str(holds)}))
        _ = self.enterContext(mock.patch.object(shutdown, "MAC_CLAIMS", self.root / "claims"))
        _ = self.enterContext(mock.patch.object(shutdown, "retirement_production_of", production_of))
        _ = self.enterContext(mock.patch.object(shutdown, "retirement_run", self.fake_run))
        _ = self.enterContext(mock.patch.object(shutdown, "read_peer_retirement_mirrors", side_effect=self.peer_mirror_call))
        _ = self.enterContext(mock.patch.object(stop_resume, "stop", self.stop_session))
        _ = self.enterContext(mock.patch.object(unit_move, "processes_inside", nothing_inside))
        _ = self.enterContext(mock.patch.object(shutdown, "retirement_reservations", no_reservations))
        _ = self.enterContext(mock.patch.object(sessions, "session_processes", session_processes))
        _ = self.enterContext(mock.patch.object(sessions, "session_liveness", session_liveness))
        self.marked = unit_lookup.LabeledSession(
            "alpha", unit_lookup.LiveClaude("alpha", DIRECTOR, "/nonexistent.sock", 4101), HerdrPlace("alpha", "w1:p1"))

        def labeled_session(_production_name: str, _name: str) -> unit_lookup.LabeledSession | None:
            return self.marked

        self.config = self.root / "config"
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(self.root / "panes")}))
        _ = self.enterContext(mock.patch.object(pane_record, "RECORD_DIR", self.root / "panes"))
        _ = self.enterContext(mock.patch.object(staff_pane_record, "RECORD_DIR", self.root / "panes"))
        pane_record.write("alpha", pane_record.launch("w1:p1", DIRECTOR, str(self.worktree),
            {"CLAUDE_CONFIG_DIR": str(self.config), ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "alpha"}, ["claude", "-n", "alpha"]))
        def process_info(*_arguments: str, deadline: float = math.inf) -> dict[str, object]:
            del deadline
            # Existing cases launch Claude with exec: it replaces the pane's shell.
            pid = self.marked.claude.pid if self.marked and isinstance(self.marked.claude, unit_lookup.LiveClaude) else 4101
            return {"process_info": {"shell_pid": pid}}

        _ = self.enterContext(mock.patch.object(unit_lookup, "labeled_session", labeled_session))
        _ = self.enterContext(mock.patch.object(pane_reader.HerdrReader, "result", side_effect=process_info))
        pane_patches = [
            cast(object, self.enterContext(mock.patch.object(worker_panes, "_client", return_value=self.pane_world))),
            cast(object, self.enterContext(mock.patch.object(herdr, "Herdr", return_value=self.pane_world))),
            cast(object, self.enterContext(mock.patch.object(pane_reader, "native_process", side_effect=self.pane_world.native_process))),
            cast(object, self.enterContext(mock.patch.object(herdr, "_startup_processes", side_effect=self.pane_world.descendants))),
        ]
        self.addCleanup(pane_patches.clear)
        _ = self.enterContext(mock.patch.object(sessions, "config_dirs", lambda: [self.config]))
        _ = self.enterContext(mock.patch.object(session_records, "config_dirs", lambda: [self.config]))
        self.transcript(self.worktree)

    def transcript(self, cwd: Path) -> None:
        folder = self.config / "projects" / worktree_links.project_folder(cwd)
        folder.mkdir(parents=True, exist_ok=True)
        _ = (folder / f"{DIRECTOR}.jsonl").write_text(json.dumps({"entrypoint": "cli", "cwd": str(cwd)}) + "\n")

    def fake_run(self, argv: list[str], cwd: Path | None = None, *,
                 settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> subprocess.CompletedProcess[str]:
        """Git runs for real; every other command is recorded and answered."""
        del settings
        if argv[0] == "git" or Path(argv[0]).name == "notifier.sh":
            return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        call = [Path(argv[1]).name, *argv[2:]] if argv[0] == sys.executable else argv
        self.calls.append(call)
        if call[:2] == ["build_hold.py", "release"]:
            self.assertEqual(Path(argv[1]), Path(shutdown.__file__).resolve().parents[1] / "build_hold/build_hold.py")
            (Path(os.environ["BUILD_HOLD_DIR"]) / call[call.index("--holder") + 1]).unlink(missing_ok=True)
        stdout = ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def stop_session(self, identity: str, *, deadline: float = math.inf) -> stop_resume.Stopped | stop_resume.NotRunning:
        del deadline
        self.calls.append(["stop_resume.stop", identity])
        owner = next((item for item in self.claude if item["sessionId"] == identity), None)
        self.claude = [item for item in self.claude if item["sessionId"] != identity]
        for pane, (pid, family, arguments) in tuple(self.pane_world.foreground.items()):
            del family, arguments
            if self.pane_world.processes[pid].identity.id == identity:
                del self.pane_world.foreground[pane]
        if self.marked and isinstance(self.marked.claude, unit_lookup.LiveClaude) and self.marked.claude.session_id == identity:
            self.marked = None
        return stop_resume.Stopped(identity, owner["pid"]) if owner else stop_resume.NotRunning(identity)

    def retire(self, *arguments: str, reference: str = "") -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = shutdown.main(["retire", reference or str(self.unit_staff_id), *arguments])
        return code, output.getvalue()

    def peer_mirror_call(self, identity: staff.StaffId) -> tuple[int, str]:
        self.assertEqual(identity, self.unit_staff_id)
        output = io.StringIO()
        with (mock.patch.object(remote_copy_records, "remote_registry", return_value=self.root / "peer-mirrors"),
              redirect_stdout(output)):
            code = shutdown.main(["_retire-check-mirrors", identity])
        return code, output.getvalue()

    def remote_call(self, args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                    propagate_timeout: bool = False) -> tuple[int, str]:
        del limit, propagate_timeout
        output = io.StringIO()
        receiver = "mac"
        if args[:1] == ["_retire-production"]:
            receiver = "natedev"
        elif args == ["_unit-local"]:
            payload = cast(dict[str, object], json.loads(stdin))
            rows = [staff.StaffRow.from_json(value) for value in cast(list[object], payload["rows"])]
            row = next(member for member in rows if member.id == payload["identity"])
            if not isinstance(row.worktree, staff.WorktreeUnfilled) and row.worktree.machine != "mac":
                receiver = "nates-macbook-pro.example.net"

        def read_protection(_host: remote.MachineAlias, *arguments: str) -> subprocess.CompletedProcess[str]:
            locations = [self.checkout]
            if self.remote_protection_document is not None:
                locations.append(self.remote_protection_document.parent)
            if (arguments[:2] == ("git", "-C") and arguments[3:] == ("symbolic-ref", "--quiet", "HEAD")
                    and Path(arguments[2]) in locations):
                return subprocess.run(arguments, check=False, capture_output=True, text=True,
                                      env=fixture_git_environment())
            action, path = arguments
            self.assertEqual(action, "cat")
            document = Path(path)
            self.assertIn(document, (self.doc, self.remote_protection_document))
            return subprocess.CompletedProcess(arguments, 0, document.read_text(encoding="utf-8"), "")

        with (mock.patch.object(sys, "stdin", io.StringIO(stdin)),
              mock.patch.object(shutdown, "local_machine", return_value=receiver),
              mock.patch.object(remote, "local_machine", return_value=receiver),
              mock.patch.object(production_doc, "_remote_protection_command", side_effect=read_protection),
              mock.patch.object(shutdown, "other_machine", return_value="natedev"),
              mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "remote-shutdown")}),
              redirect_stdout(output)):
            code = shutdown.main(args)
        return code, output.getvalue()

    def retirement_reset(self) -> Callable[[], None]:
        """Keep the private paths and open locks that the fixture uses."""
        roots = (self.root, self.staff.root, Path(self.pane_world.process_directory.name))

        def files() -> dict[Path, tuple[int, bytes | str]]:
            entries: dict[Path, tuple[int, bytes | str]] = {}
            for root in roots:
                for path in root.rglob("*"):
                    mode = path.lstat().st_mode
                    if stat.S_ISLNK(mode):
                        entries[path] = mode, os.readlink(path)
                    elif stat.S_ISDIR(mode):
                        entries[path] = mode, b""
                    else:
                        self.assertTrue(stat.S_ISREG(mode), path)
                        entries[path] = mode, path.read_bytes()
            return entries

        def pane_state() -> dict[str, object]:
            fields: dict[str, object] = vars(self.pane_world)
            return {name: value for name, value in fields.items()
                    if isinstance(value, (dict, set, list))}

        prepared = files()
        panes = deepcopy(pane_state())
        sessions_before = deepcopy(self.claude)
        marked = self.marked
        calls = deepcopy(self.calls)

        def restore() -> None:
            current = files()
            # Remove children first. Leave identical files in place, including the staff lock.
            for path in sorted(current, reverse=True):
                if current[path] != prepared.get(path):
                    if stat.S_ISDIR(current[path][0]):
                        path.rmdir()
                    else:
                        path.unlink()
            for path, (mode, content) in sorted(prepared.items()):
                if current.get(path) == (mode, content):
                    continue
                if isinstance(content, str):
                    path.symlink_to(content)
                    continue
                if stat.S_ISDIR(mode):
                    path.mkdir()
                else:
                    _ = path.write_bytes(content)
                path.chmod(stat.S_IMODE(mode))
            vars(self.pane_world).update(deepcopy(panes))
            self.claude = deepcopy(sessions_before)
            self.marked = marked
            self.calls = deepcopy(calls)
            self.assertEqual(files(), prepared)
            self.assertEqual(pane_state(), panes)
            self.assertEqual((self.claude, self.marked, self.calls), (sessions_before, marked, calls))

        return restore

    def move_to_other_machine(self, machine: str = "mac") -> staff.StaffRow:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        row = staff.set_worktree(row.id, staff.PresentWorktree(machine, self.worktree), expected=row.worktree)
        _ = self.enterContext(mock.patch.object(shutdown, "run_remote", side_effect=self.remote_call))
        _ = self.enterContext(mock.patch.object(roster, "peer_snapshot", return_value=roster.Roster([], [])))
        return row

    def stops(self) -> list[list[str]]:
        return self.calls.copy()

    def unit_worktree(self) -> staff.PresentWorktree | staff.RemovedWorktree | staff.WorktreeUnfilled:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        return row.worktree

    def check_copy_receipt_write_failure(self, *, replaced: bool) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        with registered_workspace(row.id, self.checkout, "HEAD", name="editor", branch="editor") as tree:
            pass
        original_replace = os.replace
        original_sync = atomic_file.sync_folder
        failed = False

        def replace_record(source: str | Path, destination: str | Path) -> None:
            if Path(destination) == self.staff.staff_file:
                raise OSError("fixture replace failed")
            original_replace(source, destination)

        def sync_receipt(directory: Path) -> None:
            nonlocal failed
            if directory == self.staff.staff_file.parent and not failed and staff.by_id(row.id) is None:
                failed = True
                raise OSError("fixture staff folder sync failed")
            original_sync(directory)

        failure = (mock.patch.object(atomic_file, "sync_folder", sync_receipt) if replaced
                   else mock.patch.object(os, "replace", replace_record))
        with failure:
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("fixture staff folder sync failed" if replaced else "fixture replace failed", output)
        self.assertNotIn(f"removed {tree}", output)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), git(self.checkout, "rev-parse", "HEAD"))
        record = staff.authority_snapshot()
        self.assertEqual(record.by_id(row.id), None if replaced else row)
        if replaced:
            self.assertIsInstance(record.retirement_cleanup.get(row.id), staff.RetiredUnitCopyCleanup)
        else:
            self.assertNotIn(row.id, record.retirement_cleanup)
        self.assertFalse(shutdown.retirement_journal(row).exists())
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(f"removed {tree}", output)
        self.assertFalse(tree.exists())
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)

    def check_remote_cleanup_retry(self, failure: str) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        self.pane_world.add(row, "w1:p1", live=False)
        def fail_session_read() -> herdr.Herdr:
            self.assertIsNone(staff.authority_snapshot().by_id(row.id))
            raise PermissionError("fixture pane session read failed")

        if failure == "pane session read":
            patch = mock.patch.object(worker_panes, "_client", side_effect=fail_session_read)
            reason = "Cleanup is incomplete: fixture pane session read failed."
        elif failure == "parked configuration removal":
            patch = mock.patch.object(unit_config, "discard_parked",
                                      side_effect=PermissionError("fixture parked configuration removal failed"))
            reason = "Cleanup is incomplete: fixture parked configuration removal failed."
        else:
            patch = mock.patch.object(self.pane_world, "close_retained_pane", return_value=False)
            reason = "Pane cleanup is unconfirmed: alpha:w1:p1."
        with patch:
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(self.worktree.exists(), failure == "pane session read")
        self.assertEqual(output.splitlines(), [
            f"{reason} Cleanup journal retained. Run agents retire {row.id} again.",
        ])
        self.assertTrue(journal.exists())
        self.assertNotIn('"cleanup_complete": true', journal.read_text())
        self.assertTrue(shutdown.retirement_journal(row).exists())
        self.assertIn(row.id, staff.authority_snapshot().retirement_cleanup)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)

    def orphan_child(self, session_id: str) -> ManagedProcess[bytes]:
        code = "import os, sys\nos.write(1, b'R')\nsys.stdin.read()"
        child = self.enterContext(launch_process([sys.executable, "-c", code],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=self.worktree,
                                 env={**os.environ, "CLAUDE_CODE_SESSION_ID": session_id}))
        def cleanup() -> None:
            if child.stdin is not None:
                child.stdin.close()
            _ = child.wait(timeout=TEST_HANG_GUARD_SECS)
        self.addCleanup(cleanup)
        assert child.stdout is not None
        with child.stdout as ready:
            self.assertEqual(ready.read(1), b"R", "the orphan fixture did not start")
        return child

    def prepare_delayed_copy_cleanup(self) -> staff.StaffRow:
        self.park_without_worktree()
        row = self.move_to_other_machine()
        return staff.set_worktree(row.id, staff.RemovedWorktree("mac", self.worktree, staff.ParkedBranch("alpha-branch")),
                                  expected=row.worktree)

    def check_delayed_copy_cleanup(self, row: staff.StaffRow, *, new_receipt: bool) -> None:
        parent = staff.snapshot().parent_of(row)
        assert parent is not None
        base = git(self.checkout, "rev-parse", "main")
        worktrees.write_record(worktrees.new_record(self.worktree, "alpha-branch", self.checkout, base, "alpha", "main"))
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        with registered_workspace(row.id, self.checkout, "HEAD", name="peer-editor", branch="editor") as tree:
            pass
        delayed: list[list[str]] = []

        def lose_cleanup_request(args: list[str], stdin: str = "",
                                 limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                                 propagate_timeout: bool = False) -> tuple[int, str]:
            if args[0] == "_retired-copy-cleanup":
                delayed.append(args)
                return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_cleanup_request):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("cleanup pending", output)
        self.assertIn(f"Run agents retire {row.id} again.", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(tree.is_dir())
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())
        old_request, = delayed
        old_record = staff.authority_snapshot()
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(f"removed {tree}", output)
        replacement = fixture_member("unit", name="replacement", parent=parent.id, runtime_id=row.id,
                                     worktree=row.worktree)
        with registered_workspace(row.id, self.checkout, "HEAD", name="replacement", branch="editor") as new_tree:
            pass
        if new_receipt:
            with mock.patch.object(shutdown, "run_remote", side_effect=lose_cleanup_request):
                code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("cleanup pending", output)
            self.assertIsNone(staff.by_id(row.id))
        before = staff.snapshot()
        code, output = self.remote_call(old_request)
        self.assertEqual(code, 0, output)
        self.assertNotIn(f"removed {new_tree}", output)
        self.assertEqual(git(new_tree, "rev-parse", "HEAD"), git(self.checkout, "rev-parse", "HEAD"))
        self.assertEqual(staff.snapshot(), before)
        if new_receipt:
            with redirect_stdout(io.StringIO()) as output:
                code = shutdown.retirement_completion_for_reference(row.id, old_record)
            self.assertEqual(code, 0, output.getvalue())
            self.assertIn("superseded", output.getvalue())
            self.assertNotIn("copy cleanup complete", output.getvalue())
            self.assertEqual(staff.authority_snapshot(), before)
        if new_receipt:
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn(f"removed {new_tree}", output)
            self.assertFalse(new_tree.exists())
        else:
            self.assertEqual(staff.by_id(row.id), replacement)

    def prepare_mirror_receiver(self) -> None:
        _ = write_shutdown_fixture_setting(Path(os.environ["CONF_DIR"]) / "mac_test.conf", "mirror_root=~/mirrors\n")
        _ = activate_fixture_receive(self.root)

    def check_deferred_retired_mirror(self, *, dashless: bool, linux_receiver: bool) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        owner = row.id.replace("-", "") if dashless else row.id
        mirror = remote_copy_records.RemoteMirror(owner, copies.SelectedRepository("hana"), "linux-mirror" if linux_receiver else "mac",
                                     str(self.root / "mirrors/retired-unit"), "alpha-session")
        run = subprocess.run
        requests: list[list[str]] = []

        def unavailable(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "ssh" and "mirror-remove" in command[-1]:
                requests.append(command)
                return subprocess.CompletedProcess(command, 255, "", "ssh: connect to host mac: timed out")
            return cast(Callable[..., subprocess.CompletedProcess[str]], run)(command, **kwargs)

        with remote_test_support.local_remote_transport(self.root):
            self.prepare_mirror_receiver()
            self.assertEqual(publish_mirror(mirror), 0)
            with mock.patch.object(subprocess, "run", unavailable):
                code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("cleanup pending", output)
            self.assertIn("mirror removal is deferred", output)
            self.assertIsNone(staff.by_id(row.id))
            receipt = staff.snapshot().retirement_cleanup.get(row.id)
            assert isinstance(receipt, staff.RetiredUnitCopyCleanup)
            deferred_mirror = remote_copy_records.read_remote_mirror(remote_copy_records.remote_record_path(mirror))
            self.assertIs(deferred_mirror.removal, remote_copy_records.RemoteRemoval.DEFERRED)
            self.assertEqual(deferred_mirror.retirement, staff.RetiredCopyCleanupRequest(row.id, receipt.token, receipt.machine))
            command, = requests
            self.assertIn(receipt.token, command[-1])
            if linux_receiver:
                staff_file = os.environ["STAFF_FILE"]

                def receiver_ssh(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                    if args[:4] == ["ssh", "-o", "BatchMode=yes", "natedev"] and "staff.py show" in args[-1]:
                        with mock.patch.dict(os.environ, {"STAFF_FILE": staff_file}):
                            with redirect_stdout(io.StringIO()) as reply:
                                status = staff.main(["show", "--snapshot", "--gzip", "--json"])
                        return subprocess.CompletedProcess(args, status, reply.getvalue(), "")
                    return cast(Callable[..., subprocess.CompletedProcess[str]], run)(args, **kwargs)

                started = time.monotonic()
                with (mock.patch.dict(os.environ), mock.patch.object(remote, "local_machine", return_value="linux-mirror"),
                      mock.patch.object(subprocess, "run", side_effect=receiver_ssh), redirect_stderr(io.StringIO()) as errors):
                    del os.environ["STAFF_FILE"]
                    receiver_code = copies.main(["mirror-remove", "--path", mirror.path, "--owner", owner, "--repository", "hana",
                        "--session", mirror.session, "--host", mirror.host,
                        "--cleanup-token", receipt.token, "--cleanup-machine", receipt.machine])
                receiver = (f"{time.monotonic() - started:.3f}s; receiver result: {receiver_code}; "
                            f"timeout source: {errors.getvalue() or 'none'}")
                self.assertEqual(receiver_code, 0, receiver)
                self.assertFalse(Path(mirror.path).exists(), receiver)
            code, output, diagnostic = self.retire_with_mirror_diagnostic()
            self.assertEqual(code, 0, diagnostic)
            self.assertIn("copy cleanup complete", output, diagnostic)
            self.assertFalse(Path(mirror.path).exists(), diagnostic)
            self.assertFalse(remote_copy_records.remote_record_path(mirror).exists(), diagnostic)
            self.assertNotIn(row.id, staff.snapshot().retirement_cleanup)
            _ = fixture_member("unit", name=row.name, parent=row.parent, worktree=row.worktree, runtime_id=row.id)
            self.assertEqual(publish_mirror(mirror), 0)
            reply = run(command, text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertNotEqual(reply.returncode, 0, reply.stdout)
            self.assertIn("copy cleanup authorization is no longer current", reply.stderr)
            self.assertTrue(Path(mirror.path).is_dir())

    def outside_director(self) -> Path:
        self.claude = []
        old = self.config / "projects" / worktree_links.project_folder(self.worktree) / f"{DIRECTOR}.jsonl"
        old.unlink()
        folder = self.root / "original-checkout"
        self.transcript(folder)
        return folder

    def check_busy_mirror_refusal(self, row: staff.StaffRow) -> None:
        staff_before = staff.authority_snapshot()
        sessions_before = self.claude.copy()
        mirror = remote_copy_records.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        with (copies.remote_lease(mirror), mock.patch.object(copies, "remove_remote_mirror") as remove,
              mock.patch.object(shutdown, "retirement_move_list_items") as move_items):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("alpha-session", output)
        self.assertIn("mirror/alpha", output)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(staff.authority_snapshot().rows, staff_before.rows)
        self.assertEqual(staff.authority_snapshot().retirement_cleanup, staff_before.retirement_cleanup)
        self.assertEqual(self.claude, sessions_before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())
        move_items.assert_not_called()
        remove.assert_not_called()

    def retire_with_mirror_diagnostic(self) -> tuple[int, str, str]:
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        attempts: list[str] = []

        def observe(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] != "ssh" or "; copies_status=" not in arguments[-1]:
                return run(arguments, **options)
            started = time.monotonic()
            try:
                reply = run(arguments, **options)
            except subprocess.TimeoutExpired as error:
                attempts.append(f"{time.monotonic() - started:.3f}s; receiver result unavailable; " +
                                f"timeout source: caller SSH ({error.timeout}s); stderr: {error.stderr!r}")
                raise
            attempts.append(f"{time.monotonic() - started:.3f}s; receiver result: " +
                            f"{reply.returncode} {reply.stdout.strip()!r}; timeout source: {reply.stderr or 'none'}")
            return reply

        started = time.monotonic()
        with mock.patch.object(subprocess, "run", side_effect=observe):
            code, output = self.retire()
        diagnostic = f"retirement elapsed {time.monotonic() - started:.3f}s\n" + "\n".join(attempts)
        return code, output, f"{output}\n{diagnostic}"
