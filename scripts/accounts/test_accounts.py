"""Behavioral contract for isolated Claude account directories."""

from __future__ import annotations

from scripts.accounts import account_colors
from scripts.direct import pass_record as pass_recorder
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.fixture_test_support import FixtureConfiguration, set_up_fixture
from scripts.lint.memory_test_support import copy_config_file_fixture, config_environment, write_config_fixture

import sys
from pathlib import Path


from scripts.lib.signal_test_support import install_signal_pid_guard
from scripts.herdr import herdr_types
from scripts.whoami.account_test_support import store_usage
from scripts.whoami.note_file import note_name

import ast
from collections import Counter
import io
from importlib import import_module
import base64
import ctypes
import errno
import fcntl
import json
import os
import re
import selectors
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
import urllib.request
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone, tzinfo
from collections.abc import Callable, Generator, Iterator
from threading import Barrier, Event
from types import SimpleNamespace
from typing import BinaryIO, Literal, NotRequired, Protocol, Self, TextIO, TypedDict, cast, final, override
from uuid import UUID
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

from scripts.accounts.home_test_support import clear_notes_directory_cache, scratch_account_home, set_config_credits, write_account_settings
from scripts.accounts.move_test_support import write_claude_move_credentials
from scripts.accounts import account_faults, accounts, next_moves, refusal_watch, refusals, role_map, session_state, status_note
from scripts.accounts.nix_env_fake import FakeShellRefusal, fake_nix_loader, imports_with_nix_loader, installed_program
from scripts.lib import atomic_file, conf, file_lock, process_start, session_folder, unit_runs
from scripts.lib.process_stop import ProcessLifetime
from scripts.lib.test_models_registry import write_registry
from scripts.lib import models_registry, peer_reach
from scripts.production import codex_hard_stop, showrunners, staff
from scripts.production.staff_test_support import (
    StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker, isolated_staff_file, private_publication_peer,
)
from scripts.agents import stop_resume
from scripts.agents import remote, restart, stop_results, worker_lifecycle
from scripts.agents.test_support import write_machine_config
from scripts.accounts import pane_moves
from scripts.message import codex_daemon, process_table, sessions
from scripts.herdr import pane_reader, herdr, pane_launch, worker_panes
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.accounts import moves, worker_names
from scripts.whoami import account, note_file
from scripts.whoami import agent_accounts, agent_notes
from scripts.whoami import usage_store
from scripts.whoami.account_test_support import FABLE_LIMIT, create_claude_account, stored_room
from scripts.whoami import quota_alert
from scripts.whoami import run_out
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

MODELS_RESOLVER_PATH = os.environ.get("PATH", os.defpath)

send_role_map_command = role_map.ssh_role_map
start_session_counts_fetch = cast(Callable[[], bool], getattr(accounts, "_start_session_counts_fetch"))
session_counts_cache = cast(Callable[[], Path], getattr(accounts, "_session_counts_cache"))
session_counts_document = cast(Callable[[dict[tuple[Path, str], dict[str, str]]], accounts.MachineSessionCounts],
    getattr(accounts, "_session_counts_document"))
decode_session_counts = cast(Callable[[str, str], accounts.MachineSessionCounts], getattr(accounts, "_decode_session_counts"))
machine_role_counts = cast(Callable[[tuple[accounts.StatusRow, ...], datetime],
    accounts.MachineRoleCounts], getattr(accounts, "_machine_role_counts"))
fetch_session_counts = cast(Callable[[], int], getattr(accounts, "_fetch_session_counts"))
local_codex_processes = cast(Callable[[], dict[str | int, accounts.CodexRoleProcess]],
    getattr(accounts, "_local_codex_processes"))


class OlderSessionModelCountDocument(accounts.SessionModelCountDocument):
    launch_only: NotRequired[Literal[True]]


def _older_decode_model_count(value: object, total: int) -> list[accounts.SessionModelCountDocument]:
    """Keep optional model evidence only if it fits the verified role total."""
    if not isinstance(value, list):
        return []
    models: list[accounts.SessionModelCountDocument] = []
    for item in cast(list[object], value):
        fields = accounts._model_fields(item)  # pyright: ignore[reportPrivateUsage]
        model, effort, count = fields.get("model"), fields.get("effort"), fields.get("count")
        if (not isinstance(model, str) or not accounts._full_session_model(model)  # pyright: ignore[reportPrivateUsage]
                or not isinstance(effort, str) or effort not in accounts.MODEL_EFFORTS
                or not isinstance(count, int) or isinstance(count, bool) or not 0 < count <= total):
            return []
        entry = OlderSessionModelCountDocument(model=model, effort=effort, count=count)
        if fields.get("launch_only") is True:
            entry["launch_only"] = True
        if names := accounts._decode_model_names(fields.get("names"), count):  # pyright: ignore[reportPrivateUsage]
            entry["names"] = names
        models.append(entry)
        total -= count
    return models


def _older_decode_session_counts(text: str, machine: str) -> accounts.MachineSessionCounts:
    """Decode with the implementation from 736d4d0ac3."""
    value = cast(object, json.loads(text))
    if not isinstance(value, dict):
        raise ValueError("invalid session counts")
    fields = cast(dict[str, object], value)
    stamp, raw_accounts = fields.get("at"), fields.get("accounts")
    if fields.get("machine") != machine or not isinstance(stamp, str) or accounts._stored_time(stamp) is None or not isinstance(raw_accounts, dict):  # pyright: ignore[reportPrivateUsage]
        raise ValueError("invalid session counts")
    claude_registry_unreadable = fields.get("claude_registry_unreadable") is True
    checked: dict[str, dict[str, accounts.RoleSessionCountsDocument]] = {}
    for label, roles in cast(dict[str, object], raw_accounts).items():
        if not re.fullmatch(r"(?:claude|codex)[1-9][0-9]*", label) or not isinstance(roles, dict):
            raise ValueError("invalid account counts")
        if claude_registry_unreadable and label.startswith("claude"):
            continue
        checked[label] = {}
        for role, raw in cast(dict[str, object], roles).items():
            if role not in (*accounts.MODEL_ROLES, "spare") or not isinstance(raw, dict):
                raise ValueError("invalid role counts")
            count = cast(dict[str, object], raw)
            starting = count.get("starting", 0)
            busy, idle, paused, exited, total = (count.get(key) for key in ("busy", "idle", "paused", "exited", "total"))
            if any(type(value) is not int for value in (busy, starting, idle, paused, exited, total)):
                raise ValueError("invalid activity counts")
            starting = cast(int, starting)
            busy, idle, paused, exited, total = (cast(int, value) for value in (busy, idle, paused, exited, total))
            if min(busy, starting, idle - starting, paused, exited, total) < 0 or busy + idle + paused + exited != total:
                raise ValueError("invalid count total")
            checked[label][role] = accounts.RoleSessionCountsDocument(busy=busy + starting, idle=idle - starting, paused=paused, exited=exited, total=total)
    document = accounts.MachineSessionCounts(machine=machine, at=stamp, accounts=checked)
    if claude_registry_unreadable:
        document["claude_registry_unreadable"] = True
    payload = accounts._model_fields(fields.get("models"))  # pyright: ignore[reportPrivateUsage]
    names_payload = accounts._model_fields(fields.get("unknown_model_names"))  # pyright: ignore[reportPrivateUsage]
    models: dict[str, dict[str, list[accounts.SessionModelCountDocument]]] = {}
    unknown_names: dict[str, dict[str, list[str]]] = {}
    for label, roles in checked.items():
        model_roles = accounts._model_fields(payload.get(label))  # pyright: ignore[reportPrivateUsage]
        name_roles = accounts._model_fields(names_payload.get(label))  # pyright: ignore[reportPrivateUsage]
        for role, count in roles.items():
            entries = _older_decode_model_count(model_roles.get(role), count["total"])
            if entries:
                models.setdefault(label, {})[role] = entries
            remainder = count["total"] - sum(entry["count"] for entry in entries)
            if names := accounts._decode_model_names(name_roles.get(role), remainder):  # pyright: ignore[reportPrivateUsage]
                unknown_names.setdefault(label, {})[role] = names
    if models:
        document["models"] = models
    if unknown_names:
        document["unknown_model_names"] = unknown_names
    return document


class PaneMoveFixture(Protocol):
    session: str
    locations: dict[str, dict[str, object]]
    processes: dict[int, pane_reader.NativeAgentProcess]
    foreground: dict[str, tuple[int, str, list[str]]]
    commands: list[tuple[str, ...]]
    closed: list[tuple[str, str]]
    launches: list[herdr.ExistingPane | herdr.SplitPane]
    requests: list[tuple[str, list[str], dict[str, str]]]
    stops: list[str]
    outcome: herdr.PromptSubmissionNotRequired | herdr.PromptNotSubmitted
    process_root: Path
    descendants: Callable[..., object]
    native_process: Callable[..., pane_reader.NativeAgentProcess]
    launch: Callable[..., herdr.AgentLaunched]
    stop: Callable[[staff.StaffRow, herdr.Herdr], bool]
    panes: Callable[[], list[pane_reader.PaneIdentity]]
    prompt: Callable[..., None]
    launch_directories: list[Path]

    def bind_process_root(self, test: unittest.TestCase) -> None: ...

    def process_starts(self) -> AbstractContextManager[None]: ...

    def run(self, *arguments: str, deadline: float = ...) -> str: ...

    def end_agent(self, pane: str) -> None: ...

    def add(self, row: staff.StaffRow, pane: str, *, live: bool = True,
            family: Literal["claude", "codex"] = "claude", terminal: str = "",
            label: str = "", workspace: str = "w1", tab: str = "w1:t1") -> None: ...


def pane_move_fixture() -> PaneMoveFixture:
    factory = cast(Callable[[], PaneMoveFixture], import_module("scripts.herdr.test_worker_panes").PaneWorld)
    return factory()


def idle_transcript(row: staff.StaffRow) -> None:
    write = cast(Callable[[staff.StaffRow], None], import_module("scripts.herdr.test_worker_panes").idle_transcript)
    write(row)


def live_detached_run(run: Path, row: staff.StaffRow) -> AbstractContextManager[None]:
    fixture = cast(Callable[[Path, staff.StaffRow], AbstractContextManager[None]],
                   import_module("scripts.herdr.test_worker_panes").live_detached_run)
    return fixture(run, row)


def stored_group_labels(path: Path) -> dict[str, str]:
    raw = cast(dict[str, object], json.loads(path.read_text()))
    return {group: value if isinstance(value, str) else cast(str, cast(dict[str, object], value)["label"])
            for group, value in raw.items()}


def named_environment(config_dir: Path) -> dict[str, str]:
    """What a session on a named account's directory starts with."""
    return {
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "CLAUDE_CODE_REMOTE_MEMORY_DIR": str(Path.home() / ".claude"),
    }


def setUpModule() -> None:
    install_signal_pid_guard()
    _ = unittest.enterModuleContext(patch.object(accounts, "_local_codex_processes", return_value={}))
    _ = unittest.enterModuleContext(patch.object(accounts, "_start_session_counts_fetch", return_value=True))
    _ = cast(object, unittest.enterModuleContext(patch.object(accounts, "import_module", side_effect=imports_with_nix_loader(fake_nix_loader()))))
    _ = unittest.enterModuleContext(patch.object(role_map, "is_role_map_host", return_value=True))


def accounts_reader_calls(source: str) -> dict[str, set[str]]:
    """Collect each method called on the accounts configuration."""
    tree = ast.parse(source)
    configured_names = {"account_config"}
    for node in ast.walk(tree):
        if (isinstance(node, ast.arg) and node.arg != "review_config" and isinstance(node.annotation, ast.Attribute)
                and isinstance(node.annotation.value, ast.Name)
                and node.annotation.value.id == "conf" and node.annotation.attr == "ConfigRead"):
            configured_names.add(node.arg)
    # A module constant such as UNLOCK_DAYS_KEY = "github_unlock_days" names its key.
    constants = {target.id: statement.value.value for statement in tree.body
                 if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Constant)
                 and isinstance(statement.value.value, str)
                 for target in statement.targets if isinstance(target, ast.Name)}
    readers: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            key = first.value
        elif isinstance(first, ast.Name) and first.id in constants:
            key = constants[first.id]
        else:
            continue
        receiver = node.func.value
        configured = isinstance(receiver, ast.Name) and receiver.id in configured_names
        if isinstance(receiver, ast.Call):
            configured = (isinstance(receiver.func, ast.Name) and receiver.func.id == "read_account_settings"
                or isinstance(receiver.func, ast.Attribute) and receiver.func.attr == "read_account_settings"
                or isinstance(receiver.func, ast.Attribute) and isinstance(receiver.func.value, ast.Name)
                and receiver.func.value.id == "conf" and receiver.func.attr == "read"
                and bool(receiver.args) and isinstance(receiver.args[0], ast.Constant)
                and receiver.args[0].value == "accounts")
        if configured:
            kind = node.func.attr
            if kind == "value" and len(node.args) == 2 and isinstance(node.args[1], ast.Name) and node.args[1].id == "str":
                kind = "text"
            readers.setdefault(key, set()).add(kind)
    return readers


# No code reads these keys. Each stays in accounts.conf until Nate approves its removal.
KEPT_UNREAD_KEYS = frozenset({"login_sitting_window_days"})


class AccountsConfigurationTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        clear_notes_directory_cache()
        self.addCleanup(clear_notes_directory_cache)

    def test_profile_preview_uses_only_the_test_account_for_each_family(self) -> None:
        routes = role_map.RoleMap({"units": "claude2"}, "codex2", test=role_map.TestAccounts("claude9", "codex9"))
        self.assertEqual(accounts.profile_preview_account(routes, "claude", "units", test_role=True).label, "claude9")
        self.assertEqual(accounts.profile_preview_account(routes, "codex", "units", test_role=True).label, "codex9")
        self.assertEqual(accounts.profile_preview_account(routes, "claude", "units").label, "claude2")
        self.assertEqual(accounts.profile_preview_account(routes, "codex", "units").label, "codex2")
        with self.assertRaisesRegex(accounts.AccountsError, "the codex test account is codex9"):
            _ = accounts.profile_preview_account(routes, "codex", "units", test_role=True, requested="codex2")
        legacy = role_map.RoleMap(routes.groups, routes.workers)
        with self.assertRaisesRegex(accounts.AccountsError, "missing codex test account"):
            _ = accounts.profile_preview_account(legacy, "codex", "units", test_role=True)

    def test_shipped_trust_row_expands_to_the_same_folders_as_the_old_list(self) -> None:
        root = Path(__file__).resolve().parents[2]
        row = conf.settings((root / "config/accounts.conf").read_text(encoding="utf-8"))["trust.folders"]
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(temporary / "accounts.conf", f"trust.folders={row.value}\n")
        with patch.dict(os.environ, {"CONF_DIR": str(temporary), "HOME": str(temporary)}):
            self.assertEqual(accounts.trust_configuration().folders, (str(temporary / "worktrees"),))

    def test_each_accounts_key_has_a_typed_reader_and_parses(self) -> None:
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "accounts.conf"
            _ = config.write_bytes((root / "config/accounts.conf").read_bytes())
            with patch.dict(os.environ, {"CONF_DIR": temporary}):
                account_config = conf.read("accounts")
                configured = account_config.values()
                typed_parsers = {agent_accounts.CLAUDE_CREDIT_USE_KEY: agent_accounts.parse_claude_credit_accounts}
                readers: dict[str, set[str]] = {key: {"value"} for key in typed_parsers}
                sources = [*(root / "scripts/accounts").glob("*.py"), *(root / "scripts/whoami").glob("*.py")]
                for source in sources:
                    if source.name.startswith("test_"):
                        continue
                    for key, kinds in accounts_reader_calls(source.read_text()).items():
                        readers.setdefault(key, set()).update(kinds)
                self.assertEqual(KEPT_UNREAD_KEYS & set(readers), set())
                self.assertLessEqual(KEPT_UNREAD_KEYS, set(configured))
                self.assertEqual(set(configured) - KEPT_UNREAD_KEYS, set(readers))
                for key, kinds in readers.items():
                    with self.subTest(key=key):
                        self.assertEqual(len(kinds), 1)
                        kind = next(iter(kinds))
                        self.assertIn(kind, ("whole", "number", "text", "value"))
                        if kind == "whole":
                            self.assertEqual(account_config.whole(key), int(configured[key]))
                        elif kind == "number":
                            self.assertEqual(account_config.number(key), float(configured[key]))
                        elif kind == "value":
                            parse = typed_parsers[key]
                            self.assertEqual(account_config.value(key, parse, recover_invalid=False), parse(configured[key]))
                        else:
                            self.assertEqual(account_config.text(key), configured[key])

    def test_accounts_reader_scan_exposes_a_wrong_usage_age_method(self) -> None:
        source = Path(accounts.__file__).read_text()
        changed = source.replace('.whole("usage_stale_minutes")', '.words("usage_stale_minutes")', 1)
        readers = accounts_reader_calls(changed)
        self.assertEqual(readers["usage_stale_minutes"], {"whole", "words"})
        self.assertNotEqual(readers, accounts_reader_calls(source))
        self.assertNotIn("unrelated", accounts_reader_calls('other.words("unrelated")'))
        self.assertNotIn("accounts_quota_warning_percent", accounts_reader_calls(source))

        original_read = Path.read_text

        def mutated_read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            return changed if path == Path(accounts.__file__) else original_read(path, encoding=encoding, errors=errors)

        result = unittest.TestResult()
        with patch.object(Path, "read_text", new=mutated_read):
            result = cast(unittest.TestResult, AccountsConfigurationTests("test_each_accounts_key_has_a_typed_reader_and_parses").run(result))
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])
        self.assertIn("usage_stale_minutes", str(result.failures[0][0]))

    def test_usage_age_changes_without_a_module_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "accounts.conf"
            _ = write_config_fixture(config, "usage_stale_minutes=10\n")
            contents = config.read_text()
            with patch.dict(os.environ, {"CONF_DIR": temporary}):
                now = datetime(2026, 11, 2, tzinfo=timezone.utc)
                self.assertTrue(cast(Callable[[datetime, datetime], bool], getattr(accounts, "_reading_is_old"))(now - timedelta(minutes=11), now))
                _ = config.write_text(contents.replace("usage_stale_minutes=10", "usage_stale_minutes=12"))
                self.assertFalse(cast(Callable[[datetime, datetime], bool], getattr(accounts, "_reading_is_old"))(now - timedelta(minutes=11), now))


@final
class LaunchWarningTests(unittest.TestCase):
    holder = staff.StaffRow(staff.StaffId("launch-holder"), "producer", "holder", staff.StaffRoot(),
                            current_session=staff.StaffId("launch-session"), duties=(staff.Duty.ACCOUNT_LAUNCH_WARNINGS,))
    warnings = (
        "herdr agents:w16:p6BC: pane is starting",
        "herdr agents:w16:p6BC tab w16:t4: pane evidence is unknown: agent argv is unavailable; row placement retained",
        "anomaly: worker-1: pane evidence is incomplete; absence is unproved; correct the evidence and retry",
    )
    account_notes = ("claude1: fixture account problem", "mac unavailable: counts are natedev only")
    start = datetime(2026, 11, 26, 23, 56, tzinfo=timezone.utc)
    zone = ZoneInfo("America/Los_Angeles")

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.record = Path()
        self.config = conf.ConfigRead("accounts", Path("fixture-accounts.conf"), {}, repository_allowed=False)
        self.reports: list[accounts.LaunchWarningReport] = []
        self.fail_report = False
        self.start_report = accounts._start_launch_warning_report  # pyright: ignore[reportPrivateUsage]
        self.send_report = accounts._send_launch_warning  # pyright: ignore[reportPrivateUsage]

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.record = root / "launch_warnings.json"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"USER_ZONE": self.zone.key})))
        _ = self.enterContext(patch.object(accounts, "_launch_warning_record", return_value=self.record))
        _ = self.enterContext(patch.object(accounts, "_start_launch_warning_report", new=self.deliver))
        _ = self.enterContext(patch.object(accounts, "_send_launch_warning", new=self.send))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((self.holder,))))

    def test_launch_warning_routes_to_the_duty_or_names_the_missing_duty(self) -> None:
        duty = staff.Duty.ACCOUNT_LAUNCH_WARNINGS
        fallback = replace(self.holder, id=staff.StaffId("launch-fallback"), name="fallback", duties=())
        _ = write_config_fixture(self.record.parent / "console.conf", f"owner.default={fallback.id}\n")
        report = accounts.LaunchWarningReport(accounts.LaunchWarningReportKey(
            self.start.date().isoformat(), accounts.LaunchWarningKind.ROW_PANE_STARTING), "Example")
        for holder in (self.holder, fallback):
            with (self.subTest(duties=holder.duties),
                  patch.dict(os.environ, {"CONF_DIR": str(self.record.parent)}),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((holder,))),
                  patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "SENT: fixture", "")) as send):
                self.send_report(report)
            argv = cast(list[str], send.call_args.args[0])
            self.assertEqual(argv[argv.index("--to") + 1], f"staff:{holder.id}")
            text = argv[argv.index("--text") + 1]
            if holder.duties:
                self.assertEqual(text, "Example")
            else:
                self.assertEqual(text, f"No staff row holds {duty}; run agents duty move {duty} --to STAFF.\nExample")

    def deliver(self, path: Path) -> None:
        self.assertEqual(path, self.record)
        _ = accounts._deliver_launch_warnings(path)  # pyright: ignore[reportPrivateUsage]

    def send(self, report: accounts.LaunchWarningReport) -> None:
        self.reports.append(report)
        if self.fail_report:
            raise OSError("fixture offline\nsecond line")

    def read(self, now: datetime, *warnings: str) -> tuple[str, ...]:
        reading = accounts.StatusReading((), self.account_notes, (), timezone.utc, now)

        def emit(*_args: object, **_options: object) -> accounts.StatusReading:
            for warning in warnings:
                print(warning, file=sys.stderr)
            return reading

        with (patch.object(accounts, "_read_status", side_effect=emit),
              patch.object(accounts, "_with_upcoming_moves", return_value=reading),
              patch.object(accounts, "_launch_warning_now", return_value=now)):
            return accounts.read_status(source=accounts.StoredUsageOnly(), account_config=self.config).notes

    def test_launch_warning_kinds_never_appear_in_page_notes(self) -> None:
        self.assertEqual(self.read(self.start, *self.warnings), self.account_notes)
        self.assertEqual(self.read(self.start + timedelta(hours=23), *self.warnings), self.account_notes)

    def read_worker_panes(self, *, failure: Literal["", "deadline", "process", "list"] = "",
                          prior_warning: str = "") -> tuple[str, ...]:
        parent = staff.StaffRow(staff.StaffId("parent"), "unit", "parent", staff.StaffRoot(),
                                current_session=staff.StaffId("parent-session"), unit_type=staff.UnitDetails("direct"))
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "worker", staff.ReportsTo(parent.id),
                                current_session=staff.StaffId("worker-session"))
        membership = staff.StaffSnapshot((parent, worker))
        account_reader = cast(accounts.AccountPaneReader, cast(object, import_module("scripts.herdr.worker_panes")))
        reading = accounts.StatusReading((), self.account_notes, (), timezone.utc, self.start)
        now = 100.0

        def program(argv: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
            nonlocal now
            data: dict[str, object]
            if argv[3:5] == ["pane", "list"]:
                if failure == "list":
                    now += timeout
                    raise subprocess.TimeoutExpired(argv, timeout)
                data = {"panes": [{"pane_id": "w16:p6BC", "tab_id": "w16:t4", "workspace_id": "w16"}]}
            elif argv[3:5] == ["pane", "process-info"]:
                if failure == "process":
                    now += timeout
                    raise subprocess.TimeoutExpired(argv, timeout)
                data = {"process_info": {"shell_pid": 2, "foreground_process_group_id": 2,
                                        "foreground_processes": []}}
            else:
                self.assertEqual(argv[3:5], ["agent", "list"])
                data = {"agents": []}
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": data}), "")

        def emit(*_args: object, **_options: object) -> accounts.StatusReading:
            if prior_warning:
                print(prior_warning, file=sys.stderr)
            if failure == "deadline":
                listing = herdr.Herdr.panes

                def read_panes(client: herdr.Herdr) -> list[pane_reader.PaneIdentity]:
                    nonlocal now
                    panes = listing(client)
                    now = 102.625
                    return panes

                with (worker_lifecycle.operation_deadline(deadline=102.5),
                      patch.object(pane_reader.HerdrReader, "panes", new=read_panes)):
                    _ = accounts._observe_worker_panes(account_reader, [parent], membership)  # pyright: ignore[reportPrivateUsage]
            else:
                _ = accounts._observe_worker_panes(account_reader, [parent], membership)  # pyright: ignore[reportPrivateUsage]
            return reading

        with (patch.object(accounts, "_read_status", new=emit),
              patch.object(accounts, "_with_upcoming_moves", return_value=reading),
              patch.object(accounts, "_launch_warning_now", return_value=self.start),
              patch.object(time, "monotonic", side_effect=lambda: now),
              patch.object(herdr, "shared_session", return_value="agents"),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader, "run_program", new=program),
              patch.object(pane_launch, "record_directory", return_value=self.record.parent)):
            return accounts.read_status(source=accounts.StoredUsageOnly(), account_config=self.config).notes

    def test_expired_pane_scan_keeps_its_time_limit_and_elapsed_time(self) -> None:
        with patch.object(accounts, "_start_launch_warning_report"):
            self.assertEqual(self.read_worker_panes(failure="deadline", prior_warning=self.warnings[1]), self.account_notes)
        _ = self.read(self.start + timedelta(seconds=1))

        reason = "The Herdr pane scan reached its time limit of 2.500 s. Elapsed scan time was 2.625 s."
        self.assertIn(reason, self.record.read_text())
        report, = self.reports
        self.assertIn(reason, report.text)

    def test_pane_query_timeout_keeps_the_query_limit(self) -> None:
        self.assertEqual(self.read_worker_panes(failure="process"), self.account_notes)
        report, = self.reports
        self.assertIn("A Herdr pane process query reached its time limit of 10.000 s. "
                      + "Elapsed scan time was 10.000 s.", report.text)

    def test_pane_list_timeout_keeps_the_report_and_the_page_warning(self) -> None:
        notes = self.read_worker_panes(failure="list")
        self.assertIn("anomaly: worker: herdr pane list: no answer after 10 s", notes[-1])
        report, = self.reports
        self.assertIn("The Herdr pane list query reached its time limit of 10.000 s. "
                      + "Elapsed scan time was 10.000 s.", report.text)

    def test_good_pane_scan_adds_no_timeout_reason(self) -> None:
        self.assertEqual(self.read_worker_panes(), self.account_notes)
        self.assertEqual(self.reports, [])
        self.assertEqual(self.read_worker_panes(prior_warning=self.warnings[1]), self.account_notes)
        report, = self.reports
        self.assertEqual(report.key.kind, accounts.LaunchWarningKind.ROW_PANE_EVIDENCE_UNKNOWN)
        self.assertNotIn("time limit", report.text)
        self.assertIn('"reason": "agent argv is unavailable"', self.record.read_text())

    def test_each_read_counts_a_kind_once_and_the_next_day_resets_counts(self) -> None:
        first, unrelated = self.warnings[:2]
        second = first.replace("p6BC", "p6BD")
        later = self.start + timedelta(minutes=2)
        midnight = self.start + timedelta(minutes=4)
        _ = self.read(self.start, first, first, second, unrelated)
        _ = self.read(later, second, first)
        _ = self.read(later + timedelta(seconds=1))
        self.assertEqual(cast(object, json.loads(self.record.read_text())), {"schema": 3, "day": "2026-11-26", "warnings": {
            "ROW_PANE_STARTING": {"first_line": first, "first_seen": self.start.isoformat(),
                                  "last_seen": later.isoformat(), "read_count": 2, "reported": True},
            "ROW_PANE_EVIDENCE_UNKNOWN": {
                                   "first_line": "herdr agents:w16:p6BC: pane evidence is unknown; row placement retained",
                                   "first_seen": self.start.isoformat(),
                                   "last_seen": self.start.isoformat(), "read_count": 1, "reported": True,
                                   "reason": "agent argv is unavailable"},
        }})
        _ = self.read(midnight, second)
        self.assertEqual(cast(object, json.loads(self.record.read_text())), {"schema": 3, "day": "2026-11-27", "warnings": {
            "ROW_PANE_STARTING": {"first_line": second, "first_seen": midnight.isoformat(),
                                  "last_seen": midnight.isoformat(), "read_count": 1, "reported": True},
        }})

    def test_unrecognized_warning_appears_on_the_first_read(self) -> None:
        line = self.warnings[0] + "; pane retained"
        self.assertEqual(self.read(self.start, line), (*self.account_notes, f"accounts: read warning; {line}"))
        self.assertEqual(self.reports, [])

    def test_retired_codex_warning_does_not_discard_the_other_saved_warnings(self) -> None:
        stamp = self.start.isoformat()
        entry = {"first_seen": stamp, "last_seen": stamp, "read_count": 1, "reported": False}
        _ = self.record.write_text(json.dumps({"day": "2026-11-25", "warnings": {
            "CODEX_PANE_STARTING": {**entry, "first_line": "herdr pid 165: pane is starting"},
            "ROW_PANE_STARTING": {**entry, "first_line": self.warnings[0]},
        }}))
        self.assertEqual(self.read(self.start), self.account_notes)
        report, = self.reports
        self.assertEqual(report.key, accounts.LaunchWarningReportKey(
            "2026-11-25", accounts.LaunchWarningKind.ROW_PANE_STARTING, legacy=True))
        self.assertNotIn("CODEX_PANE_STARTING", self.record.read_text())

    def test_report_keeps_the_first_line_of_each_kind_per_utc_day(self) -> None:
        other = self.warnings[0].replace("p6BC", "p6BD")
        _ = self.read(self.start, *self.warnings, other)
        self.assertEqual([report.key.kind for report in self.reports], list(accounts.LaunchWarningKind))
        self.assertEqual(self.reports[0].text,
            "Track this Accounts page launch warning (item 483): "
            + f"row pane starting seen; example: {self.warnings[0]}; first seen 2026-11-26 15:56:00 PST. "
            + "Observed in 1 status read. The page shows no launch warning. "
            + "The record ~/.local/state/accounts/launch_warnings.json "
            + "has the first time and the count for each kind.")
        _ = self.read(self.start + timedelta(minutes=1), other, *self.warnings)
        self.assertEqual(len(self.reports), len(self.warnings))
        _ = self.read(self.start + timedelta(minutes=4), other, *self.warnings)
        self.assertEqual([report.key.kind for report in self.reports], list(accounts.LaunchWarningKind) * 2)
        self.assertIn(f"example: {other};", self.reports[len(self.warnings)].text)

    def test_report_includes_the_saved_read_count_for_each_kind(self) -> None:
        row, unknown = self.warnings[:2]
        with patch.object(accounts, "_start_launch_warning_report"):
            _ = self.read(self.start, row, row, unknown)
            _ = self.read(self.start + timedelta(seconds=1), row)
        _ = self.read(self.start + timedelta(seconds=2))
        reports = {report.key.kind: report.text for report in self.reports}
        self.assertIn("Observed in 2 status reads.", reports[accounts.LaunchWarningKind.ROW_PANE_STARTING])
        self.assertIn("Observed in 1 status read.", reports[accounts.LaunchWarningKind.ROW_PANE_EVIDENCE_UNKNOWN])

    def test_report_uses_the_zone_at_delivery(self) -> None:
        with patch.object(accounts, "_start_launch_warning_report"):
            _ = self.read(self.start, self.warnings[0])
        with patch.dict(os.environ, {"USER_ZONE": "Asia/Hong_Kong"}):
            _ = self.read(self.start + timedelta(minutes=1))

        report, = self.reports
        self.assertIn("first seen 2026-11-27 07:56:00 HKT.", report.text)
        self.assertEqual(report.key.day, "2026-11-26")

    def test_zone_change_keeps_one_utc_day_and_its_count(self) -> None:
        now = datetime.fromisoformat("2026-12-09T17:00:00+00:00")
        with patch.dict(os.environ, {"USER_ZONE": "Asia/Hong_Kong"}):
            _ = self.read(now, self.warnings[0])
        with patch.dict(os.environ, {"USER_ZONE": "Pacific/Honolulu"}):
            _ = self.read(now + timedelta(minutes=1), self.warnings[0])
            _ = self.read(now + timedelta(minutes=2), self.warnings[0])

        self.assertEqual(len(self.reports), 1)
        self.assertIn('"day": "2026-12-09"', self.record.read_text())
        self.assertIn('"read_count": 3', self.record.read_text())

    def test_legacy_reported_flag_does_not_suppress_the_first_utc_report(self) -> None:
        stamp = "2026-12-09T08:30:00+00:00"
        _ = self.record.write_text(json.dumps({"day": "2026-12-09", "warnings": {"ROW_PANE_STARTING": {
            "first_line": self.warnings[0], "first_seen": stamp, "last_seen": stamp,
            "read_count": 2, "reported": True,
        }}}))
        now = datetime.fromisoformat("2026-12-09T20:00:00+00:00")
        sent = subprocess.CompletedProcess(["send.py"], 0, stdout="SENT: fixture", stderr="")
        with (patch.dict(os.environ, {"USER_ZONE": "Pacific/Honolulu"}),
              patch.object(accounts, "_send_launch_warning", new=self.send_report),
              patch.object(subprocess, "run", return_value=sent) as send):
            _ = self.read(now, self.warnings[0])

        send.assert_called_once()
        args = cast(list[str], send.call_args.args[0])
        self.assertIn("accounts-launch-warning-utc:ROW_PANE_STARTING:2026-12-09", args)
        self.assertIn("Observed in 1 status read.", args[args.index("--text") + 1])

    def test_pending_legacy_report_retries_with_its_saved_key(self) -> None:
        now = datetime.fromisoformat("2026-11-26T00:01:00+00:00")
        stamp = now.isoformat()
        _ = self.record.write_text(json.dumps({"day": "2026-11-26", "warnings": {"ROW_PANE_STARTING": {
            "first_line": self.warnings[0], "first_seen": stamp, "last_seen": stamp,
            "read_count": 2, "reported": False,
        }}}))
        failed = subprocess.CompletedProcess(["send.py"], 1, stdout="", stderr="fixture offline")
        sent = subprocess.CompletedProcess(["send.py"], 0, stdout="SENT: fixture", stderr="")
        with (patch.object(accounts, "_send_launch_warning", new=self.send_report),
              patch.object(subprocess, "run", side_effect=(failed, sent, sent)) as send,
              redirect_stderr(io.StringIO())):
            _ = self.read(now)
            _ = self.read(now + timedelta(minutes=1), self.warnings[0])

        calls = [cast(list[str], call.args[0]) for call in send.call_args_list]
        legacy = "accounts-launch-warning:ROW_PANE_STARTING:2026-11-26"
        current = "accounts-launch-warning-utc:ROW_PANE_STARTING:2026-11-26"
        self.assertEqual([args[args.index("--key") + 1] for args in calls], [legacy, legacy, current])
        self.assertIn("Observed in 2 status reads.", calls[1][calls[1].index("--text") + 1])
        self.assertIn("Observed in 1 status read.", calls[2][calls[2].index("--text") + 1])

    def test_a_report_with_an_unformattable_time_does_not_block_other_reports(self) -> None:
        damaged = "9999-12-31T23:59:00+00:00"
        valid = "9999-12-31T08:00:00+00:00"
        _ = self.record.write_text(json.dumps({"day": "9999-12-31", "warnings": {
            "ROW_PANE_STARTING": {"first_line": self.warnings[0], "first_seen": damaged, "last_seen": damaged,
                                  "read_count": 1, "reported": False},
            "ROW_PANE_EVIDENCE_UNKNOWN": {"first_line": self.warnings[1], "first_seen": valid, "last_seen": valid,
                                          "read_count": 1, "reported": False},
        }}))

        with patch.dict(os.environ, {"USER_ZONE": "Asia/Hong_Kong"}), redirect_stderr(io.StringIO()) as errors:
            _ = self.read(self.start)

        report, = self.reports
        self.assertEqual(report.key.kind, accounts.LaunchWarningKind.ROW_PANE_EVIDENCE_UNKNOWN)
        self.assertIn("first seen 9999-12-31 16:00:00 HKT.", report.text)
        self.assertIn("could not send report", errors.getvalue())
        record = cast(dict[str, object], json.loads(self.record.read_text()))
        legacy = cast(dict[str, dict[str, dict[str, object]]], record["legacy"])
        warnings = legacy["9999-12-31"]
        self.assertIs(warnings["ROW_PANE_STARTING"]["reported"], False)
        self.assertIs(warnings["ROW_PANE_EVIDENCE_UNKNOWN"]["reported"], True)

    def test_failed_launch_warning_report_retries_on_the_next_read(self) -> None:
        line = self.warnings[1]
        self.fail_report = True
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.read(self.start, line), self.account_notes)
        self.assertEqual(errors.getvalue().splitlines(),
                         ["accounts: launch warnings: could not send report: fixture offline second line"])
        self.fail_report = False
        _ = self.read(self.start + timedelta(seconds=1), line.replace("p6BC", "p6BD"))
        _ = self.read(self.start + timedelta(seconds=2), line)
        self.assertEqual(len(self.reports), 2)
        expected = self.reports[0].text.replace("Observed in 1 status read.", "Observed in 2 status reads.")
        self.assertEqual(replace(self.reports[0], text=expected), self.reports[1])

    def test_a_pending_report_does_not_hold_the_record_lock(self) -> None:
        line = self.warnings[0]

        def start(_command: list[str], *, pass_fds: tuple[int, ...],
                  start_new_session: bool, **_options: object) -> MagicMock:
            self.assertTrue(start_new_session)
            claimed, = pass_fds
            self.addCleanup(os.close, os.dup(claimed))
            with file_lock.exclusive(self.record.with_suffix(".lock"), wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.ACQUIRED)
            return MagicMock()

        with (patch.object(accounts, "_start_launch_warning_report", new=self.start_report),
              patch.object(subprocess, "Popen", side_effect=start) as process):
            self.assertEqual(self.read(self.start, line), self.account_notes)
            self.assertEqual(self.read(self.start + timedelta(minutes=3), line), self.account_notes)
        process.assert_called_once()

    def test_detached_report_uses_a_private_log_and_no_input(self) -> None:
        log = self.record.with_suffix(".log")

        def start(_command: list[str], *, stdin: int, stdout: BinaryIO, stderr: BinaryIO,
                  start_new_session: bool, **_options: object) -> MagicMock:
            self.assertEqual(stdin, subprocess.DEVNULL)
            self.assertIs(stdout, stderr)
            self.assertTrue(start_new_session)
            self.assertEqual(os.fstat(stdout.fileno()).st_ino, log.stat().st_ino)
            _ = os.write(stdout.fileno(), b"fixture output\n")
            _ = os.write(stderr.fileno(), b"fixture error\n")
            return MagicMock()

        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(accounts, "_start_launch_warning_report", new=self.start_report),
              patch.object(subprocess, "Popen", side_effect=start) as process):
            self.assertEqual(self.read(self.start, self.warnings[0]), self.account_notes)
        process.assert_called_once()
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(log.read_text(), "fixture output\nfixture error\n")

    def test_quiet_reads_retry_a_report_across_midnight(self) -> None:
        self.fail_report = True
        midnight = self.start + timedelta(minutes=4)
        with redirect_stderr(io.StringIO()):
            _ = self.read(self.start, self.warnings[0])
            _ = self.read(self.start + timedelta(seconds=1))
            _ = self.read(midnight)
        self.assertEqual(len(self.reports), 3)
        self.assertIn('"pending": {"2026-11-26":', self.record.read_text())
        self.fail_report = False
        _ = self.read(midnight + timedelta(seconds=1))
        _ = self.read(midnight + timedelta(seconds=2))
        self.assertEqual(self.reports, [self.reports[0]] * 4)
        self.assertEqual(cast(object, json.loads(self.record.read_text())), {"schema": 3, "day": "2026-11-27", "warnings": {}})

    def test_record_keeps_the_fixed_reason_and_discards_the_dynamic_suffix(self) -> None:
        line = self.warnings[1].replace("; row placement", ". Foreground programs are fixture-private; row placement")
        _ = self.read(self.start, line)
        record = self.record.read_text()
        self.assertIn('"reason": "agent argv is unavailable"', record)
        self.assertNotIn("fixture-private", record)
        self.assertNotIn("agent argv is unavailable", self.reports[0].text)

    def test_example_drops_the_free_reason_and_unvalidated_location(self) -> None:
        email = "fixture@example.invalid"
        line = self.warnings[1].replace("agent argv is unavailable", f"unknown login {email}")
        _ = self.read(self.start, line)
        example = "herdr agents:w16:p6BC: pane evidence is unknown; row placement retained"
        self.assertIn(example, self.record.read_text())
        self.assertIn(example, self.reports[0].text)
        self.assertNotIn(email, self.record.read_text())
        self.assertNotIn(email, self.reports[0].text)
        bad_location = line.replace("agents:w16:p6BC", f"agents:{email}")
        self.assertEqual(self.read(self.start + timedelta(days=1), bad_location), self.account_notes)
        self.assertIn('example: pane evidence is unknown; row placement retained;', self.reports[1].text)
        self.assertNotIn(email, self.reports[1].text)
        self.assertNotIn(email, self.record.read_text())

    def test_failed_send_reports_both_output_streams(self) -> None:
        rejected = subprocess.CompletedProcess(["send.py"], 1, stdout="fixture output\n", stderr="fixture error\n")
        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(accounts, "_send_launch_warning", new=self.send_report),
              patch.object(subprocess, "run", return_value=rejected)):
            self.assertEqual(self.read(self.start, self.warnings[1]), self.account_notes)
        self.assertEqual(errors.getvalue(), "accounts: launch warnings: could not send report: "
                         + "stderr: fixture error stdout: fixture output\n")

    def test_a_corrupt_record_moves_aside_and_reports_resume(self) -> None:
        corrupt_contents = b'{"day":'
        _ = self.record.write_bytes(corrupt_contents)
        self.assertEqual(self.read(self.start, self.warnings[0]), self.account_notes)
        saved, = self.record.parent.glob("launch_warnings.json.*.corrupt")
        self.assertEqual(saved.read_bytes(), corrupt_contents)
        self.assertEqual(len(self.reports), 1)
        _ = self.read(self.start + timedelta(seconds=1))
        self.assertEqual(len(self.reports), 1)
        self.assertIn('"reported": true', self.record.read_text())

    def test_a_corrupt_timestamp_moves_the_record_aside(self) -> None:
        stamp = self.start.isoformat()
        for first, last in (
            ("0001-01-01T00:00:00+00:00", stamp),
            (stamp, "9999-12-31T23:59:59-09:00"),
            ((self.start - timedelta(days=1)).isoformat(), stamp),
            (stamp, (self.start + timedelta(days=1)).isoformat()),
        ):
            with self.subTest(first=first, last=last):
                contents = json.dumps({"schema": 3, "day": "2026-11-26", "warnings": {"ROW_PANE_STARTING": {
                    "first_line": self.warnings[0], "first_seen": first, "last_seen": last,
                    "read_count": 1, "reported": False,
                }}})
                previous = set(self.record.parent.glob("launch_warnings.json.*.corrupt"))
                _ = self.record.write_text(contents)
                self.reports.clear()
                self.assertEqual(self.read(self.start, self.warnings[1]), self.account_notes)
                saved, = set(self.record.parent.glob("launch_warnings.json.*.corrupt")) - previous
                self.assertEqual(saved.read_text(), contents)
                self.assertEqual([report.key.kind for report in self.reports],
                                 [accounts.LaunchWarningKind.ROW_PANE_EVIDENCE_UNKNOWN])

    def test_capture_before_midnight_keeps_its_day_after_the_lock_wait(self) -> None:
        captured = self.start + timedelta(minutes=3, seconds=59)
        after_midnight = captured + timedelta(seconds=2)
        now = captured
        exclusive = file_lock.exclusive

        @contextmanager
        def lock(path: Path) -> Generator[file_lock.LockResult]:
            nonlocal now
            now = after_midnight
            with exclusive(path) as result:
                yield result

        with (patch.object(file_lock, "exclusive", new=lock),
              patch.object(accounts, "_launch_warning_now", side_effect=lambda: now)):
            stream = accounts.LaunchWarningStream(io.StringIO())
            _ = stream.write(self.warnings[0] + "\n")
            self.assertEqual(cast(object, json.loads(self.record.read_text())), {"schema": 3, "day": "2026-11-26", "warnings": {
                "ROW_PANE_STARTING": {"first_line": self.warnings[0], "first_seen": captured.isoformat(),
                                      "last_seen": captured.isoformat(), "read_count": 1, "reported": False},
            }})
            stream.finish()

        self.assertEqual(len(self.reports), 1)
        self.assertEqual(self.reports[0].key.day, "2026-11-26")
        self.assertIn("first seen 2026-11-26 15:59:59 PST", self.reports[0].text)

    def test_unknown_pane_warning_with_no_tab_is_hidden(self) -> None:
        line = self.warnings[1].replace("tab w16:t4:", "tab :")
        self.assertEqual(self.read(self.start, line), self.account_notes)
        self.assertEqual(self.reports[0].key.kind, accounts.LaunchWarningKind.ROW_PANE_EVIDENCE_UNKNOWN)
        self.assertIn("example: herdr agents:w16:p6BC: pane evidence is unknown; row placement retained;",
                      self.reports[0].text)

    def test_later_read_can_save_before_the_first_captured_warning(self) -> None:
        first, second = self.warnings[0], self.warnings[0].replace("p6BC", "p6BD")
        later = self.start + timedelta(minutes=2)
        reading = accounts.StatusReading((), self.account_notes, (), timezone.utc, later)

        def emit(*_args: object, **_options: object) -> accounts.StatusReading:
            _ = sys.stderr.write(first[:16])
            _ = sys.stderr.write(first[16:] + "\n")
            return reading

        def finish(_reading: accounts.StatusReading, **_options: object) -> accounts.StatusReading:
            self.assertEqual(self.read(later, second), self.account_notes)
            self.assertIn(f'"last_seen": "{later.isoformat()}"', self.record.read_text())
            return reading

        with (patch.object(accounts, "_read_status", new=emit),
              patch.object(accounts, "_with_upcoming_moves", new=finish),
              patch.object(accounts, "_launch_warning_now", side_effect=(self.start, later)),
              patch.object(accounts, "_start_launch_warning_report")):
            self.assertEqual(accounts.read_status(source=accounts.StoredUsageOnly(), account_config=self.config).notes,
                             self.account_notes)
        _ = self.read(later)
        self.assertEqual(len(self.reports), 1)
        self.assertIn(f"example: {first}; first seen 2026-11-26 15:56:00 PST.", self.reports[0].text)
        self.assertIn(f'"last_seen": "{later.isoformat()}", "read_count": 2', self.record.read_text())

    def test_a_durably_queued_report_clears_the_pending_send(self) -> None:
        queued = subprocess.CompletedProcess(["send.py"], 1, stdout="QUEUED: fixture mailbox\n", stderr="")
        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(accounts, "_send_launch_warning", new=self.send_report),
              patch.object(subprocess, "run", return_value=queued) as send):
            _ = self.read(self.start, self.warnings[0])
            _ = self.read(self.start + timedelta(seconds=1))
        send.assert_called_once()
        self.assertEqual(errors.getvalue(), "")
        self.assertIn('"reported": true', self.record.read_text())

    def test_a_read_that_finishes_first_sends_the_earlier_reads_example(self) -> None:
        first = self.warnings[0]
        later = self.start + timedelta(minutes=2)
        reading = accounts.StatusReading((), self.account_notes, (), timezone.utc, later)

        def emit(*_args: object, **_options: object) -> accounts.StatusReading:
            print(first, file=sys.stderr)
            self.assertIn(f'"first_line": "{first}"', self.record.read_text())
            self.assertEqual(self.reports, [])
            self.assertEqual(self.read(later, first.replace("p6BC", "p6BD")), self.account_notes)
            self.assertEqual(len(self.reports), 1)
            self.assertIn(f"example: {first}; first seen 2026-11-26 15:56:00 PST.", self.reports[0].text)
            return reading

        with (patch.object(accounts, "_read_status", new=emit),
              patch.object(accounts, "_with_upcoming_moves", return_value=reading),
              patch.object(accounts, "_launch_warning_now", side_effect=(self.start, later))):
            self.assertEqual(accounts.read_status(source=accounts.StoredUsageOnly(), account_config=self.config).notes,
                             self.account_notes)
        self.assertEqual(len(self.reports), 1)
        self.assertIn('"read_count": 2', self.record.read_text())

    def test_a_durably_kept_report_clears_the_pending_send(self) -> None:
        kept = subprocess.CompletedProcess(["send.py"], 0, stdout="KEPT: durable acceptance. fixture review\n", stderr="")
        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(accounts, "_send_launch_warning", new=self.send_report),
              patch.object(subprocess, "run", return_value=kept) as send):
            _ = self.read(self.start, self.warnings[0])
            _ = self.read(self.start + timedelta(seconds=1))
        send.assert_called_once()
        self.assertEqual(errors.getvalue(), "")
        self.assertIn('"reported": true', self.record.read_text())

    def test_unknown_pane_warning_with_no_pane_id_is_hidden(self) -> None:
        line = self.warnings[1].replace("agents:w16:p6BC tab", "agents: tab")
        self.assertEqual(self.read(self.start, line), self.account_notes)
        self.assertEqual(self.reports[0].key.kind, accounts.LaunchWarningKind.ROW_PANE_EVIDENCE_UNKNOWN)
        self.assertIn("example: pane evidence is unknown; row placement retained;", self.reports[0].text)
        self.assertIn('"first_line": "pane evidence is unknown; row placement retained"', self.record.read_text())


def failed_read_cell(read: datetime) -> str:
    """The Read cell after a failed attempt: a read from an earlier day in the status zone also shows its date.

    A read some minutes old falls on the day before just after midnight, so a fixed form fails then.
    """
    zone = ZoneInfo("America/Los_Angeles")
    local = read.astimezone(zone)
    form = "%H:%M %Z" if local.date() == datetime.now(zone).date() else "%m-%d %H:%M %Z"
    return local.strftime(form) + "*"


def named_prefix(config_dir: Path) -> str:
    return "".join(
        f"{name}={shlex.quote(value)} "
        for name, value in named_environment(config_dir).items()
    )


EXPECTED_SHARED = (
    "settings.json",
    "CLAUDE.md",
    "keybindings.json",
    "history.jsonl",
    "commands",
    "skills",
    "agents",
    "output-styles",
    "plugins",
    "projects",
    "sessions",
    "plans",
    "todos",
    "tasks",
    "teams",
    "file-history",
    "shell-snapshots",
    "session-env",
    "paste-cache",
    "uploads",
)


EXPECTED_CODEX_SHARED = (
    "config.toml",
    "hooks.json",
    "AGENTS.md",
    "skills",
    "rules",
    "plugins",
    "sessions",
    "archived_sessions",
    "session_index.jsonl",
    "history.jsonl",
    "models_cache.json",
)


@final
class RoleWriteTime(datetime):
    """The fixed assignment time before this fixture's quota observations."""

    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls(2026, 10, 8, tzinfo=timezone.utc).astimezone(tz)


def provider_fixture_login(_login: str) -> bool:
    """Keep provider-account fixtures distinct from test-contamination cases."""
    return False


def create_claude_move_account(label: str, login: str) -> None:
    create_claude_account(label, login)
    write_claude_move_credentials(accounts.account_dir(label))


class McpProjectFixture(TypedDict):
    disabledMcpServers: list[str]


class McpFixtureIdentity(TypedDict):
    emailAddress: str


class McpConfigurationFixture(TypedDict):
    oauthAccount: McpFixtureIdentity
    mcpServers: dict[str, object]
    projects: dict[str, McpProjectFixture]


@final
class ConsoleWorkersMoveTests(unittest.TestCase):
    def test_refusal_appends_to_the_move_log(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / "move.log"
        _ = log.write_text("Move requested\n", encoding="utf-8")
        with patch.object(quota_alert, "move_workers_now", side_effect=accounts.AccountsError("Move refused")) as move:
            code = quota_alert.main(["console-group-move", "--log", str(log), "--requester", "", "workers", "codex2"])

        self.assertEqual(code, 1)
        self.assertEqual(log.read_text(encoding="utf-8"), "Move requested\nMove refused\n")
        move.assert_called_once_with("codex2", initiator="nate: console page")


@final
class AccountsTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.home = Path()
        self.main_dir = Path()
        self.trust_config = Path()
        # The live reading the status table gets for a folder; a folder without one cannot be read.
        self.live: dict[Path, agent_accounts.Report] = {}
        self.read_claude_live = agent_accounts.claude_live
        self.live_reads = MagicMock()
        self.codex_reads = AsyncMock()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home with spaces"
        _ = self.home.mkdir()
        _ = installed_program(self.home, "claude")
        _ = installed_program(self.home, "codex")
        self.main_dir = self.home / ".claude"
        _ = self.main_dir.mkdir(mode=0o700)
        notes = self.root / "notes"
        _ = notes.mkdir()
        (self.home / "sessions").mkdir()
        (self.root / "session").mkdir()
        environment = {
            "AGENT_NOTES_DIR": str(notes),
            "SESSION_TEMP_ROOT": str(self.root / "session"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "ROSTER_RUN_ROOT": str(self.root / "runs"),
            "PATH": os.defpath,
            # The wall times these tests pass are Pacific; the user's zone setting must not change them.
            "USER_ZONE": "America/Los_Angeles",
        }
        environment_context: object = cast(
            object,
            self.enterContext(scratch_account_home(self.home, environment)),
        )
        del environment_context
        write_machine_config(Path(os.environ["CONF_DIR"]))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "staff.conf")
        _ = self.enterContext(private_publication_peer(self.root))
        _ = self.enterContext(patch.object(unit_runs, "ASTRA_RUN_ROOT", self.root / "astra-runs"))
        counts_cache = session_counts_cache()
        counts_cache.parent.mkdir(parents=True, exist_ok=True)
        _ = counts_cache.write_text(json.dumps({"machine": remote.other_machine(),
            "at": datetime.now(timezone.utc).isoformat(), "accounts": {}}))
        _ = (self.root / "staff.json").write_text('{"schema": 2, "rows": []}\n')
        self.trust_config = Path(os.environ["CONF_DIR"]) / "accounts.conf"
        _ = self.enterContext(patch.object(quota_alert, "STATE", self.root / "quota_alert.json"))
        _ = self.enterContext(patch.object(run_out, "READINGS_LOG", self.root / "pace.jsonl"))
        self.live = {}
        self.live_reads = self.enterContext(patch.object(agent_accounts, "claude_live", side_effect=self.live_report))
        self.codex_reads = cast(AsyncMock, self.enterContext(patch.object(
            agent_accounts, "codex_live", return_value=agent_accounts.Report("Codex", problem="Not logged in"),
        )))
        _ = self.enterContext(patch.object(agent_accounts, "prepare_codex_home",
            return_value=agent_accounts.CodexHomePrepared()))
        _ = self.enterContext(patch.object(showrunners, "registered_showrunners", return_value=[
            showrunners.Showrunner(session="fixture", socket="", name="fixture", zone="America/Los_Angeles", doc=""),
        ]))

    def live_report(self, config_dir: Path) -> agent_accounts.Report:
        return self.live.get(config_dir, agent_accounts.Report(
            "Claude", problem="Account unavailable (claude auth status failed)",
        ))

    def test_peer_claude_labels_come_from_the_last_good_copy_when_the_peer_is_not_reached(self) -> None:
        inventory = json.dumps({"accounts": [{"label": "claude2", "tool": "claude"}]})
        with patch.object(accounts, "claude_status_labels", return_value=frozenset({"claude1"})):
            with patch.object(role_map, "ssh_role_map", side_effect=OSError("ssh: connect to host: timed out")):
                with self.assertRaisesRegex(conf.Unusable, "Cannot read the Claude account inventory"):
                    _ = accounts.claude_status_labels_on_both_machines()
            with patch.object(role_map, "ssh_role_map", return_value=inventory):
                self.assertEqual(accounts.claude_status_labels_on_both_machines(), {"claude1", "claude2"})
            errors = io.StringIO()
            saved = os.stat(accounts._peer_claude_labels_copy()).st_mtime  # pyright: ignore[reportPrivateUsage]
            with (patch.object(role_map, "ssh_role_map", side_effect=OSError("ssh: connect to host: timed out")),
                  patch.object(time, "time", return_value=saved + 180),
                  redirect_stderr(errors)):
                self.assertEqual(accounts.claude_status_labels_on_both_machines(), {"claude1", "claude2"})
        self.assertIn("its Claude labels come from a copy 3 min old", errors.getvalue())

    def test_reset_refresh_reads_only_the_destination_even_with_a_recent_prereset_reading(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        reset = now - timedelta(seconds=30)
        before = reset - timedelta(seconds=30)
        next_reset = now + timedelta(days=7)
        destinations = (("claude2", "target@example.invalid"), ("claude3", "other@example.invalid"))
        for label, login in destinations:
            self.login_directory(label, login)
        usage_store.write({login: {"weekly": usage_store.StoredWindow(left=0, at=before.isoformat(), resets=reset.isoformat())}
                           for _, login in destinations})
        target = self.home / ".claude2"
        self.live[target] = agent_accounts.Report("Claude", email="target@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 10, next_reset)])
        reading = accounts.read_status(source=accounts.RefreshResetUsage("claude2", reset, False),
                                      include_upcoming_move_lines=False)
        self.live_reads.assert_called_once_with(target)
        self.codex_reads.assert_not_called()
        row = next(row for row in reading.rows if row.label == "claude2")
        self.assertEqual((row.weekly_left_percent, row.resets_at), (90, next_reset))

    def test_reset_refresh_accepts_current_weekly_and_fable_readings_without_reset_times(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        reset = now - timedelta(seconds=30)
        login = "target@example.invalid"
        self.login_directory("claude2", login)
        weekly = usage_store.StoredWindow(left=80, at=now.isoformat(), resets="")
        fable = usage_store.StoredWindow(left=90, at=now.isoformat(), resets="")
        usage_store.write({login: {"weekly": weekly, "weekly_fable": fable}})
        reading = accounts.read_status(source=accounts.RefreshResetUsage("claude2", reset, True),
                                      include_upcoming_move_lines=False)
        row = next(row for row in reading.rows if row.label == "claude2")
        self.assertEqual(row.weekly_left_percent, 80)
        self.assertEqual(row.fable_left_percent, 90)
        self.assertIsInstance(row.resets_at, accounts.StatusUnavailable)
        self.assertEqual(row.fable_observation_time, accounts.FableObservationTime(now, note_file.NoResetKnown()))
        self.live_reads.assert_not_called()
        self.codex_reads.assert_not_called()

    def test_mac_weekly_status_returns_saved_readings_for_exact_logins(self) -> None:
        login = "fixture@example.invalid"
        other = "other@example.invalid"
        now = datetime.now(timezone.utc)
        weekly = usage_store.StoredWindow(left=0, at=now.isoformat(), resets=(now + timedelta(days=1)).isoformat())
        fable: usage_store.StoredWindow = {**weekly, "left": 24}
        usage_store.write({login: {"weekly": weekly, "weekly_fable": fable},
                           other: {"weekly": {**weekly, "left": 85}}})

        def transport(arguments: tuple[str, ...], *, machine: str) -> str:
            self.assertEqual(machine, "mac")
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(accounts.main(list(arguments)), 0)
            return output.getvalue()

        with (patch.object(role_map, "ssh_role_map", side_effect=transport) as fetch,
              patch.object(accounts, "read_status", side_effect=AssertionError("unexpected full status read"))):
            self.assertEqual(accounts.read_mac_claude_weekly((login.upper(), "missing@example.invalid")),
                             {login: {"weekly": weekly, "weekly_fable": fable}})
        fetch.assert_called_once_with(
            ("status", "--stored", "--json", f"--claude-weekly-login={login}",
             "--claude-weekly-login=missing@example.invalid"), machine="mac")

    def test_mac_weekly_status_keeps_valid_windows_after_invalid_rows_or_timestamps(self) -> None:
        now = datetime.now(timezone.utc)
        stale_after = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
        weekly = usage_store.StoredWindow(left=0, at=now.isoformat(), resets=(now + timedelta(days=1)).isoformat())
        fable = usage_store.StoredWindow(left=25, at=weekly["at"], resets=weekly["resets"])
        logins = ("bad-fable", "both-valid", "bad-weekly", "bad-row", "stale", "future")
        stored: dict[str, usage_store.StoredUsage] = {
            "bad-fable": {"weekly": weekly, "weekly_fable": {**fable, "at": "invalid"}},
            "both-valid": {"weekly": weekly, "weekly_fable": fable},
            "bad-weekly": {"weekly": {**weekly, "resets": "2026-11-30T20:00:00"}, "weekly_fable": fable},
            "stale": {"weekly": {**weekly, "at": (now - stale_after - timedelta(seconds=1)).isoformat()},
                      "weekly_fable": fable},
            "future": {"weekly": {**weekly, "at": (now + timedelta(minutes=1)).isoformat()}},
            "unrequested": {"weekly": weekly},
        }
        expected: dict[str, usage_store.StoredUsage] = {
            "bad-fable": {"weekly": weekly},
            "both-valid": {"weekly": weekly, "weekly_fable": fable},
            "bad-weekly": {"weekly_fable": fable},
            "stale": {"weekly_fable": fable},
        }
        usage_store.write(stored)
        arguments = ["status", "--stored", "--json", *(f"--claude-weekly-login={login}" for login in logins)]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(accounts.main(arguments), 0)
        self.assertEqual(cast(object, json.loads(output.getvalue())), expected)

        with patch.object(role_map, "ssh_role_map", return_value=json.dumps({**stored, "bad-row": []})):
            self.assertEqual(accounts.read_mac_claude_weekly(logins), expected)

    def test_mac_claude_stop_command_checks_one_home_and_returns_the_report(self) -> None:
        login = "signed-in@example.invalid"
        self.login_directory("claude2", login, default=True)
        protection = codex_hard_stop.ClaudeMoveProtection(frozenset({"fixture-session"}))
        zero = codex_hard_stop.WeeklyZero("Claude", login, datetime(2026, 11, 29, tzinfo=timezone.utc))
        request = codex_hard_stop.MacClaudeStopRequest(".claude", zero, protection)
        report = codex_hard_stop.HardStopReport((12001,), (codex_hard_stop.ProcessStopFailure(12002, "fixture"),))

        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)

        def stop(home: Path, *, agent: str, move_guard: Callable[[codex_hard_stop.AccountProcess], bool],
                 before_signal: codex_hard_stop.AccountCleanupStep,
                 mac_authorization: codex_hard_stop.MacStopAuthorization) -> codex_hard_stop.HardStopReport:
            self.assertEqual((home, agent, mac_authorization.channel.descriptor), (self.main_dir, "claude", read))
            self.assertEqual(mac_authorization.weekly_zero, zero)
            protected = codex_hard_stop.AccountProcess(ProcessLifetime(12001, "fixture"), "/opt/claude",
                                                       ("claude",))
            self.assertTrue(move_guard(protected))
            before_signal(())
            return report

        with (patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              patch.object(sys, "stdin", SimpleNamespace(fileno=lambda: read)),
              patch.object(codex_hard_stop, "stop_live", side_effect=stop) as hard_stop,
              patch.object(staff, "runtime_id", return_value="fixture-session"),
              redirect_stdout(io.StringIO()) as output):
            wrong_login = replace(request, weekly_zero=replace(zero, login="other@example.invalid"))
            self.assertEqual(accounts.main(["claude-stop-local", wrong_login.encode()]), 0)
            hard_stop.assert_not_called()
            self.assertEqual(accounts.main(["claude-stop-local", request.encode()]), 0)
        hard_stop.assert_called_once()
        empty, answered = output.getvalue().splitlines()
        self.assertEqual(cast(dict[str, object], json.loads(empty))["killed"], [])
        self.assertEqual(cast(object, json.loads(answered)), {"killed": [12001],
            "failures": [{"pid": 12002, "reason": "fixture"}], "awaiting_exit": [], "unverified": []})

    def test_mac_claude_stop_command_refuses_a_closed_channel(self) -> None:
        zero = codex_hard_stop.WeeklyZero("Claude", "fixture@example.invalid", datetime(2026, 11, 29, tzinfo=timezone.utc))
        request = codex_hard_stop.MacClaudeStopRequest(".claude", zero,
            codex_hard_stop.ClaudeMoveProtection(frozenset()))
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        os.close(write)
        with (patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              patch.object(sys, "stdin", SimpleNamespace(fileno=lambda: read)),
              patch.object(codex_hard_stop, "stop_live") as hard_stop, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(accounts.main(["claude-stop-local", request.encode()]), 1)
        self.assertIn("the Mac stop request channel closed", errors.getvalue())
        hard_stop.assert_not_called()

    def test_mac_claude_stop_command_refuses_a_clock_deadline_request(self) -> None:
        zero = codex_hard_stop.WeeklyZero("Claude", "fixture@example.invalid", datetime(2026, 11, 29, tzinfo=timezone.utc))
        request = codex_hard_stop.MacClaudeStopRequest(".claude", zero,
            codex_hard_stop.ClaudeMoveProtection(frozenset()))
        fields = cast(dict[str, object], json.loads(request.encode()))
        fields["signal_before"] = 1
        with (patch.object(codex_hard_stop, "run_mac_claude_stop") as hard_stop,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(accounts.main(["claude-stop-local", json.dumps(fields)]), 1)
        self.assertIn("the Mac stop request uses a clock deadline", errors.getvalue())
        hard_stop.assert_not_called()

    def test_mac_codex_stop_command_returns_the_report_or_refuses_a_closed_channel(self) -> None:
        zero = codex_hard_stop.WeeklyZero("Codex", "fixture@example.invalid", datetime(2026, 11, 29, tzinfo=timezone.utc))
        request = codex_hard_stop.MacCodexStopRequest(zero)
        report = codex_hard_stop.HardStopReport((41,), ())
        with (patch.object(codex_hard_stop, "run_mac_codex_stop", return_value=report) as hard_stop,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(accounts.main(["codex-stop-local", request.encode()]), 0)
        self.assertEqual(hard_stop.call_args.args[0], request)
        self.assertEqual(codex_hard_stop.decode_mac_stop_report(output.getvalue()), report)
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        os.close(write)
        with (patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              patch.object(sys, "stdin", SimpleNamespace(fileno=lambda: read)),
              patch.object(codex_hard_stop, "stop_live") as live_stop, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(accounts.main(["codex-stop-local", request.encode()]), 1)
        self.assertIn("accounts: Mac Codex stop: the Mac stop request channel closed", errors.getvalue())
        live_stop.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_names_live_account_and_codex_refusal_destination_separately(self) -> None:
        from scripts.message import sessions
        self.login_directory("claude2", "main@example.invalid", default=True)
        owner = sessions.SessionRecord(pid=12345, sessionId="live-identity", name="Live director",
            messagingSocketPath="/fixture.sock", updatedAt=1, tmux="", formerNames=[])
        now = datetime.now(timezone.utc)
        def chosen(tool: str, _now: datetime, **_options: object) -> accounts.PickedAccount:
            return accounts.PickedAccount("claude2" if tool == "claude" else "codex3",
                self.main_dir if tool == "claude" else self.home / ".codex3", 1,
                accounts.KnownReset(now + timedelta(days=1)))
        with (patch.object(sessions, "live_sessions", return_value=[owner]),
              patch.object(sessions, "running_sessions", return_value=[owner]),
              patch.object(import_module("scripts.message.sessions"), "live_sessions", return_value=[owner]),
              patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(self.main_dir)),
              patch.object(accounts, "pick", side_effect=chosen),
              patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount("codex1", self.home / ".codex1")),
              patch.object(accounts, "read_role_map", return_value=role_map.RoleMap({}, "codex1")),
              patch.object(agent_accounts, "codex_account_home", return_value=agent_accounts.CodexHomeHoldingLogin(
                  "codex1", self.home / ".codex1", "fixture@notexample.com"))):
            code, output, error = self.run_cli("--detail")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("live-identity", output)
        self.assertIn("Live director", output)
        self.assertIn("claude2", output)
        self.assertIn("Codex workers: codex1", output)
        self.assertIn("on refusal: codex3", output)
        self.assertTrue(output.splitlines()[0].startswith("| Folder"))




    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_renders_requested_pending_confirmed_per_worker_and_failed_reason(self) -> None:
        common = moves.MoveCommon(at="2026-10-14T12:00:00+00:00", tool="codex", subject="workers", move_id="move-one")
        request: moves.RequestedMove = {**common, "kind": "requested", "from": "codex1", "to": "codex3",
            "why": "weekly refusal", "scope": "group", "window": "weekly", "reset": "2026-10-16T12:00:00+00:00"}
        moves.append_move(request)
        moves.append_move(moves.ConfirmedMove(**common, kind="confirmed", home=str(self.home / ".codex3"), worker="worker-a", run="run-one"))
        moves.append_move(moves.ConfirmedMove(**common, kind="confirmed", home=str(self.home / ".codex3"), worker="worker-b", run="run-one"))
        failed: moves.RequestedMove = {**request, "move_id": "failed-move", "subject": "claude-session: Director", "tool": "claude", "scope": "session"}
        moves.append_move(failed)
        moves.append_move(moves.FailedMove(at=common["at"], move_id="failed-move", subject="claude-session: Director", tool="claude",
            kind="failed", reason="still on claude1"))
        moves.append_move({**request, "move_id": "pending-move", "subject": "waiting-session: Waiting"})
        _, output, _ = self.run_cli("--detail")
        self.assertIn("confirmed", output)
        self.assertIn("worker-a", output)
        self.assertIn("worker-b", output)
        self.assertIn("still on claude1", output)
        self.assertIn("pending", output)
        self.assertIn("2026-10-14 05:00", output)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_limits_move_readout_to_last_ten_entries(self) -> None:
        for index in range(12):
            moves.append_move(moves.FailedMove(at="2026-10-14T12:00:00+00:00", tool="claude",
                subject=f"session-{index}", move_id=f"move-{index}", kind="failed", reason=f"failure-{index}"))
        _, output, _ = self.run_cli("--detail")
        self.assertNotIn("session-0:", output)
        self.assertNotIn("session-1:", output)
        for index in range(2, 12):
            self.assertIn(f"session-{index}", output)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_renders_wait_end_no_room_and_room_again_in_user_zone(self) -> None:
        common = moves.MoveCommon(at="2026-10-14T12:00:00+00:00", tool="claude", subject="director: Director", move_id="wait-one")
        moves.append_move(moves.WaitedMove(**common, kind="waited", window="five_hour", reset="2026-10-14T12:19:00+00:00"))
        moves.append_move(moves.WaitEndedMove(**common, kind="wait ended"))
        room: moves.MoveCommon = {**common, "move_id": "room-one"}
        moves.append_move(moves.NoRoomMove(**room, kind="no room", earliest_reset="2026-10-15T12:00:00+00:00"))
        moves.append_move(moves.RoomAgainMove(**room, kind="room again", label="claude3"))
        _, output, _ = self.run_cli("--detail")
        self.assertIn("waited until 2026-10-14T05:19", output)
        self.assertIn("wait ended", output)
        self.assertIn("no room until 2026-10-15T05:00", output)
        self.assertIn("room again: claude3", output)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_shows_sessions_workers_and_moves_only_with_detail(self) -> None:
        _ = self.workers_fixture()
        from scripts.message import sessions
        self.login_directory("claude2", "main@example.invalid", default=True)
        owner = sessions.SessionRecord(pid=12345, sessionId="live-identity", name="Live director",
            messagingSocketPath="/fixture.sock", updatedAt=1, tmux="", formerNames=[])
        moves.append_move(moves.FailedMove(at="2026-10-14T12:00:00+00:00", tool="claude",
            subject="moved-session", move_id="move-one", kind="failed", reason="still on claude1"))
        # Each run stores a usage reading at the current time; the two outputs must match.
        with (patch.object(accounts, "datetime", RoleWriteTime),
              patch.object(sessions, "live_sessions", return_value=[owner]),
              patch.object(sessions, "running_sessions", return_value=[owner]),
              patch.object(import_module("scripts.message.sessions"), "live_sessions", return_value=[owner]),
              patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(self.main_dir))):
            summary = self.run_cli()
            detail = self.run_cli("--detail")
        self.assertEqual((summary[0], summary[2], detail[0], detail[2]), (0, "", 0, ""))
        for line in ("session live-identity (Live director)", "Codex workers:", "moved-session: failed"):
            self.assertNotIn(line, summary[1])
            self.assertIn(line, detail[1])
        self.assertEqual(detail[1].splitlines()[:len(summary[1].splitlines())], summary[1].splitlines())
        self.assertEqual(self.run_cli("--detail", "placement"), (1, "", "--detail goes only with no action\n"))

    def status_rows(self) -> list[tuple[str, ...]]:
        """The status table's rows after its heading, each a tuple of its cells, then nothing else."""
        result, stdout, stderr = self.run_cli("status")
        self.assertEqual((result, stderr), (0, ""))
        table = [line for line in stdout.split("\n\n")[0].splitlines() if line.startswith("|")]
        self.assertEqual(
            [cell.strip() for cell in table[0].strip("|").split("|")],
            ["Folder", "Label", "Role", "Weekly left", "Weekly resets", "On credits", "Credits left", "Read", "Login ends"],
        )
        self.assertEqual(stdout.splitlines()[0], table[0])
        rows = [tuple(cell.strip() for cell in line.strip("|").split("|")) for line in table[2:]]
        for row in rows:
            self.assertEqual(len(row), len(accounts.TABLE_HEADINGS))
        return rows

    def test_stored_json_counts_local_members_per_account_and_role_without_discovery(self) -> None:
        self.assert_stored_role_counts("unit marks")

    def test_stored_role_counts_follow_retained_unit_references_after_clear(self) -> None:
        self.assert_stored_role_counts("cleared unit marks")

    def test_stored_role_counts_follow_retained_unit_references_after_clear_without_marks(self) -> None:
        self.assert_stored_role_counts("cleared staff identity")

    def test_stored_role_counts_resolve_a_unit_with_only_its_staff_identity(self) -> None:
        self.assert_stored_role_counts("staff identity")

    def test_stored_role_counts_skip_damaged_launch_history_and_keep_loading(self) -> None:
        self.assert_stored_role_counts("damaged history")

    def test_stored_role_counts_keep_valid_siblings_of_an_empty_launch_entry(self) -> None:
        self.assert_stored_role_counts("damaged sibling")

    def test_stored_role_counts_skip_a_newer_launch_with_a_non_string_config_dir(self) -> None:
        self.assert_stored_role_counts("damaged folder")

    def test_stored_role_counts_keep_a_unit_without_legacy_launch_flags(self) -> None:
        self.assert_stored_role_counts("legacy flags")

    def test_stored_role_counts_treat_unknown_claude_activity_as_idle(self) -> None:
        self.assert_stored_role_counts("unknown status")

    def test_stored_role_counts_use_the_native_current_session_without_a_launch_record(self) -> None:
        self.assert_stored_role_counts("native session")

    def test_missing_or_unreadable_staff_supplies_no_group_members(self) -> None:
        from scripts.production import staff
        from scripts.herdr import pane_launch
        from scripts.agents import inventory
        read = cast(Callable[[], accounts.LocalRoleSessions],
                    getattr(accounts, "_local_session_counts"))
        records = self.root / "private-records"
        records.mkdir()
        owner = sessions.SessionRecord(pid=991101, sessionId="runner", name="runner", status="busy",
            messagingSocketPath="/private.sock", updatedAt=1, tmux="", formerNames=[])
        for missing in (True, False):
            failure = staff.StaffUnreadable("private staff unavailable")
            if missing:
                failure.__cause__ = FileNotFoundError("private file absent")
            with (self.subTest(missing=missing),
                  patch.object(staff, "local_snapshot", side_effect=failure),
                  patch.object(pane_launch, "record_directory", return_value=records),
                  patch.object(sessions, "live_sessions", return_value=[owner]),
                  patch.object(sessions, "running_sessions", return_value=[owner]),
                  patch.object(inventory, "showrunner_registrations", return_value=inventory.ShowrunnerRegistrations((
                      inventory.ShowrunnerRegistration("runner", "runner", ""),))),
                  patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(self.main_dir)),
                  redirect_stderr(io.StringIO()) as errors):
                counts = read().counts
            self.assertEqual(counts, {})
            self.assertEqual(errors.getvalue(), "" if missing else
                             "accounts: unit counts are incomplete: private staff unavailable\n")

    def assert_stored_role_counts(self, evidence: Literal[
        "unit marks", "staff identity", "damaged history", "damaged sibling", "damaged folder", "legacy flags",
        "cleared unit marks", "cleared staff identity", "unknown status", "native session",
    ]) -> None:
        from scripts.message import sessions
        from scripts.agents import inventory
        from scripts.herdr import pane_launch
        from scripts.production import staff
        from scripts.production.staff_test_support import unit_membership, fixture_runtime_id

        _ = cast(object, self.enterContext(patch.dict(os.environ, {"STAFF_FILE": str(self.root / "staff.json")})))
        members = {name: unit_membership("fixture", name) for name in ("a", "b", "c")}
        members["a"] = staff.set_worktree(members["a"].id,
            staff.PresentWorktree(remote.local_machine(), self.root), expected=members["a"].worktree)

        self.login_directory("claude1", "units@notexample.com")
        self.login_directory("claude2", "runners@notexample.com")
        self.write_note("codex1", "workers@notexample.com")
        self.codex_login("workers@notexample.com", self.home / ".codex1")
        self.write_note("codex2", "spare@notexample.com")
        self.codex_login("spare@notexample.com", self.home / ".codex2")
        configuration = accounts.accounts_config_file()
        configuration.parent.mkdir(parents=True, exist_ok=True)
        _ = configuration.write_text('{"workers": "codex1"}')
        records = self.root / "pane-records"
        records.mkdir()
        owners: list[sessions.SessionRecord] = []
        launches: dict[str, pane_launch.PaneLaunch] = {}
        for pane, label, unit in (("unit-a", "claude1", "a"), ("unit-b", "claude1", "b"),
                                  ("runner-a", "claude2", ""), ("runner-b", "claude1", ""),
                                  ("stopped", "claude1", "c"), ("plain", "claude1", "")):
            identity = pane
            marked = {"SHOWRUNNER_UNIT_ID": unit} if unit else {}
            if unit:
                identity = members[unit].current_session
            if evidence == "staff identity" and unit:
                # No unit mark: the session id is the row's current session.
                identity, marked = members[unit].current_session, {}
            stored_identity = identity
            if evidence in ("cleared unit marks", "cleared staff identity") and unit:
                stored_identity = members[unit].id
                current = staff.update_current_session(members[unit].current_session,
                    staff.StaffId(fixture_runtime_id("account-clear-" + unit)))
                identity = current.current_session
                if evidence == "cleared staff identity":
                    marked = {}
            launches[identity] = pane_launch.NativePaneLaunch(pane_id=identity, session_id=stored_identity,
                config_dir=str(self.home / ("." + label)), cwd=str(self.root), name=identity,
                model="", remote_control=False, flags_read=True, written_at="2026-10-01T00:00:00Z",
                environment=marked)
            if pane != "stopped":
                owners.append(sessions.SessionRecord(pid=12345 + len(owners), sessionId=identity, name=identity,
                    messagingSocketPath="/fake.sock", updatedAt=1, tmux="", formerNames=[]))
                state = {"unit-a": "busy", "unit-b": "shell", "runner-a": "idle"}.get(pane)
                if state is not None:
                    owners[-1]["status"] = state
                elif evidence == "unknown status":
                    owners[-1]["status"] = "unrecognized"
        # A repeated registry identity is still one session.
        owners.append(owners[0])
        history: dict[str, object] = {key: launch for key, launch in launches.items()
            if evidence != "native session" or key not in {row.current_session for row in members.values()}}
        if evidence == "legacy flags":
            history[members["a"].current_session] = {key: value for key, value in launches[members["a"].current_session].items() if key != "flags_read"}
        elif evidence == "damaged sibling":
            history["broken-pane"] = {}
        elif evidence == "damaged folder":
            damaged: dict[str, object] = dict(launches[members["a"].current_session])
            damaged.update(config_dir=[], written_at="2026-10-02T00:00:00Z")
            history["broken-pane"] = damaged
        _ = (records / "fixture.json").write_text(json.dumps(history))
        if evidence == "damaged history":
            _ = (records / "damaged.json").write_text('{"broken-pane": {}}')
        from scripts.herdr import pane_reader, herdr, worker_panes
        from scripts.production.staff_test_support import fixture_worker
        world = pane_move_fixture()
        world.bind_process_root(self)
        world.add(members["a"], "w1:p0")
        for index in range(4):
            child = fixture_worker(f"codex-{index}", members["a"].id,
                                   backend=staff.CodexBackend(self.home / ".codex1"))
            world.add(child, f"w1:p{index + 1}", family="codex")
            if index < 2:
                world.locations[f"w1:p{index + 1}"]["agent_status"] = "working"
        for identity in ("runner-a", "runner-b"):
            _ = fixture_member("showrunner", name=identity, runtime_id=fixture_runtime_id(identity))
        stored = staff.local_snapshot()
        membership = replace(stored, rows=tuple(
            replace(row, current_session=staff.StaffId(row.name)) if row.name in ("runner-a", "runner-b") else row
            for row in stored.rows))
        runners = inventory.ShowrunnerRegistrations((
            inventory.ShowrunnerRegistration("runner-a", "runner-a", ""),
            inventory.ShowrunnerRegistration("runner-b", "runner-b", ""),
        ))
        # unit-b's `shell` record counts as busy: its turn ended while a background command runs.
        units = accounts.RoleSessionCountsDocument(busy=2, idle=0, paused=0, exited=1, total=3)
        runners_count = accounts.RoleSessionCountsDocument(busy=0, idle=1, paused=0, exited=0, total=1)
        selected_runners = accounts.RoleSessionCountsDocument(busy=0, idle=1, paused=0, exited=1, total=2)
        no_producers = accounts.RoleSessionCountsDocument(busy=0, idle=0, paused=0, exited=0, total=0)
        cases: tuple[tuple[str, dict[str, tuple[list[str], list[accounts.RoleSessionCountsDocument]]]], ...] = (
            ("claude2", {"claude1": (["units", "showrunners"], [units, runners_count]),
                         "claude2": (["showrunners", "producers"], [selected_runners, no_producers])}),
            ("claude1", {"claude1": (["units", "showrunners", "producers"], [units, selected_runners, no_producers]),
                         "claude2": (["showrunners"], [runners_count])}),
        )
        def live_directory(pid: int) -> account.ConfiguredClaudeFolder:
            identity = next(owner["sessionId"] for owner in owners if owner["pid"] == pid)
            entry = launches[identity]
            assert "config_dir" in entry
            return account.ConfiguredClaudeFolder(Path(entry["config_dir"]))

        retained_bytes = (records / "fixture.json").read_bytes()
        for runner_label, expected in cases:
            _ = accounts.set_group_account("units", "claude1", why="fixture")
            _ = accounts.set_group_account("showrunners", runner_label, why="fixture")
            with (self.subTest(runner_label=runner_label),
                  patch.object(sessions, "running_sessions", return_value=owners),
                  patch.object(staff, "local_snapshot", return_value=membership),
                  patch.object(pane_launch, "record_directory", return_value=records),
                  patch.object(accounts, "_session_config_dir", side_effect=live_directory),
                  # Even on a client machine, counts use only the retained local record.
                  patch.object(staff, "snapshot", side_effect=AssertionError("no owner fetch")),
                  patch.object(inventory, "showrunner_registrations", return_value=runners),
                  patch.object(worker_panes, "_client", return_value=world),
                  patch.object(pane_reader, "native_process", side_effect=world.native_process),
                  patch.object(herdr, "_startup_processes", side_effect=world.descendants),
                  patch.object(subprocess, "run", side_effect=AssertionError("no process or network discovery")),
                  patch.object(subprocess, "Popen", side_effect=AssertionError("no process or network discovery"))):
                code, text, error = self.run_cli("status", "--stored", "--json")
            self.assertEqual((code, error), (0, ""))
            document = cast(accounts.StatusDocument, json.loads(text))
            values = {row["label"]: (row["roles"], row["role_counts"]) for row in document["accounts"]}
            self.assertEqual(values, {**expected, "codex1": (["workers"], [{"busy": 2, "paused": 0, "exited": 0, "idle": 2, "total": 4}]), "codex2": (["spare"], [None])})
            self.assertIn(str(records / "fixture.json"), document["session_inputs"])
            self.assertEqual((records / "fixture.json").read_bytes(), retained_bytes)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_producer_counts_use_process_accounts_and_separate_roles(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.production import session_staff

        for label in ("codex1", "codex2"):
            self.write_note(label, label + "@example.invalid")
            self.codex_login(label + "@example.invalid", self.home / ("." + label))
        machine = cast(Callable[[], str], getattr(accounts, "_session_counts_machine"))()
        codex = fixture_member("test_producer", name="i1716-fixture-codex")
        paused = replace(fixture_member("test_producer", name="i1716-fixture-paused"),
                         paused=staff.Paused("now", "user", "hold"))
        stopped = replace(fixture_member("test_producer", name="i1716-fixture-stopped"),
                          home=staff.SessionHome(self.home / ".codex1"))
        remote_member = replace(fixture_member("test_producer", name="i1716-fixture-remote"),
                               doc=staff.LiveDoc(remote.other_machine(), self.root / "remote.md"))
        unmapped = fixture_member("test_producer", name="i1716-fixture-unmapped")
        runner = fixture_member("showrunner", name="fixture-runner")
        membership = staff.StaffSnapshot((codex, paused, stopped, remote_member, unmapped, runner))
        registry = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf",
                                  {'roles': {'producer': 'codex:gpt-test:high'}})
        live = [sessions.SessionRecord(pid=990902, sessionId=runner.current_session,
            name=runner.name, messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status="busy")]
        before = Path(os.environ["STAFF_FILE"]).read_bytes()
        with (patch.dict(os.environ, {"CONF_DIR": str(registry.parent), "PATH": MODELS_RESOLVER_PATH}),
              patch.object(staff, "local_snapshot", return_value=membership),
              patch.object(sessions, "running_sessions", return_value=live),
              patch.object(pane_launch, "record_directory", return_value=self.root / "private-launches"),
              patch.object(session_staff, "pane_parents", return_value=()),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
              patch.object(accounts, "_session_counts_machine", return_value=machine),
              patch.object(accounts, "_session_config_dir",
                           return_value=account.ConfiguredClaudeFolder(self.home / ".claude4")),
              patch.object(agent_accounts, "observe_workers_home", return_value=agent_accounts.NoWorkersHome("unmapped fixture")),
              patch.object(accounts, "_local_codex_processes", return_value={
                  codex.current_session: accounts.CodexRoleProcess(990903, "idle"),
                  paused.current_session: accounts.CodexRoleProcess(990904, "busy"),
                  remote_member.current_session: accounts.CodexRoleProcess(990905, "busy")}),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(self.home / ".codex2"))):
            read_sessions = cast(Callable[[accounts.GroupAccounts], accounts.LocalRoleSessions],
                                 getattr(accounts, "_read_local_role_sessions"))
            observed = read_sessions({"showrunners": "claude1"})
        self.assertEqual(observed.counts, {
            (self.home / ".claude4", "showrunners"): {runner.current_session: "busy"},
            (self.home / ".codex2", "test_producer"): {codex.current_session: "idle", paused.current_session: "paused"}})
        self.assertEqual({member.session_id for member in observed.members["showrunners"]}, {runner.current_session})
        self.assertEqual(observed.members["producers"], [])
        self.assertEqual(observed.native_account_problems, ())
        publish = cast(Callable[[dict[tuple[Path, str], dict[str, session_state.SessionState]]], accounts.MachineSessionCounts],
                       getattr(accounts, "_session_counts_document"))
        document = publish(observed.counts)
        decoded = decode_session_counts(json.dumps(document), machine)
        self.assertNotIn("codex2", decoded["accounts"])
        self.assertEqual(Path(os.environ["STAFF_FILE"]).read_bytes(), before)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_board_and_group_move_share_staff_membership_and_the_live_process_account(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.agents import inventory
        from scripts.production.staff_test_support import unit_membership

        for label in ("claude2", "claude4"):
            self.login_directory(label, label + "@example.invalid")
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"PATH": MODELS_RESOLVER_PATH})))
        cases: tuple[tuple[staff.Kind, accounts.ClaudeGroup, str, str, str], ...] = (
            ("unit", "units", "claude", "", ""), ("producer", "producers", "claude", "", ""),
            ("producer", "producers", "codex", "", ""),
            ("unit", "units", "claude", "live", ""), ("unit", "units", "claude", "stopped", ""),
            ("unit", "units", "claude", "", "paused"),
            ("showrunner", "showrunners", "claude", "", "paused"),
            ("unit", "units", "claude", "", "wrapped"),
            ("showrunner", "showrunners", "claude", "", "retired"),
            ("unit", "units", "claude", "", "remote document"),
            ("showrunner", "showrunners", "claude", "", "remote worktree"),
            ("producer", "producers", "claude", "", "paused"))
        for kind, group, family, missing_settings, state in cases:
            with self.subTest(kind=kind, family=family, missing_settings=missing_settings, state=state):
                profile = "claude:opus:max" if family == "claude" else "codex:gpt-test:high"
                _ = write_registry(registry, {"roles": {"producer": None if missing_settings else profile}})
                member = (unit_membership("fixture", "models") if kind == "unit" else
                    fixture_member(kind, name=kind + "-" + family))
                if state == "paused":
                    member = replace(member, paused=staff.Paused("now", "user", "hold"))
                elif state == "wrapped":
                    member = replace(member, doc=staff.WrappedDoc("natedev", self.root / "plan.md"))
                elif state == "retired":
                    member = replace(member, worktree=staff.RemovedWorktree("natedev", self.root))
                elif state == "remote document":
                    member = replace(member, doc=staff.LiveDoc("mac", self.root / "plan.md"))
                elif state == "remote worktree":
                    member = replace(member, worktree=staff.PresentWorktree("mac", self.root))
                checked_groups_file(accounts.groups_file()).unlink(missing_ok=True)
                _ = accounts.set_group_account(group, "claude2", why="fixture")
                records = self.root / "member-launches"
                records.mkdir(exist_ok=True)
                launch = pane_launch.NativePaneLaunch(pane_id="models-pane", session_id=member.id,
                    config_dir=str(self.home / ".claude2"), cwd=str(self.root), name=member.name,
                    model="", remote_control=False, environment={}, flags_read=True, written_at="2026-11-05T06:00:00Z")
                _ = (records / "fixture.json").write_text(json.dumps({"models-pane": launch}))
                owner = sessions.SessionRecord(pid=990901, sessionId=member.current_session, name=member.name,
                    messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status="busy")
                members = [member]
                live = [owner]
                if missing_settings:
                    invalid = fixture_member("producer", name="excluded-producer")
                    members.append(invalid)
                    if missing_settings == "live":
                        live.append(sessions.SessionRecord(pid=990902, sessionId=invalid.current_session, name=invalid.name,
                            messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status="busy"))
                membership = staff.StaffSnapshot(tuple(members))
                with (patch.object(staff, "local_snapshot", return_value=membership),
                      patch.object(sessions, "running_sessions", return_value=live),
                      patch.object(pane_launch, "record_directory", return_value=records),
                      patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(self.home / ".claude4")),
                      patch.object(inventory, "listing", side_effect=AssertionError("timer membership was read")),
                      patch.object(accounts, "move_sessions", side_effect=AssertionError("preview moved a session"))):
                    reading = accounts.read_status(source=accounts.StoredUsageOnly())
                    with (redirect_stderr(io.StringIO()) as errors,
                          patch.object(session_state, "running_detached_work",
                                       side_effect=AssertionError("move read board activity"))):
                        result = accounts.move_group(group, "claude2", dry_run=True)
                    if kind == "producer":
                        runners = accounts.move_group("showrunners", "claude2", dry_run=True)
                        self.assertIsInstance(runners, accounts.GroupMoveDryRun)
                        assert isinstance(runners, accounts.GroupMoveDryRun)
                        self.assertEqual(runners.session_ids, ())
                    unproved = result
                    if state:
                        with patch.object(accounts, "_session_config_dir", return_value=account.ProcessEnvironmentUnread("fixture")):
                            unproved = accounts.move_group(group, "claude2", dry_run=True)
                if missing_settings:
                    self.assertEqual(len(errors.getvalue().splitlines()), 1)
                    self.assertIn("producers: producer_defaults.model: no configured assigned model", errors.getvalue())
                else:
                    self.assertEqual(errors.getvalue(), "")
                document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                rows = {row["label"]: row for row in document["accounts"]}
                board_role = "producers" if kind == "producer" else group
                visible_roles = [] if kind == "producer" and family == "codex" else [board_role]
                self.assertEqual(rows["claude4"]["roles"], visible_roles)
                if state == "paused":
                    self.assertEqual(rows["claude4"]["role_counts"], [{"busy": 0, "paused": 1, "exited": 0, "idle": 0, "total": 1}])
                else:
                    self.assertEqual(rows["claude4"]["role_counts"],
                                     [{"busy": 1, "paused": 0, "exited": 0, "idle": 0, "total": 1}] * len(visible_roles))
                selected_roles = [group, "producers"] if group == "showrunners" else [group]
                self.assertEqual(rows["claude2"]["roles"], selected_roles)
                self.assertEqual(rows["claude2"]["role_counts"],
                                 [{"busy": 0, "paused": 0, "exited": 0, "idle": 0, "total": 0}] * len(selected_roles))
                self.assertIsInstance(result, accounts.GroupMoveDryRun)
                assert isinstance(result, accounts.GroupMoveDryRun)
                if kind == "producer" and state == "paused":
                    self.assertEqual(result.session_ids, ())
                else:
                    self.assertEqual(result.session_ids, (member.current_session,) if family == "claude" else ())
                if family == "claude" and not (kind == "producer" and state == "paused"):
                    self.assertIn(f"{member.name}: {member.current_session} · stop, then resume on claude2 (from claude4)", result.lines)
                if state:
                    self.assertIsInstance(unproved, accounts.GroupMoveDryRun)
                    assert isinstance(unproved, accounts.GroupMoveDryRun)
                    self.assertEqual(unproved.session_ids, result.session_ids)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_denied_session_registry_keeps_unobserved_members_unknown(self) -> None:
        from scripts.production.staff_test_support import unit_membership

        member = unit_membership("fixture", "unobserved")
        self.login_directory("claude2", "claude2@example.invalid")
        _ = accounts.set_group_account("units", "claude2", why="fixture")
        registry_path = self.root / "denied-sessions"
        registry_path.mkdir()
        iterdir = Path.iterdir

        def list_folder(path: Path) -> Iterator[Path]:
            if path == registry_path:
                raise PermissionError(path)
            return iterdir(path)

        read_sessions = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        with (patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(registry_path)}),
              patch.object(Path, "iterdir", new=list_folder),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK)):
            observed = read_sessions({"units": "claude2"}, include_workers=False)
            status = accounts.read_status(source=accounts.StoredUsageOnly())
            published_code, published, published_error = self.run_cli("session-counts-read")
        self.assertNotIn((self.home / ".claude2", "units"), observed.counts)
        self.assertIn(f"session {member.current_session} ({member.name}): claude2; unknown", observed.session_lines)
        self.assertIn(str(registry_path), observed.inputs)
        table = accounts.render_status_table(status)
        self.assertIn("units ✓ unknown", table)
        self.assertNotIn("units ✓ 0", table)
        document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(status)))
        row = next(row for row in document["accounts"] if row["label"] == "claude2")
        self.assertEqual(row["role_counts"][row["roles"].index("units")],
                         {"state": "unknown", "reason": "Claude session registry unreadable"})
        self.assertEqual(document["board"]["rows"][-1]["cells"]["total"][0]["text"], "unknown")
        for direction in ("total", "total-reverse"):
            order = accounts.account_board_sort_orders(status, document["board"])[direction]
            self.assertEqual([entry["index"] for entry in order], [0])
        self.assertEqual((published_code, published_error), (0, ""))
        local = "mac" if remote.other_machine() == "natedev" else "natedev"
        self.assertIs(decode_session_counts(published, local).get("claude_registry_unreadable"), True)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_spare_accounts_report_unknown_total_only_for_a_local_registry_fault(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        self.codex_login("spare@example.invalid", self.home / ".codex1")
        registry_path = self.root / "denied-sessions"
        registry_path.mkdir()
        iterdir = Path.iterdir

        def list_folder(path: Path) -> Iterator[Path]:
            if path == registry_path:
                raise PermissionError(path)
            return iterdir(path)

        peer = remote.other_machine()
        for denied_machine in ("local", "peer"):
            with self.subTest(denied_machine=denied_machine):
                peer_counts: accounts.MachineSessionCounts = {
                    "machine": peer, "at": datetime.now(timezone.utc).isoformat(), "accounts": {}}
                if denied_machine == "peer":
                    peer_counts["claude_registry_unreadable"] = True
                atomic_file.write_text_atomic(session_counts_cache(), json.dumps(peer_counts))
                directory = registry_path if denied_machine == "local" else sessions.sessions_dir()
                with (patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(directory)}),
                      patch.object(Path, "iterdir", new=list_folder),
                      patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK)):
                    status = accounts.read_status(source=accounts.StoredUsageOnly())
                table = accounts.render_status_table(status)
                self.assertIn("spare", table)
                local = "mac" if peer == "natedev" else "natedev"
                expected = (f"{local}: Claude session registry unreadable. Claude session counts are unknown."
                            if denied_machine == "local"
                            else f"{peer} Claude sessions unreadable: Claude counts are {local} only")
                self.assertIn(expected, table)
                document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(status)))
                self.assertEqual([row["roles"] for row in document["accounts"]], [["spare"]])
                self.assertEqual(document["problems"].count(expected), 1)
                cells = document["board"]["rows"][-1]["cells"]
                self.assertEqual(cells["label"][0]["text"], "total")
                total = "unknown" if denied_machine == "local" else "0"
                self.assertEqual(cells["total"][0]["text"], total)
                for column in ("busy", "idle", "paused", "exited"):
                    self.assertEqual(cells[column][0]["text"], "" if denied_machine == "local" else "0")
                model_totals = accounts.models_board(status, {}).rows[-1]["cells"]
                self.assertEqual([model_totals[column][0]["text"] for column in accounts.MODEL_COUNT_COLUMNS],
                                 [total] * len(accounts.MODEL_COUNT_COLUMNS))

    def test_models_board_keeps_document_job_totals_when_the_claude_registry_is_unreadable(self) -> None:
        model = accounts.ObservedSessionModel("gpt-6.2-sol", "high")
        roles = ("designer", "reviewer")
        names = {"designer": ("design-job",), "reviewer": ("review-job",)}
        row = replace(SharedStatusDocumentTests().row(), label="codex1", roles=roles,
                      role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),) * len(roles),
                      models_by_role={role: Counter({model: 1}) for role in roles},
                      model_names_by_role={role: {model: accounts.ModelSessionNames(list(names[role]))}
                                           for role in roles})
        reading = accounts.StatusReading((row,), (), (), timezone.utc, datetime.now(timezone.utc),
                                         claude_registry_unreadable=True)
        summary = accounts.models_board(reading, {}).rows[-1]
        self.assertEqual([summary["cells"][role][0]["text"] for role in roles], ["1", "1"])
        self.assertEqual(summary["session_names"], names)
        for column in accounts.MODEL_COUNT_COLUMNS:
            self.assertEqual(summary["cells"][column][0]["text"], "unknown")

    def test_unreadable_peer_registry_keeps_local_claude_counts_known(self) -> None:
        local = accounts.RoleSessionCounts(1, 2, 0, 0)
        row = replace(SharedStatusDocumentTests().row(), label="claude1", tool="claude",
                      roles=("units",), role_counts=(local,))
        now = datetime.now(timezone.utc)
        peer = "mac"
        publish = cast(Callable[..., accounts.MachineSessionCounts], getattr(accounts, "_session_counts_document"))
        folder = self.home / ".claude1"
        members: dict[tuple[Path, str], dict[str, session_state.SessionState]] = {(folder, "units"): {"unit": "busy"}}
        models = {(folder, "unit"): accounts.ObservedSessionModel("claude-opus-5-5", "high")}
        unreadable = publish(members, models=models, claude_registry_unreadable=True)
        self.assertEqual(unreadable["accounts"], {})
        self.assertNotIn("models", unreadable)
        document = publish(members, models=models)
        document.update(machine=peer, at=now.isoformat(), claude_registry_unreadable=True)
        atomic_file.write_text_atomic(session_counts_cache(), json.dumps(document))
        with patch.object(remote, "other_machine", return_value=peer):
            counts = machine_role_counts((row,), now)
        rows, problems = counts.rows, counts.problems
        self.assertFalse(counts.claude_registry_unreadable)
        self.assertEqual(rows[0].role_counts, (local,))
        self.assertEqual(set(rows[0].role_counts_by_machine), {"natedev"})
        self.assertEqual(problems, ("mac Claude sessions unreadable: Claude counts are natedev only",))

    def test_model_cells_name_counted_sessions_from_the_existing_scan(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.production import session_staff
        from scripts.production.staff_test_support import fixture_worker

        showrunner = fixture_member("showrunner", name="suite-runner")
        unit = fixture_member("unit", name="suite-unit", parent=showrunner.id)
        registry_named = replace(fixture_member("unit", name="registry-unit", parent=showrunner.id), name="")
        unnamed = replace(fixture_member("unit", name="unnamed-unit", parent=showrunner.id), name="")
        worker = fixture_worker("suite-worker", unit.id)
        producer = fixture_member("producer", name="suite-producer")
        members = (producer, showrunner, unit, registry_named, unnamed, worker)
        lives = [sessions.SessionRecord(pid=900 + index, sessionId=member.current_session,
            name=registry_name, messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status="busy")
            for index, (member, registry_name) in enumerate(zip(members,
                ("old-producer", "old-runner", "old-unit", "A registry name", "", "old-worker"), strict=True))]
        lives.append(sessions.SessionRecord(pid=999, sessionId="unassigned", name="unassigned",
            messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], procStart="verified-start"))
        first_start = datetime(2026, 11, 15, tzinfo=timezone.utc)

        def started_at(_pid: int, identity: str) -> datetime:
            return first_start if identity == "verified-start" else first_start + timedelta(minutes=1)

        folder = self.home / ".claude1"
        known = accounts.ObservedSessionModel("claude-opus-5-5", "high")
        observe = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        count = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                     getattr(accounts, "_count_role_sessions"))
        configuration = models_registry.LaunchSettings("claude", known.model, known.effort, "")
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(members)) as staff_read,
              patch.object(sessions, "running_sessions", return_value=lives),
              patch.object(sessions, "read_registry", wraps=sessions.read_registry) as registry_read,
              patch.object(pane_launch, "record_directory", return_value=self.root / "no-launches"),
              patch.object(session_staff, "pane_parents", return_value=()),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
              patch.object(accounts, "producer_settings", return_value=configuration),
              patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(folder)),
              patch.object(accounts, "session_started_at", new=started_at),
              patch.object(codex_daemon, "read_daemons", return_value=[]),
              patch.object(accounts.SessionModelReader, "claude", side_effect=[
                  known, known, known, known, accounts.SessionModelUnknown(), known]) as model_read):
            observed = observe({}, include_models=True, include_session_starts=True)
        staff_read.assert_called_once_with()
        registry_read.assert_called_once_with(dependencies=ANY)
        self.assertEqual(model_read.call_count, len(members))
        row = replace(SharedStatusDocumentTests().row(), label="claude1", tool="claude", folder=str(folder))
        rows, _ = count((row,), observed)
        self.assertEqual(rows[0].running_since, first_start)
        board = accounts.models_board(accounts.StatusReading(rows, (), (), timezone.utc, datetime.now(timezone.utc)), {})
        short_id = unnamed.current_session[:8]
        model, unknown, total = board.rows
        self.assertEqual(model.get("session_names"), {
            "producers": (producer.name,), "showrunners": (showrunner.name,), "units": ("A registry name", unit.name),
            "workers": (worker.name,), "total": ("A registry name", producer.name, showrunner.name, unit.name, worker.name),
        })
        self.assertEqual(unknown.get("session_names"), {"units": (short_id,), "total": (short_id,)})
        self.assertEqual(total.get("session_names", {}).get("units"),
                         tuple(sorted((unit.name, "A registry name", short_id), key=str.casefold)))

        with patch.object(accounts, "_local_session_counts", return_value=observed), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(accounts.main(["session-counts-read"]), 0)
        machine = "mac" if remote.other_machine() == "natedev" else "natedev"
        published = decode_session_counts(output.getvalue(), machine)
        self.assertEqual(published.get("models", {}).get("claude1", {}).get("units"), [
            {"model": known.model, "effort": known.effort, "count": 2, "names": [unit.name, "A registry name"]},
        ])
        self.assertEqual(published.get("unknown_model_names"), {"claude1": {"units": [short_id]}})

    def test_peer_models_and_names_do_not_change_local_model_cells(self) -> None:
        now = datetime.now(timezone.utc)
        local = accounts.ObservedSessionModel("claude-opus-5-5", "high")
        row = replace(SharedStatusDocumentTests().row(), label="claude1", tool="claude", roles=("units",),
                      role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),),
                      models_by_role={"units": Counter({local: 1})},
                      model_names_by_role={"units": {local: accounts.ModelSessionNames(["local unit"])}})
        counts = {"busy": 3, "idle": 0, "paused": 0, "exited": 0, "total": 3}
        model = {"model": "claude-opus-5-5", "effort": "high", "count": 2}
        cases: tuple[dict[str, object], ...] = (
            {"models": {"claude1": {"units": [{**model, "names": ["peer unit"]}]}},
             "unknown_model_names": {"claude1": {"units": ["other peer unit"]}}},
            {"models": {"claude1": {"units": [model]}}},
            {},
            {"models": {"claude1": {"units": [{**model, "names": ["peer unit", "\ud800"]}]}},
             "unknown_model_names": {"claude1": {"units": ["\udfff"]}}},
        )
        expected_board = accounts.models_board(accounts.StatusReading((row,), (), (), timezone.utc, now), {})
        with patch.object(remote, "other_machine", return_value="mac"):
            for payload in cases:
                with self.subTest(payload=payload):
                    _ = session_counts_cache().parent.mkdir(parents=True, exist_ok=True)
                    _ = session_counts_cache().write_text(json.dumps({"machine": "mac", "at": now.isoformat(),
                        "accounts": {"claude1": {"units": counts}}, **payload}), encoding="utf-8")
                    combined = machine_role_counts((row,), now)
                    self.assertEqual(combined.rows[0].models_by_role, row.models_by_role)
                    self.assertEqual(combined.rows[0].model_names_by_role, row.model_names_by_role)
                    board = accounts.models_board(accounts.StatusReading(combined.rows, (), (), timezone.utc, now), {})
                    self.assertEqual(board, expected_board)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_partial_move_counts_actual_accounts_and_stopped_members_once(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.agents import inventory
        from scripts.production.staff_test_support import unit_membership

        for label in ("claude2", "claude4"):
            self.login_directory(label, label + "@example.invalid")
        members = [unit_membership("fixture", name) for name in ("a", "b", "c", "down")]
        _ = accounts.set_group_account("units", "claude2", why="fixture")
        _ = accounts.set_group_account("showrunners", "claude2", why="fixture")
        records = self.root / "private-launches"
        records.mkdir()
        launches = {member.current_session: pane_launch.NativePaneLaunch(
            pane_id=member.name, session_id=member.id, config_dir=str(self.home / ".claude4"),
            cwd=str(self.root), name=member.name, model="", remote_control=False,
            environment={}, flags_read=True, written_at="2026-11-05T06:00:00Z", ended=True)
            for member in members}
        _ = (records / "launches.json").write_text(json.dumps(launches))
        live = [sessions.SessionRecord(pid=900 + index, sessionId=member.current_session, name=member.name,
            messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status=state)
            for index, (member, state) in enumerate(zip(members, ("busy", "busy", "shell")))]
        def live_directory(pid: int) -> account.ConfiguredClaudeFolder:
            return account.ConfiguredClaudeFolder(self.home / (".claude2" if pid == 901 else ".claude4"))

        membership = staff.local_snapshot()
        with (patch.object(staff, "local_snapshot", return_value=membership) as staff_read,
              patch.object(sessions, "running_sessions", return_value=[*live, live[0]]),
              patch.object(sessions, "read_registry", wraps=sessions.read_registry) as registry_read,
              patch.object(sessions, "live_sessions", return_value=[]),
              patch.object(pane_launch, "record_directory", return_value=records),
              patch.object(inventory, "showrunner_registrations", return_value=inventory.ShowrunnerRegistrations(())),
              patch.object(accounts, "_session_config_dir", side_effect=live_directory) as settings_read):
            reading = accounts.read_status(source=accounts.StoredUsageOnly(), detail=True)
        staff_read.assert_called_once_with()
        registry_read.assert_called_once_with(dependencies=ANY)
        self.assertEqual(settings_read.call_count, 3)
        document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
        rows = {row["label"]: row for row in document["accounts"]}
        self.assertEqual(rows["claude2"]["roles"], ["units", "showrunners", "producers"])
        self.assertEqual(rows["claude2"]["selected_roles"], ["units", "showrunners", "producers"])
        self.assertEqual(rows["claude2"]["role_counts"], [
            {"busy": 1, "paused": 0, "exited": 1, "idle": 0, "total": 2},
            {"busy": 0, "paused": 0, "exited": 1, "idle": 0, "total": 1},
            {"busy": 0, "paused": 0, "exited": 0, "idle": 0, "total": 0}])
        self.assertEqual(rows["claude4"]["roles"], ["units"])
        self.assertEqual(rows["claude4"]["selected_roles"], [])
        self.assertEqual(rows["claude4"]["role_counts"], [{"busy": 2, "idle": 0, "paused": 0, "exited": 0, "total": 2}])
        self.assertEqual(rows["claude4"]["sessions"], sorted([
            {"session": members[0].current_session, "state": "busy"},
            {"session": members[2].current_session, "state": "busy"},
        ], key=lambda entry: entry["session"]))
        self.assertIn({"session": members[3].current_session, "state": "exited"}, rows["claude2"]["sessions"])
        table = accounts.render_status_table(reading)
        for text in ("units ✓ 2 (busy 1, idle 0, paused 0, exited 1)", "units 2 (busy 2, idle 0, paused 0, exited 0)",
                     "showrunners ✓ 1 (busy 0, idle 0, paused 0, exited 1)"):
            self.assertIn(text, table)
            self.assertIn(text, "\n".join(reading.detail_lines))

        from scripts.production import live_units, unit_lookup

        self.enterContext(patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.root / "status-history"),
                                                "UNIT_QUEUE_STATE_DIR": str(self.root / "unit-queues")}))
        from scripts.agents import detached_run_process, detached_runs, worker_lifecycle

        states = [("busy", "", "busy", "none"), ("idle", "", "idle", "none"), ("shell", "", "busy", "none"),
                  ("busy", "pause", "paused", "none"), ("", "pause", "paused", "none"),
                  ("busy", "exit", "busy", "none"), ("", "exit", "exited", "none"),
                  ("busy", "both", "paused", "none"), ("", "both", "paused", "none"), ("", "", "exited", "none"),
                  ("idle", "", "busy", "live"), ("busy", "", "busy", "live"),
                  ("starting", "", "busy", "none"), ("starting", "", "busy", "live"),
                  ("starting", "pause", "paused", "live"), ("starting", "exit", "busy", "live"),
                  ("idle", "", "idle", "dead"),
                  ("idle", "pause", "paused", "live"), ("idle", "exit", "busy", "live")]
        for kind in ("unit", "showrunner"):
            for activity, hold, expected, supervisor in states:
                with self.subTest(kind=kind, activity=activity, hold=hold, supervisor=supervisor):
                    source = members[0] if kind == "unit" else next(row for row in membership.rows if row.kind == "showrunner")
                    member = replace(source, paused=staff.Paused("2026-11-08", "fixture", "hold") if hold in ("pause", "both") else staff.Active(),
                                     exited=staff.Exited("2026-11-08", "fixture", "stop") if hold in ("exit", "both") else staff.Active())
                    observed = [sessions.SessionRecord(pid=900, sessionId=member.current_session, name=member.name,
                        messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status=activity)] if activity else []
                    run = self.root / "classification-run"
                    run_records = run / detached_runs.DETACHED_RUNS_DIR
                    run_records.mkdir(parents=True, exist_ok=True)
                    run_path = run_records / "fixture.json"
                    run_path.unlink(missing_ok=True)
                    if supervisor != "none":
                        member = replace(member, run=staff.OpenRun(run))
                        _ = run_path.write_text(json.dumps({"run_id": "fixture", "status": "running", "pid": 90001,
                            "staff_id": member.id, "worker": member.name, "command": ["private-check"],
                            "session_dir": str(run), "label": "check", "started_at": 1, "log": str(run / "fixture.log")}))
                    parent = membership.parent_of(member)
                    snapshot = staff.StaffSnapshot((member, parent) if parent is not None else (member,))
                    process_args = ["python3", "detached_runs.py", "supervise", str(run_path)] if supervisor == "live" else []
                    with (patch.object(staff, "local_snapshot", return_value=snapshot),
                          patch.object(sessions, "running_sessions", return_value=observed),
                          patch.object(pane_launch, "record_directory", return_value=records),
                          patch.object(accounts, "_session_config_dir", side_effect=live_directory),
                          patch.object(detached_run_process, "process_args", return_value=process_args),
                          patch.object(detached_run_process, "supervisor_records", return_value={run_path.resolve(): frozenset({90001})}
                              if supervisor == "live" else {}),
                          patch.object(worker_lifecycle, "read_json_object", wraps=worker_lifecycle.read_json_object) as reads):
                        status = accounts.read_status(source=accounts.StoredUsageOnly())
                    # The status read opens only records that a live supervisor names.
                    if supervisor != "none":
                        self.assertEqual(sum(call.args == (run_path,) for call in reads.call_args_list), int(supervisor == "live"))
                    role = "units" if kind == "unit" else "showrunners"
                    label = "claude4" if activity else "claude2"
                    document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(status)))
                    account_row = next(row for row in document["accounts"] if row["label"] == label)
                    self.assertEqual(account_row["role_counts"][account_row["roles"].index(role)],
                                     {"busy": int(expected == "busy"), "idle": int(expected == "idle"),
                                      "paused": int(expected == "paused"), "exited": int(expected == "exited"), "total": 1})
                    if expected == "busy" and (activity == "starting" or supervisor == "live"):
                        self.assertIn("busy 1, idle 0", accounts.render_status_table(status))
                        self.assertIn({"session": member.current_session, "state": "busy"}, account_row["sessions"])
                    if kind == "unit":
                        assert parent is not None
                        checked = unit_lookup.ProvedLiveUnit(unit_lookup.LiveClaude(
                            member.name, member.current_session, "", 900, activity))
                        listing = unit_lookup.LabeledProductions({}, {parent.name: (member.name,)},
                            registry_owners={parent.name: {member.name: checked}} if activity else {})
                        with (patch.object(staff, "snapshot", return_value=snapshot),
                              patch.object(detached_run_process, "process_args", return_value=process_args),
                              patch.object(detached_run_process, "supervisor_records", return_value={run_path.resolve(): frozenset({90001})}
                                  if supervisor == "live" else {}),
                              patch.object(worker_lifecycle, "read_json_object", wraps=worker_lifecycle.read_json_object) as reads):
                            selected = live_units.units_in(parent.name, listing)
                        if supervisor != "none":
                            self.assertEqual(sum(call.args == (run_path,) for call in reads.call_args_list), int(supervisor == "live"))
                        self.assertEqual(selected[0].status, expected)

    def test_detached_work_and_a_starting_pane_count_as_busy(self) -> None:
        identity = staff.StaffId("9c5e3298-b8da-5d9d-9a8f-1a023259fefd")
        member = staff.StaffRow(identity, "unit", "waiting", staff.StaffRoot(), current_session=identity)
        detached = session_state.RunningDetachedWork(frozenset({identity}))
        for activity in ("idle", "shell", "busy", "starting"):
            with self.subTest(activity=activity):
                self.assertEqual(session_state.classify(member, session_state.LiveActivity(activity), detached=detached), "busy")
        self.assertEqual(session_state.classify(member, session_state.NoLiveSession(), detached=detached), "busy")
        idle = session_state.NO_DETACHED_WORK
        self.assertEqual(session_state.classify(member, session_state.LiveActivity("starting"), detached=idle), "busy")
        self.assertEqual(session_state.classify(member, session_state.LiveActivity("shell"), detached=idle), "busy")
        self.assertEqual(session_state.classify(member, session_state.LiveActivity("idle"), detached=idle), "idle")

    def test_peer_counts_read_an_older_peer_starting_count_as_busy(self) -> None:
        """An older peer wrote waiting within busy and starting within idle."""
        cases: tuple[tuple[str, object, int, tuple[int, int] | None], ...] = (
            ("starting", None, 0, (1, 0)), ("starting", 2, 2, (3, 0)), ("starting", 3, 2, None),
            ("starting", -1, 0, None), ("starting", True, 2, None), ("starting", "2", 2, None),
            ("waiting", 2, 0, (3, 0)), ("waiting", "2", 0, (3, 0)))
        for field, value, idle, expected in cases:
            with self.subTest(field=field, value=value):
                count: dict[str, object] = {"busy": 1 + (2 if field == "waiting" else 0), "idle": idle, "paused": 0, "exited": 0}
                if value is not None:
                    count[field] = value
                count["total"] = cast(int, count["busy"]) + idle
                text = json.dumps({"machine": "mac", "at": datetime.now(timezone.utc).isoformat(),
                                   "accounts": {"codex1": {"workers": count}}})
                if expected is None:
                    with self.assertRaises(ValueError):
                        _ = decode_session_counts(text, "mac")
                else:
                    decoded = decode_session_counts(text, "mac")["accounts"]["codex1"]["workers"]
                    self.assertEqual((decoded["busy"], decoded["idle"]), expected)
                    self.assertNotIn(field, decoded)

    def test_native_codex_counts_share_one_conversation_and_activity_read(self) -> None:
        from scripts.agents import pane_record
        from scripts.herdr import pane_reader, herdr

        agents = [herdr.AgentOccupant(pane_id="w1:p1", agent="codex", agent_status=herdr.AgentStatus.WORKING,
                     agent_session=herdr.ReportedAgentSession("busy-thread")),
                  herdr.AgentOccupant(pane_id="w1:p2", agent="codex", agent_status=herdr.AgentStatus.IDLE,
                     agent_session=herdr.ReportedAgentSession("idle-thread")),
                  herdr.AgentOccupant(pane_id="w1:p3", agent="codex", agent_status=herdr.AgentStatus.STARTING,
                     agent_session=herdr.ReportedAgentSession("starting-thread"))]
        processes = {pid: process_table.Process(pid, 1, "codex", "/bin/codex") for pid in range(990, 993)}
        processes[993] = process_table.Process(993, 1, "codex", "/bin/codex app-server --managed-daemon")
        conversations = [pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "start", {})
                         for identity in ("busy-thread", "idle-thread", "starting-thread")]

        def arguments(pid: int) -> list[str]:
            return processes[pid].arguments.split()

        with (patch.object(pane_reader, "herdr_binary", return_value=MISSING_HERDR_BIN),
              patch.object(herdr.Herdr, "agents", return_value=agents) as activity,
              patch.object(process_table, "snapshot", return_value=processes) as table,
              patch.object(pane_record, "process_arguments", new=arguments),
              patch.object(herdr, "observed_process_candidates", wraps=herdr.observed_process_candidates) as candidates,
              patch.object(pane_reader, "native_process", side_effect=conversations) as native):
            observed = local_codex_processes()
        activity.assert_called_once_with()
        table.assert_called_once_with()
        candidates.assert_called_once_with(frozenset({990, 991, 992}))
        self.assertEqual(native.call_count, 3)
        self.assertEqual(observed, {"busy-thread": accounts.CodexRoleProcess(990, "busy", "start"),
                                    "idle-thread": accounts.CodexRoleProcess(991, "idle", "start"),
                                    "starting-thread": accounts.CodexRoleProcess(992, "starting", "start")})

    def test_standalone_codex_process_counts_without_a_proved_conversation_id(self) -> None:
        from scripts.agents import pane_record

        folder = self.home / ".codex2"
        process = process_table.Process(990, 1, "codex", "/bin/codex --no-daemon resume thread")
        native = pane_reader.NativeAgentProcess(pane_reader.LaunchArgument("thread"), "start", {})
        started = datetime(2026, 11, 15, 14, tzinfo=timezone.utc)
        observe = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        with (patch.object(accounts, "_local_codex_processes", new=local_codex_processes),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
              patch.object(herdr.Herdr, "agents", return_value=[]),
              patch.object(process_table, "snapshot", return_value={process.pid: process}),
              patch.object(pane_record, "process_arguments", return_value=process.arguments.split()),
              patch.object(pane_reader, "native_process", return_value=native),
              patch.object(process_start, "process_start", side_effect=[
                  process_start.Started("start"), process_start.Started("start"),
                  process_start.Started("start"), process_start.Started("reused PID"), process_start.Started("start")]),
              patch.object(account, "process_codex_home", side_effect=[account.ProcessCodexHome(folder),
                  account.ProcessCodexHome(folder), account.ProcessEnvironmentUnread("denied")]),
              patch.object(accounts, "session_started_at", return_value=started) as start,
              patch.object(codex_daemon, "read_daemons", return_value=[])):
            self.assertEqual(observe({}, include_session_starts=True).running_since, {folder: started})
            self.assertEqual(observe({}, include_session_starts=True).running_since, {})
            self.assertEqual(observe({}, include_session_starts=True).running_since, {})
        start.assert_called_once_with(process.pid, "start")

    def test_codex_inventory_excludes_administrative_commands_without_a_conversation(self) -> None:
        from scripts.agents import pane_record

        proc = self.root / "codex-inventory-proc"
        resume = "9d4d53df-794c-45f9-8093-2eda4da36955"
        commands = {
            990: ("--no-daemon", "resume", resume),
            991: ("--model", "login", "--", "Review a file"),
            992: ("login",),
            993: ("--model", "fixture-model", "logout"),
            994: ("mcp-server",),
            995: ("--help",),
        }
        processes: dict[int, process_table.Process] = {}
        for pid, arguments in commands.items():
            words = ("/bin/codex", *arguments)
            directory = proc / str(pid)
            directory.mkdir(parents=True)
            _ = (directory / "cmdline").write_bytes("\0".join(words).encode() + b"\0")
            processes[pid] = process_table.Process(pid, 1, "codex", " ".join(words))

        def arguments_for(pid: int) -> list[str]:
            return ["/bin/codex", *commands[pid]]

        with (patch.dict(os.environ, {"HERDR_PROC": str(proc), "HERDR_PLATFORM": "linux"}),
              patch.object(herdr.Herdr, "agents", return_value=[]),
              patch.object(process_table, "snapshot", return_value=processes),
              patch.object(pane_record, "process_arguments", new=arguments_for),
              patch.object(pane_reader, "native_process", side_effect=ValueError("no conversation report")),
              patch.object(process_start, "process_start", return_value=process_start.Started("start"))):
            observed = local_codex_processes()
        self.assertEqual(observed, {pid: accounts.CodexRoleProcess(pid, "idle", "start") for pid in (990, 991)})

    def test_loaded_codex_thread_uses_its_first_live_observation_as_its_start(self) -> None:
        started = datetime(2026, 11, 15, 14, tzinfo=timezone.utc)
        thread = str(UUID(int=(int(started.timestamp() * 1000) << 80) | (7 << 76) | (2 << 62)))
        folder = self.home / ".codex2"
        daemon = codex_daemon.CodexDaemon(folder, folder / "control.sock")
        daemon_read = codex_daemon.DaemonRead(daemon, [codex_daemon.DaemonSession(thread, str(self.root), "idle")])
        observe = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        count = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                     getattr(accounts, "_count_role_sessions"))
        before = datetime.now(timezone.utc)
        with (patch.object(accounts, "_local_codex_processes", return_value={}),
              patch.object(accounts, "_codex_loaded_starts", accounts.CodexLoadedStarts()),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
              patch.object(codex_daemon, "read_daemons", side_effect=[
                  [daemon_read], [daemon_read], [codex_daemon.DaemonRead(daemon, [])], [daemon_read]]) as daemons,
              patch.object(account, "process_codex_home", side_effect=AssertionError("The thread has no PID."))):
            observed = observe({}, include_session_starts=True)
            daemons.assert_called_once_with(os.environ)
            self.assertEqual(observe({}, include_session_starts=True).running_since, observed.running_since)
            self.assertEqual(observe({}, include_session_starts=True).running_since, {})
            before_reload = datetime.now(timezone.utc)
            reloaded = observe({}, include_session_starts=True)
        self.assertEqual(daemons.call_count, 4)
        self.assertGreaterEqual(observed.running_since[folder], before)
        self.assertGreaterEqual(reloaded.running_since[folder], before_reload)
        row = replace(SharedStatusDocumentTests().row(), label="codex2", tool="codex", folder=str(folder))
        rows, _ = count((row,), observed)
        self.assertEqual(rows[0].running_since, observed.running_since[folder])

    def test_daemon_read_failure_keeps_the_first_live_observation(self) -> None:
        folder = self.home / ".codex2"
        daemon = codex_daemon.CodexDaemon(folder, folder / "control.sock")
        live = codex_daemon.DaemonRead(daemon, [codex_daemon.DaemonSession("thread", str(self.root), "idle")])
        unreadable = codex_daemon.DaemonRead(daemon, codex_daemon.DaemonUnreadable("timed out"))
        initial = datetime(2026, 11, 15, 14, tzinfo=timezone.utc)
        at = initial
        starts = accounts.CodexLoadedStarts()

        def now(zone: tzinfo) -> datetime:
            return at.astimezone(zone)

        with (patch.object(accounts, "datetime", SimpleNamespace(now=now)),
              patch.object(codex_daemon, "read_daemons", side_effect=[[live], [unreadable], [live]])):
            self.assertEqual(starts.read(), {(folder, "thread"): initial})
            at = initial + timedelta(minutes=1)
            self.assertEqual(starts.read(), {})
            at = initial + timedelta(minutes=2)
            self.assertEqual(starts.read(), {(folder, "thread"): initial})

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_exited_directors_use_selected_accounts_and_absent_codex_workers_do_not_count(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.production.staff_test_support import unit_membership, fixture_worker
        from scripts.production import session_staff

        for label in ("claude2", "claude4"):
            self.login_directory(label, label + "@example.invalid")
        for label in ("codex1", "codex2"):
            self.write_note(label, label + "@example.invalid")
            self.codex_login(label + "@example.invalid", self.home / ("." + label))
        configuration = accounts.accounts_config_file()
        configuration.parent.mkdir(parents=True, exist_ok=True)
        _ = configuration.write_text('{"workers": "codex2"}')
        member = unit_membership("fixture", "down")
        worker = fixture_worker("down-worker", member.id, backend=staff.CodexBackend(self.home / ".codex1"))
        _ = fixture_worker("old-worker", member.id, backend=staff.CodexBackend(self.home / ".codex1"))
        _ = accounts.set_group_account("units", "claude2", why="fixture")
        _ = accounts.set_group_account("showrunners", "claude4", why="fixture")
        records = self.root / "no-launch-records"
        records.mkdir()
        with (patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(pane_launch, "record_directory", return_value=records),
              patch.object(accounts, "_local_codex_processes", return_value={})):
            reading = accounts.read_status(source=accounts.StoredUsageOnly(), detail=True)
        document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
        rows = {row["label"]: row for row in document["accounts"]}
        exited = {"busy": 0, "idle": 0, "paused": 0, "exited": 1, "total": 1}
        self.assertEqual(rows["claude2"]["role_counts"], [exited])
        self.assertEqual(rows["claude4"]["role_counts"], [exited,
            {"busy": 0, "idle": 0, "paused": 0, "exited": 0, "total": 0}])
        self.assertEqual(rows["codex2"]["role_counts"], [
            {"busy": 0, "idle": 0, "paused": 0, "exited": 0, "total": 0}])
        self.assertEqual(rows["codex1"]["roles"], ["spare"])
        self.assertNotIn("shell", accounts.render_status_table(reading))
        with (patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(pane_launch, "record_directory", return_value=records),
              patch.object(accounts, "_local_codex_processes", return_value={
                  worker.current_session: accounts.CodexRoleProcess(990, "busy")}) as native,
              patch.object(account, "process_codex_home",
                           return_value=account.ProcessCodexHome(self.home / ".codex1")) as home):
            reading = accounts.read_status(source=accounts.StoredUsageOnly())
        native.assert_called_once_with()
        home.assert_called_once_with(990)
        document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
        rows = {row["label"]: row for row in document["accounts"]}
        self.assertEqual(rows["codex1"]["role_counts"], [
            {"busy": 1, "idle": 0, "paused": 0, "exited": 0, "total": 1}])
        self.assertEqual(rows["codex2"]["role_counts"], [
            {"busy": 0, "idle": 0, "paused": 0, "exited": 0, "total": 0}])

        from scripts.agents import detached_run_process, detached_runs

        claude_worker = fixture_worker("live-claude-worker", member.id)
        run = self.root / "worker-classification"
        _ = staff.set_run(member.id, staff.OpenRun(run))
        run_records = run / detached_runs.DETACHED_RUNS_DIR
        run_records.mkdir(parents=True)
        run_path = run_records / "fixture.json"
        cases: tuple[tuple[Literal["busy", "idle", "starting"], str, str, str, str], ...] = (
                 ("busy", "pause", "none", "paused", "recorded"), ("idle", "exit", "none", "idle", "recorded"),
                 ("idle", "", "live", "busy", "recorded"), ("busy", "", "live", "busy", "recorded"),
                 ("starting", "", "none", "busy", "recorded"), ("starting", "", "live", "busy", "recorded"),
                 ("starting", "pause", "live", "paused", "recorded"), ("starting", "exit", "live", "busy", "recorded"),
                 ("starting", "", "none", "busy", "pane"), ("starting", "", "live", "busy", "pane"),
                 ("starting", "pause", "live", "paused", "pane"), ("starting", "exit", "live", "busy", "pane"),
                 ("idle", "", "dead", "idle", "recorded"),
                 ("idle", "pause", "live", "paused", "recorded"), ("idle", "exit", "live", "busy", "recorded"),
                 ("idle", "", "live", "busy", "renamed"), ("idle", "", "live", "busy", "fallback"),
                 ("idle", "", "live", "busy", "saved dispatch"))
        for family, target, label in (("claude", claude_worker, "claude4"), ("codex", worker, "codex1")):
            for activity, hold, supervisor, expected, ownership in cases:
                with self.subTest(family=family, worker_activity=activity, staff_hold=hold, supervisor=supervisor, ownership=ownership):
                    with patch.object(herdr.Herdr, "retitle_row", return_value=True):
                        _ = staff.rename(target.id, target.name)
                    _ = staff.set_run(member.id, staff.OpenRun(run))
                    _ = staff.resume(target.id)
                    if hold == "pause":
                        _ = staff.pause(target.id, "hold worker")
                    elif hold == "exit":
                        _ = staff.exit(target.id, "stop worker")
                    run_path.unlink(missing_ok=True)
                    current_run = run
                    if ownership == "fallback":
                        _ = staff.clear_run(member.id, run)
                        current_run = worker_panes.worker_run(target, record=staff.local_snapshot(), scanned={})
                    if ownership == "saved dispatch":
                        from scripts.direct import progress_history

                        current_run = self.root / ("saved-dispatch-" + family)
                        current_run.mkdir()
                        prompt = current_run / "prompt.md"
                        _ = prompt.write_text("Check the saved dispatch.\n")
                        _ = (current_run / "progress_history_state.json").write_text(json.dumps({
                            "owner_staff_id": member.id, "pass": {},
                            "open_phases": [{"id": "8", "title": "Workers", "instance_id": "phase-eight",
                                             "status": "active"}],
                            "history_file": str(current_run / "history.jsonl")}))
                        _ = progress_history.begin_dispatch(current_run, slot=target.name, phase="8", role="impl",
                            worker_name=target.name, worker_id=target.id, launcher_command=["assign.sh"],
                            prompt=prompt, kind="impl", lens="")
                    run_path = current_run / detached_runs.DETACHED_RUNS_DIR / "fixture.json"
                    run_path.parent.mkdir(parents=True, exist_ok=True)
                    if supervisor != "none":
                        _ = run_path.write_text(json.dumps({"run_id": "fixture", "status": "running", "pid": 90001,
                            "staff_id": target.id, "worker": target.name, "command": ["private-check"],
                            "session_dir": str(current_run), "label": "check", "started_at": 1, "log": str(current_run / "fixture.log")}))
                    if ownership == "renamed":
                        with patch.object(herdr.Herdr, "retitle_row", return_value=True):
                            _ = staff.rename(target.id, target.name + "2")
                    current_target = staff.by_id(target.id)
                    assert current_target is not None
                    observed = sessions.SessionRecord(pid=991, sessionId=target.current_session, name=target.name,
                        messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status=activity)
                    process_args = ["python3", "detached_runs.py", "supervise", str(run_path)] if supervisor == "live" else []
                    with (patch.dict(os.environ, {"UNIT_RUN_DIR": "", "PLAN_DELEGATE_BOARD_DIR": ""}),
                          patch.object(sessions, "running_sessions", return_value=[observed] if family == "claude" else []),
                          patch.object(pane_launch, "record_directory", return_value=records),
                          patch.object(session_staff, "pane_parents", return_value=[member]
                              if ownership == "pane" and family == "codex" else []),
                          patch.object(worker_panes, "observe_parents", return_value={member.id: [
                              worker_panes.OpenWorker(current_target, "w1:p1", "/dev/fixture", herdr.AgentStatus.STARTING)]}
                              if ownership == "pane" and family == "codex" else {}),
                          patch.object(detached_run_process, "process_args", return_value=process_args),
                          patch.object(detached_run_process, "supervisor_records", return_value={run_path.resolve(): frozenset({90001})}
                              if supervisor == "live" else {}),
                          patch.object(accounts, "_local_codex_processes", return_value={
                              target.current_session: accounts.CodexRoleProcess(990, activity)} if family == "codex" and ownership != "pane" else {}),
                          patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(self.home / ".codex1")),
                          patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(self.home / ".claude4"))):
                        reading = accounts.read_status(source=accounts.StoredUsageOnly())
                    document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                    worker_account = next(row for row in document["accounts"] if row["label"] == label)
                    self.assertEqual(worker_account["role_counts"][worker_account["roles"].index("workers")],
                                     {"busy": int(expected == "busy"), "idle": int(expected == "idle"),
                                      "paused": int(expected == "paused"), "exited": 0, "total": 1})



    def test_mac_account_counts_read_the_kernel_without_a_process_for_each_member(self) -> None:
        read_directory = cast(Callable[[int], account.ConfiguredClaudeFolder | account.NoAccountSetting |
            account.ProcessEnvironmentUnread], getattr(accounts, "_session_config_dir"))
        payload = ((1).to_bytes(4, sys.byteorder, signed=True)
            + b"/fixture/claude\0\0claude\0CLAUDE_CONFIG_DIR=/fixture/.claude4\0")
        with (patch.object(sys, "platform", "darwin"),
              patch.object(account, "kern_procargs2", return_value=payload) as kernel,
              patch.object(subprocess, "run", side_effect=AssertionError("no process for each member"))):
            observed = read_directory(990001)
        self.assertEqual(observed, account.ConfiguredClaudeFolder(Path("/fixture/.claude4")))
        kernel.assert_called_once_with(990001)

    def test_status_keeps_live_account_evidence_outside_counted_roles(self) -> None:
        session = sessions.SessionRecord(pid=990001, sessionId="fixture-session", name="standalone",
                                         messagingSocketPath="", updatedAt=2, tmux="", formerNames=[])
        other = sessions.SessionRecord(pid=990002, sessionId=session["sessionId"], name=session["name"],
                                       messagingSocketPath="", updatedAt=1, tmux="", formerNames=[])
        with (patch.object(sessions, "running_sessions", return_value=[session, other]) as running,
              patch.object(accounts, "_session_config_dir", side_effect=[
                  account.ConfiguredClaudeFolder(self.home / ".claude2"),
                  account.ConfiguredClaudeFolder(self.home / ".claude4")]) as account_read):
            reading = accounts.read_status(source=accounts.StoredUsageOnly())
        running.assert_called_once()
        self.assertEqual(account_read.call_args_list, [call(session["pid"]), call(other["pid"])])
        self.assertEqual(reading.live_claude_accounts,
                         frozenset({(session["sessionId"], "claude2"), (session["sessionId"], "claude4")}))
        self.assertFalse(any(row.sessions for row in reading.rows))

    def test_peer_members_do_not_add_a_role_to_an_unselected_account(self) -> None:
        now = datetime.now(timezone.utc)
        row = replace(SharedStatusDocumentTests().row(), label="claude4", tool="claude", roles=(), role_counts=())
        peer = remote.other_machine()
        _ = session_counts_cache().write_text(json.dumps({"machine": peer, "at": now.isoformat(), "accounts": {
            "claude4": {"units": {"busy": 9, "paused": 0, "exited": 1, "idle": 20, "total": 30}}}}))
        counts = machine_role_counts((row,), now)
        rows, problems = counts.rows, counts.problems
        self.assertEqual(problems, ())
        self.assertEqual(rows[0].roles, ())
        self.assertEqual(rows[0].selected_roles, ())
        self.assertNotIn("units 30", accounts.render_status_table(
            accounts.StatusReading(rows, (), (), timezone.utc, now)))

    def test_stored_status_starts_a_background_counts_fetch_without_waiting_for_ssh(self) -> None:
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        paths = set(self.home.rglob("*"))
        with (patch.object(accounts, "_start_session_counts_fetch", return_value=True) as fetch,
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("status waited on ssh"))):
            code, _text, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        fetch.assert_called_once_with()
        self.assertEqual(set(self.home.rglob("*")), paths)
        self.assertEqual({path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}, before)

    def test_machine_counts_keep_only_local_roles_on_either_machine_without_waiting_for_ssh(self) -> None:
        from scripts.message import sessions
        local = accounts.RoleSessionCounts(1, 2, 0, 1)
        row = replace(SharedStatusDocumentTests().row(), label="claude1", tool="claude",
            folder=str(self.home / ".claude1"), roles=("units",), role_counts=(local,))
        now = datetime.now(timezone.utc)
        count = accounts.RoleSessionCountsDocument(busy=3, paused=0, exited=2, idle=1, total=6)
        for here, peer in (("natedev", "mac"), ("mac", "natedev")):
            with (self.subTest(here=here), patch.object(remote, "local_machine", return_value=here),
                  patch.object(remote, "other_machine", return_value=peer),
                  patch.object(sessions, "running_sessions", return_value=[]),
                  patch.object(role_map, "ssh_role_map", side_effect=AssertionError("status waited on ssh"))):
                published = session_counts_document({(self.home / ".claude1", "units"):
                    {"one": "busy", "two": "exited", "three": "idle", "four": "idle"}})
                published = decode_session_counts(json.dumps(published), here)
                self.assertEqual(published["accounts"]["claude1"]["units"]["total"], 4)
                atomic_file.write_text_atomic(session_counts_cache(), json.dumps({
                    "machine": peer, "at": now.isoformat(), "accounts": {"claude1": {"units": count}}}))
                counts = machine_role_counts((row,), now)
                rows, problems = counts.rows, counts.problems
                document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(
                    accounts.StatusReading(rows, problems, (), timezone.utc, now))))
                self.assertEqual(document["problems"], [])
                machines = document["accounts"][0]["role_counts_by_machine"]
                expected = {"busy": 1, "paused": 0, "exited": 1, "idle": 2, "total": 4}
                self.assertEqual(machines, {here: {"units": expected}})
                self.assertEqual(document["accounts"][0]["role_counts"], [expected])
                self.assertEqual(rows[0].role_counts, (local,))
                self.assertIn("units 4 (busy 1, idle 2, paused 0, exited 1)", accounts.render_status_table(
                    accounts.StatusReading(rows, (), (), timezone.utc, now)))

    def test_published_counts_pass_the_older_peer_count_check(self) -> None:
        self.write_note("codex1", "counts@example.invalid")
        self.codex_login("counts@example.invalid", self.home / ".codex1")
        states: tuple[session_state.SessionState, ...] = ("busy", "busy", "idle", "paused", "exited")
        published = session_counts_document({(self.home / ".codex1", "workers"):
            {f"worker-{index}": state for index, state in enumerate(states)}})
        count = published["accounts"]["codex1"]["workers"]
        # Freeze the count check from e6611628d, which ignores extra fields.
        busy, idle, paused, exited, total = (count["busy"], count["idle"], count["paused"],
                                             count["exited"], count["total"])
        if any(type(value) is not int for value in (busy, idle, paused, exited, total)):
            raise ValueError("invalid activity counts")
        if min(busy, idle, paused, exited, total) < 0 or busy + idle + paused + exited != total:
            raise ValueError("invalid count total")
        expected = {"busy": 2, "idle": 1, "paused": 1, "exited": 1, "total": 5}
        self.assertEqual(count, expected)
        self.assertEqual(decode_session_counts(json.dumps(published), published["machine"])["accounts"]["codex1"]["workers"], expected)

    def test_older_peer_starting_and_waiting_leave_worker_counts_local(self) -> None:
        self.write_note("codex1", "waiting@example.invalid")
        self.codex_login("waiting@example.invalid", self.home / ".codex1")
        now = datetime.now(timezone.utc)
        row = replace(SharedStatusDocumentTests().row(), label="codex1", tool="codex", roles=("workers",),
                      role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),))
        # An older peer with one waiting and one starting worker: waiting within busy, starting within idle.
        older = {"busy": 1, "starting": 1, "waiting": 1, "idle": 1, "paused": 0, "exited": 0, "total": 2}
        for here, peer in (("natedev", "mac"), ("mac", "natedev")):
            with (self.subTest(machine=here), patch.object(remote, "local_machine", return_value=here),
                  patch.object(remote, "other_machine", return_value=peer)):
                reply = json.dumps({"machine": peer, "at": now.isoformat(), "accounts": {"codex1": {"workers": older}}})
                with patch.object(role_map, "ssh_role_map", return_value=reply):
                    self.assertEqual(fetch_session_counts(), 0)
                self.assertEqual(session_counts_cache().read_text(), reply)
                counts = machine_role_counts((row,), now)
                rows, problems = counts.rows, counts.problems
                reading = accounts.StatusReading(rows, problems, (), timezone.utc, now)
                self.assertEqual(rows[0].role_counts, row.role_counts)
                self.assertIn("workers 1 (busy 1, idle 0, paused 0, exited 0)", accounts.render_status_table(reading))
                document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                self.assertEqual(document["accounts"][0]["role_counts"],
                                 [{"busy": 1, "idle": 0, "paused": 0, "exited": 0, "total": 1}])

    def test_local_role_counts_preserve_role_order_for_codex(self) -> None:
        now = datetime.now(timezone.utc)
        row = replace(SharedStatusDocumentTests().row(), label="codex1", tool="codex",
            roles=("workers", "units"), role_counts=(accounts.RoleSessionCounts(1, 2, 0, 0),))
        peer = remote.other_machine()
        _ = session_counts_cache().write_text(json.dumps({"machine": peer, "at": now.isoformat(), "accounts": {
            "codex1": {"units": {"busy": 2, "paused": 0, "exited": 0, "idle": 1, "total": 3},
                       "workers": {"busy": 3, "paused": 0, "exited": 0, "idle": 4, "total": 7}}}}))
        counts = machine_role_counts((row,), now)
        rows, problems = counts.rows, counts.problems
        reading = accounts.StatusReading(rows, problems, (), timezone.utc, now)
        document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
        self.assertEqual(document["accounts"][0]["roles"], ["workers", "units"])
        self.assertEqual(document["accounts"][0]["role_counts"], [
            {"busy": 1, "paused": 0, "exited": 0, "idle": 2, "total": 3},
            {"busy": 0, "paused": 0, "exited": 0, "idle": 0, "total": 0}])
        table = accounts.render_status_table(reading)
        self.assertIn("workers 3 (busy 1, idle 2, paused 0, exited 0)", table)
        self.assertIn("units 0 (busy 0, idle 0, paused 0, exited 0)", table)
        self.assertNotIn("shell", table)

    def test_unreported_roles_have_zero_counts_and_spare_has_no_count(self) -> None:
        now = datetime.now(timezone.utc)
        peer = remote.other_machine()
        _ = session_counts_cache().write_text(json.dumps({"machine": peer, "at": now.isoformat(), "accounts": {}}))
        for tool in ("claude", "codex"):
            for role in ("units", "spare"):
                with self.subTest(tool=tool, role=role):
                    row = replace(SharedStatusDocumentTests().row(), tool=tool, roles=(role,), role_counts=())
                    counts = machine_role_counts((row,), now)
                    rows, problems = counts.rows, counts.problems
                    reading = accounts.StatusReading(rows, problems, (), timezone.utc, now)
                    document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                    expected = None if role == "spare" else {
                        "busy": 0, "paused": 0, "exited": 0, "idle": 0, "total": 0}
                    self.assertEqual(document["accounts"][0]["role_counts"], [expected])
                    text = "spare" if role == "spare" else (
                        "units 0 (busy 0, idle 0, paused 0, exited 0)")
                    self.assertIn(text, accounts.render_status_table(reading))

    def test_peer_spare_count_is_optional_metadata_for_the_existing_spare_row(self) -> None:
        now = datetime.now(timezone.utc)
        spare = replace(SharedStatusDocumentTests().row(), label="codex1", tool="codex",
                        roles=("spare",), role_counts=(accounts.NoRoleCount(),))
        count = accounts.RoleSessionCountsDocument(busy=2, idle=0, paused=0, exited=0, total=2)
        with patch.object(remote, "other_machine", return_value="mac"):
            for peer_roles in ({"workers": count}, {"workers": count, "spare": count}):
                with self.subTest(peer_roles=peer_roles):
                    _ = session_counts_cache().write_text(json.dumps({"machine": "mac", "at": now.isoformat(),
                        "accounts": {"codex1": peer_roles}}))
                    counted = machine_role_counts((spare,), now)
                    self.assertEqual(counted.problems, ())
                    reading = accounts.StatusReading(counted.rows, (), (), timezone.utc, now)
                    status = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                    row, = status["accounts"]
                    self.assertEqual(row["roles"], ["spare"])
                    self.assertEqual(row["role_counts"], [None])
                    expected: dict[str, dict[str, accounts.RoleSessionCountsDocument]] = {"natedev": {}}
                    if "spare" in peer_roles:
                        expected["mac"] = {"spare": count}
                    self.assertEqual(row["role_counts_by_machine"], expected)

    def test_session_counts_use_aliases_when_hostnames_differ(self) -> None:
        now = datetime.now(timezone.utc)
        row = replace(SharedStatusDocumentTests().row(), label="claude1", tool="claude",
            roles=("units",), role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),))
        for hostname, here, peer in (("MacBook-Pro", "mac", "natedev"),
                                     ("development-box", "natedev", "mac")):
            with (self.subTest(hostname=hostname),
                  patch.object(remote, "local_machine", return_value=hostname),
                  patch.object(remote, "other_machine", return_value=peer)):
                published = session_counts_document({(self.home / ".claude1", "units"): {"unit": "busy"}})
                self.assertEqual(published["machine"], here)
                self.assertEqual(decode_session_counts(json.dumps(published), here), published)
                atomic_file.write_text_atomic(session_counts_cache(), json.dumps({
                    "machine": peer, "at": now.isoformat(), "accounts": {}}))
                counts = machine_role_counts((row,), now)
                rows, problems = counts.rows, counts.problems
                self.assertEqual(problems, ())
                self.assertEqual(set(rows[0].role_counts_by_machine), {here})
            with (patch.object(remote, "other_machine", return_value=here),
                  patch.object(role_map, "ssh_role_map", return_value=json.dumps(published))):
                self.assertEqual(fetch_session_counts(), 0)
                self.assertEqual(decode_session_counts(session_counts_cache().read_text(), here), published)

    def test_published_worker_counts_resolve_the_legacy_codex_home(self) -> None:
        self.write_note("codex1", "fixture-worker")
        self.codex_login("fixture-worker")
        self.codex_login("fixture-worker", self.home / ".codex1")
        published = session_counts_document({
            (self.home / ".codex", "workers"): {"legacy-worker": "busy"},
            (self.home / ".codex1", "workers"): {"numbered-worker": "idle"},
        })
        self.assertEqual(published["accounts"], {
            "codex1": {"workers": {"busy": 1, "paused": 0, "exited": 0, "idle": 1, "total": 2}}})
        self.assertEqual(decode_session_counts(json.dumps(published), published["machine"]), published)

    def test_published_worker_counts_resolve_accounts_in_numbered_codex_homes(self) -> None:
        self.write_note("codex1", "fixture-first")
        self.write_note("codex2", "fixture-second")
        self.codex_login("fixture-second", self.home / ".codex1")
        self.codex_login("fixture-first", self.home / ".codex2")
        published = session_counts_document({
            (self.home / ".codex1", "workers"): {"first-worker": "busy"},
            (self.home / ".codex2", "workers"): {"second-worker": "idle"},
        })
        self.assertEqual(published["accounts"], {
            "codex1": {"workers": {"busy": 0, "paused": 0, "exited": 0, "idle": 1, "total": 1}},
            "codex2": {"workers": {"busy": 1, "paused": 0, "exited": 0, "idle": 0, "total": 1}},
        })
        self.assertEqual(decode_session_counts(json.dumps(published), published["machine"]), published)

    def test_open_worker_counts_use_the_recorded_home_with_shared_sessions(self) -> None:
        from scripts.herdr import worker_panes
        from scripts.production.staff_test_support import unit_membership

        numbered = self.home / ".codex1"
        shared = self.home / ".codex" / "sessions"
        shared.mkdir(parents=True)
        numbered.mkdir()
        (numbered / "sessions").symlink_to(shared, target_is_directory=True)
        owner = unit_membership("show", "unit")
        owner = staff.set_worktree(owner.id, staff.PresentWorktree(remote.local_machine(), self.root), expected=owner.worktree)
        row = fixture_worker("shared-worker", owner.id, backend=staff.CodexBackend(numbered))
        _ = staff.set_home(row.id, staff.SessionHome(numbered))
        world = pane_move_fixture()
        world.bind_process_root(self)
        world.add(owner, "w1:p0")
        world.add(row, "w1:p99", family="codex")
        read_sessions = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        with (patch.dict(os.environ, {"CODEX_HOME": str(shared.parent)}),
              patch.object(worker_panes, "_client", return_value=world),
              patch.object(pane_reader, "native_process", side_effect=world.native_process),
              patch.object(herdr, "_startup_processes", side_effect=world.descendants)):
            observed = read_sessions(accounts.GroupAccounts())
        self.assertEqual(observed.counts[(numbered, "workers")], {row.current_session: "idle"})

    def test_worker_model_uses_the_staff_pane_when_the_pane_list_has_no_session_id(self) -> None:
        self._check_worker_model(
            screen="›\n\n  gpt-6.2-sol medium · fixture",
            reported=False, expected=accounts.ObservedSessionModel("gpt-6.2-sol", "medium"))

    def test_worker_model_uses_launch_settings_when_the_narrow_pane_shows_the_draft(self) -> None:
        self._check_worker_model(
            screen="› A long draft extends beyond the\n   visible part of the composer.\n  Keep the draft for the next turn",
            reported=True, expected=accounts.ObservedSessionModel("gpt-6.2-astra", "xhigh"))

    def test_worker_model_reads_equals_flags_when_the_narrow_pane_shows_the_draft(self) -> None:
        self._check_worker_model(
            screen="› A long draft extends beyond the\n   visible part of the composer.\n  Keep the draft for the next turn",
            reported=True, expected=accounts.ObservedSessionModel("gpt-6.2-sol", "medium"),
            flags=["--model=gpt-6.2-sol", "--config=model_reasoning_effort=medium"],
            changes=((-1, "gpt-6.2-astra", "xhigh"),))

    def test_models_board_combines_the_same_pair_from_the_footer_and_launch_arguments(self) -> None:
        home = self.home / ".codex1"
        reader = accounts.SessionModelReader()
        arguments = ["codex", "--model", "gpt-6.2-sol", "-c", 'model_reasoning_effort="high"']
        with (patch.object(reader, "_footer", side_effect=[("  gpt-6.2-sol high · fixture",), ()]),
              patch.object(reader, "_worker_launch", return_value=accounts.WorkerModelLaunch(arguments, 42, "start"))):
            readings = (reader.worker(home, "footer-worker", "codex", staff_pane="fixture:footer"),
                        reader.worker(home, "launch-worker", "codex", staff_pane="fixture:launch"))
        row = replace(SharedStatusDocumentTests().row(), label="codex1", tool="codex", folder=str(home),
                      roles=("workers",), role_counts=(accounts.RoleSessionCounts(0, 2, 0, 0),),
                      models_by_role={"workers": Counter(model for model in readings
                                                         if isinstance(model, accounts.ObservedSessionModel))})
        board = accounts.models_board(accounts.StatusReading((row,), (), (), timezone.utc, datetime.now(timezone.utc)), {})
        self.assertEqual([(row["model_name"], row["cells"]["effort"][0]["text"], row["cells"]["workers"][0]["text"])
                          for row in board.rows[:-1]], [("gpt-6.2-sol", "high", "2")])

    def test_worker_model_reads_the_change_after_launch_when_the_footer_is_hidden(self) -> None:
        self._check_worker_model(
            screen="› A draft covers the footer",
            reported=True, expected=accounts.ObservedSessionModel("gpt-6.2-astra", "xhigh"),
            flags=["--model", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"'],
            changes=((1, "gpt-6.2-sol", "medium"), (2, "gpt-6.2-astra", "xhigh")))

    def test_codex_producer_model_uses_upkeep_evidence_when_the_footer_is_cut(self) -> None:
        from scripts.lib import transcripts

        home = self.home / ".codex1"
        identity = "producer-session"
        process = accounts.CodexRoleProcess(42, "idle", "fixture-start")
        started = datetime(2026, 12, 4, tzinfo=timezone.utc)
        path = home / "sessions" / f"rollout-{identity}.jsonl"
        path.parent.mkdir(parents=True)
        rows = ({"type": "session_meta", "payload": {"id": identity}},
                {"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high"}})
        _ = path.write_text("".join(json.dumps({**row, "timestamp": started.isoformat()}) + "\n" for row in rows))
        recorder = accounts.WorkerModelRecorder(read_footers=True)
        upkeep = accounts.SessionModelReader(recorder)
        footer = ("  long producer assignment | long folder…",)
        expected = accounts.ObservedSessionModel("gpt-6.2-sol", "high")
        with (patch.object(upkeep, "_footer", return_value=footer),
              patch.object(accounts, "session_started_at", return_value=started)):
            self.assertEqual(upkeep.codex(home, identity, process=process), expected)
        reader = accounts.SessionModelReader()
        with (patch.object(reader, "_footer", return_value=footer),
              patch.object(accounts, "_read_worker_models", return_value=recorder.models),
              patch.object(transcripts, "open_transcript", side_effect=AssertionError("render read a rollout"))):
            self.assertEqual(reader.codex(home, identity, process=process), expected)
            changed = replace(process, started="replacement-start")
            self.assertIsInstance(reader.codex(home, identity, process=changed), accounts.SessionModelUnknown)

    def test_codex_producer_model_rejects_unproved_rollouts(self) -> None:
        home = self.home / ".codex1"
        identity = "producer-session"
        started = datetime(2026, 12, 4, tzinfo=timezone.utc)
        process = accounts.CodexRoleProcess(42, "idle", "fixture-start")
        path = home / "sessions" / f"rollout-{identity}.jsonl"
        path.parent.mkdir(parents=True)
        duplicate = path.with_name(f"rollout-second-{identity}.jsonl")

        def rollout(header_id: str) -> str:
            rows = ({"type": "session_meta", "payload": {"id": header_id}},
                    {"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high"}})
            return "".join(json.dumps({**row, "timestamp": started.isoformat()}) + "\n" for row in rows)

        valid = rollout(identity)
        for case, contents in (("wrong header", rollout("other-session")), ("duplicate", valid),
                               ("incomplete record", valid + "{"), ("malformed record", valid + "{\n")):
            with self.subTest(case=case):
                _ = path.write_text(contents)
                if case == "duplicate":
                    _ = duplicate.write_text(valid)
                else:
                    duplicate.unlink(missing_ok=True)
                reader = accounts.SessionModelReader(accounts.WorkerModelRecorder(read_footers=True))
                with (patch.object(reader, "_footer", return_value=("long producer assignment…",)),
                      patch.object(accounts, "session_started_at", return_value=started)):
                    self.assertIsInstance(reader.codex(home, identity, process=process), accounts.SessionModelUnknown)

    def test_codex_producer_model_requires_a_cut_footer_and_strict_saved_evidence(self) -> None:
        home = self.home / ".codex1"
        identity = "producer-session"
        process = accounts.CodexRoleProcess(42, "idle", "fixture-start")
        key = accounts.WorkerModelKey(str(home), identity, "codex", process.pid, process.started)
        saved = {key: accounts.ObservedSessionModel("gpt-6.2-sol", "high")}
        for footer in ((), ("full assignment",), ("cut assignment…",)):
            with self.subTest(footer=footer):
                reader = accounts.SessionModelReader()
                with (patch.object(reader, "_footer", return_value=footer),
                      patch.object(accounts, "_read_worker_models", return_value=saved)):
                    self.assertIsInstance(reader.codex(home, identity, process=process), accounts.SessionModelUnknown)

    def test_worker_models_share_the_transcript_search_during_upkeep(self) -> None:
        home = self.home / ".codex1"
        started = datetime(2026, 12, 4, tzinfo=timezone.utc)
        turns = {"worker-a": "gpt-6.2-astra", "worker-b": "gpt-6.2-sol"}

        def write_turn(identity: str, model: str, folder: str) -> None:
            path = home / folder / f"rollout-{identity}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(json.dumps({"timestamp": started.isoformat(), "type": "turn_context",
                                            "payload": {"model": model, "effort": "high"}}) + "\n")

        for identity, model in turns.items():
            write_turn(identity, model, "sessions")
        compressed = home / "sessions/rollout-worker-a.jsonl.zst"
        compressed.touch()
        os.utime(compressed, (started.timestamp(), started.timestamp() + 100))
        plain = compressed.with_suffix("")
        os.utime(plain, (started.timestamp(), started.timestamp()))
        recorder = accounts.WorkerModelRecorder()
        with (patch.object(accounts, "session_started_at", return_value=started),
              patch.object(os, "walk", wraps=os.walk) as search):
            for identity, model in turns.items():
                key = accounts.WorkerModelKey(str(home), identity, "codex", 42, "start")
                recorder.observe(key)
                self.assertEqual(recorder.models[key], accounts.ObservedSessionModel(model, "high"))
            self.assertEqual(search.call_args_list, [call(home / "sessions"), call(home / "archived_sessions")])
            write_turn("worker-c", "gpt-6.2-sol", "archived_sessions")
            recorder = accounts.WorkerModelRecorder()
            key = accounts.WorkerModelKey(str(home), "worker-c", "codex", 43, "start")
            recorder.observe(key)
            self.assertEqual(recorder.models[key], accounts.ObservedSessionModel("gpt-6.2-sol", "high"))

    def test_worker_model_keeps_a_confirmed_codex_pair_after_a_turn_without_effort(self) -> None:
        self._check_worker_model(
            screen="› A draft covers the footer",
            reported=True, expected=accounts.ObservedSessionModel("gpt-6.2-sol", "medium"),
            changes=((1, "gpt-6.2-sol", "medium"), (2, "gpt-6.2-sol", None)))

    def test_worker_model_rejects_an_older_pair_after_a_conflicting_turn(self) -> None:
        self._check_worker_model(
            screen="› A draft covers the footer",
            reported=True, expected=accounts.ObservedSessionModel("gpt-6.2-astra", "xhigh"),
            changes=((1, "gpt-6.2-sol", "medium"), (2, "gpt-6.1-sol", None)))

    def test_worker_model_reads_claude_turn_settings_from_the_current_launch(self) -> None:
        home = self.home / ".claude1"
        project = home / "projects" / "fixture"
        project.mkdir(parents=True, exist_ok=True)
        identity = "models-worker"
        started = datetime(2026, 12, 4, tzinfo=timezone.utc)
        path = project / f"{identity}.jsonl"

        def turn(offset: int, effort: str, *, session: str = identity) -> str:
            return json.dumps({
                "timestamp": (started + timedelta(seconds=offset)).isoformat(),
                "type": "assistant", "sessionId": session, "effort": effort,
                "message": {"model": "claude-opus-5-5"},
            }) + "\n"

        _ = path.write_text(turn(-1, "xhigh") * 512 + turn(2, "ultra", session="other-worker"), encoding="utf-8")
        key = accounts.WorkerModelKey(str(home), identity, "claude", 42, "start")
        recorder = accounts.WorkerModelRecorder()
        with patch.object(accounts, "session_started_at", return_value=started):
            with patch.object(json, "loads", wraps=json.loads) as decode:
                recorder.observe(key)
                self.assertNotIn(key, recorder.models)
            self.assertLess(decode.call_count, 10)
            with path.open("a", encoding="utf-8") as stream:
                _ = stream.write(turn(1, "high"))
                _ = stream.write('{"type":"assistant","nested":' + "[" * 12000 + "0" + "]" * 12000 + "}\n")
                _ = stream.write(turn(3, "max").removesuffix("\n"))
            recorder.observe(key)
            self.assertEqual(recorder.models[key], accounts.ObservedSessionModel("claude-opus-5-5", "high"))

    def _check_worker_model(self, *, screen: str, reported: bool, expected: accounts.ObservedSessionModel,
                            flags: list[str] | None = None, changes: tuple[tuple[int, str, str | None], ...] = ()) -> None:
        from scripts.lib import transcripts
        from scripts.production.staff_test_support import unit_membership

        home = self.home / ".codex1"
        home.mkdir()
        parent = unit_membership("show", "unit")
        parent = staff.set_worktree(parent.id, staff.PresentWorktree(remote.local_machine(), self.root),
                                   expected=parent.worktree)
        row = fixture_worker("models-worker", parent.id, backend=staff.CodexBackend(home))
        world = pane_move_fixture()
        world.bind_process_root(self)
        world.add(parent, "w1:p0")
        pane = "w1:p1"
        world.add(row, pane, family="codex")
        if reported:
            world.locations[pane]["agent_session"] = {"value": row.current_session}
        pid = world.foreground[pane][0]
        started = datetime(2026, 12, 4, tzinfo=timezone.utc)
        if changes:
            rollouts = home / "sessions"
            rollouts.mkdir(exist_ok=True)
            _ = (rollouts / f"rollout-{row.current_session}.jsonl").write_text("".join(json.dumps({
                "timestamp": (started + timedelta(seconds=offset)).isoformat(),
                "type": "event_msg" if effort is not None else "turn_context",
                "payload": ({"type": "thread_settings_applied", "thread_id": row.current_session,
                             "thread_settings": {"model": model, "reasoning_effort": effort}}
                            if effort is not None else {"model": model}),
            }) + "\n" for offset, model, effort in changes), encoding="utf-8")
        if flags is None:
            flags = ["--model", "gpt-6.2-astra", "-c", 'model_reasoning_effort="xhigh"']
        launch = herdr.ForegroundLaunch(world.processes[pid], pid, str(self.root), [
            "codex", "resume", row.current_session, *flags])
        read_sessions = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        with (patch.dict(os.environ, {"CODEX_HOME": str(home)}),
              patch.object(worker_panes, "_client", return_value=world),
              patch.object(herdr, "Herdr", return_value=world),
              patch.object(pane_reader, "native_process", side_effect=world.native_process),
              patch.object(herdr, "_startup_processes", side_effect=world.descendants),
              patch.object(accounts, "session_started_at", return_value=started),
              patch.object(world, "run", return_value=screen) as read_screen,
              patch.object(world, "foreground_launch", return_value=launch) as read_launch):
            pane_row = next(item for item in world.panes() if item["pane_id"] == pane)
            self.assertEqual(pane_row["session_id"], row.current_session if reported else None)
            if changes:
                accounts.record_worker_models()
                read_launch.reset_mock()
            with patch.object(transcripts, "open_transcript", side_effect=AssertionError("render opened a transcript")):
                observed = read_sessions(accounts.GroupAccounts(), include_models=True)
        self.assertEqual(observed.counts[(home, "workers")], {row.current_session: "idle"})
        self.assertEqual(observed.models[(home, row.current_session)], expected)
        read_screen.assert_called_once_with("pane", "read", pane, "--source", "detection")
        if reported:
            read_launch.assert_called_once_with(pane, "codex")
        else:
            read_launch.assert_not_called()

        count = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                     getattr(accounts, "_count_role_sessions"))
        account_row = replace(SharedStatusDocumentTests().row(), label="codex1", tool="codex", folder=str(home))
        rows, _ = count((account_row,), observed)
        board = accounts.models_board(accounts.StatusReading(rows, (), (), timezone.utc, started), {})
        model_row, _ = board.rows
        self.assertEqual(model_row["cells"]["effort"][0]["text"], expected.effort)

    def test_peer_counts_age_failure_and_recovery_use_only_the_local_counts(self) -> None:
        row = replace(SharedStatusDocumentTests().row(), label="claude1", roles=("units",),
                      role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),))
        now = datetime.now(timezone.utc)
        peer = remote.other_machine()
        local = "mac" if peer == "natedev" else "natedev"
        session_counts_cache().unlink()
        missing = machine_role_counts((row,), now)
        self.assertEqual(missing.rows[0].role_counts, row.role_counts)
        self.assertEqual(missing.problems, (f"{peer} unavailable: counts are {local} only",))
        peer_counts = {"claude1": {"units": {"busy": 7, "idle": 0, "paused": 0, "exited": 0, "total": 7}}}
        for seconds, available in ((600, True), (601, False), (-1, True)):
            with self.subTest(seconds=seconds):
                atomic_file.write_text_atomic(session_counts_cache(), json.dumps({
                    "machine": peer, "at": (now - timedelta(seconds=seconds)).isoformat(), "accounts": peer_counts}))
                counts = machine_role_counts((row,), now)
                rows, problems = counts.rows, counts.problems
                self.assertEqual(rows[0].role_counts, row.role_counts)
                self.assertEqual(set(rows[0].role_counts_by_machine), {local})
                self.assertEqual(problems, () if available else
                    (f"{peer} unavailable: counts are {local} only",))
        for content in ('{"unavailable": true}', '{}', 'broken'):
            _ = session_counts_cache().write_text(content)
            counts = machine_role_counts((row,), now)
            rows, problems = counts.rows, counts.problems
            self.assertNotIn(peer, rows[0].role_counts_by_machine)
            self.assertEqual(len(problems), 1)
        reply = json.dumps({"machine": peer, "at": now.isoformat(), "accounts": {}})
        with patch.object(role_map, "ssh_role_map", return_value=reply) as fetch:
            self.assertEqual(fetch_session_counts(), 0)
        fetch.assert_called_once_with(("session-counts-read",), machine=peer)
        self.assertEqual(machine_role_counts((row,), now).problems, ())
        failed = session_counts_cache().with_name("peer_session_counts_failed.json")
        for failure in (OSError("offline"), subprocess.TimeoutExpired("fixture", 20), ValueError("bad reply")):
            with self.subTest(failure=type(failure).__name__), patch.object(role_map, "ssh_role_map", side_effect=failure):
                self.assertEqual(fetch_session_counts(), 1)
            self.assertEqual(session_counts_cache().read_text(), reply)
            self.assertEqual(machine_role_counts((row,), now).problems, ())
            self.assertTrue(cast(str, json.loads(failed.read_text())["reason"]).startswith(type(failure).__name__))
        with patch.object(accounts, "_start_session_counts_fetch", return_value=False):
            self.assertEqual(machine_role_counts((row,), now).problems, ())
        late = now + timedelta(seconds=601)
        self.assertEqual(machine_role_counts((row,), late).problems, (f"{peer} unavailable: counts are {local} only",))

    def test_count_fetch_detaches_once_and_transfers_its_lock(self) -> None:
        held: list[int] = []
        def detached(arguments: list[str], **options: object) -> MagicMock:
            descriptor = int(arguments[-1])
            held.append(os.dup(descriptor))
            self.assertEqual(arguments[2:4], ["session-counts-fetch", "--counts-lock"])
            self.assertEqual(options, {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL, "start_new_session": True, "pass_fds": (descriptor,)})
            return MagicMock()
        with patch.object(subprocess, "Popen", side_effect=detached) as launch:
            try:
                self.assertTrue(start_session_counts_fetch())
                self.assertTrue(start_session_counts_fetch())
                launch.assert_called_once()
            finally:
                for descriptor in held:
                    os.close(descriptor)
        with patch.object(subprocess, "Popen", side_effect=OSError("cannot detach")):
            self.assertFalse(start_session_counts_fetch())

    def test_legacy_publication_matches_the_previous_claude_producer_counts(self) -> None:
        identity = staff.StaffId("56c41448-ddcd-4d75-b53e-bf93687b217a")
        producer = staff.StaffRow(identity, "producer", "fixture-inactive-producer", staff.STAFF_ROOT,
                                  current_session=identity, home=staff.SessionHome(self.home / ".claude1"),
                                  exited=staff.Exited(RoleWriteTime.now(timezone.utc).isoformat(), "fixture", "fixture stop"))
        read_counts = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_local_session_counts"))
        removed = replace(producer, worktree=staff.RemovedWorktree("natedev", self.root))
        live = sessions.SessionRecord(pid=990901, sessionId=identity, name=removed.name, status="busy",
                                      messagingSocketPath="", updatedAt=1, tmux="", formerNames=[])
        with (patch.object(accounts, "datetime", RoleWriteTime),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((producer,))) as membership,
              patch.object(sessions, "running_sessions", return_value=[]) as running,
              patch.object(accounts, "group_accounts", return_value=accounts.GroupAccounts(producers="claude2")),
              patch.object(accounts, "producer_settings",
                           return_value=models_registry.LaunchSettings("claude", "opus", "high", "")),
              patch.object(accounts, "_local_codex_processes", return_value={}),
              patch.object(accounts, "_session_config_dir",
                           return_value=account.ConfiguredClaudeFolder(self.home / ".claude1"))):
            code, output, errors = self.run_cli("session-counts-read")
            observed = read_counts(include_models=True)
            membership.return_value = staff.StaffSnapshot((removed,))
            running.return_value = [live]
            removed_code, removed_output, removed_errors = self.run_cli("session-counts-read")
        self.assertEqual((code, errors), (0, ""))
        document = cast(accounts.MachineSessionCounts, json.loads(output))
        expected = accounts.MachineSessionCounts(machine=document["machine"], at=RoleWriteTime.now(timezone.utc).isoformat(),
            accounts={"claude2": {"producers": accounts.RoleSessionCountsDocument(
                busy=0, idle=0, paused=0, exited=1, total=1)}},
            unknown_model_names={"claude2": {"producers": [producer.name]}})
        self.assertEqual(output, json.dumps(expected) + "\n")
        self.assertEqual(observed.counts[self.home / ".claude2", "producers"], {producer.current_session: "exited"})
        self.assertEqual((removed_code, removed_errors), (0, ""))
        expected["accounts"] = {"claude1": {"producers": accounts.RoleSessionCountsDocument(
            busy=1, idle=0, paused=0, exited=0, total=1)}}
        expected["unknown_model_names"] = {"claude1": {"producers": [removed.name]}}
        self.assertEqual(removed_output, json.dumps(expected) + "\n")

    def test_legacy_counts_keep_the_previous_model_labels(self) -> None:
        document = accounts.MachineSessionCounts(machine="mac", at=RoleWriteTime.now(timezone.utc).isoformat(),
            accounts={"claude1": {"producers": accounts.RoleSessionCountsDocument(
                busy=1, idle=0, paused=0, exited=0, total=1)}},
            models={"claude1": {"producers": [accounts.SessionModelCountDocument(
                model="gpt-fixture", effort="high", count=1)]}})
        encoded = json.dumps(document)
        self.assertEqual(decode_session_counts(encoded, "mac"), _older_decode_session_counts(encoded, "mac"))

    def test_legacy_counts_merge_a_launch_argument_pair_and_a_footer_pair(self) -> None:
        document = {"machine": "mac", "at": RoleWriteTime.now(timezone.utc).isoformat(),
                    "accounts": {"codex1": {"workers": {"busy": 2, "idle": 0, "paused": 0, "exited": 0, "total": 2}}},
                    "models": {"codex1": {"workers": [
                        {"model": "gpt-6.2-sol", "effort": "high", "count": 1, "names": ["footer-worker"]},
                        {"model": "gpt-6.2-sol", "effort": "high", "count": 1, "names": ["launch-worker"],
                         "launch_only": True},
                    ]}}}
        checked = decode_session_counts(json.dumps(document), "mac")
        assert "models" in checked
        self.assertEqual(checked["models"]["codex1"]["workers"], [
            accounts.SessionModelCountDocument(model="gpt-6.2-sol", effort="high", count=2,
                                               names=["footer-worker", "launch-worker"]),
        ])

    def test_legacy_document_job_counts_validate_entries_before_merging(self) -> None:
        model = "gpt-6.2-sol"
        count = accounts.RoleSessionCountsDocument(busy=2, idle=0, paused=0, exited=0, total=2)
        for role in accounts.DOCUMENT_ROLES:
            with self.subTest(role=role):
                entries: list[accounts.SessionModelCountDocument] = [
                    accounts.SessionModelCountDocument(model=model, effort="high", count=1, names=["footer-job"]),
                    OlderSessionModelCountDocument(model=model, effort="high", count=1, names=["launch-job"],
                                                   launch_only=True),
                ]
                document = accounts.MachineSessionCounts(machine="mac", at=RoleWriteTime.now(timezone.utc).isoformat(),
                    accounts={"codex1": {role: count}}, models={"codex1": {role: entries}})
                checked = decode_session_counts(json.dumps(document), "mac")
                self.assertEqual(checked.get("models"), {"codex1": {role: [
                    accounts.SessionModelCountDocument(model=model, effort="high", count=2,
                                                       names=["footer-job", "launch-job"]),
                ]}})

                entries[0]["names"] = ["footer-job", "extra-job"]
                del entries[1]["names"]
                with self.assertRaisesRegex(ValueError, "invalid document job model names"):
                    _ = decode_session_counts(json.dumps(document), "mac")

    def test_unreadable_claude_counts_keep_valid_codex_counts(self) -> None:
        codex = {"workers": {"busy": 1, "idle": 0, "paused": 0, "exited": 0, "total": 1}}
        document = {"machine": "mac", "at": RoleWriteTime.now(timezone.utc).isoformat(),
                    "claude_registry_unreadable": True,
                    "accounts": {"claude1": {"workers": {"total": "invalid"}}, "codex1": codex},
                    "models": {"claude1": {"designer": "unreadable"}}}
        encoded = json.dumps(document)
        self.assertEqual(decode_session_counts(encoded, "mac"), _older_decode_session_counts(encoded, "mac"))
        self.assertEqual(decode_session_counts(encoded, "mac")["accounts"], {"codex1": codex})

    def test_session_counts_publish_the_legacy_format_with_job_counts_present(self) -> None:
        home = self.home / ".claude1"
        model = accounts.ObservedSessionModel("claude-opus-5-5", "high")
        observed = accounts.LocalRoleSessions(
            {(home, "workers"): {"worker": "idle"}, (home, "spare"): {},
             (home, "designer"): {"designer": "busy"}, (home, "reviewer"): {"reviewer": "busy"}},
            {}, (), (), (), False, frozenset(),
            {(home, "designer"): model}, {(home, "reviewer"): "reviewer"})
        for host, peer in (("natedev", "mac"), ("mac", "natedev")):
            with (self.subTest(host=host), patch.object(remote, "other_machine", return_value=peer),
                  patch.object(accounts, "_local_session_counts", return_value=observed),
                  patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected peer request"))):
                code, output, errors = self.run_cli("session-counts-read")
            self.assertEqual((code, errors), (0, ""))
            payload = _older_decode_session_counts(output, host)
            self.assertEqual(decode_session_counts(output, host), payload)
            self.assertEqual(tuple(payload["accounts"]["claude1"]), ("workers", "spare"))
            self.assertEqual(payload["accounts"]["claude1"]["workers"]["total"], 1)
            self.assertNotIn("models", payload)
            self.assertNotIn("unknown_model_names", payload)

    def test_session_counts_fetch_validates_peer_jobs_before_replacing_the_cache(self) -> None:
        cache = self.root / "peer-counts.json"
        stamp = RoleWriteTime.now(timezone.utc).isoformat()
        job = accounts.RoleSessionCountsDocument(busy=1, idle=0, paused=0, exited=0, total=1)
        peer_counts = accounts.MachineSessionCounts(machine="mac", at=stamp, accounts={"claude1": {}})
        with (patch.object(remote, "other_machine", return_value="mac"),
              patch.object(accounts, "_session_counts_cache", return_value=cache),
              patch.object(role_map, "ssh_role_map") as transport):
            for roles in (("designer",), ("reviewer",), ("designer", "reviewer")):
                with self.subTest(roles=roles):
                    peer_counts["accounts"]["claude1"] = dict.fromkeys(roles, job)
                    peer_counts["models"] = {"claude1": {"designer": [accounts.SessionModelCountDocument(
                        model="claude-opus-5-5", effort="high", count=1)]}} if "designer" in roles else {}
                    peer_counts["unknown_model_names"] = {"claude1": {"reviewer": ["reviewer"]}} if "reviewer" in roles else {}
                    transport.return_value = json.dumps(peer_counts)
                    self.assertEqual(fetch_session_counts(), 0)
                    payload = decode_session_counts(cache.read_text(), "mac")
                    self.assertEqual(tuple(payload["accounts"]["claude1"]), roles)
                    self.assertEqual(bool(payload.get("models")), "designer" in roles)
                    self.assertEqual(bool(payload.get("unknown_model_names")), "reviewer" in roles)

            before = cache.read_text()
            for defect in ("wrong total", "orphan model", "orphan name", "wrong model family"):
                with self.subTest(defect=defect):
                    invalid = cast(accounts.MachineSessionCounts, json.loads(before))
                    if defect == "wrong total":
                        invalid["accounts"]["claude1"]["designer"]["total"] += 1
                    elif defect == "orphan model":
                        del invalid["accounts"]["claude1"]["designer"]
                    elif defect == "orphan name":
                        del invalid["accounts"]["claude1"]["reviewer"]
                    else:
                        invalid.get("models", {})["claude1"]["designer"][0]["model"] = "gpt-fixture"
                    transport.return_value = json.dumps(invalid)
                    self.assertEqual(fetch_session_counts(), 1)
                    self.assertEqual(cache.read_text(), before)

    def test_counts_read_uses_only_local_registries_and_shared_transport_selects_the_peer(self) -> None:
        from scripts.message import sessions
        peer = remote.other_machine()
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        local = "mac" if peer == "natedev" else "natedev"
        with (patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("role fetch")),
              patch.object(accounts, "account_statuses", side_effect=AssertionError("account read")),
              patch.object(subprocess, "run", side_effect=AssertionError("network or process probe"))):
            result, text, error = self.run_cli("session-counts-read")
        self.assertEqual((result, error), (0, ""))
        self.assertEqual(decode_session_counts(text, local)["accounts"], {})
        self.assertEqual({path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}, before)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=text, stderr="")) as fetch:
            self.assertEqual(role_map.ssh_role_map(("session-counts-read",), machine=peer), text)
        fetch.assert_called_once_with(["ssh", *peer_reach.ssh_options(), peer,
            "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py session-counts-read"],
            capture_output=True, text=True, timeout=20)

    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = accounts.main(list(arguments))
        return result, stdout.getvalue(), stderr.getvalue()

    def write_main_config(self) -> None:
        source = {
            "hasCompletedOnboarding": True,
            "lastOnboardingVersion": "2.1.296",
            "installMethod": "native",
            "autoUpdates": False,
            "shiftEnterKeyBindingInstalled": True,
            "mcpServers": {"brp": {"command": "brp"}},
            "remoteDialogSeen": True,
            "hasUsedRemoteControl": True,
            "hasSeenAutoModeEntryWarning": True,
            "hasSeenAutoModeOutsideReadPrompt": False,
            "hasResetAutoModeOptInForDefaultOffer": True,
            "oauthAccount": {"emailAddress": "must-not-copy@example.invalid"},
            "cachedGrowthBookFeatures": {"secret-cache": True},
            "projects": {
                "/trusted": {
                    "hasTrustDialogAccepted": True,
                    "allowedTools": ["Bash(git status)", "Read"],
                    "enabledMcpjsonServers": ["one"],
                    "disabledMcpjsonServers": ["two"],
                    "mcpServers": {"project": {"command": "project"}},
                    "hasClaudeMdExternalIncludesApproved": True,
                    "hasClaudeMdExternalIncludesWarningShown": False,
                    "lastCost": 19.5,
                    "lastSessionId": "must-not-copy",
                },
                "/not-a-project-object": "discard this entry",
            },
        }
        _ = (self.home / ".claude.json").write_text(
            json.dumps(source), encoding="utf-8"
        )

    def correct_links(self, account_dir: Path) -> None:
        _ = account_dir.mkdir(mode=0o700)
        for entry in EXPECTED_SHARED:
            source = self.main_dir / entry
            _ = source.mkdir(exist_ok=True)
            _ = (account_dir / entry).symlink_to(source)

    def write_note(self, label: str, login: str, *, use_credits: str = "") -> None:
        path = Path(os.environ["AGENT_NOTES_DIR"]) / note_name(label)
        _ = path.write_text(f"---\nlogin: {login}\n---\n", encoding="utf-8")
        if use_credits:
            set_config_credits(label, use_credits)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_notes_each_missing_group_and_uses_roles_for_configured_groups(self) -> None:
        self.login_directory("claude1", "unit@example.invalid")
        self.login_directory("claude3", "runner@example.invalid")
        self.login_directory("claude2", "producer@example.invalid")
        groups: tuple[accounts.ClaudeGroup, ...] = accounts.CLAUDE_GROUPS
        labels = {"units": "claude1", "showrunners": "claude3", "producers": "claude2"}
        for configured in ((), ("units",), ("units", "showrunners"), groups):
            with self.subTest(configured=configured):
                for group in accounts.CLAUDE_GROUPS:
                    if group in configured:
                        _ = accounts.set_group_account(group, labels[group], why="fixture")
                code, output, error = self.run_cli("status")
                self.assertEqual((code, error), (0, ""))
                json_code, document, json_error = self.run_cli("status", "--json")
                self.assertEqual((json_code, json_error), (0, ""))
                problems = cast(list[str], json.loads(document)["problems"])
                json_rows = cast(list[dict[str, object]], json.loads(document)["accounts"])
                rows = [tuple(cell.strip() for cell in line.strip("|").split("|"))
                        for line in output.splitlines() if line.startswith("|")][2:]
                for group in accounts.CLAUDE_GROUPS:
                    note = f"{group}: not configured; the role map selects no account; run accounts.py move {group} <claudeN>"
                    missing = group not in configured
                    expected_note = int(missing and group != "producers")
                    self.assertEqual(output.splitlines().count(note), expected_note)
                    self.assertEqual(problems.count(note), expected_note)
                    label = labels[group]
                    row = next(row for row in rows if row[1] == label)
                    json_row = next(row for row in json_rows if row["label"] == label)
                    self.assertEqual(row[2], "" if missing else f"{group} ✓ 0 (busy 0, idle 0, paused 0, exited 0)")
                    expected_roles = ([] if missing else [group, "producers"]
                                      if group == "showrunners" and "producers" not in configured else [group])
                    self.assertEqual(json_row["roles"], expected_roles)
                    if expected_roles == ["showrunners", "producers"]:
                        self.assertIn("producers ✓ (from showrunners) 0 (busy 0, idle 0, paused 0, exited 0)",
                                      [cells[2] for cells in rows])
                if not configured:
                    self.assertFalse(accounts.groups_file().exists())

    def test_group_note_labels_map_each_configured_group_and_omit_unconfigured_groups(self) -> None:
        self.write_note("claude1", "unit@example.invalid")
        self.write_note("claude3", "runner@example.invalid")
        _ = accounts.set_group_account("units", "claude1", why="fixture", now=datetime.now(timezone.utc))
        self.assertEqual(accounts.group_note_labels(), {"units": "claude1"})
        _ = accounts.set_group_account("showrunners", "claude3", why="fixture", now=datetime.now(timezone.utc))
        self.assertEqual(accounts.group_note_labels(), {"units": "claude1", "showrunners": "claude3", "producers": "claude3"})

    def test_group_note_labels_resolve_a_stored_default_from_its_actual_login(self) -> None:
        self.write_note("claude2", "home@example.invalid")
        _ = (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "home@example.invalid"}}))
        path = checked_groups_file(accounts.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text('{"units": "default"}')
        self.assertEqual(accounts.group_note_labels(), {})
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit", label="default", account_label="claude2")])
        self.assertEqual(accounts.group_note_labels(), {"units": "claude2"})
        _ = (self.home / ".claude.json").write_text("not json")
        self.assertEqual(accounts.group_note_labels(), {"units": "claude2"})

    def codex_login(self, login: str, home: Path | None = None) -> None:
        """Sign the Codex home in the way Codex stores it: the login is a claim of its id token."""
        claims = base64.urlsafe_b64encode(json.dumps({"email": login}).encode()).decode().rstrip("=")
        codex_home = self.home / ".codex" if home is None else home
        codex_home.mkdir(exist_ok=True)
        _ = (codex_home / "auth.json").write_text(
            json.dumps({"tokens": {"id_token": f"header.{claims}.signature"}}), encoding="utf-8",
        )

    def write_identity(self, label: str, login: str) -> None:
        _ = (accounts.account_dir(label) / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": login}}), encoding="utf-8",
        )

    def test_weekly_quota_uses_the_current_sign_in_instead_of_the_saved_directory_login(self) -> None:
        original = "original@example.invalid"
        changed = "changed@example.invalid"
        self.login_directory("claude1", original, note_label="claude1")
        now = datetime.now(timezone.utc)
        reset = now + timedelta(days=1)
        stored = usage_store.UsageReadings()
        for login, left in ((original, 4), (changed, 9)):
            stored[login] = usage_store.StoredUsage(
                weekly=usage_store.StoredWindow(left=left, resets=reset.isoformat(), at=now.isoformat()))
        identity = accounts.account_dir("claude1") / ".claude.json"
        stored.directory_logins[f"Claude:{identity.parent}"] = original
        sessions = accounts.LocalRoleSessions({}, {}, (), (), (), False, frozenset())
        with (patch.object(usage_store, "load", return_value=stored),
              patch.object(accounts, "_read_local_role_sessions", return_value=sessions)):
            expected_cases: tuple[tuple[str, dict[str, accounts.WeeklyQuota]], ...] = (
                (original, {"claude1": accounts.WeeklyQuota(4, reset)}),
                ("", {}),
                (changed, {"claude1": accounts.WeeklyQuota(9, reset)}),
            )
            for login, expected in expected_cases:
                with self.subTest(signed_in=bool(login), changed=login == changed):
                    if login:
                        self.write_identity("claude1", login)
                    else:
                        _ = identity.write_text("{}", encoding="utf-8")
                    reading = accounts.read_status(source=accounts.StoredUsageOnly())
                    row = next(row for row in reading.rows if row.label == "claude1")
                    if expected:
                        self.assertEqual(row.weekly_left_percent, expected["claude1"].left)
                        self.assertEqual(row.resets_at, reset)
                    else:
                        self.assertIsInstance(row.weekly_left_percent, accounts.StatusUnavailable)
                    self.assertEqual(accounts.stored_weekly_quotas(now), expected)

    def logged_in(self) -> account.Account:
        return account.Account("claude", "owner@example.invalid", "claude2")

    def login_directory(self, label: str, login: str, *, default: bool = False, note_label: str = "") -> None:
        for name in ("projects", "sessions"):
            (self.main_dir / name).mkdir(exist_ok=True)
        if not (self.home / ".claude.json").exists():
            _ = (self.home / ".claude.json").write_text("{}")
        create_claude_move_account(label, login)
        if default:
            _ = (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": login}}), encoding="utf-8")
        if note_label:
            self.write_note(note_label, login)

    def seed_room(self, login: str, days: float = 2) -> None:
        stored_room(login, 80, datetime.now(timezone.utc) + timedelta(days=days))

    def write_readings(self, readings: list[accounts.QuotaReading]) -> None:
        log = accounts.readings_file()
        log.parent.mkdir(parents=True, exist_ok=True)
        _ = log.write_text("".join(json.dumps(reading) + "\n" for reading in readings), encoding="utf-8")

    def write_role_history(self, changes: list[accounts.HistoricalRoleChange]) -> None:
        log = accounts.roles_history_file()
        log.parent.mkdir(parents=True, exist_ok=True)
        _ = log.write_text("".join(json.dumps(change) + "\n" for change in changes), encoding="utf-8")

        configuration = accounts.accounts_config_file()
        configuration.parent.mkdir(parents=True, exist_ok=True)
        saved = cast(dict[str, object], json.loads(configuration.read_text())) if configuration.exists() else {}
        saved["home_cutovers"] = [{"at": "2026-10-13T00:00:00Z", "label": "claude2", "login": "main@example.invalid"}]
        _ = configuration.write_text(json.dumps(saved))

    def select_named_unit(self, label: str) -> None:
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text(json.dumps(accounts.AccountsConfiguration(unit=label)), encoding="utf-8")
        path = checked_groups_file(accounts.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": label}))

    def test_exec_claude_uses_default_home_and_removes_inherited_account_settings(self) -> None:

        arguments = ["--resume", "conversation id", "--", "quoted argument"]
        for tty, probe in ((False, False), (True, False), (False, True)):
            with (self.subTest(tty=tty, probe=probe), patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "inherited"),
                      "CLAUDE_CODE_REMOTE_MEMORY_DIR": str(self.root / "inherited-memory"),
                      "CLAUDE_CODE_OAUTH_TOKEN": "fixture-token", "KEEP": "yes",
                      "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
                      "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}), patch.object(accounts, "prepared_account") as prepare, patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")), patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")), patch.object(sys.stdin, "isatty", return_value=tty), patch.object(os, "execvpe") as launch):
                self.assertEqual(self.run_cli("exec", *(["--probe"] if probe else []),
                                              "claude", *arguments), (0, "", ""))
                prepare.assert_not_called()
                launch.assert_called_once()
                program, argv, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                claude = str(self.home / ".local/bin/claude")
                if tty:
                    self.assertEqual(program, str(accounts.SCRIPTS / "lib/py"))
                    self.assertEqual(argv, [str(accounts.SCRIPTS / "lib/py"), str(accounts.SCRIPTS / "lib/relaunch.py"),
                                           "run", "--", claude, *arguments])
                else:
                    self.assertEqual((program, argv), (claude, [claude, *arguments]))
                self.assertNotIn("CLAUDE_CONFIG_DIR", environment)
                self.assertNotIn("CLAUDE_CODE_REMOTE_MEMORY_DIR", environment)
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", environment)
                self.assertEqual(environment["KEEP"], "yes")
                self.assertEqual(environment.get("CLAUDE_PROBE_SESSION"), "1" if probe else None)

    def test_exec_default_login_without_named_dirs_preserves_arguments_and_removes_config_override(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        before = set(self.home.iterdir())
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "inherited")}), patch.object(os, "execvpe") as launch:
            result = self.run_cli("exec", "claude2", "--version", "--", "quoted argument")
        self.assertEqual(result, (0, "", ""))
        environment = {**os.environ, **named_environment(accounts.account_dir("claude2"))}
        launch.assert_called_once_with(str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), "--version", "--", "quoted argument"], environment)
        self.assertEqual(set(self.home.iterdir()), before)
        self.assertFalse(accounts.accounts_config_file().exists())
        self.assertFalse(accounts.roles_history_file().exists())

    def test_exec_probe_marks_the_launched_environment_and_consumes_its_option(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        cases = ((False, ["claude2"]), (True, ["--probe", "claude2"]), (True, ["--probe", "claude"]))
        for probe, account_options in cases:
            with self.subTest(account_options=account_options), patch.dict(os.environ):
                _ = os.environ.pop("CLAUDE_PROBE_SESSION", None)
                os.environ.update(SHOWRUNNER_UNIT="show/demo-unit", SHOWRUNNER_UNIT_ID="id-demo")
                inherited = {"SHOWRUNNER_PRIVATE_TEST": "private", "CLAUDE_CODE_SESSION_ID": "old-claude",
                             "CODEX_THREAD_ID": "old-codex"}
                os.environ.update(inherited)
                with patch.object(os, "execvpe") as launch:
                    self.assertEqual(self.run_cli("exec", *account_options,
                                                  "-n", "throwaway", "--version"), (0, "", ""))
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[:2], (str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), "-n", "throwaway", "--version"]))
                environment = cast(dict[str, str], launch.call_args.args[2])
                if probe:
                    self.assertEqual(environment["CLAUDE_PROBE_SESSION"], "1")
                    self.assertNotIn("SHOWRUNNER_UNIT", environment)
                    self.assertNotIn("SHOWRUNNER_UNIT_ID", environment)
                    for name in inherited:
                        self.assertNotIn(name, environment)
                else:
                    self.assertNotIn("CLAUDE_PROBE_SESSION", environment)
                    self.assertFalse(any(name.startswith("SHOWRUNNER_") for name in environment))
                    for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
                        self.assertEqual(environment[name], inherited[name])

    def test_exec_probe_preserves_claude_options_that_share_accounts_option_names(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        registry = write_registry(self.main_dir / "config/models.conf")
        arguments = ["--model", "haiku", "--help", "--detail"]
        with (patch.dict(os.environ, {"PATH": str(self.home / ".local/bin") + os.pathsep + MODELS_RESOLVER_PATH,
                                     "CONF_DIR": str(registry.parent),
                                     "MODELS_CONFIG_PUBLISH": "0"}),
              patch.object(os, "execvpe") as launch):
            self.assertEqual(self.run_cli("exec", "--probe", "claude2", *arguments), (0, "", ""))
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[:2], (str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), *arguments]))
        self.assertEqual(launch.call_args.args[2]["CLAUDE_PROBE_SESSION"], "1")

    def test_exec_probe_after_the_account_passes_through_to_claude_unmarked(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        with patch.dict(os.environ):
            _ = os.environ.pop("CLAUDE_PROBE_SESSION", None)
            with patch.object(os, "execvpe") as launch:
                self.assertEqual(self.run_cli("exec", "claude2", "--probe"), (0, "", ""))
        launch.assert_called_once()
        program, arguments, _ = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
        self.assertEqual(program, str(self.home / ".local/bin/claude"))
        self.assertEqual(UUID(arguments[2]).version, 4)
        self.assertEqual(arguments, [program, "--session-id", arguments[2], "--probe"])
        self.assertNotIn("CLAUDE_PROBE_SESSION", cast(dict[str, str], launch.call_args.args[2]))

    def test_legacy_exec_alias_selects_the_numbered_configuration(self) -> None:
        self.login_directory("claude1", "main@example.invalid", default=True)
        self.login_directory("claude2", "two@example.invalid")
        with patch.object(os, "execvpe") as launch:
            self.assertEqual(self.run_cli("exec", "claude 2", "--version"), (0, "", ""))
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[2]["CLAUDE_CONFIG_DIR"], str(self.home / ".claude2"))

    def test_move_units_accepts_both_spellings_and_selects_the_same_directory(self) -> None:
        self.login_directory("claude1", "main@example.invalid", default=True)
        self.login_directory("claude2", "two@example.invalid")
        self.seed_room("two@example.invalid")
        for label in ("claude2", "claude 2"):
            with self.subTest(label=label):
                code, stdout, stderr = self.run_cli("move", "units", label)
                self.assertEqual((code, stderr), (0, ""))
                self.assertNotRegex(stdout, r"(?:claude|codex) [1-9][0-9]*")
                self.assertEqual(accounts.role_account("unit"),
                                 accounts.NamedAccount("claude2", self.home / ".claude2"))

    def test_legacy_configuration_reads_are_canonical_and_do_not_write(self) -> None:
        self.login_directory("claude1", "main@example.invalid", default=True)
        self.login_directory("claude2", "two@example.invalid")
        self.write_note("codex2", "worker@example.invalid")
        self.codex_login("worker@example.invalid", self.home / ".codex2")
        groups, config, history = checked_groups_file(accounts.groups_file()), accounts.accounts_config_file(), accounts.roles_history_file()
        for path in (groups, config, history):
            path.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text('{"units": "claude 2", "showrunners": "claude 2"}\n')
        _ = config.write_text('{"workers": "codex 2"}\n')
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit",
            label="claude 2", account_label="claude 2")])
        before = {path: path.read_bytes() for path in (groups, config, history)}
        self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount("claude2", self.home / ".claude2"))
        self.assertEqual(agent_accounts.workers_home(), self.home / ".codex2")
        self.assertIn("codex2", self.run_cli("role", "workers")[1])
        for path, original in before.items():
            self.assertEqual(path.read_bytes(), original)
        _ = accounts.set_group_account("units", "claude 2", why="canonical write")
        self.assertEqual(stored_group_labels(groups), {"units": "claude2", "showrunners": "claude 2"})
        self.assertEqual(self.run_cli("set-role", "workers", "codex 2")[0], 0)
        self.assertNotIn("codex 2", config.read_text())
        self.assertEqual(history.read_bytes()[:len(before[history])], before[history])

    def test_burn_combines_legacy_and_canonical_history_without_rewriting_it(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit",
            label="claude 2", account_label="claude 2"),
            accounts.RoleChange(at="2026-10-09T12:00:00Z", role="unit", label="claude2", account_label="claude2")])
        self.write_readings([accounts.QuotaReading(account=label, at=at, remaining=left)
            for label, at, left in (("claude 2", "2026-10-09T00:00:00Z", 90),
                                    ("claude2", "2026-10-10T00:00:00Z", 70))])
        paths = (accounts.roles_history_file(), accounts.readings_file())
        before = [path.read_bytes() for path in paths]
        results = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc))
        self.assertEqual({result.label for result in results}, {"claude2"})
        self.assertEqual(sum(result.points for result in results), 20)
        self.assertEqual(sum(result.observed_days for result in results), 1)
        self.assertTrue(any("unit directors" in result.roles for result in results))
        self.assertEqual([path.read_bytes() for path in paths], before)

    def test_burn_preserves_unit_spend_while_migrating_legacy_worker_role_history(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        _ = self.workers_fixture()
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit",
            label="claude2", account_label="claude2")])
        path = accounts.roles_history_file()
        with path.open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps({"at": "2026-10-09T12:00:00Z", "role": "seats",
                                        "label": "codex1", "account_label": "codex1"}) + "\n")
        self.write_readings([accounts.QuotaReading(account="claude2", at=at, remaining=left)
            for at, left in (("2026-10-09T00:00:00Z", 90), ("2026-10-10T00:00:00Z", 70))])
        inode = path.stat().st_ino
        results = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc))
        self.assertEqual([(result.label, result.points, result.observed_days) for result in results], [("claude2", 20, 1)])
        self.assertIn("unit directors", results[0].roles)
        self.assertEqual(json.loads(path.read_text().splitlines()[1])["role"], "workers")
        self.assertEqual(path.stat().st_ino, inode)
        unchanged = path.stat().st_mtime_ns
        self.assertEqual(accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc)), results)
        self.assertEqual(path.stat().st_mtime_ns, unchanged)

    def test_role_history_conversion_waits_for_the_writers_lock_at_the_selected_config_path(self) -> None:
        self.write_role_history([])
        history = accounts.roles_history_file()
        original = json.dumps({"role": "seats", "label": "codex1"}) + "\n"
        _ = history.write_text(original)
        state = worker_names.migrated_accounts_state(self.home)
        state.file.parent.mkdir(parents=True, exist_ok=True)
        _ = state.file.write_text("{}\n")
        flock = fcntl.flock

        def acquire_without_waiting(descriptor: int, operation: int) -> None:
            flock(descriptor, operation | fcntl.LOCK_NB)

        with worker_names.roles_lock() as locked:
            self.assertEqual(locked, state)
            with patch.object(fcntl, "flock", side_effect=acquire_without_waiting):
                with self.assertRaises(BlockingIOError):
                    _ = worker_names.role_history_lines(history)
            self.assertEqual(history.read_text(), original)
        lines = worker_names.role_history_lines(history)
        self.assertEqual(json.loads(lines[0])["role"], "workers")

    def test_exec_default_removes_inherited_config_directory_and_oauth_token(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        with (
            patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "inherited", "CLAUDE_CODE_OAUTH_TOKEN": "fixture-token"}),
            patch.object(os, "execvpe") as launch,
        ):
            expected = dict(os.environ)
            expected.update(named_environment(accounts.account_dir("claude2")))
            del expected["CLAUDE_CODE_OAUTH_TOKEN"]
            folder = self.root / "session" / Path.cwd().name
            expected.update(TMPDIR=str(folder), CLAUDE_SESSION_FOLDER=folder.name)
            self.assertEqual(self.run_cli("exec", "claude2", "--resume", "same-id"), (0, "", ""))
        launch.assert_called_once_with(str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), "--resume", "same-id"], expected)

    def test_move_refuses_a_target_without_a_local_login_before_stop(self) -> None:
        from scripts.agents import inventory

        self.login_directory("claude3", "unit@example.invalid")
        directory = accounts.account_dir("claude3")
        agent_accounts.claude_config_file(directory).unlink()
        owner = inventory.ListedSession("move-id", 998071, "fixture", "fixture session", "top-level",
                                        self.home / ".claude1", "", "", "")
        with (patch.object(inventory, "listing", return_value=[owner]),
              patch.object(stop_resume, "move_sessions", return_value=[]) as moved):
            code, output, error = self.run_cli("move", owner.name, "claude3")
        self.assertEqual((code, output), (1, ""))
        command = f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={shlex.quote(str(directory))} claude"
        self.assertEqual(error.splitlines(), [
            "accounts: claude3 has no sign-in on this machine; sign in first. "
            + f"Run {command}, then /login",
        ])
        moved.assert_not_called()

    def test_move_cli_records_single_group_and_ambiguous_refusals(self) -> None:
        from scripts.agents import inventory, pane_record

        owner = inventory.ListedSession("fixture-id", 998071, "fixture", "fixture", "top-level",
                                        self.home / ".claude1", "", "", "")
        target = accounts.MoveTargetReady(accounts.NamedAccount("claude2", self.home / ".claude2"))
        with (patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"),
              patch.object(pane_record, "read_strict", side_effect=AssertionError("read panes on refusal")),
              patch.object(stop_resume, "_run_moves", side_effect=AssertionError("started a refused move")),
              patch.object(accounts, "check_move_target",
                           side_effect=[accounts.MoveRefused("Fixture target refused.")] * 2 + [target]),
              patch.object(inventory, "listing", side_effect=[
                  [owner], [owner, replace(owner, session_id="other-id", pid=998072)]])):
            self.assertEqual(self.run_cli("move", owner.name, "claude2")[0], 1)
            self.assertEqual(self.run_cli("move", "units", "claude2")[0], 1)
            self.assertEqual(self.run_cli("move", owner.name, "claude2")[0], 1)
            ambiguous, group, single = moves.read_move_progress()
        for batch in (single, group, ambiguous):
            self.assertEqual(batch.target, "claude2")
            self.assertEqual(batch.cause, "by hand")
            self.assertIsInstance(batch.members[0].state, moves.MemberMoveFailed)
        self.assertEqual(single.members[0].member.reference, owner.session_id)
        self.assertEqual(group.group, "units")
        self.assertEqual(group.members[0].kind, moves.MoveMemberKind.REQUEST)
        self.assertEqual(ambiguous.members[0].kind, moves.MoveMemberKind.REQUEST)
        failure = ambiguous.members[0].state
        assert isinstance(failure, moves.MemberMoveFailed)
        self.assertIn("names multiple live sessions", failure.reason)

    def test_move_cli_records_the_native_id_for_two_processes_with_one_session(self) -> None:
        from scripts.agents import inventory

        owner = inventory.ListedSession("fixture-id", 998071, "fixture", "fixture", "top-level",
                                        self.home / ".claude1", "", "", "")
        target = accounts.MoveTargetReady(accounts.NamedAccount("claude2", self.home / ".claude2"))
        with (patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"),
              patch.object(stop_resume, "_run_moves", side_effect=AssertionError("started a refused move")),
              patch.object(accounts, "check_move_target",
                           side_effect=[accounts.MoveRefused("Fixture target refused."), target]),
              patch.object(inventory, "listing", return_value=[owner, replace(owner, pid=998072)])):
            for _attempt in range(2):
                self.assertEqual(self.run_cli("move", owner.name, "claude2")[0], 1)
            target_ready, target_refused = moves.read_move_progress()
        for batch, reason in ((target_ready, "names multiple live sessions"), (target_refused, "Fixture target refused.")):
            row, = batch.members
            self.assertEqual(row.member.reference, owner.session_id)
            self.assertIs(row.kind, moves.MoveMemberKind.NATIVE)
            self.assertIsInstance(row.state, moves.MemberMoveFailed)
            assert isinstance(row.state, moves.MemberMoveFailed)
            self.assertIn(reason, row.state.reason)

    def test_progress_keeps_target_and_multiple_process_refusals_in_selection_order(self) -> None:
        from scripts.agents import pane_record
        from scripts.agents.inventory import ListedSession

        selection = ("fixture-first", "fixture-second", "fixture-third")
        live = tuple(ListedSession(selection[1], pid, "fixture", "fixture session", "top-level",
                                   self.home / ".claude1", "", "", "") for pid in (998071, 998072))
        accepted = accounts.MoveTargetReady(accounts.NamedAccount("claude2", self.home / ".claude2"))
        with (patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(pane_record, "read_strict", return_value={}),
              patch.object(stop_resume, "_run_moves", return_value=[
                  stop_results.ClaudeUp(selection[0], "fixture", "claude2"),
                  stop_results.ClaudeUp(selection[2], "fixture", "claude2")]) as run,
              patch.object(accounts, "check_move_target", side_effect=[accounts.MoveRefused("Target refused."), accepted])):
            rejected = accounts.move_sessions(selection, "claude2", why="fixture", live=live)
            run.assert_not_called()
            outcome = accounts.move_sessions(selection, "claude2", why="fixture", live=live)
        self.assertEqual(rejected, tuple(accounts.SessionMoveRefused(identity, "Target refused.") for identity in selection))
        self.assertEqual(outcome[1], accounts.SessionMoveRefused(selection[1], "session has several live processes"))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], [selection[0], selection[2]])
        with patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"):
            current, refused = moves.read_move_progress()
        for batch in (current, refused):
            self.assertEqual(tuple(row.member.reference for row in batch.members), selection)
        self.assertEqual([row.state.reason for row in refused.members if isinstance(row.state, moves.MemberMoveFailed)],
                         ["Target refused."] * 3)
        failure = current.members[1].state
        self.assertIsInstance(failure, moves.MemberMoveFailed)
        assert isinstance(failure, moves.MemberMoveFailed)
        self.assertEqual(failure.reason, "session has several live processes")
        self.assertEqual(failure.target, "claude2")

    def test_move_refuses_missing_credentials_before_stop(self) -> None:
        from scripts.agents import inventory

        self.login_directory("claude3", "unit@example.invalid")
        directory = accounts.account_dir("claude3")
        (directory / ".credentials.json").unlink()
        owner = inventory.ListedSession("move-id", 998071, "fixture", "fixture session", "top-level",
                                        self.home / ".claude1", "", "", "")
        with (patch.object(sys, "platform", "linux"),
              patch.object(inventory, "listing", return_value=[owner]),
              patch.object(stop_resume, "move_sessions", return_value=[]) as moved):
            code, output, error = self.run_cli("move", owner.name, "claude3")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("claude3 has no sign-in on this machine", error)
        self.assertNotIn("Login end date is unknown", error)
        self.assertNotIn("@", error)
        moved.assert_not_called()

    def test_move_target_refuses_a_record_without_refresh_expiry(self) -> None:
        self.login_directory("claude3", "unit@example.invalid")
        directory = accounts.account_dir("claude3")
        _ = (directory / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "refreshToken": "fixture", "expiresAt": 4102444800000,
        }}))
        result = accounts.check_move_target("claude3", datetime(2026, 11, 20, tzinfo=timezone.utc))
        self.assertIsInstance(result, accounts.MoveRefused)
        assert isinstance(result, accounts.MoveRefused)
        self.assertIn("claude3 has no sign-in on this machine", result.reason)
        self.assertIn("Login end date is unknown", result.reason)
        self.assertNotIn("@", result.reason)

    def test_move_target_checks_token_expiry_before_usage(self) -> None:
        self.login_directory("claude3", "unit@example.invalid")
        directory = accounts.account_dir("claude3")
        now = datetime(2026, 11, 20, tzinfo=timezone.utc)
        cutoff = int(now.timestamp() * 1000)
        for token_key, expiry_key, expires in (("refreshToken", "refreshTokenExpiresAt", cutoff),
                                               ("accessToken", "expiresAt", cutoff + 60_000),
                                               ("refreshToken", "refreshTokenExpiresAt", cutoff + 60_000)):
            with self.subTest(token_key=token_key, expires=expires):
                _ = (directory / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
                    token_key: "fixture", expiry_key: expires,
                }}))
                with (patch.object(agent_accounts, "claude_credentials", wraps=agent_accounts.claude_credentials) as metadata,
                      patch.object(refusals, "stored_reading", return_value=refusals.NoReading()) as usage):
                    result = accounts.check_move_target("claude3", now)
                metadata.assert_called_once_with(directory)
                if expires <= cutoff:
                    self.assertIsInstance(result, accounts.MoveRefused)
                    assert isinstance(result, accounts.MoveRefused)
                    self.assertIn("claude3 has no sign-in on this machine", result.reason)
                    self.assertNotIn("unit@example.invalid", result.reason)
                    usage.assert_not_called()
                else:
                    self.assertEqual(result, accounts.MoveTargetReady(accounts.NamedAccount("claude3", directory),
                        ("no fresh usage reading for claude3 (last reading unknown)",)))
                    usage.assert_called_once_with("claude", "unit@example.invalid", now)

    def test_move_target_refuses_an_expired_access_token_without_a_refresh_token(self) -> None:
        self.login_directory("claude3", "unit@example.invalid")
        directory = accounts.account_dir("claude3")
        now = datetime(2026, 11, 20, tzinfo=timezone.utc)
        cutoff = int(now.timestamp() * 1000)
        _ = (directory / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture", "expiresAt": cutoff - 1, "refreshTokenExpiresAt": cutoff + 60_000,
        }}))
        with patch.object(refusals, "stored_reading") as usage:
            result = accounts.check_move_target("claude3", now)
        self.assertIsInstance(result, accounts.MoveRefused)
        assert isinstance(result, accounts.MoveRefused)
        self.assertIn("claude3 has no sign-in on this machine", result.reason)
        usage.assert_not_called()

    def test_move_target_refuses_future_refresh_expiry_without_tokens(self) -> None:
        self.login_directory("claude3", "unit@example.invalid")
        directory = accounts.account_dir("claude3")
        now = datetime(2026, 11, 20, tzinfo=timezone.utc)
        for tokens in ({}, {"accessToken": "", "refreshToken": None}):
            _ = (directory / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
                **tokens, "refreshTokenExpiresAt": int(now.timestamp() * 1000) + 60_000,
            }}))
            with patch.object(refusals, "stored_reading") as usage:
                result = accounts.check_move_target("claude3", now)
            self.assertIsInstance(result, accounts.MoveRefused)
            assert isinstance(result, accounts.MoveRefused)
            self.assertIn("claude3 has no sign-in on this machine", result.reason)
            usage.assert_not_called()

    def seed_claude_credit_check(self, *, setting: str = "none", age_minutes: int = 0,
                                 weekly: float = 0, five_hour: float = 100) -> tuple[datetime, datetime]:
        self.login_directory("claude3", "credit-check@example.invalid")
        _ = write_config_fixture(conf.path("accounts"),
            f"claude_credit_accounts={setting}\nusage_stale_minutes=10\n"
            + "login_probe_directory=/tmp\nlogin_probe_timeout_seconds=120\n")
        now = datetime.now(timezone.utc)
        at = (now - timedelta(minutes=age_minutes)).isoformat()
        reset = now + timedelta(days=2)
        with usage_store.read_lock():
            usage_store.write({"credit-check@example.invalid": usage_store.StoredUsage(
                weekly=usage_store.StoredWindow(left=weekly, at=at, resets=reset.isoformat()),
                five_hour=usage_store.StoredWindow(left=five_hour, at=at, resets=(now + timedelta(hours=2)).isoformat()),
                claude_credits=usage_store.StoredClaudeCredits(
                    provider_use=agent_accounts.ClaudeProviderCreditUse.ENABLED,
                    credits_can_pay=agent_accounts.ClaudeCreditsCanPay.YES, balance_usd=10, at=at),
            )})
        return now, reset

    def test_move_target_refuses_fresh_zero_with_credit_use_off_and_a_positive_balance(self) -> None:
        for weekly, five_hour, window in ((0, 100, "weekly"), (100, 0, "5-hour")):
            with self.subTest(window=window):
                now, _ = self.seed_claude_credit_check(weekly=weekly, five_hour=five_hour)
                result = accounts.check_move_target("claude3", now)
                assert isinstance(result, accounts.MoveRefused)
                self.assertIn("claude3", result.reason)
                self.assertIn(window, result.reason)
                self.assertIsInstance(accounts.pick("claude", now), accounts.NoAccountWithRoom)

    def test_move_target_accepts_fresh_zero_with_credit_use_on_and_a_positive_balance(self) -> None:
        login = "credit-check@example.invalid"
        for weekly, five_hour in ((0, 100), (100, 0)):
            with self.subTest(weekly=weekly, five_hour=five_hour):
                now, _ = self.seed_claude_credit_check(setting="claude3", weekly=weekly, five_hour=five_hour)
                self.assertEqual(accounts.check_move_target("claude3", now),
                    accounts.MoveTargetReady(accounts.NamedAccount("claude3", accounts.account_dir("claude3"))))
                saved = usage_store.load()
                del saved[login]["claude_credits"]
                saved[login]["credits"] = usage_store.StoredCredits(balance="10", at=now.isoformat())
                usage_store.write(saved)
                self.assertIsInstance(accounts.check_move_target("claude3", now), accounts.MoveRefused)

    def test_move_target_refuses_fresh_zero_with_an_unknown_reset(self) -> None:
        login = "credit-check@example.invalid"
        for weekly, five_hour, field, name in ((0, 100, "weekly", "weekly"), (100, 0, "five_hour", "5-hour")):
            with self.subTest(window=name):
                now, _ = self.seed_claude_credit_check(weekly=weekly, five_hour=five_hour)
                saved = usage_store.load()
                window = saved[login].get("weekly") if field == "weekly" else saved[login].get("five_hour")
                assert window is not None
                window["resets"] = ""
                usage_store.write(saved)
                result = accounts.check_move_target("claude3", now)
                assert isinstance(result, accounts.MoveRefused)
                self.assertIn(f"{name} 0% left, resets unknown", result.reason)

    def test_exec_checks_weekly_credit_only_for_claude_sessions(self) -> None:
        _, reset = self.seed_claude_credit_check()
        local = reset.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d %H:%M %z")
        reason = "accounts: claude3 has credit use off and no weekly usage left. " + f"Weekly usage resets at {local}."
        with patch.object(accounts, "launch_shell_environment") as shell:
            for arguments in (("claude3",), ("claude3", "-p", "hello"), ("--probe", "claude3", "-p", "hello")):
                with self.subTest(arguments=arguments):
                    self.assertEqual(self.run_cli("exec", *arguments), (2, "", reason + "\n"))
        shell.assert_not_called()

        _ = (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "credit-check@example.invalid"}}))
        named_home = str(self.home / ".claude3")
        claude = str(self.home / ".local/bin/claude")
        login_variables = {"CLAUDE_CODE_OAUTH_TOKEN": "fixture-oauth",
                           "ANTHROPIC_AUTH_TOKEN": "fixture-auth", "ANTHROPIC_API_KEY": "fixture-api-key"}
        maintenance = ((("auth", "status"), ["auth", "status"]),
                       (("--version",), ["--version"]), (("--help",), ["--help"]))
        login = (("login",), ["auth", "login"])
        for selection, config_dir, cases in (
            (("claude3",), named_home, (*maintenance, login)),
            (("claude",), None, (*maintenance, login)),
            (("--bare", "claude"), named_home, maintenance),
        ):
            inherited = {"CLAUDE_CONFIG_DIR": named_home if selection[0] == "--bare" else str(self.root / "inherited")}
            for arguments, expected_arguments in cases:
                is_login = arguments == login[0]
                with (self.subTest(selection=selection, arguments=arguments),
                      patch.dict(os.environ, {**inherited, **(login_variables if is_login else {})}),
                      patch.object(sys.stdin, "isatty", return_value=is_login),
                      patch.object(os, "execvpe") as launch):
                    self.assertEqual(self.run_cli("exec", *selection, *arguments), (0, "", ""))
                    launch.assert_called_once()
                    program, argv, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                    self.assertEqual((program, argv), (claude, [claude, *expected_arguments]))
                    self.assertEqual(environment.get("CLAUDE_CONFIG_DIR"), config_dir)
                    self.assertNotIn("CLAUDE_SESSION_FOLDER", environment)
                    for name in login_variables:
                        self.assertNotIn(name, environment)

    def test_exec_checks_the_resolved_numbered_claude_home(self) -> None:
        _ = self.seed_claude_credit_check()
        preview = accounts.prepared_account_preview("claude3", resume=False)
        assert isinstance(preview, accounts.AccountRefused)
        default_settings = self.home / ".claude.json"
        named_home = accounts.account_dir("claude3")
        _ = default_settings.write_text(json.dumps({"oauthAccount": {"emailAddress": "credit-check@example.invalid"}}))
        def shell(_directory: Path) -> dict[str, str]:
            return {}

        with (patch.object(accounts, "launch_shell_environment", side_effect=shell),
              patch.object(accounts, "_launch_program", return_value="/fixture/claude"),
              patch.object(accounts, "_exec_agent", return_value=0) as execute):
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(named_home)}):
                self.assertEqual(self.run_cli("exec", "--bare", "claude"), (2, "", preview.reason + "\n"))
            self.assertEqual(self.run_cli("exec", "claude"), (2, "", preview.reason + "\n"))
            execute.assert_not_called()

            _ = default_settings.write_text(json.dumps({"oauthAccount": {"emailAddress": "unnoted@example.invalid"}}))
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(named_home)}):
                self.assertEqual(self.run_cli("exec", "claude"), (0, "", ""))
            unnoted = self.root / "custom-home"
            unnoted.mkdir()
            _ = (unnoted / ".claude.json").write_text(default_settings.read_text())
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(unnoted)}):
                self.assertEqual(self.run_cli("exec", "--bare", "claude"), (0, "", ""))
            self.assertEqual(execute.call_count, 2)

    def test_bare_exec_uses_override_presence_before_the_weekly_check(self) -> None:
        _ = self.seed_claude_credit_check()
        with (patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(accounts.account_dir("claude3"))}),
              patch.object(accounts, "launch_shell_environment", return_value={}),
              patch.object(accounts, "_launch_program", return_value="/fixture/claude"),
              patch.object(accounts, "_exec_agent", return_value=0) as execute):
            status, _, _ = self.run_cli("exec", "--bare", "claude")
            self.assertEqual(status, 2)
            execute.assert_not_called()
            with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": ""}):
                self.assertEqual(self.run_cli("exec", "--bare", "claude"), (0, "", ""))
            execute.assert_called_once()

    def test_move_target_accepts_zero_readings_after_their_windows_reset(self) -> None:
        login = "credit-check@example.invalid"
        for weekly, five in ((0, 100), (100, 0)):
            with self.subTest(weekly=weekly, five_hour=five):
                now, _ = self.seed_claude_credit_check(weekly=weekly, five_hour=five, age_minutes=2)
                saved = usage_store.load()
                window = saved[login].get("weekly") if weekly == 0 else saved[login].get("five_hour")
                assert window is not None
                reset = now + timedelta(minutes=1)
                window["resets"] = reset.isoformat()
                usage_store.write(saved)
                self.assertIsInstance(accounts.check_move_target("claude3", now), accounts.MoveRefused)
                self.assertEqual(accounts.check_move_target("claude3", reset),
                    accounts.MoveTargetReady(accounts.NamedAccount("claude3", accounts.account_dir("claude3"))))

    def test_group_launch_and_preview_return_the_weekly_credit_refusal(self) -> None:
        _ = self.seed_claude_credit_check()
        selected = accounts.NamedAccount("claude3", accounts.account_dir("claude3"))
        preview = accounts.prepared_account_preview("claude3", resume=True)
        assert isinstance(preview, accounts.AccountRefused)
        with (patch.object(accounts, "role_account", return_value=selected),
              patch.object(accounts, "_repair_shared_links") as repair):
            self.assertEqual(accounts.prepared_account("unit", resume=False), preview)
            with self.assertRaises(accounts.AccountsError) as refused:
                _ = accounts.account_for_group_launch("unit", resume=True)
        self.assertEqual(str(refused.exception), preview.reason)
        repair.assert_not_called()

    def test_launch_allows_stale_weekly_zero_with_credit_use_off(self) -> None:
        _ = self.seed_claude_credit_check(age_minutes=11)
        self.assertIsInstance(accounts.prepared_account("claude3", resume=False), accounts.PreparedAccount)

    def test_launch_allows_no_weekly_reading_with_credit_use_off(self) -> None:
        _ = self.seed_claude_credit_check()
        usage_store.store_file().unlink()
        self.assertIsInstance(accounts.prepared_account("claude3", resume=False), accounts.PreparedAccount)

    def test_launch_credit_check_uses_local_usage_when_the_shared_note_disagrees(self) -> None:
        for local_left, shared_left in ((32, 0), (0, 32)):
            with self.subTest(local_left=local_left, shared_left=shared_left):
                now, reset = self.seed_claude_credit_check(weekly=local_left, age_minutes=2)
                note = note_file.read_note(note_file.note_path("claude3"))
                assert isinstance(note, note_file.Note)
                report = agent_accounts.Report("Claude", email="credit-check@example.invalid",
                    quotas=[agent_accounts.Quota("Weekly", 100 - shared_left, reset)])
                observed = now - timedelta(minutes=1)
                self.assertTrue(agent_notes.set_fields(note, agent_notes.apply([note], report, observed).updates["claude3"], {}))
                directory = accounts.account_dir("claude3")
                if local_left == 0:
                    with self.assertRaisesRegex(accounts.AccountsError, "no weekly usage left"):
                        accounts.check_claude_launch_credit(directory, now)
                else:
                    accounts.check_claude_launch_credit(directory, now)

    def test_status_uses_the_newer_shared_weekly_reading(self) -> None:
        login = "credit-check@example.invalid"
        now, reset = self.seed_claude_credit_check(weekly=32, age_minutes=11)
        path = note_file.note_path("claude3")
        observed = now - timedelta(minutes=1)
        original_store = usage_store.store_file().read_bytes()

        def shared_note(address: str, recorded: datetime, ends: datetime, exact: bool) -> None:
            exact_reset = f"weekly_usage_resets_at: {ends.isoformat()}\n" if exact else ""
            _ = path.write_text(f"---\nlogin: {address}\nweekly_remaining_usage: 0\n"
                + f"weekly_usage_checked_at: {recorded.isoformat()}\nresets: {ends.isoformat()}\n{exact_reset}---\n")

        for address, recorded, ends, exact, shared in (
            (login.upper(), observed, reset, True, True),
            (login, now - timedelta(minutes=11), reset, True, False),
            (login, now - timedelta(minutes=12), reset, True, False),
            ("other@example.invalid", observed, reset, True, False),
            (login, observed, now, True, False),
            (login, observed, reset, False, False),
        ):
            with self.subTest(shared=shared, recorded=recorded, ends=ends, address=address, exact=exact):
                shared_note(address, recorded, ends, exact)
                reading = accounts.read_status(source=accounts.StoredUsageOnly())
                row = next(row for row in reading.rows if row.label == "claude3")
                self.assertEqual(row.weekly_left_percent, 0 if shared else 32)
                self.assertEqual(row.read_at, observed if shared else now - timedelta(minutes=11))
        self.assertEqual(usage_store.store_file().read_bytes(), original_store)

    def test_shared_weekly_observation_applies_only_until_the_exact_reset(self) -> None:
        login = "credit-check@example.invalid"
        now, _ = self.seed_claude_credit_check(weekly=32, age_minutes=2)
        reset = now.replace(second=35, microsecond=123456)
        observed = reset - timedelta(seconds=20)
        note = note_file.read_note(note_file.note_path("claude3"))
        assert isinstance(note, note_file.Note)
        report = agent_accounts.Report("Claude", email=login, quotas=[agent_accounts.Quota("Weekly", 100, reset)])
        updates = agent_notes.apply([note], report, observed).updates["claude3"]
        self.assertTrue(agent_notes.set_fields(note, updates, {}))
        local = usage_store.load()[login].get("weekly")
        assert local is not None
        shared = refusals.newer_shared_claude_weekly("claude3", login, local, reset - timedelta(microseconds=1))
        self.assertEqual(shared, refusals.SharedClaudeWeeklyReading(
            usage_store.StoredWindow(left=0, at=observed.isoformat(), resets=reset.isoformat())))
        self.assertIsInstance(refusals.newer_shared_claude_weekly("claude3", login, local, reset),
                              refusals.NoSharedClaudeWeeklyReading)

    def test_shared_weekly_reading_keeps_fractional_seconds_after_reset(self) -> None:
        login = "credit-check@example.invalid"
        now, _ = self.seed_claude_credit_check(weekly=32, age_minutes=2)
        last_reset = now.replace(second=35, microsecond=123000)
        observed = last_reset.replace(microsecond=500000)
        note = note_file.read_note(note_file.note_path("claude3"))
        assert isinstance(note, note_file.Note)
        report = agent_accounts.Report("Claude", email=login,
            quotas=[agent_accounts.Quota("Weekly", 100, last_reset + timedelta(days=7))])
        updates = agent_notes.apply([note], report, observed).updates["claude3"]
        self.assertTrue(agent_notes.set_fields(note, updates, {}))
        local = usage_store.load()[login].get("weekly")
        assert local is not None
        self.assertIsInstance(refusals.newer_shared_claude_weekly("claude3", login, local, observed),
                              refusals.SharedClaudeWeeklyReading)
        self.assertEqual(note.get("weekly_usage_checked_at"), observed.isoformat())

    def test_launch_allows_fresh_weekly_zero_with_credit_use_on(self) -> None:
        _ = self.seed_claude_credit_check(setting="claude3")
        self.assertIsInstance(accounts.prepared_account("claude3", resume=False), accounts.PreparedAccount)

    def test_prepared_account_named_ready_returns_only_launch_changes_without_exec(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        with (patch.dict(os.environ, {
                "CLAUDE_CONFIG_DIR": "inherited", "CLAUDE_CODE_REMOTE_MEMORY_DIR": "inherited",
                "CLAUDE_CODE_OAUTH_TOKEN": "fixture-token", "UNCHANGED": "caller-owned",
              }), patch.object(os, "execvpe") as launch):
            before = dict(os.environ)
            result = accounts.prepared_account("claude3", resume=True)
            self.assertEqual(dict(os.environ), before)
        self.assertIsInstance(result, accounts.PreparedAccount)
        assert isinstance(result, accounts.PreparedAccount)
        self.assertEqual(result.variables, named_environment(accounts.account_dir("claude3")))
        self.assertEqual(result.remove, frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))
        self.assertNotIn("UNCHANGED", result.variables)
        launch.assert_not_called()
        with self.assertRaises(FrozenInstanceError):
            setattr(result, "variables", {})

    def test_prepared_account_logged_out_named_login_is_allowed(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        _ = (accounts.account_dir("claude3") / ".claude.json").write_text("{}")
        result = accounts.prepared_account("claude3", resume=False)
        self.assertIsInstance(result, accounts.PreparedAccount)
        assert isinstance(result, accounts.PreparedAccount)
        self.assertEqual(result.variables, named_environment(accounts.account_dir("claude3")))
        self.assertEqual(result.remove, frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))

    def test_group_launch_prepares_configured_account_for_new_work_and_resumes(self) -> None:
        """The account resolver reports bad input without changing the group."""
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "expected@example.invalid")
        path = checked_groups_file(accounts.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": "claude3", "showrunners": "claude3"}))
        before = path.read_bytes()
        for role in ("unit", "showrunner"):
            for resume in (False, True):
                with self.subTest(role=role, resume=resume), patch.object(accounts, "prepared_account",
                        return_value=accounts.AccountRefused("unknown launch account")) as prepare:
                    with self.assertRaises(accounts.AccountsError) as refused:
                        _ = accounts.account_for_group_launch(role, resume=resume)
                    self.assertEqual(str(refused.exception), "unknown launch account")
                    prepare.assert_called_once_with("claude3", resume=resume)
        self.assertEqual(path.read_bytes(), before)

    def test_prepared_account_repairs_broken_folder_links_even_when_logged_out(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        _ = (accounts.account_dir("claude3") / ".claude.json").write_text("{}")
        (self.main_dir / "projects").rmdir()
        result = accounts.prepared_account("claude3", resume=False)
        self.assertIsInstance(result, accounts.PreparedAccount)
        self.assertTrue((self.main_dir / "projects").is_dir())
        self.assertEqual((accounts.account_dir("claude3") / "projects").resolve(), self.main_dir / "projects")

    def test_prepared_account_former_home_number_repairs_its_own_directory_on_resume(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        (accounts.account_dir("claude2") / "projects").unlink()
        result = accounts.prepared_account("claude2", resume=True)
        self.assertIsInstance(result, accounts.PreparedAccount)
        self.assertTrue((accounts.account_dir("claude2") / "projects").is_symlink())
        self.assertEqual((accounts.account_dir("claude2") / "projects").resolve(), self.main_dir / "projects")

    def test_prepared_account_default_without_resume_removes_named_variables_without_check(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        with patch.object(accounts, "check") as checked:
            result = accounts.prepared_account("claude2", resume=False)
        checked.assert_not_called()
        self.assertIsInstance(result, accounts.PreparedAccount)
        assert isinstance(result, accounts.PreparedAccount)
        self.assertEqual(result.variables, named_environment(accounts.account_dir("claude2")))
        self.assertEqual(result.remove, frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))

    def test_prepared_account_default_resume_with_no_problems_is_allowed(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        result = accounts.prepared_account("claude2", resume=True)
        self.assertIsInstance(result, accounts.PreparedAccount)
        assert isinstance(result, accounts.PreparedAccount)
        self.assertEqual(result.variables, named_environment(accounts.account_dir("claude2")))
        self.assertEqual(result.remove, frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))

    def test_prepared_account_unit_uses_resolved_launch_account(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        for selected in (accounts.NamedAccount("claude2", accounts.account_dir("claude2")), accounts.NamedAccount("claude3", accounts.account_dir("claude3"))):
            with self.subTest(selected=selected), patch.object(accounts, "role_account", return_value=selected) as resolve:
                result = accounts.prepared_account("unit", resume=True)
                resolve.assert_called_once_with("unit")
                self.assertIsInstance(result, accounts.PreparedAccount)
                assert isinstance(result, accounts.PreparedAccount)
                self.assertEqual(result.variables, named_environment(selected.dir))
                self.assertEqual(result.remove, frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))

    def test_exec_named_account_sets_its_config_directory_and_preserves_claude_arguments(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "inherited", "UNCHANGED": "value"}), patch.object(os, "execvpe") as launch:
            environment = {**os.environ, **named_environment(accounts.account_dir("claude3"))}
            folder = self.root / "session" / Path.cwd().name
            environment.update(TMPDIR=str(folder), CLAUDE_SESSION_FOLDER=folder.name)
            result = self.run_cli("exec", "claude3", "--resume", "conversation id", "-p", "a prompt")
        self.assertEqual(result, (0, "", ""))
        launch.assert_called_once_with(str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), "--resume", "conversation id", "-p", "a prompt"], environment)
        self.assertIsInstance(accounts.account_directory_readiness("claude3"), accounts.AccountDirectoryReady)

    def test_exec_discards_an_inherited_oauth_token_for_every_account_selection(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.seed_room("main@example.invalid", 7)
        self.seed_room("unit@example.invalid", 2)
        selections = (
            ("named account", "claude3", False, str(accounts.account_dir("claude3"))),
            ("numbered former home account", "claude2", False, str(accounts.account_dir("claude2"))),
            ("named unit role", "unit", True, str(accounts.account_dir("claude3"))),
            ("legacy unit key absent", "unit", False, str(accounts.account_dir("claude3"))),
        )
        for selection, label, named_unit, config_dir in selections:
            with self.subTest(selection=selection):
                if named_unit:
                    self.select_named_unit("claude3")
                else:
                    accounts.accounts_config_file().unlink(missing_ok=True)
                with (
                    patch.dict(os.environ, {
                        "CLAUDE_CODE_OAUTH_TOKEN": "another-account-token",
                        "CLAUDE_CONFIG_DIR": "inherited",
                        "CLAUDE_CODE_REMOTE_MEMORY_DIR": "inherited",
                        "UNCHANGED": "value",
                    }),
                    patch.object(os, "execvpe") as launch,
                ):
                    expected_environment = dict(os.environ)
                    del expected_environment["CLAUDE_CODE_OAUTH_TOKEN"]
                    if config_dir:
                        expected_environment.update(named_environment(Path(config_dir)))
                    else:
                        del expected_environment["CLAUDE_CONFIG_DIR"]
                        del expected_environment["CLAUDE_CODE_REMOTE_MEMORY_DIR"]
                    self.assertEqual(self.run_cli("exec", label, "--version"), (0, "", ""))
                    launch.assert_called_once_with(
                        str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), "--version"], expected_environment,
                    )
                    self.assertEqual(os.environ["CLAUDE_CODE_OAUTH_TOKEN"], "another-account-token")

    def test_exec_allows_a_set_up_logged_out_directory_to_log_in_but_check_refuses_it(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.write_identity("claude3", "unit@example.invalid")
        config = accounts.account_dir("claude3") / ".claude.json"
        for content in ("{}", "missing"):
            with self.subTest(content=content):
                if content == "missing":
                    config.unlink()
                else:
                    _ = config.write_text(content)
                readiness = accounts.account_directory_readiness("claude3")
                self.assertIsInstance(readiness, accounts.AccountDirectoryLoggedOut)
                self.assertIn("not logged in", "\n".join(accounts.check("claude3")))
                with patch.object(os, "execvpe") as launch:
                    self.assertEqual(self.run_cli("exec", "claude3"), (0, "", ""))
                program, arguments, environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                self.assertEqual(program, str(self.home / ".local/bin/claude"))
                self.assertEqual(UUID(arguments[2]).version, 4)
                self.assertEqual(arguments, [program, "--session-id", arguments[2]])
                folder = Path(environment["TMPDIR"])
                self.assertEqual(folder.parent, self.root / "session")
                self.assertEqual(environment, {**os.environ, **named_environment(accounts.account_dir("claude3")),
                                                "TMPDIR": str(folder), "CLAUDE_SESSION_FOLDER": folder.name})
                launch.assert_called_once()

    def test_exec_allows_login_before_a_new_label_has_a_note(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        _ = (accounts.account_dir("claude3") / ".claude.json").write_text("{}")
        (Path(os.environ["AGENT_NOTES_DIR"]) / "claude3.md").unlink()
        with patch.object(os, "execvpe") as launch:
            self.assertEqual(self.run_cli("exec", "claude3"), (0, "", ""))
        launch.assert_called_once()
        self.assertEqual(len(accounts.check("claude3")), 2)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_exec_keeps_the_selected_home_and_status_reports_its_identity(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "expected@example.invalid")
        self.write_identity("claude3", "other@example.invalid")
        line = ("accounts: ~/.claude3 holds a different login from claude3; "
                "Run claude3 login in a terminal.")
        self.assertIsInstance(accounts.account_directory_readiness("claude3"), accounts.AccountDirectoryWrongLogin)
        self.assertEqual(accounts.check("claude3"), [line])
        with patch.object(os, "execvpe") as launch:
            self.assertEqual(self.run_cli("exec", "claude3"), (0, "", ""))
        launch.assert_called_once()
        result = self.run_cli("status")
        self.assertRegex(result[1], r"\| ~/\.claude3 +\| claude3 +\|")
        self.assertIn("claude3: wrong sign-in; " + line.removeprefix("accounts: "), result[1].splitlines())
        self.assertNotIn("other@example.invalid", result[1])
        self.assertEqual(accounts.account_identity(accounts.account_dir("claude3")), agent_accounts.UnnotedLogin(self.home / ".claude3", "other@example.invalid"))

    def test_exec_repairs_broken_shared_links_before_launching_a_logged_out_account(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        _ = (accounts.account_dir("claude3") / ".claude.json").write_text("{}")
        (accounts.account_dir("claude3") / "projects").unlink()
        readiness = accounts.account_directory_readiness("claude3")
        self.assertIsInstance(readiness, accounts.AccountDirectoryBrokenLinks)
        with patch.object(os, "execvpe") as launch:
            result = self.run_cli("exec", "claude3")
        self.assertEqual(result, (0, "", ""))
        launch.assert_called_once()
        self.assertTrue((self.main_dir / "projects").is_dir())
        self.assertEqual((accounts.account_dir("claude3") / "projects").resolve(), self.main_dir / "projects")
        self.assertIn("not logged in", "\n".join(readiness.problems))

    def test_removed_optional_shared_source_is_reported_by_check_and_repaired_by_exec(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        source = self.main_dir / "settings.json"
        _ = source.write_text("{}", encoding="utf-8")
        self.login_directory("claude3", "unit@example.invalid")
        source.unlink()
        linked = accounts.account_dir("claude3") / "settings.json"
        problem = f"accounts: {linked} is broken"
        self.assertEqual(accounts.check("claude3"), [problem])
        self.assertIsInstance(accounts.account_directory_readiness("claude3"), accounts.AccountDirectoryBrokenLinks)
        with patch.object(os, "execvpe") as launch:
            self.assertEqual(self.run_cli("exec", "claude3"), (0, "", ""))
        launch.assert_called_once()
        self.assertFalse(os.path.lexists(linked))
        self.assertFalse(source.exists())
        self.assertEqual([selected.label for selected in accounts.checked_named_accounts()], ["claude2", "claude3"])

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_reports_unreadable_notes_without_erasing_other_account_identities(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.login_directory("claude4", "spare@example.invalid")
        self.select_named_unit("claude3")
        _ = (Path(os.environ["AGENT_NOTES_DIR"]) / "claude3.md").write_bytes(b"\xff")
        result = self.run_cli("status")
        self.assertEqual((result[0], result[2]), (0, ""))
        self.assertIn("repair the account note for claude3 with its login", result[1])
        self.assertIn("cannot read", result[1])
        self.assertRegex(result[1], r"\| ~/\.claude4 +\| claude4 +\|")
        selection = accounts.claude_account_selection()
        self.assertEqual([named.identity.label for named in selection.named_accounts], ["claude2", "claude4"])
        self.assertTrue(selection.is_home_directory_login("main@example.invalid"))

    def test_exec_supervises_only_an_unsupervised_terminal(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        for tty, supervised in ((True, False), (True, True), (False, False)):
            with self.subTest(tty=tty, supervised=supervised):
                environment = {**os.environ, "PRESERVED_MARKER": "keep"}
                if supervised:
                    environment["RELAUNCH_SUPERVISED"] = "1"
                else:
                    _ = environment.pop("RELAUNCH_SUPERVISED", None)
                with (scratch_account_home(self.home, environment),
                      patch.object(sys.stdin, "isatty", return_value=tty),
                      patch.object(os, "execvpe") as launch):
                    _ = accounts.exec_account("claude3", ["--resume", "conversation-id"])
                executable, argv, child_environment = cast(tuple[str, list[str], dict[str, str]], launch.call_args.args)
                if tty and not supervised:
                    self.assertEqual(executable, str(accounts.SCRIPTS / "lib/py"))
                    self.assertEqual(argv, [str(accounts.SCRIPTS / "lib/py"),
                        str(accounts.SCRIPTS / "lib" / "relaunch.py"), "run", "--",
                        str(self.home / ".local/bin/claude"), "--resume", "conversation-id"])
                else:
                    self.assertEqual((executable, argv), (str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), "--resume", "conversation-id"]))
                self.assertEqual(child_environment["CLAUDE_CONFIG_DIR"], str(accounts.account_dir("claude3")))
                self.assertEqual(child_environment["PRESERVED_MARKER"], "keep")
                launch.assert_called_once()

    def test_exec_reports_an_unavailable_claude_executable_with_exit_two(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        with patch.object(os, "execvpe", side_effect=FileNotFoundError("fixture executable missing")):
            result = self.run_cli("exec", "claude2")
        self.assertEqual(result, (2, "", "accounts: could not start claude: fixture executable missing\n"))

    def test_program_resolver_uses_path_before_the_installer_directory(self) -> None:
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                program = Path(installed_program(self.root, tool))
                with patch.dict(os.environ, {"PATH": str(program.parent)}):
                    self.assertEqual(accounts.resolve_program("claude" if tool == "claude" else "codex"), str(program))

    def test_probe_exec_finds_the_installed_claude_with_a_service_path(self) -> None:
        self.login_directory("claude2", "main@example.invalid")
        program = str(self.home / ".local/bin/claude")
        session_root = self.root / "session"
        with (patch.dict(os.environ, {"PATH": str(self.root / "empty-path")}),
              patch.object(os, "execvpe") as launch):
            self.assertEqual(self.run_cli("exec", "--probe", "claude2", "-p", "hello"), (0, "", ""))
        arguments = cast(list[str], launch.call_args.args[1])
        self.assertEqual(UUID(arguments[2]).version, 4)
        self.assertEqual(launch.call_args.args[:2], (program, [program, "--session-id", arguments[2], "-p", "hello"]))
        self.assertEqual(launch.call_args.args[2]["CLAUDE_CONFIG_DIR"], str(accounts.account_dir("claude2")))
        self.assertEqual(launch.call_args.args[2]["CLAUDE_PROBE_SESSION"], "1")
        environment = cast(dict[str, str], launch.call_args.args[2])
        self.assertEqual(Path(environment["TMPDIR"]).parent, session_root)
        self.assertEqual(Path(environment["TMPDIR"]).name, environment["CLAUDE_SESSION_FOLDER"])

    def test_program_resolver_rejects_missing_and_non_executable_installs(self) -> None:
        program = self.home / ".local/bin/claude"
        for mode in ("missing", "not executable", "directory"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"PATH": str(self.root / "empty-path")}):
                program.unlink(missing_ok=True)
                if mode == "not executable":
                    _ = program.write_text("fixture")
                    program.chmod(0o600)
                elif mode == "directory":
                    program.mkdir()
                with self.assertRaisesRegex(FileNotFoundError, "claude program not found ") as failure:
                    _ = accounts.resolve_program("claude")
                self.assertIn(f"looked in PATH and {program}", str(failure.exception))

    def test_login_renewal_reports_a_missing_program_without_probe_output(self) -> None:
        self.login_directory("claude2", "main@example.invalid")
        program = self.home / ".local/bin/claude"
        program.unlink()
        with (patch.dict(os.environ, {"PATH": str(self.root / "empty-path")}),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 2, b"private", b"private"))):
            self.assertEqual(accounts.renew_login("claude2"), accounts.LoginRenewalFailed(
                f"claude program not found (looked in PATH and {program})"))
        self.live_reads.assert_not_called()

    def test_codex_update_uses_the_shared_install_on_both_machines_without_account_checks(self) -> None:
        program = "/fixture/codex"
        for label in ("workers", "codex1", "codex2"):
            for machine, peer in (("natedev", "mac"), ("mac", "natedev")):
                with (self.subTest(label=label, machine=machine),
                      patch.object(accounts, "launch_shell_environment", return_value={"CODEX_HOME": "/unused"}),
                      patch.object(accounts, "resolve_program", return_value=program),
                      patch.object(accounts, "role_account") as role,
                      patch.object(accounts, "check_codex_target") as target,
                      patch.object(remote, "local_machine", return_value=machine),
                      patch.object(remote, "other_machine", return_value=peer),
                      patch.object(os, "execvpe") as launch,
                      patch.object(subprocess, "run", side_effect=[
                          subprocess.CompletedProcess[str]([], 0),
                          subprocess.CompletedProcess[str]([], 0, "codex-cli 0.166.0\n", ""),
                          subprocess.CompletedProcess[str]([], 0, "codex-cli 0.166.0\n"),
                      ]) as run):
                    self.assertEqual(self.run_cli("exec", label, "update", "--yes"),
                        (0, f"{machine}: codex-cli 0.166.0\n{peer}: codex-cli 0.166.0\n", ""))
                    environment = {"CODEX_HOME": str(self.home / ".codex")}
                    self.assertEqual(run.call_args_list, [
                        call([program, "update", "--yes"], env=environment, check=False),
                        call([program, "--version"], env=environment, capture_output=True, text=True, timeout=15, check=False),
                        call(["ssh", "-o", "BatchMode=yes", peer,
                            'CODEX_HOME="$HOME/.codex" "$HOME/.local/bin/codex" update >&2 && "$HOME/.local/bin/codex" --version'],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=600, check=False),
                    ])
                    role.assert_not_called()
                    target.assert_not_called()
                    launch.assert_not_called()

    def test_codex_update_reports_remote_failures_without_remote_output(self) -> None:
        failures = (
            (subprocess.CompletedProcess[str]([], 255, "hidden"), "unreachable; run codex update there"),
            (subprocess.TimeoutExpired("ssh", 600), "unreachable; run codex update there"),
            (OSError("hidden"), "unreachable; run codex update there"),
            (subprocess.CompletedProcess[str]([], 7, "hidden"), "update failed (exit 7)"),
            (subprocess.CompletedProcess[str]([], 0, ""), "version read failed"),
            (subprocess.CompletedProcess[str]([], 0, " \n"), "version read failed"),
        )
        for failure, detail in failures:
            with (self.subTest(detail=detail, failure=type(failure).__name__),
                  patch.object(accounts, "launch_shell_environment", return_value={}),
                  patch.object(accounts, "resolve_program", return_value="/fixture/codex"),
                  patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(remote, "other_machine", return_value="mac"),
                  patch.object(subprocess, "run", side_effect=[subprocess.CompletedProcess[str]([], 0),
                      subprocess.CompletedProcess[str]([], 0, "codex-cli 0.166.0\n", ""), failure])):
                self.assertEqual(self.run_cli("exec", "workers", "update"),
                    (1, f"natedev: codex-cli 0.166.0\nmac: {detail}\n", ""))

    def test_codex_update_still_updates_the_peer_after_a_local_failure(self) -> None:
        for failure, detail in ((subprocess.CompletedProcess[str]([], 9), "update failed (exit 9)"),
                                (OSError("hidden"), "codex could not start")):
            with (self.subTest(detail=detail),
                  patch.object(accounts, "launch_shell_environment", return_value={}),
                  patch.object(accounts, "resolve_program", return_value="/fixture/codex"),
                  patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(remote, "other_machine", return_value="mac"),
                  patch.object(subprocess, "run", side_effect=[failure,
                      subprocess.CompletedProcess[str]([], 0, "codex-cli 0.166.0\n")]) as run):
                self.assertEqual(self.run_cli("exec", "codex1", "update"),
                    (1, f"natedev: {detail}\nmac: codex-cli 0.166.0\n", ""))
                self.assertEqual(run.call_count, 2)

    def test_codex_update_requires_a_successful_local_version_read(self) -> None:
        failures = (
            (subprocess.CompletedProcess[str]([], 4, "hidden", "hidden"), "version read failed (exit 4)"),
            (subprocess.CompletedProcess[str]([], 0, "", "hidden"), "version read failed (exit 0)"),
            (subprocess.TimeoutExpired("codex", 15), "version read timed out"),
        )
        for failure, detail in failures:
            with (self.subTest(detail=detail),
                  patch.object(accounts, "launch_shell_environment", return_value={}),
                  patch.object(accounts, "resolve_program", return_value="/fixture/codex"),
                  patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(remote, "other_machine", return_value="mac"),
                  patch.object(subprocess, "run", side_effect=[subprocess.CompletedProcess[str]([], 0), failure,
                      subprocess.CompletedProcess[str]([], 0, "codex-cli 0.166.0\n")])):
                self.assertEqual(self.run_cli("exec", "codex2", "update"),
                    (1, f"natedev: {detail}\nmac: codex-cli 0.166.0\n", ""))

    def test_exec_codex_labels_use_the_home_holding_each_login_and_preserve_arguments(self) -> None:
        home, numbered = self.workers_fixture()
        arguments = ["resume", "conversation id", "--model", "model-name", "--", "quoted argument"]
        for label, directory in (("codex1", numbered), ("codex2", home)):
            with self.subTest(label=label), patch.dict(os.environ, {
                "CODEX_HOME": str(self.root / "inherited"), "PRESERVED_MARKER": "keep",
            }), patch.object(sys.stdin, "isatty", return_value=True), patch.object(os, "execvpe") as launch:
                self.assertEqual(self.run_cli("exec", label, *arguments), (0, "", ""))
                launch.assert_called_once_with(str(self.home / ".local/bin/codex"), [str(self.home / ".local/bin/codex"), *arguments],
                    {**os.environ, "CODEX_HOME": str(directory)})

    def test_exec_workers_follows_the_stored_selection_instead_of_the_callers_home(self) -> None:
        home, numbered = self.workers_fixture()
        for label, directory in (("codex1", numbered), ("codex2", home)):
            with self.subTest(label=label):
                self.assertEqual(self.run_cli("set-role", "workers", label), (0, "", ""))
                with patch.dict(os.environ, {"CODEX_HOME": str(self.root / "caller")}), patch.object(os, "execvpe") as launch:
                    self.assertEqual(self.run_cli("exec", "workers", "--version"), (0, "", ""))
                    launch.assert_called_once_with(str(self.home / ".local/bin/codex"), [str(self.home / ".local/bin/codex"), "--version"],
                        {**os.environ, "CODEX_HOME": str(directory)})

    def test_exec_unknown_codex_account_refuses_without_starting_a_process(self) -> None:
        with patch.object(os, "execvpe") as launch:
            code, output, error = self.run_cli("exec", "codex99")
        self.assertEqual((code, output), (2, ""))
        self.assertIn("codex99 has no account note", error)
        launch.assert_not_called()

    def test_exec_unknown_codex_account_beside_a_noted_home_names_only_the_missing_home(self) -> None:
        _ = self.workers_fixture()
        with patch.object(os, "execvpe") as launch:
            code, output, error = self.run_cli("exec", "codex99")
        self.assertEqual((code, output), (2, ""))
        self.assertIn("codex99 has no account note", error)
        self.assertNotIn("@", error)
        launch.assert_not_called()

    def test_exec_codex_rejects_the_claude_probe_option(self) -> None:
        _ = self.workers_fixture()
        for label in ("codex1", "workers"):
            with self.subTest(label=label), patch.object(os, "execvpe") as launch:
                code, output, error = self.run_cli("exec", "--probe", label)
                self.assertEqual((code, output), (2, ""))
                self.assertIn("--probe", error)
                self.assertIn("Claude", error)
                launch.assert_not_called()

    def test_exec_reports_an_unavailable_codex_executable_with_exit_two(self) -> None:
        _ = self.workers_fixture()
        with patch.object(os, "execvpe", side_effect=FileNotFoundError("fixture executable missing")):
            result = self.run_cli("exec", "codex1")
        self.assertEqual(result, (2, "", "accounts: could not start codex: fixture executable missing\n"))

    def test_check_wrong_login_or_missing_note_removes_the_named_account_and_unit_role(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.select_named_unit("claude3")
        self.write_identity("claude3", "other@example.invalid")
        for missing_note in (False, True):
            with self.subTest(missing_note=missing_note):
                if missing_note:
                    (Path(os.environ["AGENT_NOTES_DIR"]) / "claude3.md").unlink()
                self.assertTrue(accounts.check("claude3"))
                self.assertEqual([selected.label for selected in accounts.checked_named_accounts()], ["claude2"])
                selection = accounts.claude_account_selection()
                self.assertEqual([selected.label for selected in selection.named_accounts], ["claude2"])
                self.assertTrue(selection.multiple_accounts)

    def test_check_retains_link_identity_and_note_failures_in_one_readiness_value(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        (accounts.account_dir("claude3") / "projects").unlink()
        _ = (accounts.account_dir("claude3") / ".credentials.json").write_text("invalid JSON")
        self.write_identity("claude3", "other@example.invalid")
        problems = accounts.check("claude3")
        self.assertEqual(len(problems), 3)
        self.assertIn("projects", problems[0])
        self.assertIn(".credentials.json", problems[1])
        self.assertIn("holds a different login from claude3", problems[2])
        self.assertNotIn("other@example.invalid", problems[2])

    def test_check_missing_note_alone_excludes_an_otherwise_matching_account(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        (Path(os.environ["AGENT_NOTES_DIR"]) / "claude3.md").unlink()
        self.assertEqual(accounts.check("claude3"), [f"accounts: claude3 has no account note at {Path(os.environ['AGENT_NOTES_DIR']) / 'claude3.md'}"])
        self.assertEqual([selected.label for selected in accounts.claude_account_selection().named_accounts], ["claude2"])
        self.assertTrue(accounts.multiple_accounts_configured())

    def test_check_matches_the_requested_note_case_insensitively_even_when_identity_label_differs(self) -> None:
        self.login_directory("claude2", "MAIN@example.invalid", default=True)
        self.login_directory("claude3", "main@example.invalid")
        self.assertEqual(accounts.check("claude3"), [])
        self.assertEqual(accounts.account_identity(accounts.account_dir("claude3")), agent_accounts.NumberedAccount("claude2", self.home / ".claude3", "main@example.invalid"))

    def prepare_swap(self, *, shared_default_login: bool = False) -> accounts.SwapInventory:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory(
            "claude3", "main@example.invalid" if shared_default_login else "old@example.invalid",
            note_label="claude2" if shared_default_login else "claude3",
        )
        self.login_directory("claude1", "new@example.invalid")
        self.select_named_unit("claude3")
        return accounts.SwapInventory(
            machine="natedev", login="main@example.invalid" if shared_default_login else "old@example.invalid",
            label="claude2" if shared_default_login else "claude3",
            sessions=[accounts.SwapUnitSession(kind="unit", session_id="unit-id", name="unit-one")],
            unattributed=[],
        )

    def role_files(self) -> dict[str, str]:
        return {str(path): path.read_text(encoding="utf-8")
                for path in (accounts.accounts_config_file(), accounts.roles_history_file()) if path.exists()}

    def swap_cli(
        self, inventory: object, label: str = "claude1", *, dry_run: bool = False,
        down_code: int = 0, down_stdout: str = "shutdown started\n", down_stderr: str = "",
    ) -> tuple[tuple[int, str, str], list[tuple[str, ...]]]:
        commands: list[tuple[str, ...]] = []

        def shutdown(argv: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
            commands.append(argv)
            if argv[2] == "status":
                self.assertEqual(argv[4:], ("--json",))
                return subprocess.CompletedProcess(argv, 0, json.dumps(inventory), "")
            self.assertEqual(argv[2:], ("down", argv[3], "--restart", "--to", label))
            current = accounts.role_account("unit")
            if label == "default":
                self.assertIsInstance(current, accounts.NamedAccount)
            else:
                self.assertEqual(current, accounts.NamedAccount(label, accounts.account_dir(label)))
            return subprocess.CompletedProcess(argv, down_code, down_stdout, down_stderr)

        with patch.object(subprocess, "run", side_effect=shutdown):
            result = self.run_cli("swap", "unit", label, *(["--dry-run"] if dry_run else []))
        return result, commands

    def test_burn_keeps_historical_account_identity_after_logout_or_another_login(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit", label="claude1", account_label="claude1")])
        self.write_readings([accounts.QuotaReading(account="claude1", at=f"2026-10-{day:02d}T00:00:00Z", remaining=left)
                            for day, left in ((9, 90.0), (10, 80.0))])
        result = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc))
        self.assertIn(accounts.AccountRoleBurn("claude1", ("unit directors",), 10, 1), result)

    def test_legacy_default_role_history_without_evidence_remains_unresolved(self) -> None:
        log = accounts.roles_history_file()
        log.parent.mkdir(parents=True, exist_ok=True)
        _ = log.write_text('{"at":"2026-10-08T00:00:00Z","role":"unit","label":"default"}\n')
        before = log.read_bytes()
        self.assertEqual(accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc),
                                       datetime(2026, 10, 10, tzinfo=timezone.utc)), [])
        self.assertEqual(log.read_bytes(), before)

    def test_account_selection_uses_whoami_accounts_in_use_type_and_checked_directories(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        selection = accounts.claude_account_selection()
        self.assertIsInstance(selection, agent_accounts.ClaudeAccountsInUse)
        self.assertIsInstance(selection.home_directory_account, agent_accounts.NumberedAccount)
        self.assertIsInstance(selection.named_accounts[0], agent_accounts.CheckedNamedClaudeAccount)
        self.assertTrue(selection.is_home_directory_login("MAIN@example.invalid"))
        self.assertFalse(hasattr(selection, "unit_account"))
        self.assertFalse(hasattr(selection, "roles_for_login"))

    def test_unfit_named_accounts_are_excluded_from_checked_directories(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        (accounts.account_dir("claude3") / "projects").unlink()
        _ = (accounts.account_dir("claude3") / "projects").write_text("cannot replace existing shared folder")
        self.assertEqual([selected.label for selected in accounts.checked_named_accounts()], ["claude2"])
        self.assertEqual([selected.label for selected in accounts.claude_account_selection().named_accounts], ["claude2"])

    def test_burn_maps_a_unit_directory_to_its_shared_login_note_identity(self) -> None:
        """A directory label is not the quota account's note label."""
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "MAIN@example.invalid")
        self.select_named_unit("claude3")
        self.write_role_history([
            accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit", label="claude3", account_label="claude2"),
        ])
        self.write_readings([
            accounts.QuotaReading(account="claude2", at=f"2026-10-{day:02d}T00:00:00Z", remaining=left)
            for day, left in ((9, 90.0), (10, 80.0))
        ])
        results = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc))
        self.assertEqual(results, [accounts.AccountRoleBurn("claude2", ("showrunners", "unit directors"), 10, 1)])
        accounts.roles_history_file().unlink()
        self.assertEqual(accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc)), results)

    def test_burn_keeps_a_numbered_historical_identity_after_its_folder_disappears(self) -> None:
        self.write_role_history([accounts.LegacyRoleChange(at="2026-10-08T00:00:00Z", role="unit", label="claude3")])
        self.write_readings([accounts.QuotaReading(account="claude3", at=stamp, remaining=left)
                             for stamp, left in (("2026-10-09T00:00:00Z", 90), ("2026-10-10T00:00:00Z", 80))])
        result = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc))
        self.assertEqual(result, [accounts.AccountRoleBurn("claude3", ("unit directors",), 10, 1)])

    def test_burn_after_unit_role_retirement_labels_default_and_old_unit_by_account_only(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit",
                                                     label="claude3", account_label="claude3")])
        self.write_readings([accounts.QuotaReading(account=label, at=stamp, remaining=left)
            for label in ("claude2", "claude3")
            for stamp, left in (("2030-01-01T00:00:00Z", 90), ("2030-01-02T00:00:00Z", 80))])
        results = accounts.burn(datetime(2030, 1, 1, tzinfo=timezone.utc), datetime(2030, 1, 2, tzinfo=timezone.utc))
        self.assertEqual(results, [accounts.AccountRoleBurn(label, (), 10, 1) for label in ("claude2", "claude3")])
        code, output, error = self.run_cli("burn", "--since", "2030-01-01T00:00:00Z", "--until", "2030-01-02T00:00:00Z")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output.splitlines(), [f"{label}: 10 points/day (10 points over 1 observed days)"
                                              for label in ("claude2", "claude3")])

    def test_burn_splits_observed_spend_at_unit_role_retirement(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit",
                                                     label="claude3", account_label="claude3")])
        self.write_readings([accounts.QuotaReading(account=label, at=stamp, remaining=left)
            for label in ("claude2", "claude3")
            for stamp, left in (("2026-10-12T00:00:00Z", 90), ("2026-10-14T00:00:00Z", 70))])
        results = accounts.burn(datetime(2026, 10, 12, tzinfo=timezone.utc), datetime(2026, 10, 14, tzinfo=timezone.utc))
        self.assertCountEqual(results, [accounts.AccountRoleBurn("claude2", ("showrunners",), 10, 1),
                                       accounts.AccountRoleBurn("claude3", ("unit directors",), 10, 1),
                                       accounts.AccountRoleBurn("claude2", (), 10, 1),
                                       accounts.AccountRoleBurn("claude3", (), 10, 1)])

    def test_single_session_move_rechecks_inventory_for_the_same_account(self) -> None:
        from scripts.agents.inventory import (
            AttributedSessionConfiguration, ListedSession, ShowrunnerRegistration, ShowrunnerRegistrations,
        )

        inventory = import_module("scripts.agents.inventory")
        owner = ListedSession("move-id", 998071, "fixture", "fixture session", "top-level",
                              self.home / ".claude1", "", "", "")
        target = accounts.MoveTargetReady(accounts.NamedAccount("claude2", self.home / ".claude2"))
        outcome = stop_results.ClaudeUp(owner.session_id, "w1:p1", "claude2")
        for live in ([owner], []):
            with (self.subTest(live=bool(live)),
                  patch.object(inventory, "listing", return_value=live) as listing,
                  patch.object(accounts, "check_move_target", return_value=target),
                  patch.object(stop_resume, "move_sessions", return_value=[outcome]) as moved):
                result = accounts.move(owner.session_id, "claude2", why="fixture move")
            self.assertIsInstance(result, accounts.MoveStarted)
            listing.assert_called_once_with()
            moved.assert_called_once_with([owner.session_id], "claude2", why="fixture move", cause="by hand",
                                          source_accounts={owner.session_id: "claude1"} if live else {},
                                          user_command=True)

        self.login_directory("claude1", "move@example.invalid")
        stored_room("move@example.invalid", 0, datetime.now(timezone.utc) + timedelta(days=1))
        for dry_run in (False, True):
            with (self.subTest(dry_run=dry_run),
                  patch.object(inventory, "listing", return_value=[owner]) as listing,
                  patch.object(accounts, "check_move_target", wraps=accounts.check_move_target) as checked,
                  patch.object(stop_resume, "move_sessions") as moved):
                result = self.run_cli("move", owner.name, "claude1", *(["--dry-run"] if dry_run else []))
                self.assertEqual(result, (0, "fixture session: already on claude1\n", ""))
                self.assertEqual(listing.call_count, 1 if dry_run else 2)
                checked.assert_not_called()
                moved.assert_not_called()

        runner = fixture_member("showrunner", name="fixture-production",
                                doc=staff.LiveDoc("natedev", self.root / "production.md"))
        unit = fixture_member("unit", name="fixture-unit", parent=runner.id)
        registrations = ShowrunnerRegistrations((ShowrunnerRegistration(
            str(runner.current_session), runner.name, str(self.root / "production.md")),))
        producer = fixture_member("producer", name="fixture-producer")
        records = [sessions.SessionRecord(pid=998071 + index, sessionId=str(row.current_session),
            name=runner.name, messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], procStart="fixture")
            for index, row in enumerate((runner, unit, producer))]
        attributed = AttributedSessionConfiguration(
            account.Account("claude", "move@example.invalid", "claude1"), self.home / ".claude1")
        with (patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(self.root / "private-sessions"),
                                           "HERDR_PROC": str(self.root)}),
              patch.object(sessions, "live_sessions", return_value=records),
              patch.object(inventory, "showrunner_registrations", return_value=registrations) as timers,
              patch("scripts.agents.inventory._record_matches_process", return_value=True),
              patch("scripts.agents.inventory._configuration_for_session", return_value=attributed)):
            for registered in (registrations, ShowrunnerRegistrations(())):
                timers.return_value = registered
                for member, reference in ((unit, unit.name), (unit, str(unit.current_session)),
                                          (runner, runner.name), (producer, producer.name)):
                    for dry_run in (False, True):
                        with (self.subTest(registered=bool(registered.entries), reference=reference, dry_run=dry_run),
                              patch.object(accounts, "check_move_target", wraps=accounts.check_move_target) as checked,
                              patch.object(accounts, "move_sessions", return_value=()) as moved):
                            result = self.run_cli("move", reference, "claude1", *(["--dry-run"] if dry_run else []))
                            self.assertEqual(result, (0, f"{member.name}: already on claude1\n", ""))
                            checked.assert_not_called()
                            moved.assert_not_called()

    def swap_accounts(self) -> Path:
        self.login_directory("claude1", "swap-one@example.invalid")
        self.login_directory("claude3", "swap-three@example.invalid")
        reset = datetime.now(timezone.utc) + timedelta(days=2)
        stored_room("swap-one@example.invalid", 90, reset)
        stored_room("swap-three@example.invalid", 80, reset)
        path = checked_groups_file(accounts.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text('{"units":"claude1","showrunners":"claude3","producers":"claude2"}\n')
        return path

    def test_role_swap_writes_both_selections_before_either_member_move(self) -> None:
        from scripts.agents import shutdown

        path = self.swap_accounts()
        runner = fixture_member("showrunner", name="swap-runner")
        unit = fixture_member("unit", name="swap-unit", parent=runner.id)
        expected = {"units": "claude3", "showrunners": "claude1", "producers": "claude2"}
        results: list[tuple[str, str, str]] = []
        both_moving = Barrier(2)

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            row = unit if group == "units" else runner
            return accounts.GroupMoveMembers((), (row,), False, frozenset())

        def move(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove, **_kwargs: object
                 ) -> tuple[stop_results.ClaudeUp, ...]:
            self.assertEqual(stored_group_labels(path), expected)
            transition = accounts.group_transition(intent.group)
            assert isinstance(transition, accounts.GroupTransition)
            self.assertEqual(intent.selection_id, transition.move_id)
            self.assertEqual(len(accounts.roles_history_file().read_text().splitlines()), 2)
            _ = both_moving.wait(timeout=5)
            results.append((intent.group, ids[0], target))
            return (stop_results.ClaudeUp(ids[0], "w1:p1", target),)

        output, error = io.StringIO(), io.StringIO()
        with (patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=())),
              patch.object(atomic_file, "write_locked_atomic", wraps=atomic_file.write_locked_atomic) as write,
              redirect_stdout(output), redirect_stderr(error)):
            self.assertEqual(shutdown.main(["move", "units", "showrunners"]), 0)
        self.assertEqual(output.getvalue(), "units: moved from claude1 to claude3.\n"
                         + "showrunners: moved from claude3 to claude1.\n")
        self.assertCountEqual(results, [("units", unit.id, "claude3"), ("showrunners", runner.id, "claude1")])
        self.assertEqual(sum(cast(object, item.args[0]) == path for item in write.call_args_list), 1)
        history = [cast(dict[str, object], json.loads(line))
                   for line in accounts.roles_history_file().read_text().splitlines()]
        self.assertEqual([(row["group"], row["source_account"], row["label"]) for row in history],
                         [("units", "claude1", "claude3"), ("showrunners", "claude3", "claude1")])

    def test_role_swap_uses_the_normal_quota_and_running_move_refusals(self) -> None:
        path = self.swap_accounts()
        before = path.read_bytes()
        _ = self.seed_claude_credit_check(weekly=0)
        with patch.object(accounts, "move_sessions") as moved:
            normal = self.run_cli("move", "units", "claude3")
            self.assertEqual(normal[0], 1)
            self.assertIn("no weekly usage left", normal[2])
            self.assertEqual(self.run_cli("move", "units", "showrunners"),
                             (1, "", "Swap refused: claude3 has 0% weekly usage left.\n"))
            with accounts.claim_group_selection("showrunners"):
                self.assertEqual(self.run_cli("move", "units", "showrunners"),
                                 (1, "", "Swap refused: a move for showrunners is already in progress.\n"))
            moved.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(accounts.roles_history_file().exists())

    def test_role_swap_waits_for_a_quota_check_then_moves(self) -> None:
        path = self.swap_accounts()
        begin = moves.HandMoveWait.begin
        waited: list[accounts.ClaudeGroup] = []
        first_lock = moves.store_file().parent / "move-showrunners.lock"
        with ExitStack() as quota:
            _ = quota.enter_context(accounts.claim_group_selection("units", moves.GroupLockHolder.QUOTA_CHECK))

            def wait(startup: moves.HandMoveWait, holder: str) -> None:
                self.assertEqual(stored_group_labels(path)["units"], "claude1")
                self.assertEqual(file_lock.probe_existing_exclusive(first_lock), file_lock.LockAvailability.AVAILABLE)
                begin(startup, holder)
                waited.append(startup.group)
                quota.close()

            with (patch.object(moves.HandMoveWait, "begin", new=wait),
                  patch.object(accounts, "group_move_members", return_value=accounts.GroupMoveMembers((), (), False, frozenset())),
                  patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
                code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual(code, 0, error)
        self.assertEqual(waited, ["units"])
        self.assertIn("units: waits for the quota check to end.", error)
        self.assertIn("units: moved from claude1 to claude3.", output)

    def test_role_swap_clears_the_quota_wait_before_discovery(self) -> None:
        _ = self.swap_accounts()
        begin = moves.HandMoveWait.begin

        def showrunner_progress() -> moves.MoveProgress:
            progress, = (move for move in moves.read_move_progress() if move.group == "showrunners")
            self.assertEqual(progress.target, moves.move_destination("claude1"))
            self.assertTrue(progress.active)
            return progress

        with ExitStack() as quota:
            _ = quota.enter_context(accounts.claim_group_selection("showrunners", moves.GroupLockHolder.QUOTA_CHECK))

            def wait(startup: moves.HandMoveWait, holder: str) -> None:
                begin(startup, holder)
                row, = showrunner_progress().members
                self.assertIsInstance(row.state, moves.MemberWaiting)
                assert isinstance(row.state, moves.MemberWaiting)
                self.assertEqual(row.state.holder, moves.GroupLockHolder.QUOTA_CHECK.value)
                quota.close()

            def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
                if group == "showrunners":
                    row, = showrunner_progress().members
                    self.assertIsInstance(row.state, moves.MoveQueued)
                return accounts.GroupMoveMembers((), (), False, frozenset())

            with (patch.object(moves.HandMoveWait, "begin", new=wait),
                  patch.object(accounts, "group_move_members", new=members),
                  patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
                code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual(code, 0, error)
        self.assertIn("showrunners: moved from claude3 to claude1.", output)

    def test_automatic_move_can_claim_a_role_when_its_swap_leg_ends(self) -> None:
        path = self.swap_accounts()
        runner = replace(fixture_member("showrunner", name="swap-runner"),
                         home=staff.SessionHome(accounts.claude_account_dir("claude3")))
        unit = replace(fixture_member("unit", name="swap-unit", parent=runner.id),
                       home=staff.SessionHome(accounts.claude_account_dir("claude1")))
        claim = accounts.claim_group_selection
        released = Event()

        @contextmanager
        def observe(group: accounts.ClaudeGroup, holder: moves.GroupLockHolder = moves.GroupLockHolder.MOVE,
                    wait: moves.HandMoveWait | moves.ForwardedHandMove | None = None
                    ) -> Generator[accounts.GroupSelectionClaim]:
            with claim(group, holder, wait) as selection:
                yield selection
            if group == "units":
                released.set()

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            return accounts.GroupMoveMembers((), (unit if group == "units" else runner,), False, frozenset())

        def move(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove, **_kwargs: object
                 ) -> tuple[stop_results.ClaudeUp, ...]:
            if intent.group == "showrunners":
                self.assertTrue(released.wait(timeout=5))
                _ = accounts.set_group_account("units", "claude1", why="quota check", origin=accounts.AutoOrigin())
            return (stop_results.ClaudeUp(ids[0], "w1:p1", target),)

        with (patch.object(accounts, "claim_group_selection", new=observe),
              patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("units: moved from claude1 to claude3.", output)
        self.assertEqual(stored_group_labels(path)["units"], "claude1")

    def test_role_swap_retries_only_unfinished_members_with_the_saved_selection(self) -> None:
        path = self.swap_accounts()
        runner = fixture_member("showrunner", name="swap-runner")
        delayed = fixture_member("showrunner", name="swap-delayed")
        unit = fixture_member("unit", name="swap-unit", parent=runner.id)
        attempted: dict[str, list[tuple[tuple[str, ...], str, str]]] = {"units": [], "showrunners": []}
        staff_unreadable = False

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            if group == "units":
                return accounts.GroupMoveMembers((), (unit,), False, frozenset())
            if staff_unreadable:
                return accounts.GroupMoveMembers((), (), False, frozenset(), staff_unreadable=True)
            if not attempted["showrunners"]:
                return accounts.GroupMoveMembers((), (runner, delayed), False, frozenset())
            return accounts.GroupMoveMembers((), (runner,), False, frozenset(), inactive=(delayed,))

        def move(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove, **_: object
                 ) -> tuple[stop_results.ClaudeUp | stop_results.ResumePending, ...]:
            attempted[intent.group].append((ids, target, intent.selection_id))
            if ids == (runner.id, delayed.id):
                return (stop_results.ClaudeUp(runner.id, "w1:p1", target),
                        stop_results.ResumePending(delayed.id, target, "fixture blocked the resume"))
            return tuple(stop_results.ClaudeUp(identity, "w1:p1", target) for identity in ids)

        with (patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
            self.assertEqual((code, output), (1, "units: moved from claude1 to claude3.\n"))
            self.assertIn("showrunners: selected claude1. The move is incomplete.", error)
            self.assertIn("fixture blocked the resume", error)
            saved = path.read_bytes()
            history = accounts.roles_history_file().read_bytes()
            self.assertEqual(stored_group_labels(path), {"units": "claude3", "showrunners": "claude1", "producers": "claude2"})
            staff_unreadable = True
            code, output, error = self.run_cli("move", "showrunners", "units")
            self.assertEqual(code, 1)
            self.assertIn("the staff record is unreadable", error)
            self.assertEqual(len(attempted["units"]), 1)
            self.assertEqual(len(attempted["showrunners"]), 1)
            retry = accounts._read_role_swap(moves.store_file().parent / "swap-showrunners-units.json")  # pyright: ignore[reportPrivateUsage]
            assert retry is not None
            self.assertEqual(retry[1].state, accounts.SwapMembersPending((delayed.id,)))
            staff_unreadable = False
            code, output, error = self.run_cli("move", "showrunners", "units")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("showrunners: moved from claude3 to claude1.", output)
        self.assertEqual(len(attempted["units"]), 1)
        initial, repeated = attempted["showrunners"]
        self.assertEqual(repeated, ((delayed.id,), "claude1", initial[2]))
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(accounts.roles_history_file().read_bytes(), history)

    def test_role_swap_host_rechecks_both_selections_before_writing(self) -> None:
        path = self.swap_accounts()
        code, output, error = self.run_cli("role-swap-plan", json.dumps(["units", "showrunners", "swap fixture"]))
        self.assertEqual((code, error), (0, ""))
        legs = cast(list[object], json.loads(output))
        request = json.dumps([datetime.now(timezone.utc).isoformat(), *legs])
        _ = accounts.set_group_account("showrunners", "claude1", why="another move")
        selected = path.read_bytes()
        history = accounts.roles_history_file().read_bytes()
        self.assertEqual(self.run_cli("role-swap-select", request), (0, "changed\n", ""))
        self.assertEqual(path.read_bytes(), selected)
        self.assertEqual(accounts.roles_history_file().read_bytes(), history)

    def test_role_swap_host_refuses_publication_after_the_first_claim_closes(self) -> None:
        path = self.swap_accounts()
        before = path.read_bytes()
        code, output, error = self.run_cli("role-swap-plan", json.dumps(["units", "showrunners", "swap fixture"]))
        self.assertEqual((code, error), (0, ""))
        legs = cast(list[object], json.loads(output))
        request = json.dumps([datetime.now(timezone.utc).isoformat(), *legs, "", "", "1" * 32])
        self.assertEqual(self.run_cli("role-swap-select", request, "--hold-swap"),
                         (1, "", "The first role lock for the swap was released.\n"))
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(accounts.roles_history_file().exists())

    def test_role_swap_restores_both_selections_if_the_second_history_write_fails(self) -> None:
        path = self.swap_accounts()
        before = path.read_bytes()
        append = role_map.append_journal_line

        def write(descriptor: int, document: str, *, valid_row: Callable[[object], bool]) -> None:
            row = cast(dict[str, object], json.loads(document))
            if row["group"] == "showrunners":
                raise OSError("fixture history write failed")
            append(descriptor, document, valid_row=valid_row)

        with (patch.object(role_map, "append_journal_line", new=write),
              patch.object(accounts, "move_sessions") as moved):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("Swap refused:", error)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(accounts.roles_history_file().exists())
        moved.assert_not_called()

    @contextmanager
    def mac_swap_peer(self) -> Generator[None]:
        ssh = self.root / "ssh"
        _ = ssh.write_text(f"#!{sys.executable}\n"
            + "import os, shlex, sys\n"
            + "arguments = shlex.split(sys.argv[-1])[2:]\n"
            + f"os.execv(sys.executable, [sys.executable, {str(Path(accounts.__file__).resolve())!r}, *arguments])\n")
        ssh.chmod(0o700)

        def local_claim(group: accounts.ClaudeGroup, **_: object) -> AbstractContextManager[accounts.GroupSelectionClaim]:
            return nullcontext(accounts.GroupSelectionClaim(group))

        with (patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(accounts, "claim_group_selection", new=local_claim),
              patch.object(moves, "_progress_folder", return_value=self.root / "mac-move-progress")):
            yield

    def test_mac_role_swap_releases_each_host_lock_when_its_role_ends(self) -> None:
        _ = self.swap_accounts()
        runner = replace(fixture_member("showrunner", name="swap-runner"), home=staff.SessionHome(accounts.claude_account_dir("claude3")))
        unit = replace(fixture_member("unit", name="swap-assignee", parent=runner.id), home=staff.SessionHome(accounts.claude_account_dir("claude1")))
        locks = tuple(moves.store_file().parent / f"move-{group}.lock" for group in ("units", "showrunners"))
        attempted: list[accounts.ClaudeGroup] = []
        both_moving = Barrier(2)
        released = Event()
        hold = role_map.hold_role_map_command
        read_authority = role_map._local_role_map  # pyright: ignore[reportPrivateUsage]

        @contextmanager
        def observe(arguments: tuple[str, ...]) -> Generator[str]:
            with hold(arguments) as response:
                yield response
            if arguments[0] == "role-swap-hold":
                released.set()

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            return accounts.GroupMoveMembers((), (unit if group == "units" else runner,), False, frozenset())

        def move(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove, **_kwargs: object
                 ) -> tuple[stop_results.ClaudeUp, ...]:
            for lock in locks:
                self.assertEqual(file_lock.probe_existing_exclusive(lock), file_lock.LockAvailability.HELD)
            attempted.append(intent.group)
            _ = both_moving.wait(timeout=10)
            if intent.group == "units":
                self.assertTrue(released.wait(timeout=10))
                self.assertEqual(file_lock.probe_existing_exclusive(locks[0]), file_lock.LockAvailability.HELD)
                self.assertEqual(file_lock.probe_existing_exclusive(locks[1]), file_lock.LockAvailability.AVAILABLE)
            return (stop_results.ClaudeUp(ids[0], "w1:p1", target),)

        with (self.mac_swap_peer(),
              patch.object(role_map, "hold_role_map_command", new=observe),
              patch.object(role_map, "read_authoritative_role_map", new=read_authority),
              patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("showrunners: moved from claude3 to claude1.", output)
        self.assertCountEqual(attempted, ["units", "showrunners"])
        for lock in locks:
            self.assertEqual(file_lock.probe_existing_exclusive(lock), file_lock.LockAvailability.AVAILABLE)

    def test_mac_role_swap_retries_when_the_second_role_has_a_quota_check(self) -> None:
        path = self.swap_accounts()
        read_authority = role_map._local_role_map  # pyright: ignore[reportPrivateUsage]
        with ExitStack() as quota:
            _ = quota.enter_context(accounts.claim_group_selection("units", moves.GroupLockHolder.QUOTA_CHECK))

            def release_quota(_interval: float) -> None:
                self.assertEqual(stored_group_labels(path)["units"], "claude1")
                first_lock = moves.store_file().parent / "move-showrunners.lock"
                self.assertEqual(file_lock.probe_existing_exclusive(first_lock), file_lock.LockAvailability.AVAILABLE)
                quota.close()

            with (self.mac_swap_peer(), patch.object(accounts, "time", MagicMock(wraps=time, sleep=release_quota)),
                  patch.object(role_map, "read_authoritative_role_map", new=read_authority),
                  patch.object(accounts, "group_move_members", return_value=accounts.GroupMoveMembers((), (), False, frozenset())),
                  patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
                code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual(code, 0, error)
        self.assertEqual(error, "Swap waits for the quota check to end.\n")
        self.assertIn("units: moved from claude1 to claude3.", output)

    def test_role_swap_registers_the_second_batch_before_the_first_member_moves(self) -> None:
        path = self.swap_accounts()
        runner = fixture_member("showrunner", name="swap-runner")
        unit = fixture_member("unit", name="swap-assignee", parent=runner.id)
        stopped = Event()
        stop_requested = accounts.group_batch_stop_requested

        def check_stop(group: accounts.ClaudeGroup, batch: str, selection: str) -> bool:
            if group == "showrunners":
                self.assertTrue(stopped.wait(timeout=5))
            return stop_requested(group, batch, selection)

        def move(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove, **_kwargs: object
                 ) -> tuple[stop_results.ClaudeUp, ...]:
            self.assertEqual(ids, (unit.id,))
            with patch.object(accounts, "_drain_stopped_batches", return_value=[]):
                _ = accounts.stop_group_move("showrunners")
            stopped.set()
            self.assertEqual(stored_group_labels(path)["showrunners"], "claude3")
            with accounts.group_member_admission(intent, intent.initial_batch):
                pass
            return (stop_results.ClaudeUp(ids[0], "w1:p1", target),)

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            return accounts.GroupMoveMembers((), (unit,) if group == "units" else (), False, frozenset())

        with (patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "group_batch_stop_requested", new=check_stop),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, output), (1, "units: moved from claude1 to claude3.\n"))
        self.assertIn("showrunners: selected claude3. The swap target was claude1.", error)

    def test_role_swap_still_runs_the_second_role_after_the_first_selection_is_restored(self) -> None:
        _ = self.swap_accounts()
        runner = fixture_member("showrunner", name="swap-runner")
        unit = fixture_member("unit", name="swap-unit", parent=runner.id)

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            return accounts.GroupMoveMembers((), (unit if group == "units" else runner,), False, frozenset())

        def move(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove, **_kwargs: object
                 ) -> tuple[stop_results.ClaudeUp | accounts.SessionMoveRefused, ...]:
            if intent.group == "units":
                with patch.object(accounts, "_drain_stopped_batches", return_value=[]):
                    _ = accounts.stop_group_move("units")
                return (accounts.SessionMoveRefused(ids[0], moves.USER_STOP_REASON),)
            with accounts.group_member_admission(intent, intent.initial_batch):
                return (stop_results.ClaudeUp(ids[0], "w1:p1", target),)

        with (patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, output), (1, "showrunners: moved from claude3 to claude1.\n"))
        self.assertIn("units: selected claude1. The swap target was claude3.", error)
        self.assertNotIn("Run agents move", error)

    def test_role_swap_keeps_discovery_pending_when_the_staff_record_is_unreadable(self) -> None:
        _ = self.swap_accounts()
        path = moves.store_file().parent / "swap-showrunners-units.json"
        available = accounts.LocalRoleSessions({}, {group: [] for group in accounts.CLAUDE_GROUPS}, (), (), (),
                                              False, frozenset())
        with (patch.object(accounts, "_read_local_role_sessions", return_value=available),
              patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("fixture read failed")),
              patch.object(accounts, "move_sessions") as moved):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("the staff record is unreadable", error)
        saved = accounts._read_role_swap(path)  # pyright: ignore[reportPrivateUsage]
        assert saved is not None
        for leg in saved:
            self.assertIsInstance(leg.state, accounts.SwapDiscoveryPending)
        moved.assert_not_called()

    def test_role_swap_retries_member_discovery_after_an_unreadable_registry(self) -> None:
        _ = self.swap_accounts()
        runner = fixture_member("showrunner", name="swap-runner")
        unit = replace(fixture_member("unit", name="swap-assignee", parent=runner.id), home=staff.SessionHome(accounts.claude_account_dir("claude1")))
        unreadable = True

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            rows = (unit,) if group == "units" and not unreadable else ()
            return accounts.GroupMoveMembers((), rows, group == "units" and unreadable, frozenset())

        with (patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", return_value=(stop_results.ClaudeUp(unit.id, "w1:p1", "claude3"),)) as moved,
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
            self.assertEqual((code, output), (1, "showrunners: moved from claude3 to claude1.\n"))
            self.assertIn("the Claude session registry is unreadable", error)
            self.assertIn("Run agents move units showrunners to retry.", error)
            moved.assert_not_called()
            unreadable = False
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("units: moved from claude1 to claude3.", output)
        self.assertEqual(moved.call_count, 1)
        self.assertEqual(moved.call_args.args[:2], ((unit.id,), "claude3"))
        self.assertEqual(len(accounts.roles_history_file().read_text().splitlines()), 2)

    def test_role_swap_restores_missing_history_before_a_retry_moves_members(self) -> None:
        runner = fixture_member("showrunner", name="swap-runner")
        unit = fixture_member("unit", name="swap-assignee", parent=runner.id)
        history = accounts.roles_history_file()
        for saved_rows in (0, 1):
            with self.subTest(saved_rows=saved_rows):
                path = self.swap_accounts()
                history.unlink(missing_ok=True)
                with (patch.object(accounts, "group_move_members", return_value=accounts.GroupMoveMembers((), (), True, frozenset())),
                      patch.object(accounts, "move_sessions") as moved):
                    self.assertEqual(self.run_cli("move", "units", "showrunners")[0], 1)
                    moved.assert_not_called()
                expected = history.read_bytes()
                selections = path.read_bytes()
                _ = history.write_bytes(b"".join(expected.splitlines(keepends=True)[:saved_rows]) + b"{\"at\":")

                def move(ids: tuple[str, ...], target: str, **_: object) -> tuple[stop_results.ClaudeUp, ...]:
                    self.assertEqual(history.read_bytes(), expected)
                    return (stop_results.ClaudeUp(ids[0], "w1:p1", target),)

                with (patch.object(accounts, "group_move_members", return_value=accounts.GroupMoveMembers((), (unit,), False, frozenset())),
                      patch.object(accounts, "move_sessions", new=move),
                      patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
                    self.assertEqual(self.run_cli("move", "units", "showrunners")[0], 0)
                self.assertEqual(path.read_bytes(), selections)
                self.assertEqual(history.read_bytes(), expected)

    def test_role_swap_reports_a_handoff_as_active_and_swaps_back_after_it_finishes(self) -> None:
        path = self.swap_accounts()
        runner = replace(fixture_member("showrunner", name="swap-runner"),
                         home=staff.SessionHome(accounts.claude_account_dir("claude3")))
        unit = replace(fixture_member("unit", name="swap-unit", parent=runner.id),
                       home=staff.SessionHome(accounts.claude_account_dir("claude1")))
        batches: list[str] = []

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            return accounts.GroupMoveMembers((), (unit if group == "units" else runner,), False, frozenset())

        def move(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove, **_: object
                 ) -> tuple[stop_results.ClaudeUp | stop_results.MoveHandedOff, ...]:
            if ids == (unit.id,) and target == "claude3":
                batch = moves.read_tracked_move(intent.initial_batch)
                member = moves.MoveMemberProgress(moves.MoveMember(unit.id, unit.name), moves.MoveQueued(),
                                                  moves.MoveMemberKind.STAFF)
                moves.write_move_progress(replace(batch, progress=replace(batch.progress, members=(member,))))
                batches.append(intent.initial_batch)
                return (stop_results.MoveHandedOff(unit.id),)
            return (stop_results.ClaudeUp(ids[0], "w1:p1", target),)

        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(unit.current_session)}),
              patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual(code, 0)
        self.assertNotIn("retry", error)
        self.assertNotIn("incomplete", error)
        self.assertIn("swap-unit: moving now", output)
        self.assertIn("units: selected claude3. The move is active.", output)
        self.assertIn("showrunners: moved from claude3 to claude1.", output)
        retry_path = moves.store_file().parent / "swap-showrunners-units.json"
        self.assertTrue(retry_path.is_file())
        with accounts.claim_group_selection("showrunners"):
            pass
        batch = moves.read_tracked_move(batches[0])
        ended = datetime.now(timezone.utc)
        completed = replace(batch.progress.members[0], state=moves.MemberMoved(ended, timedelta(seconds=1)))
        moves.write_move_progress(replace(batch, progress=replace(batch.progress, members=(completed,)), ended=ended))
        with (patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("units: moved from claude3 to claude1.", output)
        self.assertIn("showrunners: moved from claude1 to claude3.", output)
        self.assertEqual(stored_group_labels(path), {"units": "claude1", "showrunners": "claude3", "producers": "claude2"})
        self.assertEqual(len(accounts.roles_history_file().read_text().splitlines()), 4)
        self.assertFalse(retry_path.exists())

    def test_role_swap_explains_when_to_retry_a_failure_with_an_active_move(self) -> None:
        _ = self.swap_accounts()
        runner = fixture_member("showrunner", name="swap-runner")
        unit = fixture_member("unit", name="swap-unit", parent=runner.id)

        def members(group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
            return accounts.GroupMoveMembers((), (unit if group == "units" else runner,), False, frozenset())

        def move(ids: tuple[str, ...], target: str, **_: object
                 ) -> tuple[stop_results.ResumePending | stop_results.MoveHandedOff, ...]:
            if ids == (unit.id,):
                return (stop_results.MoveHandedOff(unit.id),)
            return (stop_results.ResumePending(runner.id, target, "fixture blocked the resume"),)

        with (patch.object(accounts, "group_move_members", new=members),
              patch.object(accounts, "move_sessions", new=move),
              patch("scripts.agents.inventory.showrunner_registrations", return_value=SimpleNamespace(entries=()))):
            code, output, error = self.run_cli("move", "units", "showrunners")
        self.assertEqual(code, 1)
        self.assertIn("units: selected claude3. The move is active.", output)
        self.assertIn("Wait for the active move to finish. Run agents move units showrunners to retry.", error)

    def test_saved_swap_identifies_a_leg_without_a_batch(self) -> None:
        _ = self.swap_accounts()
        plan = accounts._new_role_swap("units", "showrunners", role_map.read_authoritative_role_map().groups, "fixture")  # pyright: ignore[reportPrivateUsage]
        saved = accounts._decode_role_swap([leg.document() for leg in plan])  # pyright: ignore[reportPrivateUsage]
        self.assertIsInstance(saved[0].batch, accounts.SwapBatchNotStarted)
        started = accounts._next_role_swap_batch(saved[0])  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(accounts._decode_role_swap_leg(started.document()).batch,  # pyright: ignore[reportPrivateUsage]
                         accounts.SwapBatchStarted(started.selection))

    def test_mac_role_swap_checks_both_selections_after_it_loses_the_host_reply(self) -> None:
        hold = role_map.hold_role_map_command
        read = role_map.read_authoritative_role_map
        for evidence, message in (("both", "Both selections remain."), ("one", "Swap unconfirmed:"),
                                  ("unavailable", "Swap unconfirmed:")):
            with self.subTest(evidence=evidence):
                path = self.swap_accounts()
                lost = False

                @contextmanager
                def drop_reply(arguments: tuple[str, ...]) -> Generator[str]:
                    nonlocal lost
                    with hold(arguments) as response:
                        if response == "selected":
                            lost = True
                            raise OSError("SSH lost the host reply")
                        yield response

                def verify() -> accounts.RoleMap:
                    if lost and evidence == "unavailable":
                        raise role_map.RoleMapUnavailable("The role map host is unavailable.")
                    observed = read()
                    if lost and evidence == "one":
                        observed.groups["units"] = "claude1"
                    return observed

                with (self.mac_swap_peer(),
                      patch.object(role_map, "hold_role_map_command", new=drop_reply),
                      patch.object(role_map, "read_authoritative_role_map", new=verify),
                      patch.object(accounts, "move_sessions") as moved):
                    code, output, error = self.run_cli("move", "units", "showrunners")
                self.assertTrue(lost)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(message, error)
                self.assertNotIn("Swap refused", error)
                self.assertEqual(stored_group_labels(path), {"units": "claude3", "showrunners": "claude1", "producers": "claude2"})
                moved.assert_not_called()

    def test_move_with_one_role_and_an_account_still_moves_only_that_role(self) -> None:
        path = self.swap_accounts()
        with patch.object(accounts, "group_move_members", return_value=accounts.GroupMoveMembers((), (), False, frozenset())):
            self.assertEqual(self.run_cli("move", "units", "claude3"), (0, "units: no live session moves\n", ""))
        self.assertEqual(stored_group_labels(path), {"units": "claude3", "showrunners": "claude3", "producers": "claude2"})
        self.assertEqual(len(accounts.roles_history_file().read_text().splitlines()), 1)

    def test_showrunner_group_preview_names_unregistered_timers_without_configuring_or_requesting(self) -> None:
        from scripts.agents.inventory import ShowrunnerRegistration, ShowrunnerRegistrations

        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "other@example.invalid")
        inventory = import_module("scripts.agents.inventory")
        stale = showrunners.Showrunner(session="", socket="", name="missing", zone="America/New_York",
                                       doc="/w/missing-production.md")
        with (patch.object(accounts, "group_move_members", return_value=accounts.GroupMoveMembers((), (), False, frozenset())),
              patch.object(inventory, "showrunner_registrations", return_value=ShowrunnerRegistrations((
                  ShowrunnerRegistration("missing", stale["name"], stale["doc"]),))),
              patch.object(accounts, "move_sessions") as moved):
            code, output, error = self.run_cli("move", "showrunners", "claude3", "--dry-run")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("showrunners: would select claude3", output)
        self.assertIn("showrunners: no live session moves", output)
        self.assertIn("missing: no session runs under the id", output)
        self.assertIn("in any Claude session on", output)
        self.assertIn("~/.claude/scripts/lib/py ~/.claude/scripts/production/update_registration.py", output)
        self.assertIn("--production missing", output)
        self.assertFalse(accounts.groups_file().exists())
        self.assertFalse(accounts.roles_history_file().exists())
        moved.assert_not_called()

    def test_showrunner_group_move_names_every_unregistered_timer_even_without_live_members(self) -> None:
        from scripts.agents.inventory import ShowrunnerRegistration, ShowrunnerRegistrations

        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "other@example.invalid")
        inventory = import_module("scripts.agents.inventory")
        stale = [showrunners.Showrunner(session="", socket="", name=name, zone="America/New_York",
                                       doc=f"/w/doc-{name}-production.md") for name in ("first", "second")]
        with (patch.object(accounts, "group_move_members", return_value=accounts.GroupMoveMembers((), (), False, frozenset())),
              patch.object(inventory, "showrunner_registrations", return_value=ShowrunnerRegistrations(tuple(
                  ShowrunnerRegistration(runner["name"], runner["name"], runner["doc"]) for runner in stale))),
              patch.object(accounts, "move_sessions") as moved):
            code, output, error = self.run_cli("move", "showrunners", "claude3")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(accounts.group_accounts().get("showrunners"), "claude3")
        self.assertIn("showrunners: no live session moves", output)
        for runner in stale:
            line = next(line for line in output.splitlines() if line.startswith(runner["name"] + ":"))
            self.assertIn("no session runs under the id", line)
            self.assertIn("in any Claude session on", line)
            self.assertIn("~/.claude/scripts/lib/py ~/.claude/scripts/production/update_registration.py", line)
            self.assertIn(f"--production {runner['name']}", line)
        moved.assert_not_called()

    def test_showrunner_timer_uses_running_session_with_unreadable_account(self) -> None:
        from scripts.agents.inventory import ShowrunnerRegistration, ShowrunnerRegistrations

        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "other@example.invalid")
        runner = fixture_member("showrunner", name="timer-runner")
        inventory = import_module("scripts.agents.inventory")
        registrations = ShowrunnerRegistrations((
            ShowrunnerRegistration(runner.current_session, runner.name, "plan.md"),))
        evidence = accounts.LocalRoleSessions({}, {group: [] for group in accounts.CLAUDE_GROUPS},
            (), (), (), False, frozenset({runner.current_session}))
        with (patch("scripts.accounts.accounts._read_local_role_sessions", return_value=evidence),
              patch.object(inventory, "showrunner_registrations", return_value=registrations),
              patch.object(accounts, "move_sessions", return_value=()) as moved):
            for flags in (("--dry-run",), ()):
                with self.subTest(flags=flags):
                    code, output, error = self.run_cli("move", "showrunners", "claude3", *flags)
                    self.assertEqual((code, error), (0, ""))
                    self.assertNotIn("no session runs under the id", output)
            moved.assert_called_once()
            self.assertEqual(moved.call_args.args[0], (runner.current_session,))

    def test_group_move_and_preview_report_an_incomplete_member_list(self) -> None:
        from scripts.agents.inventory import ShowrunnerRegistration, ShowrunnerRegistrations

        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "other@example.invalid")
        inventory = import_module("scripts.agents.inventory")
        registrations = ShowrunnerRegistrations((ShowrunnerRegistration("unseen", "runner", "plan.md"),))
        for cause in ("missing folder", "unreadable record"):
            checked_groups_file(accounts.groups_file()).unlink(missing_ok=True)
            registry = self.root / cause
            if cause == "unreadable record":
                registry.mkdir()
                _ = (registry / "unfinished.json").write_text("{")
            with (self.subTest(cause=cause), patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(registry)}),
                  patch.object(sessions, "read_registry", wraps=sessions.read_registry) as read,
                  patch.object(inventory, "showrunner_registrations", return_value=registrations),
                  patch.object(accounts, "set_group_account", wraps=accounts.set_group_account) as select,
                  patch.object(accounts, "move_sessions") as moved):
                for flags in (("--dry-run",), ()):
                    with self.subTest(flags=flags):
                        read.reset_mock()
                        code, output, error = self.run_cli("move", "showrunners", "claude3", *flags)
                        self.assertEqual((code, error), (0, ""))
                        self.assertIn("showrunners: member list is incomplete", output)
                        self.assertNotIn("no live session moves", output)
                        self.assertNotIn("no session runs under the id", output)
                        read.assert_called_once_with(dependencies=ANY)
                select.assert_called_once()
                moved.assert_not_called()

    def test_burn_after_role_retirement_without_history_never_defaults_to_showrunners(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_readings([accounts.QuotaReading(account="claude2", at=stamp, remaining=left)
                            for stamp, left in (("2030-01-01T00:00:00Z", 90), ("2030-01-02T00:00:00Z", 80))])
        self.assertEqual(accounts.burn(datetime(2030, 1, 1, tzinfo=timezone.utc), datetime(2030, 1, 2, tzinfo=timezone.utc)),
                         [accounts.AccountRoleBurn("claude2", (), 10, 1)])

    def test_burn_reports_each_account_with_its_historical_role(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.select_named_unit("claude3")
        self.write_role_history([accounts.LegacyRoleChange(at="2026-10-08T00:00:00Z", role="unit", label="claude3")])
        self.write_readings([
            accounts.QuotaReading(account=label, at=stamp, remaining=left)
            for label, values in (("claude1", (98.0, 94.0, 90.0)),
                                  ("claude2", (80.0, 70.0, 60.0)),
                                  ("claude3", (90.0, 80.0, 70.0)))
            for stamp, left in zip(("2026-10-09T00:00:00Z", "2026-10-10T00:00:00Z", "2026-10-11T00:00:00Z"), values)
        ])
        result, stdout, stderr = self.run_cli("burn", "--since", "2026-10-09T00:00:00Z", "--until", "2026-10-11T00:00:00Z")
        self.assertEqual((result, stderr), (0, ""))
        self.assertEqual(stdout.splitlines(), [
            "claude1: 4 points/day (8 points over 2 observed days)",
            "claude2 (showrunners): 10 points/day (20 points over 2 observed days)",
            "claude3 (unit directors): 10 points/day (20 points over 2 observed days)",
        ])

    def test_burn_splits_a_reading_interval_at_a_role_swap(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "old-unit@example.invalid")
        self.login_directory("claude1", "new-unit@example.invalid")
        self.select_named_unit("claude1")
        self.write_role_history([
            accounts.LegacyRoleChange(at="2026-10-08T00:00:00Z", role="unit", label="claude3"),
            accounts.LegacyRoleChange(at="2026-10-10T00:00:00Z", role="unit", label="claude1"),
        ])
        self.write_readings([
            accounts.QuotaReading(account=label, at=stamp, remaining=left)
            for label in ("claude1", "claude3")
            for stamp, left in (("2026-10-09T00:00:00Z", 90.0), ("2026-10-11T00:00:00Z", 70.0))
        ])
        results = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 11, tzinfo=timezone.utc))
        self.assertEqual(len(results), 4)
        self.assertEqual({(result.label, result.roles) for result in results}, {
            ("claude1", ()), ("claude1", ("unit directors",)),
            ("claude3", ()), ("claude3", ("unit directors",)),
        })
        for result in results:
            self.assertEqual((result.points, result.observed_days, result.points_per_day), (10.0, 1.0, 10.0))

    def test_burn_default_assignment_uses_default_login_note_label(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.select_named_unit("claude3")
        self.codex_login("worker@example.invalid")
        self.write_note("codex2", "worker@example.invalid")
        self.write_role_history([
            accounts.LegacyRoleChange(at="2026-10-10T00:00:00Z", role="unit", label="claude3"),
            accounts.LegacyRoleChange(at="2026-10-11T00:00:00Z", role="unit", label="default"),
            accounts.LegacyRoleChange(at="2026-10-11T00:00:00Z", role="workers", label="default"),
        ])
        self.write_readings([
            accounts.QuotaReading(account="claude2", at=f"2026-10-{day:02d}T00:00:00Z", remaining=float(left))
            for day, left in ((9, 90), (10, 80), (11, 70), (12, 60))
        ])
        original = accounts.roles_history_file().read_bytes()
        results = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 12, tzinfo=timezone.utc))
        by_roles = {result.roles: result for result in results}
        self.assertEqual(by_roles[("showrunners", "unit directors")].points, 20.0)
        self.assertEqual(by_roles[("showrunners",)].points, 10.0)
        self.assertEqual({result.label for result in results}, {"claude2"})
        self.assertEqual(accounts.roles_history_file().read_bytes(), original)

    def test_burn_weekly_refill_starts_a_new_observed_span(self) -> None:
        self.write_readings([
            accounts.QuotaReading(account="claude3", at=f"2026-10-{day:02d}T00:00:00Z", remaining=float(left))
            for day, left in ((9, 10), (10, 0), (11, 100), (12, 80))
        ])
        results = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 12, tzinfo=timezone.utc))
        self.assertEqual(len(results), 1)
        self.assertEqual((results[0].points, results[0].observed_days, results[0].points_per_day), (30.0, 2.0, 15.0))

    def test_burn_clips_observed_intervals_to_the_requested_window(self) -> None:
        self.write_readings([
            accounts.QuotaReading(account="claude3", at="2026-10-09T00:00:00Z", remaining=90),
            accounts.QuotaReading(account="claude3", at="2026-10-11T00:00:00Z", remaining=50),
        ])
        results = accounts.burn(datetime(2026, 10, 9, 12, tzinfo=timezone.utc), datetime(2026, 10, 10, 12, tzinfo=timezone.utc))
        self.assertEqual((results[0].points, results[0].observed_days), (20.0, 1.0))

    def test_burn_skips_invalid_readings_and_orders_observations(self) -> None:
        self.write_readings([
            accounts.QuotaReading(account="claude3", at="2026-10-11T00:00:00Z", remaining=50),
            accounts.QuotaReading(account="claude3", at="2026-10-09T00:00:00Z", remaining=90),
        ])
        with accounts.readings_file().open("a", encoding="utf-8") as output:
            for item in (False, {"account": "claude3", "at": "bad", "remaining": 9},
                         {"account": "claude3", "at": "2026-10-10T00:00:00Z", "remaining": True},
                         {"account": "claude3", "at": "2026-10-10T00:00:00Z", "remaining": float("nan")},
                         {"account": "claude3", "at": "2026-10-10T00:00:00", "remaining": 60},
                         {"account": "claude3", "at": "2026-10-10T00:00:00Z", "remaining": 101}):
                _ = output.write(json.dumps(item) + "\n")
            _ = output.write("not JSON\n")
        results = accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 11, tzinfo=timezone.utc))
        self.assertEqual((results[0].points, results[0].points_per_day), (40.0, 20.0))

    def test_burn_needs_paired_observations_and_does_not_write_state(self) -> None:
        self.write_readings([accounts.QuotaReading(account="claude3", at="2026-10-09T00:00:00Z", remaining=90)])
        before = accounts.readings_file().read_text(encoding="utf-8")
        self.assertEqual(self.run_cli("burn", "--since", "2026-10-09T00:00:00Z"),
                         (0, "No paired quota readings in this window.\n", ""))
        self.assertEqual(accounts.readings_file().read_text(encoding="utf-8"), before)
        self.assertFalse(accounts.roles_history_file().exists())
        self.assertFalse(accounts.accounts_config_file().exists())

    def test_burn_cli_accepts_los_angeles_wall_times(self) -> None:
        self.write_readings([
            accounts.QuotaReading(account="claude3", at="2026-10-09T07:00:00Z", remaining=90),
            accounts.QuotaReading(account="claude3", at="2026-10-10T07:00:00Z", remaining=70),
        ])
        result, stdout, stderr = self.run_cli("burn", "--since", "2026-10-09T00:00:00", "--until", "2026-10-10T00:00:00")
        self.assertEqual((result, stderr), (0, ""))
        self.assertIn("20 points/day (20 points over 1 observed days)", stdout)

    def test_burn_refuses_invalid_windows_and_corrupt_role_history(self) -> None:
        for since, until in (("bad", "2026-10-10T00:00:00Z"),
                             ("2026-10-10T00:00:00Z", "2026-10-09T00:00:00Z")):
            with self.subTest(since=since):
                result, stdout, stderr = self.run_cli("burn", "--since", since, "--until", until)
                self.assertEqual((result, stdout), (1, ""))
                self.assertIn("accounts:", stderr)
        self.write_role_history([accounts.LegacyRoleChange(at="bad", role="unit", label="claude3")])
        result, stdout, stderr = self.run_cli("burn", "--since", "2026-10-09T00:00:00Z", "--until", "2026-10-10T00:00:00Z")
        self.assertEqual((result, stdout), (1, ""))
        self.assertIn("invalid role change", stderr)

    def write_trust_fixture(self) -> tuple[Path, ...]:
        write_account_settings(self.trust_config, folders=("~/worktrees", "~/other trees"))
        paths = [self.home / ".claude.json"]
        for number in (1, 2):
            home = self.home / f".claude{number}"
            home.mkdir()
            paths.append(home / ".claude.json")
        for path in paths:
            _ = path.write_text(json.dumps({"keep": [1, 2], "projects": {
                str(self.home / "worktrees"): {"hasTrustDialogAccepted": False, "keep": "here"},
                "/elsewhere": {"hasTrustDialogAccepted": False, "other": [1]},
            }}))
            path.chmod(0o640)
        return tuple(paths)

    def trust_home_snapshot(self) -> dict[Path, tuple[int, int, int, int, bytes]]:
        """Notice content, metadata, directory, link and temporary-file changes."""
        result: dict[Path, tuple[int, int, int, int, bytes]] = {}
        for path in (self.home, *self.home.rglob("*")):
            metadata = path.lstat()
            content = os.readlink(path).encode() if path.is_symlink() else path.read_bytes() if path.is_file() else b""
            result[path] = (metadata.st_mode, metadata.st_ino, metadata.st_mtime_ns, metadata.st_ctime_ns, content)
        return result

    def assert_trust_locks_free(self, paths: tuple[Path, ...]) -> None:
        for path in paths:
            lock_path = path.with_name(path.name + ".lock")
            if lock_path.exists():
                with lock_path.open("a") as lock:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def start_trust_writer(self, path: Path) -> subprocess.Popen[str]:
        """An independent lock-respecting save, with only scratch config paths."""
        script = '''
import fcntl, json, os, sys
from pathlib import Path
path = Path(sys.argv[1])
with path.with_name(path.name + ".lock").open("a") as lock:
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("blocked", flush=True)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    print("acquired", flush=True)
    sys.stdin.readline()
    current = json.loads(path.read_text())
    current["other writer"] = "retained"
    temporary = path.with_name(path.name + ".writer")
    temporary.write_text(json.dumps(current))
    temporary.chmod(path.stat().st_mode)
    os.replace(temporary, path)
'''
        process = subprocess.Popen([sys.executable, "-c", script, str(path)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)

        def close_writer() -> None:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=5)

        self.addCleanup(close_writer)
        return process

    def test_trust_waiting_writer_saves_after_publication_and_preserves_both_changes(self) -> None:
        paths = self.write_trust_fixture()
        publish = os.replace
        writers: list[subprocess.Popen[str]] = []

        def publish_with_contender(temporary: Path, path: Path) -> None:
            if path == paths[0]:
                writer = self.start_trust_writer(path)
                writers.append(writer)
                assert writer.stdout is not None and writer.stdin is not None
                # This hook is after trust's compare and before its replace.
                self.assertEqual(writer.stdout.readline(), "blocked\n")
                _ = writer.stdin.write("save\n")
                writer.stdin.flush()
                self.assertIsNone(writer.poll())
            publish(temporary, path)

        with patch.object(os, "replace", side_effect=publish_with_contender):
            code, _output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        writer = writers[0]
        stdout, stderr = writer.communicate(timeout=5)
        self.assertEqual((writer.returncode, stdout, stderr), (0, "acquired\n", ""))
        final = accounts.read_json_object(paths[0])
        self.assertEqual(final["other writer"], "retained")
        self.assertEqual(final["projects"], accounts.read_json_object(paths[1])["projects"])

    def test_trust_waits_for_held_lock_then_reads_the_holders_change(self) -> None:
        paths = self.write_trust_fixture()
        writer = self.start_trust_writer(paths[0])
        assert writer.stdout is not None and writer.stdin is not None
        self.assertEqual(writer.stdout.readline(), "acquired\n")
        flock = fcntl.flock
        lock_path = paths[0].with_name(paths[0].name + ".lock")
        waits: list[int] = []

        def release_holder(descriptor: int, operation: int) -> None:
            if os.fstat(descriptor).st_ino == lock_path.stat().st_ino:
                self.assertEqual(operation, fcntl.LOCK_EX)
                waits.append(descriptor)
                assert writer.stdin is not None
                _ = writer.stdin.write("save\n")
                writer.stdin.flush()
            flock(descriptor, operation)

        with patch.object(fcntl, "flock", side_effect=release_holder):
            code, _output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        self.assertEqual(len(waits), 1)
        stdout, stderr = writer.communicate(timeout=5)
        self.assertEqual((writer.returncode, stdout, stderr), (0, "", ""))
        final = accounts.read_json_object(paths[0])
        self.assertEqual(final["other writer"], "retained")
        self.assertEqual(final["projects"], accounts.read_json_object(paths[1])["projects"])

    def test_trust_acquires_the_kernel_lock_after_the_holder_dies(self) -> None:
        paths = self.write_trust_fixture()
        writer = self.start_trust_writer(paths[0])
        assert writer.stdout is not None
        self.assertEqual(writer.stdout.readline(), "acquired\n")
        writer.kill()
        _ = writer.communicate(timeout=5)
        code, _output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        self.assert_trust_locks_free(paths)
        self.assertEqual(accounts.read_json_object(paths[0])["projects"],
                         accounts.read_json_object(paths[1])["projects"])








    def test_trust_and_seed_read_one_validated_configuration_before_home_locks(self) -> None:
        self.write_main_config()
        write_account_settings(self.trust_config)
        no_folders = self.trust_config.read_bytes()
        flock = fcntl.flock
        for arguments in (("trust",), ("setup", "claude2")):
            with self.subTest(arguments=arguments):
                write_account_settings(self.trust_config, folders=("~/worktrees",))

                def change_settings_after_validation(descriptor: int, operation: int) -> None:
                    read_settings.assert_called_once_with()
                    _ = self.trust_config.write_bytes(no_folders)
                    flock(descriptor, operation)

                with (patch.object(accounts, "trust_configuration", wraps=accounts.trust_configuration) as read_settings,
                      patch.object(fcntl, "flock", side_effect=change_settings_after_validation)):
                    code, _output, error = self.run_cli(*arguments)
                self.assertEqual(code, 0, error)
                read_settings.assert_called_once_with()
                seeded = self.home / ".claude2/.claude.json" if arguments[0] == "setup" else self.home / ".claude.json"
                projects = cast(dict[str, object], accounts.read_json_object(seeded)["projects"])
                self.assertEqual(projects[str(self.home / "worktrees")], {"hasTrustDialogAccepted": True})

    def test_an_empty_trust_value_selects_no_folders(self) -> None:
        write_account_settings(self.trust_config)
        self.assertEqual(accounts.trust_configuration().folders, ())


    def test_trust_holds_one_publication_lock_through_preparation_and_sync(self) -> None:
        paths = self.write_trust_fixture()
        prepare = atomic_file.prepared_replacement
        lock_config = file_lock.claude_config_lock
        sync = os.fsync
        locks: list[Path] = []
        preparations: list[Path] = []
        held: set[Path] = set()

        def assert_lock_held(path: Path) -> None:
            self.assertIn(path, held)
            with path.with_name(path.name + ".lock").open("a") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        @contextmanager
        def prepare_under_lock(path: Path, content: str | bytes, *, mode: int) -> Generator[Path]:
            assert_lock_held(path)
            preparations.append(path)
            with prepare(path, content, mode=mode) as temporary:
                assert_lock_held(path)
                self.assertEqual(temporary.stat().st_mode & 0o777, 0o640)
                yield temporary
                assert_lock_held(path)
            assert_lock_held(path)

        @contextmanager
        def count_lock(path: Path) -> Generator[None]:
            with lock_config(path):
                locks.append(path)
                held.add(path)
                try:
                    yield
                finally:
                    held.remove(path)

        def sync_under_lock(descriptor: int) -> None:
            self.assertEqual(len(held), 1)
            assert_lock_held(next(iter(held)))
            sync(descriptor)

        with (patch.object(atomic_file, "prepared_replacement", side_effect=prepare_under_lock),
              patch.object(file_lock, "claude_config_lock", side_effect=count_lock),
              patch.object(os, "fsync", side_effect=sync_under_lock)):
            code, _output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        self.assertEqual(locks, list(paths))
        self.assertEqual(preparations, list(paths))
        self.assert_trust_locks_free(paths)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o640 for path in paths))
        self.assertFalse(list(self.home.rglob("*.tmp")))

    def test_trust_rebuilds_when_permissions_tighten_during_preparation(self) -> None:
        paths = self.write_trust_fixture()
        paths[0].chmod(0o644)
        sync = os.fsync
        replace = os.replace
        prepared_modes: list[int] = []

        def tighten_during_sync(descriptor: int) -> None:
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                prepared_modes.append(os.fstat(descriptor).st_mode & 0o777)
                if len(prepared_modes) == 1:
                    paths[0].chmod(0o600)
            sync(descriptor)

        def publish(temporary: Path, destination: Path) -> None:
            self.assertEqual(temporary.stat().st_mode & 0o777, destination.stat().st_mode & 0o777)
            replace(temporary, destination)

        with (patch.object(os, "fsync", side_effect=tighten_during_sync),
              patch.object(os, "replace", side_effect=publish)):
            code, _output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        self.assertEqual(prepared_modes, [0o644, 0o600, 0o640, 0o640])
        self.assertEqual(paths[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(accounts.read_json_object(paths[0])["projects"],
                         accounts.read_json_object(paths[1])["projects"])
        self.assertFalse(list(self.home.rglob("*.tmp")))

    def test_trust_changes_only_configured_project_bits_in_every_home_and_reruns_unchanged(self) -> None:
        paths = self.write_trust_fixture()
        originals = [accounts.read_json_object(path) for path in paths]
        code, output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        self.assertEqual(output.splitlines(), ["~/.claude: trust updated", "claude1: trust updated", "claude2: trust updated"])
        self.assertEqual(error, "")
        for path, original in zip(paths, originals):
            with self.subTest(path=path.name, home=path.parent.name):
                expected_projects = cast(dict[str, object], original["projects"])
                expected_projects[str(self.home / "worktrees")] = {"hasTrustDialogAccepted": True, "keep": "here"}
                expected_projects[str(self.home / "other trees")] = {"hasTrustDialogAccepted": True}
                self.assertEqual(accounts.read_json_object(path), original)
                self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        self.assertEqual(self.run_cli("trust")[:2], (0,
            "~/.claude: trust unchanged\nclaude1: trust unchanged\nclaude2: trust unchanged\n"))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], before)

    def test_trust_retries_an_intervening_writer_before_publish_and_after_publish(self) -> None:
        paths = self.write_trust_fixture()
        apply = accounts.with_trusted_folders
        publish = os.replace
        before_publish = True
        after_publish = True

        def competing_change(source: dict[str, object], folders: tuple[str, ...]) -> dict[str, object]:
            nonlocal before_publish
            if before_publish:
                before_publish = False
                current = accounts.read_json_object(paths[0])
                current["concurrent before"] = "retained"
                _ = paths[0].write_text(json.dumps(current))
            return apply(source, folders)

        def competing_publish(temporary: Path, path: Path) -> None:
            nonlocal after_publish
            publish(temporary, path)
            if after_publish:
                after_publish = False
                # An unlocked writer uses its earlier snapshot after our replace.
                _ = path.write_text(json.dumps({"concurrent before": "retained", "concurrent after": True}))

        with (patch.object(accounts, "with_trusted_folders", side_effect=competing_change),
              patch.object(os, "replace", side_effect=competing_publish)):
            code, _output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        final = accounts.read_json_object(paths[0])
        self.assertEqual(final["concurrent before"], "retained")
        self.assertIs(final["concurrent after"], True)
        self.assertEqual(final["projects"], {
            str(self.home / "worktrees"): {"hasTrustDialogAccepted": True},
            str(self.home / "other trees"): {"hasTrustDialogAccepted": True},
        })

    def test_trust_reports_missing_and_unreadable_files_and_continues_other_homes(self) -> None:
        paths = self.write_trust_fixture()
        paths[0].unlink()
        read = Path.read_bytes

        def unreadable(path: Path) -> bytes:
            if path == paths[1]:
                raise PermissionError("fixture unreadable")
            return read(path)

        with patch.object(Path, "read_bytes", new=unreadable):
            code, output, error = self.run_cli("trust")
        self.assertEqual((code, output), (1, "claude2: trust updated\n"))
        self.assertIn("~/.claude: trust failed:", error)
        self.assertIn("claude1: trust failed: fixture unreadable", error)
        self.assertFalse(paths[0].exists())
        self.assertEqual(accounts.read_json_object(paths[2])["projects"], {
            str(self.home / "worktrees"): {"hasTrustDialogAccepted": True, "keep": "here"},
            str(self.home / "other trees"): {"hasTrustDialogAccepted": True},
            "/elsewhere": {"hasTrustDialogAccepted": False, "other": [1]},
        })

    def test_without_project_entries_removes_exact_keys_and_preserves_other_settings(self) -> None:
        source: dict[str, object] = {"keep": [1, 2], "projects": {
            "/settings": {"hasTrustDialogAccepted": True, "lastCost": 1.5, "exampleFiles": ["file"]},
            "/empty": {"hasTrustDialogAccepted": False},
            "/without-trust": {"lastCost": 2.5},
            "/settings/child": {"hasTrustDialogAccepted": True},
            "/settings-neighbor": {"keep": "neighbor"},
            "/other": {"hasTrustDialogAccepted": True, "keep": "other"},
        }}
        before = json.dumps(source)
        result = accounts.without_project_entries(source, ("/settings", "/empty", "/without-trust", "/missing"))
        self.assertEqual(result, {"keep": [1, 2], "projects": {
            "/settings/child": {"hasTrustDialogAccepted": True},
            "/settings-neighbor": {"keep": "neighbor"},
            "/other": {"hasTrustDialogAccepted": True, "keep": "other"},
        }})
        self.assertEqual(json.dumps(source), before)
        self.assertIs(accounts.without_project_entries(result, ("/settings", "/empty")), result)
        self.assertIs(accounts.without_project_entries(source, ()), source)
        absent: dict[str, object] = {"keep": "no projects"}
        self.assertIs(accounts.without_project_entries(absent, ("/missing",)), absent)

    def test_folder_trust_reports_a_failed_home_and_continues_on_set_and_clear(self) -> None:
        paths = self.write_trust_fixture()
        folder = self.home / "clone"
        read = Path.read_bytes

        def unreadable(path: Path) -> bytes:
            if path == paths[1]:
                raise PermissionError("fixture unreadable")
            return read(path)

        for trusted in (True, False):
            with self.subTest(trusted=trusted):
                errors = io.StringIO()
                output = io.StringIO()
                with (patch.object(Path, "read_bytes", new=unreadable),
                      redirect_stderr(errors), redirect_stdout(output)):
                    result = accounts.set_claude_folder_trust(folder, trusted=trusted)
                    self.assertIsInstance(result, accounts.FolderTrustFailed)
                    if isinstance(result, accounts.FolderTrustFailed):
                        result.report()
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertTrue(errors.getvalue().startswith("accounts: anomaly:"))
                for path in (paths[0], paths[2]):
                    projects = cast(dict[str, object], accounts.read_json_object(path)["projects"])
                    self.assertEqual(str(folder.resolve()) in projects, trusted)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_folder_trust_skips_missing_files_without_output_or_file_creation(self) -> None:
        paths = self.write_trust_fixture()
        for path in paths:
            path.unlink()
        errors = io.StringIO()
        output = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(output):
            self.assertFalse(accounts.source_has_claude_trust(self.home / "source"))
            self.assertIsInstance(accounts.set_claude_folder_trust(self.home / "clone", trusted=True), accounts.FolderTrustComplete)
            self.assertIsInstance(accounts.set_claude_folder_trust(self.home / "clone", trusted=False), accounts.FolderTrustComplete)
        self.assertEqual((errors.getvalue(), output.getvalue()), ("", ""))
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertTrue(all(not path.with_name(path.name + ".lock").exists() for path in paths))

    def test_folder_trust_returns_the_account_that_denies_a_real_write(self) -> None:
        paths = self.write_trust_fixture()
        folder = self.home / "denied-clone"
        blocked = paths[1]
        for trusted in (True, False):
            with self.subTest(trusted=trusted):
                self.assertIsInstance(accounts.set_claude_folder_trust(folder, trusted=not trusted), accounts.FolderTrustComplete)
                before = blocked.read_bytes()
                blocked.chmod(0o444)
                blocked.parent.chmod(0o555)
                try:
                    result = accounts.set_claude_folder_trust(folder, trusted=trusted)
                    self.assertIsInstance(result, accounts.FolderTrustFailed)
                    assert isinstance(result, accounts.FolderTrustFailed)
                    self.assertEqual(len(result.reasons), 1)
                    self.assertIn(str(blocked), result.reasons[0])
                    self.assertIn("PermissionError", result.reasons[0])
                    self.assertEqual(blocked.read_bytes(), before)
                    for path in (paths[0], paths[2]):
                        projects = cast(dict[str, object], accounts.read_json_object(path)["projects"])
                        self.assertEqual(str(folder.resolve()) in projects, trusted)
                finally:
                    blocked.parent.chmod(0o755)
                    blocked.chmod(0o640)

    def test_new_account_seed_uses_trusted_folders_from_configuration_at_use(self) -> None:
        write_account_settings(self.trust_config, folders=("~/configured root",))
        _ = (self.home / ".claude.json").write_text('{"hasCompletedOnboarding": true}')
        self.assertEqual(accounts.setup("claude2"), [])
        seeded = accounts.read_json_object(self.home / ".claude2/.claude.json")
        self.assertEqual(seeded, {"hasCompletedOnboarding": True, "projects": {
            str(self.home / "configured root"): {"hasTrustDialogAccepted": True},
        }})
        self.assertEqual((self.home / ".claude2/.claude.json").stat().st_mode & 0o777, 0o600)
        write_account_settings(self.trust_config, folders=("~/different root",))
        self.assertEqual(accounts.setup("claude3"), [])
        self.assertEqual(accounts.read_json_object(self.home / ".claude3/.claude.json")["projects"], {
            str(self.home / "different root"): {"hasTrustDialogAccepted": True},
        })

    def test_shared_entries_are_the_documented_complete_set(self) -> None:
        self.assertEqual(tuple(accounts.SHARED), EXPECTED_SHARED)

    def test_setup_creates_real_symlinks_and_seed_with_private_modes(self) -> None:
        self.write_main_config()
        _ = (self.main_dir / "settings.json").write_text("{}", encoding="utf-8")
        _ = (self.main_dir / "commands").mkdir()

        result, stdout, stderr = self.run_cli("setup", "claude2")

        account_dir = self.home / ".claude2"
        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            stdout,
            f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={shlex.quote(str(account_dir))} claude\n/login\n",
        )
        self.assertEqual(account_dir.stat().st_mode & 0o777, 0o700)
        for entry in ("settings.json", "commands", "projects", "sessions"):
            link = account_dir / entry
            self.assertTrue(link.is_symlink(), entry)
            self.assertEqual(os.readlink(link), str(self.main_dir / entry))
        self.assertTrue((account_dir / "skills").is_symlink())
        self.assertEqual((self.main_dir / "skills").stat().st_mode & 0o777, 0o700)

        seeded_path = account_dir / ".claude.json"
        self.assertEqual(seeded_path.stat().st_mode & 0o777, 0o600)
        seeded = cast(dict[str, object], json.loads(seeded_path.read_text()))
        self.assertEqual(
            set(seeded),
            {
                "hasCompletedOnboarding",
                "lastOnboardingVersion",
                "installMethod",
                "autoUpdates",
                "shiftEnterKeyBindingInstalled",
                "mcpServers",
                "remoteDialogSeen",
                "hasUsedRemoteControl",
                "hasSeenAutoModeEntryWarning",
                "hasSeenAutoModeOutsideReadPrompt",
                "hasResetAutoModeOptInForDefaultOffer",
                "projects",
            },
        )
        self.assertNotIn("oauthAccount", seeded)
        projects = cast(dict[str, object], seeded["projects"])
        self.assertEqual(set(projects), {"/trusted"})
        trusted = cast(dict[str, object], projects["/trusted"])
        self.assertEqual(
            set(trusted),
            {
                "hasTrustDialogAccepted",
                "allowedTools",
                "enabledMcpjsonServers",
                "disabledMcpjsonServers",
                "mcpServers",
                "hasClaudeMdExternalIncludesApproved",
                "hasClaudeMdExternalIncludesWarningShown",
            },
        )

    def shared_repair_fixture(self, tool: str) -> tuple[Path, Path]:
        if tool == "claude":
            self.login_directory("claude3", "repair@example.invalid")
            (accounts.account_dir("claude3") / "skills").unlink()
            (self.main_dir / "skills").rmdir()
            return accounts.account_dir("claude3"), self.main_dir
        shared = self.home / ".codex"
        shared.mkdir()
        destination = self.home / ".codex3"
        self.write_note("codex3", "repair@example.invalid")
        self.codex_login("repair@example.invalid", destination)
        return destination, shared

    def assert_shared_launch_ready(self, tool: str) -> None:
        if tool == "claude":
            self.assertIsInstance(accounts.prepared_account("claude3", resume=True), accounts.PreparedAccount)
        else:
            selected = accounts.check_codex_target("codex3", self.home / ".codex")
            self.assertEqual(selected.home, self.home / ".codex3")

    def test_launch_repairs_missing_and_wrong_links_after_another_account_creates_a_shared_target(self) -> None:
        for tool, name in (("claude", "settings.json"), ("codex", "config.toml")):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                first = self.home / f".{tool}4"
                self.assertFalse((shared / "skills").exists())
                self.assertFalse(os.path.lexists(destination / "skills"))
                if tool == "claude":
                    self.login_directory("claude4", "first@example.invalid")
                else:
                    self.write_note("codex4", "first@example.invalid")
                    self.codex_login("first@example.invalid", first)
                source = shared / name
                _ = source.write_text("shared settings")
                if tool == "claude":
                    self.assertIsInstance(accounts.prepared_account("claude4", resume=True), accounts.PreparedAccount)
                else:
                    self.assertEqual(accounts.check_codex_target("codex4", shared).home, first)
                self.assertTrue((first / name).is_symlink())
                self.assertTrue((shared / "skills").is_dir())
                self.assertFalse((destination / name).exists())
                self.assert_shared_launch_ready(tool)
                self.assertEqual((destination / name).resolve(), source)
                self.assertTrue((destination / "skills").is_symlink())
                self.assertEqual((destination / "skills").resolve(), shared / "skills")
                (destination / name).unlink()
                wrong = self.root / f"wrong-{tool}"
                _ = wrong.write_text("outside data")
                (destination / name).symlink_to(wrong)
                self.assert_shared_launch_ready(tool)
                self.assertEqual((destination / name).resolve(), source)
                self.assertEqual(wrong.read_text(), "outside data")

    def test_adoption_keeps_a_shared_file_created_after_the_absence_check(self) -> None:
        destination, shared = self.shared_repair_fixture("claude")
        local = destination / "settings.json"
        target = shared / "settings.json"
        _ = local.write_bytes(b"local settings\x00kept")
        concurrent = b"concurrent shared settings\x00kept"
        lexists = os.path.lexists

        def appeared(path: str | os.PathLike[str]) -> bool:
            exists = lexists(path)
            if Path(path) == target and not exists:
                _ = target.write_bytes(concurrent)
            return exists

        with patch.object(os.path, "lexists", side_effect=appeared):
            problems = accounts._repair_link(local, target)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(target.read_bytes(), concurrent)
        self.assertEqual(local.read_bytes(), b"local settings\x00kept")
        self.assertFalse(local.is_symlink())
        self.assertEqual(len(problems), 1)
        self.assertIn("resolve clashing entries settings.json", problems[0])
        self.assertIn(str(local), problems[0])

    def test_merge_keeps_a_shared_entry_created_after_the_clash_check(self) -> None:
        destination, shared = self.shared_repair_fixture("claude")
        local = destination / "skills"
        target = shared / "skills"
        local.mkdir()
        target.mkdir()
        _ = (local / "new-skill").write_bytes(b"local skill\x00kept")
        concurrent = b"concurrent shared skill\x00kept"
        check = accounts._folder_merge_problem  # pyright: ignore[reportPrivateUsage]

        def appeared(path: Path, shared_target: Path) -> str:
            problem = check(path, shared_target)
            _ = (shared_target / "new-skill").write_bytes(concurrent)
            return problem

        with patch.object(accounts, "_folder_merge_problem", side_effect=appeared):
            problems = accounts._repair_link(local, target)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((target / "new-skill").read_bytes(), concurrent)
        self.assertEqual((local / "new-skill").read_bytes(), b"local skill\x00kept")
        self.assertFalse(local.is_symlink())
        self.assertEqual(len(problems), 1)
        self.assertIn("resolve clashing entries new-skill", problems[0])

    def test_atomic_shared_move_refuses_existing_files_and_empty_folders(self) -> None:
        for kind in ("file", "folder"):
            with self.subTest(kind=kind):
                local = self.root / f"local-{kind}"
                target = self.root / f"shared-{kind}"
                if kind == "file":
                    _ = local.write_bytes(b"local bytes\x00")
                    _ = target.write_bytes(b"shared bytes\x00")
                else:
                    local.mkdir()
                    _ = (local / "kept").write_bytes(b"local folder entry")
                    target.mkdir()
                before = (local.stat().st_ino, target.stat().st_ino)
                with self.assertRaises(FileExistsError):
                    accounts._move_shared_entry(local, target)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual((local.stat().st_ino, target.stat().st_ino), before)
                if kind == "file":
                    self.assertEqual(local.read_bytes(), b"local bytes\x00")
                    self.assertEqual(target.read_bytes(), b"shared bytes\x00")
                else:
                    self.assertEqual((local / "kept").read_bytes(), b"local folder entry")
                    self.assertEqual(list(target.iterdir()), [])

    def test_partial_merge_preserves_moved_entries_and_can_finish_after_the_clash_is_resolved(self) -> None:
        destination, shared = self.shared_repair_fixture("claude")
        local, target = destination / "skills", shared / "skills"
        local.mkdir()
        target.mkdir()
        for name in ("a-first", "b-second"):
            _ = (local / name).write_text(name)
        move = accounts._move_shared_entry  # pyright: ignore[reportPrivateUsage]

        def appeared(source: Path, shared_target: Path) -> None:
            if source.name == "b-second":
                _ = shared_target.write_text("concurrent shared entry")
            move(source, shared_target)

        with patch.object(accounts, "_move_shared_entry", side_effect=appeared):
            problems = accounts._repair_link(local, target)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((target / "a-first").read_text(), "a-first")
        self.assertFalse((local / "a-first").exists())
        self.assertEqual((target / "b-second").read_text(), "concurrent shared entry")
        self.assertEqual((local / "b-second").read_text(), "b-second")
        self.assertEqual(len(problems), 1)
        self.assertIn("already moved a-first", problems[0])
        self.assertIn("remaining", problems[0])
        self.assertIn("b-second", problems[0])
        self.assertIn("rerun", problems[0])
        (target / "b-second").unlink()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(accounts._repair_link(local, target), [])  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(local.is_symlink())
        self.assertEqual((target / "b-second").read_text(), "b-second")

    def test_mac_atomic_move_uses_exclusive_rename_and_preserves_the_collision(self) -> None:
        local, target = self.root / "local entry", self.root / "shared entry"
        _ = local.write_bytes(b"local bytes")
        calls: list[tuple[bytes, bytes, int]] = []

        class MacLibc:
            def renamex_np(self, source: bytes, destination: bytes, flags: int) -> int:
                calls.append((source, destination, flags))
                _ = target.write_bytes(b"concurrent shared bytes")
                return -1

        with (patch.object(sys, "platform", "darwin"),
              patch.object(ctypes, "CDLL", return_value=MacLibc()),
              patch.object(ctypes, "get_errno", return_value=errno.EEXIST)):
            with self.assertRaises(FileExistsError):
                accounts._move_shared_entry(local, target)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(calls, [(os.fsencode(local), os.fsencode(target), 4)])
        self.assertEqual(local.read_bytes(), b"local bytes")
        self.assertEqual(target.read_bytes(), b"concurrent shared bytes")

    def test_unavailable_atomic_move_keeps_the_local_entry_and_returns_a_repair_step(self) -> None:
        destination, shared = self.shared_repair_fixture("claude")
        local, target = destination / "settings.json", shared / "settings.json"
        _ = local.write_bytes(b"local settings")
        with patch.object(accounts, "_move_shared_entry", side_effect=OSError(errno.ENOTSUP, "not supported")):
            problems = accounts._repair_link(local, target)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(local.read_bytes(), b"local settings")
        self.assertFalse(local.is_symlink())
        self.assertFalse(os.path.lexists(target))
        self.assertEqual(len(problems), 1)
        self.assertIn("repair", problems[0])
        self.assertIn("rerun", problems[0])

    def test_move_and_selection_accept_empty_local_folders_but_refuse_merge_clashes(self) -> None:
        self.login_directory("claude3", "repair@example.invalid")
        destination = accounts.account_dir("claude3")
        folder = destination / "shell-snapshots"
        now = datetime.now(timezone.utc)
        for operation in ("move", "selection"):
            with self.subTest(operation=operation):
                if folder.is_symlink():
                    folder.unlink()
                folder.mkdir(exist_ok=True)
                self.assertTrue(accounts.check("claude3"))
                if operation == "move":
                    selected = accounts._move_target("claude3", now)  # pyright: ignore[reportPrivateUsage]
                    self.assertIsInstance(selected, accounts.NamedAccount)
                    self.assertTrue(folder.is_symlink())
                else:
                    self.assertIn("claude3", [named.label for named in accounts.checked_named_accounts()])
                if folder.is_symlink():
                    folder.unlink()
                folder.mkdir(exist_ok=True)
                _ = (folder / "collision").write_text("local")
                _ = (self.main_dir / "shell-snapshots/collision").write_text("shared")
                with redirect_stderr(io.StringIO()) as errors:
                    selected = accounts._move_target("claude3", now)  # pyright: ignore[reportPrivateUsage]
                self.assertIsInstance(selected, accounts.NamedAccount)
                self.assertIn("anomaly:", errors.getvalue())
                self.assertIn("resolve clashing entries collision", errors.getvalue())
                self.assertNotIn("claude3", [named.label for named in accounts.checked_named_accounts()])
                self.assertEqual((folder / "collision").read_text(), "local")
                self.assertEqual((self.main_dir / "shell-snapshots/collision").read_text(), "shared")
                (folder / "collision").unlink()
                (self.main_dir / "shell-snapshots/collision").unlink()

    def test_repair_accepts_a_concurrent_launch_that_already_linked_or_removed_the_entry(self) -> None:
        destination, shared = self.shared_repair_fixture("claude")
        local = destination / "skills"
        target = shared / "skills"
        target.mkdir()
        rmdir = Path.rmdir
        symlink = Path.symlink_to
        for operation in ("rmdir", "symlink_to"):
            with self.subTest(operation=operation):
                if local.is_symlink():
                    local.unlink()
                local.mkdir()

                def won_rmdir(path: Path) -> None:
                    rmdir(path)
                    if path == local:
                        symlink(local, target, target_is_directory=True)
                        raise FileNotFoundError("another launch linked this entry")

                def won_link(path: Path, link_target: str | os.PathLike[str], target_is_directory: bool = False) -> None:
                    symlink(path, link_target, target_is_directory=target_is_directory)
                    if path == local:
                        raise FileExistsError("another launch linked this entry")

                with patch.object(Path, operation, won_rmdir if operation == "rmdir" else won_link):
                    problems = accounts._repair_shared_links(  # pyright: ignore[reportPrivateUsage]
                        destination, shared, ("skills",), frozenset({"skills"}))
                self.assertEqual(problems, [])
                self.assertTrue(local.is_symlink())
                self.assertEqual(local.resolve(), target)

        removed = destination / "settings.json"
        missing_target = shared / "settings.json"
        removed.symlink_to(missing_target)
        unlink = Path.unlink

        def won_removal(path: Path, missing_ok: bool = False) -> None:
            unlink(path, missing_ok=missing_ok)
            if path == removed:
                raise FileNotFoundError("another launch already removed the stale link")

        with patch.object(Path, "unlink", won_removal):
            problems = accounts._repair_shared_links(  # pyright: ignore[reportPrivateUsage]
                destination, shared, ("settings.json",), frozenset())
        self.assertEqual(problems, [])
        self.assertFalse(os.path.lexists(removed))
        self.assertFalse(os.path.lexists(missing_target))

    def test_codex_launch_repair_does_not_create_an_absent_shared_home(self) -> None:
        shared = self.home / ".codex"
        destination = self.home / ".codex3"
        self.write_note("codex3", "repair@example.invalid")
        self.codex_login("repair@example.invalid", destination)
        entries = {entry.name for entry in destination.iterdir()}
        self.assertFalse(os.path.lexists(shared))

        selected = accounts.check_codex_target("codex3", shared)

        self.assertEqual(selected.home, destination)
        self.assertFalse(os.path.lexists(shared))
        self.assertEqual({entry.name for entry in destination.iterdir()}, entries)

    def test_check_requires_a_declared_folder_link_only_once_its_shared_target_exists(self) -> None:
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                self.assertFalse(os.path.lexists(destination / "skills"))
                self.assertFalse(os.path.lexists(shared / "skills"))
                self.assertEqual(accounts.check(tool + "3"), [])
                self.assertFalse(os.path.lexists(shared / "skills"))
                (shared / "skills").mkdir()
                self.assertEqual(accounts.check(tool + "3"), [f"accounts: {destination / 'skills'} is missing"])
                self.assertFalse(os.path.lexists(destination / "skills"))

    def test_check_reports_a_wrong_folder_link_while_its_shared_target_is_absent(self) -> None:
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                elsewhere = destination.parent / f"{tool}-other-skills"
                elsewhere.mkdir()
                (destination / "skills").symlink_to(elsewhere, target_is_directory=True)
                self.assertFalse(os.path.lexists(shared / "skills"))
                self.assertEqual(accounts.check(tool + "3"), [
                    f"accounts: {destination / 'skills'} points to {elsewhere}, not {shared / 'skills'}",
                ])

    def test_launch_creates_shell_snapshots_as_a_private_shared_folder(self) -> None:
        destination, shared = self.shared_repair_fixture("claude")
        linked = destination / "shell-snapshots"
        linked.unlink(missing_ok=True)
        target = shared / "shell-snapshots"
        if target.exists():
            target.rmdir()
        previous_umask = os.umask(0)
        try:
            self.assert_shared_launch_ready("claude")
        finally:
            _ = os.umask(previous_umask)
        self.assertTrue(target.is_dir())
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        self.assertTrue(linked.is_symlink())
        self.assertEqual(linked.resolve(), target)

    def test_launch_never_creates_empty_missing_shared_files(self) -> None:
        for tool, names in (("claude", ("settings.json", "keybindings.json", "history.jsonl")),
                            ("codex", ("config.toml", "hooks.json", "models_cache.json", "session_index.jsonl", "history.jsonl"))):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                self.assert_shared_launch_ready(tool)
                for name in names:
                    self.assertFalse(os.path.lexists(shared / name), name)
                    if tool == "codex" and name in accounts.CODEX_WRITE_THROUGH:
                        local, target = destination / name, shared / name
                        self.assertTrue(local.is_symlink(), name)
                        self.assertEqual(os.readlink(local), str(target))
                        inode = local.lstat().st_ino
                        self.assertEqual(accounts.check("codex3"), [])
                        self.assert_shared_launch_ready(tool)
                        self.assertEqual(local.lstat().st_ino, inode)
                        self.assertFalse(target.exists())
                        with local.open("a", encoding="utf-8") as output:
                            _ = output.write("fixture Codex append\n")
                        self.assertEqual(target.read_text(), "fixture Codex append\n")
                        self.assertTrue(local.is_symlink())
                        self.assertEqual(accounts.check("codex3"), [])
                    else:
                        self.assertFalse(os.path.lexists(destination / name), name)

    def test_launch_adopts_missing_shared_targets_and_reports_only_on_stderr(self) -> None:
        for tool, file_name in (("claude", "settings.json"), ("codex", "config.toml")):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                local_file = destination / file_name
                _ = local_file.write_text("adopted settings")
                local_folder = destination / "skills"
                local_folder.mkdir()
                _ = (local_folder / "local-skill").write_text("adopted skill")
                file_inode = local_file.stat().st_ino
                folder_inode = local_folder.stat().st_ino
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    self.assert_shared_launch_ready(tool)
                self.assertTrue(local_file.is_symlink())
                self.assertTrue(local_folder.is_symlink())
                self.assertEqual((shared / file_name).stat().st_ino, file_inode)
                self.assertEqual((shared / "skills").stat().st_ino, folder_inode)
                self.assertEqual((shared / file_name).read_text(), "adopted settings")
                self.assertEqual((shared / "skills/local-skill").read_text(), "adopted skill")
                self.assertEqual(output.getvalue(), "")
                lines = errors.getvalue().splitlines()
                self.assertEqual(len(lines), 2)
                for name in (file_name, "skills"):
                    self.assertTrue(any(str(destination / name) in line and str(shared / name) in line
                                        for line in lines), lines)

    def test_launch_silently_replaces_an_empty_local_folder_with_the_shared_link(self) -> None:
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                (shared / "skills").mkdir()
                _ = (shared / "skills/kept").write_text("shared skill")
                (destination / "skills").mkdir()
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    self.assert_shared_launch_ready(tool)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(errors.getvalue(), "")
                self.assertTrue((destination / "skills").is_symlink())
                self.assertEqual((destination / "skills").resolve(), shared / "skills")
                self.assertEqual((shared / "skills/kept").read_text(), "shared skill")

    def test_launch_merges_disjoint_entries_preserving_inodes_and_reports_only_on_stderr(self) -> None:
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                target = shared / "skills"
                target.mkdir()
                _ = (target / "shared-skill").write_text("shared")
                local = destination / "skills"
                local.mkdir()
                (local / "nested").mkdir()
                _ = (local / "nested/kept").write_text("nested local")
                _ = (local / "local-skill").write_text("local")
                original = {name: (local / name).stat().st_ino for name in ("nested", "local-skill")}
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    self.assert_shared_launch_ready(tool)
                self.assertTrue(local.is_symlink())
                self.assertEqual(local.resolve(), target)
                self.assertEqual({path.name for path in target.iterdir()}, {"shared-skill", "nested", "local-skill"})
                self.assertEqual((target / "shared-skill").read_text(), "shared")
                self.assertEqual((target / "nested/kept").read_text(), "nested local")
                for name, inode in original.items():
                    self.assertEqual((target / name).stat().st_ino, inode)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertIn("merged", errors.getvalue().lower())
                self.assertIn(str(local), errors.getvalue())
                self.assertIn(str(target), errors.getvalue())

    def test_launch_keeps_both_folders_and_all_entries_when_a_merge_has_name_clashes(self) -> None:
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                target = shared / "skills"
                local = destination / "skills"
                target.mkdir()
                local.mkdir()
                for name in ("collision-a", "collision-b"):
                    _ = (target / name).write_text("shared " + name)
                    _ = (local / name).write_text("local " + name)
                _ = (local / "movable").write_text("must stay local too")
                before = {path: (path.stat().st_ino, path.read_text())
                          for folder in (local, target) for path in folder.iterdir()}
                with redirect_stderr(io.StringIO()) as errors:
                    if tool == "claude":
                        self.assertIsInstance(accounts.prepared_account("claude3", resume=True), accounts.PreparedAccount)
                    else:
                        self.assertEqual(accounts.check_codex_target("codex3", shared).home, destination)
                diagnostic = errors.getvalue()
                self.assertIn("collision-a", diagnostic)
                self.assertIn("collision-b", diagnostic)
                self.assertIn(str(local), diagnostic)
                self.assertIn(str(target), diagnostic)
                self.assertRegex(diagnostic.lower(), r"move|merge|resolve")
                self.assertNotIn("is a real file", diagnostic)
                self.assertFalse(local.is_symlink())
                after = {path: (path.stat().st_ino, path.read_text())
                         for folder in (local, target) for path in folder.iterdir()}
                self.assertEqual(after, before)

    def test_launch_reports_a_file_conflict_and_keeps_both_files(self) -> None:
        for tool, name in (("claude", "settings.json"), ("codex", "config.toml")):
            with self.subTest(tool=tool):
                destination, shared = self.shared_repair_fixture(tool)
                _ = (shared / name).write_text("shared settings")
                _ = (destination / name).write_text("local settings")
                with redirect_stderr(io.StringIO()) as errors:
                    if tool == "claude":
                        self.assertIsInstance(accounts.prepared_account("claude3", resume=True), accounts.PreparedAccount)
                    else:
                        self.assertEqual(accounts.check_codex_target("codex3", shared).home, destination)
                reason = errors.getvalue()
                self.assertIn("anomaly:", reason)
                self.assertIn(f"{destination / name} is a real file;", reason)
                self.assertEqual((shared / name).read_text(), "shared settings")
                self.assertEqual((destination / name).read_text(), "local settings")
                self.assertFalse((destination / name).is_symlink())

    def test_setup_creates_missing_required_shared_targets_before_linking(self) -> None:
        self.write_main_config()
        for name in accounts.ALWAYS_LINKED:
            self.assertFalse((self.main_dir / name).exists())
        self.assertEqual(accounts.setup("claude3"), [])
        for name in accounts.ALWAYS_LINKED:
            target = self.main_dir / name
            linked = accounts.account_dir("claude3") / name
            self.assertTrue(target.is_dir())
            self.assertTrue(linked.is_symlink())
            self.assertTrue(linked.is_dir())
            self.assertEqual(linked.resolve(), target)
        readiness = accounts.account_directory_readiness("claude3")
        self.assertIsInstance(readiness, accounts.AccountDirectoryLoggedOut)
        self.assertFalse(any("broken" in problem for problem in readiness.problems))

    def test_setup_removes_an_obsolete_expected_shared_link_and_restores_readiness(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        source = self.main_dir / "settings.json"
        _ = source.write_text("{}", encoding="utf-8")
        self.login_directory("claude3", "unit@example.invalid")
        source.unlink()
        linked = accounts.account_dir("claude3") / "settings.json"
        self.assertTrue(linked.is_symlink())
        self.assertEqual(accounts.setup("claude3"), [])
        self.assertFalse(os.path.lexists(linked))
        self.assertFalse(source.exists())
        self.assertEqual(accounts.check("claude3"), [])
        self.assertIsInstance(accounts.account_directory_readiness("claude3"), accounts.AccountDirectoryReady)

    def test_missing_optional_sources_keep_wrong_links_but_adopt_real_entries_on_setup(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        destination = accounts.account_dir("claude3")
        outside = self.root / "outside-settings"
        _ = outside.write_text("outside", encoding="utf-8")
        linked = destination / "settings.json"
        linked.symlink_to(outside)
        local = destination / "CLAUDE.md"
        _ = local.write_text("private content", encoding="utf-8")
        self.assertEqual(accounts.check("claude3"), [
            f"accounts: {linked} points to {outside}, not {self.main_dir / 'settings.json'}",
            f"accounts: {local} is a real file; move it aside or merge it into ~/.claude",
        ])
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            _ = accounts.setup("claude3")
        self.assertEqual(os.readlink(linked), str(outside))
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside")
        self.assertEqual(local.read_text(encoding="utf-8"), "private content")
        self.assertTrue(local.is_symlink())
        self.assertEqual(local.resolve(), self.main_dir / "CLAUDE.md")
        self.assertEqual(output.getvalue(), "")
        self.assertIn(str(local), errors.getvalue())

    def test_setup_leaves_correct_link_and_existing_seed_untouched(self) -> None:
        self.write_main_config()
        source = self.main_dir / "settings.json"
        _ = source.write_text("{}", encoding="utf-8")
        account_dir = self.home / ".claude2"
        _ = account_dir.mkdir()
        link = account_dir / "settings.json"
        _ = link.symlink_to(source)
        original_inode = link.lstat().st_ino
        seed = account_dir / ".claude.json"
        _ = seed.write_text('{"keep": true}', encoding="utf-8")

        result, _, _ = self.run_cli("setup", "claude2")

        self.assertEqual(result, 0)
        self.assertEqual(link.lstat().st_ino, original_inode)
        self.assertEqual(seed.read_text(encoding="utf-8"), '{"keep": true}')

    def test_setup_rerun_finishes_an_interrupted_seed_without_copying_identity(self) -> None:
        class Killed(BaseException):
            pass

        _ = (self.home / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True,
            "oauthAccount": {"emailAddress": "fixture@example.invalid"},
            "projects": {"/fixture": {"hasTrustDialogAccepted": True, "lastSessionId": "private"}},
        }))
        expected = {"hasCompletedOnboarding": True,
                    "projects": {"/fixture": {"hasTrustDialogAccepted": True}}}
        destination = self.home / ".claude2" / ".claude.json"
        with patch("scripts.lib.atomic_file.os.fsync", side_effect=Killed):
            with self.assertRaises(Killed):
                _ = self.run_cli("setup", "claude2")
        dead_pid = 2**22 + 1  # above every system's process id ceiling
        abandoned = destination.with_name(f".{destination.name}.{dead_pid}.abandoned.tmp")
        _ = abandoned.write_text('{"hasCompletedOnboarding":')
        abandoned.chmod(0o600)
        self.assertTrue(abandoned.exists())

        code, _, error = self.run_cli("setup", "claude2")

        self.assertEqual((code, error), (0, ""))
        self.assertFalse(abandoned.exists())
        self.assertEqual(json.loads(destination.read_text()), expected)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual([path for path in destination.parent.iterdir()
                          if path.is_file() and not path.is_symlink()], [destination])
        _ = destination.write_bytes(b"")
        self.assertEqual(self.run_cli("setup", "claude2")[0], 0)
        self.assertEqual(json.loads(destination.read_text()), expected)
        original = '{"oauthAccount": {"emailAddress": "keep@example.invalid"}}'
        _ = destination.write_text(original)
        self.assertEqual(self.run_cli("setup", "claude2")[0], 0)
        self.assertEqual(destination.read_text(), original)
        _ = abandoned.write_text("{}")
        self.assertEqual(self.run_cli("setup", "claude2")[0], 0)
        self.assertFalse(abandoned.exists())
        self.assertEqual(destination.read_text(), original)

    def test_setup_refuses_each_linked_identity_entry_without_replacing_it(self) -> None:
        self.write_main_config()
        account_dir = self.home / ".claude2"
        _ = account_dir.mkdir()
        targets: dict[str, Path] = {}
        for name in accounts.IDENTITY_ENTRIES:
            target = self.root / f"target-{name.removeprefix('.')}"
            _ = target.write_text("identity", encoding="utf-8")
            _ = (account_dir / name).symlink_to(target)
            targets[name] = target

        result, _, stderr = self.run_cli("setup", "claude2")

        self.assertEqual(result, 1)
        for name, target in targets.items():
            path = account_dir / name
            if name != ".claude.json":
                self.assertIn(f"accounts: {path} is a link; identity stays in each account dir\n", stderr)
            self.assertTrue(path.is_symlink())
            self.assertEqual(os.readlink(path), str(target))

    def test_problem_helpers_return_empty_or_populated_lists(self) -> None:
        repair_link = cast(
            Callable[[Path, Path], list[str]],
            getattr(accounts, "_repair_link"),
        )
        seed_config = cast(
            Callable[[Path, accounts.TrustConfiguration], list[str]],
            getattr(accounts, "_seed_config"),
        )
        source = self.main_dir / "settings.json"
        _ = source.write_text("{}", encoding="utf-8")
        account_dir = self.home / ".claude2"
        _ = account_dir.mkdir()
        link = account_dir / "settings.json"

        self.assertEqual(repair_link(link, source), [])
        self.assertEqual(repair_link(link, source), [])
        self.write_main_config()
        self.assertEqual(seed_config(account_dir / ".claude.json", accounts.trust_configuration()), [])

    def test_setup_replaces_a_wrong_target_link(self) -> None:
        self.write_main_config()
        source = self.main_dir / "settings.json"
        _ = source.write_text("{}", encoding="utf-8")
        account_dir = self.home / ".claude2"
        _ = account_dir.mkdir()
        wrong = self.root / "wrong"
        _ = (account_dir / "settings.json").symlink_to(wrong)

        result, _, _ = self.run_cli("setup", "claude2")

        self.assertEqual(result, 0)
        self.assertEqual(os.readlink(account_dir / "settings.json"), str(source))

    def test_setup_refuses_a_real_file_but_repairs_an_empty_folder_and_finishes_the_rest(self) -> None:
        self.write_main_config()
        _ = (self.main_dir / "settings.json").write_text("{}", encoding="utf-8")
        _ = (self.main_dir / "commands").mkdir()
        account_dir = self.home / ".claude2"
        _ = account_dir.mkdir()
        _ = (account_dir / "settings.json").write_text("mine", encoding="utf-8")
        _ = (account_dir / "commands").mkdir()

        result, stdout, stderr = self.run_cli("setup", "claude2")

        self.assertEqual(result, 1)
        self.assertEqual(
            stdout,
            f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={shlex.quote(str(account_dir))} claude\n/login\n",
        )
        self.assertEqual(
            stderr,
            f"accounts: {account_dir}/settings.json is a real file; move it aside or merge it into ~/.claude\n",
        )
        self.assertTrue((account_dir / "commands").is_symlink())
        self.assertTrue((account_dir / "projects").is_symlink())
        self.assertTrue((account_dir / "sessions").is_symlink())
        self.assertTrue((account_dir / ".claude.json").is_file())

    def test_setup_and_check_refuse_an_account_directory_link_without_writes(
        self,
    ) -> None:
        self.write_main_config()
        target = self.root / "must stay untouched"
        _ = target.mkdir()
        marker = target / "marker"
        _ = marker.write_text("unchanged", encoding="utf-8")
        account_dir = self.home / ".claude2"
        _ = account_dir.symlink_to(target, target_is_directory=True)

        setup_result, _, setup_stderr = self.run_cli("setup", "claude2")
        with patch.object(account, "claude_account") as login_read:
            check_result, check_stdout, _ = self.run_cli("check", "claude2")

        problem = (
            f"accounts: {account_dir} is a link; "
            "an account dir must be a real directory\n"
        )
        self.assertEqual(setup_result, 0)
        self.assertEqual(setup_stderr, "")
        self.assertEqual(check_result, 1)
        self.assertEqual(check_stdout, problem)
        login_read.assert_not_called()
        self.assertTrue((target / ".claude.json").is_file())
        self.assertTrue(account_dir.is_symlink())
        self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")

    def test_setup_and_check_include_a_dangling_shared_entry(self) -> None:
        self.write_main_config()
        source = self.main_dir / "settings.json"
        _ = source.symlink_to(self.root / "missing-target")

        setup_result, _, setup_stderr = self.run_cli("setup", "claude2")

        account_dir = self.home / ".claude2"
        linked = account_dir / "settings.json"
        self.assertEqual(setup_result, 0)
        self.assertEqual(setup_stderr, "")
        self.assertTrue(linked.is_symlink())
        self.assertEqual(os.readlink(linked), str(source))
        self.write_note("claude2", "owner@example.invalid")
        self.write_identity("claude2", "owner@example.invalid")
        problems = accounts.check("claude2")
        self.assertIn(f"accounts: {linked} is broken", problems)

    def test_invalid_label_is_refused_without_creating_a_directory(self) -> None:
        before = set(self.home.iterdir())
        for command in ("setup", "check"):
            with self.subTest(command=command):
                result, stdout, stderr = self.run_cli(command, "claude0")
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                expected = ("accounts: claude0 is not a claudeN label\n" if command == "setup" else
                            "accounts: 'claude0' is not a numbered claude account; use claudeN\n")
                self.assertEqual(stderr, expected)
                self.assertEqual(set(self.home.iterdir()), before)

    def test_check_is_silent_for_a_complete_logged_in_account(self) -> None:
        account_dir = self.home / ".claude2"
        self.correct_links(account_dir)
        self.write_identity("claude2", "owner@example.invalid")
        self.write_note("claude2", "owner@example.invalid")
        result, stdout, stderr = self.run_cli("check", "claude2")

        self.assertEqual((result, stdout, stderr), (0, "", ""))

    def test_check_reports_missing_directory_without_reading_login(self) -> None:
        with patch.object(account, "claude_account") as login_read:
            result, stdout, stderr = self.run_cli("check", "claude2")

        self.assertEqual(result, 1)
        self.assertEqual(stdout, f"accounts: {self.home / '.claude2'} is missing\n")
        self.assertEqual(stderr, "")
        login_read.assert_not_called()

    def test_check_reports_every_link_problem_and_not_logged_in(self) -> None:
        account_dir = self.home / ".claude2"
        self.correct_links(account_dir)
        self.write_note("claude2", "owner@example.invalid")
        _ = (account_dir / "settings.json").unlink()
        _ = (account_dir / "CLAUDE.md").unlink()
        _ = (account_dir / "CLAUDE.md").symlink_to(self.root / "wrong")
        _ = (account_dir / "keybindings.json").unlink()
        _ = (account_dir / "keybindings.json").write_text("real", encoding="utf-8")

        with patch.object(account, "claude_account", return_value=None):
            result, stdout, stderr = self.run_cli("check", "claude2")

        self.assertEqual(result, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(
            stdout,
            "".join(
                (
                    f"accounts: {account_dir / 'settings.json'} is missing\n",
                    f"accounts: {account_dir / 'CLAUDE.md'} points to {self.root / 'wrong'}, not {self.main_dir / 'CLAUDE.md'}\n",
                    f"accounts: {account_dir / 'keybindings.json'} is a real file; move it aside or merge it into ~/.claude\n",
                    f"accounts: {account_dir} is not logged in\n",
                )
            ),
        )

    def test_check_rejects_a_linked_identity_without_reading_its_login(self) -> None:
        account_dir = self.home / ".claude2"
        self.correct_links(account_dir)
        self.write_note("claude2", "owner@example.invalid")
        _ = (account_dir / ".claude.json").symlink_to(self.home / ".claude.json")

        with patch.object(account, "claude_account") as login_read:
            result, stdout, stderr = self.run_cli("check", "claude2")

        self.assertEqual(result, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(
            stdout,
            f"accounts: {account_dir / '.claude.json'} is a link; "
            + "identity stays in each account dir\n",
        )
        login_read.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_describes_accounts_without_creating_any(self) -> None:
        with patch.object(sys, "platform", "linux"):
            self.assert_status_describes_accounts_without_creating_any()

    def assert_status_describes_accounts_without_creating_any(self) -> None:
        _ = (self.main_dir / "README.md").write_text("repo entry", encoding="utf-8")
        self.write_main_config()
        before = set(self.home.iterdir())
        login = self.logged_in()

        with (
            patch.object(account, "claude_account", return_value=login),
            patch.object(account, "label_for", return_value="claude2"),
        ):
            result, stdout, stderr = self.run_cli("status")

        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertNotRegex(stdout, r"\| ~/\.claude +\|")
        self.assertNotIn("unit directors", stdout)
        self.assertNotIn("unclassified entries", stdout)
        self.assertNotIn("mcpServers differ", stdout)
        self.assertNotIn(" where ~/.claude does not: ", stdout)
        self.assertEqual(set(self.home.iterdir()), before)
        self.assertFalse(any(self.home.glob(".claude[0-9]*")))

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_reports_an_account_directory_link_without_inspecting_it(
        self,
    ) -> None:
        target = self.root / "linked-account-target"
        _ = target.mkdir()
        account_dir = self.home / ".claude2"
        _ = account_dir.symlink_to(target, target_is_directory=True)

        with patch.object(
            account, "claude_account", return_value=self.logged_in()
        ) as login_read:
            result, stdout, stderr = self.run_cli("status")

        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertIn(
            f"claude2: cannot use {account_dir}; {account_dir} is a link; use a real private directory; run accounts.py setup claude2",
            stdout,
        )
        self.assertRegex(stdout, r"\| ~/\.claude2 +\| claude2 +\|")
        self.assertNotIn("mcpServers differ", stdout)
        self.assertNotIn(" where ~/.claude does not: ", stdout)
        self.assertIn(call(account_dir), login_read.call_args_list)

    def assert_mcp_status_streams(self, *, tty: bool, helper_note: bool) -> None:
        _ = agent_accounts.claude_config_file(self.main_dir).write_text(json.dumps({"mcpServers": {"brp": {}}}))
        directory = self.home / ".claude2"
        self.correct_links(directory)
        self.write_note("claude2", "owner@notexample.com")
        identity = directory / ".claude.json"
        _ = identity.write_text(json.dumps({"oauthAccount": {"emailAddress": "owner@notexample.com"},
                                          "mcpServers": {"account-only": {}}}))
        names = cast(Callable[[Path, Path], accounts.ReadMcpConfiguration | accounts.UnreadableMcpConfiguration],
                     getattr(accounts, "_mcp_server_names"))
        note = "~/.claude2: mcpServers: - brp"

        def read_names(path: Path, project: Path) -> accounts.ReadMcpConfiguration | accounts.UnreadableMcpConfiguration:
            result = names(path, project)
            # A nested reader can emit an advisory, as older MCP readers did.
            if helper_note and path == identity:
                print(note, file=sys.stderr)
            return result

        expected = (
            "claude2 turns brp off in 1 project where ~/.claude does not: "
            + "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp",
            "claude2 turns account-only on in 1 project where ~/.claude does not: "
            + "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 account-only",
        )
        for arguments in ((), ("status", "--json"), ("status", "--stored"), ("status", "--stored", "--json")):
            with self.subTest(arguments=arguments, tty=tty, helper_note=helper_note):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (redirect_stdout(stdout), redirect_stderr(stderr),
                      patch.object(stderr, "isatty", return_value=tty),
                      patch.object(accounts, "_mcp_server_names", side_effect=read_names),
                      patch.object(subprocess, "run", side_effect=AssertionError("no real process")),
                      patch.object(subprocess, "Popen", side_effect=AssertionError("no real process"))):
                    result = accounts.main(list(arguments))
                self.assertEqual(result, 0)
                self.assertEqual(stderr.getvalue(), note + "\n" if tty and helper_note else "")
                if "--json" in arguments:
                    document = cast(dict[str, object], json.loads(stdout.getvalue()))
                    for line in expected:
                        self.assertIn(line, cast(list[str], document["problems"]))
                else:
                    for line in expected:
                        self.assertIn(line, stdout.getvalue().splitlines())

    def test_piped_status_keeps_mcp_problem_in_table_and_json(self) -> None:
        self.assert_mcp_status_streams(tty=False, helper_note=False)

    def test_piped_status_suppresses_nested_account_notes(self) -> None:
        self.assert_mcp_status_streams(tty=False, helper_note=True)

    def test_terminal_status_keeps_nested_account_notes(self) -> None:
        self.assert_mcp_status_streams(tty=True, helper_note=True)

    def test_cached_role_map_problem_keeps_time_and_actual_fetch_failure(self) -> None:
        cache = role_map.role_map_cache_file()
        cache.parent.mkdir(parents=True, exist_ok=True)
        _ = cache.write_text(json.dumps({"at": "2026-10-16T15:24:00+00:00", "map": {
            "groups": {}, "workers": "codex1"}}))
        for failure in (OSError("fixture transport failed"), role_map.RemoteCommandRefused("fixture refused"),
                        ValueError("fixture bad answer")):
            for flags in ((), ("--json",)):
                with (self.subTest(failure=type(failure).__name__, flags=flags),
                      patch.object(role_map, "is_role_map_host", return_value=False),
                      patch.object(role_map, "ssh_role_map", side_effect=failure) as fetch):
                    code, output, error = self.run_cli("status", *flags)
                self.assertEqual((code, error), (0, ""))
                fetch.assert_called_once_with(("role-map-read",))
                lines = (cast(list[str], json.loads(output)["problems"]) if flags else output.splitlines())
                problems = [line for line in lines if line.startswith("role map: using saved assignments;")]
                self.assertEqual(len(problems), 1)
                self.assertIn("2026-10-16", problems[0])
                self.assertIn(str(failure), problems[0])
                self.assertIn("restore access to natedev", problems[0])

    def test_stored_role_map_with_cached_assignments_lists_no_problem(self) -> None:
        cache = role_map.role_map_cache_file()
        cache.parent.mkdir(parents=True, exist_ok=True)
        _ = cache.write_text(json.dumps({"at": "2026-10-16T15:24:00+00:00", "map": {
            "groups": {}, "workers": "codex1"}}))
        for flags in ((), ("--json",)):
            with (self.subTest(flags=flags), patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=AssertionError("stored status reached ssh")) as fetch):
                code, output, error = self.run_cli("status", "--stored", *flags)
            self.assertEqual((code, error), (0, ""))
            lines = (cast(list[str], json.loads(output)["problems"]) if flags else output.splitlines())
            problems = [line for line in lines if line.startswith("role map: using saved assignments;")]
            self.assertEqual(problems, [])
            fetch.assert_not_called()

    def test_piped_status_replays_held_warning_before_the_final_error(self) -> None:
        def failed_read(*_args: object, **_kwargs: object) -> accounts.StatusReading:
            print("fixture warning before failure", file=sys.stderr)
            raise accounts.AccountsError("accounts: fixture read failed")
        with patch.object(accounts, "_read_status", side_effect=failed_read):
            code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("fixture warning before failure", error)
        self.assertIn("fixture read failed", error)
        self.assertLess(error.index("fixture warning"), error.index("fixture read failed"))

    def test_piped_status_keeps_cache_warning_when_a_later_read_fails(self) -> None:
        cache = role_map.role_map_cache_file()
        cache.parent.mkdir(parents=True, exist_ok=True)
        _ = cache.write_text(json.dumps({"at": "2026-10-16T15:24:00+00:00", "map": {
            "groups": {}, "workers": "codex1"}}))
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture offline")),
              patch.object(accounts, "group_accounts", side_effect=accounts.AccountsError("accounts: fixture later failure"))):
            code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("2026-10-16", error)
        self.assertIn("fixture offline", error)
        self.assertIn("fixture later failure", error)

    def test_piped_status_keeps_read_diagnostics_when_rendering_fails(self) -> None:
        cache = role_map.role_map_cache_file()
        cache.parent.mkdir(parents=True, exist_ok=True)
        _ = cache.write_text(json.dumps({"at": "2026-10-16T15:24:00+00:00", "map": {
            "groups": {}, "workers": "codex1"}}))
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture offline")),
              patch.object(accounts, "render_status_json", side_effect=accounts.AccountsError("accounts: fixture render failed"))):
            code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("2026-10-16", error)
        self.assertIn("fixture offline", error)
        self.assertIn("fixture render failed", error)

    def test_piped_status_replays_render_warning_when_rendering_fails(self) -> None:
        def render(_reading: accounts.StatusReading, *, account_config: conf.ConfigRead) -> str:
            del account_config
            print("fixture render warning", file=sys.stderr)
            raise accounts.AccountsError("accounts: fixture render failed")
        with patch.object(accounts, "render_status_json", side_effect=render):
            code, output, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("fixture render warning", error)
        self.assertIn("fixture render failed", error)

    def test_piped_status_keeps_an_unrepresented_helper_warning(self) -> None:
        original = accounts.account_statuses
        retain_raw = accounts.StatusDiagnostics.retain_raw
        repeated = tuple(f"anomaly: session-{index}: herdr pane list: server_not_running" for index in range(23))
        cases = (
            (("usage store: could not claim the read; read without a hold",),
             ("accounts: read warning; usage store: could not claim the read; read without a hold",)),
            (repeated + (repeated[0],),
             ("accounts: read warning; herdr pane list: server_not_running (23 sessions)",)),
            ((repeated[0], "anomaly: session-other: herdr pane list: server_not_running",
              "anomaly: session-0: herdr pane list: permission denied",
              "anomaly: session-other: herdr pane list: permission denied"),
             ("accounts: read warning; herdr pane list: server_not_running (2 sessions)",
              "accounts: read warning; herdr pane list: permission denied (2 sessions)")),
            ((repeated[0],),
             ("accounts: read warning; anomaly: session-0: herdr pane list: server_not_running",)),
            (("anomaly: /tmp/claude/run-a: this run has no owner because progress_history_state.json names no staff row",
              "anomaly: /tmp/claude/run-b: this run has no owner because progress_history_state.json names no staff row"),
             ("accounts: read warning; anomaly: /tmp/claude/run-a: this run has no owner because progress_history_state.json names no staff row",
              "accounts: read warning; anomaly: /tmp/claude/run-b: this run has no owner because progress_history_state.json names no staff row")),
            (("anomaly: shared server unavailable", "anomaly: another server unavailable"),
             ("accounts: read warning; anomaly: shared server unavailable",
              "accounts: read warning; anomaly: another server unavailable")),
        )
        for warnings, expected in cases:
            for flags in ((), ("--json",)):
                with self.subTest(warnings=warnings, flags=flags):
                    raw: list[str] = []
                    def inspect() -> list[accounts.AccountStatus]:
                        for warning in warnings:
                            print(warning, file=sys.stderr)
                        return original()
                    def retain(diagnostics: accounts.StatusDiagnostics, text: str, *, delivered: bool) -> None:
                        retain_raw(diagnostics, text, delivered=delivered)
                        raw.extend(diagnostics.raw)
                    with (patch.object(accounts, "account_statuses", side_effect=inspect),
                          patch.object(accounts.StatusDiagnostics, "retain_raw", new=retain)):
                        code, output, error = self.run_cli("status", "--stored", *flags)
                    self.assertEqual((code, error), (0, ""))
                    lines = cast(list[str], json.loads(output)["problems"]) if flags else output.splitlines()
                    self.assertEqual(tuple(line for line in lines if line.startswith("accounts: read warning;")), expected)
                    self.assertEqual(tuple(raw), warnings)

    def test_piped_status_preserves_unknown_reader_and_renderer_warnings(self) -> None:
        original = accounts.render_status_json
        def render(reading: accounts.StatusReading, *, account_config: conf.ConfigRead) -> str:
            print("fixture renderer warning", file=sys.stderr)
            return original(reading, account_config=account_config)
        with patch.object(accounts, "render_status_json", side_effect=render):
            code, output, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual(code, 0)
        self.assertIn("fixture renderer warning", error)
        self.assertIsInstance(cast(object, json.loads(output)), dict)

    def test_usage_store_warnings_stay_beside_good_readings(self) -> None:
        def response(_request: object, **_options: object) -> io.BytesIO:
            return io.BytesIO(b'{"seven_day":{"utilization":25,"resets_at":"2099-10-25T12:00:00Z"}}')

        self.login_directory("claude2", "owner@notexample.com")
        for failure in ("claim", "finish", "final", "recovered"):
            for flags in ((), ("--json",)):
                with self.subTest(failure=failure, flags=flags):
                    usage_store.store_file().unlink(missing_ok=True)
                    error = OSError("fixture store denied")
                    with (patch.object(agent_accounts, "claude_live", new=self.read_claude_live),
                          patch.object(agent_accounts, "command_json", return_value={"loggedIn": True,
                              "email": "owner@notexample.com", "authMethod": "claude.ai"}),
                          patch.object(agent_accounts, "claude_credentials", return_value={
                              "claudeAiOauth": {"accessToken": "fixture"}}),
                          patch.object(urllib.request, "urlopen", side_effect=response),
                          patch.object(usage_store, "claim_read", side_effect=error) if failure == "claim" else
                              patch.object(usage_store, "finish_read", side_effect=error) if failure in ("finish", "recovered") else
                              patch.object(usage_store, "save", side_effect=error),
                          patch.object(usage_store, "save", side_effect=error) if failure == "finish" else
                              patch.object(sys, "dont_write_bytecode", True)):
                        code, output, stderr = self.run_cli("status", *flags)
                    self.assertEqual((code, stderr), (0, ""))
                    if flags:
                        document = cast(accounts.StatusDocument, json.loads(output))
                        lines = document["problems"]
                        self.assertTrue(any(row["weekly_left_percent"] == 75 for row in document["accounts"]))
                    else:
                        lines = output.splitlines()
                        self.assertIn("75%", output)
                    warnings = [line for line in lines if "usage store" in line]
                    if failure == "recovered":
                        self.assertEqual(warnings, [])
                    else:
                        self.assertTrue(warnings)
                        self.assertTrue(any("fixture store denied" in line for line in warnings))
                        self.assertTrue(any("without a hold" in line if failure == "claim" else "not saved" in line
                                            for line in warnings))

    def test_observed_warnings_survive_later_reads_and_render_failures(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        for diagnostic in ("cached map", "stored map", "claim", "save", "final save", "recovered save"):
            for later in ("read", "render"):
                for flags in ((), ("--json",)):
                    with self.subTest(diagnostic=diagnostic, later=later, flags=flags):
                        usage_store.store_file().unlink(missing_ok=True)
                        cache = role_map.role_map_cache_file()
                        cache.parent.mkdir(parents=True, exist_ok=True)
                        _ = cache.write_text(json.dumps({"at": "2026-10-16T15:24:00+00:00", "map": {
                            "groups": {}, "workers": "codex1"}}))
                        warning = (agent_accounts.UsageClaimFailed("fixture claim denied") if diagnostic == "claim"
                                   else agent_accounts.UsageSaveFailed("fixture per-read denied"))
                        report = agent_accounts.Report("Claude", email="fixture@notexample.com",
                            quotas=[agent_accounts.Quota("Weekly", 25, datetime(2099, 1, 1, tzinfo=timezone.utc))],
                            usage_read_outcome=agent_accounts.UsageReadOutcome.OK,
                            store_warnings=(warning,) if diagnostic in ("claim", "save", "recovered save") else ())
                        def live(_directory: Path) -> agent_accounts.Report:
                            if report.store_warnings:
                                print(agent_accounts.usage_store_warning_line(warning), file=sys.stderr)
                            print("fixture unmatched warning", file=sys.stderr)
                            return report
                        renderer = "render_status_json" if flags else "render_status_table"
                        failure = accounts.AccountsError("accounts: fixture later failure")
                        with (patch.object(agent_accounts, "claude_live", side_effect=live),
                              patch.object(role_map, "is_role_map_host", return_value=False) if diagnostic.endswith("map") else
                                  patch.object(role_map, "is_role_map_host", return_value=True),
                              patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture offline")),
                              patch.object(usage_store, "save", side_effect=PermissionError("fixture final denied"))
                                  if diagnostic in ("save", "final save") else patch.object(sys, "dont_write_bytecode", True),
                              patch.object(accounts, "_status_row", side_effect=failure) if later == "read" and str(diagnostic) == "stored map" else
                              patch.object(accounts, "group_accounts", side_effect=failure) if later == "read" else
                                  patch.object(accounts, renderer, side_effect=failure)):
                            code, output, error = self.run_cli("status", *(('--stored',) if str(diagnostic) == "stored map" else ()), *flags)
                        self.assertEqual((code, output), (1, ""))
                        self.assertTrue(error.rstrip().endswith("fixture later failure; check the account folders and role map"))
                        if diagnostic.endswith("map"):
                            if diagnostic == "stored map":
                                self.assertNotIn("role map: using saved assignments;", error)
                            else:
                                expected_map = ("role map: using saved assignments; map saved at 2026-10-16 08:24 PDT; "
                                    + "natedev fetch failed: fixture offline; restore access to natedev; run accounts.py status again")
                                self.assertIn(expected_map, error.splitlines())
                        else:
                            self.assertIn("fixture unmatched warning", error)
                            if diagnostic == "recovered save":
                                self.assertNotIn("not saved", error)
                                self.assertNotIn("fixture per-read denied", error)
                            else:
                                reason = ("fixture claim denied" if diagnostic == "claim" else
                                          "fixture per-read denied; fixture final denied" if diagnostic == "save" else
                                          "fixture final denied")
                                wrong = "usage store read continued without a hold" if diagnostic == "claim" else "usage store reading not saved"
                                self.assertRegex(error, "claude2: " + wrong + "; " + reason
                                    + r"; read at \d{4}-\d{2}-\d{2} \d{2}:\d{2} [A-Z]+; check the usage store file and its permissions; run accounts.py status again")
                                self.assertEqual(error.count("claude2: usage store"), 1)

    def test_terminal_warning_does_not_hide_a_different_final_save_failure(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        warning = agent_accounts.UsageSaveFailed("fixture per-read denied")
        report = agent_accounts.Report("Claude", email="fixture@notexample.com",
            usage_read_outcome=agent_accounts.UsageReadOutcome.OK, store_warnings=(warning,))
        def live(_directory: Path) -> agent_accounts.Report:
            print(agent_accounts.usage_store_warning_line(warning), file=sys.stderr)
            return report
        for tty in (False, True):
            for later in ("merge", "render"):
                for flags in ((), ("--json",)):
                    output, error = io.StringIO(), io.StringIO()
                    with (self.subTest(tty=tty, later=later, flags=flags), redirect_stdout(output), redirect_stderr(error),
                          patch.object(error, "isatty", return_value=tty),
                          patch.object(agent_accounts, "claude_live", side_effect=live),
                          patch.object(usage_store, "save", side_effect=PermissionError("fixture final denied")),
                          patch.object(usage_store, "merge", side_effect=accounts.AccountsError("accounts: fixture render failed"))
                              if later == "merge" else patch.object(accounts, "render_status_json" if flags else "render_status_table",
                                  side_effect=accounts.AccountsError("accounts: fixture render failed"))):
                        code = accounts.main(["status", *flags])
                    self.assertEqual((code, output.getvalue()), (1, ""))
                    self.assertEqual(error.getvalue().splitlines().count(agent_accounts.usage_store_warning_line(warning)), int(tty))
                    self.assertIn("fixture final denied; read at ", error.getvalue())
                    self.assertTrue(error.getvalue().splitlines()[-1].startswith("accounts: fixture render failed;"))

    def test_observed_role_problems_survive_the_next_role_inspection_failure(self) -> None:
        self.write_note("claude3", "fixture@notexample.com")
        path = checked_groups_file(role_map.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        for mapped in (False, True):
            _ = path.write_text(json.dumps({"units": "claude3"} if mapped else {}))
            expected = ("claude3: not set up; no folder holds this account; affected roles: units; run accounts.py setup claude3"
                        if mapped else "units: not configured; the role map selects no account; run accounts.py move units <claudeN>")
            original = accounts.group_label
            def selected(groups: accounts.GroupAccounts, group: accounts.ClaudeGroup) -> str | accounts.GroupNotConfigured:
                if group == "showrunners":
                    raise accounts.AccountsError("accounts: fixture next role failed")
                return original(groups, group)
            for flags in ((), ("--json",)):
                with self.subTest(mapped=mapped, flags=flags), patch.object(accounts, "group_label", side_effect=selected):
                    code, output, error = self.run_cli("status", "--stored", *flags)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(expected, [line.removeprefix("* ") for line in error.splitlines()])
                self.assertTrue(error.splitlines()[-1].startswith("accounts: fixture next role failed;"))

    def test_failed_status_keeps_test_signin_advice_filtered(self) -> None:
        self.login_directory("claude2", "fixture@example.invalid")
        note = Path(os.environ["AGENT_NOTES_DIR"]) / "claude2.md"
        _ = note.write_text("---\nname: fixture\n---\n")
        groups = checked_groups_file(role_map.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude2", "showrunners": "claude2"}))
        original = accounts.group_label

        def selected(groups: accounts.GroupAccounts, group: accounts.ClaudeGroup) -> str | accounts.GroupNotConfigured:
            if group == "showrunners":
                raise accounts.AccountsError("accounts: fixture later failure")
            return original(groups, group)

        for flags in ((), ("--json",)):
            with self.subTest(flags=flags), patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli("status", "--stored", *flags)
                self.assertEqual((code, error), (0, ""))
                expected = (cast(accounts.StatusDocument, json.loads(output))["problems"] if flags
                            else output.split("\n\n", 2)[2].strip().splitlines())
                self.assertEqual(len(expected), 2)
                self.assertTrue(any("test wrote" in line for line in expected))
                for later in ("read", "render"):
                    with (self.subTest(later=later),
                          patch.object(accounts, "group_label", side_effect=selected) if later == "read" else
                              patch.object(accounts, "render_status_json" if flags else "render_status_table",
                                  side_effect=accounts.AccountsError("accounts: fixture later failure"))):
                        code, output, error = self.run_cli("status", "--stored", *flags)
                    self.assertEqual((code, output), (1, ""))
                    self.assertCountEqual([line.removeprefix("* ") for line in error.splitlines()[:-1]], expected)
                    self.assertFalse(any(text in error for text in ("account note", "setup claude2")))
                    self.assertEqual(error.splitlines()[-1],
                        "accounts: fixture later failure; check the account folders and role map")

    def test_failure_replay_keeps_the_workers_warning_before_the_later_codex_home_problem(self) -> None:
        self.write_note("codex1", "fixture@example.invalid")
        expected = [
            "workers: not configured; the role map selects no account; run accounts.py set-role workers <codexN>",
            "* codex1: not set up; no folder holds this account; run accounts.py setup codex1",
            "units: not configured; the role map selects no account; run accounts.py move units <claudeN>",
            "showrunners: not configured; the role map selects no account; run accounts.py move showrunners <claudeN>",
            "accounts: fixture render failed; check the account folders and role map",
        ]
        for flags in ((), ("--json",)):
            with (self.subTest(flags=flags), patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(accounts, "render_status_json" if flags else "render_status_table",
                      side_effect=accounts.AccountsError("accounts: fixture render failed"))):
                code, output, error = self.run_cli("status", "--stored", *flags)
            self.assertEqual((code, output), (1, ""))
            self.assertEqual(error.splitlines(), expected)

    def write_mcp_configuration(self, directory: Path, servers: tuple[str, ...],
                                projects: dict[str, list[str]]) -> Path:
        """Write the effective-server cases beside this test's scratch identity."""
        configuration = McpConfigurationFixture(
            oauthAccount=McpFixtureIdentity(emailAddress="fixture@notexample.com"),
            mcpServers={name: {} for name in servers},
            projects={path: McpProjectFixture(disabledMcpServers=disabled)
                      for path, disabled in projects.items()},
        )
        path = agent_accounts.claude_config_file(directory)
        _ = path.write_text(json.dumps(configuration), encoding="utf-8")
        return path

    def assert_mcp_readout(self, expected: list[str]) -> None:
        """Both readout forms preserve every independent server and direction."""
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                code, output, error = self.run_cli("status", "--stored", *flags)
                self.assertEqual((code, error), (0, ""))
                lines = (cast(accounts.StatusDocument, json.loads(output))["problems"]
                         if flags else output.splitlines())
                self.assertFalse(any("mcpServers differ" in line for line in lines))
                self.assertCountEqual([line for line in lines if line.startswith("claude2 turns ")], expected)

    def test_mcp_readout_counts_three_disabled_projects_and_lists_them_without_writing(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        projects = [str(self.root / name) for name in ("project one", "project-two", "project-three")]
        baseline = self.write_mcp_configuration(self.main_dir, ("brp",), {path: [] for path in projects})
        config = self.write_mcp_configuration(self.home / ".claude2", ("brp",),
                                              {path: ["brp"] for path in projects})
        before = (baseline.read_bytes(), config.read_bytes())
        command = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp"
        self.assert_mcp_readout([f"claude2 turns brp off in 3 projects where ~/.claude does not: {command}"])
        # The lister remains read-only; the printed repair is covered separately.
        code, output, error = self.run_cli("mcp-projects", "claude2", "brp", "off")
        self.assertEqual((code, error), (0, ""))
        self.assertCountEqual(output.splitlines(), projects)
        self.assertEqual((baseline.read_bytes(), config.read_bytes()), before)

    def test_mcp_printed_command_accepts_a_server_name_starting_with_a_dash(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        project = str(self.root / "project with spaces")
        _ = self.write_mcp_configuration(self.main_dir, ("-brp",), {project: []})
        _ = self.write_mcp_configuration(self.home / ".claude2", ("-brp",), {project: ["-brp"]})
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        prefix = "claude2 turns -brp off in 1 project where ~/.claude does not: "
        lines = [line for line in output.splitlines() if line.startswith(prefix)]
        self.assertEqual(len(lines), 1)
        command = lines[0].removeprefix(prefix)
        self.assertEqual(self.run_cli(*shlex.split(command)[2:]), (0, "", ""))
        self.assertEqual(shlex.split(command)[2:], ["mcp-repair", "--", "claude2", "-brp"])
        self.assertEqual(self.run_cli("mcp-projects", "--", "claude2", "-brp", "off"), (0, "", ""))

    def test_matching_mcp_configuration_has_no_difference_line_or_project_output(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        projects = {str(self.root / "on"): [], str(self.root / "off"): ["brp"]}
        for directory in (self.main_dir, self.home / ".claude2"):
            _ = self.write_mcp_configuration(directory, ("brp",), projects)
        self.assert_mcp_readout([])
        for direction in ("off", "on"):
            self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", direction), (0, "", ""))

    def test_mcp_home_scope_ignores_the_numbered_folders_different_project(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        _ = self.write_mcp_configuration(self.main_dir, ("blender",), {str(self.main_dir): ["blender"]})
        _ = self.write_mcp_configuration(self.home / ".claude2", ("blender",), {
            str(self.main_dir): ["blender"], str(self.home / ".claude2"): [],
        })
        self.assert_mcp_readout([])

    def test_printed_mcp_repair_matches_both_directions_with_backup_and_mode(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        enabled, disabled, agreed = (str(self.root / name) for name in ("enabled", "disabled", "agreed"))
        baseline = self.write_mcp_configuration(self.main_dir, ("brp",), {
            str(self.main_dir): [], enabled: [], disabled: ["brp"], agreed: ["brp"],
        })
        config = self.write_mcp_configuration(self.home / ".claude2", ("brp", "keep"), {
            str(self.main_dir): ["brp"], enabled: ["brp"], disabled: [], agreed: ["brp"],
        })
        config.chmod(0o640)
        original, seed = config.read_bytes(), baseline.read_bytes()
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        lines = [line for line in output.splitlines() if line.startswith("claude2 turns brp ")]
        self.assertEqual(len(lines), 2)
        command = lines[0].split(": ", 1)[1]
        self.assertEqual(self.run_cli(*shlex.split(command)[2:]), (0, "", ""))
        for direction in ("off", "on"):
            self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", direction), (0, "", ""))
        backups = list(config.parent.glob(".claude.json.mcp-backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o640)
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(baseline.read_bytes(), seed)
        document = cast(McpConfigurationFixture, json.loads(config.read_text()))
        self.assertEqual(document["oauthAccount"]["emailAddress"], "fixture@notexample.com")
        self.assertIn("keep", document["mcpServers"])
        self.assertEqual(document["projects"][agreed]["disabledMcpServers"], ["brp"])
        repaired = config.read_bytes()
        self.assertEqual(self.run_cli(*shlex.split(command)[2:]), (0, "", ""))
        self.assertEqual(config.read_bytes(), repaired)
        self.assertEqual(list(config.parent.glob(".claude.json.mcp-backup-*")), backups)

    def test_failed_atomic_mcp_repair_keeps_the_original_and_its_backup(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        _ = self.write_mcp_configuration(self.main_dir, ("brp",), {})
        config = self.write_mcp_configuration(self.home / ".claude2", (), {})
        before = config.read_bytes()
        with patch.object(atomic_file, "write_text_atomic", side_effect=OSError("fixture publish failure")):
            code, output, error = self.run_cli("mcp-repair", "claude2", "brp")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("fixture publish failure", error)
        self.assertEqual(config.read_bytes(), before)
        backups = list(config.parent.glob(".claude.json.mcp-backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)

    def test_printed_mcp_repair_creates_a_missing_configuration_privately(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        project = str(self.root / "baseline-only")
        baseline = self.write_mcp_configuration(self.main_dir, ("brp",), {project: ["brp"]})
        seed = baseline.read_bytes()
        config = self.home / ".claude2/.claude.json"
        config.unlink()
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        line = next(line for line in output.splitlines() if line.startswith("claude2 turns brp off "))
        self.assertEqual(self.run_cli(*shlex.split(line.split(": ", 1)[1])[2:]), (0, "", ""))
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", "off"), (0, "", ""))
        self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", "on"), (0, "", ""))
        self.assertEqual(list(config.parent.glob(".claude.json.mcp-backup-*")), [])
        self.assertEqual(baseline.read_bytes(), seed)

    def test_missing_mcp_repair_preserves_a_configuration_created_during_publication(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        _ = self.write_mcp_configuration(self.main_dir, ("brp",), {})
        config = self.home / ".claude2/.claude.json"
        config.unlink()
        create = atomic_file.create_text_atomic

        def competing_create(path: Path, text: str) -> bool:
            _ = config.write_text('{"keep": true}\n')
            return create(path, text)

        with patch.object(atomic_file, "create_text_atomic", side_effect=competing_create):
            code, output, error = self.run_cli("mcp-repair", "claude2", "brp")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("changed during repair", error)
        self.assertEqual(config.read_text(), '{"keep": true}\n')

    def test_mcp_repair_refuses_a_linked_configuration_without_touching_its_target(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        _ = self.write_mcp_configuration(self.main_dir, ("brp",), {})
        config = self.home / ".claude2/.claude.json"
        target = self.root / "untouched.json"
        _ = config.rename(target)
        config.symlink_to(target)
        before = target.read_bytes()
        code, output, error = self.run_cli("mcp-repair", "claude2", "brp")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output, "")
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse(config.is_symlink())
        self.assertIn("brp", cast(dict[str, object], accounts.read_json_object(config)["mcpServers"]))
        backups = list(config.parent.glob(".claude.json.mcp-backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)

    def test_mcp_project_in_one_file_compares_against_the_other_global_servers(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        project = str(self.root / "one-file-only")
        for account_only, direction in ((True, "off"), (False, "on")):
            with self.subTest(account_only=account_only):
                _ = self.write_mcp_configuration(self.main_dir, ("brp",),
                                                  {} if account_only else {project: ["brp"]})
                _ = self.write_mcp_configuration(self.home / ".claude2", ("brp",),
                                                  {project: ["brp"]} if account_only else {})
                self.assert_mcp_readout([
                    f"claude2 turns brp {direction} in 1 project where ~/.claude does not: "
                    + f"~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp"])
                self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", direction),
                                 (0, project + "\n", ""))

    def test_mcp_project_command_includes_baseline_only_paths_and_the_home_scope(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        project = str(self.root / "baseline-only")
        _ = self.write_mcp_configuration(self.main_dir, ("brp",), {project: []})
        _ = self.write_mcp_configuration(self.home / ".claude2", (), {})
        self.assert_mcp_readout([
            "claude2 turns brp off in 2 projects where ~/.claude does not: "
            + "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp"])
        code, output, error = self.run_cli("mcp-projects", "claude2", "brp", "off")
        self.assertEqual((code, error), (0, ""))
        self.assertCountEqual(output.splitlines(), ["~", project])

    def test_mcp_project_disabled_in_both_files_is_not_reported(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        project = str(self.root / "both-off")
        for directory in (self.main_dir, self.home / ".claude2"):
            _ = self.write_mcp_configuration(directory, ("brp",), {project: ["brp"]})
        self.assert_mcp_readout([])
        self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", "off"), (0, "", ""))

    def test_mcp_readout_keeps_a_separate_line_for_each_server(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        project = str(self.root / "two-servers")
        _ = self.write_mcp_configuration(self.main_dir, ("brp", "docs"), {project: []})
        _ = self.write_mcp_configuration(self.home / ".claude2", ("brp", "docs"), {project: ["brp", "docs"]})
        self.assert_mcp_readout([
            f"claude2 turns {server} off in 1 project where ~/.claude does not: "
            + f"~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 {server}"
            for server in ("brp", "docs")])
        for server in ("brp", "docs"):
            self.assertEqual(self.run_cli("mcp-projects", "claude2", server, "off"), (0, project + "\n", ""))

    def test_mcp_readout_keeps_opposite_directions_for_the_same_server(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        turned_on, turned_off = (str(self.root / name) for name in ("turned-on", "turned-off"))
        _ = self.write_mcp_configuration(self.main_dir, ("brp",), {turned_on: ["brp"], turned_off: []})
        _ = self.write_mcp_configuration(self.home / ".claude2", ("brp",), {turned_on: [], turned_off: ["brp"]})
        self.assert_mcp_readout([
            f"claude2 turns brp {direction} in 1 project where ~/.claude does not: "
            + f"~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp"
            for direction in ("off", "on")])
        for direction, project in (("off", turned_off), ("on", turned_on)):
            self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", direction), (0, project + "\n", ""))

    def test_default_mcp_configuration_and_unreadable_baseline_are_reported(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        config = self.home / ".claude2/.claude.json"
        _ = config.write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@notexample.com"},
                                        "mcpServers": {"account-only": {}}}))
        baseline = agent_accounts.claude_config_file(self.main_dir)
        self.assertFalse((self.main_dir / ".claude.json").exists())
        for readable in (True, False):
            _ = baseline.write_text(json.dumps({"mcpServers": {"brp": {}}}) if readable else "{")
            for flags in ((), ("--json",)):
                with self.subTest(readable=readable, flags=flags):
                    code, output, error = self.run_cli("status", "--stored", *flags)
                    self.assertEqual((code, error), (0, ""))
                    lines = (cast(accounts.StatusDocument, json.loads(output))["problems"] if flags else output.splitlines())
                    if readable:
                        self.assertIn("claude2 turns brp off in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp", lines)
                        self.assertIn("claude2 turns account-only on in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 account-only", lines)
                    else:
                        self.assertTrue(any("MCP configuration" in line and "~/.claude.json" in line
                                            and "Expecting property name" in line for line in lines))
                        self.assertNotIn("mcpServers differ", output)
                        self.assertNotIn("claude2 turns ", output)
                        status = next(item for item in accounts.account_statuses() if item.label == "claude2")
                        self.assertEqual(tuple(problem.path for problem in status.mcp_baseline_problems), (baseline,))

    def test_mcp_comparison_uses_the_same_home_project_scope(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        baseline = agent_accounts.claude_config_file(self.main_dir)
        config = self.home / ".claude2/.claude.json"
        _ = baseline.write_text(json.dumps({"mcpServers": {"brp": {}}, "projects": {
            str(self.main_dir): {"mcpServers": {"brp": {}}, "disabledMcpServers": ["brp"]}}}))
        for enabled in (False, True):
            _ = config.write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@notexample.com"},
                "projects": {str(self.main_dir): {"mcpServers": {"brp": {}} if enabled else {}}}}))
            for flags in ((), ("--json",)):
                with self.subTest(enabled=enabled, flags=flags):
                    code, output, error = self.run_cli("status", "--stored", *flags)
                    self.assertEqual((code, error), (0, ""))
                    lines = (cast(accounts.StatusDocument, json.loads(output))["problems"] if flags else output.splitlines())
                    if enabled:
                        self.assertIn("claude2 turns brp on in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp", lines)
                        self.assertEqual(self.run_cli("mcp-projects", "claude2", "brp", "on"), (0, "~\n", ""))
                    else:
                        self.assertFalse(any("mcpServers differ" in line for line in lines))
                        self.assertFalse(any(line.startswith("claude2 turns ") for line in lines))

    def test_mcp_comparison_includes_a_session_project_outside_the_home(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        project = self.root / "session-project"
        project.mkdir()
        _ = agent_accounts.claude_config_file(self.main_dir).write_text(json.dumps({
            "projects": {str(project): {"mcpServers": {"brp": {}}}}}))
        identity = self.home / ".claude2/.claude.json"
        for matching in (False, True):
            _ = identity.write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@notexample.com"},
                "projects": {str(project): {"mcpServers": {"brp": {}} if matching else {}}}}))
            for flags in ((), ("--json",)):
                with self.subTest(matching=matching, flags=flags):
                    code, output, error = self.run_cli("status", "--stored", *flags)
                    self.assertEqual((code, error), (0, ""))
                    lines = (cast(accounts.StatusDocument, json.loads(output))["problems"] if flags else output.splitlines())
                    if matching:
                        self.assertFalse(any("mcpServers differ" in line for line in lines))
                        self.assertFalse(any(line.startswith("claude2 turns ") for line in lines))
                    else:
                        self.assertIn("claude2 turns brp off in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp", lines)

    def test_selected_roles_name_the_missing_account_cause_once(self) -> None:
        for label in ("claude2", "claude3"):
            self.write_note(label, "fixture@notexample.com")
        path = checked_groups_file(role_map.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        for different in (False, True):
            _ = path.write_text(json.dumps({"units": "claude2", "showrunners": "claude3" if different else "claude2"}))
            for flags in ((), ("--json",)):
                with self.subTest(different=different, flags=flags):
                    code, output, error = self.run_cli("status", "--stored", *flags)
                    self.assertEqual((code, error), (0, ""))
                    lines = (cast(accounts.StatusDocument, json.loads(output))["problems"] if flags
                             else output.split("\n\n", 2)[2].strip().splitlines())
                    expected = ["workers: not configured; the role map selects no account; run accounts.py set-role workers <codexN>"]
                    for label in ("claude2", "claude3"):
                        roles = "units" if label == "claude2" and different else "showrunners" if different else "units, showrunners" if label == "claude2" else ""
                        expected.append(("" if flags else "* ") + f"{label}: not set up; no folder holds this account; "
                            + (f"affected roles: {roles}; " if roles else "") + f"run accounts.py setup {label}")
                    self.assertCountEqual(lines, expected)

    def test_note_observation_is_shared_by_home_advice_and_real_role_selection(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        path = checked_groups_file(role_map.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": "claude2", "showrunners": "claude2"}))
        note = Path(os.environ["AGENT_NOTES_DIR"]) / "claude2.md"
        read_text = Path.read_text
        def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == note:
                raise PermissionError("fixture note denied")
            return read_text(path, encoding=encoding, errors=errors)

        for fault in ("malformed", "missing", "unreadable"):
            if fault == "missing":
                note.unlink(missing_ok=True)
                expected_note = (f"claude2: not selectable; claude2 has no account note at {note}; "
                    + f"add {note.parent}/claudeN.md with the login for claude2; run accounts.py setup claude2")
            else:
                _ = note.write_text("---\nname: no login\n---\n")
                expected_note = (f"claude2: cannot read {note}; fixture note denied; " if fault == "unreadable" else
                    f"claude2: not selectable; {note} has no readable login in its frontmatter; ")
                expected_note += "repair the account note for claude2 with its login; run accounts.py setup claude2"
            expected = ["workers: not configured; the role map selects no account; run accounts.py set-role workers <codexN>", expected_note]
            for flags in ((), ("--json",)):
                with (self.subTest(fault=fault, flags=flags),
                      patch.object(Path, "read_text", new=read) if fault == "unreadable" else
                          patch.object(sys, "dont_write_bytecode", True)):
                    code, output, error = self.run_cli("status", "--stored", *flags)
                self.assertEqual((code, error), (0, ""))
                lines = (cast(accounts.StatusDocument, json.loads(output))["problems"] if flags
                         else output.split("\n\n", 2)[2].strip().splitlines())
                self.assertCountEqual(lines, expected)

    def test_failed_codex_save_and_render_keep_the_good_reading_diagnostic(self) -> None:
        home = self.home / ".codex1"
        home.mkdir()
        self.write_note("codex1", "fixture@notexample.com")
        report = agent_accounts.Report("Codex", email="fixture@notexample.com",
            quotas=[agent_accounts.Quota("Weekly", 20, datetime(2099, 1, 1, tzinfo=timezone.utc))],
            usage_read_outcome=agent_accounts.UsageReadOutcome.OK)
        for flags in ((), ("--json",)):
            with (patch.object(agent_accounts, "codex_email_on_disk", return_value="fixture@notexample.com"),
                  patch.object(accounts, "_codex_home_login", return_value="fixture@notexample.com"),
                  patch.object(accounts, "_codex_live", return_value=report),
                  patch.object(usage_store, "save", side_effect=PermissionError("fixture final Codex save denied")),
                  patch.object(accounts, "render_status_json" if flags else "render_status_table",
                               side_effect=accounts.AccountsError("accounts: fixture render failed"))):
                code, output, error = self.run_cli("status", *flags)
            self.assertEqual((code, output), (1, ""))
            self.assertRegex(error, r"codex1: usage store reading not saved; fixture final Codex save denied; read at [^\n]+; check the usage store file and its permissions; run accounts.py status again")
            self.assertTrue(error.splitlines()[-1].startswith("accounts: fixture render failed;"))

    def test_failed_status_restores_terminal_delivery_and_does_not_leak_to_next_command(self) -> None:
        cache = role_map.role_map_cache_file()
        cache.parent.mkdir(parents=True, exist_ok=True)
        _ = cache.write_text(json.dumps({"at": "2026-10-16T15:24:00+00:00", "map": {
            "groups": {}, "workers": "codex1"}}))
        output, error = io.StringIO(), io.StringIO()
        with (redirect_stdout(output), redirect_stderr(error), patch.object(error, "isatty", return_value=True),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture transport denied")),
              patch.object(accounts, "render_status_json", side_effect=accounts.AccountsError("accounts: fixture render failed"))):
            code = accounts.main(["status", "--json"])
        self.assertEqual((code, output.getvalue()), (1, ""))
        self.assertEqual(error.getvalue().count("fixture transport denied"), 1)
        self.assertTrue(error.getvalue().splitlines()[-1].startswith("accounts: fixture render failed;"))
        code, output_text, error_text = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error_text), (0, ""))
        self.assertNotIn("fixture transport denied", output_text)
        self.assertNotIn("fixture render failed", output_text)

    def test_mcp_compares_the_active_home_configuration_and_preserves_unreadability(self) -> None:
        self.login_directory("claude2", "fixture@notexample.com")
        _ = (self.main_dir / ".claude.json").write_text(json.dumps({"mcpServers": {"stale": {}}}))
        _ = agent_accounts.claude_config_file(self.main_dir).write_text(json.dumps({"mcpServers": {"current": {}}}))
        identity = self.home / ".claude2/.claude.json"
        _ = identity.write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@notexample.com"},
                                          "mcpServers": {"current": {}}}))
        for flags in ((), ("--json",)):
            code, output, error = self.run_cli("status", "--stored", *flags)
            self.assertEqual((code, error), (0, ""))
            self.assertNotIn("mcpServers differ", output)
            self.assertNotIn("claude2 turns ", output)
        _ = identity.write_text("{")
        for flags in ((), ("--json",)):
            code, output, error = self.run_cli("status", "--stored", *flags)
            self.assertEqual((code, error), (0, ""))
            self.assertIn("cannot read", output)
            self.assertNotIn("mcpServers differ", output)
            self.assertNotIn("claude2 turns ", output)

    def test_piped_status_keeps_command_errors_on_stderr(self) -> None:
        with patch.object(accounts, "_read_status", side_effect=accounts.AccountsError("accounts: fixture read failed")):
            result, stdout, stderr = self.run_cli("status", "--stored", "--json")
        self.assertEqual(result, 1)
        self.assertEqual(stdout, "")
        self.assertIn("fixture read failed", stderr)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_detail_shows_unclassified_entries_and_mcp_difference(
        self,
    ) -> None:
        self.write_main_config()
        _ = agent_accounts.claude_config_file(self.main_dir).write_text(json.dumps({"mcpServers": {"brp": {}}}))
        account_dir = self.home / ".claude2"
        self.correct_links(account_dir)
        _ = (account_dir / "mystery-cache").mkdir()
        # Claude Code's own entries in each folder are not reported.
        _ = (account_dir / "cache").mkdir()
        _ = (account_dir / ".last-cleanup").write_text("2026-10-12T00:00:00Z", encoding="utf-8")
        _ = (account_dir / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "account-only": {"command": "account"},
                    }
                }
            ),
            encoding="utf-8",
        )
        state = worker_names.migrated_accounts_state(self.home)
        state.file.parent.mkdir(parents=True, exist_ok=True)
        _ = state.file.write_text(json.dumps({"unit": "claude2"}), encoding="utf-8")

        with (
            patch.object(account, "claude_account", return_value=None),
            patch.object(account, "label_for", return_value="unknown"),
        ):
            result, stdout, stderr = self.run_cli("--detail")

        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertRegex(stdout, r"\| ~/\.claude2 +\| claude2 +\|")
        self.assertIn("claude2: unclassified entries; mystery-cache; check these entries in ~/.claude2; keep private files in this home", stdout.splitlines())
        self.assertIn("claude2 turns brp off in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp", stdout.splitlines())
        self.assertIn("claude2 turns account-only on in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 account-only", stdout.splitlines())

    def test_claude_feedback_telemetry_and_atomic_write_temps_stay_private_after_setup(self) -> None:
        self.write_main_config()
        directory = self.home / ".claude2"
        directory.mkdir()
        for name in ("feedback", "telemetry"):
            (directory / name).mkdir()
        temporary = directory / ".claude.json.tmp.1234.abcdef"
        _ = temporary.write_text("unfinished config", encoding="utf-8")
        _ = (directory / "unexpected-entry").write_text("keep visible in detail", encoding="utf-8")

        self.assertEqual(accounts.setup("claude2"), [])

        self.assertEqual(accounts._unclassified(directory), ("unexpected-entry",))  # pyright: ignore[reportPrivateUsage]
        for name in ("feedback", "telemetry", temporary.name):
            self.assertFalse((directory / name).is_symlink())
        self.assertEqual(temporary.read_text(encoding="utf-8"), "unfinished config")

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_unknown_claude_and_codex_entries_show_only_with_detail(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "spare@example.invalid")
        self.write_note("codex1", "worker@example.invalid")
        codex_home = self.home / ".codex1"
        self.codex_login("worker@example.invalid", codex_home)
        _ = (self.home / ".claude3" / "unknown-claude-entry").write_text("own", encoding="utf-8")
        _ = (codex_home / "unknown-codex-entry").write_text("own", encoding="utf-8")

        for arguments in ((), ("status",)):
            with self.subTest(arguments=arguments):
                code, output, error = self.run_cli(*arguments)
                self.assertEqual((code, error), (0, ""))
                self.assertNotIn("unclassified entries", output)
                self.assertNotIn("unknown-claude-entry", output)
                self.assertNotIn("unknown-codex-entry", output)

        code, output, error = self.run_cli("--detail")

        self.assertEqual((code, error), (0, ""))
        self.assertIn("claude3: unclassified entries; unknown-claude-entry; check these entries in ~/.claude3; keep private files in this home", output.splitlines())
        self.assertIn("codex1: unclassified entries; unknown-codex-entry; check these entries in ~/.codex1; keep private files in this home", output.splitlines())

    def test_temp_sweep_deletes_only_old_regular_claude_write_temps_in_home_and_numbered_folders(self) -> None:
        now = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
        old = (now - timedelta(days=2)).timestamp()
        fresh = (now - timedelta(hours=1)).timestamp()
        cutoff = (now - timedelta(days=1)).timestamp()
        deleted: list[Path] = []
        retained: list[Path] = []
        target = self.root / "symlink-target"
        _ = target.write_text("outside the sweep", encoding="utf-8")
        os.utime(target, (old, old))
        links: list[Path] = []
        for folder in (self.home, self.home / ".claude2", self.home / ".claude17"):
            folder.mkdir(exist_ok=True)
            stale = folder / ".claude.json.tmp.1234.old"
            _ = stale.write_text("stale", encoding="utf-8")
            os.utime(stale, (old, old))
            deleted.append(stale)
            for name, modified in ((".claude.json.tmp.1234.fresh", fresh),
                                   (".claude.json.tmp.1234.exactly-one-day", cutoff),
                                   (".claude.json.tmpx.1234.other", old)):
                path = folder / name
                _ = path.write_text("keep", encoding="utf-8")
                os.utime(path, (modified, modified))
                retained.append(path)
            link = folder / ".claude.json.tmp.1234.link"
            link.symlink_to(target)
            links.append(link)
            nested = folder / ".claude.json.tmp.1234.directory"
            nested.mkdir()
            child = nested / ".claude.json.tmp.1234.nested"
            _ = child.write_text("keep", encoding="utf-8")
            os.utime(child, (old, old))
            retained.append(child)
        linked_folder = self.root / "linked-account"
        linked_folder.mkdir()
        (self.home / ".claude99").symlink_to(linked_folder, target_is_directory=True)
        for folder in (linked_folder, self.main_dir, self.home / ".claude-not-numbered"):
            folder.mkdir(exist_ok=True)
            path = folder / ".claude.json.tmp.1234.out-of-scope"
            _ = path.write_text("keep", encoding="utf-8")
            os.utime(path, (old, old))
            retained.append(path)

        accounts.sweep_claude_temp_files(now)

        for path in deleted:
            with self.subTest(deleted=path):
                self.assertFalse(path.exists())
        for path in retained:
            with self.subTest(retained=path):
                self.assertEqual(path.read_text(encoding="utf-8"), "keep")
        for link in links:
            self.assertTrue(link.is_symlink())
        self.assertTrue((self.home / ".claude99").is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "outside the sweep")

    def test_temp_sweep_silently_skips_vanished_and_undeletable_files_and_continues(self) -> None:
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=2)).timestamp()
        vanished, blocked, removable = (
            self.home / f".claude.json.tmp.1234.{name}" for name in ("vanished", "blocked", "removable")
        )
        for path in (vanished, blocked, removable):
            _ = path.write_text("stale", encoding="utf-8")
            os.utime(path, (old, old))
        unlink = os.unlink

        def delete(path: str, *, dir_fd: int) -> None:
            if path == blocked.name:
                raise PermissionError("cannot delete this file")
            unlink(path, dir_fd=dir_fd)
            if path == vanished.name:
                raise FileNotFoundError("another process already deleted this file")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(os, "unlink", side_effect=delete), redirect_stdout(stdout), redirect_stderr(stderr):
            accounts.sweep_claude_temp_files(now)

        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        self.assertFalse(vanished.exists())
        self.assertFalse(removable.exists())
        self.assertEqual(blocked.read_text(encoding="utf-8"), "stale")

    def test_temp_sweep_keeps_outside_files_when_discovered_folder_becomes_a_link(self) -> None:
        now = datetime.now(timezone.utc)
        folder = self.home / ".claude17"
        folder.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        temporary = outside / ".claude.json.tmp.1234.old"
        _ = temporary.write_text("outside the sweep", encoding="utf-8")
        old = (now - timedelta(days=2)).timestamp()
        os.utime(temporary, (old, old))
        scandir = os.scandir
        listings = 0

        @contextmanager
        def swap_before_listing(path: int | Path) -> Generator[Iterator[os.DirEntry[str]]]:
            nonlocal listings
            listings += 1
            if listings == 2:
                _ = folder.rename(self.root / "original-folder")
                folder.symlink_to(outside, target_is_directory=True)
            with scandir(path) as entries:
                yield entries

        with patch.object(os, "scandir", side_effect=swap_before_listing):
            accounts.sweep_claude_temp_files(now)

        self.assertEqual(listings, 2)
        self.assertTrue(folder.is_symlink())
        self.assertEqual(temporary.read_text(encoding="utf-8"), "outside the sweep")

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_codex_unknown_entry_does_not_block_check_and_is_only_shown_in_detail(self) -> None:
        self.write_main_config()
        self.write_note("codex1", "worker@example.invalid")
        self.codex_login("worker@example.invalid", self.home / ".codex1")
        self.assertEqual(accounts.setup("codex1"), [])
        _ = (self.home / ".codex1" / "unknown-codex-entry").write_text("own", encoding="utf-8")

        self.assertEqual(self.run_cli("check", "codex1"), (0, "", ""))
        code, output, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("unknown-codex-entry", output)
        code, output, error = self.run_cli("--detail")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("codex1: unclassified entries; unknown-codex-entry; check these entries in ~/.codex1; keep private files in this home", output.splitlines())

    def reading(
        self, login: str, five_hour: agent_accounts.Quota | None, weekly: agent_accounts.Quota,
    ) -> agent_accounts.Report:
        return agent_accounts.Report("Claude", email=login, quotas=[weekly], five_hour=five_hour)

    def test_status_table_lists_numbered_folders_but_omits_the_signed_out_shared_codex_home(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.select_named_unit("claude3")
        # A folder set up and never logged in, and claude1: a note, and no folder holds it.
        # The former home login has its own numbered folder as well.
        self.assertEqual(accounts.setup("claude4"), [])
        self.write_note("claude1", "spare@example.invalid")
        now = datetime.now(timezone.utc)
        read = now - timedelta(minutes=1)
        soon, later = now + timedelta(hours=2), now + timedelta(days=3)
        usage_store.save([
            self.reading("Main@example.invalid", agent_accounts.Quota("5-hour", 36.0, soon),
                         agent_accounts.Quota("Weekly", 29.4, later)),
            # No 5-hour window is open on this one.
            self.reading("unit@example.invalid", None, agent_accounts.Quota("Weekly", 88.0, later)),
        ], read)
        zone = ZoneInfo("America/Los_Angeles")
        read_cell = read.astimezone(zone).strftime("%H:%M %Z")
        weekly_cell = later.astimezone(zone).strftime("%a %m-%d %H:%M %Z")

        self.assertEqual(self.status_rows(), [
            ("~/.claude1", "claude1", "", *("—",) * 6),
            ("~/.claude2", "claude2", "",
             "71%", weekly_cell, "—", "—", read_cell, "—"),
            ("~/.claude3", "claude3", "units ✓ 0 (busy 0, idle 0, paused 0, exited 0)",
             "12%", weekly_cell, "—", "—", read_cell, "—"),
            ("~/.claude4", "claude4", "", *("—",) * 6),
        ])
        self.assertRegex(read_cell, r"^\d\d:\d\d P[DS]T$")
        self.live_reads.assert_not_called()
        self.codex_reads.assert_not_awaited()
        self.assertFalse(accounts.account_dir("claude1").exists())
        self.assertTrue(accounts.account_dir("claude2").exists())

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_login_end_uses_the_user_zone_and_exports_utc_for_stored_json(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "spare@example.invalid")
        self.codex_login("workers@example.invalid")
        now = datetime.now(timezone.utc)
        end = datetime(2026, 12, 4, 21, 7, tzinfo=timezone.utc)
        report = self.reading("main@example.invalid", None, agent_accounts.Quota("Weekly", 20, now + timedelta(days=3)))
        report.login_ends_at = agent_accounts.LoginEndKnown(end)
        usage_store.save([
            report,
            self.reading("spare@example.invalid", None, agent_accounts.Quota("Weekly", 20, now + timedelta(days=3))),
            agent_accounts.Report("Codex", email="workers@example.invalid",
                                  quotas=[agent_accounts.Quota("Weekly", 20, now + timedelta(days=3))],
                                  credit_balance="5", login_ends_at=agent_accounts.LoginEndKnown(end)),
        ], now)
        zone = ZoneInfo("America/Los_Angeles")
        for arguments in ((), ("status", "--stored"), ("status", "--stored", "--json")):
            with self.subTest(arguments=arguments):
                code, output, errors = self.run_cli(*arguments)
                self.assertEqual((code, errors), (0, ""))
                if "--json" in arguments:
                    document = cast(accounts.StatusDocument, json.loads(output))
                    self.assertEqual({row["label"]: row["login_ends_at"] for row in document["accounts"]},
                                     {"claude2": end.isoformat(), "claude3": None, "~/.codex": None})
                else:
                    cells = [[cell.strip() for cell in line.strip("|").split("|")]
                             for line in output.split("\n\n")[0].splitlines()]
                    self.assertEqual(cells[0][-1], "Login ends")
                    self.assertEqual({row[1]: row[-1] for row in cells[2:] if row[1]},
                                     {"claude2": end.astimezone(zone).strftime("%a %m-%d %H:%M %Z"),
                                      "claude3": "—", "~/.codex": "—"})
        self.live_reads.assert_not_called()
        self.codex_reads.assert_not_awaited()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_hides_five_hour_cells_and_keeps_weekly_and_read(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        now = datetime.now(timezone.utc)
        read = now - timedelta(minutes=1)
        five_reset = now + timedelta(hours=2)
        weekly_reset = now + timedelta(days=3)
        usage_store.save([self.reading(
            "main@example.invalid", agent_accounts.Quota("5-hour", 37, five_reset),
            agent_accounts.Quota("Weekly", 44, weekly_reset),
        )], read)

        result, output, error = self.run_cli("status")

        self.assertEqual((result, error), (0, ""))
        table = output.split("\n\n")[0]
        self.assertNotIn("5-hour", table)
        row = next(row for row in self.status_rows() if row[0] == "~/.claude2")
        zone = ZoneInfo("America/Los_Angeles")
        self.assertNotIn("63%", row)
        self.assertNotIn(five_reset.astimezone(zone).strftime("%H:%M %Z"), row)
        self.assertEqual(row[3:], (
            "56%", weekly_reset.astimezone(zone).strftime("%a %m-%d %H:%M %Z"),
            "—", "—", read.astimezone(zone).strftime("%H:%M %Z"), "—",
        ))

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_no_action_means_status(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)

        result, stdout, stderr = self.run_cli()

        self.assertEqual((result, stderr), (0, ""))
        self.assertEqual(stdout, self.run_cli("status")[1])
        self.assertRegex(stdout, r"\| ~/\.claude2 +\| claude2 +\|")

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_table_is_padded_markdown_and_a_folder_in_order_adds_no_line(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.seed_room("main@example.invalid")

        result, stdout, stderr = self.run_cli("status")

        self.assertEqual((result, stderr), (0, ""))
        lines = [line for line in stdout.split("\n\n")[0].splitlines() if line.startswith("|")]
        # The heading, the rule, and the numbered Claude folder.
        self.assertEqual(len(lines), 3)
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertEqual(set(lines[1]), {"|", " ", "-"})
        self.assertEqual([cell.strip() for cell in lines[2].strip("|").split("|")][:3], ["~/.claude2", "claude2", ""])

    def test_status_reads_live_only_when_no_reading_is_recent_and_keeps_what_it_read(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)
        later = datetime.now(timezone.utc) + timedelta(days=3)
        self.live[accounts.account_dir("claude2")] = self.reading(
            "main@example.invalid", agent_accounts.Quota("5-hour", 10.0, later), agent_accounts.Quota("Weekly", 40.0, later),
        )

        first = self.status_rows()[0]
        second = self.status_rows()[0]

        self.assertEqual(first[3], "60%")
        self.assertNotEqual(first[7], "—")
        self.assertEqual(second, first)
        self.live_reads.assert_called_once_with(accounts.account_dir("claude2"))

    def test_status_table_shows_each_codex_account_and_whether_it_is_on_credits(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.codex_login("Workers@example.invalid")
        self.write_note("codex1", "other@example.invalid")
        self.write_note("codex2", "workers@example.invalid")
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"workers": "codex2"}')
        now = datetime.now(timezone.utc)
        read = now - timedelta(minutes=1)
        later = now + timedelta(days=3)
        zone = ZoneInfo("America/Los_Angeles")
        used_up = agent_accounts.Quota("5-hour", 100.0, now + timedelta(hours=1))
        # Weekly percent used, the 5-hour window if the account has one, and the balance as Codex reports it.
        cases: list[tuple[float, agent_accounts.Quota | None, str, tuple[str, str]]] = [
            (100.0, None, "13446", ("yes", "13,446")),
            (81.0, None, "13446", ("no", "13,446")),
            (100.0, None, "0", ("no", "0")),
            (81.0, used_up, "unlimited", ("yes", "unlimited")),
            (100.0, None, "null", ("unavailable", "unavailable")),
        ]
        for weekly_used, five_hour, balance, credit_cells in cases:
            with self.subTest(weekly_used=weekly_used, balance=balance):
                usage_store.save([agent_accounts.Report(
                    "Codex", email="workers@example.invalid", quotas=[agent_accounts.Quota("Weekly", weekly_used, later)],
                    five_hour=five_hour, credit_balance=balance,
                )], read)

                rows = self.status_rows()

                self.assertEqual(rows[-2][:3], ("~/.codex", "codex2", "workers ✓ 0 (busy 0, idle 0, paused 0, exited 0)"))
                self.assertEqual(rows[-2][3:], (
                    f"{100 - weekly_used:.0f}%", later.astimezone(zone).strftime("%a %m-%d %H:%M %Z"),
                    *credit_cells, read.astimezone(zone).strftime("%H:%M %Z"), "—",
                ))
                self.assertEqual(rows[-1], ("~/.codex1", "codex1", "—", *("—",) * 6))
        self.codex_reads.assert_not_awaited()

    def test_status_reads_codex_live_only_when_no_reading_is_recent_and_keeps_what_it_read(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.codex_login("workers@example.invalid")
        later = datetime.now(timezone.utc) + timedelta(days=3)
        self.codex_reads.return_value = agent_accounts.Report(
            "Codex", email="workers@example.invalid", quotas=[agent_accounts.Quota("Weekly", 30.0, later)],
            credit_balance="5",
        )

        first = self.status_rows()[-1]
        second = self.status_rows()[-1]

        # A login with no account note is identified by its home folder.
        self.assertEqual(first[:3], ("~/.codex", "~/.codex", "spare"))
        self.assertEqual((first[3], first[5], first[6]), ("70%", "no", "5"))
        self.assertNotEqual(first[7], "—")
        self.assertEqual(second, first)
        self.codex_reads.assert_awaited_once_with(self.home / ".codex")

    def test_next_add_list_and_remove_print_the_stored_plan(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        code, output, error = self.run_cli("next", "list")
        self.assertEqual((code, output.strip(), error), (0, "nothing set up", ""))
        self.assertFalse(next_moves.next_moves_file().exists())
        code, output, error = self.run_cli("next", "add", "units", "1", "claude2", "--hold-minutes", "5")
        self.assertEqual((code, error), (0, ""))
        entries = next_moves.read_next_moves()
        self.assertEqual(len(entries), 1)
        self.assertIsInstance(entries[0], next_moves.ClaudeGroupMove)
        assert isinstance(entries[0], next_moves.ClaudeGroupMove)
        self.assertEqual((entries[0].group, entries[0].at_percent, entries[0].hold_minutes, entries[0].to),
                         ("units", 1, 5, "claude2"))
        self.assertNotIn(entries[0].id, output)
        self.assertIn("units 1:", output)
        self.assertIn("→ claude2", output)
        code, listed, error = self.run_cli("next", "list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(listed, output)
        code, _, error = self.run_cli("next", "remove", "units", "1")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(next_moves.read_next_moves(), ())
        code, output, error = self.run_cli("next", "list")
        self.assertEqual((code, output.strip(), error), (0, "nothing set up", ""))

    def test_next_cli_round_trips_the_fable_measure(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        code, output, error = self.run_cli("next", "add", "units", "4.5", "claude2", "--measure", "fable")
        self.assertEqual((code, output.strip(), error), (0, "units 1: at 4.5% Fable → claude2", ""))
        code, output, error = self.run_cli("next", "list")
        self.assertEqual((code, output.strip(), error), (0, "units 1: at 4.5% Fable → claude2", ""))
        entry, = next_moves.read_next_moves()
        assert isinstance(entry, next_moves.ClaudeGroupMove)
        self.assertIs(entry.measure, next_moves.QuotaMeasure.FABLE)

    def test_next_list_numbers_each_group_in_display_order_without_exposing_ids(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        units = next_moves.add_next_move("units", 1, "claude2", 40)
        worker = next_moves.add_next_move("workers", 0, "claude")
        runner = next_moves.add_next_move("showrunners", 2, "claude2")
        second = next_moves.add_next_move("units", 3, "claude3")
        with next_moves.next_moves_lock():
            next_moves.write_next_moves((units, worker, runner, second))
        code, output, error = self.run_cli("next", "list")
        self.assertEqual((code, error), (0, ""))
        lines = [line for line in output.splitlines() if "→" in line]
        self.assertEqual([line.split(":", 1)[0] for line in lines],
                         ["showrunners 1", "units 1", "units 2", "workers 1"])
        for entry in (units, worker, runner, second):
            self.assertNotIn(entry.id, output)
        self.assertIn("hold 40", lines[1])
        self.assertEqual(next_moves.read_next_moves(), (units, worker, runner, second))

    def test_next_half_point_add_and_hold_update_preserve_ids_order_and_fixed_minutes(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        code, output, error = self.run_cli("next", "add", "units", "1", "claude2", "--hold", "half-point")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("hold half a point", output)
        first, = next_moves.read_next_moves()
        worker = next_moves.add_next_move("workers", 0, "claude")
        second = next_moves.add_next_move("units", 2, "claude3", 7)
        with next_moves.next_moves_lock():
            next_moves.write_next_moves((first, worker, second))
        code, output, error = self.run_cli("next", "hold", "units", "1", "12", "--expect", "1", "claude2")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("units 1: at 1% → claude2, hold 12 min", output)
        changed, saved_worker, saved_second = next_moves.read_next_moves()
        self.assertEqual((changed.id, changed.added_at, changed.at_percent),
                         (first.id, first.added_at, first.at_percent))
        self.assertEqual((saved_worker, saved_second), (worker, second))
        code, output, error = self.run_cli("next", "hold", "units", "1", "half-point")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("units 1: at 1% → claude2, hold half a point", output)
        self.assertEqual(next_moves.read_next_moves(), (first, worker, second))

    def test_mac_next_read_gets_the_whole_queue_and_reports_unknown_groups(self) -> None:
        now = datetime.now(timezone.utc)
        unit = next_moves.ClaudeGroupMove("unit", "units", 1, 0, "claude2", now)
        runner = next_moves.ClaudeGroupMove("runner", "showrunners", 1, 0, "claude3", now)
        known = cast(list[dict[str, object]], json.loads(next_moves.encode_next_moves((unit, runner))))
        future = {"id": "future", "group": "future-role", "hold_mode": "future-mode"}
        stored = json.dumps([known[0], future, known[1]], indent=2)
        path = next_moves.next_moves_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(stored, encoding="utf-8")

        with patch.object(role_map, "is_role_map_host", return_value=True):
            code, output, error = self.run_cli("next-read")
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(subprocess, "run",
                           return_value=subprocess.CompletedProcess([], code, stdout=output, stderr=error)) as ssh,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(next_moves.read_next_moves(), (unit, runner))
        ssh.assert_called_once_with(["ssh", *peer_reach.ssh_options(), role_map.ROLE_MAP_HOST,
            "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py next-read"],
            capture_output=True, text=True, timeout=20)
        self.assertEqual(errors.getvalue().splitlines(), ["next: anomaly: skipped entries for unknown groups 'future-role'"])
        self.assertEqual((code, output, error), (0, stored, ""))

    def test_mac_half_point_add_and_hold_resolve_positions_on_the_host(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        first = next_moves.add_next_move("units", 1, "claude2", 5)
        second = next_moves.add_next_move("units", 2, "claude3", 7)
        requests: list[tuple[str, ...]] = []

        def remote(arguments: tuple[str, ...]) -> str:
            requests.append(arguments)
            self.assertNotEqual(arguments[0], "next-read")
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli(*arguments)
            if code:
                raise role_map.RemoteCommandRefused(error.strip())
            self.assertEqual(error, "")
            return output

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote)):
            code, output, error = self.run_cli("next", "hold", "units", "2", "half-point",
                                              "--expect", "2", "claude3")
            self.assertEqual((code, error), (0, ""))
            self.assertIn("units 2: at 2% → claude3, hold half a point", output)
            code, output, error = self.run_cli("next", "add", "units", "3", "claude2",
                                              "--hold", "half-point", "--at", "2")
            self.assertEqual((code, error), (0, ""))
        self.assertEqual(requests[0][:6], ("next", "hold", "units", "2", "half-point", "--expect"))
        self.assertEqual(float(requests[0][6]), 2)
        self.assertEqual(requests[0][7:], ("claude3",))
        self.assertEqual(requests[1][0], "next-write")
        self.assertEqual(requests[1][2:], ("--at", "2"))
        entries = next_moves.read_next_moves()
        self.assertEqual((entries[0], entries[2].id), (first, second.id))
        self.assertIn("hold half a point", next_moves.render_next_move(entries[1]))
        self.assertIn("hold half a point", next_moves.render_next_move(entries[2]))

    def test_empty_list_does_not_read_corrupt_watch_state_locally_or_through_the_mac(self) -> None:
        state_path = refusal_watch.state_root() / "refusal_watch.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        _ = state_path.write_text("{")
        requests: list[tuple[str, ...]] = []

        def remote(arguments: tuple[str, ...]) -> str:
            requests.append(arguments)
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli(*arguments)
            self.assertEqual((code, error), (0, ""))
            return output

        for mac_client in (False, True):
            with (self.subTest(mac_client=mac_client),
                  patch.object(role_map, "is_role_map_host", return_value=not mac_client),
                  patch.object(role_map, "ssh_role_map", side_effect=remote),
                  patch.object(refusal_watch, "_load_state", side_effect=AssertionError("empty list read watch state")) as read):
                self.assertEqual(self.run_cli("next", "list"), (0, "nothing set up\n", ""))
                read.assert_not_called()
        self.assertEqual(requests, [("next", "list")])
        self.assertEqual(state_path.read_text(), "{")

    def test_corrupt_started_hold_state_lists_estimates_and_one_notice_on_both_machines(self) -> None:
        self.login_directory("claude1", "source@example.invalid")
        groups = checked_groups_file(accounts.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude1"}))
        at = datetime(2026, 10, 17, tzinfo=timezone.utc)
        head = next_moves.add_next_move("units", 1, "claude2", next_moves.HalfPointHold())
        _ = next_moves.add_next_move("units", 2, "claude3", next_moves.HalfPointHold())
        held = refusal_watch.HoldStarted("claude1", at, accounts.NoGroupTransition(), 1,
            next_moves.ResolvedHold(34, next_moves.PaceEstimate(0.9)))
        refusal_watch._save_state(refusal_watch.WatchState(sessions={}, notices={},  # pyright: ignore[reportPrivateUsage]
            auto_move_holds={head.id: held}))
        anomaly = "accounts: anomaly: cannot read started holds:"
        requests: list[tuple[str, ...]] = []

        def remote(arguments: tuple[str, ...]) -> str:
            requests.append(arguments)
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli(*arguments)
            self.assertEqual(code, 0)
            self.assertTrue(error.startswith(anomaly))
            self.assertEqual(len(error.splitlines()), 1)
            return output

        with (patch.object(next_moves, "render_time", return_value=at + timedelta(minutes=22)),
              patch.object(accounts, "group_half_point_hold",
                           return_value=next_moves.ResolvedHold(5, next_moves.PaceEstimate(6)))):
            code, started, error = self.run_cli("next", "list")
            self.assertEqual((code, error), (0, ""))
            self.assertIn("34 min at 0.9 points/hour, 12 min left", started)
            state_path = refusal_watch.state_root() / "refusal_watch.json"
            _ = state_path.write_text("{")
            before_log = next_moves.next_moves_file().read_bytes()
            expected = ("units 1: at 1% → claude2, hold half a point (≈5 min)\n"
                        + "units 2: at 2% → claude3, hold half a point (≈5 min)\n")
            for mac_client in (False, True):
                with (self.subTest(mac_client=mac_client),
                      patch.object(role_map, "is_role_map_host", return_value=not mac_client),
                      patch.object(role_map, "ssh_role_map", side_effect=remote)):
                    code, listed, error = self.run_cli("next", "list")
                    self.assertEqual((code, listed), (0, expected))
                    if mac_client:
                        self.assertEqual(error, "")
                    else:
                        self.assertTrue(error.startswith(anomaly))
                        self.assertEqual(len(error.splitlines()), 1)
                    self.assertEqual(state_path.read_text(), "{")
                    self.assertEqual(next_moves.next_moves_file().read_bytes(), before_log)
        self.assertEqual(requests, [("next", "list")])

    def test_started_hold_row_is_shared_by_list_add_hold_reply_and_the_mac(self) -> None:
        self.login_directory("claude1", "source@example.invalid")
        self.login_directory("claude2", "target@example.invalid")
        groups = checked_groups_file(accounts.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude1"}))
        at = datetime(2026, 10, 17, tzinfo=timezone.utc)
        entry = next_moves.add_next_move("units", 1.234567, "claude2", next_moves.HalfPointHold())
        held = refusal_watch.HoldStarted("claude1", at, accounts.NoGroupTransition(), entry.at_percent,
            next_moves.ResolvedHold(34, next_moves.PaceEstimate(0.9)))
        refusal_watch._save_state(refusal_watch.WatchState(sessions={}, notices={},  # pyright: ignore[reportPrivateUsage]
            auto_move_holds={entry.id: held}))
        before = refusal_watch._load_state()  # pyright: ignore[reportPrivateUsage]
        expected = "units 1: at 1.234567% → claude2, hold half a point (34 min at 0.9 points/hour, 12 min left)\n"
        requests: list[tuple[str, ...]] = []

        def remote(arguments: tuple[str, ...]) -> str:
            requests.append(arguments)
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli(*arguments)
            if code:
                raise role_map.RemoteCommandRefused(error.strip())
            self.assertEqual(error, "")
            return output

        with (patch.object(next_moves, "render_time", return_value=at + timedelta(minutes=22, seconds=1)),
              patch.object(run_out, "hourly_usage_rate", side_effect=AssertionError("started row read fresh pace"))):
            code, listed, error = self.run_cli("next", "list")
            self.assertEqual((code, listed, error), (0, expected, ""))
            code, added, error = self.run_cli("next", "add", "workers", "1", "claude")
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(added, expected + "\nworkers 1: at 1% → claude\n")
            code, reply, error = self.run_cli("next", "hold", "units", "1", "half-point",
                                              "--expect", "1.234567", "claude2")
            self.assertEqual((code, reply, error), (0, expected, ""))
            with (patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=remote)):
                code, mac_listed, error = self.run_cli("next", "list")
                self.assertEqual((code, mac_listed, error), (0, added, ""))
                code, mac_reply, error = self.run_cli("next", "hold", "units", "1", "half-point",
                                                      "--expect", "1.234567", "claude2")
                self.assertEqual((code, mac_reply, error), (0, expected, ""))
            self.assertEqual(refusal_watch._load_state(), before)  # pyright: ignore[reportPrivateUsage]
            code, changed, error = self.run_cli("next", "hold", "units", "1", "10")
            self.assertEqual((code, changed, error), (0, "units 1: at 1.234567% → claude2, hold 10 min\n", ""))
        self.assertEqual(requests, [("next", "list"),
            ("next", "hold", "units", "1", "half-point", "--expect", "1.234567", "claude2")])
        self.assertEqual(refusal_watch._load_state().get("auto_move_holds", {}), {})  # pyright: ignore[reportPrivateUsage]

    def test_started_fixed_expired_and_no_pace_holds_list_exact_rows_without_state_changes(self) -> None:
        self.login_directory("claude1", "source@example.invalid")
        self.login_directory("claude2", "target@example.invalid")
        groups = checked_groups_file(accounts.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude1"}))
        at = datetime(2026, 10, 17, tzinfo=timezone.utc)
        cases = (
            (next_moves.FixedHold(30), next_moves.ResolvedHold(30, next_moves.FixedHold(30)),
             timedelta(minutes=18),
             "units 1: at 1.234567% → claude2, hold 30 min (12 min left)\n"),
            (next_moves.FixedHold(30), next_moves.ResolvedHold(30, next_moves.FixedHold(30)),
             timedelta(minutes=31),
             "units 1: at 1.234567% → claude2, hold 30 min (hold over)\n"),
            (next_moves.HalfPointHold(), next_moves.ResolvedHold(40, next_moves.NoUsablePace()),
             timedelta(minutes=22, seconds=1),
             "units 1: at 1.234567% → claude2, hold half a point (40 min default: no pace history, 18 min left)\n"),
        )
        for mode, duration, elapsed, expected in cases:
            with self.subTest(expected=expected):
                entry = next_moves.add_next_move("units", 1.234567, "claude2", mode)
                held = refusal_watch.HoldStarted("claude1", at, accounts.NoGroupTransition(),
                    entry.at_percent, duration)
                refusal_watch._save_state(refusal_watch.WatchState(sessions={}, notices={},  # pyright: ignore[reportPrivateUsage]
                    auto_move_holds={entry.id: held}))
                state_path = refusal_watch.state_root() / "refusal_watch.json"
                before = state_path.read_bytes()
                with patch.object(next_moves, "render_time", return_value=at + elapsed):
                    self.assertEqual(self.run_cli("next", "list"), (0, expected, ""))
                self.assertEqual(state_path.read_bytes(), before)
                next_moves.remove_next_move("units", next_moves.FIRST_GROUP_POSITION)

    def test_listed_percent_guards_its_hold_update_locally_and_through_the_mac(self) -> None:
        entry = next_moves.add_next_move("units", 1.234567, "claude2", 5)
        requests: list[tuple[str, ...]] = []

        def remote(arguments: tuple[str, ...]) -> str:
            requests.append(arguments)
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli(*arguments)
            if code:
                raise role_map.RemoteCommandRefused(error.strip())
            self.assertEqual(error, "")
            return output

        for mac_client, minutes in ((False, "12"), (True, "17")):
            with (self.subTest(mac_client=mac_client),
                  patch.object(role_map, "is_role_map_host", return_value=not mac_client),
                  patch.object(role_map, "ssh_role_map", side_effect=remote)):
                code, listed, error = self.run_cli("next", "list")
                self.assertEqual((code, error), (0, ""))
                displayed = listed.split("at ", 1)[1].split("%", 1)[0]
                self.assertEqual(displayed, "1.234567")
                code, reply, error = self.run_cli("next", "hold", "units", "1", minutes,
                                                 "--expect", displayed, "claude2")
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(reply, f"units 1: at {displayed}% → claude2, hold {minutes} min\n")
            changed, = next_moves.read_next_moves()
            assert isinstance(changed, next_moves.ClaudeGroupMove)
            self.assertEqual((changed.id, changed.at_percent, changed.hold_mode),
                             (entry.id, entry.at_percent, next_moves.FixedHold(float(minutes))))
        self.assertEqual(requests, [("next", "list"),
            ("next", "hold", "units", "1", "17.0", "--expect", "1.234567", "claude2")])

    def test_mac_hold_preserves_fractional_minutes_and_checks_the_exact_expected_percent(self) -> None:
        entry = next_moves.add_next_move("units", 1.234567, "claude2", 5)
        requests: list[tuple[str, ...]] = []

        def remote(arguments: tuple[str, ...]) -> str:
            requests.append(arguments)
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli(*arguments)
            if code:
                raise role_map.RemoteCommandRefused(error.strip())
            self.assertEqual(error, "")
            return output

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote)):
            code, output, error = self.run_cli("next", "hold", "units", "1", "10.1234567",
                                              "--expect", "1.234567", "claude2")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("units 1:", output)
        changed, = next_moves.read_next_moves()
        assert isinstance(changed, next_moves.ClaudeGroupMove)
        self.assertEqual((changed.id, changed.at_percent, changed.hold_mode),
                         (entry.id, entry.at_percent, next_moves.FixedHold(10.1234567)))
        self.assertEqual(requests, [("next", "hold", "units", "1", "10.1234567",
                                     "--expect", "1.234567", "claude2")])
        different = next_moves.ClaudeGroupMove(changed.id, changed.group, 1.23457,
                                              changed.hold_mode, changed.to, changed.added_at)
        with next_moves.next_moves_lock():
            next_moves.write_next_moves((different,))
        before = next_moves.next_moves_file().read_bytes()
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote)):
            code, output, error = self.run_cli("next", "hold", "units", "1", "20.1234567",
                                              "--expect", "1.234568", "claude2")
        self.assertNotEqual(code, 0)
        self.assertEqual(output, "")
        self.assertIn("nothing changed", error)
        self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
        self.assertEqual(next_moves.read_next_moves(), (different,))
        self.assertEqual(requests[-1], ("next", "hold", "units", "1", "20.1234567",
                                        "--expect", "1.234568", "claude2"))

    def test_mac_hold_refusal_is_verbatim_and_transport_failure_keeps_the_verb(self) -> None:
        entry = next_moves.add_next_move("units", 1, "claude2", 5)
        before = next_moves.next_moves_file().read_bytes()
        refusal = "next: units has 1 entries; position 3 is out of range"

        def remote(arguments: tuple[str, ...]) -> str:
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.run_cli(*arguments)
            self.assertNotEqual(code, 0)
            self.assertEqual(output, "")
            raise role_map.RemoteCommandRefused(error.strip())

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote)):
            code, output, error = self.run_cli("next", "hold", "units", "3", "half-point")
        self.assertNotEqual(code, 0)
        self.assertEqual((output, error), ("", refusal + "\n"))
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture cannot connect"))):
            code, output, error = self.run_cli("next", "hold", "units", "1", "half-point")
        self.assertNotEqual(code, 0)
        self.assertEqual((output, error), ("", "next: remote hold failed: fixture cannot connect\n"))
        self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
        self.assertEqual(next_moves.read_next_moves(), (entry,))

    def test_workers_half_point_hold_is_refused_without_changing_the_queue(self) -> None:
        entry = next_moves.add_next_move("workers", 1, "claude")
        before = next_moves.next_moves_file().read_bytes()
        for arguments in (("add", "workers", "1", "claude", "--hold", "half-point"),
                          ("hold", "workers", "1", "half-point")):
            with self.subTest(arguments=arguments):
                code, output, error = self.run_cli("next", *arguments)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, "")
                self.assertIn("workers", error)
                self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
                self.assertEqual(next_moves.read_next_moves(), (entry,))

    def test_mac_lists_the_hosts_half_point_estimate_despite_different_local_pace(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        self.login_directory("claude3", "next-target@example.invalid")
        groups = checked_groups_file(accounts.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude2"}))
        code, _, error = self.run_cli("next", "add", "units", "1", "claude3", "--hold", "half-point")
        self.assertEqual((code, error), (0, ""))
        host_history, mac_history = self.root / "host-pace.jsonl", self.root / "mac-pace.jsonl"
        at = datetime.now(timezone.utc)
        clock = self.enterContext(patch.object(next_moves, "datetime", wraps=datetime))
        cast(MagicMock, clock.now).return_value = at
        for path, per_hour in ((host_history, 1), (mac_history, 6)):
            _ = path.write_text("\n".join(json.dumps({"account": "claude2",
                "at": (at - timedelta(minutes=180 - index * 10)).isoformat(),
                "remaining": 30 - index * per_hour / 6}) for index in range(19)))

        def save_balance(per_hour: int) -> None:
            store_usage("Claude", "target@example.invalid", usage_store.StoredUsage(weekly=usage_store.StoredWindow(
                left=30 - 3 * per_hour, at=at.isoformat(), resets=(at + timedelta(days=2)).isoformat())))

        save_balance(1)
        with patch.object(run_out, "READINGS_LOG", host_history):
            code, host_output, error = self.run_cli("next", "list")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("hold half a point (≈30 min)", host_output)
        save_balance(6)
        with patch.object(run_out, "READINGS_LOG", mac_history):
            code, local_estimate, error = self.run_cli("next", "list")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("hold half a point (≈5 min)", local_estimate)

        def remote(arguments: tuple[str, ...]) -> str:
            self.assertEqual(arguments, ("next", "list"))
            save_balance(1)
            try:
                with (patch.object(role_map, "is_role_map_host", return_value=True),
                      patch.object(run_out, "READINGS_LOG", host_history)):
                    code, output, error = self.run_cli(*arguments)
            finally:
                save_balance(6)
            self.assertEqual((code, error), (0, ""))
            return output

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote) as transport,
              patch.object(run_out, "READINGS_LOG", mac_history)):
            code, mac_output, error = self.run_cli("next", "list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(mac_output, host_output)
        transport.assert_called_once()

    def test_half_point_list_explains_the_default_when_history_is_missing(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        groups = checked_groups_file(accounts.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude2"}))
        with patch.object(run_out, "READINGS_LOG", self.root / "no-history"):
            code, output, error = self.run_cli("next", "add", "units", "1", "claude2", "--hold", "half-point")
            self.assertEqual((code, error), (0, ""))
            self.assertIn("hold half a point (40 min default: no pace history)", output)
            code, listed, error = self.run_cli("next", "list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(listed, output)

    def test_next_cli_moves_removes_and_inserts_by_group_position_and_preserves_ids(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        first = next_moves.add_next_move("units", 1, "claude2")
        worker = next_moves.add_next_move("workers", 0, "claude")
        second = next_moves.add_next_move("units", 2, "claude3")
        runner = next_moves.add_next_move("showrunners", 3, "claude2")
        code, output, error = self.run_cli("next", "move", "units", "2", "1")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual([entry for entry in next_moves.read_next_moves() if entry.group == "units"],
                         [second, first])
        code, added, error = self.run_cli("next", "add", "units", "4", "claude2", "--at", "2")
        self.assertEqual((code, error), (0, ""))
        unit_entries = [entry for entry in next_moves.read_next_moves() if entry.group == "units"]
        self.assertEqual((unit_entries[0], unit_entries[2]), (second, first))
        inserted = unit_entries[1]
        self.assertEqual(inserted.at_percent, 4)
        code, removed, error = self.run_cli("next", "remove", "units", "2")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual([entry for entry in next_moves.read_next_moves() if entry.group == "units"],
                         [second, first])
        self.assertEqual([entry for entry in next_moves.read_next_moves() if entry.group != "units"],
                         [worker, runner])
        for entry in (first, second, worker, runner, inserted):
            for reply in (output, added, removed):
                self.assertNotIn(entry.id, reply)

    def test_remote_positional_edits_resolve_on_the_host_after_its_log_changes(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        first = next_moves.add_next_move("units", 1, "claude2")
        second = next_moves.add_next_move("units", 2, "claude3")
        worker = next_moves.add_next_move("workers", 0, "claude")
        inserted_on_host = next_moves.ClaudeGroupMove("host-added-head", "units", 5, 0, "claude2",
                                                     datetime.now(timezone.utc))
        for verb in ("move", "remove", "add"):
            with self.subTest(verb=verb):
                with next_moves.next_moves_lock():
                    next_moves.write_next_moves((first, worker, second))
                requests: list[tuple[str, ...]] = []

                def remote(arguments: tuple[str, ...]) -> str:
                    requests.append(arguments)
                    self.assertNotEqual(arguments[0], "next-read", "a client must not resolve a position")
                    with patch.object(role_map, "is_role_map_host", return_value=True):
                        with next_moves.next_moves_lock():
                            next_moves.write_next_moves((inserted_on_host, first, worker, second))
                        code, output, error = self.run_cli(*arguments)
                        self.assertEqual((code, error), (0, ""))
                        return output

                args = (["move", "units", "2", "1"] if verb == "move" else
                        ["remove", "units", "2"] if verb == "remove" else
                        ["add", "units", "9", "claude2", "--at", "2"])
                with (patch.object(role_map, "is_role_map_host", return_value=False),
                      patch.object(role_map, "ssh_role_map", side_effect=remote)):
                    code, output, error = self.run_cli("next", *args)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(len(requests), 1)
                units = [entry for entry in next_moves.read_next_moves() if entry.group == "units"]
                if verb == "move":
                    self.assertEqual(units, [first, inserted_on_host, second])
                elif verb == "remove":
                    self.assertEqual(units, [inserted_on_host, second])
                else:
                    self.assertEqual((units[0], units[2], units[3]), (inserted_on_host, first, second))
                    self.assertEqual(units[1].at_percent, 9)
                self.assertEqual([entry for entry in next_moves.read_next_moves() if entry.group == "workers"],
                                 [worker])
                for entry in next_moves.read_next_moves():
                    self.assertNotIn(entry.id, output)

    def test_mac_positional_refusals_print_the_hosts_last_error_line_without_a_transport_wrapper(self) -> None:
        entry = next_moves.add_next_move("units", 1, "claude2")
        before = next_moves.next_moves_file().read_bytes()
        refusal = "next: units has 1 entries; position 3 is out of range"
        for arguments in (("move", "units", "1", "3"), ("remove", "units", "3"),
                          ("add", "units", "1", "claude2", "--at", "3")):
            with (self.subTest(arguments=arguments),
                  patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=send_role_map_command),
                  patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                      ["fixture ssh"], 1, stdout="", stderr=f"fixture diagnostic\n{refusal}\n\n")) as transport):
                code, output, error = self.run_cli("next", *arguments)
            self.assertNotEqual(code, 0)
            self.assertEqual((output, error), ("", refusal + "\n"))
            transport.assert_called_once()
            self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
            self.assertEqual(next_moves.read_next_moves(), (entry,))

    def test_mac_positional_transport_failures_keep_the_remote_verb_and_connection_error(self) -> None:
        for verb, arguments in (("move", ("move", "units", "1", "3")),
                                ("remove", ("remove", "units", "3")),
                                ("add", ("add", "units", "1", "claude2", "--at", "3"))):
            with (self.subTest(verb=verb),
                  patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=send_role_map_command),
                  patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                      ["fixture ssh"], 255, stdout="", stderr="fixture cannot connect\n")) as transport):
                code, output, error = self.run_cli("next", *arguments)
            self.assertNotEqual(code, 0)
            self.assertEqual((output, error), ("", f"next: remote {verb} failed: fixture cannot connect\n"))
            transport.assert_called_once()

    def test_next_cli_out_of_range_names_group_size_and_does_not_write(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        _ = next_moves.add_next_move("units", 1, "claude2")
        before = next_moves.next_moves_file().read_bytes()
        for arguments in (("move", "units", "2", "1"), ("move", "units", "1", "2"),
                          ("remove", "units", "2"), ("remove", "workers", "1"),
                          ("add", "units", "1", "claude2", "--at", "3")):
            with self.subTest(arguments=arguments):
                code, output, error = self.run_cli("next", *arguments)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, "")
                group = "workers" if "workers" in arguments else "units"
                self.assertIn(group, error)
                self.assertIn("0" if group == "workers" else "1", error)
                self.assertEqual(len(error.strip().splitlines()), 1)
                self.assertEqual(next_moves.next_moves_file().read_bytes(), before)

    def test_next_cli_refuses_ids_and_nonpositive_positions_without_changing_the_log(self) -> None:
        entry = next_moves.add_next_move("units", 1, "claude2")
        before = next_moves.next_moves_file().read_bytes()
        for arguments in (("remove", entry.id), ("remove", "units", entry.id),
                          ("move", "units", entry.id, "1"), ("remove", "units", "0"),
                          ("move", "units", "1", "-1"),
                          ("add", "units", "1", "claude2", "--at", "0")):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as error:
                try:
                    code = accounts.main(["next", *arguments])
                except SystemExit as refused:
                    code = refused.code
                self.assertNotEqual(code, 0)
                self.assertTrue(error.getvalue())
                self.assertEqual(next_moves.next_moves_file().read_bytes(), before)

    def test_next_refuses_unknown_accounts_groups_and_invalid_percent_without_storing_an_entry(self) -> None:
        self.login_directory("claude2", "target@example.invalid")
        with redirect_stderr(io.StringIO()) as parser_error:
            with self.assertRaises(SystemExit) as refused:
                _ = accounts.main(["next", "add", "unknown-group", "1", "claude2"])
        self.assertEqual(refused.exception.code, 2)
        self.assertIn("unknown-group", parser_error.getvalue())
        self.assertEqual(next_moves.read_next_moves(), ())
        for arguments in (("units", "1", "claude99"),
                          ("units", "-1", "claude2"), ("units", "101", "claude2"),
                          ("units", "nan", "claude2")):
            with self.subTest(arguments=arguments):
                code, output, error = self.run_cli("next", "add", *arguments)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, "")
                self.assertTrue(error)
                self.assertEqual(next_moves.read_next_moves(), ())

    def test_workers_next_cli_validates_codex_targets_and_lists_and_removes_both_destinations(self) -> None:
        self.write_note("codex2", "target@example.invalid")
        self.codex_login("target@example.invalid", self.home / ".codex2")
        with patch.object(accounts, "check_codex_target", wraps=accounts.check_codex_target) as check:
            code, output, error = self.run_cli("next", "add", "workers", "1", "codex2")
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(check.called)
        self.assertIs(cast(object, check.call_args.kwargs["repair"]), False)
        self.assertIn("workers 1:", output)
        self.assertIn("→ codex2", output)
        with patch.object(accounts, "check_codex_target", side_effect=AssertionError("Claude is not a Codex login")):
            code, output, error = self.run_cli("next", "add", "workers", "0", "claude")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("workers 2:", output)
        self.assertIn("→ claude", output)
        entries = next_moves.read_next_moves()
        code, listed, error = self.run_cli("next", "list")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("workers 1:", listed)
        self.assertIn("→ codex2", listed)
        self.assertIn("workers 2:", listed)
        self.assertIn("→ claude", listed)
        for entry in entries:
            self.assertNotIn(entry.id, listed)
            self.assertEqual(self.run_cli("next", "remove", "workers", "1")[0], 0)
        self.assertEqual(next_moves.read_next_moves(), ())

    def test_workers_next_cli_rejects_hold_unknown_account_and_remote_invalid_entry(self) -> None:
        for arguments in (("workers", "1", "claude", "--hold-minutes", "5"),
                          ("workers", "1", "codex99"), ("workers", "1", "claude2")):
            with self.subTest(arguments=arguments):
                code, output, error = self.run_cli("next", "add", *arguments)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, "")
                self.assertTrue(error)
                self.assertEqual(next_moves.read_next_moves(), ())
        entry = next_moves.WorkersMove("remote-invalid", 1, next_moves.CodexWorkersTarget("codex99"),
                                      datetime.now(timezone.utc))
        code, output, error = self.run_cli("next-write", next_moves.encode_next_moves((entry,)))
        self.assertNotEqual(code, 0)
        self.assertEqual(output, "")
        self.assertTrue(error)
        self.assertEqual(next_moves.read_next_moves(), ())

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_table_displays_both_groups_on_the_same_account_in_group_order(self) -> None:
        self.login_directory("claude2", "shared@example.invalid")
        groups = checked_groups_file(accounts.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text('{"showrunners": "claude2", "units": "claude2"}')
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        lines = output.splitlines()
        index = next(index for index, line in enumerate(lines) if "| claude2 " in line)
        self.assertEqual([cell.strip() for cell in lines[index].strip("|").split("|")][2], "units ✓ 0 (busy 0, idle 0, paused 0, exited 0)")
        self.assertEqual([cell.strip() for cell in lines[index + 1].strip("|").split("|")],
                         ["", "", "showrunners ✓ 0 (busy 0, idle 0, paused 0, exited 0)", "", "", "", "", "", ""])
        self.assertEqual([cell.strip() for cell in lines[index + 2].strip("|").split("|")],
                         ["", "", "producers ✓ (from showrunners) 0 (busy 0, idle 0, paused 0, exited 0)", "", "", "", "", "", ""])

    def test_board_shows_upcoming_moves_between_the_table_and_problems(self) -> None:
        _ = next_moves.add_next_move("units", 1, "claude4")
        _ = next_moves.add_next_move("showrunners", 1, "claude3", fallback_targets=("claude2",))
        _ = next_moves.add_next_move("workers", 1, "codex2")
        expected = next_moves.list_next_moves()
        before = next_moves.next_moves_file().read_bytes()
        reading = accounts.StatusReading((), ("Fixture problem.",), (), timezone.utc, datetime.now(timezone.utc))
        with patch.object(accounts, "_read_status", return_value=reading):
            code, output, error = self.run_cli()
        self.assertEqual((code, error), (0, ""))
        table, upcoming, problems = output.rstrip().split("\n\n", 2)
        self.assertTrue(table.startswith("| Folder"))
        self.assertEqual(upcoming + "\n\n" + problems,
                         "Upcoming moves:\n" + expected + "\n\nFixture problem.")
        with patch.object(accounts, "_read_status", return_value=reading):
            code, document, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(document)["upcoming_moves"], ["Upcoming moves:", *expected.splitlines()])
        self.assertEqual(next_moves.next_moves_file().read_bytes(), before)

    def test_board_shows_none_when_no_upcoming_moves_exist(self) -> None:
        reading = accounts.StatusReading((), ("Fixture problem.",), (), timezone.utc, datetime.now(timezone.utc))
        with patch.object(accounts, "_read_status", return_value=reading):
            code, output, error = self.run_cli()
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(output.endswith("\n\nUpcoming moves: none\n\nFixture problem.\n"))
        with patch.object(accounts, "_read_status", return_value=reading):
            code, document, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(document)["upcoming_moves"], ["Upcoming moves: none"])
        self.assertFalse(next_moves.next_moves_file().exists())

    def test_board_uses_upcoming_moves_from_the_role_map_without_another_fetch(self) -> None:
        reading = accounts.StatusReading((), ("Fixture problem.",), (), timezone.utc, datetime.now(timezone.utc))
        for lines in (("Upcoming moves:", "showrunners 1: at 1% → claude3, else claude2"),
                      ("Upcoming moves: none",), ()):
            for arguments in ((), ("status", "--stored", "--json")):
                with (self.subTest(lines=lines, arguments=arguments),
                      patch.object(accounts, "_read_status", return_value=reading),
                      patch.object(role_map, "is_role_map_host", return_value=False),
                      patch.object(role_map, "read_role_map", return_value=role_map.RoleMap({}, "codex1", upcoming_moves=lines)),
                      patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected second fetch")) as fetch):
                    code, output, error = self.run_cli(*arguments)
                self.assertEqual((code, error), (0, ""))
                fetch.assert_not_called()
                if arguments:
                    output = "\n".join(cast(accounts.StatusDocument, json.loads(output))["upcoming_moves"])
                expected = lines or ("Upcoming moves: unavailable; natedev unreachable",)
                self.assertIn("\n".join(expected), output)

    def json_status_fixture(self) -> tuple[datetime, datetime]:
        self.login_directory("claude2", "main@example.invalid")
        self.login_directory("claude3", "unit@example.invalid")
        self.write_note("claude1", "missing@example.invalid")
        self.assertEqual(accounts.setup("claude4"), [])
        for label, login in (("codex1", "workers@example.invalid"),
                             ("codex2", "startup@example.invalid"),
                             ("codex3", "unlimited@example.invalid")):
            self.write_note(label, login)
            self.codex_login(login, self.home / f".{label}")
        self.write_note("codex1", "workers@example.invalid", use_credits="off")
        groups = checked_groups_file(accounts.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text('{"units": "claude2", "showrunners": "claude3"}')
        configuration = accounts.accounts_config_file()
        configuration.parent.mkdir(parents=True, exist_ok=True)
        _ = configuration.write_text('{"workers": "codex1"}')
        read = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
        reset = read + timedelta(days=3)
        usage_store.save([
            self.reading("main@example.invalid", None, agent_accounts.Quota("Weekly", 29.4, reset)),
            self.reading("unit@example.invalid", None, agent_accounts.Quota("Weekly", 88, reset)),
            agent_accounts.Report("Codex", email="workers@example.invalid",
                quotas=[agent_accounts.Quota("Weekly", 100, reset)], credit_balance="13446.5"),
            agent_accounts.Report("Codex", email="unlimited@example.invalid",
                quotas=[agent_accounts.Quota("Weekly", 81, reset)], credit_balance="unlimited"),
        ], read)
        failed_home = self.home / ".codex2"
        self.codex_reads.return_value = agent_accounts.Report("Codex", problem="synthetic initialize timeout",
            codex_startup=agent_accounts.CodexStartupFailure(failed_home, "accounts.py setup codex2"))
        return read, reset

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_explains_empty_account_rows_in_the_table_and_json_without_login_addresses(self) -> None:
        self.write_note("claude1", "absent@example.invalid")
        self.write_note("claude2", "signed-out@example.invalid")
        self.correct_links(self.home / ".claude2")
        self.write_note("claude3", "unsafe@example.invalid")
        target = self.root / "unsafe-account"
        target.mkdir()
        (self.home / ".claude3").symlink_to(target, target_is_directory=True)
        self.write_note("codex1", "missing-codex@example.invalid")
        expected = [
            "claude1: not set up; no folder holds this account; run accounts.py setup claude1",
            f"claude2: not logged in; no readable sign-in is stored; run CLAUDE_CONFIG_DIR={shlex.quote(str(self.home / '.claude2'))} claude and /login",
            f"claude3: not logged in; no readable sign-in is stored; run CLAUDE_CONFIG_DIR={shlex.quote(str(self.home / '.claude3'))} claude and /login",
            "codex1: not set up; no folder holds this account; run accounts.py setup codex1",
        ]
        # Status must explain each empty row when the inventory has no diagnostics.
        readiness = accounts.account_directory_readiness
        def without_diagnostics(label: str) -> accounts.AccountDirectoryReadiness:
            return replace(readiness(label), problems=(), state_source=accounts.NoObservedStateCause())

        with patch.object(accounts, "account_directory_readiness", side_effect=without_diagnostics):
            code, table, error = self.run_cli("status", "--stored")
            self.assertEqual((code, error), (0, ""))
            code, output, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        problems = cast(list[str], json.loads(output)["problems"])
        for line in expected:
            self.assertEqual(problems.count(line), 1)
            self.assertEqual(table.splitlines().count("* " + line), 1)
        self.assertTrue(all(not problem.startswith("* ") for problem in problems))
        self.assertTrue(all("@" not in problem for problem in problems))

    def test_status_keeps_existing_folder_and_sign_in_reasons_without_duplicate_notes(self) -> None:
        self.write_note("claude2", "signed-out@example.invalid")
        directory = self.home / ".claude2"
        self.correct_links(directory)
        target = self.root / "unsafe-account"
        target.mkdir()
        (self.home / ".claude3").symlink_to(target, target_is_directory=True)
        self.write_note("codex1", "blocked@example.invalid")
        _ = (self.home / ".codex1").write_text("not a folder")
        expected = [
            f"claude2: not logged in; {directory} has no readable sign-in; run CLAUDE_CONFIG_DIR={shlex.quote(str(directory))} claude and /login",
            f"claude3: cannot use {self.home / '.claude3'}; {self.home / '.claude3'} is a link; use a real private directory; run accounts.py setup claude3",
            "codex1: cannot use ~/.codex1; ~/.codex1 is not a directory; use a real private directory; run accounts.py setup codex1",
        ]
        for arguments in (("status", "--stored"), ("status", "--stored", "--json")):
            with self.subTest(arguments=arguments):
                code, output, error = self.run_cli(*arguments)
                self.assertEqual((code, error), (0, ""))
                notes = (cast(list[str], json.loads(output)["problems"]) if "--json" in arguments
                         else output.split("\n\n", 2)[2].strip().splitlines())
                for line in expected:
                    self.assertEqual(notes.count(line), 1)
                self.assertFalse(any(note.startswith(("* claude2:", "* claude3:", "* codex1:")) for note in notes))

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_json_preserves_row_order_numeric_readings_roles_and_table_problems(self) -> None:
        read, reset = self.json_status_fixture()
        colors = {"claude1": "brown", "codex1": "#A0522D"}
        _ = (Path(os.environ["CONF_DIR"]) / "statusline.conf").write_text(
            "account.claude1=brown # comment\naccount.codex1=#A0522D\n")
        code, table, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        document = cast(dict[str, object], json.loads(output))
        self.assertEqual(set(document), {"accounts", "board", "problems", "session_inputs", "upcoming_moves"})
        rows = cast(list[dict[str, object]], document["accounts"])
        keys = {"label", "tool", "roles", "selected_roles", "role_counts", "sessions", "role_counts_by_machine", "weekly_left_percent", "resets_at", "login_ends_at", "credits", "use_credits", "read_at",
                "read_ok", "credits_in_use"}
        for row in rows:
            label = cast(str, row["label"])
            self.assertEqual(set(row), keys | ({"color"} if label in colors else set()))
            if label in colors:
                self.assertEqual(row["color"], colors[label])
        expected: list[tuple[str, str, list[str], float | None, str | None, float | str | None, bool, str | None]] = [
            ("claude1", "claude", [], None, None, None, False, None),
            ("claude2", "claude", ["units"], 70.6, reset.isoformat(), None, False, read.isoformat()),
            ("claude3", "claude", ["showrunners", "producers"], 12, reset.isoformat(), None, False, read.isoformat()),
            ("claude4", "claude", [], None, None, None, False, None),
            ("codex1", "codex", ["workers"], 0, reset.isoformat(), 13446.5, False, read.isoformat()),
            ("codex2", "codex", ["spare"], None, None, None, True, None),
            ("codex3", "codex", ["spare"], 19, reset.isoformat(), "unlimited", True, read.isoformat()),
        ]
        fields = ("label", "tool", "roles", "weekly_left_percent", "resets_at", "credits", "use_credits", "read_at")
        self.assertEqual([tuple(row[field] for field in fields) for row in rows], expected)
        self.assertEqual([row["read_ok"] for row in rows], [False, True, True, False, True, False, True])
        self.assertEqual([row["credits_in_use"] for row in rows], [False, False, False, False, True, False, False])
        notes = table.split("\n\n", 2)[2].strip().splitlines()
        self.assertIn("accounts.py setup codex2", "\n".join(notes))
        self.assertEqual(document["problems"], [note.removeprefix("* ") for note in notes])
        self.assertTrue(any(note.startswith("* ") for note in notes))
        for row in rows:
            self.assertNotIn("login", row)
            self.assertNotIn("@", json.dumps(row))
            self.assertNotIn(str(self.home), json.dumps(row))
            self.assertNotIn("~/.", json.dumps(row))

        _ = checked_groups_file(accounts.groups_file()).write_text('{"showrunners": "claude3", "units": "claude3"}')
        code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        changed = cast(list[dict[str, object]], json.loads(output)["accounts"])
        self.assertEqual([row["roles"] for row in changed[:4]], [[], [], ["units", "showrunners", "producers"], []])

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_real_codex_history_file_has_the_same_repair_line_in_the_table_and_json_problems(self) -> None:
        _ = self.json_status_fixture()
        history = self.home / ".codex1/history.jsonl"
        history.unlink(missing_ok=True)
        _ = history.write_text("fixture shared entry\n")
        repair_line = f"codex1: {history} is a real file; move it aside or merge it into ~/.codex"
        code, table, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        document = cast(accounts.StatusDocument, json.loads(output))
        self.assertIn(repair_line, table.splitlines())
        self.assertIn(repair_line, document["problems"])

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_json_and_table_refresh_the_same_stale_logins_once_each(self) -> None:
        self.login_directory("claude2", "stale@example.invalid")
        self.login_directory("claude3", "fresh@example.invalid")
        self.write_note("codex1", "codex@example.invalid")
        codex_home = self.home / ".codex1"
        self.codex_login("codex@example.invalid", codex_home)
        now = datetime.now(timezone.utc)
        reset = now + timedelta(days=3)
        stale = self.reading("stale@example.invalid", None, agent_accounts.Quota("Weekly", 90, reset))
        codex = agent_accounts.Report("Codex", email="codex@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 70, reset)], credit_balance="9")
        usage_store.save([stale, codex], now - timedelta(hours=2))
        usage_store.save([self.reading("fresh@example.invalid", None, agent_accounts.Quota("Weekly", 20, reset))], now)
        original = usage_store.store_file().read_bytes()
        self.live[accounts.account_dir("claude2")] = stale
        self.codex_reads.return_value = codex
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                _ = usage_store.store_file().write_bytes(original)
                self.live_reads.reset_mock()
                self.codex_reads.reset_mock()
                code, _, error = self.run_cli("status", *flags)
                self.assertEqual((code, error), (0, ""))
                self.live_reads.assert_called_once_with(accounts.account_dir("claude2"))
                self.codex_reads.assert_awaited_once_with(codex_home)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_stored_status_shows_old_readings_without_live_reads_subprocesses_or_network(self) -> None:
        self.login_directory("claude2", "old@example.invalid")
        self.write_note("codex1", "old-codex@example.invalid")
        self.codex_login("old-codex@example.invalid", self.home / ".codex1")
        read = datetime(2001, 1, 2, 3, 4, tzinfo=timezone.utc)
        reset = datetime(2040, 1, 1, tzinfo=timezone.utc)
        usage_store.save([
            self.reading("old@example.invalid", None, agent_accounts.Quota("Weekly", 35, reset)),
            agent_accounts.Report("Codex", email="old-codex@example.invalid",
                quotas=[agent_accounts.Quota("Weekly", 75, reset)], credit_balance="12"),
        ], read)
        before = usage_store.store_file().read_bytes()
        with (patch.object(agent_accounts, "claude_live", side_effect=AssertionError("stored Claude live read")),
              patch.object(accounts, "_codex_live", side_effect=AssertionError("stored Codex live read")),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("stored ssh")),
              patch.object(subprocess, "run", side_effect=AssertionError("stored subprocess")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("stored Popen"))):
            code, output, error = self.run_cli("status", "--json", "--stored")
            self.assertEqual((code, error), (0, ""))
            document = cast(accounts.StatusDocument, json.loads(output))
            self.assertEqual(sum("usage reading is old" in problem for problem in document["problems"]), 2)
            self.assertEqual(sum("credits reading is old" in problem for problem in document["problems"]), 1)
            rows = cast(list[dict[str, object]], json.loads(output)["accounts"])
            self.assertEqual([row["weekly_left_percent"] for row in rows], [65, 25])
            self.assertEqual([row["read_at"] for row in rows], [read.isoformat(), read.isoformat()])
            code, table, error = self.run_cli("status", "--stored")
            self.assertEqual((code, error), (0, ""))
        self.assertIn("65%", table)
        self.assertIn("25%", table)
        self.assertIn(read.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%H:%M %Z"), table)
        self.assertEqual(usage_store.store_file().read_bytes(), before)

    def test_status_rejects_json_detail_and_the_removed_login_option(self) -> None:
        for flags in (("--json", "--detail"), ("--with-login",), ("--json", "--with-login")):
            with (self.subTest(flags=flags), redirect_stdout(io.StringIO()) as output,
                  redirect_stderr(io.StringIO()) as error):
                with self.assertRaises(SystemExit) as refused:
                    _ = accounts.main(["status", *flags])
            self.assertEqual(refused.exception.code, 2)
            self.assertEqual(output.getvalue(), "")
            self.assertIn("error:", error.getvalue())
            if "--with-login" in flags:
                self.assertIn("unrecognized arguments: --with-login", error.getvalue())

    def test_codex_setup_requires_its_note_before_creating_a_home(self) -> None:
        result, stdout, stderr = self.run_cli("setup", "codex1")
        self.assertNotEqual(result, 0)
        self.assertIn("codex1", stderr)
        self.assertIn("note", stderr.lower())
        self.assertEqual(stdout, "")
        self.assertFalse((self.home / ".codex1").exists())
        self.codex_reads.assert_not_awaited()

    def test_codex_setup_refuses_a_login_already_held_by_the_default_home(self) -> None:
        self.write_note("codex2", "workers@example.invalid")
        self.codex_login("WORKERS@example.invalid")
        default = self.home / ".codex"
        authentication = (default / "auth.json").read_bytes()
        entries = set(self.home.iterdir())

        problems = accounts.setup("codex2")

        self.assertEqual(len(problems), 1)
        self.assertIn("codex2", problems[0])
        self.assertIn("~/.codex", problems[0])
        self.assertIn("two homes on one login break token refresh", problems[0])
        self.assertEqual(self.run_cli("setup", "codex2"), (1, "", problems[0] + "\n"))
        self.assertFalse((self.home / ".codex2").exists())
        self.assertEqual(set(self.home.iterdir()), entries)
        self.assertEqual((default / "auth.json").read_bytes(), authentication)
        self.codex_reads.assert_not_awaited()

    def test_codex_setup_duplicate_login_refusal_preserves_an_existing_home(self) -> None:
        self.write_note("codex2", "workers@example.invalid")
        self.codex_login("workers@example.invalid")
        default = self.home / ".codex"
        _ = (default / "config.toml").write_text("shared config")
        home = self.home / ".codex2"
        home.mkdir(mode=0o755)
        _ = (home / "config.toml").write_text("own config")
        before = home.stat().st_mode

        result, stdout, stderr = self.run_cli("setup", "codex2")

        self.assertEqual((result, stdout), (1, ""))
        self.assertIn("~/.codex already holds", stderr)
        self.assertEqual(home.stat().st_mode, before)
        self.assertEqual({entry.name for entry in home.iterdir()}, {"config.toml"})
        self.assertFalse((home / "config.toml").is_symlink())
        self.assertEqual((home / "config.toml").read_text(), "own config")
        self.assertEqual((default / "config.toml").read_text(), "shared config")

    def test_codex_setup_refuses_a_login_held_by_a_numbered_or_custom_home(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        for name in (".codex3", "custom-codex"):
            with self.subTest(home=name):
                other = self.home / name
                self.codex_login("spare@example.invalid", other)
                with patch.dict(os.environ, {"CODEX_HOME": str(other)}):
                    result, stdout, stderr = self.run_cli("setup", "codex1")
                self.assertEqual((result, stdout), (1, ""))
                self.assertIn(f"~/{name} already holds", stderr)
                self.assertFalse((self.home / ".codex1").exists())
                (other / "auth.json").unlink()
                other.rmdir()

    def test_codex_setup_links_existing_shared_entries_and_preserves_default_identity(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        self.codex_login("workers@example.invalid")
        default = self.home / ".codex"
        directories = {"skills", "rules", "plugins", "sessions", "archived_sessions"}
        for name in EXPECTED_CODEX_SHARED:
            source = default / name
            if name in directories:
                source.mkdir()
                _ = (source / "entry").write_text(name)
            else:
                _ = source.write_text(name)
        for name in ("state_5.sqlite", "installation_id", "version.json"):
            _ = (default / name).write_text("own state")
        before = (default / "auth.json").read_bytes()

        result, stdout, stderr = self.run_cli("setup", "codex1")

        self.assertEqual((result, stderr), (0, ""))
        self.assertIn(f"env CODEX_HOME={shlex.quote(str(self.home / '.codex1'))} codex login", stdout)
        home = self.home / ".codex1"
        self.assertTrue(home.is_dir())
        self.assertFalse(home.is_symlink())
        self.assertEqual(home.stat().st_mode & 0o777, 0o700)
        self.assertEqual({entry.name for entry in home.iterdir()}, set(EXPECTED_CODEX_SHARED))
        for name in EXPECTED_CODEX_SHARED:
            self.assertTrue((home / name).is_symlink(), name)
            self.assertEqual((home / name).resolve(), default / name)
        self.assertEqual((default / "auth.json").read_bytes(), before)
        self.codex_reads.assert_not_awaited()

    def test_codex_setup_omits_missing_shared_targets_and_keeps_existing_links(self) -> None:
        self.write_note("codex2", "spare@example.invalid")
        default = self.home / ".codex"
        default.mkdir()
        _ = (default / "config.toml").write_text("config")
        self.assertEqual(self.run_cli("setup", "codex2")[0], 0)
        home = self.home / ".codex2"
        linked = home / "config.toml"
        before = linked.lstat()
        self.codex_login("spare@example.invalid", home)
        authentication = (home / "auth.json").read_bytes()

        self.assertEqual(self.run_cli("setup", "codex2")[0], 0)

        self.assertEqual(linked.lstat().st_ino, before.st_ino)
        self.assertEqual(linked.lstat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual((home / "auth.json").read_bytes(), authentication)
        folders = {"skills", "rules", "plugins", "sessions", "archived_sessions"}
        self.assertEqual({entry.name for entry in home.iterdir()},
                         {"config.toml", "auth.json", *folders, "history.jsonl", "session_index.jsonl"})
        self.assertEqual({entry.name for entry in default.iterdir()}, {"config.toml", *folders})
        for name in ("history.jsonl", "session_index.jsonl"):
            self.assertTrue((home / name).is_symlink())
            self.assertEqual(os.readlink(home / name), str(default / name))

    def test_codex_setup_refuses_an_occupied_real_file_but_merges_a_disjoint_folder(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        default = self.home / ".codex"
        default.mkdir()
        _ = (default / "config.toml").write_text("shared")
        (default / "skills").mkdir()
        _ = (default / "hooks.json").write_text("shared hooks")
        home = self.home / ".codex1"
        home.mkdir(mode=0o700)
        _ = (home / "config.toml").write_text("own config")
        (home / "skills").mkdir()
        _ = (home / "skills" / "own").write_text("own skills")

        result, stdout, stderr = self.run_cli("setup", "codex1")

        self.assertNotEqual(result, 0)
        self.assertIn("config.toml", stderr)
        self.assertNotIn(f"{home / 'skills'} is a real file", stderr)
        self.assertIn("merged", stderr)
        self.assertEqual(stdout, "")
        self.assertEqual((home / "config.toml").read_text(), "own config")
        self.assertTrue((home / "skills").is_symlink())
        self.assertEqual((home / "skills" / "own").read_text(), "own skills")
        self.assertEqual((home / "hooks.json").resolve(), default / "hooks.json")

    def test_codex_check_accepts_own_state_files_and_matching_login(self) -> None:
        self.write_note("codex1", "SPARE@example.invalid")
        self.codex_login("spare@example.invalid", self.home / ".codex1")
        home = self.home / ".codex1"
        for stem in ("state_5", "thread_history_1", "goals_1", "logs_2", "queue_1", "memories_1"):
            for suffix in (".sqlite", ".sqlite-wal", ".sqlite-shm"):
                _ = (home / f"{stem}{suffix}").write_text("own database")
        for name in ("app-server-control", "app-server-daemon", "cache", "tmp", "shell_snapshots", "packages"):
            (home / name).mkdir()
        for name in ("installation_id", "version.json"):
            _ = (home / name).write_text("own state")

        self.assertEqual(self.run_cli("check", "codex1"), (0, "", ""))
        self.codex_reads.assert_not_awaited()

    def test_codex_check_reports_links_and_login_mismatch_but_not_unknown_entries(self) -> None:
        self.write_note("codex1", "expected@example.invalid")
        self.codex_login("other@example.invalid", self.home / ".codex1")
        default = self.home / ".codex"
        default.mkdir()
        for name in ("config.toml", "hooks.json", "AGENTS.md"):
            _ = (default / name).write_text("shared")
        home = self.home / ".codex1"
        _ = (home / "config.toml").symlink_to(self.root / "missing")
        _ = (home / "hooks.json").write_text("replacement")
        wrong = self.root / "other.md"
        _ = wrong.write_text("other")
        _ = (home / "AGENTS.md").symlink_to(wrong)
        _ = (home / "unknown-entry").write_text("own")

        result, stdout, stderr = self.run_cli("check", "codex1")

        self.assertNotEqual(result, 0)
        self.assertEqual(stderr, "")
        for detail in ("config.toml", "hooks.json", "AGENTS.md", "other@example.invalid", "codex1"):
            self.assertIn(detail, stdout)
        self.assertNotIn("unknown-entry", stdout)
        self.assertEqual((home / "hooks.json").read_text(), "replacement")
        self.codex_reads.assert_not_awaited()

    def test_codex_check_reports_one_login_in_default_and_another_numbered_home(self) -> None:
        self.write_note("codex1", "same@example.invalid")
        self.write_note("codex2", "same@example.invalid")
        for name in (".codex", ".codex1", ".codex2"):
            self.codex_login("SAME@example.invalid", self.home / name)

        result, stdout, stderr = self.run_cli("check", "codex1")

        self.assertNotEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertIn("~/.codex", stdout)
        self.assertIn("~/.codex2", stdout)
        self.assertIn("same@example.invalid", stdout.lower())

    def test_codex_check_reports_missing_home_and_logged_out_home(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        result, stdout, stderr = self.run_cli("check", "codex1")
        self.assertNotEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertIn("~/.codex1", stdout)
        self.assertFalse((self.home / ".codex1").exists())
        (self.home / ".codex1").mkdir(mode=0o700)

        result, stdout, stderr = self.run_cli("check", "codex1")

        self.assertNotEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertIn("not logged in", stdout.lower())

    def test_status_has_one_codex_row_per_home_then_only_unheld_missing_notes(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        for label, login in (("codex1", "main-codex@example.invalid"), ("codex2", "spare@example.invalid"),
                             ("codex3", "missing@example.invalid"), ("codex4", "unheld@example.invalid")):
            self.write_note(label, login)
        self.codex_login("MAIN-CODEX@example.invalid")
        self.codex_login("spare@example.invalid", self.home / ".codex2")
        self.codex_login("unknown@example.invalid", self.home / ".codex4")
        (self.home / ".codex10").mkdir()

        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"workers": "codex1"}')
        rows = self.status_rows()[1:]

        self.assertEqual([row[:3] for row in rows], [
            ("~/.codex", "codex1", "workers ✓ 0 (busy 0, idle 0, paused 0, exited 0)"),
            ("~/.codex2", "codex2", "spare"),
            ("~/.codex4", "~/.codex4", "spare"),
            ("~/.codex10", "~/.codex10", "spare"),
            ("~/.codex3", "codex3", "—"),
        ])

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_reports_a_not_set_up_codex_account_when_its_home_is_a_file(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        home = self.home / ".codex1"
        _ = home.write_text("obstruction")

        self.assertIn(("~/.codex1", "codex1", "—"),
                      [row[:3] for row in self.status_rows()])
        result, stdout, stderr = self.run_cli("status")
        self.assertEqual((result, stderr), (0, ""))
        problems = stdout.split("\n\n", 1)[1]
        self.assertIn("~/.codex1 is not a directory", problems)
        self.assertEqual(home.read_text(), "obstruction")
        self.codex_reads.assert_not_awaited()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_reports_a_not_set_up_codex_account_when_its_home_is_a_dangling_link(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        home = self.home / ".codex1"
        target = self.root / "missing-home"
        home.symlink_to(target)

        self.assertIn(("~/.codex1", "codex1", "—"),
                      [row[:3] for row in self.status_rows()])
        result, stdout, stderr = self.run_cli("status")
        self.assertEqual((result, stderr), (0, ""))
        problems = stdout.split("\n\n", 1)[1]
        self.assertIn("~/.codex1 is a link", problems)
        self.assertEqual(os.readlink(home), str(target))
        self.assertFalse(target.exists())
        self.codex_reads.assert_not_awaited()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_logged_out_numbered_home_names_the_account_to_sign_in(self) -> None:
        self.write_note("codex1", "spare@example.invalid")
        (self.home / ".codex1").mkdir(mode=0o700)
        rows = self.status_rows()
        row = next(row for row in rows if row[0] == "~/.codex1")
        self.assertEqual(row[:3], ("~/.codex1", "~/.codex1", "spare"))
        report = self.run_cli("status")[1]
        self.assertIn("codex1", report.split("\n\n", 1)[1])
        self.assertIn("sign in", report.split("\n\n", 1)[1].lower())
        self.assertEqual(accounts.codex_home_label(self.home / ".codex1"), "~/.codex1")

    def test_status_assigns_workers_to_the_selected_codex_home(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_note("codex1", "spare@example.invalid")
        self.codex_login("default@example.invalid")
        selected = self.home / ".codex1"
        self.codex_login("spare@example.invalid", selected)
        self.assertEqual(self.run_cli("set-role", "workers", "codex1"), (0, "", ""))
        with patch.dict(os.environ, {"CODEX_HOME": str(selected)}):
            rows = self.status_rows()[1:]
        self.assertEqual([row[2] for row in rows], ["spare", "workers ✓ 0 (busy 0, idle 0, paused 0, exited 0)"])
        self.assertEqual([row[0] for row in rows], ["~/.codex", "~/.codex1"])

    def test_status_reads_each_stale_codex_home_and_saves_both_readings(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_note("codex2", "spare@example.invalid")
        default = self.home / ".codex"
        spare = self.home / ".codex2"
        self.codex_login("workers@example.invalid", default)
        self.codex_login("spare@example.invalid", spare)
        later = datetime.now(timezone.utc) + timedelta(days=3)
        reports = {
            default: agent_accounts.Report("Codex", email="workers@example.invalid",
                quotas=[agent_accounts.Quota("Weekly", 20, later)], credit_balance="7"),
            spare: agent_accounts.Report("Codex", email="spare@example.invalid",
                quotas=[agent_accounts.Quota("Weekly", 95, later)], credit_balance="11"),
        }
        self.codex_reads.side_effect = reports.__getitem__

        first = self.status_rows()[1:]
        second = self.status_rows()[1:]

        self.assertEqual([row[3] for row in first], ["80%", "5%"])
        self.assertEqual([row[6] for row in first], ["7", "11"])
        self.assertEqual(first, second)
        self.assertCountEqual(self.codex_reads.await_args_list, [call(default), call(spare)])
        stored = usage_store.load()
        workers_usage = stored[usage_store.key("Codex", "workers@example.invalid")]
        spare_usage = stored[usage_store.key("Codex", "spare@example.invalid")]
        if "weekly" not in workers_usage or "weekly" not in spare_usage:
            self.fail("Both signed-in homes must save their weekly readings")
        self.assertEqual(workers_usage["weekly"]["left"], 80)
        self.assertEqual(spare_usage["weekly"]["left"], 5)

    def test_status_reads_only_the_codex_home_with_an_old_reading(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_note("codex1", "spare@example.invalid")
        default = self.home / ".codex"
        spare = self.home / ".codex1"
        self.codex_login("workers@example.invalid", default)
        self.codex_login("spare@example.invalid", spare)
        now = datetime.now(timezone.utc)
        later = now + timedelta(days=3)
        fresh = agent_accounts.Report("Codex", email="workers@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 20, later)], credit_balance="7")
        old = agent_accounts.Report("Codex", email="spare@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 70, later)], credit_balance="11")
        usage_store.save([old], now - timedelta(minutes=11))
        usage_store.save([fresh], now - timedelta(minutes=1))
        self.codex_reads.return_value = agent_accounts.Report("Codex", email="spare@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 95, later)], credit_balance="13")

        rows = self.status_rows()[1:]

        self.codex_reads.assert_awaited_once_with(spare)
        self.assertEqual([row[3] for row in rows], ["80%", "5%"])
        self.assertEqual([row[6] for row in rows], ["7", "13"])

    def test_stale_credits_are_named_and_refreshed_even_with_a_recent_weekly_reading(self) -> None:
        self.write_note("codex1", "credits@example.invalid")
        home = self.home / ".codex1"
        self.codex_login("credits@example.invalid", home)
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=15)
        reset = now + timedelta(days=3)
        usage_store.save([agent_accounts.Report("Codex", email="credits@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 100, reset)], credit_balance="12345")], old)
        stored = usage_store.load()
        usage = stored[usage_store.key("Codex", "credits@example.invalid")]
        if "weekly" not in usage:
            self.fail("fixture must save its weekly reading")
        usage["weekly"]["at"] = now.isoformat()
        _ = usage_store.store_file().write_text(json.dumps(stored))
        code, output, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        document = cast(accounts.StatusDocument, json.loads(output))
        self.assertTrue(any("credits reading is old" in problem for problem in document["problems"]))
        row = document["accounts"][0]
        self.assertIs(row["read_ok"], False)
        self.assertIsNone(row["credits"])
        self.assertFalse(row["credits_in_use"])
        code, table, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        self.assertIn(f"stale since {old:%Y-%m-%d %H:%M %Z}", table)
        self.assertNotIn("12,345", table)
        self.codex_reads.assert_not_awaited()
        self.codex_reads.return_value = agent_accounts.Report("Codex", email="credits@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 100, reset)], credit_balance="9")
        code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(cast(accounts.StatusDocument, json.loads(output))["accounts"][0]["credits"], 9)
        self.codex_reads.assert_awaited_once_with(home)

    def test_status_keeps_the_credit_time_when_the_weekly_reading_advances(self) -> None:
        self.write_note("codex1", "credits@example.invalid")
        self.codex_login("credits@example.invalid", self.home / ".codex1")
        weekly_at = datetime.now(timezone.utc).replace(microsecond=0)
        credit_at = weekly_at - timedelta(minutes=5)
        reset = weekly_at + timedelta(days=1)
        report = agent_accounts.Report("Codex", email="credits@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 100, reset)], credit_balance="1100")
        usage_store.save([report], credit_at)
        usage_store.save([replace(report, credit_balance=None)], weekly_at)

        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        row = next(row for row in reading.rows if row.label == "codex1")
        self.assertEqual((row.read_at, row.credit_read_at, row.credits), (weekly_at, credit_at, 1100))
        self.codex_reads.assert_not_awaited()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_detail_prints_codex_check_problems_below_the_table(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_note("codex1", "spare@example.invalid")
        self.codex_login("spare@example.invalid", self.home / ".codex1")
        self.assertNotIn("unclassified entries", self.run_cli("status")[1])
        _ = (self.home / ".codex1" / "unclassified-item").write_text("own")

        result, stdout, stderr = self.run_cli("--detail")

        self.assertEqual((result, stderr), (0, ""))
        table, problems = stdout.split("\n\n", 1)
        self.assertIn("~/.codex1", table)
        self.assertNotIn("unclassified-item", table)
        self.assertIn("~/.codex1", problems)
        self.assertIn("unclassified-item", problems)

    def test_status_keeps_the_last_good_reading_when_the_service_refuses_a_read(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        now = datetime.now(timezone.utc)
        read = now - timedelta(minutes=45)
        usage_store.save([self.reading(
            "main@example.invalid",
            # This 5-hour window has ended since it was read.
            agent_accounts.Quota("5-hour", 80.0, now - timedelta(minutes=5)),
            agent_accounts.Quota("Weekly", 25.0, now + timedelta(days=2)),
        )], read)
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report(
            "Claude", email="main@example.invalid",
            quota_problem="Weekly quota: unavailable (HTTP 429; try Claude /usage)",
        )

        rows = self.status_rows()

        self.assertEqual(rows[0][3], "75%")
        self.assertEqual(rows[0][7], failed_read_cell(read))
        # claude3 has no good reading. Its failed attempt still gets a star.
        self.assertEqual(rows[1][2:], ("", *("unavailable",) * 2, "—", "—", "—*", "—"))
        self.assertEqual(self.live_reads.call_count, 2)

    def test_usage_only_selection_reads_local_accounts_without_repairs_or_sessions(self) -> None:
        from scripts.message import sessions

        self.login_directory("claude2", "desktop@example.invalid")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with (patch.object(sessions, "live_sessions", side_effect=AssertionError("live session inventory")),
              patch.object(accounts, "_shared_repair_problems", side_effect=AssertionError("shared link repair")),
              patch.object(subprocess, "run", side_effect=AssertionError("external process"))):
            selection = accounts.claude_account_selection(usage_only=True)
        self.assertEqual([named.label for named in selection.named_accounts], ["claude2"])
        self.assertEqual(selection.live_directories, ())
        self.assertEqual(selection.live_logins, frozenset())
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_a_refresh_without_session_credentials_keeps_a_good_reading_but_marks_its_age(self) -> None:
        self.login_directory("claude2", "desktop@example.invalid")
        at = datetime.now(timezone.utc) - timedelta(minutes=20)
        usage_store.save([agent_accounts.Report("Claude", email="desktop@example.invalid",
            source=agent_accounts.ClaudeDirectorySource(accounts.account_dir("claude2")),
            quotas=[agent_accounts.Quota("Weekly", 25, at + timedelta(days=1))],
            usage_read_outcome=agent_accounts.UsageReadOutcome.OK)], at)
        before = usage_store.store_file().read_bytes()
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report("Claude",
            problem="Login credentials unavailable in this session",
            usage_read_outcome=agent_accounts.UsageReadOutcome.CREDENTIALS_UNAVAILABLE)
        code, output, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        row = next(line for line in output.splitlines() if line.startswith("| ~/.claude2"))
        self.assertIn("75%", row)
        self.assertNotIn("*", row)
        self.assertNotIn("the usage read failed", output)
        self.assertNotIn("next try", output)
        self.assertEqual(usage_store.store_file().read_bytes(), before)
        code, document, error = self.run_cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        rows = cast(list[dict[str, object]], json.loads(document)["accounts"])
        held = next(item for item in rows if item["label"] == "claude2")
        self.assertIs(held["read_ok"], False)
        self.assertEqual(held["weekly_left_percent"], 75)
        self.assertEqual(usage_store.store_file().read_bytes(), before)
        self.assertEqual(self.live_reads.call_count, 2)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_stored_status_read_failures_and_old_readings_reach_board_problems(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=15)
        cases = (
            (agent_accounts.UsageReadOutcome.STALE_TOKEN, "login token expired"),
            (agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN, "no login token"),
            (agent_accounts.UsageReadOutcome.REFUSED_401, "the usage service did not accept this login"),
            (agent_accounts.UsageReadOutcome.RATE_LIMITED_429, "the usage service is busy"),
            (agent_accounts.UsageReadOutcome.CREDENTIALS_UNAVAILABLE, "login credentials unavailable in this session"),
            (agent_accounts.UsageReadOutcome.ERROR, "the usage read failed"),
            (agent_accounts.UsageReadOutcome.OK, "usage reading is old"),
            (agent_accounts.UsageReadOutcome.HELD, "usage reading is old"),
        )
        for outcome, cause in cases:
            with self.subTest(outcome=outcome):
                usage = usage_store.StoredUsage(read_outcome=outcome, attempt_outcome=outcome,
                    attempted_at=now.isoformat(), weekly=usage_store.StoredWindow(left=75,
                        at=old.isoformat(), resets=(now + timedelta(days=1)).isoformat()))
                with usage_store.read_lock():
                    usage_store.write({"idle@example.invalid": usage})
                code, output, error = self.run_cli("status", "--stored", "--json")
                self.assertEqual((code, error), (0, ""))
                document = cast(accounts.StatusDocument, json.loads(output))
                self.assertTrue(any(cause in problem for problem in document["problems"]))
                self.assertIs(document["accounts"][0]["read_ok"], False)
                self.assertEqual(document["accounts"][0]["read_at"], old.isoformat())
                code, table, error = self.run_cli("status", "--stored")
                self.assertEqual((code, error), (0, ""))
                self.assertIn(cause, table)
        self.live_reads.assert_not_called()

    def test_login_renewal_uses_a_quiet_probe_and_keeps_the_new_reading(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report("Claude",
            email="idle@example.invalid", usage_read_outcome=agent_accounts.UsageReadOutcome.OK,
            quotas=[agent_accounts.Quota("Weekly", 10, datetime.now(timezone.utc) + timedelta(days=1))])
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"private", b"private")) as probe:
            self.assertEqual(accounts.renew_login("claude2"), accounts.LoginRenewed())
        probe.assert_called_once_with([str(accounts.SCRIPTS / "lib/py"), str(accounts.SCRIPTS / "accounts" / "accounts.py"),
            "exec", "--probe", "claude2", "-p", "hello"], cwd="/tmp", stdin=subprocess.DEVNULL,
            timeout=120, capture_output=True)
        self.live_reads.assert_called_once_with(accounts.account_dir("claude2"))
        self.assertEqual(usage_store.latest_read_outcome(usage_store.load()["idle@example.invalid"]),
                         agent_accounts.UsageReadOutcome.OK)

    def test_login_renewal_fails_without_exposing_probe_output(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        failures = (
            (subprocess.TimeoutExpired("probe", 120, output=b"private"), "timed out after 120 s"),
            (OSError("private"), "probe could not start"),
        )
        for error, detail in failures:
            with self.subTest(detail=detail), patch.object(subprocess, "run", side_effect=error):
                self.assertEqual(accounts.renew_login("claude2"), accounts.LoginRenewalFailed(detail))
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 7, b"private", b"private")):
            self.assertEqual(accounts.renew_login("claude2"), accounts.LoginRenewalFailed("probe exited with status 7"))
        self.live_reads.assert_not_called()
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report("Claude",
            email="idle@example.invalid", usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            self.assertEqual(accounts.renew_login("claude2"),
                             accounts.LoginRenewalFailed("usage still shows an expired login"))
        self.live[accounts.account_dir("claude2")].usage_read_outcome = agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            self.assertEqual(accounts.renew_login("claude2"),
                             accounts.LoginRenewalFailed("usage still shows no login token"))

    def test_a_probe_refused_by_the_weekly_credit_check_is_not_a_failed_renewal(self) -> None:
        _ = self.seed_claude_credit_check()
        code, _, reason = self.run_cli("exec", "--probe", "claude3", "-p", "hello")
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], code, b"private output", b"private detail\n" + reason.encode())) as probe:
            self.assertEqual(accounts.renew_login("claude3"), accounts.LoginProbeRefused(reason.rstrip("\n")))
        probe.assert_called_once()
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_missing_login_token_status_with_and_without_a_failed_probe_on_both_machines(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        at = datetime(2026, 10, 22, 15, 11, tzinfo=timezone.utc)
        usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
            usage_read_outcome=agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN)], at)
        for platform in ("darwin", "linux"):
            for failed in (False, True):
                path = accounts.login_renewals_file()
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = path.write_text(json.dumps({"claude2": {"at": at.isoformat(), "outcome": "failed",
                    "detail": "probe exited with status 7"}} if failed else {}))
                detail = ("a probe session at 08:11 failed; login state unknown" if failed
                          else "no login token; start a session on it")
                for flags in ((), ("--json",)):
                    with self.subTest(platform=platform, failed=failed, flags=flags), patch.object(sys, "platform", platform):
                        code, output, error = self.run_cli("status", "--stored", *flags)
                        self.assertEqual((code, error), (0, ""))
                        self.assertIn(f"claude2: usage unavailable; {detail}", output)
                        self.assertNotIn("Run claude2 login in a terminal.", output)
                        self.assertNotIn("next try", output)
                        self.assertNotIn("next notes pass", output)
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_damaged_login_renewal_state_reads_empty_and_status_renders(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
            usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)], datetime.now(timezone.utc))
        path = accounts.login_renewals_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        for damaged in ('{"claude2":', '[]', '{"claude2": {}}',
                        '{"claude2": {"at": "bad", "outcome": "failed", "detail": "failed"}}',
                        '{"claude2": {"at": "2026-10-22T12:00:00", "outcome": "failed", "detail": "failed"}}'):
            with self.subTest(damaged=damaged):
                _ = path.write_text(damaged)
                self.assertEqual(accounts.login_renewal_attempts(), {})
                for arguments in (("status", "--stored"), ("status", "--stored", "--json")):
                    code, output, error = self.run_cli(*arguments)
                    self.assertEqual((code, error), (0, ""))
                    self.assertIn("login token expired; start a session on it", output)
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_expired_login_note_names_the_failed_probe_in_table_and_json(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        at = datetime(2026, 10, 22, 15, 11, tzinfo=timezone.utc)
        usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
            usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN,
            login_ends_at=agent_accounts.LoginEndKnown(at - timedelta(minutes=11)))], at)
        path = accounts.login_renewals_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"claude2": {"at": at.isoformat(), "outcome": "failed", "detail": "probe exited with status 7"}}))
        note = ("claude2: usage unavailable; login ended at 10-22 08:00; a probe session at 08:11 failed; "
                "Run claude2 login in a terminal.")
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("* " + note, output)
        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertIn("* " + note, reading.hand_steps)
        code, output, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertIn(note, cast(list[str], cast(dict[str, object], json.loads(output))["problems"]))
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_failed_login_probe_keeps_unknown_and_future_ends_out_of_hand_steps(self) -> None:
        login = "idle@example.invalid"
        self.login_directory("claude2", login)
        now = datetime.now(timezone.utc)
        path = accounts.login_renewals_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        attempt = accounts.LoginRenewalAttempt(now, accounts.LoginRenewalFailed("timed out"))
        _ = path.write_text(json.dumps({"claude2": accounts.login_renewal_record(attempt)}))
        for outcome in (agent_accounts.UsageReadOutcome.STALE_TOKEN, agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN):
            for end in (agent_accounts.LoginEndUnknown(), agent_accounts.LoginEndKnown(now + timedelta(days=1))):
                with self.subTest(outcome=outcome, end=end):
                    usage_store.save([agent_accounts.Report("Claude", email=login, login_ends_at=end,
                        usage_read_outcome=outcome)], now)
                    reading = accounts.read_status(source=accounts.StoredUsageOnly())
                    note = next(note for note in reading.notes if "failed; login state unknown" in note)
                    assert isinstance(note, status_note.StatusNote)
                    self.assertTrue(note.login_state_unknown)
                    faults = account_faults.faults(reading.notes, reading.hand_steps, mac_off=False)
                    self.assertNotIn(note.removeprefix("* "), [fault.note for fault in faults])
                    self.assertFalse(any("claude2 login" in note for note in (*reading.notes, *reading.hand_steps)))
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_explicit_probe_expiry_is_a_hand_step_without_a_stored_end(self) -> None:
        login = "idle@example.invalid"
        self.login_directory("claude2", login)
        now = datetime.now(timezone.utc)
        usage_store.save([agent_accounts.Report("Claude", email=login,
            usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)], now)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, b"Login expired. Please run /login.\n", b"private detail")) as probe:
            lines = refusal_watch.renew_expired_logins(now, False)
        probe.assert_called_once()
        self.assertEqual(lines, ["claude2 login renewal failed: login expired"])
        self.assertEqual(accounts.login_renewal_attempts()["claude2"].result, accounts.LoginProbeExpired(login=login))
        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertIn("* claude2: usage unavailable; the probe reports an expired login; "
                      + "Run claude2 login in a terminal.", reading.hand_steps)
        self.live_reads.assert_not_called()

    def test_probe_and_relay_distinguish_expiry_from_authentication_failure(self) -> None:
        from scripts.message import send
        from scripts.whoami.mac_fallback_token import RelayLogin

        login = "idle@example.invalid"
        self.login_directory("claude2", login)
        for message, expected_probe in (
            ("Login reached its time limit. Please run /login.", accounts.LoginProbeExpired(login)),
            ("API Error: 401 Unauthorized", accounts.LoginRenewalFailed("probe exited with status 1")),
        ):
            with self.subTest(message=message), patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 1, b"", message.encode())):
                self.assertEqual(accounts.renew_login("claude2"), expected_probe)
                events = (
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "started"}]}},
                    {"type": "result", "is_error": True, "result": message},
                )
                response = send.RelayTransportResponse(1, "\n".join(map(json.dumps, events)),
                    "", "fixture", send.RelayRequestNotForwarded())
                self.assertEqual(send._relay_token_login(response), RelayLogin.FAILED)  # pyright: ignore[reportPrivateUsage]
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_newer_future_login_end_supersedes_probe_expiry(self) -> None:
        login = "idle@example.invalid"
        self.login_directory("claude2", login)
        now = datetime.now(timezone.utc)
        old_end = agent_accounts.LoginEndKnown(now + timedelta(days=1))
        stale_report = agent_accounts.Report("Claude", email=login, login_ends_at=old_end,
            usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)
        usage_store.save([stale_report], now - timedelta(days=1))
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"Login expired", b"")):
            _ = refusal_watch.renew_expired_logins(now - timedelta(hours=1), False)
        expired = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertTrue(any("Run claude2 login" in step for step in expired.hand_steps))
        new_end = agent_accounts.LoginEndKnown(now + timedelta(days=7))
        usage_store.save([replace(stale_report, login_ends_at=new_end)], now)
        renewed = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertFalse(any("Run claude2 login" in step for step in renewed.hand_steps))
        self.assertFalse(any("the probe reports an expired login" in note for note in renewed.notes))
        usage_store.save([agent_accounts.Report("Claude", email=login,
            usage_read_outcome=agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN)], now + timedelta(seconds=1))
        self.assertNotIn("login_ends_at", usage_store.load()[usage_store.key("Claude", login)])
        missing = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertFalse(any("Run claude2 login" in step for step in missing.hand_steps))
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_past_stored_login_end_is_a_hand_step_even_when_the_probe_is_refused(self) -> None:
        login = "idle@example.invalid"
        self.login_directory("claude2", login)
        now = datetime.now(timezone.utc)
        end = agent_accounts.LoginEndKnown(now - timedelta(hours=1))
        usage_store.save([self.reading(login, None, agent_accounts.Quota("Weekly", 100, now + timedelta(days=1)))], now)
        usage_store.save([agent_accounts.Report("Claude", email=login, login_ends_at=end,
            usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)], now)
        path = accounts.login_renewals_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        attempt = accounts.LoginRenewalAttempt(now, accounts.LoginProbeRefused("quota refused"))
        _ = path.write_text(json.dumps({"claude2": accounts.login_renewal_record(attempt)}))
        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertTrue(any("login ended at" in step and "Run claude2 login" in step for step in reading.hand_steps))
        code, output, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        document = cast(accounts.StatusDocument, json.loads(output))
        row, = (row for row in document["accounts"] if row["label"] == "claude2")
        self.assertFalse(row["read_ok"])
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_an_expired_token_whose_probe_the_credit_check_refused_shows_no_problem_or_step(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        at = datetime(2026, 10, 22, 15, 11, tzinfo=timezone.utc)
        usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
            usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)], at)
        path = accounts.login_renewals_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        detail = ("accounts: claude2 has credit use off and no weekly usage left. "
                  "Weekly usage resets at 2026-10-24 12:54 -0400.")
        attempt = accounts.LoginRenewalAttempt(at, accounts.LoginProbeRefused(detail))
        _ = path.write_text(json.dumps({"claude2": accounts.login_renewal_record(attempt)}))
        self.assertEqual(accounts.login_renewal_attempts(), {"claude2": attempt})
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("claude2: usage unavailable", output)
        self.assertNotIn("/login", output)
        self.assertNotIn("start a session", output)
        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertFalse(any("claude2" in step for step in reading.hand_steps))
        code, output, error = self.run_cli("status", "--stored", "--json")
        self.assertEqual((code, error), (0, ""))
        problems = cast(list[str], cast(dict[str, object], json.loads(output))["problems"])
        self.assertFalse(any(problem.startswith("claude2:") for problem in problems), problems)
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_a_reading_that_a_refused_probe_cannot_renew_counts_as_current(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        read = datetime.now(timezone.utc) - timedelta(days=2)
        usage_store.save([self.reading("idle@example.invalid", None,
                                       agent_accounts.Quota("Weekly", 100, read + timedelta(days=3)))], read)
        usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
            usage_read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)], read + timedelta(days=1))
        path = accounts.login_renewals_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        for result, current in ((accounts.LoginProbeRefused("refused"), True),
                                (accounts.LoginRenewalFailed("probe exited with status 7"), False)):
            attempt = accounts.LoginRenewalAttempt(read + timedelta(days=1), result)
            _ = path.write_text(json.dumps({"claude2": accounts.login_renewal_record(attempt)}))
            with self.subTest(result=type(result).__name__):
                code, output, error = self.run_cli("status", "--stored", "--json")
                self.assertEqual((code, error), (0, ""))
                document = cast(accounts.StatusDocument, json.loads(output))
                row, = (row for row in document["accounts"] if row["label"] == "claude2")
                self.assertIs(row["read_ok"], current)
                self.assertEqual(row["weekly_left_percent"], 0)
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_failed_read_causes_show_old_date_star_and_one_footnote_until_a_good_read(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        old = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        cases = (
            (agent_accounts.UsageReadOutcome.STALE_TOKEN,
             "login token expired; start a session on it"),
            (agent_accounts.UsageReadOutcome.REFUSED_401,
             "the usage service did not accept this login; start a session on it to check it"),
            (agent_accounts.UsageReadOutcome.RATE_LIMITED_429,
             "the usage service is busy; this shows the reading from 01-02 05:29; the attempt time is not recorded"),
            (agent_accounts.UsageReadOutcome.ERROR,
             "the usage read failed; this shows the reading from 01-02 05:29; the attempt time is not recorded"),
        )
        for outcome, reason in cases:
            with self.subTest(outcome=outcome):
                usage_store.save([self.reading("idle@example.invalid", None,
                    agent_accounts.Quota("Weekly", 25, old + timedelta(days=1)))], old)
                usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
                    usage_read_outcome=outcome)], old + timedelta(minutes=2))
                code, output, error = self.run_cli("status", "--stored")
                self.assertEqual((code, error), (0, ""))
                row = next(line for line in output.splitlines() if "| claude2 " in line)
                self.assertEqual(row.split("|")[8].strip(), "01-02 05:29 PST*")
                self.assertEqual([line for line in output.splitlines() if line.startswith("* ")],
                                 [f"* claude2: usage unavailable; {reason}"])
                now = datetime.now(timezone.utc)
                usage_store.save([self.reading("idle@example.invalid", None,
                    agent_accounts.Quota("Weekly", 10, now + timedelta(days=1)))], now)
                code, output, error = self.run_cli("status", "--stored")
                self.assertEqual((code, error), (0, ""))
                row = next(line for line in output.splitlines() if "| claude2 " in line)
                self.assertEqual(row.split("|")[8].strip(),
                                 now.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%H:%M %Z"))
                self.assertFalse(any(line.startswith("* ") for line in output.splitlines()))
        self.live_reads.assert_not_called()
        self.codex_reads.assert_not_awaited()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_usage_failure_notes_name_the_service_and_retry_time_in_table_and_json(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        at = datetime(2026, 10, 19, 15, 11, tzinfo=timezone.utc)
        cases = (
            (agent_accounts.UsageReadOutcome.RATE_LIMITED_429,
             "the usage service is busy; this shows the reading from 10-19 08:09; last read attempted at 10-19 08:11",
             "the usage service is busy; no reading is stored yet; last read attempted at 10-19 08:11"),
            (agent_accounts.UsageReadOutcome.ERROR,
             "the usage read failed; this shows the reading from 10-19 08:09; last read attempted at 10-19 08:11",
             "the usage read failed; no reading is stored yet; last read attempted at 10-19 08:11"),
            (agent_accounts.UsageReadOutcome.REFUSED_401,
             "the usage service did not accept this login; start a session on it to check it",
             "the usage service did not accept this login; start a session on it to check it"),
            (agent_accounts.UsageReadOutcome.STALE_TOKEN,
             "login token expired; start a session on it",
             "login token expired; start a session on it"),
        )
        for outcome, with_reading, without_reading in cases:
            for has_reading, reason in ((True, with_reading), (False, without_reading)):
                with self.subTest(outcome=outcome, reading=has_reading):
                    usage = usage_store.StoredUsage(read_outcome=outcome, attempted_at=at.isoformat(),
                        attempt_outcome=outcome)
                    if has_reading:
                        usage["weekly"] = usage_store.StoredWindow(left=75,
                            at=(at - timedelta(minutes=2)).isoformat(),
                            resets=(at + timedelta(days=1)).isoformat())
                        usage["five_hour"] = usage["weekly"]
                    with usage_store.read_lock():
                        usage_store.write({"idle@example.invalid": usage})
                    code, output, error = self.run_cli("status", "--stored")
                    self.assertEqual((code, error), (0, ""))
                    note = f"* claude2: usage unavailable; {reason}"
                    self.assertEqual([line for line in output.splitlines() if line.startswith("* ")], [note])
                    code, document, error = self.run_cli("status", "--json", "--stored")
                    self.assertEqual((code, error), (0, ""))
                    problems = cast(dict[str, object], json.loads(document))["problems"]
                    self.assertIn(note.removeprefix("* "), cast(list[str], problems))
                    self.assertFalse(any(problem.startswith("* ") for problem in cast(list[str], problems)))
                    self.assertNotIn("refused", note)
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_a_held_refresh_keeps_the_stored_reading_and_failure_note(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        at = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        usage_store.save([self.reading("idle@example.invalid", None,
            agent_accounts.Quota("Weekly", 25, at + timedelta(days=1)))], at)
        usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
            usage_read_outcome=agent_accounts.UsageReadOutcome.RATE_LIMITED_429)], at)
        before = usage_store.store_file().read_bytes()
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report("Claude",
            email="idle@example.invalid", usage_read_outcome=agent_accounts.UsageReadOutcome.HELD)
        code, output, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("01-02 05:29 PST*", output)
        self.assertIn("the usage service is busy; this shows the reading from 01-02 05:29; the attempt time is not recorded", output)
        self.assertEqual(usage_store.store_file().read_bytes(), before)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_first_identity_failure_after_upgrade_marks_the_old_reading(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        old = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        path = usage_store.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        window = {"left": 75, "resets": (old + timedelta(days=1)).isoformat(), "at": old.isoformat()}
        _ = path.write_text(json.dumps({"idle@example.invalid": {"weekly": window}}))
        directory = accounts.account_dir("claude2")
        self.live[directory] = agent_accounts.Report("Claude", problem="identity unavailable")
        code, output, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        row = next(line for line in output.splitlines() if "| claude2 " in line)
        self.assertEqual(row.split("|")[8].strip(), "01-02 05:29 PST*")
        self.assertEqual([line for line in output.splitlines() if line.startswith("* ")],
                         ["* claude2: usage unavailable; the usage read failed; this shows the reading from 01-02 05:29; the attempt time is not recorded"])
        self.assertEqual(usage_store.load()["idle@example.invalid"].get("weekly"), window)
        self.live_reads.assert_called_once_with(directory)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_failure_from_the_first_of_two_directories_marks_their_shared_login(self) -> None:
        login = "shared@example.invalid"
        self.login_directory("claude2", login)
        old = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        first, second = self.home / ".claude2", self.home / ".claude3"
        for directory in (first, second):
            usage_store.save([agent_accounts.Report("Claude", email=login,
                source=agent_accounts.ClaudeDirectorySource(directory),
                quotas=[agent_accounts.Quota("Weekly", 25, old + timedelta(days=1))])], old)
        # The failure has no identity hint. Only the persisted directory link can name its login.
        usage_store.save([agent_accounts.Report("Claude",
            source=agent_accounts.ClaudeDirectorySource(first), problem="identity unavailable")],
            old + timedelta(minutes=2))
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        row = next(line for line in output.splitlines() if "| claude2 " in line)
        self.assertEqual(row.split("|")[8].strip(), "01-02 05:29 PST*")
        self.assertEqual([line for line in output.splitlines() if line.startswith("* ")],
                         ["* claude2: usage unavailable; the usage read failed; this shows the reading from 01-02 05:29; the attempt time is not recorded"])
        self.live_reads.assert_not_called()

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_failed_read_today_keeps_the_short_time_and_marks_a_never_read_account(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        self.login_directory("claude3", "never@example.invalid")
        now = datetime.now(timezone.utc)
        usage_store.save([self.reading("idle@example.invalid", None,
            agent_accounts.Quota("Weekly", 25, now + timedelta(days=1)))], now)
        usage_store.save([agent_accounts.Report("Claude", email=login,
            usage_read_outcome=agent_accounts.UsageReadOutcome.RATE_LIMITED_429)
            for login in ("idle@example.invalid", "never@example.invalid")], now)
        code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        rows = [line for line in output.splitlines() if "| claude2 " in line or "| claude3 " in line]
        self.assertEqual([line.split("|")[8].strip() for line in rows],
            [now.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%H:%M %Z") + "*", "—*"])
        self.assertEqual(len([line for line in output.splitlines() if line.startswith("* ")]), 2)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_failed_codex_start_keeps_its_last_good_read_time_and_shows_a_footnote(self) -> None:
        _, target = self.workers_fixture()
        old = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        usage_store.save([agent_accounts.Report("Codex", email="target@example.invalid",
            source=agent_accounts.CodexHomeSource(target),
            quotas=[agent_accounts.Quota("Weekly", 25, old + timedelta(days=1))])], old)
        self.codex_reads.return_value = agent_accounts.Report("Codex", problem="Startup request timed out",
            source=agent_accounts.CodexHomeSource(target),
            codex_startup=agent_accounts.CodexStartupFailure(target, "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup codex1"))
        code, output, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        row = next(line for line in output.splitlines() if "| codex1 " in line)
        self.assertEqual(row.split("|")[8].strip(), "01-02 05:29 PST*")
        self.assertIn("* codex1: usage unavailable; Codex did not start at ~/.codex1; this shows the reading from 01-02 05:29; run ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup codex1 and try again; the attempt time is not recorded", output)
        self.assertIn("~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup codex1", row)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_after_weekly_reset_explains_a_stale_login_without_reading_it_again(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        read = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        usage_store.save([self.reading("idle@example.invalid", None,
            agent_accounts.Quota("Weekly", 90, read + timedelta(days=1)))], read)
        usage_store.save([agent_accounts.Report("Claude", email="idle@example.invalid",
            quota_problem="wording is deliberately unrelated to the skip reason",
            weekly_read_skip=agent_accounts.StaleTokenSkip())], read + timedelta(days=2))
        before = usage_store.store_file().read_bytes()
        with (patch.object(subprocess, "run", side_effect=AssertionError("display launched a process")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("display launched Claude"))):
            code, output, error = self.run_cli("status", "--stored")
        self.assertEqual((code, error), (0, ""))
        row = next(line for line in output.splitlines() if "| claude2 " in line)
        self.assertEqual(row.split("|")[4].strip(),
                         "not read since 05:29: no session to refresh its login")
        self.assertEqual(usage_store.store_file().read_bytes(), before)
        self.live_reads.assert_not_called()
        self.codex_reads.assert_not_awaited()

    def test_status_after_weekly_reset_with_another_read_failure_shows_only_last_read_time(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        read = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        usage_store.save([self.reading("idle@example.invalid", None,
            agent_accounts.Quota("Weekly", 90, read + timedelta(days=1)))], read)
        # Text alone must never classify a failure as a stale-token skip.
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report("Claude", email="idle@example.invalid",
            quota_problem="Weekly quota: not read (stale token; a Claude session on this account refreshes it)")
        row = self.status_rows()[0]
        self.assertEqual(row[3], "not read since 05:29")
        self.assertEqual(row[4], "unavailable")
        self.assertEqual(row[7], "01-02 05:29 PST*")
        self.live_reads.assert_called_once_with(accounts.account_dir("claude2"))

    def test_status_auth_failure_after_stale_login_skip_clears_its_reason_and_keeps_last_good_reading(self) -> None:
        login = "idle@example.invalid"
        self.login_directory("claude2", login)
        directory = accounts.account_dir("claude2")
        read = datetime(2001, 1, 2, 13, 29, tzinfo=timezone.utc)
        usage_store.save([self.reading(login, None,
            agent_accounts.Quota("Weekly", 90, read + timedelta(days=1)))], read)
        before = usage_store.load()[login].copy()
        credentials = directory / ".credentials.json"
        _ = credentials.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture-stale", "expiresAt": 1}}))
        credential_bytes = credentials.read_bytes()
        with (patch.object(agent_accounts, "claude_live", side_effect=self.read_claude_live) as reads,
              patch.object(agent_accounts, "command_json", side_effect=[
                  {"loggedIn": True, "email": login, "authMethod": "claude.ai"},
                  RuntimeError("fixture auth failed")]) as auth,
              patch.object(subprocess, "run", side_effect=AssertionError("read launched a process")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("token refresh launched")),
              patch.object(urllib.request, "urlopen",
                  side_effect=AssertionError("stale token used for a read"))):
            skipped = self.status_rows()[0]
            self.assertEqual(skipped[3], "not read since 05:29: no session to refresh its login")
            self.assertIsInstance(usage_store.weekly_read_skip(usage_store.load()[login]),
                                  agent_accounts.StaleTokenSkip)
            failed = self.status_rows()[0]
        self.assertEqual(failed[3], "not read since 05:29")
        self.assertEqual((failed[4], failed[7]), ("unavailable", "01-02 05:29 PST*"))
        held = usage_store.load()[login]
        self.assertEqual(held.get("weekly"), before.get("weekly"))
        self.assertEqual(held.get("five_hour"), before.get("five_hour"))
        self.assertEqual(usage_store.latest_read_outcome(held), agent_accounts.UsageReadOutcome.ERROR)
        self.assertEqual(credentials.read_bytes(), credential_bytes)
        self.assertEqual(auth.call_count, 2)
        self.assertEqual(reads.call_args_list, [call(directory), call(directory)])
        self.codex_reads.assert_not_awaited()

    def test_status_stale_token_skip_keeps_a_current_weekly_window_unchanged(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        read = datetime.now(timezone.utc) - timedelta(minutes=45)
        reset = read + timedelta(days=2)
        usage_store.save([self.reading("idle@example.invalid", None,
            agent_accounts.Quota("Weekly", 25, reset))], read)
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report("Claude", email="idle@example.invalid",
            weekly_read_skip=agent_accounts.StaleTokenSkip())
        row = self.status_rows()[0]
        self.assertEqual(row[3], "75%")
        self.assertEqual(row[4], reset.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%a %m-%d %H:%M %Z"))
        self.assertEqual(row[7], failed_read_cell(read))
        self.live_reads.assert_called_once_with(accounts.account_dir("claude2"))

    def test_status_stale_token_skip_without_any_stored_reading_stays_unavailable(self) -> None:
        self.login_directory("claude2", "idle@example.invalid")
        self.live[accounts.account_dir("claude2")] = agent_accounts.Report("Claude", email="idle@example.invalid",
            weekly_read_skip=agent_accounts.StaleTokenSkip())
        row = self.status_rows()[0]
        self.assertEqual((row[3], row[4], row[7]), ("unavailable", "unavailable", "—*"))
        self.live_reads.assert_called_once_with(accounts.account_dir("claude2"))

    def test_status_times_use_the_users_zone_setting_when_no_production_runs_or_none_can_be_read(self) -> None:
        self.write_main_config()
        self.login_directory("claude2", "main@example.invalid", default=True)
        resets = datetime.now(timezone.utc) + timedelta(days=3)
        report = self.reading("main@example.invalid", agent_accounts.Quota("5-hour", 50, resets),
                              agent_accounts.Quota("Weekly", 50, resets))
        usage_store.save([report], datetime.now(timezone.utc))
        setting = resets.astimezone(ZoneInfo("Europe/Paris")).strftime("%a %m-%d %H:%M %Z")

        with patch.dict(os.environ, {"USER_ZONE": "Europe/Paris"}):
            with patch.object(showrunners, "registered_showrunners", return_value=[]):
                self.assertEqual(self.status_rows()[0][4], setting)
            with patch.object(showrunners, "registered_showrunners", side_effect=OSError("session records unreadable")):
                self.assertEqual(self.status_rows()[0][4], setting)
            def failed_discovery() -> None:
                print("skipping fixture-showrunner: no showrunner staff row", file=sys.stderr)
                raise OSError("session records unreadable")

            saved = role_map.CachedAfterFetchFailure(datetime(2026, 10, 16, 15, 24, tzinfo=timezone.utc),
                                                     "fixture transport failed")
            with (patch.object(showrunners, "registered_showrunners", side_effect=failed_discovery) as discovery,
                  patch.object(role_map, "observed_map_provenance", return_value=saved)):
                code, output, errors = self.run_cli("status")
            self.assertEqual((code, errors), (0, ""))
            self.assertIn(setting, output)
            self.assertIn(saved.at.astimezone(ZoneInfo("Europe/Paris")).strftime("%Y-%m-%d %H:%M %Z"), output)
            self.assertNotIn("skipping fixture-showrunner", output)
            discovery.assert_not_called()

            usage_store.store_file().unlink()
            self.live[accounts.account_dir("claude2")] = replace(report,
                store_warnings=(agent_accounts.UsageClaimFailed("fixture claim denied"),))
            with (patch.object(showrunners, "registered_showrunners", side_effect=failed_discovery) as discovery,
                  patch.object(accounts, "datetime", RoleWriteTime)):
                code, output, errors = self.run_cli("status")
            self.assertEqual((code, errors), (0, ""))
            read_at = RoleWriteTime.now(timezone.utc).astimezone(ZoneInfo("Europe/Paris"))
            self.assertIn(f"fixture claim denied; read at {read_at:%Y-%m-%d %H:%M %Z}", output)
            self.assertIn("usage store read continued without a hold", output)
            self.assertIn(setting, output)
            self.assertNotIn("skipping fixture-showrunner", output)
            discovery.assert_not_called()

            self.live.clear()
            _ = self.workers_fixture()
            usage_store.save([report, *(agent_accounts.Report("Codex", email=login,
                five_hour=agent_accounts.Quota("5-hour", 100, resets),
                quotas=[agent_accounts.Quota("Weekly", 100, resets)], credit_balance="0")
                for login in ("target@example.invalid", "default@example.invalid"))], datetime.now(timezone.utc))
            refusals.write_refusal(refusals.AccountRefusal("codex", "target@example.invalid",
                refusals.KnownWindow("weekly"), refusals.KnownReset(resets), saved.at))
            with (patch.object(showrunners, "registered_showrunners", side_effect=failed_discovery) as discovery,
                  patch.object(accounts, "_check_codex_home", return_value=())):
                code, output, errors = self.run_cli("status", "--detail")
            self.assertEqual((code, errors), (0, ""))
            detail_reset = resets.astimezone(ZoneInfo("Europe/Paris")).strftime("%a %Y-%m-%d %H:%M %Z")
            self.assertIn("Codex workers: codex2; on refusal: no codex account has room; "
                          + f"the earliest reset is {detail_reset}", output)
            self.assertIn(setting, output)
            self.assertNotIn("skipping fixture-showrunner", output)
            discovery.assert_not_called()
        self.assertEqual(
            self.status_rows()[0][4],
            resets.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%a %m-%d %H:%M %Z"),
        )

    def test_table_times_use_the_shared_user_zone_rule(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        resets = datetime.now(timezone.utc) + timedelta(days=3)
        usage_store.save([self.reading("main@example.invalid",
            agent_accounts.Quota("5-hour", 50, resets), agent_accounts.Quota("Weekly", 50, resets),
        )], datetime.now(timezone.utc))
        zone = ZoneInfo("Asia/Tokyo")
        with patch.object(accounts, "user_zone", return_value=zone) as resolve:
            self.assertEqual(self.status_rows()[0][4], resets.astimezone(zone).strftime("%a %m-%d %H:%M %Z"))
        resolve.assert_called_once_with()

    def test_account_prefix_keeps_the_selection_after_the_role_changes(self) -> None:
        """Rendering a selected account never resolves the role again."""
        self.write_main_config()
        self.login_directory("claude3", "old@example.invalid")
        self.login_directory("claude1", "new@example.invalid")
        selected = accounts.NamedAccount("claude3", accounts.account_dir("claude3"))
        self.seed_room("old@example.invalid", 7)
        self.seed_room("new@example.invalid", 2)
        self.select_named_unit("claude1")

        self.assertEqual(
            accounts.account_prefix(selected),
            named_prefix(self.home / ".claude3"),
        )
        self.assertEqual(
            accounts.launch_prefix("unit"),
            named_prefix(self.home / ".claude1"),
        )

    def test_default_account_prefix_is_empty_without_reading_role_configuration(self) -> None:
        """A default selection renders without another configuration lookup."""
        config = accounts.accounts_config_file()
        config.parent.mkdir()
        _ = config.write_text("{invalid", encoding="utf-8")

        self.assertEqual(accounts.account_prefix(accounts.NamedAccount("claude2", accounts.account_dir("claude2"))), named_prefix(accounts.account_dir("claude2")))

    def test_paths_read_home_at_call_time_without_an_import_time_constant(self) -> None:
        later_home = self.root / "later home"
        _ = later_home.mkdir()

        with scratch_account_home(later_home, {}, clear=False):
            self.assertEqual(accounts.accounts_home(), later_home)
            self.assertEqual(accounts.main_config_dir(), later_home / ".claude")

        self.assertFalse(hasattr(accounts, "HOME"))

    def test_unknown_role_is_refused_by_every_role_command(self) -> None:
        for arguments in (
            ("role", "unknown"),
            ("env", "unknown"),
            ("set-role", "unknown", "claude2"),
            ("swap", "unknown", "claude2"),
        ):
            with self.subTest(arguments=arguments):
                result, stdout, stderr = self.run_cli(*arguments)
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                self.assertEqual(
                    stderr,
                    "accounts: unknown is not a role; only unit, showrunner, producer and workers are supported\n",
                )

    def workers_fixture(self) -> tuple[Path, Path]:
        default = self.home / ".codex"
        target = self.home / ".codex1"
        self.write_note("codex1", "target@example.invalid")
        self.write_note("codex2", "default@example.invalid")
        self.codex_login("default@example.invalid", default)
        self.codex_login("target@example.invalid", target)
        now = datetime.now(timezone.utc)
        self.codex_reads.return_value = agent_accounts.Report("Codex", email="target@example.invalid",
            source=agent_accounts.CodexHomeSource(target), five_hour=agent_accounts.Quota("5-hour", 20, now + timedelta(hours=3)),
            quotas=[agent_accounts.Quota("Weekly", 30, now + timedelta(days=3))], credit_balance="0")
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"workers": "codex2"}\n')
        return default, target

    def workers_member(self, name: str = "project-review") -> staff.StaffRow:
        _ = self.enterContext(patch.object(import_module("scripts.herdr.worker_panes"), "worker_run", return_value=self.root / "worker-run"))
        owner = fixture_member("showrunner", name="worker-owner")
        unit = fixture_member("unit", name="worker-unit", parent=owner.id,
                              worktree=staff.PresentWorktree("natedev", self.root))
        return fixture_worker(name, unit.id, backend=staff.CodexBackend(self.home / ".codex"))

    def test_workers_swap_records_the_callers_auto_reason_and_cause(self) -> None:
        _ = self.workers_fixture()
        _ = accounts.swap("workers", "codex1", why="auto: workers-entry", cause="auto")
        rows = [cast(dict[str, object], json.loads(line))
                for line in accounts.roles_history_file().read_text().splitlines()]
        self.assertEqual((rows[-1]["role"], rows[-1]["cause"], rows[-1]["why"]),
                         ("workers", "auto", "auto: workers-entry"))

    def test_detached_workers_swap_selects_the_target_before_starting_one_unit(self) -> None:
        default, target = self.workers_fixture()
        self.assertEqual(accounts.role_account("workers"), accounts.CodexWorkersAccount("codex2", default))
        commands: list[list[str]] = []
        expected_label, expected_home = "codex1", target

        def start(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            del options
            self.assertEqual(accounts.read_role_map().workers, expected_label)
            self.assertEqual(accounts.role_account("workers").home, expected_home)
            commands.append(command)
            inactive = command[0] == "systemctl" and not any(saved[0] == "systemd-run" for saved in commands)
            return subprocess.CompletedProcess(command, int(inactive), "", "")

        with (patch.object(shutil, "which", return_value="/fixture/systemd-run"),
              patch.object(subprocess, "run", side_effect=start),
              patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")),
              patch.object(accounts, "move_workers", side_effect=AssertionError("move must run outside the pass"))):
            result = accounts.swap("workers", "codex1", why="auto: workers-entry", cause="auto", worker_moves="detach")
            expected_label, expected_home = "codex2", default
            repeated = accounts.swap("workers", "codex2", why="newer selection", cause="auto", worker_moves="detach")
        self.assertIsInstance(result, accounts.WorkersSwapStarted)
        self.assertIsInstance(repeated, accounts.WorkersSwapStarted)
        self.assertEqual(commands, [
            ["systemctl", "--user", "is-active", "--quiet", "accounts-workers-move"],
            ["systemd-run", "--user", "--collect", "--quiet", "--unit=accounts-workers-move",
             str(accounts.SCRIPTS / "lib/py"), str(accounts.SCRIPTS / "accounts/accounts.py"),
             "move", "workers", "codex1", "--follow-role", "--why", "auto: workers-entry", "--cause", "auto"],
            ["systemctl", "--user", "is-active", "--quiet", "accounts-workers-move"],
        ])

    def test_direct_codex_move_and_preview_refuse_a_target_outside_the_workers_role(self) -> None:
        _ = self.workers_fixture()
        before = self.role_files(), Path(os.environ["STAFF_FILE"]).read_bytes()
        for dry_run in (False, True):
            with (self.subTest(dry_run=dry_run),
                  patch.object(pane_moves, "move_worker", side_effect=AssertionError("mismatched move started")),
                  patch.object(pane_moves, "preview_worker", side_effect=AssertionError("mismatched preview started")),
                  patch.object(accounts, "_launch_worker_moves", side_effect=AssertionError("mismatched unit started"))):
                result = accounts.move_workers("codex1", dry_run=dry_run)
            self.assertEqual(result, accounts.MoveRefused(
                "workers role is codex2; run accounts.py swap workers codex1 to select it"))
            self.assertEqual((self.role_files(), Path(os.environ["STAFF_FILE"]).read_bytes()), before)

    def test_detached_move_finishes_on_the_latest_role_and_settles_each_group_request(self) -> None:
        _ = self.workers_fixture()
        for follow_role, change_after, old_snapshot in (
                (False, 1, False), (False, 2, False), (True, 1, False), (True, 2, False), (True, 1, True)):
            with self.subTest(follow_role=follow_role, change_after=change_after, old_snapshot=old_snapshot):
                case = f"{follow_role}-{change_after}-{old_snapshot}"
                workers = (self.workers_member("first-" + case), self.workers_member("second-" + case))
                earlier_id, latest_id = "earlier-" + case, "latest-" + case
                between_id = "between-" + case
                journal_snapshot: list[moves.MoveEntry] = []

                def request(identity: str, target_label: str) -> moves.RequestedMove:
                    entry: moves.RequestedMove = {"kind": "requested", "scope": "group", "at": "2026-11-10T22:00:00Z",
                        "tool": "codex", "subject": "workers", "move_id": identity, "cause": "auto", "why": "auto: " + identity,
                        "from": "codex2", "to": target_label, "window": "weekly"}
                    moves.append_move(entry)
                    return entry

                calls: list[tuple[staff.StaffId, str]] = []

                def move(row: staff.StaffRow, record: staff.StaffSnapshot, target_label: str,
                         why: str, run: Path) -> accounts.SessionMoveOutcome:
                    del record, why, run
                    lock_path = moves.store_file().with_name("workers_move.run.lock")
                    with lock_path.open("a") as lock:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    calls.append((row.id, target_label))
                    if len(calls) == change_after:
                        if old_snapshot:
                            _ = request(between_id, "codex1")
                            _ = accounts.swap("workers", "codex1", why="intermediate selection", cause="auto", worker_moves="detach")
                        latest = request(latest_id, "codex2")
                        _ = accounts.swap("workers", "codex2", why="newer selection", cause="auto", worker_moves="detach",
                            worker_move_journal=[*journal_snapshot, latest] if old_snapshot else moves.READ_CURRENT_MOVE_JOURNAL)
                        if old_snapshot:
                            pending = cast(dict[str, object], json.loads(moves.store_file().with_name("workers_move.json").read_text()))
                            self.assertEqual(pending["requests"], [earlier_id, between_id, latest_id])
                    return accounts.SessionMoveRefused(row.id, "fixture worker refused")

                with (patch.object(accounts, "_launch_worker_moves"),
                      patch.object(pane_moves, "move_worker", side_effect=move)):
                    _ = request(earlier_id, "codex1")
                    _ = accounts.swap("workers", "codex1", why="earlier selection", cause="auto", worker_moves="detach")
                    journal_snapshot = moves.read_moves()
                    result = accounts.move_workers("codex1", follow_role=follow_role)
                assert isinstance(result, accounts.GroupMoveStartFailed)
                self.assertEqual(result.target, "codex2")
                for row in workers:
                    self.assertEqual([target_label for identity, target_label in calls if identity == row.id][-1], "codex2")
                self.assertEqual(sum(saved[1] == "codex1" for saved in calls), change_after)
                expected_ids = [earlier_id, between_id, latest_id] if old_snapshot else [earlier_id, latest_id]
                outcomes = [row for row in moves.read_moves()
                            if row["kind"] != "requested" and row["move_id"] in expected_ids]
                self.assertEqual(outcomes[0]["kind"], "failed")
                assert outcomes[0]["kind"] == "failed"
                self.assertEqual(outcomes[0]["reason"], "superseded by codex2")
                if old_snapshot:
                    self.assertEqual(outcomes[1]["kind"], "failed")
                    assert outcomes[1]["kind"] == "failed"
                    self.assertEqual(outcomes[1]["reason"], "superseded by codex2")
                    self.assertEqual(outcomes[2]["kind"], "confirmed")
                else:
                    self.assertEqual(outcomes[1]["kind"], "confirmed")
                self.assertEqual([row["move_id"] for row in outcomes], expected_ids)
                self.assertFalse(moves.store_file().with_name("workers_move.json").exists())
                with patch.object(staff, "require_stopped", return_value=None):
                    for row in workers:
                        self.assertEqual(staff.retire(row.id), row)

    def test_detached_move_skips_a_credits_off_target_whose_included_usage_is_gone(self) -> None:
        _ = self.workers_fixture()
        now = datetime.now(timezone.utc)
        for weekly_left, use_credits, moved in ((0.0, "off", False), (0.0, "on", True), (40.0, "off", True)):
            case = f"{weekly_left}-{use_credits}"
            with self.subTest(weekly_left=weekly_left, use_credits=use_credits):
                self.write_note("codex1", "target@example.invalid", use_credits=use_credits)
                workers = (self.workers_member("first-" + case), self.workers_member("second-" + case))
                reading = refusals.FreshReading(refusals.ReadingWindow(weekly_left, refusals.KnownReset(now + timedelta(days=2)), now),
                                                refusals.NoWindow(), "200")
                _ = accounts.accounts_config_file().write_text('{"workers": "codex2"}\n')
                moves.append_move({"kind": "requested", "scope": "group", "at": now.isoformat(), "tool": "codex",
                    "subject": "workers", "move_id": "request-" + case, "cause": "refusal", "why": "codex2 refused",
                    "from": "codex2", "to": "codex1", "window": "weekly"})
                calls: list[staff.StaffId] = []

                def move(row: staff.StaffRow, record: staff.StaffSnapshot, target_label: str,
                         why: str, run: Path) -> accounts.SessionMoveOutcome:
                    del record, target_label, why, run
                    calls.append(row.id)
                    return accounts.SessionMoveRefused(row.id, "fixture worker refused")

                with (patch.object(accounts, "_launch_worker_moves"),
                      patch.object(refusals, "stored_reading", return_value=reading),
                      patch.object(pane_moves, "move_worker", side_effect=move)):
                    _ = accounts.swap("workers", "codex1", why="codex2 refused", cause="refusal", worker_moves="detach")
                    result = accounts.move_workers("codex1", follow_role=True)
                worker_ids = {row.id for row in workers}
                self.assertEqual(worker_ids <= set(calls), moved)
                outcome = next(row for row in reversed(moves.read_moves())
                               if row["move_id"] == "request-" + case and row["kind"] != "requested")
                if moved:
                    self.assertEqual(outcome["kind"], "confirmed")
                else:
                    self.assertEqual(calls, [])
                    reason = "codex1: it may not spend credits and its included usage is gone; the worker stays"
                    self.assertEqual(outcome, {**outcome, "kind": "failed", "reason": reason})
                    assert isinstance(result, accounts.GroupMoveStartFailed)
                    self.assertEqual({outcome.reason for outcome in result.outcomes
                                      if isinstance(outcome, accounts.SessionMoveRefused)}, {reason})
                self.assertFalse(moves.store_file().with_name("workers_move.json").exists())
                with patch.object(staff, "require_stopped", return_value=None):
                    for row in workers:
                        self.assertEqual(staff.retire(row.id), row)

    def test_unset_workers_role_refuses_independently_of_the_callers_home(self) -> None:
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root / "caller")}):
            message = "accounts: workers has no mapped account; run accounts.py set-role workers <codexN>"
            self.assertEqual(self.run_cli("role", "workers"), (1, "", message + "\n"))
            with self.assertRaises(ValueError) as refused:
                _ = agent_accounts.workers_home()
            self.assertEqual(str(refused.exception), message)
        self.assertEqual(self.role_files(), {})

    def test_old_selected_worker_account_is_shared_by_accounts_and_whoami_until_normal_write(self) -> None:
        _, target = self.workers_fixture()
        path = accounts.accounts_config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text('{"seats": "codex1"}')
        original = path.read_bytes()
        for _ in range(2):
            self.assertEqual(agent_accounts.workers_home(), target)
            selected = accounts.role_account("workers")
            self.assertEqual((selected.label, selected.home), ("codex1", target))
            self.assertEqual(self.run_cli("role", "workers"), (0, "codex1\n", ""))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.run_cli("set-role", "workers", "codex2"), (0, "", ""))
        self.assertEqual(json.loads(path.read_text()), {"workers": "codex2"})

    def test_worker_swap_rejects_the_old_role_without_changing_selection(self) -> None:
        _ = self.workers_fixture()
        before = self.role_files()
        for verb in ("swap", "set-role", "role", "env"):
            arguments = (verb, "seats", "codex1") if verb in ("swap", "set-role") else (verb, "seats")
            code, stdout, stderr = self.run_cli(*arguments)
            self.assertNotEqual(code, 0)
            self.assertIn("not a role", stdout + stderr)
        self.assertEqual(self.role_files(), before)

    def test_workers_environment_overrides_the_caller_for_default_and_numbered_roles(self) -> None:
        default, target = self.workers_fixture()
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root / "caller")}):
            for label, home in (("codex1", target), ("codex2", default)):
                with self.subTest(label=label):
                    self.assertEqual(self.run_cli("set-role", "workers", label), (0, "", ""))
                    result, stdout, stderr = self.run_cli("env", "workers")
                    self.assertEqual((result, stderr), (0, ""))
                    self.assertEqual(shlex.split(stdout), [f"CODEX_HOME={home}"])

    def test_trust_command_default_and_named_accounts_quote_paths(self) -> None:
        folder = self.root / "folder ' with $spaces"
        self.assertEqual(accounts.trust_command(folder, accounts.NamedAccount("claude2", accounts.account_dir("claude2"))),
                         f"cd {shlex.quote(str(folder))} && {named_prefix(accounts.account_dir('claude2'))}claude")
        config_dir = self.root / "account ' directory"
        expected = (f"cd {shlex.quote(str(folder))} && CLAUDE_CONFIG_DIR={shlex.quote(str(config_dir))} "
                    + f"CLAUDE_CODE_REMOTE_MEMORY_DIR={shlex.quote(str(self.root / '.claude'))} claude")
        with patch.object(Path, "home", return_value=self.root):
            self.assertEqual(accounts.trust_command(folder, accounts.NamedAccount("fixture", config_dir)), expected)

    def test_default_trust_command_clears_named_account_variables_only_in_child(self) -> None:
        folder = self.root / "folder ' with $spaces"
        folder.mkdir()
        fake_claude = self.root / "claude"
        _ = fake_claude.write_text(
            f"#!{sys.executable}\nimport json, os\n"
            + f"print(json.dumps({{name: os.environ.get(name) for name in {account.NAMED_ACCOUNT_VARIABLES!r}}}))\n")
        fake_claude.chmod(0o755)
        inherited = {name: "named account value" for name in account.NAMED_ACCOUNT_VARIABLES}
        with patch.dict(os.environ, {**inherited, "PATH": f"{self.root}{os.pathsep}{os.defpath}"}):
            result = subprocess.run(["/bin/sh", "-c", accounts.trust_command(folder, accounts.NamedAccount("claude2", accounts.account_dir("claude2")))],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(cast(object, json.loads(result.stdout)),
                             named_environment(accounts.account_dir("claude2")))
            self.assertEqual({name: os.environ[name] for name in account.NAMED_ACCOUNT_VARIABLES}, inherited)

    def test_role_prefixes_use_the_explicit_claude_and_codex_selections(self) -> None:
        default, _ = self.workers_fixture()
        path = checked_groups_file(accounts.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": "claude2"}))
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.seed_room("main@example.invalid")
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root / "caller")}):
            unit = accounts.role_account("unit")
            workers = accounts.role_account("workers")
            self.assertIsInstance(workers, accounts.CodexWorkersAccount)
            self.assertEqual((workers.home, workers.label), (default, "codex2"))
            self.assertEqual(accounts.account_prefix(unit), named_prefix(accounts.account_dir("claude2")))
            self.assertEqual(shlex.split(accounts.account_prefix(workers)), [f"CODEX_HOME={self.home / '.codex'}"])
            self.assertEqual(accounts.launch_prefix("workers"), accounts.account_prefix(workers))

    def test_workers_prefix_retains_its_home_when_the_role_changes(self) -> None:
        default, target = self.workers_fixture()
        before = accounts.role_account("workers")
        self.assertEqual(self.run_cli("set-role", "workers", "codex1"), (0, "", ""))
        selected = accounts.role_account("workers")
        self.assertEqual(self.run_cli("set-role", "workers", "codex2"), (0, "", ""))
        with patch.object(agent_accounts, "workers_home", side_effect=AssertionError("A prefix must keep its selection")):
            self.assertEqual(shlex.split(accounts.account_prefix(before)), [f"CODEX_HOME={default}"])
            self.assertEqual(shlex.split(accounts.account_prefix(selected)), [f"CODEX_HOME={target}"])
        self.assertEqual((selected.home, selected.label), (target, "codex1"))

    def test_unreadable_workers_role_becomes_an_accounts_error_at_resolution(self) -> None:
        for error in (ValueError("invalid workers account"), OSError("role file unreadable")):
            with self.subTest(error=error), patch.object(agent_accounts, "workers_home", side_effect=error):
                result, stdout, stderr = self.run_cli("env", "workers")
                self.assertEqual((result, stdout), (1, ""))
                self.assertIn(str(error), stderr)
                with self.assertRaises(accounts.AccountsError):
                    _ = accounts.role_account("workers")

    def test_refused_workers_selection_names_the_tool_once(self) -> None:
        (self.home / ".codex1").mkdir(exist_ok=True)
        result, stdout, stderr = self.run_cli("set-role", "workers", "codex1")
        self.assertEqual((result, stdout), (1, ""))
        self.assertIn("codex1 has no account note", stderr)
        self.assertEqual(stderr.count("accounts: "), 1, stderr)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_unrelated_io_and_value_errors_propagate_from_the_command(self) -> None:
        for error in (OSError("table write failed"), ValueError("invalid table data")):
            with self.subTest(error=error), patch.object(accounts, "status_report", side_effect=error):
                with self.assertRaises(type(error)):
                    _ = self.run_cli("status")

    def test_workers_only_configuration_preserves_claude_selection(self) -> None:
        _ = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        before = accounts.claude_account_selection()
        for label in ("codex1", "codex2"):
            with self.subTest(label=label):
                self.assertEqual(self.run_cli("set-role", "workers", label), (0, "", ""))
                self.assertEqual(accounts.claude_account_selection(), before)
                self.assertTrue(accounts.multiple_accounts_configured())

    def test_failed_workers_history_write_restores_both_roles(self) -> None:
        _ = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        self.select_named_unit("claude3")
        before = self.role_files()
        open_file = os.open
        def open_without_history(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                                 flags: int, mode: int = 0o777) -> int:
            if path == accounts.roles_history_file():
                raise OSError("disk full")
            return open_file(path, flags, mode)
        with patch.object(os, "open", side_effect=open_without_history):
            result, _, stderr = self.run_cli("set-role", "workers", "codex1")
        self.assertNotEqual(result, 0)
        self.assertIn("could not write workers", stderr)
        self.assertEqual(self.role_files(), before)

    def test_burn_skips_group_history_between_legacy_unit_and_workers_entries(self) -> None:
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit",
            label="claude3", account_label="claude3")])
        with accounts.roles_history_file().open("a") as history:
            for entry in ({"at": "2026-10-09T00:00:00Z", "role": "workers", "label": "default"},
                          {"at": "2026-10-09T00:00:00Z", "group": "units", "label": "claude1", "why": "refused"},
                          {"at": "2026-10-09T00:00:00Z", "group": "showrunners", "label": "claude3", "why": "refused"}):
                _ = history.write(json.dumps(entry) + "\n")
        self.write_readings([accounts.QuotaReading(account="claude3", at=f"2026-10-{day:02d}T00:00:00Z", remaining=left)
            for day, left in ((9, 90.0), (10, 80.0))])
        self.assertEqual(accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc)),
            [accounts.AccountRoleBurn("claude3", ("unit directors",), 10, 1)])

    def test_unit_burn_ignores_workers_history_records(self) -> None:
        _ = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.login_directory("claude3", "unit@example.invalid")
        with patch.object(accounts, "datetime", RoleWriteTime):
            self.write_role_history([accounts.RoleChange(at="2026-10-08T00:00:00Z", role="unit", label="claude3", account_label="claude3")])
            self.assertEqual(self.run_cli("set-role", "workers", "codex1"), (0, "", ""))
            self.assertEqual(self.run_cli("set-role", "workers", "codex2"), (0, "", ""))
        self.write_readings([accounts.QuotaReading(account="claude3", at=f"2026-10-{day:02d}T00:00:00Z", remaining=left)
            for day, left in ((9, 90.0), (10, 80.0))])
        self.assertEqual(accounts.burn(datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 10, tzinfo=timezone.utc)),
            [accounts.AccountRoleBurn("claude3", ("unit directors",), 10, 1)])

    def test_workers_swap_records_producer_group_scope_and_retry_keeps_target(self) -> None:
        _ = shutil.copyfile(Path(__file__).resolve().parents[2] / "config/shutdown.conf",
                            Path(os.environ["CONF_DIR"]) / "shutdown.conf")
        source, _ = self.workers_fixture()
        machine = cast(Callable[[], str], getattr(accounts, "_session_counts_machine"))()
        producer = fixture_member("producer", name="codex-producer", backend=staff.CodexBackend(source),
            doc=staff.LiveDoc(machine, self.root / "codex-producer/plan.md"),
            worktree=staff.PresentWorktree(machine, self.root / "codex-producer"))
        registry = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf", {
            'roles': {'producer': 'codex:gpt-test:high'},
        })
        identity = str(producer.current_session)

        with (patch.dict(os.environ, {"CONF_DIR": str(registry.parent), "PATH": MODELS_RESOLVER_PATH}),
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_results.NotRunning(identity)),
              patch.object(stop_resume, "_retire_prompt"),
              patch.object(stop_resume, "_alert_pending_moves"),
              patch.object(stop_resume, "_resume_move", side_effect=[
                  stop_results.ResumeFailed(identity, "fixture resume failed"),
                  stop_results.ClaudeUp(identity, "w1:p1", "codex1"),
              ]) as resume,
              redirect_stdout(io.StringIO())):
            swapped = accounts.swap("workers", "codex1")
            assert isinstance(swapped, accounts.WorkersSwapStarted)
            self.assertEqual(swapped.outcomes, (stop_results.ResumePending(identity, "codex1", "fixture resume failed"),))
            requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
            self.assertEqual([(entry["subject"], entry["to"], entry.get("scope")) for entry in requests],
                             [(f"{identity}: {producer.name}", "codex1", "group")])
            pending = moves.read_latest_request(identity)
            assert isinstance(pending, moves.LatestMoveRequest)
            self.assertEqual(pending.target, "codex1")

            role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "fixture swap", datetime.now(timezone.utc).isoformat()))
            with stop_resume.detached_moves(), patch.object(stop_resume, "_detach") as detach:
                self.assertEqual(stop_resume.main(["retry", pending.request_id]), 0)
            detach.assert_called_once()
            command = cast(list[str], detach.call_args.args[0])
            self.assertEqual(stop_resume.main([command[0], "--log", str(self.root / "producer-move.log"), *command[1:]]), 0)

        self.assertEqual([entry.args[1] for entry in resume.call_args_list], ["codex1", "codex1"])
        requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual([(entry["to"], entry.get("scope")) for entry in requests], [("codex1", "group"), ("codex1", "group")])
        self.assertEqual(moves.pending_move_requests(), ())

    def test_automatic_workers_swap_passes_its_cause_and_never_a_user_command(self) -> None:
        source, _ = self.workers_fixture()
        machine = cast(Callable[[], str], getattr(accounts, "_session_counts_machine"))()
        producer = fixture_member("producer", name="codex-producer", backend=staff.CodexBackend(source),
            doc=staff.LiveDoc(machine, self.root / "codex-producer/plan.md"),
            worktree=staff.PresentWorktree(machine, self.root / "codex-producer"))
        registry = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf", {
            'roles': {'producer': 'codex:gpt-test:high'},
        })

        with (patch.dict(os.environ, {"CONF_DIR": str(registry.parent), "PATH": MODELS_RESOLVER_PATH}),
              patch.object(stop_resume, "move_sessions", return_value=[stop_results.ResumePending(
                  producer.current_session, "codex1", "destination is not ready")]) as producer_move,
              redirect_stdout(io.StringIO())):
            _ = accounts.swap("workers", "codex1", why="auto: fixture", cause="auto")
        producer_move.assert_called_once_with([str(producer.current_session)], "codex1", why="auto: fixture",
                                             cause="auto", source_accounts={},
                                             intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT, user_command=False)

        launch = cast(Callable[..., None], getattr(accounts, "_launch_worker_moves"))
        for user_command in (False, True):
            with self.subTest(user_command=user_command), \
                    patch.object(shutil, "which", return_value=None), patch.object(subprocess, "Popen") as popen:
                launch("codex1", "auto: fixture", cause="auto", user_command=user_command)
                command = cast(list[str], popen.call_args.args[0])
                self.assertEqual(command[command.index("--cause") + 1], "auto")
                self.assertEqual("--user-command" in command, user_command)

        for extra, user_command in (((), False), (("--user-command",), True)):
            with self.subTest(extra=extra), \
                    patch.object(accounts, "move_workers", return_value=accounts.MoveRefused("fixture")) as moved:
                _ = self.run_cli("move", "workers", "codex1", "--follow-role", "--why", "auto: fixture",
                                 "--cause", "auto", *extra)
                self.assertEqual((moved.call_args.kwargs["cause"], moved.call_args.kwargs["user_command"]),
                                 ("auto", user_command))

        # Only the workers branch reads the hidden flags.
        for arguments in (("units", "claude3", "--cause", "auto"), ("alpha", "claude3", "--user-command")):
            with self.subTest(arguments=arguments), \
                    patch.object(accounts, "move_group", side_effect=AssertionError("group moved")), \
                    patch.object(accounts, "move", side_effect=AssertionError("session moved")):
                self.assertEqual(self.run_cli("move", *arguments)[0], 1)

    def test_workers_swap_selects_the_target_before_stops_and_keeps_pending_and_refused_workers(self) -> None:
        _, target = self.workers_fixture()
        failed = self.workers_member("project-review")
        pending = self.workers_member("project-test")
        machine = cast(Callable[[], str], getattr(accounts, "_session_counts_machine"))()
        producer = fixture_member("producer", name="codex-producer", backend=staff.CodexBackend(self.home / ".codex2"),
            doc=staff.LiveDoc(machine, self.root / "codex-producer/plan.md"),
            worktree=staff.PresentWorktree(machine, self.root / "codex-producer"))
        for name, paused, document_machine, worktree_machine in (
                ("paused-producer", True, machine, machine),
                ("remote-document-producer", False, remote.other_machine(), machine),
                ("remote-worktree-producer", False, machine, remote.other_machine())):
            excluded = fixture_member("producer", name=name,
                doc=staff.LiveDoc(document_machine, self.root / name / "plan.md"),
                worktree=staff.PresentWorktree(worktree_machine, self.root / name))
            if paused:
                _ = staff.set_hold(str(excluded.id), staff.Paused("now", "user", "hold"))
        registry = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf",
                                  {'roles': {'producer': 'codex:gpt-test:high'}})
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(registry.parent), "PATH": MODELS_RESOLVER_PATH})))
        before = Path(os.environ["STAFF_FILE"]).read_bytes()

        observed: list[Path] = []
        def move(row: staff.StaffRow, record: staff.StaffSnapshot, target_label: str,
                 why: str, run: Path) -> accounts.SessionMoveOutcome:
            del why
            self.assertEqual(record.backends[row.id].family, "codex")
            self.assertEqual((target_label, run), ("codex1", self.root / "worker-run"))
            observed.append(agent_accounts.workers_home())
            return (accounts.SessionMoveRefused(row.id, "source process could not stop") if row.id == failed.id
                    else stop_results.ResumePending(row.id, target_label, "destination is not ready"))

        with (patch.object(pane_moves, "move_worker", side_effect=move) as stopped,
              patch.object(stop_resume, "move_sessions", return_value=[stop_results.ResumePending(
                  producer.current_session, "codex1", "destination is not ready")]) as producer_move):
            code, output, errors = self.run_cli("swap", "workers", "codex1")
        self.assertEqual((code, errors), (1, ""), errors)
        self.assertEqual(agent_accounts.workers_home(), target)
        self.assertEqual(Path(os.environ["STAFF_FILE"]).read_bytes(), before)
        self.assertEqual({cast(staff.StaffRow, entry.args[0]).id for entry in stopped.call_args_list}, {failed.id, pending.id})
        self.assertEqual(stopped.call_count, 2)
        producer_move.assert_called_once_with([str(producer.current_session)], "codex1", why="by hand",
                                             cause="by hand", source_accounts={},
                                             intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT, user_command=True)
        self.assertEqual(observed, [target, target])
        self.assertEqual(self.run_cli("role", "workers"), (0, "codex1\n", ""))
        lines = output.splitlines()
        self.assertEqual(len(lines), 3)
        failed_line = next(line for line in lines if failed.id in line)
        self.assertIn("source process could not stop", failed_line)
        self.assertNotIn("resumed", failed_line)
        pending_line = next(line for line in lines if pending.id in line)
        self.assertIn("pending", pending_line)
        self.assertIn("codex1", pending_line)
        self.assertNotIn("failed", pending_line)
        with (patch.object(pane_moves, "preview_worker", return_value=accounts.SessionMoveRefused(
                  failed.id, "preview refusal")) as preview,
              patch.object(stop_resume, "move_sessions") as producer_move):
            code, output, errors = self.run_cli("swap", "workers", "codex1", "--dry-run")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual({cast(staff.StaffRow, entry.args[0]).id for entry in preview.call_args_list}, {failed.id, pending.id})
        self.assertEqual(len(output.splitlines()), 3)
        self.assertIn(f"{producer.name} ({producer.id}): would stop and resume", output)
        producer_move.assert_not_called()

    def test_worker_release_refusals_name_the_reason_and_next_action(self) -> None:
        _ = self.workers_fixture()
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "fixture selection", datetime.now(timezone.utc).isoformat()))
        worker = self.workers_member()
        before = Path(os.environ["STAFF_FILE"]).read_bytes()
        for result, reason, action in (
            (accounts.SessionMoveRefused(worker.id, "source is absent; check the staff row and retry"),
             "source is absent", "check the staff row and retry"),
            (accounts.SessionMoveRefused(worker.id, "fixture stop failed; inspect the source session and retry"),
             "fixture stop failed", "inspect the source session and retry"),
        ):
            with self.subTest(reason=reason), patch.object(pane_moves, "move_worker", return_value=result) as stopped:
                code, output, errors = self.run_cli("move", "workers", "codex1")
                self.assertEqual((code, output), (1, ""))
                self.assertEqual(len(errors.splitlines()), 1)
                self.assertIn(worker.id, errors)
                self.assertIn(reason, errors)
                self.assertIn(action, errors)
                self.assertEqual(cast(staff.StaffRow, stopped.call_args.args[0]).id, worker.id)
                self.assertEqual(stopped.call_count, 1)
                self.assertEqual(Path(os.environ["STAFF_FILE"]).read_bytes(), before)

    def test_worker_release_when_not_running_leaves_resume_pending(self) -> None:
        _ = self.workers_fixture()
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "fixture selection", datetime.now(timezone.utc).isoformat()))
        worker = self.workers_member()
        before = Path(os.environ["STAFF_FILE"]).read_bytes()
        with patch.object(pane_moves, "move_worker",
                          return_value=stop_results.ResumePending(worker.id, "codex1", "destination is not ready")) as stopped:
            code, output, errors = self.run_cli("move", "workers", "codex1")
        self.assertEqual((code, output), (1, ""))
        self.assertEqual(len(errors.splitlines()), 1)
        self.assertIn(f"{worker.id}: stopped, resume pending on codex1:", errors)
        self.assertEqual(cast(staff.StaffRow, stopped.call_args.args[0]).id, worker.id)
        self.assertEqual(stopped.call_count, 1)
        self.assertEqual(Path(os.environ["STAFF_FILE"]).read_bytes(), before)


    def test_numbered_workers_targets_keep_the_selected_home_with_real_or_shared_entries(self) -> None:
        target = "codex2"
        for shared in (False, True):
            with self.subTest(shared=shared, target=target):
                default, _ = self.workers_fixture()
                if shared:
                    _ = (default / "config.toml").write_text("own config")
                    (default / "sessions").mkdir(exist_ok=True)
                    for name in ("config.toml", "sessions"):
                        _ = (self.home / ".codex1" / name).symlink_to(default / name)
                self.assertEqual(self.run_cli("set-role", "workers", "codex1"), (0, "", ""))
                report = cast(agent_accounts.Report, self.codex_reads.return_value)
                report.email = "default@example.invalid"
                report.source = agent_accounts.CodexHomeSource(default)
                worker = self.workers_member()
                before = self.role_files(), Path(os.environ["STAFF_FILE"]).read_bytes()
                with (patch.object(pane_moves, "move_worker",
                                   return_value=stop_results.ResumePending(worker.id, target, "destination is not ready")) as stop,
                      patch.object(pane_moves, "preview_worker", return_value=pane_moves.WorkerResume(
                          worker_panes.StoppedWorker(worker, "fixture-pane", "fixture-terminal"),
                          "impl", "codex1", worker_panes.LaunchPolicy(
                              models_registry.LaunchSettings("codex", "fixture-model", "medium", ""),
                              "workspace-write", "", ())))):
                    code, stdout, stderr = self.run_cli("swap", "workers", target, *([] if shared else ["--dry-run"]))
                self.assertEqual((code, stderr), (1 if shared else 0, ""))
                if shared:
                    self.assertIn("pending", stdout)
                    self.assertEqual(cast(staff.StaffRow, stop.call_args.args[0]).id, worker.id)
                    self.assertEqual(stop.call_count, 1)
                else:
                    self.assertEqual(stdout, f"{worker.name} ({worker.id}): would stop and resume the same conversation on {target} in its worker pane\n")
                    self.assertEqual((self.role_files(), Path(os.environ["STAFF_FILE"]).read_bytes()), before)
                    stop.assert_not_called()
                    self.assertEqual(self.run_cli("set-role", "workers", target), (0, "", ""))
                self.assertEqual(agent_accounts.workers_home(), default)
                self.assertEqual(self.run_cli("role", "workers"), (0, target + "\n", ""))
                self.assertEqual(accounts.role_account("workers").home, default)
                self.assertEqual(json.loads(accounts.accounts_config_file().read_text())["workers"], target)

    def test_workers_swap_checks_usage_and_credit_policy_before_changing_roles(self) -> None:
        _, target = self.workers_fixture()
        now = datetime.now(timezone.utc)
        cases = (
            ("role-write-refused", "on", accounts.AccountsError("role write refused"), False, False,
                agent_accounts.Report("Codex", email="target@example.invalid")),
            ("credits-disabled", "off", None, True, False, agent_accounts.Report("Codex", email="target@example.invalid",
                quotas=[agent_accounts.Quota("Weekly", 100, now + timedelta(days=1))], credit_balance="6370")),
            ("exhausted", "on", None, True, False, agent_accounts.Report("Codex", email="target@example.invalid",
                five_hour=agent_accounts.Quota("5-hour", 100, now + timedelta(hours=1)),
                quotas=[agent_accounts.Quota("Weekly", 20, now + timedelta(days=1))], credit_balance="0")),
            ("credits", "on", None, False, False, agent_accounts.Report("Codex", email="target@example.invalid",
                five_hour=agent_accounts.Quota("5-hour", 100, now + timedelta(hours=1)), credit_balance="5")),
            ("unknown", "on", None, False, True, agent_accounts.Report("Codex", problem="read failed")),
            ("stale", "on", None, False, True, agent_accounts.Report("Codex", five_hour=agent_accounts.Quota("5-hour", 0, now - timedelta(seconds=1)),
                quotas=[agent_accounts.Quota("Weekly", 0, now + timedelta(days=1))], credit_balance="0")),
        )
        for case, credits, write_error, refusal, anomalies, report in cases:
            with (self.subTest(case=case), patch.object(stop_resume, "stop") as stop,
                  patch.object(accounts, "_write_role", wraps=getattr(accounts, "_write_role"), side_effect=write_error)):
                self.write_note("codex1", "target@example.invalid", use_credits=credits)
                report.source = agent_accounts.CodexHomeSource(target)
                self.codex_reads.return_value = report
                before = self.role_files()
                code, stdout, stderr = self.run_cli("swap", "workers", "codex1")
                stop.assert_not_called()
                if write_error:
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("role write refused", stderr)
                    self.assertEqual(self.role_files(), before)
                elif refusal:
                    self.assertNotEqual(code, 0)
                    self.assertIn("codex1", stdout + stderr)
                    self.assertIn("~/.codex1", stdout + stderr)
                    self.assertEqual(self.role_files(), before)
                    if credits == "off":
                        self.assertIn("is used up and set not to use credits; choose another account or wait for reset", stdout + stderr)
                        self.assertIn("codex1 (~/.codex1)", stdout + stderr)
                else:
                    self.assertEqual(code, 0)
                    self.assertEqual(self.run_cli("role", "workers"), (0, "codex1\n", ""))
                    if anomalies:
                        self.assertEqual(len(stderr.splitlines()), 1)
                        self.assertIn("accounts: anomaly: codex1 (~/.codex1):", stderr)
                        self.assertEqual(stdout, "\n")

    def test_codex_log_directory_is_own_state(self) -> None:
        _, target = self.workers_fixture()
        (target / "log").mkdir()
        self.assertEqual(self.run_cli("check", "codex1"), (0, "", ""))

    def test_codex_setup_reports_preparation_failure_without_a_login_command(self) -> None:
        self.write_note("codex1", "target@example.invalid")
        with patch.object(agent_accounts, "prepare_codex_home",
            return_value=agent_accounts.CodexHomePreparationFailed("first start reached its limit")) as prepare:
            result, stdout, stderr = self.run_cli("setup", "codex1")
        self.assertNotEqual(result, 0)
        prepare.assert_called_once_with(self.home / ".codex1")
        self.assertNotIn("codex login", stdout)
        self.assertIn("limit", stderr + stdout)

    def test_codex_setup_warns_that_login_without_home_changes_the_default_account(self) -> None:
        self.write_note("codex1", "target@example.invalid")
        result, stdout, stderr = self.run_cli("setup", "codex1")
        self.assertEqual((result, stderr), (0, ""))
        command = stdout.index(f"env CODEX_HOME={shlex.quote(str(self.home / '.codex1'))} codex login")
        warning = stdout[command:].splitlines()[1:]
        self.assertTrue(warning)
        self.assertIn("~/.codex", " ".join(warning))
        self.assertIn("CODEX_HOME", " ".join(warning))

    def test_codex_setup_wait_line_reaches_a_pipe_before_initialize_answers(self) -> None:
        self.write_note("codex1", "target@example.invalid")
        ready = self.root / "server-ready"
        release = self.root / "server-release"
        binary = self.root / "bin"
        binary.mkdir()
        server = binary / "codex"
        _ = server.write_text(f"#!{sys.executable}\n" + """import json
import os
import sys
import time
from pathlib import Path
request = json.loads(sys.stdin.readline())
Path(os.environ["TEST_SERVER_READY"]).touch()
while not Path(os.environ["TEST_SERVER_RELEASE"]).exists():
    time.sleep(0.01)
print(json.dumps({"id": request["id"], "result": {}}), flush=True)
_ = sys.stdin.read()
""")
        server.chmod(0o700)
        environment = {**os.environ, "PATH": f"{binary}{os.pathsep}{os.defpath}",
            "PYTHONDONTWRITEBYTECODE": "1", "TEST_SERVER_READY": str(ready), "TEST_SERVER_RELEASE": str(release)}
        process = subprocess.Popen([str(accounts.SCRIPTS / "lib" / "py"), str(Path(accounts.__file__)), "setup", "codex1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
        try:
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "The fake server must wait for its startup answer")
            self.assertIsNone(process.poll())
            self.assertIsNotNone(process.stdout)
            assert process.stdout is not None
            output_pipe = cast(TextIO, process.stdout)
            with selectors.DefaultSelector() as selector:
                _ = selector.register(output_pipe, selectors.EVENT_READ)
                self.assertTrue(selector.select(timeout=TEST_HANG_GUARD_SECS), "The setup wait line must be flushed to its pipe")
            line = output_pipe.readline()
            self.assertIn("initialize", line)
            self.assertIn("limit", line)
            self.assertNotIn("codex login", line)
        finally:
            release.touch()
            try:
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                process.kill()
                output, errors = process.communicate()
        self.assertEqual((process.returncode, errors), (0, ""))
        self.assertIn(f"env CODEX_HOME={shlex.quote(str(self.home / '.codex1'))} codex login", output)

    def test_table_workers_role_ignores_conflicting_process_home(self) -> None:
        default, target = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.assertEqual(self.run_cli("set-role", "workers", "codex1"), (0, "", ""))
        with patch.dict(os.environ, {"CODEX_HOME": str(default)}):
            rows = self.status_rows()[1:]
        self.assertEqual([(row[0], row[2]) for row in rows], [("~/.codex", "spare"), ("~/.codex1", "workers ✓ 0 (busy 0, idle 0, paused 0, exited 0)")])
        self.assertEqual(agent_accounts.workers_home(), target)

    def test_table_keeps_workers_selection_when_a_live_read_changes_the_role(self) -> None:
        default, target = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.assertEqual(self.run_cli("set-role", "workers", "codex1"), (0, "", ""))
        def read(home: Path) -> agent_accounts.Report:
            if home == default:
                self.assertEqual(self.run_cli("set-role", "workers", "codex2"), (0, "", ""))
            return agent_accounts.Report("Codex", email="default@example.invalid" if home == default else "target@example.invalid",
                source=agent_accounts.CodexHomeSource(home))
        self.codex_reads.side_effect = read
        rows = self.status_rows()[1:]
        self.assertEqual([(row[0], row[2]) for row in rows], [("~/.codex", "spare"), ("~/.codex1", "workers ✓ 0 (busy 0, idle 0, paused 0, exited 0)")])
        self.assertEqual(agent_accounts.workers_home(), default)
        self.assertNotEqual(target, default)

    def test_numbered_home_start_failure_row_names_setup(self) -> None:
        _, target = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        problem = 'Codex did not start at ~/.codex1; run ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup "codex1" and try again'
        startup = agent_accounts.CodexStartupFailure(target, '~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup "codex1"')
        self.codex_reads.return_value = agent_accounts.Report("Codex", problem=problem,
            source=agent_accounts.CodexHomeSource(target), codex_startup=startup)
        rows = self.status_rows()[1:]
        target_row = next(row for row in rows if row[0] == "~/.codex1")
        self.assertIn('~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup "codex1"', " ".join(target_row))

    def test_table_uses_the_startup_result_command_independently_of_problem_text(self) -> None:
        _, target = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        command = '~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup "codex1"'
        self.codex_reads.return_value = agent_accounts.Report("Codex", problem="Startup request timed out",
            codex_startup=agent_accounts.CodexStartupFailure(target, command))
        row = next(row for row in self.status_rows() if row[0] == "~/.codex1")
        self.assertEqual(row[3], command)
        self.assertEqual(len(row), len(accounts.TABLE_HEADINGS))

    def test_table_does_not_treat_similar_error_text_as_a_startup_failure(self) -> None:
        _, target = self.workers_fixture()
        self.login_directory("claude2", "main@example.invalid", default=True)
        self.codex_reads.return_value = agent_accounts.Report("Codex", problem="Codex did not start another service",
            source=agent_accounts.CodexHomeSource(target))
        row = next(row for row in self.status_rows() if row[0] == "~/.codex1")
        self.assertEqual(row[3], "unavailable")

    def test_codex_setup_rerun_finishes_preparation_without_changing_identity(self) -> None:
        self.write_note("codex1", "target@example.invalid")
        home = self.home / ".codex1"
        self.codex_login("target@example.invalid", home)
        before = (home / "auth.json").read_bytes()
        with patch.object(agent_accounts, "prepare_codex_home", return_value=agent_accounts.CodexHomePrepared()) as prepare:
            result, stdout, stderr = self.run_cli("setup", "codex1")
        self.assertEqual((result, stderr), (0, ""))
        _ = prepare.assert_awaited_once_with(home)
        self.assertEqual((home / "auth.json").read_bytes(), before)
        lines = stdout.splitlines()
        self.assertIn("initialize", lines[0])
        self.assertIn("limit", lines[0].lower())
        self.assertLess(stdout.index("initialize"), stdout.index(f"env CODEX_HOME={shlex.quote(str(self.home / '.codex1'))} codex login"))

    def test_legacy_unit_role_file_leaves_workers_unconfigured(self) -> None:
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"unit": "claude3"}')
        message = "accounts: workers has no mapped account; run accounts.py set-role workers <codexN>"
        self.assertEqual(self.run_cli("role", "workers"), (1, "", message + "\n"))
        with self.assertRaises(ValueError) as refused:
            _ = agent_accounts.workers_home()
        self.assertEqual(str(refused.exception), message)

    def test_trust_skips_relative_and_empty_parts_and_keeps_the_other_folders(self) -> None:
        paths = self.write_trust_fixture()
        write_account_settings(self.trust_config, folders=("relative", "", "~/worktrees"))
        code, _output, error = self.run_cli("trust")
        self.assertEqual(code, 0, error)
        self.assertEqual(error.splitlines(), ["accounts: anomaly: trust folder is not an absolute path"] * 2)
        for path in paths:
            saved = cast(dict[str, object], json.loads(path.read_text()))
            projects = cast(dict[str, dict[str, object]], saved["projects"])
            self.assertTrue(projects[str(self.home / "worktrees")]["hasTrustDialogAccepted"])
















@final
class PickerTime(datetime):
    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls(2026, 10, 13, 12, tzinfo=timezone.utc).astimezone(tz)


ZERO_AGE = timedelta()


NO_PICK_EXCLUSIONS: frozenset[str] = frozenset()
NO_PICK_KEEP = accounts.NoKeep()


def write_pane_move_staff_settings(config: Path, *, system_root: Path | None = None) -> dict[str, str]:
    """Write private settings for the staff fixture before it starts."""
    _ = (config / "staff.conf").write_text(
        "# range: 0.01..60\noperation_lock_seconds=5\n"
        + "# range: 0.01..60\nremote_seconds=5\n"
        + f"producer_workspace=producers\nproducer_folder_root={config / 'docs'}\n", encoding="utf-8")
    _ = (config / "build_folders.conf").write_text(
        f"roots.build={config / 'build'}\nroots.session={config / 'sessions'}\n"
        + f"roots.system={system_root or config}\nroots.workspace={config / 'worktrees'}\n"
        + "# whole: 1..\nnames.suffix_length=8\n"
        + "names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789\n"
        + "patterns.legacy-unique={purpose}{suffix}\n"
        + "# range: 0..\nlocks.probe_wait_seconds=0.25\n"
        + "# range: 0.001..\nlocks.probe_retry_seconds=0.005\n", encoding="utf-8")
    return {"CONF_DIR": str(config), "MODELS_CONFIG_FILE": ""}


PANE_WORKER_MOVE_CONFIG = FixtureConfiguration((
    ("accounts.conf", b"# whole: 1..\nrole_map_timeout_seconds=20\n"
                      + b"# whole: 1..\nremote_group_registration_expiry_seconds=600\n"
                      + b"# range: 0..\nrole_map_busy_retry_seconds=0\n"
                      + b"# whole: 1..\ntranscript_chunk_bytes=65536\n"
                      + b"# whole: 1..\ngroup_stop_drain_seconds=60\n"
                      + b"# whole: 1..\nusage_stale_minutes=10\n"
                      + b"codex_credit_accounts=none\n"),
    ("statusline.conf", b""),
))


@final
class PaneWorkerMoveTests(unittest.TestCase):
    """Move native workers with isolated staff, accounts, processes, and panes."""

    def __init__(self, methodName: str = "runTest", *, configuration: FixtureConfiguration = PANE_WORKER_MOVE_CONFIG,
                 test_roles: bool = False, replay_test_move: bool = False) -> None:
        from scripts.agents import restart

        super().__init__(methodName)
        self.configuration = configuration
        self.test_roles = test_roles
        self.replay_test_move = replay_test_move
        self.fixture = StaffTestCase()
        self.root = Path()
        self.world = pane_move_fixture()
        self.run_dir = Path()
        self.owner_id = staff.StaffId("")
        self.stop = MagicMock()
        self.target_check = MagicMock()
        self.saved_session_launch = restart.session_launch

    @property
    def owner(self) -> staff.StaffRow:
        row = staff.by_id(self.owner_id)
        assert row is not None
        return row

    def move(self, target: str, *, why: str = "") -> accounts.GroupMoveStarted | accounts.GroupMoveStartFailed:
        if target.startswith("codex"):
            role_map.write_role_map(role_map.RoleMapChange("workers", target, "fixture selection", datetime.now(timezone.utc).isoformat()))
        result = accounts.move_workers(target, why=why)
        assert isinstance(result, (accounts.GroupMoveStarted, accounts.GroupMoveStartFailed))
        return result

    @override
    def setUp(self) -> None:
        from scripts.production import staff_test_support

        _ = self.enterContext(patch.object(staff_test_support, "config_environment", write_pane_move_staff_settings))
        self.fixture = set_up_fixture(self.addCleanup, StaffTestCase())
        self.root = self.fixture.root
        from scripts.agents import restart
        from scripts.lib.test_models_registry import write_registry
        from scripts.lib import unit_runs

        self.world = pane_move_fixture()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        prefix = "i1716-fixture-12-" if self.test_roles else ""
        runner = fixture_member("test_showrunner" if self.test_roles else "showrunner", name=prefix + "showrunner")
        self.owner_id = fixture_member("test_unit" if self.test_roles else "unit", name=prefix + "director", parent=runner.id,
                                       worktree=staff.PresentWorktree("natedev", self.root)).id
        if self.replay_test_move:
            # Supply the members of a saved batch. Group selection has separate tests.
            def saved_workers(record: staff.StaffSnapshot, _family: str) -> list[staff.StaffRow]:
                return record.find(kind="test_worker")

            _ = self.enterContext(patch.object(accounts, "_workers_move_rows", side_effect=saved_workers))
        atomic_file.write_text_atomic(self.run_dir / unit_runs.STATE_FILE,
                                      json.dumps({unit_runs.OWNER_FIELD: self.owner_id}))
        self.world.add(self.owner, "w1:p0")
        config = self.root / "conf"
        self.configuration.copy_to(config)
        system_root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="move-", dir="/tmp")))
        _ = write_pane_move_staff_settings(config, system_root=system_root)
        _ = (config / "detached_runs.conf").write_text("# whole: 1..\nprocess_check_seconds=5\n", encoding="utf-8")
        _ = (config / "postmaster.conf").write_text(
            "# range: 0..\nwait_seconds=3\n"
            + "# range: 0..\nclaim_grace_seconds=15\n"
            + "# range: 0..\nheartbeat_max_age_seconds=2\n"
            + "# range: 0.001..\npoll_seconds=0.05\n", encoding="utf-8")
        write_session_retries_fixture(config)
        _ = (config / "direct.conf").write_text("# range: 0.1..0.9\nworker_split_ratio=0.667\n"
                                               + "# whole: 1..\nunit_compact_above_tokens=43000\n"
                                               + "# range: 1..1800\nworker_compact_seconds=300\n"
                                               + "# range: 0.01..600\nworker_publish_lock_seconds=15\n"
                                               + "# range: 1..600\npane_agent_start_seconds=90\n")
        _ = (config / "shutdown.conf").write_text(
            "# whole: 1..300\nstop_grace_seconds=2\n"
            + "# whole: 1..300\nkill_grace_seconds=5\n"
            + "# whole: 1..300\nmove_stop_margin_seconds=10\n"
            + "# range: 0..300\nstart_seconds=20\n"
            + "# range: 0..300\nstay_seconds=10\n", encoding="utf-8")
        _ = write_registry(config / "models.conf")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "MODELS_CONFIG_PUBLISH": "0",
            "UNIT_RUN_DIR": str(self.run_dir), "XDG_STATE_HOME": str(self.root / "state"),
            "HERDR_PLATFORM": "linux", "HERDR_PROC": str(self.world.process_root),
        })))
        _ = self.enterContext(patch.object(unit_runs, "RUN_ROOT", self.root / "runs"))
        _ = self.enterContext(patch.object(unit_runs, "FORMER_RUN_ROOT", self.root / "former"))
        _ = self.enterContext(patch.object(herdr, "Herdr", return_value=self.world))
        _ = self.enterContext(patch.object(pane_reader, "native_process", side_effect=self.world.native_process))
        _ = self.enterContext(patch.object(herdr, "_startup_processes", side_effect=self.world.descendants))
        _ = self.enterContext(patch.object(herdr, "launch_prepared_agent", side_effect=self.world.launch))
        self.stop = cast(MagicMock, self.enterContext(patch.object(restart, "stop_row", side_effect=self.stop_worker)))
        _ = self.enterContext(patch.object(accounts, "_codex_move_target", side_effect=self.codex_target))
        _ = self.enterContext(patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(accounts.NamedAccount("claude2", self.root / ".claude2"))))
        _ = self.enterContext(patch.object(accounts, "_codex_account_home", side_effect=self.account_home))
        _ = self.enterContext(patch.object(accounts, "codex_home_label", side_effect=self.account_label))
        _ = self.enterContext(patch.object(accounts, "claude_config_label", side_effect=self.account_label))
        _ = self.enterContext(patch.object(accounts, "claude_account_dir", side_effect=self.account_home))
        _ = self.enterContext(patch.object(accounts, "account_directory_readiness", return_value=accounts.AccountDirectoryReady("fixture")))
        _ = self.enterContext(patch.object(accounts, "prepare_claude_launch", side_effect=self.prepare_claude))
        _ = self.enterContext(patch.object(agent_accounts, "codex_account_home", side_effect=self.codex_home))
        _ = self.enterContext(patch.object(restart, "session_launch", return_value=("claude", {"CLAUDE_CONFIG_DIR": str(self.root / ".claude1")}, [])))
        _ = self.enterContext(patch.object(agent_accounts, "codex_home_role_label", side_effect=self.account_label))
        self.target_check = cast(MagicMock, self.enterContext(patch.object(herdr, "check_target", return_value=True)))
        _ = self.enterContext(patch.object(sessions, "session_liveness", side_effect=self.claude_live))
        _ = self.enterContext(patch.object(account, "process_config_dir", side_effect=self.claude_process_home))
        _ = self.enterContext(patch.object(account, "process_codex_home", side_effect=self.codex_process_home))
        _ = self.enterContext(patch.object(herdr, "read_conversation", side_effect=self.conversation))

    def stop_worker(self, row: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
        self.assertAlmostEqual(deadline - time.monotonic(), 17, delta=0.5)
        return self.world.stop(row, client)

    def account_home(self, label: str) -> Path:
        return self.root / ("." + label)

    @staticmethod
    def account_label(home: Path) -> str:
        return home.name.removeprefix(".")

    def prepare_claude(self, label: str, *, resume: bool) -> accounts.PreparedAccount:
        self.assertTrue(resume)
        return accounts.PreparedAccount({"CLAUDE_CONFIG_DIR": str(self.account_home(label))}, frozenset())

    def codex_home(self, label: str) -> agent_accounts.CodexHomeHoldingLogin:
        return agent_accounts.CodexHomeHoldingLogin(label, self.account_home(label), "fixture")

    def codex_target(self, label: str) -> accounts.SelectableCodexAccount:
        home = self.codex_home(label)
        return accounts.SelectableCodexAccount(home.home, home.login, home.label)

    def claude_process_home(self, pid: int) -> account.ConfiguredClaudeFolder:
        return account.ConfiguredClaudeFolder(self.process_home(pid, "CLAUDE_CONFIG_DIR", ".claude1"))

    def codex_process_home(self, pid: int) -> account.ProcessCodexHome:
        return account.ProcessCodexHome(self.process_home(pid, "CODEX_HOME", ".codex1"))

    def process_home(self, pid: int, key: str, default: str) -> Path:
        identity = self.world.processes[pid].current_identity
        request = next((item for item in reversed(self.world.requests) if identity in item[1]), None)
        return Path(request[2][key]) if request is not None else self.root / default

    def claude_live(self, identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
        pid = next((pid for pid, kind, _ in self.world.foreground.values()
                    if kind == "claude" and self.world.processes[pid].current_identity == identity), None)
        return sessions.LiveSessionProcess(pid) if pid is not None else sessions.SessionNotLive()

    def conversation(self, identity: str, kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
        candidates = [(pid, family) for pid, family, _ in self.world.foreground.values()
                      if self.world.processes[pid].current_identity == identity and (not kind or family == kind)]
        return herdr.LiveConversation(cast(Literal["claude", "codex"], candidates[0][1]), (candidates[0][0],)) if candidates else herdr.StoppedConversation()

    def worker(self, name: str = "implementer", *, family: Literal["claude", "codex"] = "claude", live: bool = True) -> staff.StaffRow:
        from scripts.lib.test_models_registry import write_registry

        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high' if family == 'claude' else 'codex:gpt-test:high, claude:opus:xhigh'},
        })
        row = fixture_worker(name, self.owner.id, backend=staff.ClaudeBackend() if family == "claude" else staff.CodexBackend(self.root / ".codex1"))
        pane = "w1:p" + str(len(self.world.locations))
        self.world.add(row, pane, family=family, live=live)
        idle_transcript(row)
        return row

    def dispatch(self, row: staff.StaffRow, role: str = "impl", status: str = "active") -> None:
        if role in staff.WORKER_ROLES:
            _ = staff.set_worker_role(row.id, staff.KnownWorkerRole(role))
        _ = staff.set_run(self.owner.id, staff.OpenRun(self.run_dir))
        atomic_file.write_text_atomic(self.run_dir / "progress_history_state.json", json.dumps({
            "owner_staff_id": self.owner.id, "history_file": str(self.run_dir / "history.jsonl"),
            "pass": {row.name: {"worker_id": row.id, "team_slot": row.name, "kind": role,
                                 "status": status, "started_at": time.time(), "instance_id": "dispatch-" + row.name,
                                 "launcher_command": ["assign.sh", "--to", row.name]}}}))
        if status == "active":
            from scripts.direct import progress_history
            from scripts.production import worker_admission

            instance = "dispatch-" + row.name
            line = (f'Read the unchanged prompt file "{self.root / "prompt.md"}". '
                    f"End your final reply with this line alone: DONE {instance}\n"
                    "A reply that waits on a detached run is not final.")
            progress_history.save_dispatch_delivery(self.run_dir, instance,
                pass_recorder.DispatchDelivery(line, instance, str(self.root / "reply.md")))
            backend = staff.backend(row)
            assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
            entry = ({"type": "event_msg", "payload": {"type": "user_message", "message": line}}
                     if isinstance(backend, staff.CodexBackend) else
                     {"type": "user", "message": {"role": "user", "content": line}})
            atomic_file.write_text_atomic(worker_admission.transcript_source(row, backend), json.dumps(entry) + "\n")
        if status == "completed":
            from scripts.production import worker_admission

            backend = staff.backend(row)
            assert isinstance(backend, staff.ClaudeBackend)
            atomic_file.write_text_atomic(worker_admission.transcript_source(row, backend), json.dumps({
                "type": "assistant", "message": {"content": [{"type": "text", "text": "DONE dispatch-" + row.name}]}}) + "\n")

    def test_busy_move_keeps_the_pane_and_conversation_and_rerun_changes_nothing(self) -> None:
        row = self.worker()
        row = staff.set_home(row.id, staff.SessionHome(self.root / ".claude1"))
        _ = self.fixture.worker_run("a-first", "unit", self.owner.current_session, director_run=True,
            passes=({"worker_id": row.id, "kind": "review", "status": "active", "started_at": 0,
                     "instance_id": "old-dispatch", "launcher_command": ["assign.sh", "--old"]},))
        self.run_dir = self.fixture.worker_run("z-own", "unit", self.owner.current_session)
        self.dispatch(row)
        before = staff.snapshot()
        result = self.move("claude2", why="quota")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.world.launches, [herdr.ExistingPane("w1:p1", "terminal-w1:p1")])
        self.assertIn(row.current_session, self.world.requests[0][1])
        prompt = next(command for command in self.world.commands if command[:2] == ("agent", "prompt"))
        self.assertIn("Continue pass dispatch-implementer", prompt[-1])
        self.assertIn("moved from claude1 to claude2", prompt[-1])
        self.assertEqual(self.target_check.call_args.args[0], row.current_session)
        self.assertEqual(cast(herdr.HerdrPlace, self.target_check.call_args.kwargs["place"]).pane, "w1:p1")
        moved = staff.by_id(row.id)
        assert moved is not None
        self.assertEqual(moved.home, staff.SessionHome(self.root / ".claude2"))
        self.assertEqual(tuple(replace(member, home=row.home) if member.id == row.id else member
                               for member in staff.snapshot().rows), before.rows)
        after_move = self.fixture.staff_state()
        journal = moves.store_file().read_bytes()
        with patch.object(moves, "append_move", wraps=moves.append_move) as append:
            rerun = self.move("claude2")
        append.assert_not_called()
        self.assertEqual(rerun.returncode, 0)
        self.assertEqual(moves.store_file().read_bytes(), journal)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.fixture.staff_state(), after_move)
        self.assertEqual(self.world.closed, [])
        self.assertIn("w1:p0", self.world.foreground)
        self.assertEqual([item["kind"] for item in moves.read_moves()], ["requested", "confirmed"])
        self.assertEqual(moves.read_moves()[0].get("terminal"), "terminal-w1:p1")

    def test_idle_move_sends_no_prompt_and_does_not_touch_sibling_or_director(self) -> None:
        row = self.worker()
        self.dispatch(row, status="completed")
        sibling = fixture_member("unit", name="sibling", parent=self.owner.parent)
        self.world.add(sibling, "w2:p8")
        processes = {pane: value for pane, value in self.world.foreground.items() if pane != "w1:p1"}
        before = self.fixture.staff_state()
        self.stop.side_effect = self.world.stop
        result = self.move("claude2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(command[:2] == ("agent", "prompt") for command in self.world.commands))
        self.assertEqual({pane: self.world.foreground[pane] for pane in processes}, processes)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual(self.world.launches, [])
        self.assertEqual(self.world.requests, [])
        self.assertNotIn("w1:p1", self.world.locations)
        self.assertIn("idle pane closed", result.stdout)
        self.stop.assert_not_called()
        self.assertEqual(self.fixture.staff_state(), before)
        self.assertIsInstance(result, accounts.GroupMoveStarted)
        self.assertNotIn("nothing to move", result.stderr)
        self.assertEqual(moves.read_moves(), [])

    def test_move_elapsed_time_includes_stopping_the_worker(self) -> None:
        from scripts.agents import restart
        from scripts.herdr import pane_launch
        from scripts.production import worker_admission

        for name, pane, saved_model, role_effort, turn_model, turn_effort in (
            ("implementer", "w1:p1", "", "", "", ""),
            ("reviewer", "w1:p2", "", "high", "opus", "xhigh"),
            ("tester", "w1:p3", "", "high", "opus", ""),
            ("saved-opus", "w1:p4", "opus", "high", "claude-opus-5-5", ""),
            ("empty-saved-model", "w1:p5", "", "medium", "opus", ""),
        ):
            with self.subTest(worker=name):
                row = self.worker(name)
                self.dispatch(row)
                source = worker_admission.transcript_source(row, staff.ClaudeBackend())
                final_turn: dict[str, object] = {}
                if turn_model:
                    records = pane_launch.record_directory() / f"{self.world.session}.json"
                    entry = pane_launch.read_strict(records)[pane]
                    entry["model"] = saved_model
                    pane_launch.write(records, entry)
                    _ = write_registry(self.root / "conf/models.conf", {
                        'roles': {'worker.implement': 'claude:' + f'sonnet:{role_effort}' + ', ' + 'codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
                    })
                    final_turn = {"type": "assistant", "message": {"model": turn_model}}
                    if turn_effort:
                        final_turn["effort"] = turn_effort
                    with source.open("a") as stream:
                        _ = stream.write(json.dumps({
                            "type": "assistant", "message": {"model": "sonnet"}, "effort": "high",
                        }) + "\n")
                launch = self.saved_session_launch if final_turn else restart.session_launch
                with (patch.object(time, "monotonic", return_value=100.0) as clock,
                      patch.object(restart, "session_launch", launch)):
                    def stop(worker: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
                        stopped = self.stop_worker(worker, client, deadline=deadline)
                        if final_turn:
                            with source.open("a") as stream:
                                _ = stream.write(json.dumps(final_turn) + "\n")
                        clock.return_value = 102.5
                        return stopped

                    self.stop.side_effect = stop
                    result = self.move("claude2")
                self.assertEqual(result.returncode, 0, result.stderr)
                outcome = next(item for item in result.outcomes if item.session_id == row.id)
                assert isinstance(outcome, stop_results.ClaudeUp)
                self.assertEqual(outcome.elapsed_seconds, 2.5)
                self.assertIn(f"Claude is up on claude2 in {pane} (2.5 s)", result.stdout)
                if final_turn:
                    arguments = self.world.requests[-1][1]
                    self.assertEqual(arguments[:2], ["--resume", row.current_session])
                    self.assertEqual(arguments[arguments.index("--model") + 1], "sonnet")
                    self.assertEqual(arguments[arguments.index("--effort") + 1], role_effort)

    def test_codex_move_reads_the_process_account_and_resumes_the_same_thread(self) -> None:
        row = self.worker(family="codex")
        self.dispatch(row)
        result = self.move("codex2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Codex is up on codex2", result.stdout)
        self.assertEqual(self.world.requests[0][0], "codex")
        self.assertEqual(self.world.requests[0][1][:2], ["resume", row.current_session])
        self.assertEqual(self.world.requests[0][2]["CODEX_HOME"], str(self.root / ".codex2"))
        result = self.move("codex2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("unchanged; Codex runs on codex2", result.stdout)
        self.assertEqual(len(self.world.launches), 1)
        member = accounts.LiveGroupMember(str(row.current_session), row.name, "units", self.root / ".codex2")
        self.assertTrue(accounts.session_on_account(member, "codex2"))

    def test_stopped_worker_resumes_in_the_same_pane(self) -> None:
        from scripts.agents import pane_record, restart
        from scripts.herdr import pane_launch
        from scripts.production import worker_admission

        for index, (model, effort) in enumerate((("", ""), ("opus", "xhigh")), start=1):
            with self.subTest(model=model):
                row = self.worker("implementer" if index == 1 else "reviewer", live=False)
                self.dispatch(row)
                launch = restart.session_launch
                if model:
                    pane = f"w1:p{index}"
                    records = pane_launch.record_directory() / f"{self.world.session}.json"
                    pane_launch.retire_launch(records, pane, pane_launch.read_strict(records)[pane])
                    self.assertIsNone(pane_record.launch_for_session(str(row.current_session)))
                    source = worker_admission.transcript_source(row, staff.ClaudeBackend())
                    transcript = self.root / "home/.claude1/projects/project" / f"{row.current_session}.jsonl"
                    transcript.parent.mkdir(parents=True, exist_ok=True)
                    _ = source.rename(transcript)
                    with transcript.open("a") as stream:
                        _ = stream.write(json.dumps({
                            "type": "assistant", "message": {"model": model}, "effort": effort}) + "\n")
                    launch = self.saved_session_launch
                with patch.object(restart, "session_launch", launch):
                    result = self.move("claude2")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.stop.assert_not_called()
                self.assertEqual(self.world.launches, [
                    herdr.ExistingPane(f"w1:p{pane}", f"terminal-w1:p{pane}") for pane in range(1, index + 1)])
                if model:
                    arguments = self.world.requests[-1][1]
                    self.assertEqual(arguments[:2], ["--resume", row.current_session])
                    self.assertEqual(arguments[arguments.index("--model") + 1], "opus")
                    self.assertEqual(arguments[arguments.index("--effort") + 1], "high")
                self.assertEqual(self.world.closed, [])

    def test_stopped_idle_worker_move_closes_the_pane_and_keeps_the_conversation(self) -> None:
        row = self.worker(live=False)
        self.dispatch(row, status="completed")
        before = self.fixture.staff_state()
        result = self.move("claude2")
        self.assertIsInstance(result, accounts.GroupMoveStarted)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("nothing to move", result.stderr)
        self.assertEqual(self.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual(self.world.launches, [])
        self.assertEqual(self.world.requests, [])
        self.assertNotIn("w1:p1", self.world.locations)
        self.assertIn("idle pane closed", result.stdout)
        self.assertEqual(self.fixture.staff_state(), before)
        self.stop.assert_not_called()
        self.assertEqual(moves.read_moves(), [])

    def test_idle_pane_close_refusals_keep_the_worker_and_record_no_move(self) -> None:
        row = self.worker()
        before = self.fixture.staff_state()
        for refusal in (worker_panes.Kept("close is held"),
                        worker_panes.UncertainWorker(row, "pane identity is unclear")):
            with self.subTest(refusal=refusal), patch.object(worker_panes, "close", return_value=refusal):
                result = self.move("claude2")
                reason = refusal.blocker if isinstance(refusal, worker_panes.Kept) else refusal.reason
                self.assertEqual(result.outcomes, (accounts.SessionMoveRefused(row.id, reason),))
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stderr)
                self.assertEqual(self.world.closed, [])
                self.assertEqual(self.world.launches, [])
                self.assertEqual(self.world.requests, [])
                self.assertIn("w1:p1", self.world.locations)
                self.assertEqual(self.fixture.staff_state(), before)
                self.assertEqual(moves.read_moves(), [])
                self.stop.assert_not_called()

    def test_unreadable_active_dispatch_keeps_the_worker_and_reports_one_anomaly(self) -> None:
        row = self.worker()
        self.dispatch(row)
        atomic_file.write_text_atomic(self.run_dir / "progress_history_state.json", "{broken\n")
        before = self.fixture.staff_state()
        result = self.move("claude2")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.count("anomaly:"), 1)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertEqual(self.world.closed, [])
        self.assertEqual(self.world.launches, [])
        self.assertEqual(self.fixture.staff_state(), before)
        self.stop.assert_not_called()

    def test_closed_worker_move_completes_without_starting_a_pane_or_recording_a_target(self) -> None:
        from scripts.lib.test_models_registry import write_registry

        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        row = fixture_worker("closed", self.owner.id, backend=staff.ClaudeBackend())
        before = self.fixture.staff_state()
        with patch.object(moves, "append_move") as append:
            result = self.move("claude2")
        self.assertIsInstance(result, accounts.GroupMoveStarted)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.outcomes, (accounts.SessionMoveRefused(row.id, "nothing to move", 0),))
        self.assertIn("nothing to move", result.stderr)
        append.assert_not_called()
        self.stop.assert_not_called()
        self.assertEqual(self.world.launches, [])
        self.assertEqual(self.world.requests, [])
        self.assertEqual(self.fixture.staff_state(), before)

    def test_closed_worker_without_a_conversation_has_nothing_to_move(self) -> None:
        from scripts.lib.test_models_registry import write_registry

        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        row = fixture_worker("closed", self.owner.id, backend=staff.ClaudeBackend())
        empty = replace(row, current_session=staff.StaffId(""))
        record = staff.local_snapshot()
        record = replace(record, rows=tuple(empty if item.id == row.id else item for item in record.rows))
        with patch.object(staff, "local_snapshot", return_value=record), patch.object(moves, "append_move") as append:
            result = self.move("claude2")
        self.assertEqual(result.returncode, 0)
        self.assertIn("nothing to move", result.stderr)
        append.assert_not_called()
        self.assertEqual(self.world.launches, [])
        self.stop.assert_not_called()

    def test_worker_move_preview_lists_actions_and_refusals_and_counts_empty_rows(self) -> None:
        from scripts.accounts import pane_moves
        from scripts.lib.test_models_registry import write_registry
        from scripts.herdr import worker_panes

        opened = self.worker("open", family="codex")
        kept = self.worker("kept", family="codex")
        kept = staff.set_worker_role(kept.id, staff.KnownWorkerRole("impl"))
        locked = self.worker("locked", family="codex")
        stopped = self.worker("stopped", family="codex", live=False)
        unknown = self.worker("unassigned", family="codex", live=False)
        closed = fixture_worker("closed", self.owner.id, backend=staff.CodexBackend(self.root / ".codex1"))
        empty = fixture_worker("empty", self.owner.id, backend=staff.CodexBackend(self.root / ".codex1"))
        other = self.worker("other-family", family="claude")
        opened = staff.set_worker_role(opened.id, staff.KnownWorkerRole("impl"))
        stopped = staff.set_worker_role(stopped.id, staff.KnownWorkerRole("impl"))
        record = staff.local_snapshot()
        record = replace(record, rows=tuple(replace(row, current_session=staff.StaffId(""))
                                           if row.id == empty.id else row for row in record.rows))
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "fixture selection", datetime.now(timezone.utc).isoformat()))
        with (patch.object(staff, "local_snapshot", return_value=record), live_detached_run(self.run_dir, kept),
              worker_panes.worker_lock(self.owner.id, staff.WorkerName.parse(locked.name)) as hold):
            self.assertIsInstance(hold, worker_panes.WorkerLockHold)
            before = self.fixture.staff_state()
            result = accounts.move_workers("codex2", dry_run=True)
            refused = pane_moves.move_worker(locked, record, "codex2", "quota", self.run_dir)
            self.assertEqual(refused, accounts.SessionMoveRefused(locked.id, "dispatch lock is held"))
            self.assertEqual(self.fixture.staff_state(), before)
        assert isinstance(result, accounts.GroupMoveDryRun)
        self.assertEqual(sorted(result.lines), sorted((
            f"{opened.name} ({opened.id}): would close its idle pane; the next assign resumes it on codex2",
            f"{kept.name} ({kept.id}): would stop and resume the same conversation on codex2 in its worker pane; "
            + f"Detached run {kept.name} remains live. "
            + f"Result: {self.run_dir}/detached_runs/{kept.name}.json; "
            + f"log: {self.run_dir}/detached_runs/{kept.name}.log. Read it with: "
            + f"`cat -- {self.run_dir}/detached_runs/{kept.name}.json {self.run_dir}/detached_runs/{kept.name}.log`. "
            + "Its result follows this worker after the move.",
            f"{locked.name} ({locked.id}): not moved: dispatch lock is held",
            f"{stopped.name} ({stopped.id}): would close its idle pane; the next assign resumes it on codex2",
            f"{unknown.name} ({unknown.id}): would close its idle pane; the next assign resumes it on codex2",
            "2 workers: nothing to move",
        )))
        for row in (closed, empty, other):
            self.assertNotIn(str(row.id), "\n".join(result.lines))
        self.assertEqual(self.fixture.staff_state(), before)
        self.assertEqual(self.world.stops, [])
        self.assertEqual(self.world.launches, [])
        self.assertEqual(self.world.requests, [])
        _ = write_registry(self.root / "conf/models.conf", {
            'roles': {'worker.implement': 'codex:gpt-test:high, claude:opus:high', 'worker.test': 'codex:gpt-test:high, claude:opus:high', 'worker.fix': 'codex:gpt-test:high, claude:opus:high', 'worker.review': 'codex:gpt-test:high, claude:opus:xhigh'},
        }, update=True)
        pane = next(pane for pane, process in self.world.foreground.items()
                    if self.world.processes[process[0]].current_identity == kept.current_session)
        with live_detached_run(self.run_dir, kept):
            moved = pane_moves.move_worker(kept, record, "codex2", "quota", self.run_dir)
        self.assertIsInstance(moved, stop_results.ClaudeUp)
        requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested" and entry["subject"] == kept.id]
        self.assertEqual([entry.get("scope") for entry in requests], ["group"])
        self.assertEqual(self.world.closed, [])
        self.assertEqual(self.world.launches, [herdr.ExistingPane(pane, "terminal-" + pane)])
        self.assertEqual(self.world.stops, [kept.current_session])
        prompt = next(command[-1] for command in self.world.commands if command[:2] == ("agent", "prompt"))
        self.assertIn("moved from codex1 to codex2", prompt)
        self.assertIn(f"Detached run {kept.name} remains live.", prompt)
        self.assertIn(f"{self.run_dir}/detached_runs/{kept.name}.json", prompt)
        self.assertNotIn("ended with no result", prompt)

    def test_idle_worker_with_a_live_run_resumes_and_receives_its_result_on_the_target(self) -> None:
        from scripts.agents import detached_runs
        from scripts.direct import progress_history
        from scripts.lib.test_models_registry import write_registry
        from scripts.message import send, send_budget
        from scripts.production import worker

        cases: tuple[tuple[str, Literal["claude", "codex"]], ...] = (
            ("live-claude", "claude"), ("live-codex", "codex"), ("parked", "claude"),
            ("parked-launch-unavailable", "claude"))
        for name, family in cases:
            with self.subTest(case=name):
                row = self.worker(name, family=family)
                row = staff.set_worker_role(row.id, staff.KnownWorkerRole("impl"))
                run_record = self.run_dir / f"detached_runs/{row.name}.json"
                saved_options = ["--model", "opus", "--permission-mode", "bypassPermissions", "--effort", "high"]
                if name.startswith("parked"):
                    self.dispatch(row)
                    pane = next(pane for pane, process in self.world.foreground.items()
                                if self.world.processes[process[0]].current_identity == row.current_session)
                    self.world.foreground[pane][2].extend(saved_options)
                with live_detached_run(self.run_dir, row):
                    if name.startswith("parked"):
                        passed = worker_panes.worker_pass(row, self.run_dir)
                        instance = str(passed["instance_id"])
                        delivery = progress_history.dispatch_delivery(passed)
                        live = cast(detached_runs.RunRecord, json.loads(run_record.read_text()))
                        live["pane_dispatch_id"] = instance
                        atomic_file.write_text_atomic(run_record, json.dumps(live))
                        worker_name = staff.WorkerName.parse(name)
                        with worker_panes.worker_lock(self.owner.id, worker_name) as hold:
                            assert isinstance(hold, worker_panes.WorkerLockHold)
                            receipt = worker.dispatch_receipt(row, delivery.line, delivery.completion_id,
                                                              run=self.run_dir, require_transcript=True)
                            assert isinstance(receipt, worker.DispatchWaitingForRuns) and receipt.can_park
                            park = worker_panes.ParkWaitingPass(self.run_dir, instance, delivery.completion_id)
                            closed = worker.park_waiting_worker(row, hold, park, delivery, receipt)
                        self.assertIsInstance(closed, worker_panes.Closed)
                        _ = write_registry(self.root / "conf/models.conf",
                                           {
                                               'roles': {'worker.implement': 'codex:gpt-test:high, claude:sonnet:low'},
                                           }, update=True)
                    if name == "parked-launch-unavailable":
                        state_path = self.run_dir / unit_runs.STATE_FILE
                        state = cast(dict[str, object], json.loads(state_path.read_text()))
                        saved = cast(dict[str, dict[str, object]], state["pass"])[name]
                        del saved["parked_launch"]
                        atomic_file.write_text_atomic(state_path, json.dumps(state))
                        membership = staff.snapshot()
                        before = len(self.world.stops), len(self.world.launches), moves.read_moves()
                        preview = pane_moves.preview_worker(row, membership, "claude2", "quota", self.run_dir)
                        moved = pane_moves.move_worker(row, membership, "claude2", "quota", self.run_dir)
                        self.assertEqual(preview, accounts.SessionMoveRefused(
                            row.id, "anomaly: worker launch settings are unreadable: the parked worker launch is unavailable"))
                        self.assertEqual(moved, preview)
                        self.assertEqual((len(self.world.stops), len(self.world.launches), moves.read_moves()), before)
                        continue
                    context = detached_runs.resume_context(self.run_dir / "detached_runs", row.name)
                    moved = self.move(family + "2", why="quota")
                    self.assertEqual(moved.returncode, 0, moved.stderr)
                    if name == "parked":
                        self.assertIsInstance(self.world.launches[-1], herdr.SplitPane)
                        kind, arguments, _ = self.world.requests[-1]
                        self.assertEqual(kind, "claude")
                        self.assertEqual(arguments[:2], ["--resume", row.current_session])
                        model = arguments.index("--model")
                        self.assertEqual(arguments[model:model + len(saved_options)], saved_options)
                        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["instance_id"], "dispatch-" + name)
                    prompt = next(command[-1] for command in reversed(self.world.commands)
                                  if command[:2] == ("agent", "prompt"))
                    self.assertIn(context, prompt)
                    self.assertIn(f"moved from {family}1 to {family}2", prompt)
                    self.assertNotIn("ended with no result", prompt)
                    self.assertEqual(self.world.requests[-1][2]["CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"],
                                     str(self.account_home(family + "2")))
                    self.assertEqual(accounts.detached_move_context(str(row.id)), context)

                record = cast(detached_runs.RunRecord, json.loads(run_record.read_text()))
                record.update(session_dir=str(self.run_dir), label="fixture gate", done_message_file="")
                atomic_file.write_text_atomic(Path(record["log"]), "The detached check passed.\n")

                def deliver(member: staff.StaffRow, membership: staff.StaffSnapshot, text: str,
                            **options: object) -> send.Result:
                    del options
                    self.assertEqual(member.id, row.id)
                    self.assertEqual(membership.by_id(row.id), member)
                    pane = next(pane for pane, process in self.world.foreground.items()
                                if self.world.processes[process[0]].current_identity == member.current_session)
                    self.assertEqual(self.process_home(self.world.foreground[pane][0],
                        "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR", "." + family + "1"),
                        self.account_home(family + "2"))
                    self.world.prompt(pane, text, target=str(member.current_session))
                    return send.Result("sent", "moved worker received the result")

                with (patch.object(detached_runs, "_result_received", return_value=False),
                      patch.object(send, "deliver_worker_text", side_effect=deliver) as delivery,
                      patch.object(send_budget, "seconds", return_value=1),
                      patch.object(detached_runs, "result_text", return_value="The detached check passed.")):
                    result = detached_runs.CompletedCommand(0)
                    if name == "parked":
                        # The supervisor parks the result; the turn-end replay resumes the worker under its lock.
                        record.update(status="finished")
                        atomic_file.write_text_atomic(run_record, json.dumps(record))
                        self.assertEqual(detached_runs.deliver(record, result), detached_runs.PARKED_WORKER_RESULT)
                        with worker_panes.worker_lock(self.owner.id, staff.WorkerName.parse(name)) as hold:
                            assert isinstance(hold, worker_panes.WorkerLockHold)
                            held = hold
                            _ = detached_runs.submit_finished_worker_result(
                                self.run_dir, row, worker_input=detached_runs.WorkerResultInput.TYPE,
                                resume_parked=lambda: worker.restore_parked_worker(row, self.owner.id, held),
                                input_lock=held)
                        parked_record = cast(detached_runs.RunRecord, json.loads(run_record.read_text()))
                        self.assertIn("sent", parked_record.get("delivery", ""))
                    else:
                        self.assertIn("sent", detached_runs.deliver(record, result))
                delivery.assert_called_once()
                result_prompt = next(command[-1] for command in reversed(self.world.commands)
                                     if command[:2] == ("agent", "prompt"))
                self.assertIn(f"Detached run: {row.name}", result_prompt)

    def test_stopped_worker_preview_keeps_its_detached_context(self) -> None:
        from scripts.agents import detached_runs, inventory

        row = self.worker("stopped-preview", live=False)
        with (live_detached_run(self.run_dir, row),
              patch.object(inventory, "listing", return_value=[])):
            context = detached_runs.resume_context(self.run_dir / "detached_runs", row.name)
            result = accounts.move(str(row.id), "claude2", dry_run=True)
        self.assertEqual(result, accounts.MoveDryRun(str(row.id), (
            f"{row.id}: would resume on claude2 if its saved tab is local; {context}",)))

    def test_worker_name_preview_keeps_the_same_run_context_as_its_staff_id(self) -> None:
        from scripts.agents import inventory

        row = self.worker("w74", live=False)
        with (live_detached_run(self.run_dir, row),
              patch.object(inventory, "listing", return_value=[])):
            context = accounts.detached_move_context(str(row.id))
            self.assertIn(f"Detached run {row.name} remains live.", context)
            for reference in (row.name, str(row.id), str(row.current_session)):
                with self.subTest(reference=reference):
                    self.assertEqual(accounts.detached_move_context(reference), context)
                    result = accounts.move(reference, "claude2", dry_run=True)
                    self.assertEqual(result, accounts.MoveDryRun(reference, (
                        f"{reference}: would resume on claude2 if its saved tab is local; {context}",)))
        self.assertEqual(self.world.commands, [])
        self.assertEqual(self.world.launches, [])
        self.stop.assert_not_called()

    def test_worker_name_collision_between_units_has_no_detached_context(self) -> None:
        from scripts.agents import detached_run_process, detached_runs

        row = self.worker("w74", live=False)
        other_unit = fixture_member("unit", name="other-director", parent=self.owner.parent)
        other_worker = fixture_worker(row.name, other_unit.id)
        record_path = self.run_dir / "detached_runs" / f"{row.name}.json"
        pid = 90001
        record: detached_runs.RunRecord = {
            "worker": row.name, "staff_id": row.id, "run_id": row.name,
            "log": str(record_path.with_suffix(".log")), "status": "running", "pid": pid,
            "command": ["fixture-check"], "label": "private verification", "started_at": 1,
            "session_dir": str(self.run_dir), "director_dir": str(self.run_dir), "done_message_file": "",
        }
        atomic_file.write_text_atomic(record_path, json.dumps(record))
        supervisor = ["python3", "detached_runs.py", "supervise", str(record_path)]
        with patch.object(detached_run_process, "process_args", return_value=supervisor) as process_args:
            self.assertIn(f"Detached run {row.name} remains live.", accounts.detached_move_context(str(row.id)))
            self.assertEqual(accounts.detached_move_context(row.name), "")
        process_args.assert_called_once_with(pid)
        self.assertNotEqual(row.id, other_worker.id)

    def test_worker_name_collision_with_a_non_worker_has_no_detached_context(self) -> None:

        row = self.worker("w74", live=False)
        other_member = fixture_member("unit", name=row.name, parent=self.owner.parent)
        with live_detached_run(self.run_dir, row):
            self.assertIn(f"Detached run {row.name} remains live.", accounts.detached_move_context(str(row.id)))
            self.assertEqual(accounts.detached_move_context(row.name), "")
            self.assertEqual(accounts.detached_move_context(str(other_member.id)), "")

    def test_worker_name_move_puts_the_run_context_in_the_resume_text(self) -> None:
        from scripts.agents import inventory, pane_record
        from scripts.lib.script_envelope import script_prompt

        row = self.worker("w74", live=False)
        self.dispatch(row)
        pane_record.write(self.world.session, pane_record.launch("w1:p1", str(row.current_session), str(self.root),
            {"CLAUDE_CONFIG_DIR": str(self.root / ".claude1")}, ["claude", "-n", row.name]))
        result_path = self.run_dir / f"detached_runs/{row.name}.json"
        log_path = result_path.with_suffix(".log")
        context = (f"Detached run {row.name} remains live. Result: {result_path}; log: {log_path}. "
                   + f"Read it with: `cat -- {result_path} {log_path}`. Its result follows this worker after the move.")
        with (live_detached_run(self.run_dir, row),
              patch.object(inventory, "listing", return_value=[]),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_retire_prompt"),
              patch.object(stop_resume, "_stop", return_value=stop_results.NotRunning(str(row.current_session))),
              patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(123)) as launch,
              patch.object(stop_resume, "_confirm_move_start", return_value=stop_results.ClaudeUp(
                  str(row.current_session), "w1:p1", "claude2"))):
            result = accounts.move(row.name, "claude2", why="quota")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[3], script_prompt(
            "You were stopped and resumed because quota. You were moved from claude1 to claude2.\n"
            + f"Continue pass dispatch-{row.name} in this conversation. Keep the same pass id.\n{context}"))

    def test_move_workers_catches_the_worker_panes_herdr_failure(self) -> None:
        from scripts.herdr import worker_panes

        row = self.worker()
        self.dispatch(row)
        with patch.object(worker_panes, "start_or_resume", side_effect=herdr_types.HerdrFailure("fixture start failed")):
            result = self.move("claude2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("fixture start failed", result.stderr)
        self.assertEqual(self.world.launches, [])

    def test_move_workers_reads_the_same_refusal_class_from_pane_moves(self) -> None:
        from scripts.accounts import pane_moves

        row = self.worker()
        self.dispatch(row, role="unknown-role")
        with patch.object(pane_moves, "run_for_worker", return_value=self.run_dir) as read_run:
            result = self.move("claude2")
        read_run.assert_called_once_with(row, staff.local_snapshot())
        self.assertEqual(len(result.outcomes), 1)
        self.assertIs(type(result.outcomes[0]), accounts.SessionMoveRefused)
        self.assertEqual(result.returncode, 1)
        self.assertIn("dispatch role is unavailable", result.stderr)

    def test_resume_message_continues_the_moved_workers_own_pass(self) -> None:
        from scripts.lib.resume_message import AccountMove, BusyPass, resume_message

        text = resume_message("quota", move=AccountMove("claude1", "claude2"), own_pass=BusyPass("dispatch-busy"))
        self.assertIn("Continue pass dispatch-busy", text)
        self.assertIn("moved from claude1 to claude2", text)
        self.assertNotIn("idle", text)

    def test_missing_role_starts_nothing(self) -> None:
        row = self.worker()
        self.dispatch(row, role="unknown-role")
        result = self.move("claude2")
        self.assertIn("dispatch role is unavailable", result.stderr)
        self.assertEqual(self.world.launches, [])
        self.stop.assert_not_called()

    def test_unknown_worker_variants_leave_the_worker_untouched(self) -> None:
        from scripts.herdr import worker_panes

        row = self.worker()
        self.dispatch(row)
        for state in (worker_panes.UncertainWorker(row, "ambiguous identity"),
                      worker_panes.ProcessUnknownWorker(row, "w1:p1", "terminal-w1:p1", "process unreadable")):
            with self.subTest(state=state), patch.object(worker_panes, "observe", return_value=[state]):
                result = self.move("claude2")
                self.assertIn("anomaly:", result.stderr)
                self.assertEqual(self.world.launches, [])
                self.stop.assert_not_called()

    def test_stop_requires_fresh_stopped_evidence_before_resuming(self) -> None:
        row = self.worker()
        self.dispatch(row)
        with patch.object(self.world, "stop", return_value=True):
            result = self.move("claude2")
        self.assertIn("stop did not prove the worker stopped", result.stderr)
        self.assertEqual(self.world.launches, [])

    def test_a_held_worker_lock_keeps_only_that_worker(self) -> None:
        from scripts.herdr import worker_panes

        first = self.worker("first")
        second = self.worker("second")
        self.dispatch(second)
        with worker_panes.worker_lock(self.owner.id, staff.WorkerName.parse(first.name)):
            result = self.move("claude2")
        self.assertIn("dispatch lock is held", result.stderr)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.stops, [second.current_session])

    def test_every_failed_start_variant_preserves_the_row_and_sends_no_prompt(self) -> None:
        from scripts.herdr import worker_panes

        row = self.worker(live=False)
        self.dispatch(row)
        states: list[worker_panes.WorkerStart] = [
            worker_panes.IncompleteStart(row, "w1:p1", "incomplete"),
            worker_panes.AdmissionRefused("exact admission refusal"),
            worker_panes.UnpublishedWorker("w1:p1", "publication failed"),
            worker_panes.ProcessUnknownWorker(row, "w1:p1", "terminal-w1:p1", "unknown process"),
            worker_panes.UncertainWorker(row, "uncertain"),
            worker_panes.StartRefused(worker_panes.StartRefusal.ACCOUNT_UNAVAILABLE, "exact account detail"),
        ]
        before = self.fixture.staff_state()
        for state in states:
            with self.subTest(state=state), patch.object(worker_panes, "start_or_resume", return_value=state):
                result = self.move("claude2")
                self.assertNotEqual(result.returncode, 0)
                if isinstance(state, worker_panes.StartRefused):
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(state.reason.value + ": " + state.detail, result.stderr)
                if isinstance(state, worker_panes.AdmissionRefused):
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(state.reason, result.stderr)
                self.assertFalse(any(command[:2] == ("agent", "prompt") for command in self.world.commands))
                self.assertEqual(self.fixture.staff_state(), before)

    def test_incomplete_target_process_prevents_a_source_start(self) -> None:
        row = self.worker()
        self.dispatch(row)
        self.world.outcome = herdr.PromptNotSubmitted("not ready")
        result = self.move("claude2")
        self.assertIn("source not started", result.stderr)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.requests[0][2]["CLAUDE_CONFIG_DIR"], str(self.root / ".claude2"))
        self.assertFalse(any(command[:2] == ("agent", "prompt") for command in self.world.commands))

    def test_worker_move_uses_the_known_row_role_without_history(self) -> None:
        from scripts.direct import progress_history

        row = self.worker()
        self.dispatch(row)
        with patch.object(progress_history, "last_dispatch", return_value=progress_history.NoDispatchRecorded()):
            result = self.move("claude2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.world.requests[-1][2]["CLAUDE_CONFIG_DIR"], str(self.root / ".claude2"))

    def test_rollback_and_destination_use_the_latest_dispatch_role(self) -> None:
        from scripts.herdr import worker_panes

        row = self.worker()
        self.dispatch(row, "impl")
        self.dispatch(row, "review")
        start = worker_panes.start_or_resume
        seen: list[tuple[str, str]] = []

        def fail_target(parent: staff.StaffId, name: staff.WorkerName, role: staff.WorkerRole | worker_panes.WorkerRoleUnavailable, *,
                        account: worker_panes.ConfiguredWorkerAccount | worker_panes.DestinationWorkerAccount,
                        lock: worker_panes.WorkerLockHold | worker_panes.WorkerLockAtUse,
                        policy: worker_panes.UseRolePolicy | worker_panes.LaunchPolicy) -> worker_panes.WorkerStart:
            assert isinstance(account, worker_panes.DestinationWorkerAccount)
            assert isinstance(role, str)
            seen.append((role, account.label))
            return (worker_panes.StartRefused(worker_panes.StartRefusal.ACCOUNT_UNAVAILABLE, "target unavailable")
                    if account.label == "claude2" else start(parent, name, role, account=account, lock=lock, policy=policy))

        with patch.object(worker_panes, "start_or_resume", side_effect=fail_target):
            result = self.move("claude2")
        self.assertIn("source resumed on claude1", result.stderr)
        self.assertEqual(seen, [("review", "claude2"), ("review", "claude1")])
        self.assertEqual(len(self.world.launches), 1)
        result = self.move("claude2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("plan", self.world.requests[-1][1])

    def test_codex_rollback_pins_the_former_account_before_the_launch(self) -> None:
        from scripts.agents import member_launch
        from scripts.herdr import worker_panes

        row = self.worker(family="codex")
        self.dispatch(row)
        start = worker_panes.start_or_resume

        def refuse_destination(parent: staff.StaffId, name: staff.WorkerName, role: staff.WorkerRole, *,
                               account: worker_panes.DestinationWorkerAccount, lock: worker_panes.WorkerLockHold,
                               policy: worker_panes.LaunchPolicy) -> worker_panes.WorkerStart:
            if account.label == "codex2":
                return worker_panes.StartRefused(worker_panes.StartRefusal.ACCOUNT_UNAVAILABLE, "target unavailable")
            self.assertEqual(member_launch.configured_launch(row.id).account.label, "codex1")
            return start(parent, name, role, account=account, lock=lock, policy=policy)

        with patch.object(worker_panes, "start_or_resume", side_effect=refuse_destination):
            failed = self.move("codex2")

        self.assertIsInstance(failed, accounts.GroupMoveStartFailed)
        self.assertIn("source resumed on codex1", failed.stderr)
        self.assertEqual(role_map.read_role_map().workers, "codex2")
        self.assertEqual(self.world.requests[-1][2]["CODEX_HOME"], str(self.account_home("codex1")))
        self.assertEqual(member_launch.configured_launch(row.id).account.label, "codex1")

        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "fixture new selection",
                                                      datetime.now(timezone.utc).isoformat(), move_id="next-move"))
        self.assertEqual(member_launch.configured_launch(row.id).account.label, "codex2")

    def test_transcript_refusal_marks_the_same_open_pass_before_the_move(self) -> None:
        from scripts.direct import progress_history

        row = self.worker()
        self.dispatch(row)
        transcript = Path.home() / ".claude" / "projects" / "project" / (str(row.current_session) + ".jsonl")
        transcript.parent.mkdir(parents=True)
        _ = transcript.write_text(json.dumps({"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
            "message": {"content": [{"type": "text", "text": "You've hit your limit"}]},
            "uuid": "quota-refusal", "timestamp": datetime.now(timezone.utc).isoformat()}) + "\n")
        self.assertIsInstance(refusal_watch.transcript_refusal(str(row.current_session)), refusal_watch.TranscriptRefusal)
        result = self.move("claude2")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = cast(dict[str, object], json.loads((self.run_dir / "progress_history_state.json").read_text()))
        passed = cast(dict[str, dict[str, object]], state["pass"])[row.name]
        self.assertEqual((passed["instance_id"], passed["status"]), ("dispatch-implementer", "refused"))
        self.assertNotIn("finished_at", passed)
        before = (self.run_dir / "progress_history_state.json").read_bytes()
        progress_history.mark_pass_refused(self.run_dir, row.name)
        self.assertEqual((self.run_dir / "progress_history_state.json").read_bytes(), before)


class PaneWorkerMoveLaunchTests(unittest.TestCase):
    def test_member_account_move_keeps_saved_document_job_settings(self) -> None:
        for role in ("designer", "reviewer"):
            with self.subTest(role=role), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, PaneWorkerMoveTests(test_roles=True))
                name = f"i1716-00e4a339-6-{role}-move"
                path = checked_groups_file(role_map.groups_file())
                selections = cast(dict[str, object], json.loads(path.read_text()))
                selections["test"] = {"claude": "claude2"}
                _ = path.write_text(json.dumps(selections))
                identity = staff.native_id(fixture_runtime_id(name))
                claim = staff.DesignWorkerClaim(identity, role)
                row = staff.ensure_worker(identity, name, fixture.owner.id, design_claim=claim)
                fixture.world.add(row, "w1:p1", family="claude", live=True)
                dispatch_role = "astra-designer" if role == "designer" else "astra-reviewer"
                fixture.dispatch(row, role=dispatch_role)
                role_key = "designer" if role == "designer" else "design_reviewer"
                current = staff.by_id(row.id)
                assert current is not None
                _ = write_registry(fixture.root / "conf/models.conf", {
                    "roles": {"worker.implement": "codex:gpt-test:high",
                              role_key: "codex:gpt-test:high, claude:opus:high"},
                }, update=True)
                source = {"CLAUDE_CONFIG_DIR": str(fixture.root / ".claude1")}
                saved = ["--model", "sonnet", "--effort", "medium"]
                with (patch.object(restart, "session_launch", return_value=("claude", source, saved)),
                      patch.object(pane_moves, "_continue_pass", return_value=True)):
                    result = pane_moves.move_worker(current, staff.snapshot(), "claude2", "", fixture.run_dir)
                self.assertIsInstance(result, stop_results.ClaudeUp, result)
                (family, arguments, environment), = fixture.world.requests
                self.assertEqual(family, "claude")
                self.assertEqual(arguments[arguments.index("--resume") + 1], row.current_session)
                self.assertEqual(arguments[arguments.index("--model") + 1], "sonnet")
                self.assertEqual(arguments[arguments.index("--effort") + 1], "medium")
                self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(fixture.root / ".claude2"))
                moved = staff.by_id(row.id)
                assert moved is not None
                self.assertEqual(moved.role, staff.KnownWorkerRole(dispatch_role))
                self.assertEqual((moved.current_session, moved.design_claim), (row.current_session, claim))


class PickerTests(unittest.TestCase):
    home: Path = Path()
    now: datetime = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)

    @override
    def setUp(self) -> None:
        _ = self.enterContext(patch.object(os, "execvpe", side_effect=AssertionError("unexpected exec in picker test")))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = cast(object, self.enterContext(scratch_account_home(self.home, {
            "AGENT_NOTES_DIR": str(self.home / "notes"), "USER_ZONE": "UTC",
            session_folder.ROOT_ENV: str(self.home / "session"),
        }, clear=True)))
        write_machine_config(Path(os.environ["CONF_DIR"]))
        (self.home / "notes").mkdir()
        _ = installed_program(self.home, "claude")
        _ = installed_program(self.home, "codex")
        (self.home / ".claude").mkdir()
        self.claude("default", "main@example.invalid")
        self.claude("claude2", "main@example.invalid")
        self.claude("claude1", "first@example.invalid")
        self.claude("claude3", "third@example.invalid")
        self.reading("Claude", "main@example.invalid", 50, 7)
        self.reading("Claude", "first@example.invalid", 90, 5)
        self.reading("Claude", "third@example.invalid", 3, 2)
        _ = self.enterContext(patch.object(agent_accounts, "prepare_codex_home", return_value=agent_accounts.CodexHomePrepared()))

    def claude(self, label: str, login: str) -> None:
        if label != "default":
            create_claude_move_account(label, login)
            return
        config = self.home / ".claude.json"
        _ = config.write_text(json.dumps({"oauthAccount": {"emailAddress": login}}))
        _ = (self.home / "notes" / note_name("claude2")).write_text(f"---\nlogin: {login}\n---\n")

    def codex(self, label: str, login: str) -> None:
        home = self.home / (".codex" if label == "default" else "." + label.replace(" ", ""))
        note = "codex1" if label == "default" else label
        _ = (self.home / "notes" / note_name(note)).write_text(f"---\nlogin: {login}\n---\n")
        if label != "default":
            self.assertEqual(accounts.setup(label), [])
        home.mkdir(exist_ok=True)
        claims = base64.urlsafe_b64encode(json.dumps({"email": login}).encode()).decode().rstrip("=")
        _ = (home / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"header.{claims}.signature"}}))
        note = "codex1" if label == "default" else label
        _ = (self.home / "notes" / note_name(note)).write_text(f"---\nlogin: {login}\n---\n")

    def reading(self, tool: str, login: str, left: float, reset_days: float, *,
                age: timedelta = ZERO_AGE, five_left: float = 50, five: bool = True,
                reset: bool = True, credits: str = "0") -> None:
        at = (self.now - age).isoformat()
        usage = usage_store.StoredUsage(weekly=usage_store.StoredWindow(left=left,
            resets=(self.now + timedelta(days=reset_days)).isoformat() if reset else "", at=at))
        if five:
            usage["five_hour"] = usage_store.StoredWindow(left=five_left,
                resets=(self.now + timedelta(hours=3)).isoformat(), at=at)
        if tool == "Codex":
            usage["credits"] = usage_store.StoredCredits(balance=credits, at=at)
        store_usage(tool, login, usage)

    def selection(self, *, tool: Literal["claude", "codex"] = "claude",
                  exclude: frozenset[str] = NO_PICK_EXCLUSIONS,
                  keep: accounts.KeepAccount | accounts.NoKeep = NO_PICK_KEEP,
                  explain: bool = False) -> tuple[int, str, str]:
        chosen = accounts.pick(tool, self.now, exclude=exclude, keep=keep)
        lines = [chosen.label if isinstance(chosen, accounts.PickedAccount) else accounts.no_room_line(tool, chosen)]
        if explain:
            lines.extend(accounts._pick_explanation(reason) for reason in chosen.reasons)  # pyright: ignore[reportPrivateUsage]
        return (0 if isinstance(chosen, accounts.PickedAccount) else 1), "\n".join(lines) + "\n", ""

    def assert_picked(self, label: str, *, tool: Literal["claude", "codex"] = "claude",
                      exclude: frozenset[str] = NO_PICK_EXCLUSIONS,
                      keep: accounts.KeepAccount | accounts.NoKeep = NO_PICK_KEEP) -> None:
        chosen = accounts.pick(tool, self.now, exclude=exclude, keep=keep)
        self.assertIsInstance(chosen, accounts.PickedAccount)
        assert isinstance(chosen, accounts.PickedAccount)
        self.assertEqual(chosen.label, label)

    def test_pick_is_not_a_command(self) -> None:
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error), self.assertRaises(SystemExit) as rejected:
            _ = accounts.main(["pick", "claude"])
        self.assertEqual(rejected.exception.code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("invalid choice: 'pick'", error.getvalue())

    def groups(self, units: str = "claude1", showrunners: str = "claude3") -> Path:
        path = checked_groups_file(self.home / ".local/state/accounts/groups.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": units, "showrunners": showrunners}))
        return path

    def group_cli(self, *arguments: str) -> tuple[int, str, str]:
        output, error = io.StringIO(), io.StringIO()
        with patch.object(accounts, "datetime", PickerTime), redirect_stdout(output), redirect_stderr(error):
            code = accounts.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def test_shell_preconditions_report_one_anomaly_and_launch_continues(self) -> None:
        loader = fake_nix_loader()
        for result in (FakeShellRefusal("nix_env: IN_NIX_SHELL is not set"), object()):
            with (self.subTest(result=result), patch.object(loader, "ensure", return_value=result),
                  patch.object(accounts, "import_module", side_effect=imports_with_nix_loader(loader)),
                  patch.object(os, "execvpe") as launch):
                code, stdout, stderr = self.group_cli("exec", "claude2")
            self.assertEqual((code, stdout), (0, ""))
            self.assertEqual(len(stderr.splitlines()), 1)
            self.assertIn("accounts: anomaly:", stderr)
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[2]["CLAUDE_CONFIG_DIR"], str(self.home / ".claude2"))

    def test_string_groups_read_without_a_transition_and_next_selection_stores_one_object(self) -> None:
        path = self.groups()
        original = path.read_bytes()
        groups = accounts.group_accounts()
        self.assertEqual(accounts.group_label(groups, "units"), "claude1")
        self.assertEqual(accounts.group_note_labels(), {"units": "claude1", "showrunners": "claude3", "producers": "claude3"})
        self.assertIsInstance(accounts.group_transition("units"), accounts.NoGroupTransition)
        self.assertEqual(path.read_bytes(), original)
        transition = accounts.set_group_account("units", "claude2", why="operator choice", now=self.now)
        self.assertEqual(transition.why, accounts.RecordedTransitionReason("operator choice"))
        stored = cast(dict[str, object], json.loads(path.read_text()))
        selection = cast(dict[str, object], stored["units"])
        self.assertEqual((selection["label"], selection["cause"], selection["window"]), ("claude2", "by hand", "unknown"))
        self.assertNotIn("reset", selection)
        self.assertTrue(selection["move_id"])
        self.assertEqual(stored["showrunners"], "claude3")
        self.assertEqual(accounts.group_transition("units"), transition)
        self.assertEqual(accounts.group_note_labels(), {"units": "claude2", "showrunners": "claude3", "producers": "claude3"})

    def test_historical_transition_reason_is_unavailable_only_when_the_field_is_absent(self) -> None:
        path = self.groups()
        selection: dict[str, object] = {"label": "claude1", "move_id": "historical-transition",
                                      "cause": "by hand", "window": "unknown"}
        cases: tuple[tuple[dict[str, object], accounts.TransitionReason], ...] = (
            (selection, accounts.UnavailableTransitionReason()),
            ({**selection, "why": ""}, accounts.RecordedTransitionReason("")),
            ({**selection, "why": "operator selection"}, accounts.RecordedTransitionReason("operator selection")),
        )
        for stored, expected in cases:
            with self.subTest(selection=stored):
                _ = path.write_text(json.dumps({"units": stored, "showrunners": "claude3"}))
                before = path.read_bytes()
                transition = accounts.group_transition("units")
                assert isinstance(transition, accounts.GroupTransition)
                self.assertEqual(transition.move_id, "historical-transition")
                self.assertEqual(transition.why, expected)
                self.assertEqual(path.read_bytes(), before)

    def test_mixed_group_writes_keep_every_sibling_field_and_log_only_the_changed_group(self) -> None:
        transition = {"label": "claude1", "move_id": "original-transition", "cause": "refusal",
                      "window": "weekly", "reset": "2026-10-20T12:00:00+00:00"}
        cases: tuple[tuple[dict[str, object], accounts.ClaudeGroup, str, accounts.ClaudeGroup], ...] = (
            ({"units": "default", "showrunners": transition}, "showrunners", "claude3", "units"),
            ({"units": transition, "showrunners": "claude3"}, "showrunners", "claude2", "units"),
            ({"units": transition, "showrunners": "claude3"}, "units", "claude2", "showrunners"))
        path = checked_groups_file(accounts.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        for selections, changed, target, sibling in cases:
            with self.subTest(changed=changed, sibling=selections[sibling]):
                _ = path.write_text(json.dumps(selections))
                history = accounts.roles_history_file()
                history.unlink(missing_ok=True)
                note = self.home / "notes/claude2.md"
                content = note.read_bytes()
                if selections["units"] == "default":
                    note.unlink()
                try:
                    _ = accounts.set_group_account(changed, target, why="one group only", now=self.now)
                finally:
                    _ = note.write_bytes(content)
                stored = cast(dict[str, object], json.loads(path.read_text()))
                self.assertEqual(stored[sibling], selections[sibling])
                self.assertIsInstance(stored[changed], dict)
                self.assertNotIn("~/.claude", path.read_text())
                rows = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["group"], changed)
                selection = cast(dict[str, object], stored[changed])
                self.assertEqual(rows[0]["move_id"], selection["move_id"])
                self.assertEqual(rows[0]["cause"], selection["cause"])

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_lists_work_routing_separately_from_account_moves(self) -> None:
        self.codex("default", "worker@example.invalid")
        common = moves.MoveCommon(at=self.now.isoformat(), tool="codex", subject="workers", move_id="account-move")
        request: moves.RequestedMove = {**common, "kind": "requested", "from": "codex1", "to": "codex2",
            "why": "manual", "scope": "group", "window": "unknown", "cause": "by hand"}
        moves.append_move(request)
        stamp = self.now.isoformat()
        with moves.store_file().open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps(dict(kind="routed to claude", at=stamp, tool="codex",
                fallback_at=stamp, owner="codex1", cause="credits off", why="credits off", moved=["direct", "fix"])) + "\n")
        with patch.object(accounts, "datetime", PickerTime):
            text = accounts.status_report(detail=True)
        self.assertIn("by hand", text)
        self.assertIn("Codex work routing:", text)
        routing = text.split("Codex work routing:", 1)[1]
        self.assertIn("routed to claude", routing)
        self.assertIn("credits off", routing)
        self.assertIn("direct", routing)
        self.assertIn("— open", routing)
        self.assertNotIn("routed to claude", text.split("Codex work routing:", 1)[0])
        failed_at = (self.now + timedelta(minutes=1)).isoformat()
        with moves.store_file().open("a", encoding="utf-8") as output:
            for row in (
                dict(kind="routed back", at=stamp, tool="codex", fallback_at=stamp, owner="codex1",
                     restored=["direct"], kept=["fix"]),
                dict(kind="routed to claude", at=failed_at, tool="codex", fallback_at=failed_at, owner="unknown",
                     cause="refusal", why="Codex refused work for quota", moved=["direct"]),
                dict(kind="routing not restored", at=failed_at, tool="codex", fallback_at=failed_at, owner="unknown",
                     outcome="failed", restored=[], kept=[], failed=["worker (unreadable)"]),
            ):
                _ = output.write(json.dumps(row) + "\n")
        with patch.object(accounts, "datetime", PickerTime):
            routing = accounts.status_report(detail=True).split("Codex work routing:", 1)[1]
        self.assertEqual(routing.count("routed to claude"), 2)
        self.assertIn("— routed back", routing)
        self.assertIn("— not restored (failed)", routing)
        self.assertIn("worker (unreadable)", routing)
        self.assertIn("owner unknown", routing)
        self.assertNotIn("— open", routing)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_detail_shows_scheduled_claude_routing_as_auto(self) -> None:
        self.codex("default", "worker@example.invalid")
        stamp = self.now.isoformat()
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(dict(kind="routed to claude", at=stamp, tool="codex",
            fallback_at=stamp, owner="codex1", cause="auto", why="auto: workers-once", moved=["direct"])) + "\n")
        with patch.object(accounts, "datetime", PickerTime):
            text = accounts.status_report(detail=True)
        routing = text.split("Codex work routing:", 1)[1]
        self.assertIn("auto", routing)
        self.assertIn("routed to claude", routing)
        self.assertIn("direct", routing)
        self.assertIn("— open", routing)

    def test_default_input_is_refused_before_any_session_or_home_matcher(self) -> None:
        self.codex("default", "worker@example.invalid")
        expected = "accounts: name the account by number (~/.claude is claude2; ~/.codex is codex1)"
        commands = (("move", "some-session", "default"), ("move", "units", "default"),
                    ("move", "showrunners", "default"), ("set-role", "workers", "default"),
                    ("swap", "workers", "default"), ("exec", "default"), ("check", "default"))
        with (patch.object(agent_accounts, "codex_home_matches_label",
                           side_effect=AssertionError("matcher receives forbidden default")),
              patch.object(os, "execvpe") as launch):
            for command in commands:
                with self.subTest(command=command):
                    code, stdout, stderr = self.group_cli(*command)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(stdout, "")
                    self.assertEqual(stderr.strip(), expected)
        launch.assert_not_called()
        self.assertFalse(accounts.groups_file().exists())
        self.assertFalse(accounts.accounts_config_file().exists())
        self.assertFalse(accounts.roles_history_file().exists())

    def test_move_units_to_the_home_number_uses_the_home_and_writes_only_numbers(self) -> None:
        code, stdout, stderr = self.group_cli("move", "units", "claude2")
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount("claude2", self.home / ".claude2"))
        self.assertEqual(stored_group_labels(accounts.groups_file()), {"units": "claude2"})
        self.assertNotIn('"default"', accounts.roles_history_file().read_text())
        self.assertTrue((self.home / ".claude2").exists())
        self.assertEqual(accounts.group_note_labels(), {"units": "claude2"})

    def test_live_units_can_move_to_the_test_claude_account(self) -> None:
        path = self.groups()
        _ = path.write_text('{"units":"claude1","test":{"claude":"claude3","codex":"codex1"}}')
        code, output, error = self.group_cli("move", "units", "claude3")
        self.assertEqual((code, error), (0, ""), output)
        self.assertEqual(accounts.group_accounts().get("units"), "claude3")
        self.assertEqual(role_map.read_role_map().test, role_map.TestAccounts("claude3", "codex1"))

    def test_legacy_groups_resolve_home_number_without_rewriting_until_next_group_write(self) -> None:
        path = self.groups(units="default", showrunners="claude3")
        history = accounts.roles_history_file()
        _ = history.write_text('{"at":"2026-10-08T00:00:00Z","role":"unit","label":"default","account_label":"claude2"}\n')
        original = path.read_bytes()
        self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount("claude2", self.home / ".claude2"))
        for command in (("status",), ("placement", "--explain")):
            code, stdout, stderr = self.group_cli(*command)
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn("claude2", stdout)
            self.assertNotRegex(stdout, r"\bdefault\b")
            self.assertEqual(path.read_bytes(), original)
        self.assertEqual(accounts.group_note_labels(), {"units": "claude2", "showrunners": "claude3", "producers": "claude3"})
        _ = accounts.set_group_account("showrunners", "claude1", why="numbered selection", now=self.now)
        self.assertEqual(stored_group_labels(path), {"units": "default", "showrunners": "claude1"})

    def test_missing_or_unreadable_note_refuses_local_destination_and_preserves_group_storage(self) -> None:
        groups = self.groups()
        original = groups.read_bytes()
        note = self.home / "notes/claude3.md"
        note.unlink()
        for problem, message in (("missing", "no account note"), ("unreadable", "could not read")):
            with self.subTest(problem=problem):
                if problem == "unreadable":
                    note.mkdir()
                with self.assertRaises(accounts.AccountsError) as resolution:
                    _ = accounts.claude_account_dir("claude3")
                self.assertIn("claude3", str(resolution.exception))
                self.assertIn(message, str(resolution.exception))
                with self.assertRaises(accounts.AccountsError) as selection:
                    _ = accounts.set_group_account("units", "claude3", why="manual selection", now=self.now)
                self.assertIn("claude3", str(selection.exception))
                self.assertIn(message, str(selection.exception))
                self.assertEqual(groups.read_bytes(), original)
                self.assertFalse(accounts.roles_history_file().exists())

    def test_picker_rejects_non_numbered_and_wrong_tool_filters_before_reading_candidates(self) -> None:
        for tool, invalid in (("claude", ("default", "~/.codex", "claude", "codex1")),
                              ("codex", ("default", "~/.codex", "claude", "claude1"))):
            for option in ("--exclude", "--keep"):
                for label in invalid:
                    with (self.subTest(tool=tool, option=option, label=label),
                          patch.object(accounts, "checked_named_accounts") as named,
                          patch.object(agent_accounts, "codex_homes") as homes,
                          patch.object(agent_accounts, "codex_home_matches_label") as matcher):
                        with self.assertRaises(accounts.AccountsError) as rejected:
                            _ = accounts.pick(cast(Literal["claude", "codex"], tool), self.now,
                                exclude=frozenset({label}) if option == "--exclude" else frozenset(),
                                keep=accounts.KeepAccount(label) if option == "--keep" else accounts.NoKeep())
                        message = "name the account by number" if label == "default" else label
                        self.assertIn(message, str(rejected.exception))
                        named.assert_not_called()
                        homes.assert_not_called()
                        matcher.assert_not_called()

    def test_every_pick_uses_the_preparable_destination_when_a_home_alias_directory_holds_another_login(self) -> None:
        self.assertEqual(accounts.setup("claude2"), [])
        alias = self.home / ".claude2"
        _ = (alias / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "third@example.invalid"}}))
        excluded: set[str] = set()
        selected: list[str] = []
        while True:
            picked = accounts.pick("claude", self.now, exclude=frozenset(excluded))
            if isinstance(picked, accounts.NoAccountWithRoom):
                break
            self.assertNotIn(picked.label, excluded)
            selected.append(picked.label)
            excluded.add(picked.label)
            self.assertNotEqual(picked.dir, alias)
            self.assertEqual(picked.dir, accounts.claude_account_dir(picked.label))
            identity = accounts.account_identity(picked.dir)
            self.assertIsInstance(identity, agent_accounts.NumberedAccount)
            assert isinstance(identity, agent_accounts.NumberedAccount)
            self.assertEqual(identity.label, picked.label)
            prepared = accounts.prepared_account(picked.label, resume=True)
            self.assertIsInstance(prepared, accounts.PreparedAccount)
        self.assertCountEqual(selected, ["claude1", "claude3"])

    def test_writing_another_group_preserves_a_legacy_home_selection_until_its_note_returns(self) -> None:
        path = self.groups(units="default", showrunners="claude3")
        history = accounts.roles_history_file()
        _ = history.write_text('{"at":"2026-10-08T00:00:00Z","role":"unit","label":"default","account_label":"claude2"}\n')
        note = self.home / "notes/claude2.md"
        contents = note.read_bytes()
        note.unlink()
        self.assertEqual(accounts.group_accounts().get("units"), "claude2")
        _ = accounts.set_group_account("showrunners", "claude1", why="manual selection", now=self.now)
        self.assertEqual(stored_group_labels(path), {"units": "default", "showrunners": "claude1"})
        self.assertNotIn("~/.claude", path.read_text())
        _ = note.write_bytes(contents)
        self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount("claude2", self.home / ".claude2"))

    def test_legacy_workers_selection_resolves_its_number_until_the_next_normal_write(self) -> None:
        self.codex("default", "worker@example.invalid")
        self.codex("codex2", "spare@example.invalid")
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"workers": "default"}')
        original = config.read_bytes()
        self.assertEqual(self.group_cli("role", "workers"), (0, "codex1\n", ""))
        self.assertEqual(accounts.role_account("workers"), accounts.CodexWorkersAccount("codex1", self.home / ".codex"))
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(self.group_cli("set-role", "workers", "codex2"), (0, "", ""))
        self.assertEqual(json.loads(config.read_text()), {"workers": "codex2"})
        self.assertNotIn('"default"', accounts.roles_history_file().read_text())

    def test_absent_workers_key_refuses_without_using_the_signed_in_home_or_writing(self) -> None:
        self.codex("default", "worker@example.invalid")
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"unit": "claude3"}')
        original = config.read_bytes()
        self.assertEqual(self.group_cli("role", "workers"), (1, "",
            "accounts: workers has no mapped account; run accounts.py set-role workers <codexN>\n"))
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(accounts.roles_history_file().exists())

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_unnoted_claude_home_is_displayed_but_never_selected_or_a_destination(self) -> None:
        (self.home / "notes/claude2.md").unlink()
        self.assert_picked("claude3")
        picked = accounts.pick("claude", self.now, exclude=frozenset({"claude1", "claude3"}))
        self.assertIsInstance(picked, accounts.NoAccountWithRoom)
        self.assertEqual(accounts.placement("units", self.now, exclude=frozenset()).label, "claude3")
        code, stdout, stderr = self.group_cli("status")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"claude2: not selectable; claude2 has no account note at {self.home / 'notes/claude2.md'}; add ~/notes/claudeN.md with the login for claude2; run accounts.py setup claude2", stdout.splitlines())
        for command in (("move", "units", "claude2"), ("move", "some-session", "claude2"),
                        ("move", "units", "default")):
            with self.subTest(command=command):
                code, stdout, stderr = self.group_cli(*command)
                self.assertNotEqual(code, 0)
                self.assertIn("no account note", stdout + stderr)
        with patch.object(os, "execvpe") as launch:
            self.assertEqual(self.group_cli("exec", "claude2"), (0, "", ""))
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[2]["CLAUDE_CONFIG_DIR"], str(self.home / ".claude2"))
        code, stdout, stderr = self.group_cli("move", "units", "claude1")
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(accounts.role_account("unit").dir, self.home / ".claude1")

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_legacy_group_for_an_unnoted_home_is_display_only_and_cannot_launch(self) -> None:
        path = self.groups(units="default")
        original = path.read_bytes()
        (self.home / "notes/claude2.md").unlink()
        groups = accounts.group_accounts()
        self.assertEqual(accounts.group_label(groups, "units"), "home account unresolved")
        code, stdout, stderr = self.group_cli("status")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"claude2: not selectable; claude2 has no account note at {self.home / 'notes/claude2.md'}; add ~/notes/claudeN.md with the login for claude2; run accounts.py setup claude2", stdout.splitlines())
        with self.assertRaisesRegex(accounts.AccountsError, "home account unresolved"):
            _ = accounts.role_account("unit")
        self.assertEqual(path.read_bytes(), original)

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_unnoted_codex_home_is_displayed_but_never_picked_or_assigned_to_workers(self) -> None:
        self.codex("default", "unnoted@example.invalid")
        self.codex("codex2", "spare@example.invalid")
        (self.home / "notes/codex1.md").unlink()
        self.reading("Codex", "unnoted@example.invalid", 90, 1)
        self.reading("Codex", "spare@example.invalid", 50, 3)
        message = f"codex1 has no account note at {self.home / 'notes/codex1.md'}"
        self.assert_picked("codex2", tool="codex")
        picked = accounts.pick("codex", self.now, exclude=frozenset({"codex2"}))
        self.assertIsInstance(picked, accounts.NoAccountWithRoom)
        code, stdout, stderr = self.group_cli("status")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("~/.codex: not selectable; this login has no account note; add ~/notes/codexN.md with the login for ~/.codex", stdout.splitlines())
        for command in (("swap", "workers", "codex1"), ("set-role", "workers", "codex1")):
            with self.subTest(command=command):
                code, stdout, stderr = self.group_cli(*command)
                self.assertNotEqual(code, 0)
                self.assertIn(message, stdout + stderr)
        code, stdout, stderr = self.group_cli("swap", "workers", "default")
        self.assertNotEqual(code, 0)
        self.assertIn("name the account by number", stdout + stderr)
        self.assertEqual(self.group_cli("set-role", "workers", "codex2")[0], 0)
        self.assertEqual(accounts.role_account("workers").label, "codex2")

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_missing_note_repairs_name_the_configured_notes_folder(self) -> None:
        self.codex("default", "fixture-codex")
        notes = self.home / "configured-notes"
        _ = (self.home / "notes").rename(notes)
        (notes / "claude2.md").unlink()
        (notes / "codex1.md").unlink()
        config = Path(os.environ["CONF_DIR"]) / "accounts.conf"
        _ = config.write_text(config.read_text().replace(
            "notes_directory=~/rust/hanadocs/agents", f"notes_directory={notes}"))
        clear_notes_directory_cache()
        _ = os.environ.pop("AGENT_NOTES_DIR", None)
        self.assertEqual(note_file.notes_dir(), notes)
        code, stdout, stderr = self.group_cli("status", "--stored")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("add ~/configured-notes/claudeN.md with the login for claude2", stdout)
        self.assertIn("add ~/configured-notes/codexN.md with the login for ~/.codex", stdout)
        self.assertIn("add ~/configured-notes/codexN.md", accounts.unnoted_home_line(self.home / ".codex", "fixture"))
        self.assertNotIn("~/rust/hanadocs/agents", stdout)

    def test_reports_and_refusals_never_name_an_account_default_even_with_legacy_journal(self) -> None:
        self.codex("default", "worker@example.invalid")
        self.reading("Codex", "worker@example.invalid", 60, 3)
        _ = self.groups(units="default")
        history = accounts.roles_history_file()
        history.parent.mkdir(parents=True, exist_ok=True)
        _ = history.write_text(''.join(json.dumps(entry) + "\n" for entry in (
            {"at": "2026-10-12T00:00:00Z", "role": "unit", "label": "default", "account_label": "claude2"},
            {"at": "2026-10-12T00:00:00Z", "role": "workers", "label": "default", "account_label": "codex1"})))
        journal = moves.store_file()
        _ = journal.write_text(''.join(json.dumps(entry) + "\n" for entry in (
            {"at": "2026-10-13T00:00:00Z", "tool": "claude", "kind": "requested", "subject": "units",
             "move_id": "old-claude", "from": "claude1", "to": "default", "why": "quota", "window": "unknown"},
            {"at": "2026-10-13T00:00:00Z", "tool": "codex", "kind": "requested", "subject": "workers",
             "move_id": "old-codex", "from": "default", "to": "codex2", "why": "quota", "window": "unknown"})))
        original = journal.read_bytes()
        for command in (("--detail", "status"), ("placement", "--explain"), ("move", "units", "claude99"),
                        ("swap", "workers", "codex99")):
            with self.subTest(command=command):
                _, stdout, stderr = self.group_cli(*command)
                self.assertTrue(stdout or stderr)
                self.assertNotRegex(stdout + stderr, r"\bdefault\b")
                if "status" in command:
                    self.assertIn("claude1 → claude2", stdout)
                    self.assertIn("codex1 → codex2", stdout)
        self.assertEqual(journal.read_bytes(), original)

    def test_user_reports_and_move_refusals_never_print_spaced_labels(self) -> None:
        self.codex("codex2", "worker@example.invalid")
        self.reading("Codex", "worker@example.invalid", 60, 3)
        _ = self.groups(units="claude 1", showrunners="claude 3")
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"workers": "codex 2"}')
        for arguments in (("status",), ("placement", "--explain"), ("role", "workers"),
                          ("move", "units", "claude 99"), ("swap", "workers", "codex 99")):
            with self.subTest(arguments=arguments):
                code, stdout, stderr = self.group_cli(*arguments)
                self.assertTrue(stdout or stderr)
                self.assertNotRegex(stdout + stderr, r"(?:claude|codex) [1-9][0-9]*")
                if arguments[0] not in ("move", "swap"):
                    self.assertEqual(code, 0, stderr)
                else:
                    self.assertNotEqual(code, 0)

    def test_placement_fresh_zero_percent_without_refusal_selects_an_account_with_room(self) -> None:
        self.reading("Claude", "third@example.invalid", 0, 2, five_left=0)
        result = accounts.placement("units", self.now, exclude=frozenset())
        self.assertEqual(result.label, "claude1")
        self.assertIsInstance(result.reason, accounts.UnitsResetSoonest)

    def test_placement_unresolved_refusal_excludes_positive_room(self) -> None:
        refusals.write_refusal(refusals.AccountRefusal("claude", "third@example.invalid",
            refusals.KnownWindow("weekly"), refusals.KnownReset(self.now + timedelta(days=2)), self.now))
        result = accounts.placement("units", self.now, exclude=frozenset())
        self.assertEqual(result.label, "claude1")

    def test_pick_and_placement_skip_a_family_refusal_only_for_its_family_or_an_unknown_family(self) -> None:
        self.assert_picked("claude3")
        self.store_fable("claude1", 60)
        refusals.write_refusal(refusals.AccountRefusal("claude", "third@example.invalid",
            refusals.KnownWindow("weekly"), refusals.KnownReset(self.now + timedelta(days=2)), self.now,
            refusals.ModelFamily("fable")))
        for family, label in ((refusals.ModelFamily("fable"), "claude1"), (refusals.ModelFamily("opus"), "claude3"),
                              (refusals.UNKNOWN_FAMILY, "claude1")):
            with self.subTest(family=family):
                chosen = accounts.pick("claude", self.now, family=family)
                assert isinstance(chosen, accounts.PickedAccount)
                self.assertEqual(chosen.label, label)
                self.assertEqual(accounts.placement("units", self.now, exclude=frozenset(), family=family).label, label)
                explained = [accounts._pick_explanation(reason) for reason in chosen.reasons]  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(any("refused at" in line for line in explained), label == "claude1")

    def store_fable(self, label: str, left: float) -> None:
        directory = accounts.account_dir(label)
        identity = accounts.account_identity(directory)
        assert isinstance(identity, agent_accounts.NumberedAccount)
        general = usage_store.load()[usage_store.key("Claude", identity.login)].get("weekly")
        assert general is not None
        usage: dict[str, object] = {
            "seven_day": {"utilization": 100 - general["left"], "resets_at": general["resets"]},
            "limits": [{**FABLE_LIMIT, "percent": 100 - left, "resets_at": (self.now + timedelta(days=2)).isoformat()}],
        }
        report = agent_accounts.Report("Claude", email=identity.login,
            quotas=agent_accounts.claude_usage_quotas(usage), weekly_fable=agent_accounts.claude_fable_weekly(usage))
        usage_store.save([report], self.now)

    def test_fable_usage_survives_store_and_timer_round_trips(self) -> None:
        payload: dict[str, object] = {
            "seven_day": {"utilization": 75, "resets_at": (self.now + timedelta(days=3)).isoformat()},
            "limits": [{**FABLE_LIMIT, "percent": 100, "resets_at": (self.now + timedelta(days=1)).isoformat()}],
        }
        look_up = usage_store.key("Claude", "first@example.invalid")
        report = agent_accounts.Report("Claude", email="first@example.invalid",
            quotas=agent_accounts.claude_usage_quotas(payload), weekly_fable=agent_accounts.claude_fable_weekly(payload))
        usage_store.save([report], self.now)
        saved = usage_store.load()[look_up]
        weekly = saved.get("weekly")
        assert weekly is not None
        self.assertEqual(weekly["left"], 25)
        self.assertEqual(saved.get("weekly_fable"), usage_store.StoredWindow(left=0, at=self.now.isoformat(),
            resets=(self.now + timedelta(days=1)).isoformat()))
        usage_store.save_timer_usage("fixture", [report], self.now)
        cached = usage_store.recent_timer_usage("fixture", self.now)
        assert isinstance(cached, usage_store.RecentTimerUsage)
        self.assertEqual(cached.reports[0].weekly_fable, report.weekly_fable)
        usage_store.save([replace(report, weekly_fable=agent_accounts.NoFableQuota())], self.now)
        self.assertNotIn("weekly_fable", usage_store.load()[look_up])

    def test_fable_pick_and_group_placement_require_both_weekly_windows(self) -> None:
        self.reading("Claude", "third@example.invalid", 25, 2)
        self.store_fable("claude3", 0)
        self.store_fable("claude1", 60)
        registry = conf.path("models")
        _ = registry.write_text("[claude.families]\nfable=fable\n[roles]\nunit=claude:fable:high\n")
        with patch.object(agent_accounts, "claude_live", side_effect=AssertionError("unexpected live usage read")):
            picked = accounts.pick("claude", self.now, family=refusals.FABLE_FAMILY)
            assert isinstance(picked, accounts.PickedAccount)
            self.assertEqual(picked.label, "claude1")
            self.assertEqual({reason.label: reason.status for reason in picked.reasons}["claude3"], "no room")
            self.assertEqual(accounts.placement("units", self.now).label, "claude1")
            self.reading("Claude", "third@example.invalid", 0, 2)
            self.store_fable("claude3", 60)
            self.assertEqual(accounts.placement("units", self.now).label, "claude1")

    def test_fable_pick_explains_a_missing_saved_window(self) -> None:
        with patch.object(agent_accounts, "claude_live", side_effect=AssertionError("unexpected live usage read")):
            refused = accounts.pick("claude", self.now, family=refusals.FABLE_FAMILY)
        assert isinstance(refused, accounts.NoAccountWithRoom)
        self.assertTrue(refused.reasons)
        self.assertEqual({reason.status for reason in refused.reasons}, {"cannot read the Fable weekly window"})

    def test_non_fable_pick_ignores_the_saved_fable_window(self) -> None:
        self.store_fable("claude3", 0)
        picked = accounts.pick("claude", self.now, family=refusals.ModelFamily("opus"))
        assert isinstance(picked, accounts.PickedAccount)
        self.assertEqual(picked.label, "claude3")

    def test_group_family_reads_the_staff_model_setting(self) -> None:
        registry = conf.path("models")
        for producers, expected in (("producer=claude:fable:high\n", refusals.ModelFamily("fable")),
                                    ("", refusals.UNKNOWN_FAMILY)):
            with self.subTest(producers=producers):
                families = "[claude.families]\nfable=fable\nopus=opus\nsonnet=sonnet\n"
                staff = "[roles]\nunit=claude:opus:xhigh\nshowrunner=claude:sonnet:high\n"
                _ = registry.write_text(f"{families}\n{staff}{producers}")
                self.assertEqual(accounts.group_family("producers"), expected)
                self.assertEqual(accounts.group_family("units"), refusals.ModelFamily("opus"))
                self.assertEqual(accounts.group_family("showrunners"), refusals.ModelFamily("sonnet"))
        registry.unlink()
        self.assertEqual(accounts.group_family("units"), refusals.UNKNOWN_FAMILY)

    def test_placement_reports_an_obsolete_role_section(self) -> None:
        groups = self.groups()
        before = groups.read_bytes()
        _ = conf.path("models").write_text("[production.claude]\ndirector=opus:high\n")
        self.assertEqual(self.group_cli("placement", "--explain"),
                         (1, "", "models.conf: obsolete section [production.claude]. Use [roles]\n"))
        self.assertEqual(groups.read_bytes(), before)

    def test_placement_units_choose_soonest_reset_and_break_ties_by_most_left(self) -> None:
        self.assertEqual(accounts.placement("units", self.now, exclude=frozenset()).label, "claude3")
        path = self.groups()
        routes = cast(dict[str, object], json.loads(path.read_text()))
        _ = path.write_text(json.dumps({**routes, "test": {"claude": "claude3"}}))
        self.assertEqual(accounts.placement("units", self.now).label, "claude3")
        self.assertEqual(accounts.placement("units", self.now, exclude=frozenset({"claude3"})).label, "claude1")
        self.reading("Claude", "first@example.invalid", 4, 2)
        self.assertEqual(accounts.placement("units", self.now, exclude=frozenset()).label, "claude1")

    def test_placement_showrunners_choose_most_weekly_left(self) -> None:
        result = accounts.placement("showrunners", self.now, exclude=frozenset())
        self.assertEqual(result.label, "claude1")
        self.assertIsInstance(result.reason, accounts.MostWeeklyQuotaLeft)

    def test_placement_no_room_stays_on_stored_group_account(self) -> None:
        path = self.groups()
        routes = cast(dict[str, object], json.loads(path.read_text()))
        _ = path.write_text(json.dumps({**routes, "test": {"claude": "claude3"}}))
        for login in ("main@example.invalid", "first@example.invalid", "third@example.invalid"):
            refusals.write_refusal(refusals.AccountRefusal("claude", login,
                refusals.KnownWindow("weekly"), refusals.KnownReset(self.now + timedelta(days=2)), self.now))
        before = path.read_bytes()
        unit = accounts.placement("units", self.now, exclude=frozenset())
        self.assertEqual(unit.label, "claude1")
        self.assertIsInstance(unit.reason, accounts.GroupNoRoom)
        self.assertEqual(accounts.placement("showrunners", self.now, exclude=frozenset()).label, "claude3")
        self.assertEqual(path.read_bytes(), before)

    def test_placement_example_skips_zero_percent_units_and_ranks_high_room_showrunners(self) -> None:
        _ = self.groups()
        self.reading("Claude", "main@example.invalid", 0, 2)
        self.reading("Claude", "third@example.invalid", 3, 4)
        self.reading("Claude", "first@example.invalid", 53, 6)
        self.assertEqual(accounts.placement("showrunners", self.now, exclude=frozenset({"claude3"})).label, "claude1")
        self.assertEqual(accounts.placement("units", self.now, exclude=frozenset({"claude1"})).label, "claude3")
        with patch.object(accounts, "datetime", PickerTime):
            self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount("claude1", accounts.account_dir("claude1")))
            self.assertEqual(accounts.role_account("showrunner"), accounts.NamedAccount("claude3", accounts.account_dir("claude3")))

    def test_new_launches_keep_each_stored_group_even_when_readings_rank_better_elsewhere(self) -> None:
        path = self.groups()
        before = path.read_bytes()
        with patch.object(accounts, "datetime", PickerTime):
            unit = accounts.prepared_account("unit", resume=True)
            runner = accounts.role_account("showrunner")
        self.assertIsInstance(unit, accounts.PreparedAccount)
        assert isinstance(unit, accounts.PreparedAccount)
        self.assertEqual(unit.variables, named_environment(accounts.account_dir("claude1")))
        self.assertEqual(runner, accounts.NamedAccount("claude3", accounts.account_dir("claude3")))
        self.assertEqual(path.read_bytes(), before)

    def test_read_only_placement_and_status_leave_absent_group_file_absent(self) -> None:
        path = self.home / ".local/state/accounts/groups.json"
        for arguments in (("placement", "--explain"), ("status",)):
            with self.subTest(arguments=arguments):
                code, output, error = self.group_cli(*arguments)
                self.assertEqual((code, error), (0, ""))
                if arguments[0] == "placement":
                    self.assertIn("units", output)
                    self.assertIn("showrunners", output)
                    self.assertIn("not configured", output)
                else:
                    rows = [line for line in output.splitlines() if line.startswith("| ~/.")]
                    self.assertTrue(rows)
                    self.assertTrue(all(not line.split("|")[3].strip() for line in rows))
                self.assertFalse(path.exists())
                self.assertFalse(accounts.roles_history_file().exists())

    def test_unconfigured_launch_roles_refuse_without_inference_or_group_writes(self) -> None:
        """F004: configuration alone decides a launch account."""
        with patch.object(accounts, "pick", side_effect=AssertionError("launch inferred from readings")):
            for role, group in (("unit", "units"), ("showrunner", "showrunners")):
                with self.subTest(role=role), self.assertRaises(accounts.AccountsError) as refused:
                    _ = accounts.role_account(role)
                self.assertIn(f"accounts.py move {group} <claudeN>", str(refused.exception))
        self.assertFalse(accounts.groups_file().exists())
        self.assertFalse(accounts.roles_history_file().exists())

    def test_configured_launch_roles_ignore_room_and_allow_one_shared_account(self) -> None:
        """F004: even a refused configured account is returned without a picker call."""
        path = self.groups(units="claude1", showrunners="claude1")
        before = path.read_bytes()
        refusals.write_refusal(refusals.AccountRefusal("claude", "first@example.invalid",
            refusals.KnownWindow("weekly"), refusals.KnownReset(self.now + timedelta(days=2)), self.now))
        with patch.object(accounts, "pick", side_effect=AssertionError("launch checked room")):
            for role in ("unit", "showrunner"):
                self.assertEqual(accounts.role_account(role), accounts.NamedAccount("claude1", accounts.account_dir("claude1")))
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(accounts.roles_history_file().exists())

    def test_manual_group_move_creates_only_requested_configuration_when_file_absent(self) -> None:
        """F004: an explicit move can configure one group without bootstrapping the other."""
        with patch.object(accounts, "move_sessions", return_value=()) as moved:
            code, _, error = self.group_cli("move", "units", "claude1")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount("claude1", accounts.account_dir("claude1")))
        with self.assertRaises(accounts.AccountsError) as refused:
            _ = accounts.role_account("showrunner")
        self.assertIn("accounts.py move showrunners <claudeN>", str(refused.exception))
        self.assertEqual(stored_group_labels(accounts.groups_file()), {"units": "claude1"})
        self.assertFalse(moved.called)

    def test_console_group_move_rechecks_capacity_after_the_group_claim(self) -> None:
        path = self.groups(units="claude1", showrunners="claude1")
        before = path.read_bytes()
        registry = conf.path("models")
        _ = registry.write_text("[claude.families]\nfable=fable\n[claude.agents]\nfable=high\n[roles]\nunit=claude:fable:high\n")
        self.store_fable("claude3", 60)
        claim_group = accounts.claim_group_selection

        @contextmanager
        def claim_then_empty(group: accounts.ClaudeGroup, *, wait: moves.HandMoveWait
                             ) -> Generator[accounts.GroupSelectionClaim]:
            with claim_group(group, wait=wait) as claim:
                self.store_fable("claude3", 0)
                yield claim

        with (patch.object(accounts, "datetime", PickerTime),
              patch.object(accounts, "claim_group_selection", new=claim_then_empty),
              patch.object(accounts, "move_sessions") as move):
            self.assertIsNone(accounts.stored_hand_move_capacity_refusal("units", "claude3", accounts.account_dir("claude3")))
            result = accounts.move_group("units", "claude3", initiator=moves.MoveInitiator.CONSOLE)
        self.assertEqual(result, accounts.MoveRefused(
            "claude3 has no Fable capacity left (0%). The units run on Fable and cannot move to it now."))
        self.assertEqual(path.read_bytes(), before)
        move.assert_not_called()

    def test_detached_mac_console_move_checks_the_new_local_quota_before_ssh(self) -> None:
        path = self.groups()
        before = path.read_bytes()
        self.reading("Claude", "third@example.invalid", 60, 1)
        with (patch.object(accounts, "datetime", PickerTime),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map") as ssh,
              patch.object(moves, "record_console_group_refusal") as record):
            self.assertIsNone(accounts.stored_hand_move_capacity_refusal("units", "claude3", accounts.account_dir("claude3")))
            self.reading("Claude", "third@example.invalid", 0, 1)
            log = self.home / "move.log"
            code, output, error = self.group_cli("console-group-move", "--log", str(log), "units", "claude3")
        reason = "claude3 has 0% left this week. The units cannot move to it now."
        self.assertEqual((code, output, error), (1, "", ""))
        self.assertEqual(log.read_text(), f"{reason}\n")
        self.assertEqual(path.read_bytes(), before)
        ssh.assert_not_called()
        record.assert_called_once_with("units", "claude3", reason)

    def test_mac_console_move_checks_capacity_before_reusing_a_selection(self) -> None:
        path = self.groups()
        selected = accounts.set_group_account("units", "claude3", why="another move selected the target")
        reading = accounts.read_role_map(fresh=True)
        before = path.read_bytes()
        self.reading("Claude", "third@example.invalid", 60, 1)
        target = accounts.MoveTargetReady(accounts.NamedAccount("claude3", accounts.account_dir("claude3")))
        requests: list[tuple[str, ...]] = []

        def remote(arguments: tuple[str, ...]) -> str:
            if arguments[0] in ("group-completion-paused", "member-pins-current"):
                return "no"
            self.assertEqual(arguments[0], "role-map-write")
            requests.append(arguments)
            self.reading("Claude", "third@example.invalid", 0, 1)
            with patch.object(role_map, "is_role_map_host", return_value=True):
                code, output, error = self.group_cli(*arguments)
            self.assertEqual((code, error), (0, ""))
            return output

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=remote),
              patch.object(accounts, "read_role_map", return_value=reading),
              patch.object(accounts, "check_move_target", return_value=target),
              patch.object(accounts, "group_move_members") as members,
              patch.object(moves, "record_console_group_refusal") as record):
            result = accounts.move_group("units", "claude3", initiator=moves.MoveInitiator.CONSOLE)
        reason = "claude3 has 0% left this week. The units cannot move to it now."
        self.assertEqual(result, accounts.MoveRefused(reason))
        self.assertEqual([request[2:] for request in requests],
                         [("--check-move-capacity", "--reuse-move-selection", selected.move_id)])
        self.assertEqual(path.read_bytes(), before)
        members.assert_not_called()
        record.assert_called_once_with("units", "claude3", reason)

    def test_mac_console_move_checks_the_selection_when_the_write_reply_times_out(self) -> None:
        target = accounts.MoveTargetReady(accounts.NamedAccount("claude3", accounts.account_dir("claude3")))
        for observed, detail in (
            ("recorded", "natedev recorded the selection. Member moves did not start."),
            ("different", "Check the current selection in Accounts before you retry."),
            ("unavailable", "Could not read the selection on natedev."),
        ):
            with self.subTest(observed=observed):
                _ = self.groups()
                reading = accounts.read_role_map(fresh=True)
                requests: list[tuple[str, ...]] = []

                def remote_write(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
                    requests.append(arguments)
                    with patch.object(role_map, "is_role_map_host", return_value=True):
                        if arguments[0] == "role-map-write":
                            self.assertEqual(arguments[2:], ("--check-move-capacity",))
                            if observed == "recorded":
                                self.assertEqual(self.group_cli(*arguments), (0, "", ""))
                            elif observed == "different":
                                role_map.write_role_map(role_map.RoleMapChange(
                                    "units", "claude3", "A different move selected it.",
                                    self.now.isoformat(), "different-move"))
                            raise subprocess.TimeoutExpired("ssh", 20)
                        self.assertEqual(arguments, ("role-map-read",))
                        self.assertFalse(record_timeout)
                        if observed == "unavailable":
                            raise subprocess.TimeoutExpired("ssh", 20)
                        return role_map.encode_role_map(role_map.read_role_map(fresh=True))

                with (patch.object(role_map, "is_role_map_host", return_value=False),
                      patch.object(role_map, "ssh_role_map", side_effect=remote_write),
                      patch.object(accounts, "read_role_map", return_value=reading),
                      patch.object(accounts, "check_move_target", return_value=target),
                      patch.object(accounts, "register_group_batch"),
                      patch.object(accounts, "finish_group_batch"),
                      patch.object(accounts, "group_move_members") as members,
                      patch.object(moves, "record_console_group_refusal") as record):
                    result = accounts.move_group("units", "claude3", initiator=moves.MoveInitiator.CONSOLE)
                self.assertEqual(result, accounts.GroupMoveStartFailed(
                    (), "claude3", "", f"The units move to claude3 is unconfirmed. {detail}\n", 1))
                self.assertEqual([request[0] for request in requests], ["role-map-write", "role-map-read"])
                members.assert_not_called()
                record.assert_not_called()

    def test_console_move_matches_an_empty_meter_to_the_roles_model_family(self) -> None:
        opus = refusals.ModelFamily("opus")
        empty = frozenset({opus})
        self.assertIsNone(accounts.hand_move_capacity_refusal("units", "claude3", False, empty,
                                                             frozenset({refusals.FABLE_FAMILY})))
        self.assertEqual(accounts.hand_move_capacity_refusal("units", "claude3", False, empty, empty),
                         accounts.MoveRefused("claude3 has no Opus capacity left (0%). The units run on Opus and cannot move to it now."))

    @patch.object(accounts, "is_test_login", new=provider_fixture_login)
    def test_status_starts_with_the_table_and_keeps_groups_in_role_cells(self) -> None:
        _ = self.groups()
        code, output, error = self.group_cli("status")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual([cell.strip() for cell in output.splitlines()[0].strip("|").split("|")],
            ["Folder", "Label", "Role", "Weekly left", "Weekly resets", "On credits", "Credits left", "Read", "Login ends"])
        self.assertFalse(any(line.startswith("units:") for line in output.splitlines()))
        rows = [[cell.strip() for cell in line.strip("|").split("|")]
                for line in output.splitlines() if line.startswith("| ~/.claude")]
        self.assertIn("units", next(row[2] for row in rows if row[1] == "claude1"))
        self.assertIn("showrunners", next(row[2] for row in rows if row[1] == "claude3"))
        self.assertFalse(any("next" in row[2] for row in rows))

    def test_picker_without_saved_readings_keeps_unrefused_accounts_eligible(self) -> None:
        usage_store.store_file().unlink()
        code, output, error = self.selection(explain=True)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output.splitlines()[0], "claude1")
        self.assertIn("no fresh readings", output)

    def test_picker_without_fresh_readings_keeps_candidate_despite_stale_zero_room(self) -> None:
        for login in ("main@example.invalid", "first@example.invalid", "third@example.invalid"):
            self.reading("Claude", login, 0, 2, age=timedelta(minutes=11), five_left=0)
        self.assert_picked("claude3", keep=accounts.KeepAccount("claude3"))
        self.assert_picked("claude1", keep=accounts.KeepAccount("claude3"), exclude=frozenset({"claude3"}))
        self.reading("Claude", "main@example.invalid", 50, 7)
        self.reading("Claude", "first@example.invalid", 90, 5)
        code, output, error = self.selection(explain=True)
        self.assertEqual((code, error), (0, ""))
        explanation = next(line for line in output.splitlines() if line.startswith("claude3:"))
        self.assertTrue(explanation.endswith("; has room; no reading in the last 10 minutes"), explanation)
        for group in accounts.CLAUDE_GROUPS:
            with self.subTest(group=group):
                result = accounts.placement(group, self.now, exclude=frozenset({"claude1", "claude2"}))
                self.assertEqual(result.label, "claude3")
                self.assertNotIsInstance(result.reason, accounts.GroupNoRoom)

    def test_picker_messages_use_the_configured_reading_age(self) -> None:
        config = conf.path("accounts")
        _ = config.write_text(config.read_text().replace("usage_stale_minutes=10", "usage_stale_minutes=5"))
        for login in ("main@example.invalid", "first@example.invalid", "third@example.invalid"):
            self.reading("Claude", login, 50, 2, age=timedelta(minutes=6))
        _, output, _ = self.selection(explain=True)
        self.assertIn("has room; no reading in the last 5 minutes", output)
        self.assertNotIn("last 10 minutes", output)
        self.codex("codex1", "worker@example.invalid")
        self.reading("Codex", "worker@example.invalid", 50, 2, age=timedelta(minutes=6))
        _, output, _ = self.selection(tool="codex", explain=True)
        self.assertIn("no reading in the last 5 minutes", output)
        self.assertNotIn("last 10 minutes", output)

    def test_picker_without_fresh_readings_skips_refused_keep(self) -> None:
        usage_store.store_file().unlink()
        refusals.write_refusal(refusals.AccountRefusal("claude", "third@example.invalid",
            refusals.UnknownWindow(), refusals.NoResetKnown(), self.now))
        self.assert_picked("claude1", keep=accounts.KeepAccount("claude3"))
        _, output, _ = self.selection(keep=accounts.KeepAccount("claude3"), explain=True)
        self.assertIn("refused at", output)

    def test_picker_without_fresh_readings_never_falls_back_to_refused_default(self) -> None:
        usage_store.store_file().unlink()
        refusals.write_refusal(refusals.AccountRefusal("claude", "main@example.invalid",
            refusals.UnknownWindow(), refusals.NoResetKnown(), self.now))
        self.assert_picked("claude1")

    def test_picker_fresh_zero_candidate_is_ineligible_even_with_missing_other_readings(self) -> None:
        usage_store.store_file().unlink()
        self.reading("Claude", "third@example.invalid", 0, 2)
        self.assert_picked("claude2", keep=accounts.KeepAccount("claude2"))
        self.assert_picked("claude1")

    def test_picker_prefers_soonest_weekly_reset_over_most_room(self) -> None:
        self.assert_picked("claude3")

    def test_picker_breaks_equal_weekly_resets_by_most_weekly_left(self) -> None:
        self.reading("Claude", "first@example.invalid", 4, 2)
        self.assert_picked("claude1")

    def test_picker_breaks_equal_reset_and_room_by_label(self) -> None:
        self.reading("Claude", "first@example.invalid", 3, 2)
        self.assert_picked("claude1")

    def test_picker_keeps_current_account_with_room_despite_a_sooner_reset(self) -> None:
        self.assert_picked("claude1", keep=accounts.KeepAccount("claude1"))

    def test_picker_does_not_keep_a_fresh_zero_percent_account_without_a_refusal(self) -> None:
        self.reading("Claude", "first@example.invalid", 0, 2)
        self.assert_picked("claude3", keep=accounts.KeepAccount("claude1"))

    def test_picker_has_no_minimum_remaining_percentage(self) -> None:
        self.reading("Claude", "third@example.invalid", 1, 2, five_left=1)
        self.assert_picked("claude3")

    def test_picker_excludes_each_explicit_label(self) -> None:
        self.assert_picked("claude2", exclude=frozenset({"claude3", "claude1"}))

    def test_picker_exclude_overrides_keep(self) -> None:
        self.assert_picked("claude1", keep=accounts.KeepAccount("claude3"), exclude=frozenset({"claude3"}))

    def test_picker_explains_fresh_zero_weekly_or_five_hour_as_no_room_and_placement_agrees(self) -> None:
        for weekly, five_hour in ((0, 90), (90, 0)):
            with self.subTest(weekly=weekly, five_hour=five_hour):
                self.reading("Claude", "third@example.invalid", weekly, 2, five_left=five_hour)
                code, output, error = self.selection(explain=True)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(output.splitlines()[0], "claude1")
                explanation = next(line for line in output.splitlines() if line.startswith("claude3:"))
                self.assertTrue(explanation.endswith("; no room"), explanation)
                self.assert_picked("claude1", keep=accounts.KeepAccount("claude3"))
                for group in accounts.CLAUDE_GROUPS:
                    with self.subTest(group=group):
                        result = accounts.placement(group, self.now)
                        self.assertEqual(result.label, "claude1")
                        reason = next(reason for reason in result.reasons if reason.label == "claude3")
                        self.assertEqual(reason.status, "no room")

    def test_picker_all_fresh_zero_candidates_refuses_with_the_soonest_reset_and_placement_agrees(self) -> None:
        _ = self.groups()
        cases = ((0, 50, False, self.now + timedelta(days=2), "Thu 2026-10-15 12:00 UTC"),
                 (50, 0, True, self.now + timedelta(hours=3), "Tue 2026-10-13 15:00 UTC"))
        for weekly, five_hour, five, earliest, reset_text in cases:
            with self.subTest(weekly=weekly, five_hour=five_hour):
                for login, days in (("main@example.invalid", 7), ("first@example.invalid", 5),
                                    ("third@example.invalid", 2)):
                    self.reading("Claude", login, weekly, days, five_left=five_hour, five=five)
                code, output, error = self.selection(explain=True)
                self.assertEqual(code, 1, output + error)
                self.assertIn("no claude account has room; the earliest reset is " + reset_text, output + error)
                self.assertEqual(sum(line.endswith("; no room") for line in output.splitlines()), 3)
                for group in accounts.CLAUDE_GROUPS:
                    result = accounts.placement(group, self.now)
                    self.assertEqual(result.label, "claude1" if group == "units" else "claude3")
                    self.assertIsInstance(result.reason, accounts.GroupNoRoom)
                    assert isinstance(result.reason, accounts.GroupNoRoom)
                    self.assertEqual(result.reason.outcome.earliest_reset, accounts.EarliestReset(earliest))

    def test_picker_accepts_weekly_room_when_claude_has_no_five_hour_window(self) -> None:
        self.reading("Claude", "third@example.invalid", 1, 2, five=False)
        self.assert_picked("claude3")

    def test_picker_skips_readings_older_than_ten_minutes_with_the_cause(self) -> None:
        self.reading("Claude", "third@example.invalid", 90, 2, age=timedelta(minutes=10, microseconds=1))
        code, output, error = self.selection(explain=True)
        self.assertEqual((code, error), (0, ""))
        self.assertIn("has room", output)
        self.assertEqual(output.splitlines()[0], "claude1")

    def test_picker_accepts_a_reading_exactly_ten_minutes_old(self) -> None:
        self.reading("Claude", "third@example.invalid", 1, 2, age=timedelta(minutes=10))
        self.assert_picked("claude3")

    def test_picker_skips_an_account_with_no_saved_reading(self) -> None:
        self.claude("claude4", "unread@example.invalid")
        _, output, _ = self.selection(explain=True)
        self.assertIn("claude4", output)
        self.assertIn("has room", output)
        self.assert_picked("claude3")

    def test_picker_accepts_a_repairable_missing_link_but_skips_a_real_file_collision(self) -> None:
        projects = accounts.account_dir("claude3") / "projects"
        projects.unlink()
        self.assert_picked("claude3")
        self.assertFalse(os.path.lexists(projects))
        _ = projects.write_text("local file against existing shared folder")
        self.assert_picked("claude1")
        self.assertEqual(projects.read_text(), "local file against existing shared folder")

    def test_picker_skips_accounts_whose_shared_target_is_a_dangling_link(self) -> None:
        target = self.home / ".claude/projects"
        target.rmdir()
        missing = self.home / "missing-shared-projects"
        target.symlink_to(missing, target_is_directory=True)

        code, output, error = self.selection(keep=accounts.KeepAccount("claude3"))

        self.assertEqual(code, 1)
        self.assertIn("no claude account has room", output)
        self.assertEqual(error, "")
        self.assertTrue(target.is_symlink())
        self.assertEqual(os.readlink(target), str(missing))
        self.assertFalse(missing.exists())
        target.unlink()
        target.mkdir()
        self.assert_picked("claude3")

    def test_picker_deduplicates_logins_in_favor_of_default(self) -> None:
        self.claude("claude3", "main@example.invalid")
        self.reading("Claude", "main@example.invalid", 3, 1)
        self.assert_picked("claude2")

    def test_picker_deduplicates_named_logins_in_favor_of_lowest_number(self) -> None:
        self.claude("claude10", "shared@example.invalid")
        self.claude("claude4", "shared@example.invalid")
        self.reading("Claude", "shared@example.invalid", 3, 1)
        self.assert_picked("claude4")

    def test_picker_reads_codex_namespace_independently_of_claude(self) -> None:
        self.codex("default", "main@example.invalid")
        self.codex("codex2", "second@example.invalid")
        self.reading("Codex", "main@example.invalid", 0, 1)
        self.reading("Codex", "second@example.invalid", 1, 2)
        self.assert_picked("codex2", tool="codex")

    def test_codex_picker_can_pick_the_test_account_for_live_workers(self) -> None:
        path = self.groups()
        _ = path.write_text('{"test":{"claude":"claude3","codex":"codex1"}}')
        self.codex("default", "main@example.invalid")
        self.codex("codex2", "second@example.invalid")
        self.reading("Codex", "main@example.invalid", 30, 1)
        self.reading("Codex", "second@example.invalid", 30, 2)
        self.assert_picked("codex1", tool="codex")

    def test_worker_recovery_picks_only_the_account_that_can_admit_the_move(self) -> None:
        """A worker destination is eligible only if worker admission accepts it."""
        self.codex("default", "source@example.invalid")
        self.codex("codex2", "workers@example.invalid")
        self.codex("codex3", "spare@example.invalid")
        self.reading("Codex", "source@example.invalid", 0, 1)
        self.reading("Codex", "workers@example.invalid", 20, 3)
        self.reading("Codex", "spare@example.invalid", 50, 2)
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        worker = staff.StaffRow(identity, "test_worker", "i1716-fixture-1-worker", staff.STAFF_ROOT,
                                current_session=identity)
        record = staff.StaffSnapshot((worker,))
        self.assert_picked("codex3", tool="codex", exclude=frozenset({"codex1"}))
        accounts.set_role("workers", "codex2")
        path = checked_groups_file(role_map.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text('{"test":{"codex":"codex2"}}')
        self.assertEqual(moves.member_move_revision("workers", member=worker.id, target="codex3"), "")
        target = accounts.quota_recovery_target(worker, record, "codex", "codex1", self.now)
        assert isinstance(target, accounts.PickedAccount)
        self.assertEqual(target.label, "codex2")
        self.reading("Codex", "workers@example.invalid", 0, 3)
        self.assertIsInstance(accounts.quota_recovery_target(worker, record, "codex", "codex1", self.now),
                              accounts.NoAccountWithRoom)

    def test_live_worker_recovery_uses_its_legacy_pin_and_current_revision(self) -> None:
        self.codex("codex2", "workers@example.invalid")
        self.reading("Codex", "workers@example.invalid", 20, 3)
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        row = staff.StaffRow(identity, "worker", "fixture-worker", staff.STAFF_ROOT, current_session=identity)
        record = staff.StaffSnapshot((row,))
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "Fixture selection.", self.now.isoformat()))
        path = checked_groups_file(role_map.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        revision_line = (path.parent / "roles.jsonl").read_text().splitlines()[-1]
        pin = {"group": "workers", "selection": {"label": "codex3", "revision": revision_line},
               "label": "codex2", "profile": True}
        _ = path.write_text(json.dumps({"test_member_pins": {identity: {"codex": pin}}}))
        with patch.object(moves, "member_move_revision", wraps=moves.member_move_revision) as revision:
            selected = accounts.quota_recovery_target(row, record, "codex", "codex1", self.now)
            assert isinstance(selected, accounts.PickedAccount)
            self.assertEqual(selected.label, "codex2")
            revision.assert_called_once_with("workers", member=identity, target="codex2", test_role=False)
        with patch.object(moves, "member_move_revision", return_value=""):
            self.assertIsInstance(accounts.quota_recovery_target(row, record, "codex", "codex1", self.now),
                                  accounts.NoAccountWithRoom)
        path.unlink()
        with patch.object(moves, "member_move_revision", return_value="") as revision:
            self.assertIsInstance(accounts.quota_recovery_target(row, record, "codex", "codex1", self.now),
                                  accounts.NoAccountWithRoom)
        revision.assert_called_once_with("workers", member=identity, target="codex3", test_role=False)

    def test_quota_stop_checks_the_admitted_claim_for_the_current_session(self) -> None:
        _ = self.enterContext(isolated_staff_file(self.home / "staff.jsonl", {}, private_model_config=True))
        host = remote.local_machine()
        director = fixture_member("test_showrunner", name="i1716-fixture-1-showrunner")
        unit = fixture_member("test_unit", name="i1716-fixture-1-director", parent=director.id)
        previous = unit.current_session
        unit = staff.publish_owner(unit, previous, "claude", host, started_at=self.now)
        current = staff.native_id(fixture_runtime_id("quota-stop-current"))
        unit = staff.publish_owner(unit, current, "claude", host, started_at=self.now)

        def admit(identity: staff.StaffId) -> moves.MemberMoveClaim:
            request = moves.MemberMoveRequest(identity, "fixture", "claude3", moves.NativeGroupMove(unit.id, identity))
            _ = moves.queue_member_move(unit.id, request)
            claim = moves.admit_member_move(unit.id, request, request.revision)
            assert isinstance(claim, moves.MemberMoveClaim)
            return claim

        stale = admit(previous)
        home = agent_accounts.claude_home_for_directory(accounts.account_dir("claude1"))
        lifetime = ProcessLifetime(41, "41")
        process = codex_hard_stop.AccountStopProcess(
            codex_hard_stop.AccountProcess(lifetime, "/opt/claude", ("claude",)), lifetime)
        signals: list[codex_hard_stop.AccountStopProcess] = []
        with (patch.object(staff, "runtime_id", return_value=current),
              patch.object(accounts, "quota_stop_account", return_value="claude1"),
              patch.object(accounts, "quota_recovery_target", return_value=accounts.NoAccountWithRoom(
                  accounts.NoResetKnown(), ()))):
            prepare = codex_hard_stop._owner_stop_signal  # pyright: ignore[reportPrivateUsage]
            deferred = prepare(home, "claude", (process,), signals.append)
            self.assertEqual(deferred.deferred, (lifetime,))
            self.assertEqual(deferred.processes, ())
            plan = prepare(home, "claude", (process,), signals.append, recovery=frozenset(deferred.deferred))
            plan.signal(process)
            self.assertEqual(signals, [process])
            self.assertTrue(moves.finish_member_move(unit.id, stale))
            _ = admit(current)
            with self.assertRaisesRegex(PermissionError, "an account move owns the session"):
                plan.signal(process)
            self.assertEqual(signals, [process])
            record = staff.local_snapshot()
            owner = staff.resolve_owner(record, unit.id)
            assert isinstance(owner, staff.StaffOwner)
            for driver in (moves.PaneWorkerMove.PANE, moves.ProfileFamilyMove.SWITCH):
                request = moves.MemberMoveRequest("fixture", "revision", "claude3", driver)
                claim = moves.MemberMoveClaims(admitted=moves.MemberMoveClaim(request, 2, "claude1"))
                with (self.subTest(driver=driver), patch.object(moves, "read_member_move_claims", return_value=claim),
                      patch.object(accounts, "quota_stop_account") as quota):
                    self.assertTrue(accounts.try_quota_member_move(owner, record, home, self.now))
                    quota.assert_not_called()

    def test_pinned_fable_recovery_requires_fable_capacity(self) -> None:
        _ = write_registry(conf.path("models"), {'roles': {'unit': 'claude:fable:high'}})
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        unit = staff.StaffRow(identity, "test_unit", "i1716-fixture-1-director", staff.STAFF_ROOT,
                             current_session=identity)
        record = staff.StaffSnapshot((unit,))
        path = checked_groups_file(role_map.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text('{"test":{"claude":"claude1"}}')
        self.assertTrue(moves.pin_member(unit.id, "units", "claude1", test_pin=True))
        self.store_fable("claude1", 0)
        self.assertTrue(accounts.account_quota_available("claude", "claude1", accounts.account_dir("claude1"), self.now))
        self.assertIsInstance(accounts.quota_recovery_target(unit, record, "claude", "claude2", self.now),
                              accounts.NoAccountWithRoom)
        self.store_fable("claude1", 30)
        recovered = accounts.quota_recovery_target(unit, record, "claude", "claude2", self.now)
        assert isinstance(recovered, accounts.PickedAccount)
        self.assertEqual(recovered.label, "claude1")

    def test_codex_exclude_home_number_excludes_the_numbered_home_account(self) -> None:
        """F003: the home number excludes its current numbered login."""
        self.codex("default", "main@example.invalid")
        self.codex("codex2", "spare@example.invalid")
        self.reading("Codex", "main@example.invalid", 80, 1)
        self.reading("Codex", "spare@example.invalid", 50, 3)
        self.assert_picked("codex2", exclude=frozenset({"codex1"}), tool="codex")

    def test_codex_keep_home_number_retains_the_numbered_home_account(self) -> None:
        """F003: keeping the home number outranks the spare's earlier reset."""
        self.codex("default", "main@example.invalid")
        self.codex("codex2", "spare@example.invalid")
        self.reading("Codex", "main@example.invalid", 80, 3)
        self.reading("Codex", "spare@example.invalid", 50, 1)
        self.assert_picked("codex1", keep=accounts.KeepAccount("codex1"), tool="codex")
        self.assert_picked("codex2", keep=accounts.KeepAccount("codex1"), exclude=frozenset({"codex1"}), tool="codex")

    def test_codex_exclude_home_number_cannot_reselect_a_duplicate_home_login(self) -> None:
        """F002/F003: a duplicate folder cannot bypass exclusion of the canonical destination."""
        self.codex("default", "main@example.invalid")
        self.codex("codex1", "original@example.invalid")
        _ = (self.home / ".codex1/auth.json").write_text((self.home / ".codex/auth.json").read_text())
        _ = (self.home / "notes/codex1.md").write_text("---\nlogin: main@example.invalid\n---\n")
        self.codex("codex2", "spare@example.invalid")
        self.reading("Codex", "main@example.invalid", 80, 1)
        self.reading("Codex", "spare@example.invalid", 50, 3)
        self.assert_picked("codex2", exclude=frozenset({"codex1"}), tool="codex")

    def test_codex_picker_without_fresh_readings_keeps_candidate_or_uses_the_home_account(self) -> None:
        self.codex("default", "workers@example.invalid")
        self.codex("codex2", "other@example.invalid")
        self.assert_picked("codex1", tool="codex")
        self.assert_picked("codex2", keep=accounts.KeepAccount("codex2"), tool="codex")
        refusals.write_refusal(refusals.AccountRefusal("codex", "other@example.invalid",
            refusals.UnknownWindow(), refusals.NoResetKnown(), self.now))
        self.assert_picked("codex1", keep=accounts.KeepAccount("codex2"), tool="codex")

    def test_picker_codex_credits_allow_work_after_both_windows_are_exhausted(self) -> None:
        self.codex("default", "workers@example.invalid")
        self.reading("Codex", "workers@example.invalid", 0, 2, five_left=0, credits="1")
        self.assert_picked("codex1", tool="codex")

    def test_picker_skips_paid_room_on_a_credits_off_account(self) -> None:
        self.codex("default", "workers@example.invalid")
        self.codex("codex2", "spare@example.invalid")
        set_config_credits("codex1", "off")
        self.reading("Codex", "workers@example.invalid", 0, 1, credits="6370")
        self.reading("Codex", "spare@example.invalid", 1, 3)
        self.assert_picked("codex2", tool="codex")

    def test_picker_codex_unlimited_credits_allow_work(self) -> None:
        self.codex("default", "workers@example.invalid")
        self.reading("Codex", "workers@example.invalid", 0, 2, five_left=0, credits="unlimited")
        self.assert_picked("codex1", tool="codex")

    def test_picker_codex_without_credits_requires_both_windows_with_room(self) -> None:
        self.codex("default", "workers@example.invalid")
        self.reading("Codex", "workers@example.invalid", 80, 2, five_left=0)
        code, output, error = self.selection(tool="codex")
        self.assertEqual(code, 1)
        self.assertIn("no codex account has room", output + error)

    def test_picker_no_room_reports_earliest_known_reset(self) -> None:
        for login, days in (("main@example.invalid", 7), ("first@example.invalid", 5), ("third@example.invalid", 2)):
            self.reading("Claude", login, 0, days, five_left=0)
            refusals.write_refusal(refusals.AccountRefusal("claude", login, refusals.UnknownWindow(),
                refusals.NoResetKnown(), self.now))
        selected = accounts.pick("claude", self.now, keep=accounts.NoKeep())
        self.assertIsInstance(selected, accounts.NoAccountWithRoom)
        assert isinstance(selected, accounts.NoAccountWithRoom)
        self.assertEqual(selected.earliest_reset, accounts.EarliestReset(self.now + timedelta(hours=3)))
        self.assertEqual(len(selected.reasons), 3)
        self.assertEqual(self.selection()[0], 1)
        self.assertIn("earliest reset", "".join(self.selection()[1:]))

    def test_picker_no_room_without_any_reset_uses_no_reset_known(self) -> None:
        for login in ("main@example.invalid", "first@example.invalid", "third@example.invalid"):
            self.reading("Claude", login, 0, 2, reset=False, five=False)
            refusals.write_refusal(refusals.AccountRefusal("claude", login, refusals.UnknownWindow(),
                refusals.NoResetKnown(), self.now))
        selected = accounts.pick("claude", self.now, keep=accounts.NoKeep())
        self.assertIsInstance(selected, accounts.NoAccountWithRoom)
        assert isinstance(selected, accounts.NoAccountWithRoom)
        self.assertIsInstance(selected.earliest_reset, refusals.NoResetKnown)
        self.assertEqual(len(selected.reasons), 3)
        self.assertEqual(self.selection()[0], 1)
        self.assertIn("no claude account has room", "".join(self.selection()[1:]))

    def test_picker_unresolved_refusal_beats_positive_saved_room_and_keep(self) -> None:
        refusals.write_refusal(refusals.AccountRefusal("claude", "third@example.invalid",
            refusals.KnownWindow("weekly"), refusals.KnownReset(self.now + timedelta(days=2)), self.now))
        self.assert_picked("claude1", keep=accounts.KeepAccount("claude3"))
        code, output, error = self.selection(explain=True)
        self.assertEqual((code, error), (0, ""))
        self.assertIn("refused at", output)

    def test_picker_codex_unresolved_refusal_beats_positive_windows_and_credits(self) -> None:
        self.codex("default", "workers@example.invalid")
        self.reading("Codex", "workers@example.invalid", 90, 2, five_left=90, credits="100")
        refusals.write_refusal(refusals.AccountRefusal("codex", "workers@example.invalid",
            refusals.KnownWindow("weekly"), refusals.KnownReset(self.now + timedelta(days=2)), self.now))
        selected = accounts.pick("codex", self.now, keep=accounts.KeepAccount("codex1"))
        self.assertIsInstance(selected, accounts.NoAccountWithRoom)
        code, output, error = self.selection(explain=True, tool="codex")
        self.assertEqual(code, 1)
        self.assertIn("refused at", output + error)

    def test_picker_accepts_account_after_its_refusal_reset_passes(self) -> None:
        refusals.write_refusal(refusals.AccountRefusal("claude", "third@example.invalid",
            refusals.KnownWindow("weekly"), refusals.KnownReset(self.now), self.now - timedelta(days=7)))
        self.assert_picked("claude3")

    def test_stored_reading_adapter_returns_fresh_stale_and_missing_states(self) -> None:
        self.assertIsInstance(refusals.stored_reading("claude", "third@example.invalid", self.now), accounts.FreshReading)
        self.assertIsInstance(refusals.stored_reading("claude", "unknown@example.invalid", self.now), accounts.NoReading)
        self.reading("Claude", "third@example.invalid", 1, 2, age=timedelta(minutes=11))
        self.assertIsInstance(refusals.stored_reading("claude", "third@example.invalid", self.now), accounts.StaleReading)

    def test_stored_reading_adapter_represents_missing_reset_by_name(self) -> None:
        self.reading("Claude", "third@example.invalid", 1, 2, reset=False, five=False)
        reading = refusals.stored_reading("claude", "third@example.invalid", self.now)
        self.assertIsInstance(reading, accounts.FreshReading)
        assert isinstance(reading, accounts.FreshReading)
        self.assertIsInstance(reading.weekly.reset, refusals.NoResetKnown)
        self.assertIsInstance(reading.five_hour, accounts.NoWindow)

    def test_status_marks_configured_groups_instead_of_picker_next(self) -> None:
        _ = self.groups(units="claude3", showrunners="claude1")
        with patch.object(accounts, "datetime", PickerTime):
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(accounts.main(["status"]), 0)
        rows = [[cell.strip() for cell in line.strip("|").split("|")]
                for line in output.getvalue().splitlines() if line.startswith("| ~/.claude")]
        self.assertEqual([row[1] for row in rows if row[2].startswith("units ✓")], ["claude3"])
        self.assertEqual([row[1] for row in rows if row[2].startswith("showrunners ✓")], ["claude1"])

    def test_unit_role_reads_group_and_ignores_legacy_saved_unit_key(self) -> None:
        _ = self.groups(units="claude3")
        config = accounts.accounts_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text('{"unit": "claude1"}')
        before = config.read_bytes()
        with patch.object(accounts, "datetime", PickerTime):
            selected = accounts.role_account("unit")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(accounts.main(["role", "unit"]), 0)
        self.assertEqual(selected, accounts.NamedAccount("claude3", accounts.account_dir("claude3")))
        self.assertEqual(output.getvalue(), "claude3\n")
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse(accounts.roles_history_file().exists())

    def test_env_unit_and_exec_unit_use_configured_units_account(self) -> None:
        _ = self.groups(units="claude3")
        with patch.object(accounts, "datetime", PickerTime):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(accounts.main(["env", "unit"]), 0)
            environment = shlex.split(output.getvalue())
            self.assertIn(f"CLAUDE_CONFIG_DIR={accounts.account_dir('claude3')}", environment)
            with patch.object(os, "execvpe") as launch:
                self.assertEqual(accounts.main(["exec", "unit", "--version"]), 0)
        self.assertEqual(launch.call_args.args[:2], (str(self.home / ".local/bin/claude"), [str(self.home / ".local/bin/claude"), "--version"]))
        self.assertEqual(launch.call_args.args[2]["CLAUDE_CONFIG_DIR"], str(accounts.account_dir("claude3")))
        self.assertFalse(accounts.accounts_config_file().exists())
        self.assertFalse(accounts.roles_history_file().exists())

    def test_picked_account_exposes_its_directory_weekly_room_and_reset(self) -> None:
        picked = accounts.pick("claude", self.now, keep=accounts.NoKeep())
        self.assertIsInstance(picked, accounts.PickedAccount)
        assert isinstance(picked, accounts.PickedAccount)
        self.assertEqual(picked.label, "claude3")
        self.assertEqual(picked.dir, accounts.account_dir("claude3"))
        self.assertEqual(picked.weekly_left, 3)
        self.assertEqual(picked.weekly_reset, refusals.KnownReset(self.now + timedelta(days=2)))
        self.assertEqual({reason.label for reason in picked.reasons}, {"claude2", "claude1", "claude3"})
        self.assertEqual([reason.label for reason in picked.reasons if reason.status == "picked"], ["claude3"])

    def test_retired_unit_mutations_refuse_before_disk_or_process_changes(self) -> None:
        cause = "unit launches use the configured units account; select and move the group with accounts.py move units <claudeN>"
        for verb in ("set-role", "swap"):
            with self.subTest(verb=verb), patch.object(subprocess, "run") as process:
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    result = accounts.main([verb, "unit", "claude3"])
                self.assertEqual(result, 1)
                self.assertEqual(len(error.getvalue().splitlines()), 1)
                self.assertIn(cause, error.getvalue())
                self.assertEqual(output.getvalue(), "")
                self.assertFalse(accounts.accounts_config_file().exists())
                self.assertFalse(accounts.roles_history_file().exists())
                process.assert_not_called()



@final
class StoredWeeklyQuotaTests(unittest.TestCase):
    def test_weekly_tone_uses_configured_boundaries_and_keeps_unavailable_values_neutral(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory())) / "review_links.conf"
        _ = write_config_fixture(configuration,
                                 "accounts_quota_warning_percent=30\naccounts_quota_urgent_percent=7\n")
        thresholds = accounts.quota_tone_thresholds(conf.read(configuration))
        self.assertEqual([accounts.weekly_left_tone(left, thresholds) for left in (6.9, 7, 30, 30.5, 31)],
                         ["error", "warning", "warning", "warning", "success"])
        _ = write_config_fixture(configuration, "accounts_quota_warning_percent=7\n")
        unavailable = accounts.quota_tone_thresholds(conf.read(configuration))
        self.assertIsInstance(unavailable, conf.UnavailableValue)
        self.assertEqual(accounts.weekly_left_tone(6.9, unavailable), "default")

    def test_quota_lookup_reads_both_tools_and_skips_an_ended_window(self) -> None:
        now = datetime(2026, 11, 18, tzinfo=timezone.utc)
        reset = now + timedelta(days=1)
        left = usage_store.StoredWindow(left=4, resets=reset.isoformat(), at=now.isoformat())
        ended = usage_store.StoredWindow(left=0, resets=now.isoformat(), at=now.isoformat())
        stored = usage_store.UsageReadings()
        stored.update({"fixture-claude": usage_store.StoredUsage(weekly=left),
                       "codex:fixture-codex": usage_store.StoredUsage(weekly=left),
                       "fixture-ended": usage_store.StoredUsage(weekly=ended)})
        stored.directory_logins.update({"Claude:/fixture/.claude1": "fixture-claude",
                                        "Claude:/fixture/.claude2": "fixture-ended",
                                        "Codex:/fixture/.codex": "codex:fixture-codex"})
        claude = [accounts.AccountStatus(f"~/.{label}", Path(f"/fixture/.{label}"), True, True, True,
                   label, login, "", (), (), accounts.McpServerDifferences())
                  for label, login in (("claude1", "fixture-claude"), ("claude2", "fixture-ended"))]
        home = Path("/fixture/.codex")
        codex = [accounts.CodexStatus("~/.codex", home, True, True, "codex1", "fixture-codex", "workers", (), ())]
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(configuration / "accounts.conf", "usage_stale_minutes=10\n")
        with (patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(accounts, "_status_workers_account", return_value=accounts.CodexWorkersAccount("codex1", home)),
              patch.object(accounts, "account_statuses", return_value=claude),
              patch.object(accounts, "codex_statuses", return_value=codex),
              patch.object(agent_accounts, "codex_credits_setting", return_value=agent_accounts.CreditsOff()),
              patch.object(usage_store, "load", return_value=stored) as load):
            quotas = accounts.stored_weekly_quotas(now)
        load.assert_called_once_with()
        self.assertEqual(quotas, {"claude1": accounts.WeeklyQuota(4, reset), "codex1": accounts.WeeklyQuota(4, reset)})


class SharedStatusDocumentTests(unittest.TestCase):
    """The stored JSON adds access and spending signals without changing its text view."""
    @override
    def setUp(self) -> None:
        super().setUp()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = config_environment(folder)
        _ = write_config_fixture(folder / "accounts.conf", "usage_stale_minutes=10\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment)))


    def test_staff_kind_uses_the_board_role_color_keys(self) -> None:
        from scripts.production import staff

        row = staff.StaffRow(staff.StaffId("producer"), "producer", "morty", staff.StaffRoot(), current_session=staff.StaffId("producer"))
        self.assertEqual(account_colors.staff_role_color(row, {"role.producer": "pink"}),
                         account_colors.StaffRoleColor(account_colors.ROLE_COLOR_KEYS["producers"], "#ff87af"))
        self.assertIsInstance(account_colors.staff_role_color(row, {}), account_colors.NoAccountColor)
        self.assertIsInstance(account_colors.staff_role_color(row, {"role.producer": "invalid"}), account_colors.NoAccountColor)

    at: datetime = datetime(2026, 10, 16, 18, tzinfo=timezone.utc)

    def row(self) -> accounts.StatusRow:
        return accounts.StatusRow(
            label="fixture", tool="codex", folder="~/.codex1", login="fixture@example.invalid",
            roles=("workers",), role_counts=(accounts.RoleSessionCounts(0, 0, 0, 0),), weekly_left_percent=60, resets_at=self.at + timedelta(days=1),
            credits=13446, on_credits="no", use_credits=True, read_at=self.at,
            read_outcome=agent_accounts.UsageReadOutcome.OK, attempted_at=self.at)

    def reading(self, row: accounts.StatusRow) -> accounts.StatusReading:
        return accounts.StatusReading(rows=(row,), notes=("* Fixture problem.",), detail_lines=(),
                                      zone=ZoneInfo("America/New_York"), checked_at=self.at)

    def document(self, row: accounts.StatusRow) -> dict[str, object]:
        status = cast(dict[str, object], json.loads(accounts.render_status_json(self.reading(row))))
        self.assertEqual(status["problems"], ["Fixture problem."])
        return cast(list[dict[str, object]], status["accounts"])[0]

    def test_account_colors_share_config_with_json_board_and_terminal_labels(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "statusline.conf"
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / "config/accounts.conf",
                                         config.parent / "accounts.conf")
            for setting, css, escape in (
                ("brown", "#af875f", "\x1b[38;5;137m"),
                ("magenta", "#800080", "\x1b[35m"),
                ("#A0522D", "#A0522D", "\x1b[38;2;160;82;45m"),
                ("", "", ""), ("unknown", "", ""),
            ):
                with self.subTest(setting=setting), patch.dict(os.environ, {"CONF_DIR": temporary}):
                    _ = config.write_text(f"account.fixture={setting} # comment\n" if setting else "# no account key\n")
                    reading = self.reading(self.row())
                    document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                    item = document["accounts"][0]
                    span = document["board"]["rows"][0]["cells"]["label"][0]
                    if setting:
                        self.assertEqual(item.get("color"), setting)
                        self.assertEqual(span.get("color"), setting)
                    else:
                        self.assertNotIn("color", item)
                        self.assertNotIn("color", span)
                    color = account_colors.account_color(span.get("color", ""))
                    if css:
                        self.assertEqual(color, account_colors.AccountColor(escape, css))
                    else:
                        self.assertIsInstance(color, account_colors.NoAccountColor)
                    with patch.object(sys.stdout, "isatty", return_value=True):
                        terminal = accounts.render_status_table(reading)
                    with patch.object(sys.stdout, "isatty", return_value=False):
                        plain = accounts.render_status_table(reading)
                    expected = escape + "fixture\x1b[0m" if escape else "fixture"
                    self.assertIn(f"| {expected} |", terminal)
                    self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", terminal), plain)

    def test_multiple_roles_have_separate_rows_without_repeated_account_cells(self) -> None:
        row = replace(self.row(), roles=("units", "showrunners"),
                      role_counts=(accounts.RoleSessionCounts(1, 1, 0, 1), accounts.RoleSessionCounts(1, 1, 0, 0)))
        reading = self.reading(row)
        table = accounts.render_status_table(reading)
        cells = [tuple(cell.strip() for cell in line.strip("|").split("|"))
                 for line in table.split("\n\n", 1)[0].splitlines()[2:]]
        self.assertEqual(len(cells), 2)
        first_role = replace(row, roles=("units",), role_counts=row.role_counts[:1])
        single = accounts.render_status_table(self.reading(first_role))
        self.assertEqual(cells[0], tuple(cell.strip() for cell in single.splitlines()[2].strip("|").split("|")))
        self.assertEqual(cells[1], ("", "", "showrunners 2 (busy 1, idle 1, paused 0, exited 0)", "", "", "", "", "", ""))
        document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
        self.assertEqual(len(document["accounts"]), 1)
        self.assertEqual(document["accounts"][0]["roles"], ["units", "showrunners"])
        self.assertEqual(document["accounts"][0]["role_counts"], [
            {"busy": 1, "paused": 0, "exited": 1, "idle": 1, "total": 3},
            {"busy": 1, "paused": 0, "exited": 0, "idle": 1, "total": 2}])

    def test_usage_failure_timing_names_the_last_attempt_without_promising_a_retry(self) -> None:
        now = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
        read = datetime(2026, 10, 16, 10, 58, tzinfo=timezone.utc)
        read_problem = cast(Callable[..., list[accounts.StatusProblem]], getattr(accounts, "_read_failure_problem"))
        for outcome in (agent_accounts.UsageReadOutcome.ERROR, agent_accounts.UsageReadOutcome.RATE_LIMITED_429):
            cases = (
                (now, "last read attempted at 12:00"),
                (now - timedelta(minutes=3), "last read attempted at 11:57"),
                (now - timedelta(minutes=3, seconds=1), "last read attempted at 11:56"),
                (read, "last read attempted at 10-16 10:58"),
                (accounts.StatusUnavailable(), "the attempt time is not recorded"),
                (now + timedelta(minutes=1), "last read attempted at 12:01"),
            )
            for attempted, step in cases:
                with self.subTest(outcome=outcome, attempted=attempted):
                    row = replace(self.row(), read_at=read, attempted_at=attempted, read_outcome=outcome)
                    problems = read_problem(row, timezone.utc, now=now)
                    cause = "the usage read failed" if outcome == agent_accounts.UsageReadOutcome.ERROR else "the usage service is busy"
                    line = f"* ~/.codex1: usage unavailable; {cause}; this shows the reading from 10-16 10:58; {step}"
                    self.assertEqual([accounts.render_status_problem(problem) for problem in problems], [line])
                    reading = replace(self.reading(row), notes=(line,), checked_at=now)
                    self.assertIn(line, accounts.render_status_table(reading))
                    self.assertEqual(cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))["problems"],
                        [line.removeprefix("* ")])
                    self.assertNotIn("next try", line)
        row = replace(self.row(), read_at=now, attempted_at=now, read_outcome=agent_accounts.UsageReadOutcome.ERROR)
        line = accounts.render_status_problem(read_problem(row, timezone.utc, now=now)[0])
        self.assertIn("this shows the reading from 12:00; last read attempted at 12:00", line)
        self.assertNotIn("11-01", line)

    def test_access_requires_a_stored_reading_and_an_ok_or_held_latest_outcome(self) -> None:
        for outcome in agent_accounts.UsageReadOutcome:
            for has_reading in (True, False):
                with self.subTest(outcome=outcome, has_reading=has_reading):
                    row = replace(self.row(), read_outcome=outcome,
                                  read_at=self.at if has_reading else accounts.StatusUnavailable())
                    document = self.document(row)
                    expected = has_reading and outcome in (
                        agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.HELD)
                    self.assertIs(document.get("read_ok"), expected)
                    self.assertIs(document.get("credits_in_use"), False)
                    self.assertEqual(document["read_at"], self.at.isoformat() if has_reading else None)

    def test_old_reading_dot_uses_the_existing_refresh_age_limit(self) -> None:
        for outcome in (agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.HELD):
            for age, expected in ((timedelta(minutes=10), True), (timedelta(minutes=10, microseconds=1), False)):
                with self.subTest(outcome=outcome, age=age):
                    row = replace(self.row(), read_outcome=outcome, read_at=self.at - age)
                    self.assertIs(self.document(row)["read_ok"], expected)

    def test_usage_and_credit_readings_just_after_status_time_are_fresh(self) -> None:
        read_at = self.at + timedelta(seconds=0.1)
        credit_reading = cast(Callable[[usage_store.StoredUsage, datetime],
                                      accounts.StoredCreditStatus],
                              getattr(accounts, "_credit_reading"))
        read_problem = cast(Callable[..., list[accounts.StatusProblem]], getattr(accounts, "_read_failure_problem"))
        usage = usage_store.StoredUsage(credits={"at": read_at.isoformat(), "balance": "13446"})
        credits = credit_reading(usage, self.at)
        self.assertEqual(credits.balance, 13446)
        self.assertNotEqual(credits.in_use, "stale")
        self.assertEqual(credits.observed_at, read_at)
        for outcome in (agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.HELD):
            with self.subTest(outcome=outcome):
                row = replace(self.row(), read_outcome=outcome, read_at=read_at, on_credits=credits.in_use,
                              credits=credits.balance, credit_read_at=credits.observed_at)
                problems = read_problem(row, timezone.utc, now=self.at)
                self.assertEqual(problems, [])
                reading = replace(self.reading(row), notes=tuple(accounts.render_status_problem(problem) for problem in problems))
                document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                self.assertEqual(document["problems"], [])
                self.assertIs(document["accounts"][0]["read_ok"], True)
                self.assertEqual(document["accounts"][0]["read_at"], read_at.isoformat())
                self.assertEqual(document["accounts"][0]["credits"], 13446)

    def test_credit_spending_is_independent_of_enabled_balance_and_access(self) -> None:
        for enabled in (True, False):
            for spending in ("yes", "no", "—"):
                with self.subTest(enabled=enabled, spending=spending):
                    row = replace(self.row(), on_credits=spending, use_credits=enabled,
                                  credits=accounts.StatusUnavailable())
                    document = self.document(row)
                    self.assertIs(document.get("credits_in_use"), spending == "yes")
                    self.assertIs(document.get("read_ok"), True)
                    self.assertIs(document["use_credits"], enabled)
                    self.assertIsNone(document["credits"])

    def test_json_signals_and_text_table_show_the_same_zero_worker_counts(self) -> None:
        reading = self.reading(self.row())
        self.assertEqual(accounts.render_status_table(reading), (
            '| Folder    | Label   | Role                                           | Weekly left | Weekly resets       | On credits | Credits left | Read      | Login ends |\n'
            '| --------- | ------- | ---------------------------------------------- | ----------- | ------------------- | ---------- | ------------ | --------- | ---------- |\n'
            '| ~/.codex1 | fixture | workers 0 (busy 0, idle 0, paused 0, exited 0) | 60%         | Sat 10-17 14:00 EDT | no         | 13,446       | 14:00 EDT | —          |\n'
            '\n'
            '* Fixture problem.'
        ))
        self.assertEqual(self.document(self.row()), {
            "label": "fixture", "tool": "codex", "roles": ["workers"], "selected_roles": [], "role_counts": [{"busy": 0, "paused": 0, "exited": 0, "idle": 0, "total": 0}],
            "weekly_left_percent": 60, "resets_at": "2026-10-17T18:00:00+00:00", "login_ends_at": None,
            "credits": 13446, "use_credits": True, "read_at": "2026-10-16T18:00:00+00:00",
            "read_ok": True, "credits_in_use": False, "role_counts_by_machine": {}, "sessions": [],
        })


class StatusProblemCauseTests(unittest.TestCase):
    """Status reports one cause and one repair for each home problem."""

    home: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.home / "sessions").mkdir()
        _ = cast(object, self.enterContext(scratch_account_home(self.home, {
            "AGENT_NOTES_DIR": str(self.home / "notes"),
            "CODEX_HOME": str(self.home / ".codex"), "USER_ZONE": "UTC",
        }, clear=True)))
        write_machine_config(Path(os.environ["CONF_DIR"]))
        cache = session_counts_cache()
        cache.parent.mkdir(parents=True, exist_ok=True)
        _ = cache.write_text(json.dumps({"machine": remote.other_machine(),
            "at": datetime.now(timezone.utc).isoformat(), "accounts": {}}))
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("no real child")))
        _ = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("no real child")))

    def reading(self, login: str, *, noted: bool = False, diagnostics: tuple[str, ...] = ()) -> accounts.StatusReading:
        home = self.home / ".codex"
        home.mkdir(exist_ok=True)
        auth = home / "auth.json"
        _ = auth.write_text("fixture sign-in")
        at = datetime(2026, 10, 29, 1, 14, tzinfo=timezone.utc)
        os.utime(auth, (at.timestamp(), at.timestamp()))
        status = accounts.CodexStatus("~/.codex", home, True, True,
            "codex1" if noted else accounts.NO_VALUE, login, "workers",
            diagnostics if noted else (accounts.unnoted_home_line(home, login), *diagnostics), ())
        usage = {usage_store.key("Codex", login): usage_store.StoredUsage(
            read_outcome=agent_accounts.UsageReadOutcome.ERROR,
            attempt_outcome=agent_accounts.UsageReadOutcome.ERROR, attempted_at=at.isoformat())}
        with (patch.object(accounts, "account_statuses", return_value=[]),
              patch.object(accounts, "codex_statuses", return_value=[status]),
              patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount("codex1", home)),
              patch.object(accounts, "read_role_map", return_value=role_map.RoleMap({}, "codex1")),
              patch.object(agent_accounts, "codex_account_home", return_value=agent_accounts.CodexHomeHoldingLogin(
                  "codex1", home, login)),
              patch.object(accounts, "group_accounts", return_value=accounts.GroupAccounts()),
              patch.object(accounts, "_stored_usage", return_value=usage),
              patch.object(accounts, "_codex_home_login", return_value=login),
              patch.object(accounts, "home_account_label", return_value="codex1"),
              patch.object(account, "claude_account", return_value=None)):
            return accounts.read_status(source=accounts.StoredUsageOnly())

    def status_with(self, statuses: list[accounts.AccountStatus], codex: list[accounts.CodexStatus],
                    usage: usage_store.StoredUsage, *, role_error: str = "", detail: bool = False,
                    selections: role_map.StoredGroupSelections | None = None) -> accounts.StatusReading:
        workers = accounts.CodexWorkersAccount("codex1", self.home / ".codex1")
        with (patch.object(accounts, "account_statuses", return_value=statuses),
              patch.object(accounts, "codex_statuses", return_value=codex),
              patch.object(accounts, "role_account", side_effect=accounts.AccountsError(role_error) if role_error else None,
                           return_value=workers),
              patch.object(accounts, "read_role_map", return_value=role_map.RoleMap(selections or {}, "codex1")),
              patch.object(agent_accounts, "codex_account_home", return_value=agent_accounts.CodexHomeHoldingLogin(
                  workers.label, workers.home, "fixture@notexample.com")),
              patch.object(accounts, "_stored_usage", return_value={
                  usage_store.key("Claude", status.login): usage for status in statuses} | {
                  usage_store.key("Codex", status.login): usage for status in codex}),
              patch.object(accounts, "_codex_home_login", return_value=""),
              patch.object(account, "claude_account", return_value=None)):
            return accounts.read_status(source=accounts.StoredUsageOnly(), detail=detail)

    def test_status_retains_the_role_selection_of_an_unavailable_account(self) -> None:
        selected = role_map.StoredGroupSelections(showrunners="claude2", producers="claude3")
        with patch.object(accounts, "_claude_role_selection", side_effect=accounts.AccountsError("Account unavailable")):
            reading = self.status_with([], [], usage_store.StoredUsage(), selections=selected)
        self.assertEqual(reading.rows, ())
        self.assertEqual(reading.explicit_role_assignments,
                         {"showrunners": "claude2", "producers": "claude3", "workers": "codex1"})

    def codex_inventory(self, *, linked: tuple[str, ...] = (), duplicate: bool = False) -> list[accounts.CodexStatus]:
        notes = self.home / "notes"
        notes.mkdir()
        _ = (notes / "codex1.md").write_text("---\nlogin: fixture@notexample.com\n---\n")
        homes = [self.home / ".codex1", *([self.home / ".codex2"] if duplicate else [])]
        for home in homes:
            home.mkdir()
        for name in linked:
            (homes[0] / name).symlink_to(self.home / "private-target")
        def login_at(home: Path) -> str:
            return "fixture@notexample.com" if home in homes else ""

        def listed_homes(_workers_home: Path | agent_accounts.NoWorkersHome) -> list[Path]:
            return list(homes)

        with (patch.object(accounts, "_codex_home_login", side_effect=login_at),
              patch.object(agent_accounts, "codex_homes", side_effect=listed_homes),
              patch.object(agent_accounts, "codex_email_on_disk", side_effect=login_at),
              patch.object(accounts, "_shared_link_problems", return_value=[])):
            return accounts.codex_statuses(homes[0])

    def assert_inventory_state_problems(self, fault: str, *, omit_direct: bool = False) -> None:
        directory = self.home / ".claude2"
        directory.mkdir()
        main = self.home / ".claude"
        main.mkdir()
        for name in accounts.SHARED:
            target = main / name
            target.mkdir()
            (directory / name).symlink_to(target, target_is_directory=True)
        notes = self.home / "notes"
        notes.mkdir()
        _ = (notes / "claude2.md").write_text("---\nlogin: fixture@notexample.com\n---\n")
        identity = directory / ".claude.json"
        credentials = directory / ".credentials.json"
        credentials.symlink_to(self.home / "private-target")
        setup = "run accounts.py setup claude2"
        login_step = f"run CLAUDE_CONFIG_DIR={directory} claude and /login"
        private = (f"claude2: private file is linked; {credentials} is a link; "
                   + f"identity stays in each account dir; use a private file in this home; {setup}")
        expected = [private]
        if fault == "malformed":
            _ = identity.write_text("{")
            expected.append(f"claude2: cannot read {identity}; Expecting property name enclosed in double quotes: line 1 column 2 (char 1); check the file and its permissions; {setup}")
        elif fault == "invalid identity":
            _ = identity.write_text('{"oauthAccount": []}')
            expected.append(f"claude2: invalid sign-in; {identity} has an invalid oauthAccount identity; {login_step}")
        elif fault == "linked identity":
            identity.symlink_to(self.home / "identity-target")
            expected.append(f"claude2: cannot use {identity}; {identity} is a link; use a real private directory; {setup}")
        elif fault == "inaccessible folder":
            expected = [f"claude2: cannot inspect {directory}; fixture denied; check the file and its permissions; {setup}"]
        else:
            _ = identity.write_text("{}")
            expected.append(f"claude2: not logged in; {directory} has no readable sign-in; {login_step}")
        original_stat = Path.stat

        def stat_path(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if fault == "inaccessible folder" and path == directory and follow_symlinks:
                raise PermissionError("fixture denied")
            return original_stat(path, follow_symlinks=follow_symlinks)

        original_inspect = accounts._inspect_account_directory  # pyright: ignore[reportPrivateUsage]

        def inspect(selected: accounts.NamedAccount, expected: accounts.AccountNote) -> accounts.AccountDirectoryReadiness:
            with patch.object(Path, "stat", new=stat_path):
                return original_inspect(selected, expected)

        with patch.object(accounts, "_inspect_account_directory", side_effect=inspect):
            statuses = accounts.account_statuses()
        if omit_direct:
            direct = statuses[0].state_source
            diagnostics = tuple(text for text in statuses[0].problems if text != (
                direct.diagnostic if isinstance(direct, accounts.ObservedStateCause) else f"accounts: {directory} is not logged in"))
            statuses = [replace(statuses[0], problems=diagnostics)]
            expected[-1] = f"* claude2: not logged in; no readable sign-in is stored; {login_step}"
        reading = self.status_with(statuses, [], usage_store.StoredUsage())
        expected.extend((
            "units: not configured; the role map selects no account; run accounts.py move units <claudeN>",
            "showrunners: not configured; the role map selects no account; run accounts.py move showrunners <claudeN>",
        ))
        self.assertCountEqual(reading.notes, expected)
        terminal = accounts.render_status_table(reading).splitlines()
        self.assertCountEqual(terminal[terminal.index("") + 1:], [*reading.upcoming_moves, "", *expected])
        self.assertCountEqual(cast(list[str], json.loads(accounts.render_status_json(reading))["problems"]),
            [line.removeprefix("* ") for line in expected])

    def test_state_summary_stays_when_its_observed_diagnostic_is_absent(self) -> None:
        self.assert_inventory_state_problems("malformed", omit_direct=True)

    def test_logout_summary_without_a_source_stays_visible(self) -> None:
        self.assert_inventory_state_problems("logout", omit_direct=True)

    def test_unlinked_logout_summary_is_not_merged_with_a_direct_diagnostic(self) -> None:
        directory = self.home / ".claude2"
        directory.mkdir()
        main = self.home / ".claude"
        main.mkdir()
        for name in accounts.SHARED:
            (main / name).mkdir()
            (directory / name).symlink_to(main / name, target_is_directory=True)
        notes = self.home / "notes"
        notes.mkdir()
        _ = (notes / "claude2.md").write_text("---\nlogin: fixture@notexample.com\n---\n")
        _ = (directory / ".claude.json").write_text("{}")
        statuses = [replace(status, state_source=accounts.NoObservedStateCause()) for status in accounts.account_statuses()]
        reading = self.status_with(statuses, [], usage_store.StoredUsage())
        step = f"run CLAUDE_CONFIG_DIR={directory} claude and /login"
        expected = [f"claude2: not logged in; {directory} has no readable sign-in; {step}",
                    f"* claude2: not logged in; no readable sign-in is stored; {step}",
                    "units: not configured; the role map selects no account; run accounts.py move units <claudeN>",
                    "showrunners: not configured; the role map selects no account; run accounts.py move showrunners <claudeN>"]
        self.assertCountEqual(reading.notes, expected)
        document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
        self.assertCountEqual(document["problems"], [line.removeprefix("* ") for line in expected])

    def test_malformed_identity_has_one_cause_and_keeps_private_file_fault(self) -> None:
        self.assert_inventory_state_problems("malformed")

    def test_invalid_identity_has_one_cause_and_keeps_private_file_fault(self) -> None:
        self.assert_inventory_state_problems("invalid identity")

    def test_linked_identity_has_one_cause_and_keeps_private_file_fault(self) -> None:
        self.assert_inventory_state_problems("linked identity")

    def test_inaccessible_folder_has_one_cause(self) -> None:
        self.assert_inventory_state_problems("inaccessible folder")

    def test_ordinary_logout_keeps_its_problem_and_private_file_fault(self) -> None:
        self.assert_inventory_state_problems("logout")

    def test_each_linked_private_file_keeps_its_own_status_repair(self) -> None:
        statuses = self.codex_inventory(linked=("installation_id", "version.json"))
        reading = self.status_with([], statuses, usage_store.StoredUsage())
        for name in ("installation_id", "version.json"):
            line = (f"codex1: private file is linked; {self.home / '.codex1' / name} is a link; "
                    + "sign-in and home state stay in each account home; use a private file in this home; run accounts.py setup codex1")
            self.assertIn(line, reading.notes)
            self.assertIn(line, cast(list[str], json.loads(accounts.render_status_json(reading))["problems"]))

    def test_test_signin_keeps_an_independent_linked_credentials_repair(self) -> None:
        directory = self.home / ".claude2"
        directory.mkdir()
        _ = (directory / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@example.invalid"}}))
        credentials = directory / ".credentials.json"
        credentials.symlink_to(self.home / "private-target")
        statuses = accounts.account_statuses()
        reading = self.status_with(statuses, [], usage_store.StoredUsage())
        linked = [line for line in reading.notes if "private file is linked" in line and str(credentials) in line]
        self.assertEqual(len(linked), 1)
        self.assertIn("use a private file in this home", linked[0])
        self.assertTrue(any("test wrote" in line for line in reading.notes))
        self.assertFalse(any("account note" in line or "setup claude2" in line for line in reading.notes))

    def test_status_identity_and_note_repairs_never_print_the_login(self) -> None:
        for login in ("private-owner@provider.io", "private-account-id"):
            for fault in ("wrong login", "missing note", "unreadable note", "unnoted"):
                with self.subTest(identity=login.split("@")[-1], fault=fault):
                    directory = self.home / ".claude2"
                    note = self.home / "notes/claude2.md"
                    diagnostics = {
                        "wrong login": f"accounts: ~/.claude2 is logged in as {login}, not claude2",
                        "missing note": f"accounts: claude2 has no account note at {note}",
                        "unreadable note": f"accounts: {note} has no readable login in its frontmatter",
                        "unnoted": accounts.unnoted_home_line(directory, login),
                    }
                    status = accounts.AccountStatus("~/.claude2", directory, True, True, True,
                        "claude2", login, "", (diagnostics[fault],), (), accounts.McpServerDifferences())
                    reading = self.status_with([status], [], usage_store.StoredUsage())
                    self.assertTrue(any(line.startswith("claude2:") for line in reading.notes))
                    for line in reading.notes:
                        self.assertNotIn(login, line)
                    self.assertNotIn(login, accounts.render_status_json(reading))

    def test_duplicate_home_diagnostic_is_one_line_when_both_rows_have_one_account(self) -> None:
        statuses = self.codex_inventory(duplicate=True)
        self.assertEqual([status.label for status in statuses], ["codex1"])
        reading = self.status_with([], statuses, usage_store.StoredUsage())
        lines = [line for line in reading.notes if "login is stored in two homes" in line]
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(reading.notes), len(set(reading.notes)))

    def test_duplicate_codex_home_supplies_the_earliest_running_session(self) -> None:
        statuses = self.codex_inventory(duplicate=True)
        preferred = self.home / ".codex1"
        duplicate = self.home / ".codex2"
        self.assertEqual([status.home for status in statuses], [preferred])
        earliest = datetime(2026, 11, 15, tzinfo=timezone.utc)
        for starts in ({duplicate: earliest}, {duplicate: earliest, preferred: earliest + timedelta(minutes=1)}):
            live = accounts.LocalRoleSessions({}, {}, (), (), (), False, frozenset(), running_since=starts)
            with self.subTest(starts=starts), patch.object(accounts, "_read_local_role_sessions", return_value=live):
                reading = self.status_with([], statuses, usage_store.StoredUsage())
            self.assertEqual([row.running_since for row in reading.rows], [earliest])

    def test_duplicate_pairs_are_complete_and_stable_across_three_homes_and_both_producers(self) -> None:
        notes = self.home / "notes"
        notes.mkdir()
        _ = (notes / "codex1.md").write_text("---\nlogin: fixture@notexample.com\n---\n")
        homes = [self.home / name for name in (".codex", ".codex1", ".codex2")]
        for home in homes:
            home.mkdir()
        def login(home: Path) -> str:
            return "fixture@notexample.com" if home in homes else ""
        observed: list[list[str]] = []
        for order in (homes, list(reversed(homes))):
            with (patch.object(accounts, "_codex_home_login", side_effect=login),
                  patch.object(agent_accounts, "codex_email_on_disk", side_effect=login),
                  patch.object(agent_accounts, "codex_homes", return_value=order),
                  patch.object(accounts, "_codex_identity_homes", return_value=order),
                  patch.object(accounts, "_shared_link_problems", return_value=[])):
                inventory = accounts.codex_statuses(homes[0])
            reading = self.status_with([], inventory, usage_store.StoredUsage())
            expected = [
                "units: not configured; the role map selects no account; run accounts.py move units <claudeN>",
                "showrunners: not configured; the role map selects no account; run accounts.py move showrunners <claudeN>",
            ]
            expected.extend((
                "codex1: login is stored in two homes; ~/.codex and ~/.codex1 store codex1's login; two homes on one login break token refresh; keep each login in one home",
                "codex1: login is stored in two homes; ~/.codex and ~/.codex2 store codex1's login; two homes on one login break token refresh; keep each login in one home",
                "codex1: login is stored in two homes; ~/.codex1 and ~/.codex2 store codex1's login; two homes on one login break token refresh; keep each login in one home",
            ))
            lines = list(reading.notes)
            observed.append(sorted(lines))
            self.assertCountEqual(lines, expected)
            self.assertCountEqual(accounts.render_status_table(reading).split("\n\n", 1)[1].splitlines(),
                                  [*reading.upcoming_moves, "", *expected])
            self.assertCountEqual(cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))["problems"], expected)
        self.assertEqual(observed[0], observed[1])

    def test_startup_observation_does_not_own_another_homes_service_failure(self) -> None:
        statuses = self.codex_inventory(duplicate=True)
        failed = statuses[0]
        other = replace(failed, home=self.home / ".codex2", folder="~/.codex2")
        statuses = [failed, other]
        read = datetime(2026, 10, 29, 1, 14, tzinfo=timezone.utc)
        startup = agent_accounts.CodexStartupFailure(failed.home, "accounts.py setup codex1")
        for outcome in (agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.ERROR,
                        agent_accounts.UsageReadOutcome.REFUSED_401):
            with self.subTest(outcome=outcome):
                usage_store.save([agent_accounts.Report("Codex", email=failed.login,
                    quotas=[agent_accounts.Quota("Weekly", 50, read + timedelta(days=3))])], read)
                reports = [agent_accounts.Report("Codex", codex_startup=startup, problem=startup.problem),
                    agent_accounts.Report("Codex", email=other.login, usage_read_outcome=outcome,
                        quotas=[agent_accounts.Quota("Weekly", 50, read + timedelta(days=3))]
                        if outcome == agent_accounts.UsageReadOutcome.OK else [])]
                with (patch.object(accounts, "account_statuses", return_value=[]),
                      patch.object(accounts, "codex_statuses", return_value=list(statuses)),
                      patch.object(accounts, "_codex_live", side_effect=reports),
                      patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount("codex1", failed.home)),
                      patch.object(accounts, "read_role_map", return_value=role_map.RoleMap({}, "codex1")),
                      patch.object(agent_accounts, "codex_account_home", return_value=agent_accounts.CodexHomeHoldingLogin(
                          "codex1", failed.home, failed.login)),
                      patch.object(accounts, "group_accounts", return_value=accounts.GroupAccounts()),
                      patch.object(accounts, "_codex_home_login", return_value=""),
                      patch.object(account, "claude_account", return_value=None)):
                    reading = accounts.read_status()
                at = reading.rows[0].read_at
                self.assertIsInstance(at, datetime)
                local = cast(datetime, at)
                previous = "this shows the reading from " + local.strftime(
                    "%H:%M" if local.date() == reading.checked_at.date() else "%m-%d %H:%M")
                expected = [
                    "units: not configured; the role map selects no account; run accounts.py move units <claudeN>",
                    "showrunners: not configured; the role map selects no account; run accounts.py move showrunners <claudeN>",
                    "* codex1: usage unavailable; Codex did not start at ~/.codex1; " + previous
                        + "; run accounts.py setup codex1 and try again"
                        + ("; the attempt time is not recorded" if outcome == agent_accounts.UsageReadOutcome.ERROR else
                           "; start a session on it to check it" if outcome == agent_accounts.UsageReadOutcome.REFUSED_401 else ""),
                    "codex1: login is stored in two homes; ~/.codex1 and ~/.codex2 store codex1's login; two homes on one login break token refresh; keep each login in one home",
                ]
                if outcome != agent_accounts.UsageReadOutcome.OK:
                    expected.append("* codex1: usage unavailable; " + (
                        "the usage read failed; " + previous + "; the attempt time is not recorded"
                        if outcome == agent_accounts.UsageReadOutcome.ERROR else
                        "the usage service did not accept this login; start a session on it to check it"))
                terminal = accounts.render_status_table(reading).splitlines()
                self.assertCountEqual(terminal[terminal.index("") + 1:], [*reading.upcoming_moves, "", *expected])
                document = cast(dict[str, object], json.loads(accounts.render_status_json(reading)))
                self.assertCountEqual(cast(list[str], document["problems"]),
                    [line.removeprefix("* ") for line in expected])

    def test_check_causes_merge_only_for_the_same_specific_file(self) -> None:
        for kind in ("check", "usage", "identity"):
            for same_object in (False, True):
                with self.subTest(kind=kind, same_object=same_object):
                    first = accounts.StatusProblem("codex1", "first fault",
                        accounts.ProblemCause(cast(accounts.ProblemKind, kind), "first cause", accounts.CauseFile("/fixture/installation_id"), accounts.CauseAccount("codex1")),
                        accounts.ProblemStep("first repair"))
                    second = accounts.StatusProblem("codex1", "second fault",
                        accounts.ProblemCause(cast(accounts.ProblemKind, kind), "second cause",
                            accounts.CauseFile("/fixture/installation_id" if same_object else "/fixture/version.json"), accounts.CauseAccount("codex1")),
                        accounts.ProblemStep("second repair"))
                    self.assertEqual(len(accounts.merge_status_problems([first, second])), 1 if same_object else 2)

    def test_independent_configuration_problems_each_keep_their_repair(self) -> None:
        status = accounts.AccountStatus("~/.claude2", self.home / ".claude2", True, True, True,
            "claude2", "owner@provider.io", "", (), ("mystery-cache",), accounts.McpServerDifferences((
                accounts.McpServerDifference("brp", "off", ("~",)),
                accounts.McpServerDifference("account-only", "on", ("~",)),
            )))
        reading = self.status_with([status], [], usage_store.StoredUsage(), detail=True)
        expected = (
            "claude2: unclassified entries; mystery-cache; check these entries in ~/.claude2; keep private files in this home",
            "claude2 turns brp off in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp",
            "claude2 turns account-only on in 1 project where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 account-only",
        )
        problems = cast(list[str], json.loads(accounts.render_status_json(reading))["problems"])
        for line in expected:
            self.assertIn(line, reading.notes)
            self.assertIn(line, problems)

    def test_generic_service_error_is_independent_of_local_account_faults(self) -> None:
        directory = self.home / ".claude2"
        directory.mkdir()
        _ = (directory / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@notexample.com"}}))
        statuses = accounts.account_statuses()
        reading = self.status_with(statuses, [], usage_store.StoredUsage(
            read_outcome=agent_accounts.UsageReadOutcome.ERROR,
            attempt_outcome=agent_accounts.UsageReadOutcome.ERROR))
        line = "* claude2: usage unavailable; the usage read failed; no reading is stored yet; the attempt time is not recorded"
        self.assertIn(line, reading.notes)
        self.assertIn(line, accounts.render_status_table(reading).splitlines())
        self.assertIn(line.removeprefix("* "), cast(accounts.StatusDocument,
            json.loads(accounts.render_status_json(reading)))["problems"])

    def test_unreadable_note_keeps_independent_usage_failure_and_retry(self) -> None:
        directory = self.home / ".claude2"
        note = self.home / "notes/claude2.md"
        status = accounts.AccountStatus("~/.claude2", directory, True, True, True,
            "claude2", "owner@provider.io", "", (f"accounts: could not read {note}: denied",), (), accounts.McpServerDifferences())
        usage = usage_store.StoredUsage(read_outcome=agent_accounts.UsageReadOutcome.RATE_LIMITED_429,
            attempt_outcome=agent_accounts.UsageReadOutcome.RATE_LIMITED_429,
            weekly=usage_store.StoredWindow(left=50, resets="2026-11-01T01:14:00+00:00", at="2026-10-29T01:14:00+00:00"), attempted_at="2026-10-29T01:20:00+00:00")
        lines = self.status_with([status], [], usage).notes
        self.assertTrue(any("cannot read" in line for line in lines))
        self.assertIn("* claude2: usage unavailable; the usage service is busy; this shows the reading from 10-29 01:14; last read attempted at 10-29 01:20", lines)

    def test_test_signin_with_malformed_or_unreadable_note_has_only_delete_advice(self) -> None:
        directory = self.home / ".claude2"
        directory.mkdir()
        main = self.home / ".claude"
        main.mkdir()
        for name in accounts.SHARED:
            (main / name).mkdir()
            (directory / name).symlink_to(main / name, target_is_directory=True)
        identity = directory / ".claude.json"
        _ = identity.write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@example.invalid"}}))
        stamp = datetime(2026, 10, 29, 1, 14, tzinfo=timezone.utc).timestamp()
        os.utime(identity, (stamp, stamp))
        note = self.home / "notes/claude2.md"
        note.parent.mkdir()
        groups = checked_groups_file(role_map.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude2", "showrunners": "claude2"}))
        for contents in (b"---\nname: fixture\n---\n", b"\xff"):
            with self.subTest(contents=contents):
                _ = note.write_bytes(contents)
                diagnostic = accounts._account_note("claude2")  # pyright: ignore[reportPrivateUsage]
                assert isinstance(diagnostic, accounts.UnreadableAccountNote)
                reading = accounts.read_status(source=accounts.StoredUsageOnly())
                lines = reading.notes
                self.assertEqual(len([line for line in lines if "test wrote" in line]), 1)
                self.assertFalse(any("account note" in line or "setup claude2" in line
                                     for line in lines))
                expected = ["workers: not configured; the role map selects no account; run accounts.py set-role workers <codexN>",
                            "claude2: test sign-in is stored; a test wrote ~/.claude2/.claude.json at 2026-10-29 01:14 UTC; delete ~/.claude2/.claude.json"]
                self.assertCountEqual(accounts.render_status_table(reading).split("\n\n", 1)[1].strip().splitlines(),
                                      [*reading.upcoming_moves, "", *expected])
                self.assertCountEqual(cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))["problems"], expected)

    def test_startup_failure_stays_visible_when_another_home_reads_the_same_login(self) -> None:
        first = self.home / ".codex1"
        startup = agent_accounts.CodexStartupFailure(first, "accounts.py setup codex1")
        statuses = [
            accounts.CodexStatus("~/.codex1", first, True, True, "codex1", "owner@provider.io", "spare", (startup.problem,), (), startup),
            accounts.CodexStatus("~/.codex2", self.home / ".codex2", True, True, "codex2", "owner@provider.io", "workers", (), ()),
        ]
        usage = usage_store.StoredUsage(read_outcome=agent_accounts.UsageReadOutcome.OK,
            weekly=usage_store.StoredWindow(left=50, resets="2026-11-01T01:14:00+00:00", at="2026-10-29T01:14:00+00:00"))
        reading = self.status_with([], statuses, usage)
        for lines in (reading.notes, cast(list[str], json.loads(accounts.render_status_json(reading))["problems"])):
            failures = [line for line in lines if "Codex did not start" in line]
            self.assertEqual(len(failures), 1)
            self.assertIn("~/.codex1", failures[0])
            self.assertIn("reading from 10-29 01:14", failures[0])
            self.assertIn("accounts.py setup codex1", failures[0])

    def test_duplicate_identity_keeps_independent_rate_limit_and_its_times(self) -> None:
        statuses: list[accounts.CodexStatus] = []
        for number in (1, 2):
            directory = self.home / f".codex{number}"
            directory.mkdir()
            note = self.home / f"notes/codex{number}.md"
            note.parent.mkdir(exist_ok=True)
            _ = note.write_text("---\nlogin: owner@provider.io\n---\n")
        with (patch.object(accounts, "_codex_home_login", return_value="owner@provider.io"),
              patch.object(accounts, "_codex_identity_homes", return_value=[self.home / ".codex1", self.home / ".codex2"]),
              patch.object(accounts, "_shared_link_problems", return_value=[])):
            for number in (1, 2):
                label = f"codex{number}"
                diagnostic = accounts._check_codex_home(label, self.home / ".codex1")  # pyright: ignore[reportPrivateUsage]
                statuses.append(accounts.CodexStatus(f"~/.codex{number}", self.home / f".codex{number}",
                    True, True, label, "owner@provider.io", "spare", tuple(diagnostic), ()))
        usage = usage_store.StoredUsage(read_outcome=agent_accounts.UsageReadOutcome.RATE_LIMITED_429,
            attempt_outcome=agent_accounts.UsageReadOutcome.RATE_LIMITED_429,
            weekly=usage_store.StoredWindow(left=50, resets="2026-11-01T01:14:00+00:00", at="2026-10-29T01:14:00+00:00"),
            attempted_at="2026-10-29T01:20:00+00:00")
        lines = self.status_with([], statuses, usage).notes
        for number in (1, 2):
            self.assertIn(f"* codex{number}: usage unavailable; the usage service is busy; this shows the reading from 10-29 01:14; last read attempted at 10-29 01:20", lines)
        self.assertEqual(len([line for line in lines if "login is stored in two homes;" in line]), 1)
        duplicate = next(line for line in lines if "login is stored in two homes;" in line)
        self.assertIn("~/.codex1", duplicate)
        self.assertIn("~/.codex2", duplicate)

    def test_merge_drops_only_the_same_typed_cause_on_the_same_owner(self) -> None:
        kinds: tuple[accounts.ProblemKind, ...] = ("usage", "access", "identity", "wrong login",
            "signed out", "unreadable note", "unnoted", "startup", "test login", "role", "unclassified", "mcp servers", "check")
        for first_kind in kinds:
            for second_kind in kinds:
                for same_account, same_home in ((False, False), (False, True), (True, False), (True, True)):
                    with self.subTest(first=first_kind, second=second_kind, same_account=same_account, same_home=same_home):
                        first = accounts.StatusProblem("claude2", "first diagnostic",
                            accounts.ProblemCause(first_kind, "first cause", accounts.CauseFile("/fixture/first"), accounts.CauseAccount("claude2")),
                            accounts.ProblemStep("first repair"))
                        second = accounts.StatusProblem("roles", "second diagnostic",
                            accounts.ProblemCause(second_kind, "second cause", accounts.CauseFile("/fixture/first" if same_home else "/fixture/second"),
                                accounts.CauseAccount("claude2" if same_account else "claude3")),
                            accounts.ProblemStep("second repair"), origin="role")
                        merged = accounts.merge_status_problems([first, second])
                        self.assertEqual(len(merged), 1 if first_kind == second_kind and same_account and same_home else 2)

    def test_mapped_test_identity_never_gets_account_note_advice(self) -> None:
        directory = self.home / ".claude2"
        directory.mkdir()
        main = self.home / ".claude"
        main.mkdir()
        for name in accounts.SHARED:
            (main / name).mkdir()
            (directory / name).symlink_to(main / name, target_is_directory=True)
        identity = directory / ".claude.json"
        _ = identity.write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@example.invalid"}}))
        stamp = datetime(2026, 10, 29, 1, 14, tzinfo=timezone.utc).timestamp()
        os.utime(identity, (stamp, stamp))
        groups = checked_groups_file(role_map.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text(json.dumps({"units": "claude2", "showrunners": "claude2"}))
        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        lines = reading.notes
        self.assertEqual(len([line for line in lines if "test wrote" in line]), 1)
        self.assertFalse(any("account note" in line for line in lines))
        expected = ["workers: not configured; the role map selects no account; run accounts.py set-role workers <codexN>",
                    "claude2: test sign-in is stored; a test wrote ~/.claude2/.claude.json at 2026-10-29 01:14 UTC; delete ~/.claude2/.claude.json"]
        self.assertCountEqual(accounts.render_status_table(reading).split("\n\n", 1)[1].strip().splitlines(),
                              [*reading.upcoming_moves, "", *expected])
        self.assertCountEqual(cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))["problems"], expected)

    def test_codex_startup_cause_keeps_reading_and_setup_in_one_line(self) -> None:
        directory = self.home / ".codex1"
        startup = agent_accounts.CodexStartupFailure(directory, "accounts.py setup codex1")
        status = accounts.CodexStatus("~/.codex1", directory, True, True,
            "codex1", "owner@provider.io", "workers", (startup.problem,), (), startup)
        usage = usage_store.StoredUsage(read_outcome=agent_accounts.UsageReadOutcome.ERROR,
            attempt_outcome=agent_accounts.UsageReadOutcome.ERROR, weekly=usage_store.StoredWindow(left=50, resets="2026-11-01T01:14:00+00:00", at="2026-10-29T01:14:00+00:00"))
        lines = [line for line in self.status_with([], [status], usage).notes if "codex1:" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("Codex did not start", lines[0])
        self.assertIn("reading from 10-29 01:14", lines[0])
        self.assertIn("accounts.py setup codex1", lines[0])

    def test_invalid_existing_claude_identity_requires_login_repair(self) -> None:
        directory = self.home / ".claude2"
        directory.mkdir()
        identity = directory / ".claude.json"
        _ = identity.write_text('{"oauthAccount": {}}')
        status = accounts.AccountStatus("~/.claude2", directory, True, True, True,
            "claude2", "", "", (f"accounts: {identity} has an invalid oauthAccount identity",), (), accounts.McpServerDifferences(),
            state_source=accounts.account_directory_readiness("claude2").state_source)
        lines = [line for line in self.status_with([status], [], usage_store.StoredUsage()).notes if "claude2:" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("/login", lines[0])
        self.assertNotIn("accounts.py setup", lines[0])

    def test_same_test_identity_in_two_codex_homes_keeps_both_delete_steps(self) -> None:
        for index, name in enumerate((".codex", ".codex1")):
            directory = self.home / name
            directory.mkdir()
            identity = directory / "auth.json"
            payload = base64.urlsafe_b64encode(json.dumps({"email": "fixture@example.invalid"}).encode()).decode().rstrip("=")
            _ = identity.write_text(json.dumps({"tokens": {"id_token": f"fixture.{payload}.fixture"}}))
            stamp = datetime(2026, 10, 29, 1, 14 + index, tzinfo=timezone.utc).timestamp()
            os.utime(identity, (stamp, stamp))
        notes = self.home / "notes"
        notes.mkdir()
        _ = (notes / "codex1.md").write_text("---\nlogin: fixture@example.invalid\n---\n")
        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        lines = [line for line in reading.notes if "test wrote" in line]
        self.assertEqual(len(lines), 2)
        for index, name in enumerate((".codex", ".codex1")):
            self.assertTrue(any(f"delete ~/{name}/auth.json" in line and f"01:{14 + index} UTC" in line for line in lines))
        expected = [
            "workers: not configured; the role map selects no account; run accounts.py set-role workers <codexN>",
            "units: not configured; the role map selects no account; run accounts.py move units <claudeN>",
            "showrunners: not configured; the role map selects no account; run accounts.py move showrunners <claudeN>",
            "codex1: test sign-in is stored; a test wrote ~/.codex/auth.json at 2026-10-29 01:14 UTC; delete ~/.codex/auth.json",
            "codex1: test sign-in is stored; a test wrote ~/.codex1/auth.json at 2026-10-29 01:15 UTC; delete ~/.codex1/auth.json",
            "codex1: login is stored in two homes; ~/.codex and ~/.codex1 store codex1's login; two homes on one login break token refresh; keep each login in one home",
        ]
        self.assertCountEqual(accounts.render_status_table(reading).split("\n\n", 1)[1].strip().splitlines(),
                              [*reading.upcoming_moves, "", *expected])
        self.assertCountEqual(cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))["problems"], expected)

    def test_real_domains_keep_account_repairs_through_status(self) -> None:
        for domain in ("notexample.com", "latest.io", "proton.me"):
            with self.subTest(domain=domain):
                lines = self.reading("fixture@" + domain).notes
                self.assertFalse(any("test wrote" in line or "delete " in line for line in lines))
                self.assertTrue(any("add ~/notes/" in line for line in lines))

    def test_reserved_login_reports_the_test_file_and_write_time_without_account_steps(self) -> None:
        for domain in ("invalid", "test", "example", "localhost", "one.invalid", "one.test",
                       "one.example", "one.localhost", "example.com", "example.net", "example.org",
                       "sub.example.com", "EXAMPLE.ORG."):
            for noted in (False, True):
                with self.subTest(domain=domain, noted=noted):
                    reading = self.reading("account-fixture@" + domain, noted=noted)
                    lines = [line for line in reading.notes if "test wrote" in line]
                    self.assertEqual(len(lines), 1)
                    line = lines[0]
                    self.assertIn("auth.json", line)
                    self.assertIn("2026-10-29 01:14 UTC", line)
                    self.assertIn("delete ~/.codex/auth.json", line)
                    self.assertFalse(any("add ~/notes/" in note
                                         for note in reading.notes))
                    self.assertTrue(any("usage read failed" in note for note in reading.notes))
                    problems = cast(list[str], json.loads(accounts.render_status_json(reading))["problems"])
                    self.assertEqual(problems, [note.removeprefix("* ") for note in reading.notes])
                    self.assertIn(line, accounts.render_status_table(reading))

    def test_unnoted_legacy_login_keeps_read_failure_and_note_repair(self) -> None:
        reading = self.reading("fixture@notexample.com")
        lines = [line for line in reading.notes if "~/.codex" in line]
        self.assertEqual(len(lines), 2)
        self.assertIn("* ~/.codex: usage unavailable; the usage read failed; no reading is stored yet; last read attempted at 10-29 01:14", lines)
        lines = [line for line in lines if "no account note" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("no account note", lines[0])
        self.assertIn("with the login for ~/.codex", lines[0])
        self.assertNotIn("usage read failed", lines[0])

    def test_claude_test_signins_name_the_identity_file_in_each_home(self) -> None:
        home = self.home / ".claude"
        home.mkdir()
        numbered = self.home / ".claude2"
        numbered.mkdir()
        identity = numbered / ".claude.json"
        seed = self.home / ".claude.json"
        for path in (identity, seed):
            _ = path.write_text("fixture identity")
            at = datetime(2026, 10, 29, 1, 14, tzinfo=timezone.utc).timestamp()
            os.utime(path, (at, at))
        status = accounts.AccountStatus("~/.claude2", numbered, True, True, True,
            "claude2", "fixture@example.invalid", "", (), (), accounts.McpServerDifferences())
        with (patch.object(accounts, "account_statuses", return_value=[status]),
              patch.object(accounts, "codex_statuses", return_value=[]),
              patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount("codex1", self.home / ".codex1")),
              patch.object(accounts, "group_accounts", return_value=accounts.GroupAccounts()),
              patch.object(accounts, "_stored_usage", return_value={}),
              patch.object(accounts, "_codex_home_login", return_value=""),
              patch.object(account, "claude_account", return_value=account.Account("claude", "fixture@example.invalid", "claude2"))):
            reading = accounts.read_status(source=accounts.StoredUsageOnly())
        lines = [line for line in reading.notes if "test wrote" in line]
        self.assertEqual(len(lines), 2)
        self.assertTrue(any("delete ~/.claude.json" in line for line in lines))
        self.assertTrue(any("delete ~/.claude2/.claude.json" in line for line in lines))
        self.assertTrue(all("2026-10-29 01:14 UTC" in line for line in lines))

    def test_unreadable_test_file_time_keeps_the_deletion_step(self) -> None:
        with patch.object(Path, "stat", side_effect=PermissionError("fixture denied")):
            problem = accounts.test_login_problem("~/.codex", self.home / ".codex/auth.json", timezone.utc)
        line = accounts.render_status_problem(problem)
        self.assertIn("file time could not be read", line)
        self.assertIn("delete ~/.codex/auth.json", line)

    def test_status_failure_uses_the_problem_renderer_without_changing_launch_errors(self) -> None:
        reason = "accounts: cannot read role map from natedev; no usable map"
        for args in (("status",), ("status", "--json")):
            output, error = io.StringIO(), io.StringIO()
            with (patch.object(accounts, "read_status", side_effect=accounts.AccountsError(reason)),
                  redirect_stdout(output), redirect_stderr(error)):
                self.assertEqual(accounts.main(list(args)), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertTrue(error.getvalue().startswith("role map: unavailable;"))
            self.assertIn("no usable map", error.getvalue())
            self.assertIn("restore access", error.getvalue())
        output, error = io.StringIO(), io.StringIO()
        with (patch.object(accounts, "exec_account", side_effect=accounts.AccountsError(reason)),
              redirect_stdout(output), redirect_stderr(error)):
            self.assertEqual(accounts.main(["exec", "claude2"]), 2)
        self.assertEqual(error.getvalue(), reason + "\n")

    def test_non_address_values_are_not_test_logins(self) -> None:
        for login in ("", "example.com", "owner", "owner@"):
            self.assertFalse(accounts.is_test_login(login))

    def test_check_problem_parts_keep_the_facts_and_an_action(self) -> None:
        directory = self.home / ".claude2"
        cases = (
            (f"accounts: {directory} is missing", "access", "missing", "accounts.py setup claude2"),
            (f"accounts: {directory} is not logged in", "signed out", "no readable sign-in", "/login"),
            (f"accounts: could not read {directory}: permission denied", "access", "permission denied", "permissions"),
            ("accounts: claude2 has no account note at /fixture/claude2.md", "note", "/fixture/claude2.md", "add the account note"),
            ("accounts: ~/.claude2 is logged in as owner@example.invalid, not claude2", "wrong login", "holds a different login from claude2", "/login"),
            ("accounts: units has no account; run accounts.py move units <claudeN>", "role", "selects no account", "accounts.py move units"),
            ("accounts: units is on claude2, which is not set up on this machine; run accounts.py setup claude2", "role", "claude2", "accounts.py setup claude2"),
            ("accounts: cannot read role map from natedev; no usable map", "role", "no usable map", "restore access"),
        )
        for text, kind, fact, step in cases:
            with self.subTest(kind=kind, fact=fact):
                problem = accounts.status_check_problem(text, "claude2",
                    setup="run accounts.py setup claude2", login="run claude and /login",
                    access_paths=(str(directory),))
                self.assertIsInstance(problem.cause, accounts.ProblemCause)
                assert isinstance(problem.cause, accounts.ProblemCause)
                self.assertEqual(problem.cause.kind, kind)
                self.assertIn(fact, problem.cause.explanation)
                self.assertIsInstance(problem.step, accounts.ProblemStep)
                assert isinstance(problem.step, accounts.ProblemStep)
                self.assertIn(step, problem.step.instruction)
                self.assertEqual(accounts.render_status_problem(problem).split(":", 1)[0], problem.subject)

    def test_account_state_merge_uses_the_cause_after_wording_changes(self) -> None:
        directory = self.home / ".claude2"
        directory.symlink_to(self.home / "missing-folder")
        observed = accounts.account_directory_readiness("claude2").state_source
        assert isinstance(observed, accounts.ObservedStateCause)
        direct = accounts.StatusProblem("claude2", "new wording for the fault",
            accounts.ProblemCause("access", "missing folder", key=observed.key), accounts.ProblemStep("run accounts.py setup claude2"))
        summary = accounts.StatusProblem("claude2", "not set up", accounts.ProblemCause("access", "no folder"),
            accounts.ProblemStep("run accounts.py setup claude2"), True, origin="account state", state_source=observed)
        self.assertEqual(accounts.merge_status_problems([direct, summary]), [direct])

    def test_all_problem_parts_use_one_renderer_and_named_absence_variants(self) -> None:
        problem = accounts.StatusProblem("codex1", "usage unavailable",
            accounts.ProblemCause("usage", "the service is busy"),
            accounts.ProblemStep("last read attempted at 01:14"), footnote=True)
        self.assertEqual(accounts.render_status_problem(problem),
            "* codex1: usage unavailable; the service is busy; last read attempted at 01:14")
        self.assertEqual(accounts.render_status_problem(accounts.StatusProblem("codex1", "check failed",
            accounts.NoSeparateCause(), accounts.NoUserStep())), "codex1: check failed")


if __name__ == "__main__":
    _ = unittest.main()
